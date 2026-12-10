"""Bounded sentence synthesis and lossless-duration phrase joins."""

import io
import json
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI
from pydantic import ValidationError

from core.asmr import service as service_module
from core.asmr.models import ASMRClip, ASMRRequest
from core.asmr.service import ASMRService, load_config
from core.asmr.speech import speech_segments
from core.web_api.asmr_routes import ASMRRoutes


def voice(**kwargs):
    return ASMRClip(**{"kind": "whisper", "provider": "speech_studio", "text": "亲爱的，我在这里。慢慢来。", **kwargs})


def wav(samples):
    stream = io.BytesIO()
    sf.write(stream, samples, 48000, format="WAV", subtype="FLOAT")
    return stream.getvalue()


@pytest.fixture
def service(tmp_path, monkeypatch):
    config = load_config()
    config.update(storage_dir=str(tmp_path), sample_rate=48000)
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "")
    return ASMRService(config)


@pytest.mark.parametrize("text,expected", [
    ("亲爱的，我在这里。今天辛苦了！慢慢来？", ["亲爱的，我在这里。", "今天辛苦了！", "慢慢来？"]),
    ('她说：“慢慢来。”然后安静下来。', ['她说：“慢慢来。”', '然后安静下来。']),
    ("停一停……慢慢来，喝1.5杯水。嗯?!好", ["停一停……慢慢来，喝1.5杯水。", "嗯?!", "好"]),
    ("第一句。\n 第二句；第三句", ["第一句。", "第二句；", "第三句"]),
])
def test_sentence_planning_preserves_words_punctuation_quotes_and_decimal(text, expected, service):
    assert speech_segments(voice(text=text, phrasing="sentences"), service.config()) == expected
    assert speech_segments(voice(text=text), {}) == [text]


async def test_studio_sentence_calls_reapply_whisper_and_preserve_duration(service, monkeypatch):
    from core.tts import speech_studio

    first = np.full((48000, 1), 0.01, dtype=np.float32)
    first[-4000:-1000] = 0.003  # A quiet ending is not gated, cropped or boosted.
    second = np.full((24000, 1), 0.02, dtype=np.float32)
    synth = AsyncMock(side_effect=[wav(first), wav(second)])
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    result = await service.generate_clip(
        voice(phrasing="sentences", sentence_gap_seconds=0.65, speed=0.9), service.config()
    )
    assert result.shape == (48000 + 31200 + 24000, 1)
    assert not result[48000:79200].any()
    np.testing.assert_allclose(result[44000:47000], first[44000:47000], atol=1e-8)
    assert result[47999, 0] == 0 and result[79200, 0] == 0
    assert result[-1, 0] == 0
    assert len(synth.call_args_list) == 2
    for call, words in zip(synth.call_args_list, ["亲爱的，我在这里。", "慢慢来。"], strict=True):
        assert call.args[0] == words
        assert call.kwargs["whisper"] is True and call.kwargs["speed"] == 0.9


async def test_sentence_cache_reuses_audio_and_speed_change_invalidates(service, monkeypatch):
    from core.tts import speech_studio

    synth = AsyncMock(return_value=wav(np.full((4800, 1), 0.01, dtype=np.float32)))
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    request = ASMRRequest(clips=[voice(phrasing="sentences")])
    first = await service.render(request)
    second = await service.render(request)
    assert synth.await_count == 2
    assert first["speech_cache"] == {"reused_segments": 0, "synthesized_segments": 2, "forced_segments": 0}
    assert second["speech_cache"] == {"reused_segments": 2, "synthesized_segments": 0, "forced_segments": 0}
    changed = request.model_copy(deep=True)
    changed.clips[0].speed = 0.8
    third = await service.render(changed)
    assert synth.await_count == 4
    assert third["speech_cache"]["synthesized_segments"] == 2


async def test_render_pins_sentence_sources_and_rejects_changed_text(service, monkeypatch):
    from core.tts import speech_studio

    calls = 0

    async def synthesize(*args, **kwargs):
        nonlocal calls
        calls += 1
        return wav(np.full((4800, 1), calls / 100, dtype=np.float32))

    monkeypatch.setattr(speech_studio, "synthesize_audio", synthesize)
    request = ASMRRequest(clips=[voice(phrasing="sentences")])
    original = await service.render(request)
    pinned = ASMRRequest.model_validate(original["recipe"])
    ids = pinned.clips[0].source_ids
    assert len(ids) == 2 and calls == 2

    replay = await service.render(pinned)
    assert calls == 2
    assert replay["speech_cache"]["reused_segments"] == 2
    assert replay["clips"][0]["sentences"][0]["source_id"] == ids[0]

    changed = pinned.model_copy(deep=True)
    changed.clips[0].text = "換了台詞。仍有兩句。"
    with pytest.raises(ValueError, match="不匹配"):
        await service.render(changed)
    assert calls == 2


async def test_only_selected_sentence_forces_generation_and_silent_source_warns(service, monkeypatch):
    from core.tts import speech_studio

    synth = AsyncMock(return_value=wav(np.ones((4800, 1), dtype=np.float32) * 0.01))
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    request = ASMRRequest(clips=[voice(phrasing="sentences")])
    await service.render(request)
    redo = request.model_copy(deep=True)
    redo.clips[0].regenerate_sentences = [1]
    result = await service.render(redo)
    assert synth.await_count == 3
    assert result["speech_cache"] == {"reused_segments": 1, "synthesized_segments": 1, "forced_segments": 1}
    assert result["recipe"]["clips"][0].get("regenerate_sentences", []) == []

    monkeypatch.setattr(speech_studio, "synthesize_audio", AsyncMock(return_value=wav(np.zeros((4800, 1), dtype=np.float32))))
    silent = await service.render(ASMRRequest(clips=[voice(text="安静。", phrasing="sentences")]))
    assert silent["warnings"]
    assert silent["clips"][0]["sentences"][0]["text"] == "安静。"
    assert silent["clips"][0]["sentences"][0]["silent"] is True
    assert len(silent["clips"][0]["sentences"][0]["source_id"]) == 64
    assert silent["clips"][0]["sentences"][0]["duration_seconds"] == 0.1


async def test_sentence_redo_index_is_validated_before_synthesis(service, monkeypatch):
    from core.tts import speech_studio

    synth = AsyncMock()
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    with pytest.raises(ValueError, match="编号"):
        await service.render(ASMRRequest(clips=[voice(regenerate_sentences=[2], phrasing="sentences")]))
    synth.assert_not_awaited()


async def test_continuous_mode_keeps_original_request_and_samples(service, monkeypatch):
    from core.tts import speech_studio

    samples = np.full((48000, 1), 0.01, dtype=np.float32)
    synth = AsyncMock(return_value=wav(samples))
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    clip = voice()
    actual = await service.generate_clip(clip, service.config())
    np.testing.assert_array_equal(actual, samples)
    synth.assert_awaited_once()
    assert synth.call_args.args[0] == clip.text


async def test_sentence_join_keeps_existing_stereo_timing(service, monkeypatch):
    from core.tts import speech_studio

    samples = np.zeros((48000, 2), dtype=np.float32)
    samples[10000, 0], samples[10021, 1] = 0.1, 0.08
    monkeypatch.setattr(speech_studio, "synthesize_audio", AsyncMock(return_value=wav(samples)))
    joined = await service.generate_clip(voice(phrasing="sentences", sentence_gap_seconds=0), service.config())
    np.testing.assert_array_equal(joined, np.concatenate([samples, samples]))


async def test_sovits_sentence_plan_retains_reference_and_voice_settings(service):
    service._whisper_local = AsyncMock(return_value=np.zeros((4800, 1), dtype=np.float32))
    await service.generate_clip(voice(provider="local_sovits", phrasing="sentences", speed=0.8), service.config())
    assert service._whisper_local.await_count == 2
    assert all(call.args[0].speed == 0.8 for call in service._whisper_local.call_args_list)


async def test_cloud_sentence_requests_only_when_explicitly_selected(service):
    service._cloud = AsyncMock(return_value=np.zeros((4800, 1), dtype=np.float32))
    await service.generate_clip(voice(provider="elevenlabs", phrasing="sentences"), service.config())
    assert service._cloud.await_count == 2
    service._cloud.reset_mock()
    service._whisper_local = AsyncMock(side_effect=ValueError("local failed"))
    with pytest.raises(ValueError, match="local failed"):
        await service.generate_clip(voice(provider="local_sovits", phrasing="sentences"), service.config())
    service._cloud.assert_not_awaited()


@pytest.mark.parametrize("change", [
    {"sentence_gap_seconds": -0.01},
    {"sentence_gap_seconds": 2.01}, {"sentence_gap_seconds": float("nan")},
    {"phrasing": "words"}, {"kind": "effect", "provider": "procedural", "phrasing": "sentences"},
])
def test_invalid_delivery_contract(change):
    with pytest.raises(ValidationError):
        voice(**change)


async def test_all_sentence_limits_are_checked_before_any_provider_calls(service):
    service.generate_clip = AsyncMock()
    with pytest.raises(ValueError, match="8"):
        await service.render(ASMRRequest(clips=[voice(phrasing="sentences", text="慢慢来。" * 9)]))
    request = ASMRRequest(clips=[voice(phrasing="sentences", text="慢慢来。" * 7) for _ in range(4)])
    with pytest.raises(ValueError, match="24"):
        await service.render(request)
    service.generate_clip.assert_not_awaited()


async def test_join_duration_limit_stops_without_synthesizing_more_phrases(service, monkeypatch):
    from core.tts import speech_studio

    config = service.config()
    config["max_duration_seconds"] = 2
    synth = AsyncMock(return_value=wav(np.zeros((48000, 1), dtype=np.float32)))
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    with pytest.raises(ValueError, match="时长"):
        await service.generate_clip(voice(text="第一句。第二句。第三句。", phrasing="sentences"), config)
    assert synth.await_count == 2


async def test_inconsistent_source_channels_stop_before_next_phrase(service, monkeypatch):
    from core.tts import speech_studio

    synth = AsyncMock(side_effect=[wav(np.zeros((4800, 1))), wav(np.zeros((4800, 2)))])
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    with pytest.raises(ValueError, match="声道"):
        await service.generate_clip(voice(text="第一句。第二句。第三句。", phrasing="sentences"), service.config())
    assert synth.await_count == 2


@pytest.mark.parametrize("settings", [None, {"join_fade_seconds": float("nan")}, {"max_segments": 0},
                                     {"sentence_boundaries": ""}, {"max_total_segments": 100}])
def test_config_validation_and_old_config_compatibility(service, monkeypatch, tmp_path, settings):
    config = service.config()
    if settings is None:
        config["speech"] = None
    else:
        config["speech"].update(settings)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/tts_config.json").write_text(json.dumps({"asmr": config}), encoding="utf-8")
    monkeypatch.setattr(service_module, "ROOT", tmp_path)
    if settings is None:
        assert load_config()["speech"] is None
        ASMRService(config).preflight(ASMRRequest(clips=[voice()]), config)
    else:
        with pytest.raises(ValueError, match="speech"):
            load_config()


async def test_missing_speech_config_does_not_break_old_recipe(service):
    config = service.config()
    config.pop("speech")
    assert speech_segments(voice(), config) == [voice().text]
    with pytest.raises(ValueError, match="speech"):
        speech_segments(voice(phrasing="sentences"), config)


async def test_api_saves_phrase_settings_and_actual_time_before_following_effect(service, monkeypatch):
    from core.tts import speech_studio

    synth = AsyncMock(return_value=wav(np.full((48000, 1), 0.01, dtype=np.float32)))
    monkeypatch.setattr(speech_studio, "synthesize_audio", synth)
    app = FastAPI()
    app.include_router(ASMRRoutes(service).get_router())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 8000)),
                                base_url="http://localhost", headers={"Origin": "miya-app://dist"}) as api:
        request = ASMRRequest(clips=[voice(phrasing="sentences", sentence_gap_seconds=0.5),
                                    ASMRClip(kind="effect", provider="procedural", effect="brush",
                                             placement="under_previous", follow_previous_motion=True)])
        response = await api.post("/api/asmr/renders", json=request.model_dump())
        assert response.status_code == 200, response.text
        record = response.json()
        assert record["clips"][0]["duration_seconds"] == 2.5
        assert record["clips"][0]["sentence_count"] == 2
        assert record["clips"][1]["motion_duration_seconds"] == 2.5
        assert record["recipe"]["clips"][0]["phrasing"] == "sentences"
        assert ASMRRequest.model_validate(record["recipe"]).clips[0].sentence_gap_seconds == 0.5
        assert (await api.get(f"/api/asmr/renders/{record['id']}/audio")).status_code == 200
    restored = service.history()[0]
    assert restored["clips"][0]["phrasing"] == "sentences"
    json.dumps(restored, allow_nan=False)
