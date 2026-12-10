"""Experimental measured horizontal HRIRs; mono only, with bounded FIR scratch space."""

import hashlib
import io
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
DATASET_DIR = ROOT / "assets/asmr/hrtf/mit_kemar_diffuse"
DATASET_ID = "mit-kemar-diffuse-horizontal-v1"
BLOCK_FRAMES = 4096
RENDERER_VERSION = 1


@dataclass(frozen=True)
class HRTFProfile:
    filters: np.ndarray
    sha256: str
    sample_rate: int

    def provenance(self) -> dict:
        return {
            "dataset": DATASET_ID, "data_sha256": self.sha256,
            "renderer_version": RENDERER_VERSION, "sample_rate": self.sample_rate,
            "filter_frames": self.filters.shape[1],
            "azimuth_range_degrees": [-90, 90], "azimuth_step_degrees": 5,
            "measurement_distance_m": 1.4,
            "interpolation": "samplewise_linear_hrir",
            "tail_policy": "causal_fixed_duration",
            "max_discarded_tail_seconds": (self.filters.shape[1] - 1) / self.sample_rate,
            "citation": "Bill Gardner and Keith Martin, MIT Media Lab, KEMAR HRTF measurements, 1994.",
        }


@lru_cache(maxsize=8)
def _resampled_filters(data: bytes, rate: int) -> np.ndarray:
    from core.asmr.audio import resample_audio

    filters = np.load(io.BytesIO(data), allow_pickle=False)
    if (not isinstance(filters, np.ndarray) or filters.shape != (37, 128, 2)
            or filters.dtype != np.dtype("float32") or not np.isfinite(filters).all()):
        raise ValueError("HRTF 测量数据格式无效。")
    # Keep the measured ITD. No extra pan gain, near-ear delay, or ear-wise normalization.
    # An impulse response represents a sum, unlike waveform samples: compensate
    # for the changed tap density to retain transfer gain across output rates.
    filters = np.stack([resample_audio(item, 44100, rate) for item in filters]) * (44100 / rate)
    filters.setflags(write=False)
    return filters


def load_hrtf(config: dict) -> HRTFProfile:
    settings = config.get("hrtf")
    if not isinstance(settings, dict) or settings.get("enabled") is not True:
        raise ValueError("实验 HRTF 尚未启用，请检查 ASMR hrtf.enabled 配置。")
    directory = settings.get("dataset_dir", str(DATASET_DIR))
    if not isinstance(directory, str) or not directory.strip():
        raise ValueError("HRTF 数据目录配置无效。")
    directory = Path(directory)
    if not directory.is_absolute():
        directory = ROOT / directory
    try:
        manifest_path, data_path = directory / "manifest.json", directory / "hrir.npy"
        if manifest_path.stat().st_size > 16384 or data_path.stat().st_size > 65536:
            raise ValueError("HRTF 测量数据大小无效。")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        data = data_path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if (not isinstance(manifest, dict) or manifest.get("id") != DATASET_ID
                or manifest.get("sample_rate") != 44100
                or manifest.get("azimuth_degrees") != list(range(-90, 91, 5))
                or manifest.get("channels") != ["left", "right"]
                or digest != manifest.get("data_sha256")):
            raise ValueError("HRTF 数据版本、方向或校验值不匹配，请恢复随项目附带的数据。")
        rate = config["sample_rate"]
        if rate not in {16000, 22050, 24000, 44100, 48000}:
            raise ValueError("HRTF 输出采样率无效。")
        return HRTFProfile(_resampled_filters(data, rate), digest, rate)
    except (OSError, ValueError, TypeError, EOFError) as exc:
        raise ValueError(f"实验 HRTF 数据不可用：{exc}") from exc


def hrtf_status(config: dict) -> dict:
    try:
        profile = load_hrtf(config)
    except ValueError as exc:
        return {"available": False, "experimental": True, "reason": str(exc)}
    return {"available": True, "experimental": True, "reason": "", **profile.provenance()}


def hrtf_stereo(source: np.ndarray, pan: np.ndarray, profile: HRTFProfile) -> np.ndarray:
    """Causal time-varying FIR: interpolate measured filter outputs per output sample.

    Each block reads the full FIR input history; no convolution reset or circular wrap.
    Scratch memory is independent of clip duration and only active directions are filtered.
    Preserve clip duration and source clocks for A/B: discard at most FIR length - 1
    samples after the clip end (under 3 ms). The mixer's existing input fade remains.
    """
    from scipy.signal import convolve

    if source.ndim != 1 or pan.shape != source.shape or not np.isfinite(pan).all():
        raise ValueError("HRTF 需要单声道原声和对应的有限声像轨迹。")
    filters = profile.filters
    history = filters.shape[1] - 1
    result = np.zeros((len(source), 2), dtype=np.float32)
    for first in range(0, len(source), BLOCK_FRAMES):
        last = min(first + BLOCK_FRAMES, len(source))
        # pan -1..1 maps to -90..90°, with 5° neighboring measurements.
        position = (np.clip(pan[first:last], -1, 1).astype(np.float64) + 1) * 18
        lower = np.minimum(np.floor(position).astype(np.intp), 35)
        fraction = position - lower
        signal = source[max(0, first - history):last]
        if first < history:
            signal = np.pad(signal, (history - first, 0))
        for direction in np.unique(np.concatenate((lower, lower + 1))):
            weights = (lower == direction) * (1 - fraction) + (lower + 1 == direction) * fraction
            if not weights.any():
                continue
            for ear in range(2):
                filtered = convolve(signal, filters[direction, :, ear], mode="valid", method="auto")
                result[first:last, ear] += filtered * weights
    return result
