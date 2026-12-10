"""ASMR boundaries, stereo behavior, provider routing and local desktop delivery."""

import io
import wave
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from core.asmr import service as service_module
from core.asmr.audio import decode_audio, mix_clips, procedural_effect
from core.asmr.models import ASMRClip, ASMRRequest
from core.asmr.service import ASMRService, load_config
from core.web_api.asmr_routes import ASMRRoutes


def wav_bytes(samples, rate=24000):
    if samples.ndim == 1:
        samples = samples[:, None]
    stream = io.BytesIO()
    with wave.open(stream, "wb") as wav:
        wav.setnchannels(samples.shape[1])
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return stream.getvalue()


@pytest.fixture
def service(tmp_path, monkeypatch):
    config = load_config()
    # Keep the original 24 kHz contract covered alongside production's 48 kHz mode.
    config.update(sample_rate=24000, output_subtype="PCM_16")
    config["storage_dir"] = str(tmp_path)
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "")
    return ASMRService(config)


def request_clip(**overrides):
    values = {"kind": "effect", "provider": "procedural", "effect": "tap", "duration_seconds": 1}
    return ASMRClip(**{**values, **overrides})


def test_workbench_exposes_distinct_delivery_profiles(service):
    profiles = service.capabilities()["defaults"]["delivery_profiles"]
    by_id = {item["id"]: item for item in profiles}
    assert {"custom", "natural", "breath", "soft", "companion", "alternating", "sleep"} <= by_id.keys()
    assert by_id["natural"]["phrasing"] == "continuous"
    assert by_id["breath"]["sentence_gap_seconds"] < by_id["companion"]["sentence_gap_seconds"]
    assert by_id["alternating"]["sentence_motion"] == "sentence_gaps"
    assert by_id["sleep"]["speed"] < by_id["companion"]["speed"]


def client(service, host="127.0.0.1", origin="miya-app://dist"):
    app = FastAPI()
    app.include_router(ASMRRoutes(service).get_router())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 20000)),
        base_url="http://localhost",
        headers={"Origin": origin},
    )


@pytest.mark.parametrize(
    "change",
    [
        {"pan_start": float("nan")},
        {"gain": float("inf")},
        {"duration_seconds": 31},
        {"provider": "local_sovits"},
        {"provider": "local_sample", "sample_id": ""},
        {"effect": "ear_cleaning"},
        {"kind": "whisper"},
        {"provider": "elevenlabs", "effect": "custom"},
        {"start_seconds": -1},
        {"unexpected": True},
    ],
)
def test_invalid_clips_rejected(change):
    with pytest.raises(ValidationError):
        request_clip(**change)


def test_movement_fades_and_overlap_ceiling(service):
    config = service.config()
    samples = np.full((24000, 1), 0.5, dtype=np.float32)
    audio = mix_clips([(samples, 0, 1, -1, 1)] * 8, config)
    output = decode_audio(audio, 24000, 2)
    assert output.shape == (24000, 2)
    assert abs(output).max() <= config["peak_ceiling"] + 1 / 32767
    assert abs(output[1000:5000, 0]).mean() > abs(output[1000:5000, 1]).mean() * 2
    assert abs(output[-5000:-1000, 1]).mean() > abs(output[-5000:-1000, 0]).mean() * 2
    assert not output[0].any() and not output[-1].any()


def test_stereo_source_is_preserved(service):
    source = np.column_stack([np.ones(2400, dtype=np.float32) * 0.2, np.zeros(2400, dtype=np.float32)])
    output = decode_audio(mix_clips([(source, 0, 1, 0, 0)], service.config()), 24000, 1)
    assert np.max(abs(output[:, 0])) > 0
    assert not output[:, 1].any()


def test_decoder_resamples_and_rejects_long_or_invalid_audio():
    data = wav_bytes(np.ones(16000, dtype=np.float32) * 0.1, rate=16000)
    assert decode_audio(data, 24000, 2).shape == (24000, 1)
    with pytest.raises(ValueError):
        decode_audio(data, 24000, 0.5)
    with pytest.raises(ValueError):
        decode_audio(b"not audio", 24000, 2)


@pytest.mark.parametrize("effect", ["tap", "brush", "rub"])
def test_preview_has_audible_content_and_exact_duration(effect):
    result = procedural_effect(effect, 1.25, 24000, seed=1)
    assert result.shape == (30000, 1)
    assert np.isfinite(result).all() and np.max(abs(result)) > 0.01


async def test_preflight_checks_all_clips_before_cloud_calls(service, monkeypatch):
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "test-key" if key == "ELEVENLABS_API_KEY" else "")
    service.generate_clip = AsyncMock()
    body = ASMRRequest(
        clips=[request_clip(provider="elevenlabs"), request_clip(provider="local_sample", sample_id="missing")]
    )
    with pytest.raises(ValueError, match="素材"):
        await service.render(body)
    service.generate_clip.assert_not_awaited()


async def test_whisper_has_no_ordinary_tts_fallback(service):
    service._post_audio = AsyncMock()
    body = ASMRRequest(clips=[ASMRClip(kind="whisper", provider="local_sovits", text="晚安")])
    with pytest.raises(ValueError, match="耳语参考音频"):
        await service.render(body)
    service._post_audio.assert_not_awaited()


async def test_explicit_timeline_overlap_and_save(service):
    result = await service.render(
        ASMRRequest(
            title="左右耳",
            clips=[
                request_clip(start_seconds=0, duration_seconds=2),
                request_clip(start_seconds=1, duration_seconds=2),
            ],
        )
    )
    assert result["duration_seconds"] == 3
    with wave.open(str(service.audio_path(result["id"]))) as audio:
        assert audio.getnchannels() == 2 and audio.getnframes() == 72000
    assert service.history()[0]["title"] == "左右耳"


async def test_render_rejects_too_long_and_recovers_after_failure(service):
    config = service._config_override
    config["max_duration_seconds"] = 1
    with pytest.raises(ValueError, match="时长"):
        await service.render(ASMRRequest(clips=[request_clip(duration_seconds=2)]))
    service.generate_clip = AsyncMock(side_effect=ValueError("provider failure"))
    with pytest.raises(ValueError, match="provider failure"):
        await service.render(ASMRRequest(clips=[request_clip(duration_seconds=0.5, gap_seconds=0)]))
    assert not service._busy.locked()


async def test_busy_rejects_second_render(service):
    async with service._busy:
        with pytest.raises(RuntimeError):
            await service.render(ASMRRequest(clips=[request_clip()]))


async def test_upload_sample_loop_and_path_boundary(service):
    item = await service.import_sample(wav_bytes(np.ones(1200, dtype=np.float32) * 0.2), "刷子")
    clip = request_clip(provider="local_sample", sample_id=item["id"], duration_seconds=0.5)
    samples = await service.generate_clip(clip, service.config())
    assert samples.shape == (12000, 1)
    assert service.capabilities()["samples"][0]["title"] == "刷子"
    for bad in ("../outside", "C:\\private", "abc/def"):
        with pytest.raises(ValueError):
            service.sample_path(bad, service.config())
    with pytest.raises(FileNotFoundError):
        service.audio_path("../../private")


async def test_cloud_request_pcm_and_separate_effect_model(service, monkeypatch):
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "cloud-voice" if "VOICE_ID" in key else "test-key")
    service._post_audio = AsyncMock(return_value=(np.ones(24000, dtype="<i2") * 150).tobytes())
    voice = ASMRClip(kind="whisper", provider="elevenlabs", text="晚安")
    samples = await service.generate_clip(voice, service.config())
    args = service._post_audio.call_args.args
    assert args[0].endswith("/text-to-speech/cloud-voice")
    assert args[1]["text"] == "[whispers] 晚安" and args[1]["model_id"] == "eleven_v3"
    assert args[4] == {"output_format": "pcm_24000"}
    assert samples.shape == (24000, 1)
    await service.generate_clip(request_clip(provider="elevenlabs", effect="ear_cleaning"), service.config())
    args = service._post_audio.call_args.args
    assert args[0].endswith("/sound-generation")
    assert args[1]["model_id"] == "eleven_text_to_sound_v2"
    assert "ear cleaning" in args[1]["text"]


async def test_local_whisper_sends_reference_without_changing_tts_config(service, monkeypatch, tmp_path):
    monkeypatch.setattr(service_module, "ROOT", tmp_path)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    tts = config_dir / "tts_config.json"
    tts.write_text('{"engines":{"gpt_sovits":{"api_url":"http://127.0.0.1:9880"}}}')
    original = tts.read_bytes()
    config = service._config_override
    config["local_whisper"].update(reference_audio="D:/voice/whisper.wav", reference_text="耳语参考")
    service._post_audio = AsyncMock(return_value=wav_bytes(np.ones(24000, dtype=np.float32) * 0.2))
    await service.render(ASMRRequest(clips=[ASMRClip(kind="whisper", provider="local_sovits", text="晚安")]))
    payload = service._post_audio.call_args.args[1]
    assert payload["ref_audio_path"] == "D:/voice/whisper.wav"
    assert payload["prompt_text"] == "耳语参考" and payload["text"] == "晚安"
    assert tts.read_bytes() == original


async def test_api_audio_over_30_seconds_download_history_and_range(service):
    async with client(service) as api:
        response = await api.post(
            "/api/asmr/renders",
            json={
                "title": "长音频",
                "clips": [
                    {"kind": "effect", "provider": "procedural", "effect": "brush", "duration_seconds": 20},
                    {"kind": "effect", "provider": "procedural", "effect": "rub", "duration_seconds": 20},
                ],
            },
        )
        assert response.status_code == 200
        record = response.json()
        audio_url = f"/api/asmr/renders/{record['id']}/audio"
        audio = await api.get(audio_url)
        with wave.open(io.BytesIO(audio.content)) as wav:
            assert wav.getnframes() / wav.getframerate() > 40
        download = await api.get(audio_url + "?download=true")
        assert download.headers["content-disposition"].startswith("attachment")
        partial = await api.get(audio_url, headers={"Range": "bytes=0-43"})
        assert partial.status_code == 206 and len(partial.content) == 44
        assert (await api.get("/api/asmr/renders")).json()["renders"][0]["id"] == record["id"]


@pytest.mark.parametrize(
    ("host", "origin"), [("192.168.0.10", "http://localhost"), ("127.0.0.1", "https://remote.example")]
)
async def test_routes_reject_remote_clients_and_origins(service, host, origin):
    service.generate_clip = AsyncMock()
    async with client(service, host, origin) as api:
        for path in ("/api/asmr/capabilities", "/api/asmr/renders", "/api/asmr/renders/a/audio"):
            assert (await api.get(path)).status_code == 403
        assert (await api.post("/api/asmr/renders", json={"clips": [request_clip().model_dump()]})).status_code == 403
        assert (await api.post("/api/asmr/samples", content=b"RIFF")).status_code == 403
    service.generate_clip.assert_not_awaited()


async def test_api_upload_limits_and_missing_cloud_config(service):
    async with client(service) as api:
        assert (await api.post("/api/asmr/samples", content=b"bad")).status_code == 422
        config = service._config_override
        config["max_audio_bytes"] = 10
        assert (await api.post("/api/asmr/samples", content=b"RIFF" * 4)).status_code == 413
        result = await api.post("/api/asmr/renders", json={"clips": [request_clip(provider="elevenlabs").model_dump()]})
        assert result.status_code == 422 and "ELEVENLABS_API_KEY" in result.json()["detail"]
