"""Bounded WAV decoding, illustrative procedural effects and stereo mixing."""

import io
from dataclasses import dataclass
from math import gcd

import numpy as np


def resample_audio(samples: np.ndarray, source_rate: int, sample_rate: int) -> np.ndarray:
    """Filter before decimation and use identical timing for both channels."""
    from scipy.signal import resample_poly

    if source_rate == sample_rate:
        return samples
    divisor = gcd(source_rate, sample_rate)
    result = resample_poly(samples, sample_rate // divisor, source_rate // divisor, axis=0)
    count = max(1, round(len(samples) * sample_rate / source_rate))
    return result[:count].astype(np.float32)


def decode_audio(data: bytes, sample_rate: int, max_seconds: float) -> np.ndarray:
    # soundfile is an existing optional TTS dependency; no external ffmpeg process is needed.
    try:
        import soundfile as sf
    except ImportError as exc:
        raise ValueError("请安装 TTS 依赖：pip install soundfile。") from exc
    try:
        with sf.SoundFile(io.BytesIO(data)) as audio:
            if audio.channels not in {1, 2} or not 8000 <= audio.samplerate <= 192000:
                raise ValueError("音频须为单声道或双声道，采样率须在 8–192 kHz 之间。")
            if audio.frames < 1 or audio.frames / audio.samplerate > max_seconds:
                raise ValueError("音频为空或超过时长限制。")
            source_rate = audio.samplerate
            samples = audio.read(dtype="float32", always_2d=True)
    except (RuntimeError, OSError) as exc:
        raise ValueError("无法读取音频，请使用有效的 WAV 音频。") from exc
    if not np.isfinite(samples).all():
        raise ValueError("音频包含无效采样。")
    return resample_audio(samples, source_rate, sample_rate)


def procedural_effect(effect: str, seconds: float, sample_rate: int, seed: int | None = None) -> np.ndarray:
    """Preview textures only; these are DSP, not AI-generated or realistic ear-cleaning recordings."""
    rng = np.random.default_rng(seed)
    count = round(seconds * sample_rate)
    sound = np.zeros(count, dtype=np.float32)
    if effect == "tap":
        start = 0.15
        while start < seconds:
            offset = round(start * sample_rate)
            length = min(round(rng.uniform(0.12, 0.24) * sample_rate), count - offset)
            if length <= 0:
                break
            t = np.arange(length) / sample_rate
            fundamental = rng.uniform(380, 720)
            tap = sum(
                amplitude * np.sin(2 * np.pi * fundamental * ratio * t) * np.exp(-t * decay)
                for amplitude, ratio, decay in [(1, 1, 40), (0.35, 1.7, 65), (0.18, 2.8, 95)]
            )
            tap += rng.standard_normal(length) * np.exp(-t * 180) * 0.18
            tap *= 1 - np.exp(-t * 1800)
            sound[offset : offset + length] += tap.astype(np.float32) * rng.uniform(0.12, 0.22)
            start += rng.uniform(0.48, 1.05)
    elif effect in {"brush", "rub"}:
        from scipy.signal import butter, sosfilt

        noise = rng.standard_normal(count).astype(np.float32)
        band = (100, 5200) if effect == "brush" else (70, 2200)
        smooth = sosfilt(butter(2, band, btype="bandpass", fs=sample_rate, output="sos"), noise)
        cursor = 0
        while cursor < count:
            length = min(round(rng.uniform(0.65, 2.4) * sample_rate), count - cursor)
            phase = np.linspace(0, np.pi, length)
            envelope = np.sin(phase) ** rng.uniform(1.2, 2.5)
            sound[cursor : cursor + length] += (
                smooth[cursor : cursor + length] * envelope * rng.uniform(0.12, 0.23)
            ).astype(np.float32)
            cursor += length + round(rng.uniform(0.08, 0.55) * sample_rate)
    else:
        raise ValueError("此音效需要本地素材或云端生成。")
    return sound[:, None]


@dataclass
class MixClip:
    samples: np.ndarray
    start: float
    gain: float
    pan_start: float
    pan_end: float
    pan_curve: str = "smooth"
    stereo_mode: str = "preserve"
    spatial_mode: str = "pan"
    proximity: float = 0.85
    motion_duration: float | None = None
    motion_offset: float = 0
    motion_points: list[tuple[float, float]] | None = None


def pan_trajectory(
    length: int, start: float, end: float, curve: str, *, motion_length: int | None = None, motion_offset: int = 0,
    motion_points: list[tuple[float, float]] | None = None, sample_rate: int = 48000,
) -> np.ndarray:
    if motion_points:
        times, positions = np.asarray(motion_points, dtype=np.float64).T
        clock = (np.arange(length, dtype=np.float64) + motion_offset) / sample_rate
        segment = np.clip(np.searchsorted(times, clock, side="right") - 1, 0, len(times) - 2)
        progress = np.clip((clock - times[segment]) / np.maximum(times[segment + 1] - times[segment], 1e-9), 0, 1)
        progress = progress * progress * (3 - 2 * progress)
        return (positions[segment] + (positions[segment + 1] - positions[segment]) * progress).astype(np.float32)
    if motion_length is None and motion_offset == 0:
        progress = np.linspace(0, 1, length, dtype=np.float32)
    else:
        progress = np.clip(
            (np.arange(length, dtype=np.float64) + motion_offset) / max(1, (motion_length or length) - 1), 0, 1
        ).astype(np.float32)
    if curve == "linger":
        progress = np.clip((progress - 0.25) / 0.5, 0, 1)
    if curve in {"smooth", "linger"}:
        progress = progress * progress * (3 - 2 * progress)
    return start + (end - start) * progress


def _fractional_delay(source: np.ndarray, delay: np.ndarray) -> np.ndarray:
    """Four-point Lagrange interpolation; bounded scratch space for long clips."""
    result = np.empty(len(source), dtype=np.float32)
    for first in range(0, len(source), 65536):
        last = min(first + 65536, len(source))
        position = np.arange(first, last, dtype=np.float64) - delay[first:last]
        base = np.floor(position).astype(np.int64)
        f = position - base
        weights = (
            -f * (f - 1) * (f - 2) / 6,
            (f + 1) * (f - 1) * (f - 2) / 2,
            -(f + 1) * f * (f - 2) / 2,
            (f + 1) * f * (f - 1) / 6,
        )
        block = np.zeros(last - first, dtype=np.float64)
        for offset, weight in zip((-1, 0, 1, 2), weights, strict=True):
            indices = base + offset
            valid = (indices >= 0) & (indices < len(source))
            block += source[np.clip(indices, 0, len(source) - 1)] * weight * valid
        result[first:last] = block
    return result


def near_ear_proximity(
    pan: np.ndarray,
    rate: int,
    proximity: float,
    settings: dict,
    *,
    motion_length: int | None = None,
    motion_offset: int = 0,
    motion_start: float | None = None,
    motion_end: float | None = None,
    motion_crosses: bool = False,
) -> np.ndarray:
    """Sample the approach, crossing and retreat cues on a shared motion clock."""
    length = len(pan)
    total = motion_length or length
    position = np.arange(length, dtype=np.int64) + motion_offset
    close = np.full(length, proximity, dtype=np.float32)
    approach = min(round(settings["approach_seconds"] * rate), total // 2)
    if approach:
        active = position < approach
        progress = np.clip(position[active] / max(1, approach - 1), 0, 1)
        close[active] *= (progress * progress * (3 - 2 * progress)).astype(np.float32)
    withdraw = min(round(settings["withdraw_seconds"] * rate), total // 2)
    if withdraw:
        first = total - withdraw
        active = position >= first
        progress = np.clip((total - 1 - position[active]) / max(1, withdraw - 1), 0, 1)
        close[active] *= (progress * progress * (3 - 2 * progress)).astype(np.float32)
    start = pan[0] if motion_start is None else motion_start
    end = pan[-1] if motion_end is None else motion_end
    if start * end < 0 or motion_crosses:
        crossing = np.clip(1 - np.abs(pan) / max(abs(start), abs(end)), 0, 1)
        close *= 1 - settings["crossing_retreat"] * crossing**2
    return close


def near_ear_stereo(
    source: np.ndarray,
    pan: np.ndarray,
    rate: int,
    proximity: float,
    settings: dict,
    *,
    motion_length: int | None = None,
    motion_offset: int = 0,
    motion_start: float | None = None,
    motion_end: float | None = None,
    motion_crosses: bool = False,
) -> np.ndarray:
    """Artistic ITD/head-shadow approximation for mono, not a measured HRTF or ear distance."""
    from scipy.signal import butter, sosfilt

    length = len(source)
    close = near_ear_proximity(
        pan,
        rate,
        proximity,
        settings,
        motion_length=motion_length,
        motion_offset=motion_offset,
        motion_start=motion_start,
        motion_end=motion_end,
        motion_crosses=motion_crosses,
    )
    level = settings["far_gain"] + (1 - settings["far_gain"]) * close
    angle = (pan * settings["lateral_strength"] + 1) * np.pi / 4
    cutoff = min(settings["shadow_cutoff_hz"], rate * 0.45)
    shadowed = sosfilt(butter(1, cutoff, fs=rate, output="sos"), source).astype(np.float32)
    result = np.empty((length, 2), dtype=np.float32)
    for channel, far_side in enumerate((np.maximum(pan, 0), np.maximum(-pan, 0))):
        shadow = far_side * settings["shadow_mix"]
        colored = source + (shadowed - source) * shadow
        delay = far_side * settings["max_itd_ms"] * rate / 1000
        gain = np.cos(angle) if channel == 0 else np.sin(angle)
        result[:, channel] = _fractional_delay(colored, delay) * gain * level
    return result


def oversampled_peak(samples: np.ndarray, factor: int = 4) -> float:
    """Bounded-memory intersample peak estimate, not a certified BS.1770 meter."""
    from scipy.signal import resample_poly

    peak = float(np.max(np.abs(samples)))
    if factor == 1:
        return peak
    block, margin = 65536, 32
    for offset in range(0, len(samples), block):
        first = max(0, offset - margin)
        last = min(len(samples), offset + block + margin)
        up = resample_poly(samples[first:last], factor, 1, axis=0)
        useful = up[(offset - first) * factor : (min(len(samples), offset + block) - first) * factor]
        peak = max(peak, float(np.max(np.abs(useful))))
    return peak


def _db(value: float) -> float | None:
    return round(float(20 * np.log10(value)), 2) if value > 0 else None


def control_detail(samples: np.ndarray, rate: int, settings: dict) -> tuple[np.ndarray, dict]:
    """Optional linked-channel reduction of loud high-band excess; no makeup gain."""
    from scipy.ndimage import uniform_filter1d
    from scipy.signal import butter, sosfilt

    high = sosfilt(butter(2, min(settings["cutoff_hz"], rate * 0.4), btype="highpass", fs=rate, output="sos"),
                   samples, axis=0).astype(np.float32)
    window = max(1, round(settings["window_seconds"] * rate))
    power = uniform_filter1d(np.mean(samples.astype(np.float64) ** 2, axis=1), window, mode="nearest")
    high_power = uniform_filter1d(np.mean(high.astype(np.float64) ** 2, axis=1), window, mode="nearest")
    high_rms = np.sqrt(np.maximum(high_power, 0))
    ratio = np.sqrt(np.maximum(high_power, 0) / np.maximum(power, 1e-20))
    threshold = 10 ** (settings["threshold_dbfs"] / 20)
    excess = np.clip((ratio - settings["ratio_threshold"]) / (1 - settings["ratio_threshold"]), 0, 1)
    excess *= np.clip((high_rms - threshold) / threshold, 0, 1)
    reduction = uniform_filter1d(excess, max(1, round(settings["smooth_seconds"] * rate)), mode="nearest")
    reduction *= settings["max_reduction_db"]
    result = samples - high * (1 - 10 ** (-reduction / 20))[:, None]
    result[~np.any(samples, axis=1)] = 0
    return result.astype(np.float32), {
        "max_high_band_reduction_db": round(float(np.max(reduction)), 3),
        "active_fraction": round(float(np.mean(reduction > 0.1)), 5),
    }


def mix_clips(
    clips: list[MixClip | tuple[np.ndarray, float, float, float, float]], config: dict, *, report: dict | None = None
) -> bytes:
    import soundfile as sf

    clips = [
        item if isinstance(item, MixClip) else MixClip(*item, pan_curve="linear", stereo_mode="balance")
        for item in clips
    ]
    rate = config["sample_rate"]
    count = max(round(item.start * rate) + len(item.samples) for item in clips)
    if count > round(config["max_duration_seconds"] * rate):
        raise ValueError("合成音频超过总时长限制，请减少片段。")
    output = np.zeros((count, 2), dtype=np.float32)
    hrtf = None
    if any(item.spatial_mode == "hrtf" and item.samples.shape[1] == 1 for item in clips):
        from core.asmr.hrtf import load_hrtf

        hrtf = load_hrtf(config)
    for item in clips:
        samples = item.samples.copy()
        length = len(samples)
        fade = min(round(rate * config["fade_seconds"]), length // 2)
        if fade:
            samples[:fade] *= np.linspace(0, 1, fade)[:, None]
            samples[-fade:] *= np.linspace(1, 0, fade)[:, None]
        pan = pan_trajectory(
            length, item.pan_start, item.pan_end, item.pan_curve,
            motion_length=round(item.motion_duration * rate) if item.motion_duration else None,
            motion_offset=round(item.motion_offset * rate),
            motion_points=item.motion_points, sample_rate=rate,
        )
        angle = (pan + 1) * np.pi / 4
        # Preserve stereo source channels. This is stereo positioning, not an HRTF simulation.
        if samples.shape[1] == 1 and item.spatial_mode == "hrtf":
            from core.asmr.hrtf import hrtf_stereo

            positioned = hrtf_stereo(samples[:, 0], pan, hrtf)
        elif samples.shape[1] == 1 and item.spatial_mode == "near_ear":
            positioned = near_ear_stereo(
                samples[:, 0],
                pan,
                rate,
                item.proximity,
                config["near_ear"],
                motion_length=round(item.motion_duration * rate) if item.motion_duration else None,
                motion_offset=round(item.motion_offset * rate),
                motion_start=item.pan_start,
                motion_end=item.pan_end,
                motion_crosses=bool(item.motion_points and min(p[1] for p in item.motion_points) < 0
                                    < max(p[1] for p in item.motion_points)),
            )
        elif samples.shape[1] == 1:
            positioned = samples * np.column_stack([np.cos(angle), np.sin(angle)])
        elif item.stereo_mode == "balance":
            balance = np.column_stack(
                [np.minimum(1, np.cos(angle) * np.sqrt(2)), np.minimum(1, np.sin(angle) * np.sqrt(2))]
            )
            positioned = samples * balance
        else:
            positioned = samples
        offset = round(item.start * rate)
        output[offset : offset + length] += positioned * item.gain
    output *= config["master_gain"]
    peak = oversampled_peak(output, config.get("peak_oversample", 4))
    reduction = 1.0
    if peak > config["peak_ceiling"]:
        reduction = config["peak_ceiling"] / peak
        output *= reduction
    if report is not None:
        rms = float(np.sqrt(np.mean(np.square(output, dtype=np.float64))))
        report.update(
            sample_peak_dbfs=_db(float(np.max(np.abs(output)))),
            oversampled_peak_dbfs=_db(peak * reduction),
            rms_dbfs=_db(rms),
            attenuation_db=round(float(-20 * np.log10(reduction)), 2),
            peak_gain=reduction,
            peak_method=f"polyphase_{config.get('peak_oversample', 4)}x_estimate",
        )
        if hrtf is not None:
            report["hrtf"] = hrtf.provenance()
    buffer = io.BytesIO()
    sf.write(buffer, output, rate, format="WAV", subtype=config.get("output_subtype", "PCM_16"))
    return buffer.getvalue()
