"""SNN w snnTorch zgodna z ograniczeniami Spiker+: FC, LIF, bez biasow, reset 'subtract'."""
import torch
import torch.nn as nn
import snntorch as snn
from snntorch import surrogate


class SpikerNet(nn.Module):
    def __init__(self, n_inputs, hidden, n_classes=11, beta_shift=4, threshold=1.0, slope=25.0):
        super().__init__()
        # beta = 1 - 2^-k -> w sprzecie mnozenie zastepuje przesuniecie bitowe
        self.beta = 1.0 - 2.0 ** (-beta_shift)
        self.threshold = threshold
        dims = [n_inputs, *hidden, n_classes]
        sg = surrogate.fast_sigmoid(slope=slope)
        self.fcs = nn.ModuleList(nn.Linear(a, b, bias=False) for a, b in zip(dims[:-1], dims[1:]))
        self.lifs = nn.ModuleList(
            snn.Leaky(beta=self.beta, threshold=threshold, spike_grad=sg, reset_mechanism="subtract")
            for _ in self.fcs
        )
        self.dims = dims

    def forward(self, x):  # x: [T,B,N] -> spk_rec [T,B,C], srednia aktywnosc
        mems = [lif.init_leaky() for lif in self.lifs]
        out, rate = [], 0.0
        for t in range(x.shape[0]):
            s = x[t]
            for i, (fc, lif) in enumerate(zip(self.fcs, self.lifs)):
                s, mems[i] = lif(fc(s), mems[i])
                if i < len(self.fcs) - 1:
                    rate = rate + s.mean()
            out.append(s)
        return torch.stack(out), rate / (x.shape[0] * max(1, len(self.fcs) - 1))

    def n_params(self):
        return sum(f.weight.numel() for f in self.fcs)

    def to_spiker_dict(self, n_cycles):
        """Slownik w formacie NetBuilder ze Spiker+ (sprawdz z Tutorials/ czy klucze sie zgadzaja)."""
        d = {"n_cycles": n_cycles, "n_inputs": self.dims[0]}
        for i, n in enumerate(self.dims[1:]):
            d[f"layer_{i}"] = {"neuron_model": "lif", "n_neurons": n, "beta": self.beta,
                               "threshold": self.threshold, "reset_mechanism": "subtract"}
        return d
