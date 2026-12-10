"""Build single-factor comparisons from immutable, already generated sources."""

import io

import numpy as np

from core.asmr.models import ASMRComparisonRequest, ASMRRequest


def comparison_recipes(record: dict, options: ASMRComparisonRequest) -> tuple[ASMRRequest, ASMRRequest, list[dict]]:
    a = ASMRRequest.model_validate(record["recipe"])
    if a.seed is None or len(record["clips"]) != len(a.clips):
        raise ValueError("作品缺少完整编排，请先按原编排再生成。")
    for clip in a.clips:
        if (clip.kind == "whisper" and not clip.source_ids) or (clip.kind == "effect" and not clip.effect_source_id):
            raise ValueError("这份旧作品尚未保存完整原声，请先按原编排再生成，再进行 A/B 对比。")
        clip.regenerate_sentences = []
    b = a.model_copy(deep=True)
    changes = []

    def change(index: int, field: str, value):
        clip = b.clips[index]
        before = getattr(clip, field)
        if before != value:
            setattr(clip, field, value)
            changes.append({"clip_index": index, "field": field, "before": before, "after": value})

    for index, clip in enumerate(b.clips):
        if (options.axis == "spatial" and record["clips"][index].get("channels") == 1
                and not clip.follow_previous_motion):
            change(index, "spatial_mode", options.spatial_mode)
            if options.spatial_mode == "near_ear":
                change(index, "proximity", options.proximity)
        elif options.axis == "silence" and clip.kind == "whisper" and len(clip.source_ids) > 1:
            change(index, "sentence_gap_seconds", options.sentence_gap_seconds)
        elif options.axis == "effects" and clip.kind == "effect":
            change(index, "gain", clip.gain * options.effect_level)
    if not changes:
        raise ValueError("所选条件没有可比较的变化，请选择不同参数，或包含对应单声道、分句耳语或音效的作品。")
    # Keep effect clips even when muted, so later speech keeps exactly the same timing.
    a.title = f"{a.title[:76]} · A"
    b.title = f"{b.title[:76]} · B"
    return a, b, changes


def shared_peak_attenuation(records: list[dict], audio: list[bytes]) -> list[bytes]:
    """Apply the same safety gain to both versions; never normalize each version's RMS."""
    import soundfile as sf

    common = min(record["quality"]["peak_gain"] for record in records)
    result = []
    for record, data in zip(records, audio, strict=True):
        report = record["quality"]
        extra = common / report["peak_gain"]
        if extra < 1:
            samples, rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
            buffer = io.BytesIO()
            sf.write(buffer, samples * extra, rate, format="WAV", subtype=record["output_subtype"])
            data = buffer.getvalue()
            delta_db = float(20 * np.log10(extra))
            for key in ("sample_peak_dbfs", "oversampled_peak_dbfs", "rms_dbfs"):
                if report[key] is not None:
                    report[key] = round(report[key] + delta_db, 3)
        report["peak_gain"] = common
        report["attenuation_db"] = round(float(-20 * np.log10(common)), 2)
        result.append(data)
    return result
