"""
Optuna hyper-parameter search for the DVS-Gesture SNN (Spiker+)
================================================================
What Optuna tunes:   the keys of DEFAULT_PARAMS in dvs_gesture_spiker.py
                     (hidden size, leak, thresholds, output reset, loss readout,
                     learning rate, weight decay, batch size, augmentation).
What it does NOT tune (fixed design decisions in dvs_gesture_spiker.py):
                     DT_MS, N_CYCLES (window = demo latency), SPATIAL_FACTOR, QUANT.

Objective:  FPGA accuracy on VALIDATION = quantized network (QUANT) + decision by
            spike count, i.e. what the board will output. The test set is never used.
Constraint: n_hidden is limited so that the estimated BRAM stays <= BRAM_BUDGET.
Pruning:    bad trials are stopped early (MedianPruner on per-epoch val accuracy).

The study is stored in an SQLite file, so it can be stopped (Ctrl+C) and resumed,
and several processes can run trials in parallel on the same file.

Usage:
    python optuna_search.py --n-trials 50
    python optuna_search.py --n-trials 50 --timeout 28800     # stop after 8 h
    optuna-dashboard sqlite:///optuna_dvs.db                  # optional live view

Result: best_params.json, then
    python dvs_gesture_spiker.py --params best_params.json --vhdl
"""

import argparse
import json
import os

import optuna
import torch

from spikerplus import NetBuilder

from dvs_gesture_dl_mk import DvsGestureDL
from dvs_gesture_spiker_mk import (
    BRAM_BUDGET, CACHE_DIR, DATA_DIR, DT_MS, N_CYCLES, N_VAL_USERS, QUANT, SEED,
    SPATIAL_FACTOR, estimate_bram, make_net_config, max_hidden_within, n_inputs_for,
    set_seed, train,
)

# Per-trial training budget (shorter than a final training run).
TRIAL_MAX_EPOCHS = 30
TRIAL_PATIENCE = 6


def sample_params(trial, max_hidden):
    """Search space. Names must match DEFAULT_PARAMS in dvs_gesture_spiker.py."""
    return {
        "n_hidden":          trial.suggest_int("n_hidden", 32, max_hidden, step=16),
        # beta = 1 - 2^-shift (hardware leak is a shift): 2 -> 0.75 ... 6 -> 0.984
        "beta_shift_hidden": trial.suggest_int("beta_shift_hidden", 2, 6),
        "beta_shift_out":    trial.suggest_int("beta_shift_out", 2, 6),
        "threshold_hidden":  trial.suggest_float("threshold_hidden", 0.25, 2.0, log=True),
        "threshold_out":     trial.suggest_float("threshold_out", 0.25, 2.0, log=True),
        "out_reset":         trial.suggest_categorical("out_reset", ["none", "subtract"]),
        "train_readout":     trial.suggest_categorical("train_readout", ["mem_avg", "spk_count"]),
        "lr":                trial.suggest_float("lr", 1e-4, 5e-3, log=True),
        "weight_decay":      trial.suggest_categorical("weight_decay", [0.0, 1e-5, 1e-4]),
        "batch_size":        trial.suggest_categorical("batch_size", [16, 32, 64]),
        "max_shift":         trial.suggest_int("max_shift", 0, 4),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-trials", type=int, default=50)
    ap.add_argument("--timeout", type=int, default=None, help="seconds")
    ap.add_argument("--study-name", default="dvs_gesture_snn")
    ap.add_argument("--storage", default="sqlite:///optuna_dvs.db")
    ap.add_argument("--out", default="best_params.json")
    ap.add_argument("--runs-dir", default="optuna_runs", help="checkpoint of every trial")
    ap.add_argument("--data-dir", default=DATA_DIR)
    ap.add_argument("--cache-dir", default=CACHE_DIR)
    ap.add_argument("--max-epochs", type=int, default=TRIAL_MAX_EPOCHS)
    ap.add_argument("--num-workers", type=int, default=None)
    args = ap.parse_args()

    os.makedirs(args.runs_dir, exist_ok=True)
    n_inputs = n_inputs_for(SPATIAL_FACTOR)
    max_hidden = max_hidden_within(BRAM_BUDGET, n_inputs)
    print(f"n_hidden searched in [32, {max_hidden}] "
          f"(BRAM budget {BRAM_BUDGET}, estimate at max: "
          f"{estimate_bram(n_inputs, max_hidden):.1f})")

    # Data is built once (cache) and shared by all trials.
    data = DvsGestureDL(args.data_dir, dt_ms=DT_MS, window_steps=N_CYCLES,
                        spatial_factor=SPATIAL_FACTOR, n_val_users=N_VAL_USERS,
                        cache_dir=args.cache_dir)
    print(data.info())

    def objective(trial):
        p = sample_params(trial, max_hidden)
        bram = estimate_bram(n_inputs, p["n_hidden"])
        trial.set_user_attr("bram_estimate", round(bram, 1))
        print(f"\n--- trial {trial.number}: {p}  (BRAM ~{bram:.1f})")

        set_seed(SEED + trial.number)
        data.set_max_shift(p["max_shift"])
        train_loader, val_loader, _ = data.load(batch_size=p["batch_size"],
                                                num_workers=args.num_workers)

        net_config = make_net_config(p, n_inputs)
        snn = NetBuilder(net_config).build()

        def report(epoch, val_acc):
            trial.report(val_acc, epoch)
            if trial.should_prune():
                raise optuna.TrialPruned()

        best = train(snn, net_config, train_loader, val_loader, p,
                     max_epochs=args.max_epochs, patience=TRIAL_PATIENCE, report=report)
        torch.save(snn.state_dict(), os.path.join(args.runs_dir, f"trial_{trial.number}.pt"))
        return best

    study = optuna.create_study(
        study_name=args.study_name,
        storage=args.storage,
        load_if_exists=True,                       # resume after Ctrl+C
        direction="maximize",
        sampler=optuna.samplers.TPESampler(seed=SEED),
        pruner=optuna.pruners.MedianPruner(n_startup_trials=5, n_warmup_steps=5),
    )
    study.optimize(objective, n_trials=args.n_trials, timeout=args.timeout,
                   gc_after_trial=True)

    completed = [t for t in study.trials if t.state == optuna.trial.TrialState.COMPLETE]
    if not completed:
        print("No completed trials yet.")
        return

    best = study.best_trial
    print(f"\nBest trial {best.number}: FPGA val accuracy {best.value*100:.2f}%")
    for k, v in best.params.items():
        print(f"  {k}: {v}")
    print(f"  estimated BRAM: {best.user_attrs.get('bram_estimate')}")

    # Save params together with the fixed decisions they were tuned for;
    # dvs_gesture_spiker.py refuses to use them if those decisions changed.
    with open(args.out, "w") as f:
        json.dump({
            "params": best.params,
            "fixed": {"dt_ms": DT_MS, "n_cycles": N_CYCLES,
                      "spatial_factor": SPATIAL_FACTOR, "quant": QUANT},
            "val_fpga_accuracy": best.value,
            "trial": best.number,
            "checkpoint": os.path.join(args.runs_dir, f"trial_{best.number}.pt"),
        }, f, indent=2)
    print(f"Saved {args.out}")

    # Which hyper-parameters actually matter (needs a few completed trials).
    if len(completed) >= 5:
        try:
            importances = optuna.importance.get_param_importances(study)
            print("\nParameter importance:")
            for k, v in importances.items():
                print(f"  {k:18s} {v:.3f}")
        except Exception as e:  # optional, never fail the run because of it
            print(f"(parameter importance not available: {e})")


if __name__ == "__main__":
    main()
