"""
DvsGestureDL - dataloader DVS-Gesture w konwencji spikerplus (jak MnistDL / ShdDL).

Zwraca batche (data, labels), gdzie data ma ksztalt [B, T, N]:
    T = num_steps (= n_cycles sieci), N = 2 * side * side (polaryzacje x piksele).
Spiker+ Trainer sam robi data.permute(1, 0, 2) -> [T, B, N].

Wejscie jest BINARNE (0/1), bo akcelerator FPGA dostaje jeden bit na wejscie
na krok czasowy; trening na licznikach zdarzen (>1) rozjechalby sie z hardware'm.
"""
import os

import numpy as np
import tonic
import torch
from torch.utils.data import DataLoader


class BinarizeFlatten:
    """[T, 2, H, W] liczniki zdarzen -> [T, 2*H*W] uint8 (0/1). Wynik trafia do cache."""

    def __call__(self, frames):
        frames = np.asarray(frames)
        return (frames > 0).astype(np.uint8).reshape(frames.shape[0], -1)


class ToFloatTensor:
    """uint8 z cache -> float32 tensor (tonic zaleca konwersje do tensora jak najpozniej)."""

    def __call__(self, array):
        return torch.as_tensor(np.asarray(array), dtype=torch.float32)


class DvsGestureDL:

    sensor_size = tonic.datasets.DVSGesture.sensor_size  # (128, 128, 2)
    n_classes = 11

    def __init__(self, data_dir, num_steps=20, spatial_factor=0.25,
                 cache_dir="./cache/dvs_gesture", use_cache=True):

        self.num_steps = num_steps
        self.spatial_factor = spatial_factor
        self.side = int(self.sensor_size[0] * spatial_factor)
        self.n_inputs = 2 * self.side * self.side

        # Czesc kosztowna (zdarzenia -> ramki) - cache'owana na dysku
        base_transform = tonic.transforms.Compose([
            tonic.transforms.Downsample(spatial_factor=spatial_factor),
            tonic.transforms.ToFrame(
                sensor_size=(self.side, self.side, 2),
                n_time_bins=num_steps,
            ),
            BinarizeFlatten(),
        ])
        runtime_transform = ToFloatTensor()

        tag = f"sf{spatial_factor}_T{num_steps}"
        self.sets = {}
        for split, train in (("train", True), ("test", False)):
            ds = tonic.datasets.DVSGesture(
                save_to=data_dir, train=train, transform=base_transform)
            if use_cache:
                ds = tonic.DiskCachedDataset(
                    ds, cache_path=os.path.join(cache_dir, f"{split}_{tag}"),
                    transform=runtime_transform)
            else:
                ds.transform = tonic.transforms.Compose(
                    [base_transform, runtime_transform])
            self.sets[split] = ds

        self.train_set = self.sets["train"]
        self.test_set = self.sets["test"]
        self.num_cpu_cores = os.cpu_count()

    def load(self, train_drop_last=True, train_shuffle=True,
             test_drop_last=False, test_shuffle=False, batch_size=64,
             num_workers=None):
        # Uwaga: test ma tylko 288 probek - domyslnie NIE gubimy ostatniego batcha.
        if num_workers is None:
            num_workers = self.num_cpu_cores

        train_loader = DataLoader(
            self.train_set, batch_size=batch_size, shuffle=train_shuffle,
            num_workers=num_workers, drop_last=train_drop_last)

        test_loader = DataLoader(
            self.test_set, batch_size=batch_size, shuffle=test_shuffle,
            num_workers=num_workers, drop_last=test_drop_last)

        return train_loader, test_loader
