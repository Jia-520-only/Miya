"""Export diagnostics: calibration, quiet tails, offline reuse and final A/B levels."""

import hashlib
import io
import json
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI

from core.asmr.models import ASMRClip, ASMRComparisonRequest, ASMRFeedback, ASMRFeedbackMark, ASMRRequest
from core.asmr.quality import analyze_samples, analyze_wav, integrated_loudness, k_weighting
from core.asmr.service import ASMRService, load_config
from core.web_api.asmr_routes import ASMRRoutes


def sine(seconds=2, rate=48000, amplitude=0.1):
    time = np.arange(round(seconds * rate)) / rate
    return (amplitude * np.sin(2 * np.pi * 1000 * time)).astype(np.float32)[:, None]


def wav(samples, rate=48000, subtype="PCM_24"):
    output = io.BytesIO()
    sf.write(output, samples, rate, format="WAV", subtype=subtype)
    return output.getvalue()


def effect(**kwargs):
    return ASMRClip(**{"kind": "effect", "provider": "procedural", "effect": "brush",
                       "duration_seconds": 1, **kwargs})


@pytest.fixture
def service(tmp_path):
    config = load_config()
    config.update(storage_dir=str(tmp_path), sample_rate=48000, output_subtype="PCM_24")
    return ASMRService(config)


def client(service, host="127.0.0.1"):
    app = FastAPI()
    app.include_router(ASMRRoutes(service).get_router())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 20000)),
                            base_url="http://localhost", headers={"Origin": "miya-app://dist"})


def test_k_weighting_matches_standard_48k_coefficients():
    expected = np.array([
        [1.53512485958697, -2.69169618940638, 1.19839281085285, 1, -1.69065929318241, 0.73248077421585],
        [1, -2, 1, 1, -1.99004745483398, 0.99007225036621],
    ])
    np.testing.assert_allclose(k_weighting(48000), expected, atol=1e-12, rtol=0)


@pytest.mark.parametrize("rate", [16000, 22050, 24000, 44100, 48000])
def test_one_khz_calibration_and_stereo_energy_sum(rate):
    mono = sine(4, rate)
    value, status = integrated_loudness(mono, rate)
    # A -20 dBFS-amplitude 1 kHz sine measures approximately -23 LUFS.
    assert status == "measured" and abs(value - (-23)) < 0.15
    stereo, _ = integrated_loudness(np.repeat(mono, 2, axis=1), rate)
    assert abs(stereo - value - 3.01) < 0.02
    one_ear, _ = integrated_loudness(np.column_stack([mono[:, 0], np.zeros(len(mono))]), rate)
    assert one_ear == value


def test_relative_gate_ignores_long_quiet_bed_and_gain_remains_measurable():
    normal = sine(4)
    padded = np.concatenate([normal, sine(5, amplitude=0.0001)])
    reference, _ = integrated_loudness(normal, 48000)
    quiet, _ = integrated_loudness(padded, 48000)
    attenuated, _ = integrated_loudness(padded * 0.5, 48000)
    assert abs(quiet - reference) < 0.3
    assert abs(attenuated - quiet + 6.02) < 0.02


@pytest.mark.parametrize("samples,status", [(np.zeros((48000, 2)), "below_gate"),
                                            (sine(0.399), "too_short"),
                                            (sine(amplitude=1e-5), "below_gate")])
def test_unmeasurable_loudness_is_null_and_json_safe(samples, status):
    report = analyze_samples(samples, 48000)
    assert report["integrated_lufs"] is None and report["loudness_status"] == status
    json.dumps(report, allow_nan=False)


def test_four_hundred_ms_is_a_complete_block_but_not_padded_shorter_audio():
    assert integrated_loudness(sine(0.4), 48000)[1] == "measured"
    assert integrated_loudness(sine(0.4)[:-1], 48000)[1] == "too_short"


def test_final_quantized_wav_measured_without_mutation():
    source = sine(amplitude=0.012345)
    before = source.copy()
    encoded = wav(source, subtype="PCM_16")
    report = analyze_wav(encoded, {"quality": {"attenuation_db": 2.5, "peak_gain": 0.75}})
    decoded, _ = sf.read(io.BytesIO(encoded), dtype="float32", always_2d=True)
    assert report["sample_peak_dbfs"] == round(float(20 * np.log10(np.abs(decoded).max())), 2)
    assert report["measurement_basis"] == "exported_pcm" and report["attenuation_db"] == 2.5
    assert report["peak_gain"] == 0.75
    np.testing.assert_array_equal(source, before)


def test_silence_is_timed_and_quiet_breath_above_threshold_is_preserved():
    audio = np.concatenate([sine(1), np.zeros((48000, 1)), sine(1, amplitude=0.002)])
    before = audio.copy()
    report = analyze_samples(audio, 48000)
    quiet = [item for item in report["notices"] if item["code"] == "low_level_region"]
    assert len(quiet) == 1
    assert quiet[0]["severity"] == "info"
    assert quiet[0]["at_seconds"] == 1 and quiet[0]["end_seconds"] == 2
    assert report["low_level_seconds"] == 1
    np.testing.assert_array_equal(audio, before)


def test_one_silent_ear_and_opposite_phase_are_not_whole_track_silence():
    mono = sine()[:, 0]
    for audio in [np.column_stack([mono, -mono]), np.column_stack([mono, np.zeros(len(mono))])]:
        assert analyze_samples(audio, 48000)["low_level_seconds"] == 0


def test_partial_final_frame_is_counted_without_artificial_padding():
    report = analyze_samples(np.zeros((48005, 1)), 48000)
    assert report["duration_seconds"] == round(48005 / 48000, 6)
    assert report["low_level_fraction"] == 1
    assert report["notices"][0]["end_seconds"] == round(48005 / 48000, 3)


def test_spike_has_sample_position_and_soft_taps_are_not_flagged():
    source = sine(amplitude=0.005)
    source[48013, 0] = 0.65
    report = analyze_samples(source, 48000)
    spikes = [item for item in report["notices"] if item["code"] == "sudden_peak"]
    assert len(spikes) == 1 and abs(spikes[0]["at_seconds"] - 48013 / 48000) < 0.0001
    assert not any(item["code"] == "sudden_peak" for item in analyze_samples(sine(amplitude=0.04), 48000)["notices"])


def test_intersample_peak_is_distinct_from_sample_peak():
    audio = np.tile([0.8, 0.8, -0.8, -0.8], 12000).astype(np.float32)[:, None]
    report = analyze_samples(audio, 48000)
    assert report["true_peak_estimate_dbtp"] > report["sample_peak_dbfs"]
    assert report["peak_method"] == "polyphase_4x_estimate"
    assert any(item["code"] == "peak_over_zero" for item in report["notices"])


def test_duration_and_repeated_source_hints_respect_muted_effects():
    clips = [{"kind": "effect", "start_seconds": i, "duration_seconds": 0.5} for i in range(4)]
    recipe = [{"effect_source_id": "a" * 64, "gain": 1} for _ in clips]
    recipe[-1]["gain"] = 0
    report = analyze_samples(sine(4), 48000, {"clips": clips, "recipe": {"clips": recipe}, "duration_seconds": 9})
    repeated = next(item for item in report["notices"] if item["code"] == "repeated_effect")
    assert repeated["count"] == 3 and repeated["clip_indices"] == [0, 1, 2]
    assert any(item["code"] == "duration_mismatch" for item in report["notices"])
    recipe[0]["gain"] = 0
    report = analyze_samples(sine(4), 48000, {"clips": clips, "recipe": {"clips": recipe}})
    assert not any(item["code"] == "repeated_effect" for item in report["notices"])


def test_silent_and_implausible_sentences_refer_to_actual_sentence_times():
    record = {"clips": [{"kind": "whisper", "start_seconds": 1, "duration_seconds": 1,
                         "sentences": [{"text": "这一句很长但是音频太短了。", "start_seconds": 0,
                                        "duration_seconds": 0.1, "silent": False},
                                       {"text": "第二句。", "start_seconds": 0.5,
                                        "duration_seconds": 0.5, "silent": True}]}]}
    notices = analyze_samples(sine(2), 48000, record)["notices"]
    assert next(item for item in notices if item["code"] == "speech_duration")["at_seconds"] == 1
    assert next(item for item in notices if item["code"] == "silent_voice")["at_seconds"] == 1.5


@pytest.mark.parametrize("samples,rate", [(np.zeros((0, 1)), 48000), (np.zeros((20, 3)), 48000),
                                          (np.zeros((20, 1)), 7999), (np.array([[np.nan]]), 48000)])
def test_invalid_measurements_are_rejected(samples, rate):
    with pytest.raises(ValueError):
        analyze_samples(samples, rate)


async def test_render_has_diagnostics_and_backfill_preserves_audio_recipe_and_feedback(service):
    record = await service.render(ASMRRequest(clips=[effect()]))
    assert record["quality"]["analysis_version"] == 1
    path = service.audio_path(record["id"])
    original = path.read_bytes()
    metadata = path.with_suffix(".json").read_bytes()
    service.save_feedback(record["id"], ASMRFeedback(comfort=5))
    service.add_feedback_mark(record["id"], ASMRFeedbackMark(at_seconds=0.3, note="保留这个动作"))
    feedback = path.with_suffix(".feedback.json").read_bytes()
    marks = path.with_suffix(".marks.json").read_bytes()
    service.generate_clip = AsyncMock(side_effect=AssertionError("No provider requests for diagnostics"))
    async with client(service) as api:
        response = await api.post(f"/api/asmr/renders/{record['id']}/quality")
        assert response.status_code == 200
        quality = response.json()
        assert service.render_record(record["id"])["quality"] == quality
        assert (await api.post("/api/asmr/renders/missing/quality")).status_code == 404
    assert path.read_bytes() == original and path.with_suffix(".json").read_bytes() == metadata
    assert path.with_suffix(".feedback.json").read_bytes() == feedback
    assert path.with_suffix(".marks.json").read_bytes() == marks
    saved = json.loads(path.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert saved["audio_sha256"] == hashlib.sha256(original).hexdigest()
    assert service.history()[0]["quality"] == quality
    service.generate_clip.assert_not_awaited()


def test_notice_limit_prioritizes_review_and_retains_total_count():
    record = {"clips": [{"kind": "whisper", "start_seconds": 0, "duration_seconds": 2,
                         "sentences": [{"silent": True, "start_seconds": i / 100,
                                        "duration_seconds": 0.01} for i in range(105)]}]}
    report = analyze_samples(np.zeros((96000, 1)), 48000, record)
    assert report["notice_count"] == 106 and report["notices_truncated"]
    assert len(report["notices"]) == 100
    assert all(item["severity"] == "review" for item in report["notices"])


async def test_changed_wav_invalidates_saved_backfill_and_bad_sidecar_is_ignored(service):
    record = await service.render(ASMRRequest(clips=[effect()]))
    quality = service.analyze_render(record["id"])
    path = service.audio_path(record["id"])
    saved_path = path.with_suffix(".quality.json")
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    saved["quality"]["integrated_lufs"] = -99
    saved_path.write_text(json.dumps(saved), encoding="utf-8")
    assert service.render_record(record["id"])["quality"]["integrated_lufs"] == -99
    path.write_bytes(wav(sine(0.5)))
    assert service.render_record(record["id"])["quality"] == record["quality"]
    saved_path.write_text("broken", encoding="utf-8")
    assert service.render_record(record["id"])["quality"] == record["quality"]
    assert service.analyze_render(record["id"])["duration_seconds"] != quality["duration_seconds"]


async def test_corrupt_audio_does_not_overwrite_previous_diagnostics(service):
    record = await service.render(ASMRRequest(clips=[effect()]))
    service.analyze_render(record["id"])
    path = service.audio_path(record["id"])
    cached = path.with_suffix(".quality.json").read_bytes()
    path.write_bytes(b"broken wave")
    async with client(service) as api:
        assert (await api.post(f"/api/asmr/renders/{record['id']}/quality")).status_code == 422
    assert path.with_suffix(".quality.json").read_bytes() == cached


async def test_quality_endpoint_rejects_remote_access(service):
    async with client(service, host="198.51.100.3") as api:
        assert (await api.post(f"/api/asmr/renders/{'a' * 32}/quality")).status_code == 403


async def test_loop_provenance_survives_deleted_sample_and_offline_comparison(service):
    sample = await service.import_sample(wav(sine(0.2)), "短动作")
    record = await service.render(ASMRRequest(clips=[effect(provider="local_sample", sample_id=sample["id"],
                                                          duration_seconds=1)]))
    hints = record["quality"]["notices"]
    assert any(item["code"] == "sample_loop" and item["count"] >= 3 for item in hints)
    service.sample_path(sample["id"], service.config()).unlink()
    group = await service.compare(ASMRComparisonRequest(baseline_id=record["id"], axis="effects", effect_level=0))
    assert any(item["code"] == "sample_loop" for item in group["a"]["quality"]["notices"])
    assert not any(item["code"] == "sample_loop" for item in group["b"]["quality"]["notices"])
    for variant in ("a", "b"):
        version = group[variant]
        measured = analyze_wav(service.audio_path(version["id"]).read_bytes(), version)
        assert version["quality"] == measured


async def test_ab_loudness_is_measured_after_shared_attenuation(service):
    sample = await service.import_sample(wav(sine(1, amplitude=0.95)), "峰值来源")
    clips = [effect(provider="local_sample", sample_id=sample["id"], gain=1, gap_seconds=0,
                    start_seconds=0) for _ in range(3)]
    record = await service.render(ASMRRequest(clips=clips))
    group = await service.compare(ASMRComparisonRequest(baseline_id=record["id"], axis="effects", effect_level=0.4))
    a, b = group["a"], group["b"]
    assert a["quality"]["attenuation_db"] > 0
    assert a["quality"]["peak_gain"] == b["quality"]["peak_gain"]
    assert abs(b["quality"]["integrated_lufs"] - a["quality"]["integrated_lufs"] - 20 * np.log10(0.4)) < 0.03
    for version in [a, b]:
        assert version["quality"] == analyze_wav(service.audio_path(version["id"]).read_bytes(), version)
