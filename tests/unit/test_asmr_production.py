"""Signal-level fidelity, reproducible arrangements and listening feedback."""

import asyncio
import io
import json
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI
from scipy.signal import resample_poly

from core.asmr import service as service_module
from core.asmr.audio import MixClip, decode_audio, mix_clips, oversampled_peak, pan_trajectory, procedural_effect
from core.asmr.models import ASMRClip, ASMRRequest, ASMRSessionRequest
from core.asmr.service import ASMRService, load_config
from core.web_api.asmr_routes import ASMRRoutes


def wav(samples, rate=48000, subtype="PCM_24"):
    buffer = io.BytesIO()
    sf.write(buffer, samples, rate, format="WAV", subtype=subtype)
    return buffer.getvalue()


@pytest.fixture
def service(tmp_path, monkeypatch):
    config = load_config()
    config.update(storage_dir=str(tmp_path), sample_rate=48000, output_subtype="PCM_24", peak_oversample=4)
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "")
    return ASMRService(config)


def effect(**kwargs):
    return ASMRClip(**{"kind": "effect", "provider": "procedural", "effect": "brush", "duration_seconds": 1, **kwargs})


def client(service, host="127.0.0.1"):
    app = FastAPI()
    app.include_router(ASMRRoutes(service).get_router())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 20000)),
        base_url="http://localhost",
        headers={"Origin": "miya-app://dist"},
    )


def test_decimation_rejects_ultrasonic_alias_without_losing_voice_band():
    t = np.arange(48000) / 48000
    source = np.column_stack([0.2 * np.sin(2 * np.pi * f * t) for f in [18000, 1000]])
    converted = decode_audio(wav(source, subtype="FLOAT"), 24000, 2)
    rms = np.sqrt(np.mean(converted[100:-100] ** 2, axis=0))
    assert rms[0] < 0.0001  # An unfiltered decimator produces RMS 0.141 here.
    assert abs(rms[1] - 0.2 / np.sqrt(2)) < 0.001


def test_fractional_resampling_preserves_stereo_timing():
    source = np.zeros((44101, 2), dtype=np.float32)
    source[22050, :] = 0.5
    result = decode_audio(wav(source, 44100), 48000, 2)
    assert result.shape == (round(44101 * 48000 / 44100), 2)
    np.testing.assert_array_equal(result[:, 0], result[:, 1])
    assert np.argmax(result[:, 0]) == 24000


async def test_import_keeps_exact_master_bytes_and_native_metadata(service):
    t = np.arange(96000) / 96000
    source = np.column_stack([0.1 * np.sin(2 * np.pi * 18000 * t), np.zeros_like(t)])
    original = wav(source, 96000)
    record = await service.import_sample(original, "高频刷毛")
    assert record["sample_rate"] == 96000 and record["subtype"] == "PCM_24"
    assert record["channels"] == 2
    assert service.sample_path(record["id"], service.config()).read_bytes() == original
    item = service.capabilities()["samples"][0]
    assert item["sample_rate"] == 96000 and item["channels"] == 2
    audio = await service.generate_clip(effect(provider="local_sample", sample_id=record["id"]), service.config())
    assert audio.shape == (48000, 2)
    assert np.sqrt(np.mean(audio[100:-100, 0] ** 2)) > 0.06
    assert not audio[:, 1].any()


async def test_sample_audio_and_metadata_routes_preserve_contract(service):
    original = wav(np.column_stack([np.ones(4800) * 0.05, np.zeros(4800)]))
    sample = await service.import_sample(original, "可编辑素材")
    async with client(service) as api:
        audio_response = await api.get(f"/api/asmr/samples/{sample['id']}/audio")
        assert audio_response.status_code == 200
        assert audio_response.headers["content-type"].startswith("audio/wav")
        assert audio_response.content == original
        metadata_response = await api.put(
            f"/api/asmr/samples/{sample['id']}/metadata",
            json={
                "material": "软刷",
                "action": "慢慢扫过",
                "spatial_type": "stereo",
                "source": "本地录音",
                "license": "自有素材",
            },
        )
        assert metadata_response.status_code == 200
        assert metadata_response.json()["spatial_type"] == "stereo"
        assert (await api.put(
            f"/api/asmr/samples/{sample['id']}/metadata",
            json={"spatial_type": "mono_dry"},
        )).status_code == 422
        assert (await api.get("/api/asmr/samples/missing/audio")).status_code == 404


def test_linger_motion_has_stable_ends_and_continuous_middle():
    curve = pan_trajectory(1001, -0.8, 0.8, "linger")
    np.testing.assert_allclose(curve[:250], -0.8)
    np.testing.assert_allclose(curve[-250:], 0.8)
    assert abs(curve[500]) < 0.0001
    assert np.min(np.diff(curve)) >= 0
    assert np.max(np.diff(curve)) < 0.005


def test_binaural_preservation_ignores_additional_pan(service):
    t = np.arange(48000) / 48000
    source = np.column_stack([np.sin(2 * np.pi * 300 * t) * 0.2, np.sin(2 * np.pi * 800 * t) * 0.04])
    config = service.config()
    config["fade_seconds"] = 0
    reference = mix_clips([MixClip(source, 0, 1, 0, 0)], config)
    preserved = mix_clips([MixClip(source, 0, 1, -1, 1, "linger", "preserve")], config)
    balanced = mix_clips([MixClip(source, 0, 1, -1, 1, "linger", "balance")], config)
    assert preserved == reference
    assert balanced != reference


def test_intersample_estimator_agrees_across_block_boundaries():
    rng = np.random.default_rng(5)
    signal = rng.uniform(-0.8, 0.8, (140000, 2)).astype(np.float32)
    reference = np.max(np.abs(resample_poly(signal, 4, 1, axis=0)))
    assert abs(oversampled_peak(signal) - reference) < 1e-6


def test_24_bit_export_reports_and_reduces_intersample_peaks(service):
    config = service.config()
    config.update(master_gain=1, fade_seconds=0)
    source = np.tile([0.8, 0.8, -0.8, -0.8], 12000).astype(np.float32)[:, None]
    report = {}
    audio = mix_clips([MixClip(source, 0, 1, -1, -1)], config, report=report)
    info = sf.info(io.BytesIO(audio))
    assert info.samplerate == 48000 and info.subtype == "PCM_24" and info.channels == 2
    result, _ = sf.read(io.BytesIO(audio), dtype="float32", always_2d=True)
    assert oversampled_peak(result) <= config["peak_ceiling"] + 1e-6
    assert report["attenuation_db"] > 0
    assert report["oversampled_peak_dbfs"] > report["sample_peak_dbfs"]
    assert report["peak_method"] == "polyphase_4x_estimate"


def test_silent_quality_report_is_json_safe(service):
    report = {}
    mix_clips([MixClip(np.zeros((4800, 1), dtype=np.float32), 0, 1, 0, 0)], service.config(), report=report)
    assert report["rms_dbfs"] is None and report["oversampled_peak_dbfs"] is None
    json.dumps(report, allow_nan=False)


@pytest.mark.parametrize("rate", [16000, 48000])
@pytest.mark.parametrize("kind", ["tap", "brush", "rub"])
def test_procedural_variation_reproduces_without_periodic_repetition(rate, kind):
    first = procedural_effect(kind, 3, rate, seed=5)
    second = procedural_effect(kind, 3, rate, seed=5)
    different = procedural_effect(kind, 3, rate, seed=6)
    np.testing.assert_array_equal(first, second)
    assert not np.array_equal(first, different)
    assert np.isfinite(first).all() and abs(first).max() < 1
    assert not np.array_equal(first[:rate], first[rate : 2 * rate])


async def test_saved_recipe_reproduces_local_audio_and_retains_seed(service):
    first = await service.render(ASMRRequest(clips=[effect(), effect(effect="tap")]))
    recipe = ASMRRequest.model_validate(first["recipe"])
    second = await service.render(recipe)
    assert first["seed"] == second["seed"]
    assert first["quality"] == second["quality"]
    assert service.audio_path(first["id"]).read_bytes() == service.audio_path(second["id"]).read_bytes()
    assert recipe.clips[0].seed != recipe.clips[1].seed


async def test_sample_variant_choice_and_crop_are_repeatable(service):
    a = await service.import_sample(wav(np.linspace(0.02, 0.2, 144000)), "动作 A")
    b = await service.import_sample(wav(np.linspace(-0.02, -0.2, 144000)), "动作 B")
    clip = effect(provider="local_sample", sample_id=a["id"], sample_variants=[b["id"]], vary=True, seed=5)
    first = await service.generate_clip(clip, service.config())
    np.testing.assert_array_equal(first, await service.generate_clip(clip, service.config()))
    outputs = [
        await service.generate_clip(clip.model_copy(update={"seed": seed}), service.config()) for seed in range(8)
    ]
    assert any(item.mean() > 0 for item in outputs) and any(item.mean() < 0 for item in outputs)
    assert len({round(float(item.mean()), 4) for item in outputs}) > 2


async def test_underlay_anchors_to_real_voice_start_and_next_pair_waits(service):
    async def generate(clip, config):
        return np.ones((config["sample_rate"] * (2 if clip.kind == "whisper" else 3), 1), dtype=np.float32) * 0.1

    service.generate_clip = generate
    result = await service.render(
        ASMRRequest(
            clips=[
                ASMRClip(kind="whisper", provider="speech_studio", text="第一句", gap_seconds=0.5),
                effect(duration_seconds=3, placement="under_previous", gap_seconds=0, gain=0.2),
                ASMRClip(kind="whisper", provider="speech_studio", text="第二句", gap_seconds=1),
            ]
        )
    )
    assert [clip["start_seconds"] for clip in result["clips"]] == [0.5, 0.5, 4.5]
    assert result["duration_seconds"] == 6.5
    assert result["quality"]["rms_dbfs"] is not None


def test_session_blocks_use_requested_duration_and_keep_underlay_pairs_together():
    request = ASMRSessionRequest(
        block_duration_seconds=35,
        clips=[
            ASMRClip(kind="whisper", provider="speech_studio", text="先陪你缓一缓。"),
            effect(duration_seconds=18, placement="under_previous"),
            effect(duration_seconds=12),
            effect(duration_seconds=12),
        ],
    )
    blocks = ASMRService._session_blocks(request)
    assert len(blocks) == 2
    assert [clip.placement for clip in blocks[0][:2]] == ["after", "under_previous"]
    assert len(blocks[0]) == 3


def test_session_accepts_minutes_long_fade_from_scene_start():
    request = ASMRSessionRequest(
        clips=[effect()],
        max_duration_seconds=1200,
        fade_after_seconds=0,
        fade_duration_seconds=1200,
    )
    assert request.fade_after_seconds == 0
    assert request.fade_duration_seconds == 1200


async def test_session_streams_ready_chunks_and_stops_at_requested_duration(service, monkeypatch):
    saved = []

    async def render_block(request, config):
        return ({"id": f"render-{len(saved)}", "duration_seconds": 10}, b"audio")

    def save(record, audio, config):
        saved.append(record["id"])

    monkeypatch.setattr(service, "_render", render_block)
    monkeypatch.setattr(service, "_save", save)
    request = ASMRSessionRequest(
        max_duration_seconds=60,
        block_duration_seconds=30,
        clips=[effect(duration_seconds=30), effect(duration_seconds=30)],
    )
    created = await service.start_session(request)
    await service._session_tasks[created["id"]]
    result = service.session(created["id"])
    assert result["status"] == "complete"
    assert result["ready_blocks"] == 6
    assert result["duration_seconds"] == 60
    assert len(saved) == 6


async def test_session_handles_maximum_title_and_seed_across_blocks(service, monkeypatch):
    seeds = []

    async def render_block(request, config):
        seeds.append(request.seed)
        return ({"id": str(len(seeds)), "duration_seconds": 35}, b"audio")

    monkeypatch.setattr(service, "_render", render_block)
    monkeypatch.setattr(service, "_save", lambda record, audio, config: None)
    created = await service.start_session(ASMRSessionRequest(
        title="陪" * 80, seed=4294967295, max_duration_seconds=60, clips=[effect()],
    ))
    await service._session_tasks[created["id"]]
    result = service.session(created["id"])
    assert result["status"] == "complete"
    assert seeds == [4294967295, 0]
    assert result["total_blocks"] == result["ready_blocks"] == 2


async def test_session_can_be_cancelled_before_background_task_starts(service):
    created = await service.start_session(ASMRSessionRequest(clips=[effect()]))
    result = await service.cancel_session(created["id"])
    assert result["status"] == "cancelled"
    assert created["id"] not in service._session_tasks
    assert created["id"] not in service._session_cancel
    assert service._active_session_id is None


async def test_cancelling_session_keeps_ready_chunks_and_releases_render_lock(service, monkeypatch):
    render_count = 0
    second_block_started = asyncio.Event()

    async def render_block(request, config):
        nonlocal render_count
        render_count += 1
        if render_count == 2:
            second_block_started.set()
            await asyncio.Event().wait()
        return ({"id": f"render-{render_count}", "duration_seconds": 30}, b"audio")

    monkeypatch.setattr(service, "_render", render_block)
    monkeypatch.setattr(service, "_save", lambda record, audio, config: None)
    request = ASMRSessionRequest(
        max_duration_seconds=120,
        block_duration_seconds=30,
        clips=[effect(duration_seconds=30), effect(duration_seconds=30)],
    )
    created = await service.start_session(request)
    await second_block_started.wait()

    result = await service.cancel_session(created["id"])

    assert result["status"] == "cancelled"
    assert result["ready_blocks"] == 1
    assert service._active_session_id is None
    assert not service._busy.locked()


async def test_invalid_underlay_preflight_avoids_any_generation(service):
    service.generate_clip = AsyncMock()
    with pytest.raises(ValueError, match="耳语"):
        await service.render(ASMRRequest(clips=[effect(placement="under_previous")]))
    service.generate_clip.assert_not_awaited()


async def test_missing_variant_is_checked_before_cloud_call(service, monkeypatch):
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "key")
    item = await service.import_sample(wav(np.ones(48000) * 0.1), "可用素材")
    service.generate_clip = AsyncMock()
    with pytest.raises(ValueError, match="素材"):
        await service.render(
            ASMRRequest(
                clips=[
                    effect(provider="elevenlabs"),
                    effect(
                        provider="local_sample",
                        sample_id=item["id"],
                        sample_variants=["missing"],
                        vary=True,
                    ),
                ]
            )
        )
    service.generate_clip.assert_not_awaited()


async def test_feedback_roundtrip_and_restart_preserves_separate_scores(service):
    result = await service.render(ASMRRequest(clips=[effect()]))
    async with client(service) as api:
        path = f"/api/asmr/renders/{result['id']}/feedback"
        assert (await api.put(path, json={"comfort": 5, "tingles": 2, "note": "喜欢留白"})).status_code == 200
        assert (await api.put(path, json={"comfort": 0, "tingles": 2})).status_code == 422
        assert (await api.put(path, json={"comfort": 5, "tingles": 6})).status_code == 422
        assert (
            await api.put("/api/asmr/renders/missing/feedback", json={"comfort": 3, "tingles": 3})
        ).status_code == 404
    restored = ASMRService(service.config()).history()
    assert len(restored) == 1
    assert restored[0]["feedback"] == {"comfort": 5, "tingles": 2, "note": "喜欢留白"}
    async with client(service, host="192.168.1.5") as api:
        assert (await api.put(path, json={"comfort": 1, "tingles": 1})).status_code == 403


async def test_local_speech_speed_forwarded_without_modifying_reference(service, monkeypatch):
    from core.tts import speech_studio

    generate = AsyncMock(return_value=wav(np.ones(48000) * 0.1))
    monkeypatch.setattr(speech_studio, "synthesize_audio", generate)
    await service.generate_clip(
        ASMRClip(kind="whisper", provider="speech_studio", text="慢慢来", speed=0.75), service.config()
    )
    assert generate.call_args.kwargs["speed"] == 0.75
    assert generate.call_args.kwargs["whisper"] is True
