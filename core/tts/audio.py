"""Decode generated audio once for local playback and platform encoders."""

import io
from pathlib import Path

import numpy as np


def read_audio(path: str | Path, volume: float = 1.0) -> tuple[np.ndarray, int]:
    import soundfile as sf

    samples, rate = sf.read(str(path), dtype="float32", always_2d=True)
    if not samples.size or samples.shape[1] not in {1, 2} or not np.isfinite(samples).all():
        raise ValueError("Invalid or empty audio")
    samples = np.clip(samples * max(0.0, min(1.0, volume)), -1.0, 1.0)
    return samples, rate


def encode_audio(path: str | Path, *, opus: bool = False, volume: float = 1.0) -> tuple[bytes, float]:
    import soundfile as sf

    samples, rate = read_audio(path, volume)
    output = io.BytesIO()
    sf.write(output, samples, rate, format="OGG" if opus else "WAV", subtype="OPUS" if opus else "PCM_16")
    return output.getvalue(), len(samples) / rate
