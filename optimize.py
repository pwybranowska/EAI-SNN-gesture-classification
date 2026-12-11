"""Optuna nad tym samym run(cfg). Uzycie: python optimize.py --trials 50"""
import argparse
import optuna
from train import Cfg, run

MAX_PARAMS = 600_000  # budzet pamieci wag pod Twoj wariant Mercury XU5 (BRAM/URAM) - dostosuj


def objective(trial: optuna.Trial):
    n_layers = trial.suggest_int("n_layers", 1, 2)
    hidden = [trial.suggest_int(f"h{i}", 64, 512, step=64) for i in range(n_layers)]
    cfg = Cfg(
        spatial_factor=trial.suggest_categorical("spatial_factor", [0.125, 0.25]),
        n_cycles=trial.suggest_int("n_cycles", 10, 40, step=5),
        hidden=hidden,
        beta_shift=trial.suggest_int("beta_shift", 1, 4),     # beta = 0.5 ... 0.9375
        threshold=trial.suggest_float("threshold", 0.5, 2.0),
        slope=trial.suggest_float("slope", 5.0, 50.0, log=True),
        lr=trial.suggest_float("lr", 1e-4, 1e-2, log=True),
        batch_size=trial.suggest_categorical("batch_size", [16, 32, 64]),
        epochs=15,
    )
    n_in = 2 * int(128 * cfg.spatial_factor) ** 2
    dims = [n_in, *hidden, 11]
    n_params = sum(a * b for a, b in zip(dims[:-1], dims[1:]))
    trial.set_user_attr("n_params", n_params)
    if n_params > MAX_PARAMS:          # ograniczenie sprzetowe -> odrzuc przed treningiem
        raise optuna.TrialPruned()
    _, info = run(cfg, trial=trial, verbose=False)
    return info["val_acc"]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=50)
    args = ap.parse_args()
    study = optuna.create_study(
        study_name="snn_gesture", storage="sqlite:///optuna.db", load_if_exists=True,
        direction="maximize", sampler=optuna.samplers.TPESampler(seed=0),
        pruner=optuna.pruners.MedianPruner(n_startup_trials=5, n_warmup_steps=3),
    )
    study.optimize(objective, n_trials=args.trials)
    print("best val_acc:", study.best_value)
    print("best params:", study.best_params)
