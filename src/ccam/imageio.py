"""Saving frames to disk."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

FORMATS = ("tiff", "tif", "png", "pgm", "npy", "raw")


def save(path: str | Path, img: np.ndarray, bits: int, scale: bool = False) -> Path:
    """Save a frame. 12-bit data is stored in 16-bit containers; with
    scale=True it is shifted up to use the full 16-bit range."""
    path = Path(path)
    ext = path.suffix.lower().lstrip(".")
    if ext not in FORMATS:
        raise ValueError(f"unsupported file type '.{ext}', use one of: {', '.join(FORMATS)}")
    data = img
    if scale and img.dtype == np.uint16 and bits < 16:
        data = (img.astype(np.uint32) << (16 - bits)).astype(np.uint16)
    if ext == "npy":
        np.save(path, data)
    elif ext == "raw":
        data.astype(data.dtype.newbyteorder("<")).tofile(path)
    elif ext == "pgm":
        maxval = 255 if data.dtype == np.uint8 else (65535 if scale else (1 << bits) - 1)
        with open(path, "wb") as f:
            f.write(f"P5\n{data.shape[1]} {data.shape[0]}\n{maxval}\n".encode())
            f.write(data.astype(">u2" if data.dtype == np.uint16 else np.uint8).tobytes())
    else:
        Image.fromarray(data).save(path)
    return path


def preview(img: np.ndarray, lo_pct: float = 0.5, hi_pct: float = 99.5) -> np.ndarray:
    """Contrast-stretched 8-bit view, for display only."""
    lo, hi = np.percentile(img, [lo_pct, hi_pct])
    out = (img.astype(np.float32) - lo) / max(hi - lo, 1.0)
    return (np.clip(out, 0, 1) * 255).astype(np.uint8)


def stats(img: np.ndarray, bits: int) -> str:
    full = (1 << bits) - 1
    sat = float((img >= full).mean() * 100)
    return (
        f"min {int(img.min())}  max {int(img.max())}  mean {img.mean():.1f}  "
        f"std {img.std():.1f}  saturated {sat:.2f}%"
    )
