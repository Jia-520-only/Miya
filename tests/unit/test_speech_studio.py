"""Speech Studio protocol contracts and integration with chat and ASMR."""

import io
import json
import wave
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import numpy as np
import pytest
from aiohttp import web
from fastapi import FastAPI

from core.asmr.models import ASMRClip, ASMRRequest
from core.asmr.service import ASMRService, load_config as load_asmr_config
from core.tts import engine_router, speech_studio
from core.tts.speech_studio import SpeechStudioEngine, local_base_url, speech_payload
from core.web_api import tts_routes


@pytest.fixture
def config(monkeypatch):
    values = speech_studio.load_config()
    values["voice"] = "Miya reference"
    monkeypatch.setattr(speech_studio, "load_config", lambda: values.copy())
    monkeypatch.setattr(speech_studio, "get_api_key", lambda key: "")
    return values


def wav_bytes():
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes((np.ones(24000) * 200).astype("<i2").tobytes())
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("model", "prefix"),
    [
        ("higgs", "<|style:whispering|>"),
        ("drama3", "[whisper]"),
        ("tts-1", "<|style:whispering|>"),
        ("tts-1-hd", "<|style:whispering|>"),
        ("gpt-4o-mini-tts", "<|style:whispering|>"),
    ],
)
def test_whisper_model_markers_and_instructions(config, model, prefix):
    body = speech_payload(config, "晚安", model=model, whisper=True, instructions="Soft and slow.")
    assert body["input"] == prefix + " 晚安"
    assert body["model"] == model and body["voice"] == "Miya reference"
    assert "Soft and slow." in body["instructions"]
    assert config["whisper_instructions"] in body["instructions"]


def test_normal_speech_preserves_text_and_request_overrides(config):
    body = speech_payload(
        config, "[laughs] hello", model="drama3", voice="other", speed=0.8, instructions="Tender.", fmt="wav"
    )
    assert body == {
        "model": "drama3",
        "voice": "other",
        "speed": 0.8,
        "input": "[laughs] hello",
        "instructions": "Tender.",
        "response_format": "wav",
    }


@pytest.mark.parametrize(
    "url",
    [
        "https://remote.example/v1",
        "http://192.168.1.3:8797/v1",
        "http://127.0.0.1:8797/v1?key=secret",
        "http://local:secret@127.0.0.1/v1",
        "http://127.0.0.1:8797/audio/speech",
        "file:///v1",
    ],
)
def test_studio_only_targets_loopback(config, url):
    with pytest.raises(ValueError):
        local_base_url({**config, "base_url": url})


@pytest.mark.parametrize("url", ["http://localhost:8797/v1/", "http://127.0.0.1:8797/v1", "http://[::1]:8797/v1"])
def test_local_studio_urls(config, url):
    assert local_base_url({**config, "base_url": url}) == url.rstrip("/")


@pytest.mark.parametrize("change", [{"model": "whisper-1"}, {"voice": ""}, {"speed": float("nan")}, {"fmt": "invalid"}])
def test_bad_speech_parameters(config, change):
    with pytest.raises(ValueError):
        speech_payload(config, "hello", **change)


async def test_real_http_adapter_optional_key_body_and_audio_limit(config, monkeypatch, unused_tcp_port):
    seen = []

    async def speech(request):
        seen.append((dict(request.headers), await request.json()))
        if seen[-1][1]["input"] == "load failure":
            return web.json_response(
                {"error": {"message": "sample init: unsupported shape; private-source"}}, status=400
            )
        if seen[-1][1]["input"] == "quality failure":
            return web.json_response({"error": {"message": "有 1 个段落阻止导出；private-source"}}, status=400)
        return web.Response(body=wav_bytes(), content_type="audio/wav")

    app = web.Application()
    app.router.add_post("/v1/audio/speech", speech)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", unused_tcp_port).start()
        config["base_url"] = f"http://127.0.0.1:{unused_tcp_port}/v1"
        audio = await speech_studio.synthesize_audio("hello", config=config, fmt="wav", instructions="quiet")
        assert audio.startswith(b"RIFF")
        assert "Authorization" not in seen[0][0]
        assert seen[0][1]["voice"] == "Miya reference" and seen[0][1]["instructions"] == "quiet"
        monkeypatch.setattr(speech_studio, "get_api_key", lambda key: "test-local-key")
        await speech_studio.synthesize_audio("hello", config=config)
        assert seen[1][0]["Authorization"] == "Bearer test-local-key"
        with pytest.raises(ValueError, match="大小"):
            await speech_studio.synthesize_audio("hello", config={**config, "max_audio_bytes": 10})
        with pytest.raises(ValueError, match="unsupported shape") as error:
            await speech_studio.synthesize_audio("load failure", config=config)
        assert "private-source" not in str(error.value)
        with pytest.raises(ValueError, match="声音检查") as error:
            await speech_studio.synthesize_audio("quality failure", config=config)
        assert "private-source" not in str(error.value)
    finally:
        await runner.cleanup()


async def test_local_failures_never_fallback_to_edge(config, monkeypatch):
    monkeypatch.setattr(engine_router, "_load_config", lambda: {"preferred_engine": "speech_studio"})
    monkeypatch.setattr(speech_studio, "synthesize_audio", AsyncMock(side_effect=ValueError("offline")))
    edge = AsyncMock()
    monkeypatch.setattr(engine_router, "_synthesize_edge_tts", edge)
    with pytest.raises(ValueError, match="offline"):
        await engine_router.synthesize("hello")
    edge.assert_not_awaited()


async def test_router_and_registry_share_adapter(config, monkeypatch, tmp_path):
    mock = AsyncMock(return_value=wav_bytes())
    monkeypatch.setattr(speech_studio, "synthesize_audio", mock)
    monkeypatch.setattr(engine_router, "_load_config", lambda: {})
    monkeypatch.setattr(engine_router, "_schedule_cleanup", Mock())
    path = Path(
        await engine_router.synthesize(
            "hello",
            engine="speech_studio",
            voice="chosen",
            speed=0.9,
            fmt="wav",
            instructions="direction",
            model="drama3",
        )
    )
    try:
        assert path.read_bytes().startswith(b"RIFF")
        assert mock.call_args.kwargs["model"] == "drama3"
        assert mock.call_args.kwargs["voice"] == "chosen"
    finally:
        path.unlink()
    engine = SpeechStudioEngine()
    assert engine.initialize({})
    target = tmp_path / "render.wav"
    assert await engine.synthesize_to_file("hello", str(target), output_format="wav") == str(target)
    assert target.read_bytes().startswith(b"RIFF")


async def test_asmr_studio_whisper_and_voice_preserved(config, monkeypatch, tmp_path):
    mock = AsyncMock(return_value=wav_bytes())
    monkeypatch.setattr(speech_studio, "synthesize_audio", mock)
    asmr = load_asmr_config()
    asmr["storage_dir"] = str(tmp_path)
    service = ASMRService(asmr)
    record = await service.render(
        ASMRRequest(
            clips=[
                ASMRClip(
                    kind="whisper",
                    provider="speech_studio",
                    text="晚安",
                    model="drama3",
                    voice="other",
                    instructions="Tender.",
                )
            ]
        )
    )
    assert record["clips"][0]["provider"] == "speech_studio"
    assert mock.call_args.kwargs["whisper"] is True
    assert mock.call_args.kwargs["voice"] == "other"
    assert mock.call_args.kwargs["instructions"] == "Tender."
    assert service.capabilities()["studio_whisper_configured"] is True


def api_client(host="127.0.0.1", origin="miya-app://dist"):
    app = FastAPI()
    app.include_router(tts_routes.TTSRoutes().get_router())
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 20000)),
        base_url="http://localhost",
        headers={"Origin": origin},
    )


async def test_tts_api_uses_configured_voice_and_passes_model_directions(config, monkeypatch):
    mock = AsyncMock(return_value=b"ID3fake-mp3")
    monkeypatch.setattr(speech_studio, "synthesize_audio", mock)
    monkeypatch.setattr(engine_router, "_load_config", lambda: {"preferred_engine": "speech_studio"})
    monkeypatch.setattr(tts_routes, "_load_tts_config", lambda: {"preferred_engine": "speech_studio"})
    monkeypatch.setattr(engine_router, "_schedule_cleanup", Mock())
    async with api_client() as api:
        result = await api.post("/tts/speech", json={"model": "tts-1", "input": "hello", "response_format": "mp3"})
        assert result.status_code == 200 and result.headers["content-type"] == "audio/mpeg"
        assert mock.call_args.kwargs["voice"] is None
        assert mock.call_args.kwargs["config"]["voice"] == "Miya reference"
        result = await api.post(
            "/tts/speech",
            json={
                "engine": "speech_studio",
                "model": "drama3",
                "input": "hello",
                "instructions": "Soft",
                "voice": "chosen",
            },
        )
        assert result.status_code == 200
        assert mock.call_args.kwargs["model"] == "drama3"
        assert mock.call_args.kwargs["instructions"] == "Soft"


@pytest.mark.parametrize(
    ("host", "origin"), [("192.168.1.7", "http://localhost"), ("127.0.0.1", "https://remote.example")]
)
async def test_studio_routes_are_local_only(config, monkeypatch, host, origin):
    mock = AsyncMock()
    monkeypatch.setattr(speech_studio, "synthesize_audio", mock)
    async with api_client(host, origin) as api:
        assert (await api.get("/tts/speech-studio")).status_code == 403
        response = await api.post("/tts/speech", json={"engine": "speech_studio", "input": "hello"})
        assert response.status_code == 403
    mock.assert_not_awaited()
