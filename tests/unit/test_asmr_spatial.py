"""Near-ear cue direction, smooth movement, source preservation and API contracts."""

import io
from unittest.mock import AsyncMock

import numpy as np
import pytest
import soundfile as sf
from pydantic import ValidationError

from core.asmr.audio import (
    MixClip, _fractional_delay, control_detail, mix_clips, near_ear_proximity, near_ear_stereo, pan_trajectory,
)
from core.asmr.models import ASMRClip, ASMRRequest
from core.asmr.service import ASMRService, load_config


@pytest.fixture
def config(tmp_path):
    config = load_config()
    config.update(storage_dir=str(tmp_path), master_gain=1, fade_seconds=0)
    return config


def test_fractional_delay_retains_identity_and_has_no_circular_wrap():
    source = np.random.default_rng(8).normal(size=140000).astype(np.float32)
    np.testing.assert_array_equal(_fractional_delay(source, np.zeros(len(source))), source)
    delayed = _fractional_delay(source, np.full(len(source), 29.0))
    np.testing.assert_array_equal(delayed[:29], np.zeros(29))
    np.testing.assert_array_equal(delayed[29:], source[:-29])


@pytest.mark.parametrize("side", [-1, 1])
def test_near_ear_arrives_first_at_near_side_without_muting_far_ear(config, side):
    settings = config["near_ear"] | {"shadow_mix": 0, "approach_seconds": 0, "withdraw_seconds": 0}
    source = np.zeros(4800, dtype=np.float32)
    source[1000] = 0.1
    result = near_ear_stereo(source, np.full(len(source), side), 48000, 1, settings)
    near, far = (0, 1) if side < 0 else (1, 0)
    assert np.argmax(abs(result[:, near])) == 1000
    assert abs(np.argmax(abs(result[:, far])) - 1000 - 48000 * settings["max_itd_ms"] / 1000) < 1
    assert 0 < np.linalg.norm(result[:, far]) < np.linalg.norm(result[:, near])
    assert not result[:997].any()


def test_mirrored_movement_swaps_channels_exactly(config):
    source = np.random.default_rng(4).normal(0, 0.03, 96000).astype(np.float32)
    pan = pan_trajectory(len(source), -0.9, 0.9, "linger")
    left = near_ear_stereo(source, pan, 48000, 0.9, config["near_ear"])
    right = near_ear_stereo(source, -pan, 48000, 0.9, config["near_ear"])
    np.testing.assert_allclose(left, right[:, ::-1], atol=2e-8)


def test_far_ear_shadow_is_frequency_dependent(config):
    settings = config["near_ear"] | {"max_itd_ms": 0, "approach_seconds": 0, "withdraw_seconds": 0}
    ratios = []
    t = np.arange(48000) / 48000
    for frequency in (250, 8000):
        source = (np.sin(2 * np.pi * frequency * t) * 0.1).astype(np.float32)
        rendered = near_ear_stereo(source, np.full(len(source), -0.9), 48000, 1, settings)[1000:]
        rms = np.sqrt(np.mean(rendered**2, axis=0))
        ratios.append(rms[1] / rms[0])
    assert ratios[1] < ratios[0] * 0.6


def test_approach_retreat_and_crossing_are_continuous_and_do_not_boost(config):
    settings = config["near_ear"] | {"shadow_mix": 0, "max_itd_ms": 0}
    source = np.full(480000, 0.1, dtype=np.float32)
    pan = pan_trajectory(len(source), -0.9, 0.9, "linger")
    output = near_ear_stereo(source, pan, 48000, 1, settings)
    level = np.linalg.norm(output, axis=1)
    assert level.max() <= 0.1 + 1e-7
    assert level[48000] > level[0] * 1.5
    assert level[48000] > level[len(source) // 2] * 1.2
    assert level[-48000] > level[-1] * 1.5
    assert np.max(abs(np.diff(output, axis=0))) < 1e-5


def test_proximity_changes_level_without_hard_pan_or_excessive_gain(config):
    source = np.ones(4800, dtype=np.float32) * 0.1
    pan = np.zeros(len(source))
    near = near_ear_stereo(source, pan, 48000, 1, config["near_ear"])
    far = near_ear_stereo(source, pan, 48000, 0, config["near_ear"])
    assert np.linalg.norm(near) > np.linalg.norm(far)
    np.testing.assert_array_equal(near[:, 0], near[:, 1])


def test_stereo_source_bypasses_near_ear_and_retains_relative_timing(config):
    source = np.zeros((4800, 2), dtype=np.float32)
    source[1000, 0], source[1021, 1] = 0.1, 0.08
    reference = mix_clips([MixClip(source, 0, 1, 0, 0)], config)
    processed = mix_clips([MixClip(source, 0, 1, -1, 1, spatial_mode="near_ear")], config)
    assert processed == reference


def test_followed_motion_matches_voice_time_and_holds_after_ending():
    voice = pan_trajectory(96000, -0.8, 0.8, "linger")
    effect = pan_trajectory(120000, -0.8, 0.8, "linger", motion_length=96000, motion_offset=12000)
    np.testing.assert_allclose(effect[:84000], voice[12000:], atol=2e-7)
    np.testing.assert_allclose(effect[84000:], 0.8)


def test_followed_near_ear_uses_the_same_global_approach_and_crossing(config):
    rate = 48000
    voice_pan = pan_trajectory(96000, -0.8, 0.8, "smooth")
    effect_pan = pan_trajectory(48000, -0.8, 0.8, "smooth", motion_length=96000, motion_offset=12000)
    voice_close = near_ear_proximity(voice_pan, rate, 0.9, config["near_ear"], motion_start=-0.8, motion_end=0.8)
    effect_close = near_ear_proximity(
        effect_pan, rate, 0.9, config["near_ear"], motion_length=96000, motion_offset=12000,
        motion_start=-0.8, motion_end=0.8,
    )
    np.testing.assert_allclose(effect_close, voice_close[12000:60000], atol=1e-7)


async def test_follow_motion_uses_actual_generated_voice_duration(config):
    service = ASMRService(config)

    async def generate(clip, cfg):
        return np.full((48000 * (2 if clip.kind == "whisper" else 3), 1), 0.02, dtype=np.float32)

    service.generate_clip = generate
    request = ASMRRequest(clips=[
        ASMRClip(kind="whisper", provider="speech_studio", text="慢慢靠近", pan_start=-0.9, pan_end=0.9,
                 spatial_mode="near_ear", proximity=0.95, pan_curve="linger"),
        ASMRClip(kind="effect", provider="procedural", effect="brush", placement="under_previous",
                 follow_previous_motion=True, gap_seconds=0.25, duration_seconds=3),
    ])
    record = await service.render(request)
    effect = record["clips"][1]
    assert effect["motion_duration_seconds"] == 2
    assert effect["motion_offset_seconds"] == 0.25
    assert (effect["pan_start"], effect["pan_end"]) == (-0.9, 0.9)
    assert effect["spatial_mode"] == "near_ear" and effect["proximity"] == 0.95
    second = await service.render(ASMRRequest.model_validate(record["recipe"]))
    assert service.audio_path(second["id"]).read_bytes() == service.audio_path(record["id"]).read_bytes()
    data, rate = sf.read(io.BytesIO(service.audio_path(record["id"]).read_bytes()))
    assert rate == 48000 and np.isfinite(data).all()


async def test_missing_spatial_profile_fails_before_any_provider_call(config):
    config.pop("near_ear")
    service = ASMRService(config)
    service.generate_clip = AsyncMock()
    with pytest.raises(ValueError, match="near_ear"):
        await service.render(ASMRRequest(clips=[
            ASMRClip(kind="effect", provider="procedural", spatial_mode="near_ear"),
        ]))
    service.generate_clip.assert_not_awaited()


async def test_sentence_gap_motion_holds_each_side_then_crosses_during_silence(config):
    service = ASMRService(config)

    async def generate(clip, cfg):
        service._speech_segment_info.extend([
            {"text": "第一句。", "silent": False, "source_id": "a" * 64, "duration_seconds": 1.0},
            {"text": "第二句。", "silent": False, "source_id": "b" * 64, "duration_seconds": 1.5},
            {"text": "第三句。", "silent": False, "source_id": "c" * 64, "duration_seconds": 0.75},
        ])
        return np.full((int(3.9 * cfg["sample_rate"]), 1), 0.01, dtype=np.float32)

    service.generate_clip = generate
    request = ASMRRequest(clips=[ASMRClip(
        kind="whisper", provider="speech_studio", text="第一句。第二句。第三句。", phrasing="sentences",
        sentence_gap_seconds=0.65, sentence_motion="sentence_gaps", pan_start=-0.7, pan_end=0.7,
    )])
    rendered = await service.render(request)
    points = rendered["clips"][0]["motion_points"]
    assert points == [(0.0, -0.7), (1.0, -0.7), (1.65, 0.7), (3.15, 0.7), (3.8, -0.7), (4.55, -0.7)]
    assert rendered["clips"][0]["sentences"][1]["start_seconds"] == 1.65


def test_detail_control_only_reduces_loud_excess_and_preserves_silence(config):
    rate = config["sample_rate"]
    t = np.arange(rate) / rate
    settings = config["detail_control"]
    quiet = (0.001 * np.sin(2 * np.pi * 7000 * t)).astype(np.float32)[:, None]
    quiet_out, quiet_report = control_detail(quiet, rate, settings)
    np.testing.assert_array_equal(quiet_out, quiet)
    assert quiet_report["max_high_band_reduction_db"] == 0

    loud = (0.2 * np.sin(2 * np.pi * 7000 * t)).astype(np.float32)[:, None]
    loud[10000:12000] = 0
    output, report = control_detail(loud, rate, settings)
    assert np.sqrt(np.mean(output**2)) < np.sqrt(np.mean(loud**2))
    assert report["max_high_band_reduction_db"] <= settings["max_reduction_db"]
    np.testing.assert_array_equal(output[10000:12000], 0)
    assert len(output) == len(loud)


@pytest.mark.parametrize("kwargs", [{"proximity": -0.1}, {"proximity": 1.1}, {"proximity": float("nan")},
                                   {"spatial_mode": "unsupported"}, {"follow_previous_motion": True}])
def test_invalid_spatial_contract(kwargs):
    with pytest.raises(ValidationError):
        ASMRClip(kind="effect", provider="procedural", **kwargs)


def test_old_recipe_retains_pan_default_and_can_use_old_config(config):
    config.pop("near_ear")
    clip = ASMRClip(kind="effect", provider="procedural")
    assert clip.spatial_mode == "pan" and not clip.follow_previous_motion
    audio = mix_clips([MixClip(np.zeros((480, 1)), 0, 1, 0, 0)], config)
    assert sf.info(io.BytesIO(audio)).frames == 480
