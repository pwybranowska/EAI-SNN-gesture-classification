"""DVS-Gesture -> ramki binarne [T, B, N] dla sieci FC (Spiker+ nie ma konwolucji)."""
import tonic
import tonic.transforms as T
from torch.utils.data import DataLoader, random_split
import torch


def get_datasets(root, n_cycles, spatial_factor, cache_root="./cache"):
    """spatial_factor: 0.25 -> 32x32x2 = 2048 wejsc, 0.125 -> 16x16x2 = 512 wejsc."""
    side = int(128 * spatial_factor)
    tf = T.Compose([
        T.Downsample(spatial_factor=spatial_factor),
        T.ToFrame(sensor_size=(side, side, 2), n_time_bins=n_cycles),
    ])
    tag = f"sf{spatial_factor}_T{n_cycles}"
    train = tonic.datasets.DVSGesture(root, train=True, transform=tf)
    test = tonic.datasets.DVSGesture(root, train=False, transform=tf)
    train = tonic.DiskCachedDataset(train, cache_path=f"{cache_root}/train_{tag}")
    test = tonic.DiskCachedDataset(test, cache_path=f"{cache_root}/test_{tag}")
    return train, test, 2 * side * side


def get_loaders(root, n_cycles, spatial_factor, batch_size, val_frac=0.15, seed=0):
    train, test, n_inputs = get_datasets(root, n_cycles, spatial_factor)
    n_val = int(len(train) * val_frac)
    g = torch.Generator().manual_seed(seed)
    tr, va = random_split(train, [len(train) - n_val, n_val], generator=g)
    kw = dict(batch_size=batch_size, num_workers=2, drop_last=False)
    return (DataLoader(tr, shuffle=True, drop_last=True, **{k: v for k, v in kw.items() if k != "drop_last"}),
            DataLoader(va, shuffle=False, **kw),
            DataLoader(test, shuffle=False, **kw),
            n_inputs)


def to_spikes(x, device):
    """[B,T,2,H,W] liczniki zdarzen -> [T,B,N] binarne spike'i (sprzet przyjmuje 0/1)."""
    x = (x > 0).float().flatten(2).transpose(0, 1)  # [T,B,N]
    return x.to(device)
