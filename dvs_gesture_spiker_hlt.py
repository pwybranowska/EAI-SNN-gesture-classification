"""
DVS-Gesture + Spiker+ : train -> quantize -> evaluate like the FPGA -> generate VHDL
===================================================================================
Same flow as the Spiker+ MNIST tutorial (config -> NetBuilder -> Trainer -> Optimizer
-> VhdlGenerator), with these differences:

  * Input: DVS events -> binary frames with a FIXED step of DT_MS; the network sees
    a window of N_CYCLES steps, exactly like the live system (see dvs_gesture_dl.py).
  * Train / val / test: validation users are split off the training set. Epochs,
    quantization and Optuna use ONLY validation; test is evaluated once, at the end.
  * "FPGA accuracy": the generated accelerator (full_accelerator.vhd) only exposes
    output SPIKES, not membrane potentials. The board can therefore only pick the
    output neuron with the most spikes. fpga_accuracy() reproduces this: quantized
    network (QuantSNN) + decision by spike count. This is the number that matters.
  * Early stopping on FPGA accuracy instead of a fixed number of epochs.
  * Accuracy fix: Spiker+ Trainer/Optimizer divide the summed accuracy by
    (n_batches - 1), which inflates it; _AccuracyFix overrides train_one_epoch/evaluate.

Usage:
    python dvs_gesture_spiker.py                                  # defaults below
    python dvs_gesture_spiker.py --params best_params.json        # params from optuna_search.py
    python dvs_gesture_spiker.py --checkpoint Trained/dvs_gesture.pt --vhdl
"""

import argparse
import copy
import json
import logging
import os
import random

import numpy as np
import torch

from spikerplus import Optimizer, NetBuilder, VhdlGenerator, Trainer
from spikerplus.vhdl import write_vhdl, Network_tb

from dvs_gesture_dl_mk import DvsGestureDL

# Spiker+ logs a lot at INFO level (every quantized evaluation prints its set-up),
# so only warnings are shown; this script prints its own progress.
logging.basicConfig(level=logging.WARNING)

# -----------------------------------------------------------------
# Fixed design decisions - chosen by the team, NOT tuned by Optuna.
# (Optuna would always prefer a longer window: more accuracy, more latency.)
# -----------------------------------------------------------------
SEED = 42
DATA_DIR = "DvsGesture/data"
CACHE_DIR = "./cache/dvs_gesture"

DT_MS = 10             # duration of one time step [ms]
N_CYCLES = 50          # steps per window = n_cycles of the accelerator
                       # -> window = N_CYCLES * DT_MS = 500 ms (= demo latency scale)
SPATIAL_FACTOR = 0.25  # 0.25 -> 32x32x2 = 2048 inputs
N_CLASSES = 11
N_VAL_USERS = 4

# Quantization of the synthesized design. Used for FPGA accuracy everywhere.

# tu już zmieniłam na 6 bitów
QUANT = {"weights_bw": 6, "neurons_bw": 12, "fp_dec": 8}

# Grid explored on VALIDATION at the end of main() (update QUANT after reading it).
QUANT_GRID = {
    "weights_bw": [6, 7, 8],
    "neurons_bw": [10, 12, 14],
    "fp_dec":     [5, 6, 7, 8],
}

# BRAM model, calibrated on our synthesis (2048-128-11, 8-bit weights, 74.5 BRAM):
# all weight bits / 74.5 ~= 30 000 bits per BRAM tile (includes packing losses).
# Spiker+ also generates all-zero "inh" ROMs (n x n) for non-recurrent layers,
# so they are counted too.
BITS_PER_BRAM = 30_000
BRAM_AVAILABLE = 128   # XCZU4EV
BRAM_BUDGET = 100      # leave room for routing and for the PS/AXI integration

# -----------------------------------------------------------------
# Hyper-parameters - defaults; optuna_search.py tunes exactly these keys.
# -----------------------------------------------------------------
DEFAULT_PARAMS = {
    "n_hidden":          128,   # zmienia się z arg --hidden, jak nie podamy to defaultowo 128
    "beta_shift_hidden": 4,     # zapasowa wartość dla niezoptymalizowanych warstw
    "beta_shift_out":    6,
    "threshold_hidden":  0.8326569535076215,    # też zapasowa, z pierwszego runu z optuną
    "threshold_out":     1.3966174540131655,
    "out_reset":         "subtract",
    "train_readout":     "spk_count",
    "lr":                0.0001773937807452002,
    "weight_decay":      1e-5,
    "batch_size":        16,
    "max_shift":         2,
}

MAX_EPOCHS = 80
PATIENCE = 10          # stop after this many epochs without FPGA-accuracy improvement

CHECKPOINT_DIR = "Trained"
CHECKPOINT_FILE = "dvs_gesture.pt"
OUTPUT_DIR = "output"
OUTPUT_DEPLOY_DIR = "output_deploy"


# -----------------------------------------------------------------
# Network config and hardware cost
# -----------------------------------------------------------------
def beta_from_shift(shift):
    """The hardware implements the leak as a right shift: beta must be 1 - 2^-shift.
    VhdlGenerator computes the shift as int(|log2(1 - beta)|), so any other beta
    would be silently rounded in hardware -> only these values are allowed."""
    return 1.0 - 2.0 ** -shift


def n_inputs_for(spatial_factor=SPATIAL_FACTOR):
    return 2 * int(128 * spatial_factor) ** 2

# dowolna liczba hidden layers
def make_net_config(p, n_inputs, n_cycles=N_CYCLES):
    hidden = p.get("hidden", [p["n_hidden"]])
    cfg = {"n_cycles": n_cycles, "n_inputs": n_inputs}
    for i, n in enumerate(hidden):
        cfg[f"layer_{i}"] = {
            "neuron_model":    "lif",
            "n_neurons":       n,
            "beta":            beta_from_shift(p.get(f"beta_shift_h{i}", p["beta_shift_hidden"])),
            "learn_beta":      False,
            "threshold":       p.get(f"threshold_h{i}", p["threshold_hidden"]),
            "learn_threshold": False,
            "reset_mechanism": "subtract",
        }
    cfg[f"layer_{len(hidden)}"] = {
        "neuron_model":    "lif",
        "n_neurons":       N_CLASSES,
        "beta":            beta_from_shift(p["beta_shift_out"]),
        "learn_beta":      False,
        "threshold":       p["threshold_out"],
        "learn_threshold": False,
        "reset_mechanism": p["out_reset"],
    }
    return cfg


def estimate_bram(n_inputs, n_hidden, weights_bw=QUANT["weights_bw"], n_classes=N_CLASSES):
    hid = [n_hidden] if isinstance(n_hidden, int) else list(n_hidden)
    sizes = [n_inputs] + hid + [n_classes]
    weights = (sum(a * b for a, b in zip(sizes[:-1], sizes[1:]))
               + sum(n * n for n in sizes[1:]))
    return weights * weights_bw / BITS_PER_BRAM


def max_hidden_within(budget, n_inputs, weights_bw=QUANT["weights_bw"], step=16):
    """Largest n_hidden (multiple of step) whose estimated BRAM fits the budget."""
    n = step
    while estimate_bram(n_inputs, n + step, weights_bw) <= budget:
        n += step
    return n


# -----------------------------------------------------------------
# Trainer / Optimizer with correct accuracy averaging
# -----------------------------------------------------------------
class _AccuracyFix:

    def train_one_epoch(self, dataloader):
        correct, total, loss_sum = 0.0, 0, 0.0
        self.net.train()
        for data, labels in dataloader:
            data = data.permute(1, 0, 2).to(self.device)   # [B,T,N] -> [T,B,N]
            labels = labels.to(self.device)

            self.optimizer.zero_grad()
            self.net(data)
            out_rec, targets = self.readout(labels)
            loss = self.loss_fn(out_rec, targets)
            loss.backward()
            self.optimizer.step()

            n = len(labels)
            correct += self.compute_accuracy(labels).item() * n
            loss_sum += loss.item() * n
            total += n
        return loss_sum / total, correct / total

    def evaluate(self, dataloader):
        correct, total, loss_sum = 0.0, 0, 0.0
        with torch.no_grad():
            self.net.eval()
            for data, labels in dataloader:
                data = data.permute(1, 0, 2).to(self.device)
                labels = labels.to(self.device)

                self.net(data)
                out_rec, targets = self.readout(labels)
                loss = self.loss_fn(out_rec, targets)

                n = len(labels)
                correct += self.compute_accuracy(labels).item() * n
                loss_sum += loss.item() * n
                total += n
        return loss_sum / total, correct / total


class DvsTrainer(_AccuracyFix, Trainer):
    pass


class DvsOptimizer(_AccuracyFix, Optimizer):
    pass


def float_accuracy(snn, loader, readout):
    """Accuracy of the float (not quantized) network with a given decision rule."""
    _, acc = DvsTrainer(snn, readout_type=readout).evaluate(loader)
    return acc


def fpga_accuracy(snn, net_config, loader, quant=QUANT):
    """Accuracy as the board would see it: quantized network + decision by the
    output neuron with the most spikes. Ties go to the lower class index
    (torch argmax) - the host code on the board must use the same rule."""
    one_point = {k: {"min": v, "max": v} for k, v in quant.items()}
    opt = DvsOptimizer(snn, net_config, one_point, readout_type="spk_count")
    opt.build_quant_snn(quant["weights_bw"], quant["neurons_bw"], quant["fp_dec"])
    _, acc = opt.evaluate(loader)
    return acc


# -----------------------------------------------------------------
# Training with early stopping on FPGA accuracy
# -----------------------------------------------------------------
def train(snn, net_config, train_loader, val_loader, p,
          max_epochs=MAX_EPOCHS, patience=PATIENCE, report=None):
    """Train, keep the epoch with the best FPGA accuracy on validation.

    report(epoch, val_acc) is an optional callback (used by Optuna for pruning;
    it may raise optuna.TrialPruned). Returns the best validation FPGA accuracy.
    """
    optimizer = torch.optim.Adam(snn.parameters(), lr=p["lr"],
                                 weight_decay=p["weight_decay"])
    trainer = DvsTrainer(snn, readout_type=p["train_readout"], optimizer=optimizer)

    best_acc, best_state, epochs_without_gain = -1.0, None, 0
    for epoch in range(max_epochs):
        train_loss, train_acc = trainer.train_one_epoch(train_loader)
        val_acc = fpga_accuracy(snn, net_config, val_loader)
        print(f"epoch {epoch:3d}  loss {train_loss:.3f}  train {train_acc*100:5.1f}%  "
                    f"val(FPGA) {val_acc*100:5.1f}%", flush=True)

        if val_acc > best_acc:
            best_acc, best_state, epochs_without_gain = val_acc, copy.deepcopy(snn.state_dict()), 0
        else:
            epochs_without_gain += 1

        if report is not None:
            report(epoch, val_acc)

        if epochs_without_gain >= patience:
            print(f"early stop: no improvement for {patience} epochs")
            break

    snn.load_state_dict(best_state)
    return best_acc


def set_seed(seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False


def load_params(path):
    """Load hyper-parameters saved by optuna_search.py and check that the fixed
    design decisions they were tuned for match the ones in this file."""
    with open(path) as f:
        saved = json.load(f)
    fixed = saved.get("fixed", {})
    current = {"dt_ms": DT_MS, "n_cycles": N_CYCLES,
               "spatial_factor": SPATIAL_FACTOR, "quant": QUANT}
    for k, v in fixed.items():
        if current.get(k) != v:
            raise ValueError(f"{path} was tuned with {k}={v}, but this file uses "
                             f"{k}={current.get(k)}. Re-run Optuna or change the constant.")
    params = dict(DEFAULT_PARAMS)
    params.update(saved["params"])
    return params


# def write_testbench(net, out_dir):
#     """network_tb.vhd: reads in_spikes.txt, writes out_spikes.txt and neuron_dp_none_v.txt (one row per 'sample')."""
#     tb = Network_tb(net, file_output=True, output_dir=out_dir, file_input=True, input_signal_list=["in_spikes"])
#     # by default the membrane would be written on every clock cycle
#     del tb.architecture.processes["neuron_dp_none_v_w_en_gen"]
#     tb.architecture.bodyCodeHeader.add("neuron_dp_none_v_w_en <= sample;")
#     tb.write_file(output_dir=out_dir)


# może zadziała
def write_testbench(net, out_dir):
    """network_tb.vhd: reads in_spikes.txt, writes out_spikes.txt (one row per 'sample')."""
    tb = Network_tb(net, file_output=True, output_dir=out_dir,
                    file_input=True, input_signal_list=["in_spikes"])
    # membrane signal exists only when the net was generated with debug=True
    procs = tb.architecture.processes
    if "neuron_dp_none_v_w_en_gen" in procs:
        del procs["neuron_dp_none_v_w_en_gen"]
        tb.architecture.bodyCodeHeader.add("neuron_dp_none_v_w_en <= sample;")
    tb.write_file(output_dir=out_dir)


# -----------------------------------------------------------------
# Main
# -----------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--params", help="JSON from optuna_search.py")
    ap.add_argument("--checkpoint", help="skip training, load this state_dict")
    ap.add_argument("--vhdl", action="store_true", help="generate VHDL with QUANT")
    ap.add_argument("--data-dir", default=DATA_DIR)
    ap.add_argument("--cache-dir", default=CACHE_DIR)
    ap.add_argument("--max-epochs", type=int, default=MAX_EPOCHS)
    ap.add_argument("--num-workers", type=int, default=None)
    ap.add_argument("--hidden", help="np. 128 | 64,64 | 32,32,32,32")       # ustalamy liczbe hidden layers przy wywołaniu
    args = ap.parse_args()

    set_seed(SEED)
    p = load_params(args.params) if args.params else dict(DEFAULT_PARAMS)

    if args.hidden:
        p["hidden"] = [int(x) for x in args.hidden.split(",")]
    hidden = p.get("hidden", [p["n_hidden"]])
    tag = "x".join(map(str, hidden))
    if args.params:
        tag += "_optimized"
    print(f"Hyper-parameters: {p}")

    # 1. Data
    data = DvsGestureDL(args.data_dir, dt_ms=DT_MS, window_steps=N_CYCLES,
                        spatial_factor=SPATIAL_FACTOR, n_val_users=N_VAL_USERS,
                        max_shift=p["max_shift"], cache_dir=args.cache_dir)
    train_loader, val_loader, test_loader = data.load(batch_size=p["batch_size"],
                                                      num_workers=args.num_workers)
    print(data.info())

    # 2. Network + hardware cost check
    net_config = make_net_config(p, data.n_inputs)
    bram = estimate_bram(data.n_inputs, hidden)
    print(f"Estimated BRAM: {bram:.1f} / {BRAM_AVAILABLE} (budget {BRAM_BUDGET})")
    if bram > BRAM_AVAILABLE:
        raise ValueError("This network does not fit the FPGA BRAM - reduce n_hidden.")

    snn = NetBuilder(net_config).build()

    # 3. Train or load
    if args.checkpoint:
        snn.load_state_dict(torch.load(args.checkpoint, weights_only=True))
        print(f"Loaded {args.checkpoint}, training skipped.")
    else:
        train(snn, net_config, train_loader, val_loader, p, max_epochs=args.max_epochs)
        os.makedirs(CHECKPOINT_DIR, exist_ok=True)
        torch.save(snn.state_dict(), os.path.join(CHECKPOINT_DIR, f"dvs_gesture_{tag}.pt"))

    # 4. Validation report: where is accuracy lost between Python and the board?
    print("\n=== Validation (users %s) ===" % data.val_users)
    print(f"float, decision by {p['train_readout']:9s}: "
          f"{float_accuracy(snn, val_loader, p['train_readout'])*100:6.2f}%")
    print(f"float, decision by spike count: "
          f"{float_accuracy(snn, val_loader, 'spk_count')*100:6.2f}%")
    print(f"FPGA (quantized, spike count) : "
          f"{fpga_accuracy(snn, net_config, val_loader)*100:6.2f}%   <- what the board does")

    # 5. Quantization grid on validation (choose QUANT from this table)
    print("\n=== Quantization grid, FPGA accuracy on validation ===")
    print(" w_bw  n_bw  fp_dec   BRAM est.   accuracy")
    for w_bw in QUANT_GRID["weights_bw"]:
        for n_bw in QUANT_GRID["neurons_bw"]:
            for fp in QUANT_GRID["fp_dec"]:
                q = {"weights_bw": w_bw, "neurons_bw": n_bw, "fp_dec": fp}
                acc = fpga_accuracy(snn, net_config, val_loader, quant=q)
                print(f"{w_bw:5d} {n_bw:5d} {fp:7d} "
                      f"{estimate_bram(data.n_inputs, hidden, w_bw):10.1f} "
                      f"{acc*100:9.2f}%")

    # 6. Test set - ONCE, at the very end, nothing is chosen on it
    test_acc = fpga_accuracy(snn, net_config, test_loader)
    print(f"\n=== TEST (FPGA, QUANT={QUANT}): {test_acc*100:.2f}% ===")

    # 7. VHDL
    if args.vhdl:
        generator = VhdlGenerator(snn, QUANT)
        sim_net = generator.generate(functional=True, interface=False)
        # simulation (network_tb.vhd for XSIM/GHDL)
        write_vhdl(sim_net, rm=False, output_dir=f"{OUTPUT_DIR}_{tag}")
        write_testbench(sim_net, out_dir=f"{OUTPUT_DIR}_{tag}")
        # deployment (Vivado synthesis)
        write_vhdl(generator.generate(functional=False, interface=True),
                   rm=False, output_dir=f"{OUTPUT_DEPLOY_DIR}_{tag}")
        print(f"VHDL: simulation in ./{OUTPUT_DIR}_{tag}, deployment in ./{OUTPUT_DEPLOY_DIR}_{tag}")


if __name__ == "__main__":
    main()