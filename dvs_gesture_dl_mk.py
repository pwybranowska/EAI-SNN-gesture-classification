"""
DvsGestureDL - DVS-Gesture dataloader in the spikerplus convention (like MnistDL / ShdDL).

Why it looks like this
----------------------
The live demo receives a continuous event stream from the camera. It does not know
when a gesture starts or ends, and every time step has the same duration. Training
therefore uses the same representation:

  * every time step lasts a fixed dt_ms (events in that interval -> one binary frame),
  * the network sees a window of window_steps steps (= n_cycles of the accelerator),
  * training: one random window per recording per epoch + random spatial shift
    (augmentation as in the IBM DVS-Gesture paper, section 5.2),
  * validation / test: windows slid over whole recordings ("streaming" accuracy).

The input is BINARY (0/1) because the FPGA accelerator gets one bit per input per
time step.

Validation users are taken out of the official training set (split by person, not
by recording), so hyper-parameters are never chosen on the test set.

Batch shape: data [B, T, N] float32, T = window_steps, N = 2 * side * side.
The spikerplus Trainer permutes it to [T, B, N] itself.

load() returns THREE loaders: train, val, test.
"""
import os

import numpy as np
import tonic
import torch
from torch.utils.data import DataLoader, Dataset


class BinarizeFrames:
    """[T, 2, H, W] event counts -> [T, 2, H, W] uint8 (0/1). This result is cached on disk."""

    def __call__(self, frames):
        return (np.asarray(frames) > 0).astype(np.uint8)


def _shift(frames, dx, dy):
    """Shift [T, 2, H, W] by (dx, dy) pixels, filling with zeros (no wrap-around)."""
    out = np.zeros_like(frames)
    H, W = frames.shape[-2:]
    ys, yd = (slice(0, H - dy), slice(dy, H)) if dy >= 0 else (slice(-dy, H), slice(0, H + dy))
    xs, xd = (slice(0, W - dx), slice(dx, W)) if dx >= 0 else (slice(-dx, W), slice(0, W + dx))
    out[..., yd, xd] = frames[..., ys, xs]
    return out


def _take_window(frames, start, window):
    """Cut `window` steps starting at `start`. Too-short recordings are zero-padded at the front."""
    T = frames.shape[0]
    if T >= window:
        return frames[start:start + window]
    pad = np.zeros((window - T, *frames.shape[1:]), dtype=frames.dtype)
    return np.concatenate([pad, frames], axis=0)


def _to_tensor(frames):
    """[T, 2, H, W] -> [T, 2*H*W] float32."""
    return torch.as_tensor(frames.reshape(frames.shape[0], -1), dtype=torch.float32)


class RandomWindowDataset(Dataset):
    """Training: one random window per recording per epoch + random spatial shift.

    torch RNG is used (not numpy) because PyTorch seeds it differently in every
    DataLoader worker, so workers do not produce identical "random" windows.
    """

    def __init__(self, base, indices, lengths, window, max_shift):
        self.base, self.indices, self.lengths = base, list(indices), lengths
        self.window, self.max_shift = window, max_shift

    def __len__(self):
        return len(self.indices)

    def __getitem__(self, i):
        idx = self.indices[i]
        frames, label = self.base[idx]
        n_starts = max(1, int(self.lengths[idx]) - self.window + 1)
        start = int(torch.randint(0, n_starts, (1,)))
        frames = _take_window(frames, start, self.window)
        if self.max_shift > 0:
            dx, dy = torch.randint(-self.max_shift, self.max_shift + 1, (2,)).tolist()
            frames = _shift(frames, dx, dy)
        return _to_tensor(frames), int(label)


class SlidingWindowDataset(Dataset):
    """Validation / test: every window, every `stride` steps, over every recording."""

    def __init__(self, base, indices, lengths, window, stride):
        self.base, self.window = base, window
        self.items = []  # (recording index, window start)
        for idx in indices:
            last = max(0, int(lengths[idx]) - window)
            self.items += [(idx, s) for s in range(0, last + 1, stride)]

    def __len__(self):
        return len(self.items)

    def __getitem__(self, i):
        idx, start = self.items[i]
        frames, label = self.base[idx]
        return _to_tensor(_take_window(frames, start, self.window)), int(label)


class DvsGestureDL:

    sensor_size = tonic.datasets.DVSGesture.sensor_size  # (128, 128, 2)
    n_classes = 11

    def __init__(self, data_dir, dt_ms=10, window_steps=50, spatial_factor=0.25,
                 n_val_users=4, val_users=None, max_shift=None, eval_stride=None,
                 cache_dir="./cache/dvs_gesture"):
        """
        dt_ms         - duration of one time step [ms] (fixed, as in the live system)
        window_steps  - number of steps in one window = n_cycles of the network
        spatial_factor- 0.25 -> 32x32 pixels, 0.125 -> 16x16 pixels
        n_val_users   - how many training users go to validation (used when
                        val_users is None: the n_val_users highest user numbers)
        max_shift     - max random shift in pixels; default 1/8 of the side (as in IBM)
        eval_stride   - step between validation/test windows; default window_steps // 2
        """
        self.dt_ms = dt_ms
        self.num_steps = window_steps          # same attribute name as MnistDL
        self.window_steps = window_steps
        self.side = int(self.sensor_size[0] * spatial_factor)
        self.n_inputs = 2 * self.side * self.side
        self.max_shift = self.side // 8 if max_shift is None else max_shift
        self.eval_stride = max(1, window_steps // 2) if eval_stride is None else eval_stride

        # Expensive part (events -> fixed-dt binary frames) is computed once and cached.
        # The cache depends only on dt and resolution, NOT on the window length.
        base_transform = tonic.transforms.Compose([
            tonic.transforms.Downsample(spatial_factor=spatial_factor),
            tonic.transforms.ToFrame(
                sensor_size=(self.side, self.side, 2),
                time_window=dt_ms * 1000,       # tonic timestamps are in microseconds
            ),
            BinarizeFrames(),
        ])

        tag = f"sf{spatial_factor}_dt{dt_ms}ms"
        raw, base = {}, {}
        for split, train in (("train", True), ("test", False)):
            raw[split] = tonic.datasets.DVSGesture(
                save_to=data_dir, train=train, transform=base_transform)
            base[split] = tonic.DiskCachedDataset(
                raw[split], cache_path=os.path.join(cache_dir, f"{split}_{tag}"))

        # Recording lengths in steps (the first run also fills the cache).
        lengths = {s: self._lengths(base[s], cache_dir, f"{s}_{tag}") for s in base}

        # Split the official training set into train / val BY USER.
        users = np.array(raw["train"].users)
        if val_users is None:
            val_users = sorted(set(users.tolist()))[-n_val_users:]
        self.val_users = sorted(int(u) for u in val_users)
        is_val = np.isin(users, self.val_users)
        train_idx = np.where(~is_val)[0]
        val_idx = np.where(is_val)[0]
        test_idx = np.arange(len(base["test"]))

        W = window_steps
        self.train_set = RandomWindowDataset(base["train"], train_idx, lengths["train"],
                                             W, self.max_shift)
        self.val_set = SlidingWindowDataset(base["train"], val_idx, lengths["train"],
                                            W, self.eval_stride)
        self.test_set = SlidingWindowDataset(base["test"], test_idx, lengths["test"],
                                             W, self.eval_stride)
        self.num_cpu_cores = os.cpu_count()

    @staticmethod
    def _lengths(ds, cache_dir, tag):
        path = os.path.join(cache_dir, f"lengths_{tag}.npy")
        if os.path.isfile(path):
            return np.load(path)
        print(f"[DvsGestureDL] First run for {tag}: building cache (this takes a while)...")
        lengths = np.array([ds[i][0].shape[0] for i in range(len(ds))])
        np.save(path, lengths)
        return lengths

    def set_max_shift(self, max_shift):
        """Change the training augmentation strength (used by Optuna)."""
        self.max_shift = max_shift
        self.train_set.max_shift = max_shift

    def load(self, batch_size=64, num_workers=None):
        if num_workers is None:
            num_workers = self.num_cpu_cores
        train_loader = DataLoader(self.train_set, batch_size=batch_size, shuffle=True,
                                  num_workers=num_workers, drop_last=True)
        val_loader = DataLoader(self.val_set, batch_size=batch_size, shuffle=False,
                                num_workers=num_workers)
        test_loader = DataLoader(self.test_set, batch_size=batch_size, shuffle=False,
                                 num_workers=num_workers)
        return train_loader, val_loader, test_loader

    def info(self):
        return (f"dt={self.dt_ms} ms, window={self.window_steps} steps "
                f"({self.window_steps * self.dt_ms} ms), inputs={self.n_inputs}, "
                f"val users={self.val_users}, train={len(self.train_set)} recordings, "
                f"val={len(self.val_set)} windows, test={len(self.test_set)} windows")
