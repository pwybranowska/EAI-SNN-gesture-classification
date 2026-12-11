"""Trening + ewaluacja (float i po kwantyzacji stalopozycyjnej). Uzycie: python train.py"""
import copy
from dataclasses import dataclass, field, asdict

import torch
import snntorch.functional as SF

from data import get_loaders, to_spikes
from model import SpikerNet


@dataclass
class Cfg:
    data_root: str = "./data"
    n_cycles: int = 20            # kroki czasowe = n_cycles w Spiker+
    spatial_factor: float = 0.125  # 0.125 -> 512 wejsc, 0.25 -> 2048
    hidden: list = field(default_factory=lambda: [128])
    beta_shift: int = 4
    threshold: float = 1.0
    slope: float = 25.0
    lr: float = 2e-3
    batch_size: int = 32
    epochs: int = 5
    seed: int = 0
    weights_bw: int = 8           # docelowa szerokosc wag w FPGA
    fp_dec: int = 4               # bity ulamkowe


@torch.no_grad()
def evaluate(model, loader, device):
    model.eval()
    correct = total = 0
    rates = []
    for x, y in loader:
        spk, rate = model(to_spikes(x, device))
        correct += (spk.sum(0).argmax(1).cpu() == y).sum().item()
        total += len(y)
        rates.append(float(rate))
    return correct / total, sum(rates) / len(rates)


@torch.no_grad()
def quantize_(model, bw, fp_dec):
    """Zaokraglenie wag do stalego przecinka (bw bitow, fp_dec ulamkowych) - jak w FPGA."""
    scale = 2.0 ** fp_dec
    lo, hi = -(2 ** (bw - 1)), 2 ** (bw - 1) - 1
    for fc in model.fcs:
        fc.weight.copy_((fc.weight * scale).round().clamp(lo, hi) / scale)
    return model


def run(cfg: Cfg, trial=None, verbose=True):
    torch.manual_seed(cfg.seed)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    tr, va, te, n_in = get_loaders(cfg.data_root, cfg.n_cycles, cfg.spatial_factor,
                                   cfg.batch_size, seed=cfg.seed)
    model = SpikerNet(n_in, cfg.hidden, 11, cfg.beta_shift, cfg.threshold, cfg.slope).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=cfg.lr)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, cfg.epochs)
    loss_fn = SF.ce_count_loss()
    best, best_state = 0.0, None

    for ep in range(cfg.epochs):
        model.train()
        for x, y in tr:
            spk, _ = model(to_spikes(x, device))
            loss = loss_fn(spk, y.to(device))
            opt.zero_grad(); loss.backward(); opt.step()
        sched.step()
        val_acc, rate = evaluate(model, va, device)
        if verbose:
            print(f"ep {ep+1}/{cfg.epochs} loss={loss.item():.3f} val_acc={val_acc:.3f} hidden_rate={rate:.3f}")
        if val_acc > best:
            best, best_state = val_acc, copy.deepcopy(model.state_dict())
        if trial is not None:
            import optuna
            trial.report(val_acc, ep)
            if trial.should_prune():
                raise optuna.TrialPruned()

    model.load_state_dict(best_state)
    return model, dict(val_acc=best, n_params=model.n_params(), te=te, device=device)


if __name__ == "__main__":
    cfg = Cfg()
    model, info = run(cfg)
    test_acc, _ = evaluate(model, info["te"], info["device"])
    q = quantize_(copy.deepcopy(model), cfg.weights_bw, cfg.fp_dec)
    test_acc_q, _ = evaluate(q, info["te"], info["device"])
    print(f"val={info['val_acc']:.3f} test(float)={test_acc:.3f} test(Q{cfg.weights_bw}.{cfg.fp_dec})={test_acc_q:.3f}")
    print("params:", info["n_params"])
    print("spiker dict:", model.to_spiker_dict(cfg.n_cycles))
    torch.save(model.state_dict(), "model.pt")
