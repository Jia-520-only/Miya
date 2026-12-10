"""Read-only diagnostics of exported PCM; review hints never change the signal.

Stereo BS.1770 K-weighting / 400 ms gating is used for integrated loudness.
The fourfold polyphase peak remains an estimate, not a certified true-peak meter.
"""

import io
import re
from collections import defaultdict

import numpy as np
from scipy.ndimage import median_filter
from scipy.signal import sosfilt

from core.asmr.audio import _db, oversampled_peak

ANALYSIS_VERSION = 1
MAX_NOTICES = 100
SILENCE_DBFS = -70
SILENCE_MIN_SECONDS = 0.75


def k_weighting(rate: int) -> np.ndarray:
    """Bilinear K-weighting stages, including the RLB stage's unnormalized numerator."""
    k = np.tan(np.pi * 1681.974450955533 / rate)
    q = 0.7071752369554196
    high = 10 ** (3.999843853973347 / 20)
    middle = high ** 0.4996667741545416
    norm = 1 + k / q + k * k
    shelf = [
        (high + middle * k / q + k * k) / norm, 2 * (k * k - high) / norm,
        (high - middle * k / q + k * k) / norm, 1,
        2 * (k * k - 1) / norm, (1 - k / q + k * k) / norm,
    ]
    k = np.tan(np.pi * 38.13547087602444 / rate)
    q = 0.5003270373238773
    norm = 1 + k / q + k * k
    highpass = [1, -2, 1, 1, 2 * (k * k - 1) / norm, (1 - k / q + k * k) / norm]
    return np.asarray([shelf, highpass], dtype=np.float64)


def integrated_loudness(samples: np.ndarray, rate: int) -> tuple[float | None, str]:
    """Mono/stereo channel energies; -70 LUFS absolute and -10 LU relative gates.

    Only complete 400 ms blocks at 100 ms steps count. No padding or dual-mono
    compensation. Filter state crosses chunks; scratch memory stays bounded.
    """
    hop = round(rate * 0.1)
    count = len(samples) // hop
    if count < 4:
        return None, "too_short"
    energies = np.empty(count, dtype=np.float64)
    filters = k_weighting(rate)
    state = np.zeros((2, 2, samples.shape[1]), dtype=np.float64)
    for first in range(0, count, 16):
        last = min(first + 16, count)
        filtered, state = sosfilt(filters, samples[first * hop:last * hop], axis=0, zi=state)
        energies[first:last] = np.mean(
            np.sum(filtered.reshape(last - first, hop, -1) ** 2, axis=2), axis=1,
        )
    blocks = np.convolve(energies, np.ones(4) / 4, mode="valid")
    absolute = blocks[blocks >= 10 ** ((-70 + 0.691) / 10)]
    if not len(absolute):
        return None, "below_gate"
    gated = absolute[absolute >= float(absolute.mean()) * 0.1]
    return round(float(-0.691 + 10 * np.log10(gated.mean())), 2), "measured"


def _ranges(mask: np.ndarray):
    changes = np.diff(np.r_[False, mask, False].astype(np.int8))
    return zip(np.flatnonzero(changes == 1), np.flatnonzero(changes == -1), strict=True)


def _frame_levels(samples: np.ndarray, rate: int) -> tuple[np.ndarray, np.ndarray, int]:
    hop = max(1, round(rate * 0.01))
    count = (len(samples) + hop - 1) // hop
    peak = np.empty(count)
    power = np.empty(count)
    for first in range(0, count, 100):
        last = min(first + 100, count)
        block = samples[first * hop:min(last * hop, len(samples))].astype(np.float64)
        complete = len(block) // hop
        if complete:
            frames = block[:complete * hop].reshape(complete, hop, -1)
            peak[first:first + complete] = np.max(np.abs(frames), axis=(1, 2))
            # Max channel energy keeps a quiet or absent ear from hiding the other.
            power[first:first + complete] = np.max(np.mean(frames * frames, axis=1), axis=1)
        if len(block) % hop:
            tail = block[complete * hop:]
            peak[last - 1] = np.max(np.abs(tail))
            power[last - 1] = np.max(np.mean(tail * tail, axis=0))
    return peak, power, hop


def _timeline_notices(record: dict, duration: float) -> list[dict]:
    notices = []
    recipe = record.get("recipe", {}).get("clips", [])
    sources = defaultdict(list)
    for index, clip in enumerate(record.get("clips", [])):
        source = recipe[index] if index < len(recipe) else {}
        start = float(clip.get("start_seconds", 0))
        length = float(clip.get("duration_seconds", 0))
        if source.get("gain", clip.get("gain", 1)) <= 0:
            continue
        if clip.get("kind") == "effect":
            if source.get("effect_source_id"):
                sources[source["effect_source_id"]].append((index, start, length))
            usage = clip.get("source_usage") or {}
            if usage.get("loop_count", 0) >= 3:
                notices.append({
                    "code": "sample_loop", "severity": "info", "at_seconds": start,
                    "end_seconds": start + length, "clip_index": index,
                    "count": usage["loop_count"], "period_seconds": usage["period_seconds"],
                })
            actions = usage.get("action_counts", {})
            if len(actions) == 1 and max(actions.values(), default=0) >= 3:
                notices.append({"code": "repeated_action", "severity": "info", "at_seconds": start,
                                "end_seconds": start + length, "clip_index": index,
                                "count": max(actions.values())})
        else:
            sentences = clip.get("sentences") or [{
                "text": source.get("text", ""), "duration_seconds": length, "start_seconds": 0,
                "silent": clip.get("silent_warning", False),
            }]
            for sentence in sentences:
                at = start + float(sentence.get("start_seconds", 0))
                seconds = float(sentence.get("duration_seconds", length))
                if sentence.get("silent"):
                    notices.append({"code": "silent_voice", "severity": "review", "at_seconds": at,
                                    "end_seconds": at + seconds, "clip_index": index})
                    continue
                chars = len(re.findall(r"[^\W_]", sentence.get("text", ""), flags=re.UNICODE))
                if chars and (seconds < max(0.25, chars * 0.045) or seconds > max(12, chars * 1.5)):
                    notices.append({"code": "speech_duration", "severity": "review", "at_seconds": at,
                                    "end_seconds": at + seconds, "clip_index": index, "duration_seconds": seconds})
    for occurrences in sources.values():
        if len(occurrences) >= 3:
            notices.append({"code": "repeated_effect", "severity": "info", "at_seconds": occurrences[1][1],
                            "count": len(occurrences), "clip_indices": [item[0] for item in occurrences]})
    if abs(duration - float(record.get("duration_seconds", duration))) > 0.05:
        notices.append({"code": "duration_mismatch", "severity": "review", "at_seconds": 0,
                        "duration_seconds": round(duration, 3)})
    return notices


def analyze_samples(samples: np.ndarray, rate: int, record: dict | None = None) -> dict:
    if samples.ndim != 2 or samples.shape[1] not in {1, 2} or not 8000 <= rate <= 192000:
        raise ValueError("声音检查只支持 8–192 kHz 的单声道或双声道音频。")
    if not 0 < len(samples) <= rate * 300 or not np.isfinite(samples).all():
        raise ValueError("声音检查需要 300 秒以内且采样有效的非空音频。")
    record = record or {}
    duration = len(samples) / rate
    lufs, loudness_status = integrated_loudness(samples, rate)
    peaks, powers, hop = _frame_levels(samples, rate)
    notices = _timeline_notices(record, duration)
    silence_frames = 0
    longest_silence = 0.0
    silence_regions = 0
    for first, last in _ranges(powers <= 10 ** (SILENCE_DBFS / 10)):
        frames = min(last * hop, len(samples)) - first * hop
        silence_frames += frames
        longest_silence = max(longest_silence, frames / rate)
        if frames / rate >= SILENCE_MIN_SECONDS:
            silence_regions += 1
            if silence_regions <= MAX_NOTICES:
                notices.append({"code": "low_level_region", "severity": "info",
                                "at_seconds": round(first * hop / rate, 3),
                                "end_seconds": round(min(last * hop, len(samples)) / rate, 3)})
    # A local amplitude rise is a listening cue, including intentional taps. It
    # does not diagnose clicks, clipping or discomfort, and never gates audio.
    background = median_filter(peaks, size=51, mode="reflect")
    prominent = (peaks >= 10 ** (-12 / 20)) & (peaks >= np.maximum(background, 1e-9) * 10 ** (18 / 20))
    transient_regions = 0
    for first, last in _ranges(prominent):
        transient_regions += 1
        if transient_regions <= MAX_NOTICES:
            offset = first * hop
            block = np.max(np.abs(samples[offset:min(last * hop, len(samples))]), axis=1)
            position = int(np.argmax(block))
            notices.append({"code": "sudden_peak", "severity": "review",
                            "at_seconds": round((offset + position) / rate, 4),
                            "peak_dbfs": _db(float(block[position]))})
    peak = oversampled_peak(samples, 4)
    if peak > 1:
        notices.append({"code": "peak_over_zero", "severity": "review",
                        "at_seconds": round(int(np.argmax(np.max(np.abs(samples), axis=1))) / rate, 4)})
    notices.sort(key=lambda item: (item["severity"] != "review", item["at_seconds"], item["code"]))
    total = len(notices) + max(0, silence_regions - MAX_NOTICES) + max(0, transient_regions - MAX_NOTICES)
    energy = sum(float(np.sum(np.square(samples[first:first + 65536], dtype=np.float64)))
                 for first in range(0, len(samples), 65536))
    return {
        "analysis_version": ANALYSIS_VERSION, "measurement_basis": "exported_pcm",
        "duration_seconds": round(duration, 6),
        "sample_peak_dbfs": _db(float(peaks.max())),
        "oversampled_peak_dbfs": _db(peak), "true_peak_estimate_dbtp": _db(peak),
        "peak_method": "polyphase_4x_estimate", "peak_oversample": 4,
        "rms_dbfs": _db(float(np.sqrt(energy / samples.size))),
        "integrated_lufs": lufs, "loudness_status": loudness_status,
        "loudness_method": "bs1770_k_weighted_gated_mono_stereo",
        "silence_threshold_dbfs": SILENCE_DBFS, "silence_min_seconds": SILENCE_MIN_SECONDS,
        "low_level_seconds": round(silence_frames / rate, 3),
        "low_level_fraction": round(silence_frames / len(samples), 5),
        "longest_low_level_seconds": round(longest_silence, 3),
        "notices": notices[:MAX_NOTICES], "notice_count": total,
        "notices_truncated": total > MAX_NOTICES,
    }


def analyze_wav(data: bytes, record: dict) -> dict:
    import soundfile as sf

    try:
        with sf.SoundFile(io.BytesIO(data)) as audio:
            if audio.channels not in {1, 2} or not 8000 <= audio.samplerate <= 192000:
                raise ValueError("声音检查的采样率或声道数无效。")
            if not 0 < audio.frames <= audio.samplerate * 300:
                raise ValueError("声音检查需要 300 秒以内的非空音频。")
            samples = audio.read(dtype="float32", always_2d=True)
            return {**record.get("quality", {}), **analyze_samples(samples, audio.samplerate, record)}
    except (RuntimeError, OSError) as exc:
        raise ValueError("无法读取作品音频，请检查 WAV 文件。") from exc
