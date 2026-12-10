"""Measured direction, continuous FIR history, offline comparison and readiness."""

import io
import json
import shutil
from unittest.mock import AsyncMock

import numpy as np
import pytest
import soundfile as sf
from scipy.signal import convolve

from core.asmr import hrtf as hrtf_module
from core.asmr.audio import MixClip, mix_clips, pan_trajectory
from core.asmr.hrtf import DATASET_DIR, hrtf_status, hrtf_stereo, load_hrtf
from core.asmr.models import ASMRClip, ASMRComparisonRequest, ASMRRequest
from core.asmr.service import ASMRService, load_config


@pytest.fixture
def config(tmp_path):
    config = load_config()
    config.update(storage_dir=str(tmp_path), master_gain=1, fade_seconds=0)
    return config


@pytest.mark.parametrize("side", [-1, 1])
def test_measured_side_arrives_earlier_and_stronger_without_circular_wrap(config, side):
    profile = load_hrtf(config | {"sample_rate": 44100})
    source = np.zeros(1000, dtype=np.float32)
    source[100] = 0.1
    result = hrtf_stereo(source, np.full(len(source), side), profile)
    near, far = (0, 1) if side < 0 else (1, 0)
    assert np.argmax(abs(result[:, near])) == 106
    assert np.argmax(abs(result[:, far])) == 143
    assert np.linalg.norm(result[:, near]) > 3 * np.linalg.norm(result[:, far])
    assert not result[:100].any() and not result[228:].any()


@pytest.mark.parametrize("pan", [-1, -0.47, 0, 0.38, 1])
def test_static_matches_full_reference_convolution_at_sample_precision(config, pan):
    profile = load_hrtf(config)
    source = np.random.default_rng(7).normal(0, 0.03, 9301).astype(np.float32)
    position = (pan + 1) * 18
    lower = min(int(position), 35)
    fraction = position - lower
    kernel = profile.filters[lower] * (1 - fraction) + profile.filters[lower + 1] * fraction
    reference = np.column_stack([convolve(source, kernel[:, ear])[:len(source)] for ear in range(2)])
    actual = hrtf_stereo(source, np.full(len(source), pan), profile)
    np.testing.assert_allclose(actual, reference, atol=1e-7)


def test_moving_interpolation_matches_samplewise_reference_and_is_block_independent(config, monkeypatch):
    profile = load_hrtf(config)
    source = np.random.default_rng(9).normal(0, 0.02, 8700).astype(np.float32)
    pan = pan_trajectory(len(source), -1, 1, "smooth")
    actual = hrtf_stereo(source, pan, profile)
    position = (pan.astype(np.float64) + 1) * 18
    lower = np.minimum(position.astype(int), 35)
    fraction = position - lower
    reference = np.zeros_like(actual)
    for direction, kernel in enumerate(profile.filters):
        weights = (lower == direction) * (1 - fraction) + (lower + 1 == direction) * fraction
        for ear in range(2):
            reference[:, ear] += convolve(source, kernel[:, ear])[:len(source)] * weights
    np.testing.assert_allclose(actual, reference, atol=1e-7)
    monkeypatch.setattr(hrtf_module, "BLOCK_FRAMES", 89)
    np.testing.assert_allclose(hrtf_stereo(source, pan, profile), actual, atol=1e-7)
    np.testing.assert_allclose(hrtf_stereo(source, -pan, profile), actual[:, ::-1], atol=1e-7)


@pytest.mark.parametrize("rate", [16000, 22050, 24000, 44100, 48000])
def test_rate_conversion_preserves_low_band_gain_and_silence(config, rate):
    profile = load_hrtf(config | {"sample_rate": rate})
    # Check transfer gain, rather than incorrectly treating HRIRs as waveforms.
    base = load_hrtf(config | {"sample_rate": 44100})
    def magnitude(kernel, sample_rate):
        return abs(np.sum(kernel * np.exp(-2j * np.pi * 500 * np.arange(len(kernel)) / sample_rate)))
    assert magnitude(profile.filters[18, :, 0], rate) == pytest.approx(
        magnitude(base.filters[18, :, 0], 44100), rel=0.035)
    for length in (0, 1, 31, rate // 2):
        rendered = hrtf_stereo(np.zeros(length, dtype=np.float32), np.zeros(length), profile)
        assert rendered.shape == (length, 2) and not rendered.any()
    assert profile.provenance()["max_discarded_tail_seconds"] < 0.003


def test_stereo_preserved_and_hrtf_metadata_only_for_processed_mono(config):
    source = np.random.default_rng(4).normal(0, 0.02, (1000, 2)).astype(np.float32)
    reference = mix_clips([MixClip(source, 0, 1, -1, 1)], config)
    report = {}
    # Stereo bypass even works without the optional dataset.
    actual = mix_clips([MixClip(source, 0, 1, -1, 1, spatial_mode="hrtf")],
                       config | {"hrtf": {"enabled": False}}, report=report)
    assert actual == reference and "hrtf" not in report
    report = {}
    mono = mix_clips([MixClip(source[:, :1], 0, 1, -1, 1, spatial_mode="hrtf")], config, report=report)
    assert report["hrtf"]["dataset"] == "mit-kemar-diffuse-horizontal-v1"
    assert sf.info(io.BytesIO(mono)).frames == 1000


@pytest.mark.parametrize("failure", ["missing_config", "disabled", "missing_data", "corrupt", "manifest"])
async def test_unavailable_fails_before_provider_and_old_modes_keep_working(config, tmp_path, failure):
    directory = tmp_path / "hrtf"
    shutil.copytree(DATASET_DIR, directory)
    config["hrtf"]["dataset_dir"] = str(directory)
    if failure == "missing_config":
        config.pop("hrtf")
    elif failure == "disabled":
        config["hrtf"]["enabled"] = False
    elif failure == "missing_data":
        (directory / "hrir.npy").unlink()
    elif failure == "corrupt":
        (directory / "hrir.npy").write_bytes(b"broken")
    else:
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        manifest["channels"] = ["right", "left"]
        (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    service = ASMRService(config)
    service.generate_clip = AsyncMock()
    body = ASMRRequest(clips=[ASMRClip(kind="effect", provider="procedural", spatial_mode="hrtf")])
    with pytest.raises(ValueError, match="HRTF"):
        await service.render(body)
    service.generate_clip.assert_not_awaited()
    status = service.capabilities()["hrtf"]
    assert not status["available"] and status["reason"]
    body.clips[0].spatial_mode = "pan"
    service.preflight(body, config)
    body.clips[0].spatial_mode = "near_ear"
    service.preflight(body, config)


async def test_offline_comparison_follows_anchor_replays_and_preserves_timing(config):
    service = ASMRService(config)
    # Freeze a locally generated source as a voice without a live TTS provider.
    source = (np.sin(np.arange(24000) * 0.05) * 0.03).astype(np.float32)[:, None]
    source_id = service._snapshot_source(source, config, "慢慢放松。")
    body = ASMRRequest(seed=18, clips=[
        ASMRClip(kind="whisper", provider="speech_studio", text="慢慢放松。", source_ids=[source_id],
                 spatial_mode="near_ear", pan_start=-0.8, pan_end=0.8),
        ASMRClip(kind="effect", provider="procedural", effect="brush", duration_seconds=0.5,
                 placement="under_previous", follow_previous_motion=True, gap_seconds=0.1),
    ])
    original = await service.render(body)
    service._generate_whisper_source = AsyncMock(wraps=service._generate_whisper_source)
    result = await service.compare(ASMRComparisonRequest(
        baseline_id=original["id"], axis="spatial", spatial_mode="hrtf"))
    a, b = result["a"], result["b"]
    assert a["hrtf"] is None and b["hrtf"]["data_sha256"] == load_hrtf(config).sha256
    assert a["duration_seconds"] == b["duration_seconds"]
    assert [clip["spatial_mode"] for clip in b["clips"]] == ["hrtf", "hrtf"]
    assert b["clips"][1]["motion_offset_seconds"] == pytest.approx(0.1)
    assert b["speech_cache"]["synthesized_segments"] == 0
    for ca, cb in zip(a["recipe"]["clips"], b["recipe"]["clips"], strict=True):
        assert ca.get("source_ids") == cb.get("source_ids")
        assert ca.get("effect_source_id") == cb.get("effect_source_id")
    assert service.audio_path(a["id"]).read_bytes() == service.audio_path(original["id"]).read_bytes()
    replay = await service.render(ASMRRequest.model_validate(b["recipe"]))
    assert service.audio_path(replay["id"]).read_bytes() == service.audio_path(b["id"]).read_bytes()
    assert hrtf_status(config)["available"]
