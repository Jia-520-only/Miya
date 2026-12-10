"""Voice replies must reach their original platform, or preserve text on failure."""

import asyncio
import io
import json
import sys
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI

from core import audio_player
from core.tts import engine_router
from core.tts.audio import encode_audio
from core.unified_platform_impl.discord_platform import DiscordPlatform
from core.unified_platform_impl.generic_platform import GenericPlatform
from core.unified_platform_impl.message_mixin import MessageMixin
from core.unified_platform_impl.onebot_platform import OneBotPlatform
from core.unified_platform_impl.qq_official_platform import QQOfficialPlatform
from core.unified_platform_impl.telegram_platform import TelegramPlatform
from core.unified_platform_impl.webhook_platforms import LarkPlatform
from core.unified_platform_impl.weixin_ilink_platform import WeixinIlinkPlatform
from core.web_api.tts_routes import TTSRoutes


@pytest.fixture
def mp3(tmp_path):
    path = tmp_path / "speech.mp3"
    samples = np.sin(np.arange(4800) * 2 * np.pi * 440 / 24000).astype("float32") * 0.5
    sf.write(path, samples, 24000, format="MP3")
    return path


def test_windows_plays_decoded_mp3_with_volume_without_simpleaudio(mp3, monkeypatch):
    played = []

    def play(path, flags):
        played.append(Path(path))
        with wave.open(path, "rb") as stream:
            assert stream.getnchannels() == 1
            assert stream.getsampwidth() == 2
            samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2")
            assert 1000 < np.max(np.abs(samples)) < 5000

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "winsound", SimpleNamespace(PlaySound=play, SND_FILENAME=1, SND_NODEFAULT=2))
    before = mp3.read_bytes()
    audio_player._subprocess_play_worker(str(mp3), 0.25)
    assert len(played) == 1 and not played[0].exists()
    assert mp3.read_bytes() == before


def test_platform_opus_is_decodable_and_preserves_duration(mp3):
    data, duration = encode_audio(mp3, opus=True)
    with sf.SoundFile(io.BytesIO(data)) as audio:
        assert audio.format == "OGG" and audio.subtype == "OPUS"
        assert abs(audio.frames / audio.samplerate - duration) < 0.03


async def test_local_playback_reports_child_failure_and_cleans_owned_file(mp3, monkeypatch):
    copies = []

    def start(path, volume):
        copies.append(Path(path))
        assert Path(path).read_bytes() == mp3.read_bytes()
        assert volume == 0.4
        return SimpleNamespace(join=lambda: None, exitcode=1, is_alive=lambda: False)

    monkeypatch.setattr(audio_player, "start_audio_subprocess", start)
    with pytest.raises(RuntimeError, match="exit 1"):
        await audio_player.play_audio_file(str(mp3), 0.4)
    assert copies and all(not path.exists() for path in copies)


@pytest.mark.parametrize(
    "platform,expected",
    [
        (OneBotPlatform, True),
        (QQOfficialPlatform, True),
        (TelegramPlatform, True),
        (DiscordPlatform, True),
        (LarkPlatform, True),
        (WeixinIlinkPlatform, True),
        (GenericPlatform, False),
    ],
)
def test_voice_capability_comes_from_the_real_sender(platform, expected):
    assert platform({})._tts_platform_supports_voice() is expected


class AttachmentPlatform(MessageMixin):
    platform_id = "attachment-test"

    async def _do_send_file(self, *args, **kwargs):
        return True


@pytest.fixture
def adapter(monkeypatch, mp3):
    from core.unified_platform_impl import message_mixin

    platform = AttachmentPlatform()
    platform._miya_core = SimpleNamespace(
        decision_hub=SimpleNamespace(
            process_perception_cross_platform=AsyncMock(return_value="语音回复"),
        )
    )
    platform.send_file_to_target = AsyncMock(return_value=True)
    platform._after_route = AsyncMock()
    monkeypatch.setattr(platform, "_tts_should_voice", lambda: True)
    monkeypatch.setattr(platform, "_tts_should_local", lambda: False)
    monkeypatch.setattr(platform, "_filter_thinking", lambda text: text)
    monkeypatch.setattr(platform, "_filter_output", lambda text: text)
    monkeypatch.setattr(message_mixin, "_dispatch_slash_command", AsyncMock(return_value=None))
    monkeypatch.setattr(message_mixin, "_resolve_files_and_images", AsyncMock())
    monkeypatch.setattr(
        "core.platform_awareness.get_platform_awareness", lambda: SimpleNamespace(record_activity=lambda *a: None)
    )
    monkeypatch.setattr(
        "webnet.ToolNet.pipelines.content_pipeline.get_pipeline",
        lambda: SimpleNamespace(detect_and_process=AsyncMock(return_value=[])),
    )
    monkeypatch.setattr(engine_router, "synthesize", AsyncMock(return_value=str(mp3)))
    return platform


async def test_shared_route_uses_original_channel_and_sends_audio_once(adapter):
    result = await adapter.route_to_decision_hub(
        "你好",
        user_id="opaque-user",
        group_id="guild-id",
        message_type="group",
        reply_target="actual-channel",
        reply_target_type="channel",
    )
    assert result == ""
    adapter.send_file_to_target.assert_awaited_once()
    sent = adapter.send_file_to_target.call_args.kwargs
    assert sent["target"] == "actual-channel" and sent["message_type"] == "channel"
    engine_router.synthesize.assert_awaited_once_with("语音回复")


@pytest.mark.parametrize("failure", ["synthesis", "upload", "missing_file"])
async def test_voice_failures_preserve_text_reply(adapter, monkeypatch, failure):
    if failure == "synthesis":
        engine_router.synthesize.side_effect = RuntimeError("engine unavailable")
    elif failure == "missing_file":
        engine_router.synthesize.return_value = "missing-audio.mp3"
    else:
        adapter.send_file_to_target.side_effect = OSError("upload failed")
    assert await adapter.route_to_decision_hub("hello", user_id="original-peer") == "语音回复"


async def test_delivery_owns_audio_until_upload_and_local_playback_finish(adapter, mp3, monkeypatch):
    sent_paths = []
    monkeypatch.setattr(adapter, "_tts_should_local", lambda: True)

    async def send(**kwargs):
        path = Path(kwargs["file_path"])
        assert path != mp3
        sent_paths.append(path)
        mp3.unlink()  # Simulate the engine router's cleanup timer during upload.
        assert path.is_file()
        return True

    async def play(path):
        assert Path(path) == sent_paths[0] and Path(path).is_file()
        raise RuntimeError("speaker unavailable")

    adapter.send_file_to_target.side_effect = send
    monkeypatch.setattr(adapter, "_tts_play_local", play)
    assert await adapter.route_to_decision_hub("hello", user_id="original-peer") == ""
    assert not sent_paths[0].exists()
    engine_router.synthesize.assert_awaited_once()


async def test_onebot_local_only_mode_also_runs_playback_and_keeps_text(monkeypatch):
    platform = OneBotPlatform({})
    platform._connected = True
    platform._ws = SimpleNamespace(send_str=AsyncMock())
    monkeypatch.setattr(platform, "_tts_should_voice", lambda: False)
    monkeypatch.setattr(platform, "_tts_should_local", lambda: True)
    process = AsyncMock(return_value=(None, False))
    monkeypatch.setattr(platform, "_tts_process", process)
    await platform._send_onebot_reply({"message_type": "private", "sender": {"user_id": 123}}, "hello")
    process.assert_awaited_once_with("hello", msg_type="private", target_id=123)
    assert json.loads(platform._ws.send_str.call_args.args[0])["params"]["message"] == "hello"


@pytest.mark.parametrize("alias", ["studio", "speech_studio"])
async def test_studio_command_alias_preserves_consolidated_settings(tmp_path, monkeypatch, alias):
    from hub.decision_hub import DecisionHub

    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config" / "tts_config.json"
    path.parent.mkdir()
    config = {
        "preferred_engine": "gpt_sovits",
        "engines": {"speech_studio": {"voice": "Miya"}},
        "asmr": {"enabled": True},
    }
    path.write_text(json.dumps(config))
    hub = object.__new__(DecisionHub)
    reply = await hub._handle_tts_commands(f"/tts {alias}", f"/tts {alias}", False, False, False, True, ["/tts"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {**config, "preferred_engine": "speech_studio", "qq_default_mode": "voice", "enabled": True}
    assert "Speech Studio" in reply


async def test_telegram_uploads_native_opus_voice_to_original_chat(mp3):
    platform = TelegramPlatform({})
    send = AsyncMock(return_value=SimpleNamespace(message_id=123))
    platform._app = SimpleNamespace(bot=SimpleNamespace(send_voice=send))
    assert await platform._tts_send_voice(str(mp3), "hi", target="-100123")
    payload = send.call_args.kwargs
    assert payload["chat_id"] == "-100123"
    assert payload["voice"].getvalue().startswith(b"OggS")
    send.return_value = SimpleNamespace()
    assert not await platform._tts_send_voice(str(mp3), "hi", target="-100123")


async def test_weixin_falls_back_to_playable_attachment_and_checks_send_receipt(mp3):
    from core.file_context import OutboundFile
    from weixin_ilink_client import MediaKind

    platform = WeixinIlinkPlatform({})
    sender = AsyncMock(return_value=SimpleNamespace(client_id="accepted"))
    platform._client = SimpleNamespace(send_media=sender)
    platform._client_ready = True
    platform._media_send_interval = 0
    file = OutboundFile.from_local(str(mp3))
    assert await platform._do_send_file("original-weixin-peer", file)
    payload = sender.call_args.kwargs
    assert payload["peer_id"] == "original-weixin-peer" and payload["kind"] is MediaKind.FILE
    assert payload["content"] == mp3.read_bytes()
    sender.return_value = None
    assert not await platform._do_send_file("original-weixin-peer", file)


async def test_discord_sends_playable_attachment_to_channel_and_checks_receipt(mp3):
    from core.file_context import OutboundFile

    platform = DiscordPlatform({})
    sender = AsyncMock(return_value=SimpleNamespace(id=123))
    channel = SimpleNamespace(send=sender)
    platform._client = SimpleNamespace(
        is_ready=lambda: True, get_channel=lambda target: channel if target == 456 else None
    )
    assert await platform._do_send_file("456", OutboundFile.from_local(str(mp3)))
    assert sender.call_args.kwargs["file"].filename == mp3.name
    sender.return_value = None
    assert not await platform._do_send_file("456", OutboundFile.from_local(str(mp3)))


async def test_settings_return_global_voice_state_without_provider_secrets(monkeypatch):
    monkeypatch.setattr(
        "core.web_api.tts_routes._load_tts_config",
        lambda: {
            "enabled": True,
            "qq_default_mode": "voice",
            "preferred_engine": "speech_studio",
            "local_playback_volume": 0.3,
            "engines": {"api_tts": {"api_key": "private-key"}},
        },
    )
    app = FastAPI()
    app.include_router(TTSRoutes().get_router())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        result = await client.get("/tts/settings")
    assert result.json() == {"enabled": True, "engine": "speech_studio", "volume": 0.3}
    assert "private-key" not in result.text


@pytest.mark.parametrize("client_playback", [False, True])
async def test_desktop_plays_once_after_display_and_client_playback_does_not_duplicate(
    tmp_path, monkeypatch, mp3, client_playback
):
    from core.web_api.miya_api import MiyaAPI

    # The API resolves config relative to its module, not the working directory.
    # Anchor it to the fixture so the user's live /文本 setting cannot affect this test.
    monkeypatch.setattr("core.web_api.miya_api.__file__", str(tmp_path / "core" / "web_api" / "miya_api.py"))
    monkeypatch.chdir(tmp_path)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "tts_config.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "qq_default_mode": "voice",
                "local_playback_enabled": False,
            }
        )
    )
    hub = SimpleNamespace(
        process_perception_cross_platform=AsyncMock(return_value="reply"),
        commit_displayed_desktop_reply=AsyncMock(),
    )
    player = AsyncMock()
    monkeypatch.setattr(audio_player, "play_audio_file", player)
    synthesize = AsyncMock(return_value=str(mp3))
    monkeypatch.setattr(engine_router, "synthesize", synthesize)
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=hub).router)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 40000))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://localhost", headers={"Origin": "miya-app://dist"}
    ) as client:
        payload = {"message": "hi", "session_id": "room", "usg_id": "reader", "await_display_receipt": True}
        if client_playback:
            payload["tts_playback"] = "client"
        response = await client.post("/api/chat/send", json=payload)
        assert response.status_code == 200 and response.json().get("reply_id"), response.text
        synthesize.assert_not_called()
        ack = {"session_id": "room", "reply_id": response.json()["reply_id"]}
        await asyncio.gather(*(client.post("/api/chat/displayed", json=ack) for _ in range(3)))
        await asyncio.sleep(0)
    hub.commit_displayed_desktop_reply.assert_awaited_once()
    assert synthesize.await_count == (0 if client_playback else 1)
    assert player.await_count == (0 if client_playback else 1)
