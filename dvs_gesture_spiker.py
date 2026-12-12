"""
DVS-Gesture + Spiker+  (odpowiednik mnist_spiker.py)
====================================================
Przeplyw identyczny jak w tutorialu MNIST:
    config sieci -> NetBuilder -> Trainer -> Optimizer (kwantyzacja) -> VhdlGenerator

Roznice wzgledem MNIST:
  * wejscie: zdarzenia DVS zamienione na T binarnych ramek (dvs_gesture_dl.py),
  * 11 klas na wyjsciu,
  * readout "mem_avg" (srednia potencjalu z calego okna) zamiast "mem" - gest jest
    rozpoznawalny dopiero po zobaczeniu wiekszej czesci sekwencji, wiec nie
    karzemy sieci za bledy w pierwszych krokach,
  * Trainer/Optimizer ze Spiker+ licza accuracy dzielac przez (liczba_batchy - 1);
    przy 288 probkach testowych to zawyza wynik o ok. 25%, wiec nadpisujemy
    train_one_epoch/evaluate poprawna wersja (mixin _AccuracyFix).

Instalacja:  pip install spikerplus tonic
"""

import logging
import os
import random

import numpy as np
import torch

from spikerplus import Optimizer, NetBuilder, VhdlGenerator, Trainer
from spikerplus.vhdl import write_vhdl

from dvs_gesture_dl import DvsGestureDL

logging.basicConfig(level=logging.INFO)

# -----------------------------------------------------------------
# 0. Konfiguracja
# -----------------------------------------------------------------
SEED = 42

N_CYCLES = 20          # kroki czasowe = liczba ramek = n_cycles akceleratora
SPATIAL_FACTOR = 0.25  # 0.25 -> 32x32x2 = 2048 wejsc; 0.125 -> 16x16x2 = 512
N_HIDDEN = 128
N_CLASSES = 11

BATCH_SIZE = 32
N_EPOCHS = 40      # na start tylko sprawdzamy, ze dziala; docelowo 50+
LR = 1e-3
READOUT = "mem_avg"

DATA_DIR = "DvsGesture/data"
CHECKPOINT_DIR = "Trained"
CHECKPOINT_FILE = ""
OUTPUT_DIR = "output"
OUTPUT_DEPLOY_DIR = "output_deploy"

# Siatka kwantyzacji przeszukiwana przez spikerplus.Optimizer (pelna siatka!)
OPTIM_CONFIG = {
    "weights_bw": {"min": 8, "max": 10},
    "neurons_bw": {"min": 12, "max": 15},
    "fp_dec":     {"min": 6, "max": 9},
}

# Wybierz po obejrzeniu tabeli z Optimizera (to tylko wartosc startowa)
FINAL_OPTIM_CONFIG = {"weights_bw": 8, "neurons_bw": 12, "fp_dec": 7}

GENERATE_VHDL = True  # wlacz, gdy kwantyzacja Cie zadowala


def make_net_config():
    return {
        "n_cycles": N_CYCLES,
        "n_inputs": 2 * int(128 * SPATIAL_FACTOR) ** 2,
        "layer_0": {
            "neuron_model":    "lif",
            "n_neurons":       N_HIDDEN,
            "beta":            0.9375,
            "learn_beta":      False,
            "threshold":       1.0,
            "learn_threshold": False,
            "reset_mechanism": "subtract",
        },
        "layer_1": {
            "neuron_model":    "lif",
            "n_neurons":       N_CLASSES,
            "beta":            0.9375,
            "learn_beta":      False,
            "threshold":       1.0,
            "learn_threshold": False,
            "reset_mechanism": "none",   # wyjscie czytamy z membrany
        },
    }


# -----------------------------------------------------------------
# Poprawione liczenie accuracy (patrz docstring)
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


def print_weight_stats(snn, fp_values):
    """Quantizer spikerplus ucina wartosci w strone zera (int64), nie zaokragla:
    waga o module < 2^-fp staje sie dokladnie 0. Tu widac, ile wag ginie."""
    for name, layer in snn.layers.items():
        if "fc" not in name:
            continue
        w = layer.weight.detach().abs().flatten().cpu()
        q = torch.quantile(w[: 2_000_000], torch.tensor([0.5, 0.9, 0.99]))
        print(f"[{name}] |w|: median={q[0]:.4f} p90={q[1]:.4f} p99={q[2]:.4f} "
              f"max={w.max():.4f}")
        for fp in fp_values:
            zeroed = (w < 2.0 ** -fp).float().mean().item() * 100
            print(f"    fp_dec={fp}: {zeroed:5.1f}% wag zeruje sie po kwantyzacji")


def set_seed(seed):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.cuda.manual_seed_all(seed)
    torch.backends.cudnn.deterministic = True
    torch.backends.cudnn.benchmark = False


def main():
    set_seed(SEED)
    net_config = make_net_config()

    # 1. Dataloader + siec z config dicta
    data_loader = DvsGestureDL(
        data_dir=DATA_DIR, num_steps=N_CYCLES, spatial_factor=SPATIAL_FACTOR)
    train_loader, test_loader = data_loader.load(batch_size=BATCH_SIZE)
    assert data_loader.n_inputs == net_config["n_inputs"]

    snn = NetBuilder(net_config).build()

    # 2. Trening albo wczytanie checkpointu
    ckpt = os.path.join(CHECKPOINT_DIR, CHECKPOINT_FILE)
    if os.path.isfile(ckpt):
        logging.info(f"Znaleziono checkpoint {ckpt} - pomijam trening.")
        snn.load_state_dict(torch.load(ckpt, weights_only=True))
    else:
        optimizer = torch.optim.Adam(snn.parameters(), lr=LR)
        trainer = DvsTrainer(snn, readout_type=READOUT, optimizer=optimizer)
        trainer.train(train_loader, test_loader, n_epochs=N_EPOCHS)
        trainer.store(CHECKPOINT_DIR, CHECKPOINT_FILE)

    # 2b. Punkt odniesienia (float, bez kwantyzacji) + statystyki wag
    _, float_acc = DvsTrainer(snn, readout_type=READOUT).evaluate(test_loader)
    print(f"\nFloat baseline (bez kwantyzacji): {float_acc * 100:.2f}%")
    print_weight_stats(snn, range(OPTIM_CONFIG["fp_dec"]["min"] - 2,
                                  OPTIM_CONFIG["fp_dec"]["max"] + 1))

    # 3. Eksploracja kwantyzacji (tabela w logach; kolumna Loss jest w skali
    #    calkowitoprzecinkowej, wiec nieporownywalna z lossem treningu - patrz Accuracy)
    opt = DvsOptimizer(snn, net_config, OPTIM_CONFIG, readout_type=READOUT)
    opt.optimize(test_loader)

    # 4. Generacja VHDL
    if GENERATE_VHDL:
        generator = VhdlGenerator(snn, FINAL_OPTIM_CONFIG)

        # symulacja (network_tb.vhd do XSIM/GHDL)
        write_vhdl(generator.generate(functional=True, interface=False),
                   rm=False, output_dir=OUTPUT_DIR)

        # wdrozenie (synteza w Vivado)
        write_vhdl(generator.generate(functional=False, interface=True),
                   rm=False, output_dir=OUTPUT_DEPLOY_DIR)

        print(f"VHDL symulacyjny: ./{OUTPUT_DIR}, wdrozeniowy: ./{OUTPUT_DEPLOY_DIR}")


if __name__ == "__main__":
    main()