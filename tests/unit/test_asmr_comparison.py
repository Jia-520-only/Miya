"""Single-factor comparisons stay offline, preserve sources, and retain listening decisions."""

import asyncio
import io
import json
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
import soundfile as sf
from fastapi import FastAPI

from core.asmr import service as service_module
from core.asmr.comparison import shared_peak_attenuation
from core.asmr.models import (
    ASMRClip, ASMRComparisonFeedback, ASMRComparisonRequest, ASMRFeedback, ASMRFeedbackMark, ASMRRequest,
)
from core.asmr.service import ASMRService, load_config
from core.tts import speech_studio
from core.web_api.asmr_routes import ASMRRoutes


def wav(samples, rate=48000):
    stream = io.BytesIO()
    sf.write(stream, samples, rate, format="WAV", subtype="FLOAT")
    return stream.getvalue()


@pytest.fixture
def service(tmp_path, monkeypatch):
    config = load_config()
    config.update(storage_dir=str(tmp_path), sample_rate=48000, output_subtype="PCM_24")
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "")
    samples = (np.sin(np.arange(4800) * 0.05) * 0.05).astype(np.float32)
    monkeypatch.setattr(speech_studio, "synthesize_audio", AsyncMock(return_value=wav(samples)))
    return ASMRService(config)


def request(**voice_options):
    return ASMRRequest(title="同一句", seed=27, clips=[
        ASMRClip(kind="whisper", provider="speech_studio", text="亲爱的，我在。慢慢来。",
                 phrasing="sentences", sentence_gap_seconds=0.65,
                 spatial_mode="near_ear", pan_start=-0.8, pan_end=0.8, **voice_options),
        ASMRClip(kind="effect", provider="procedural", effect="brush", duration_seconds=0.5,
                 placement="under_previous", follow_previous_motion=True, gap_seconds=0, gain=0.2),
    ])


def client(service, host="127.0.0.1"):
    app = FastAPI()
    app.include_router(ASMRRoutes(service).get_router())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 20000)),
                            base_url="http://localhost", headers={"Origin": "miya-app://dist"})


@pytest.mark.parametrize("axis", ["spatial", "silence", "effects"])
async def test_comparisons_change_only_the_selected_factor_and_never_synthesize(service, monkeypatch, axis):
    original = await service.render(request())
    synth = speech_studio.synthesize_audio
    assert synth.await_count == 2
    # A remix must work even if its original speech provider is now unavailable.
    monkeypatch.setattr(speech_studio, "load_config", lambda: (_ for _ in ()).throw(AssertionError("offline")))
    service._cloud = AsyncMock(side_effect=AssertionError("must not call cloud"))
    result = await service.compare(ASMRComparisonRequest(
        baseline_id=original["id"], axis=axis, spatial_mode="pan", sentence_gap_seconds=0.3, effect_level=0,
    ))
    assert synth.await_count == 2
    service._cloud.assert_not_awaited()
    a, b = result["a"], result["b"]
    assert a["seed"] == b["seed"] == original["seed"]
    assert a["speech_cache"] == b["speech_cache"] == {
        "reused_segments": 2, "synthesized_segments": 0, "forced_segments": 0,
    }
    assert a["comparison"]["paired_render_id"] == b["id"]
    assert b["comparison"]["paired_render_id"] == a["id"]
    allowed = {"spatial": {"spatial_mode", "proximity"}, "silence": {"sentence_gap_seconds"}, "effects": {"gain"}}[axis]
    for ca, cb in zip(a["recipe"]["clips"], b["recipe"]["clips"], strict=True):
        assert {key for key in ca if ca[key] != cb[key]} <= allowed
    assert service.audio_path(a["id"]).read_bytes() == service.audio_path(original["id"]).read_bytes()
    assert service.audio_path(a["id"]).read_bytes() != service.audio_path(b["id"]).read_bytes()
    if axis == "silence":
        assert a["clips"][0]["duration_seconds"] - b["clips"][0]["duration_seconds"] == pytest.approx(0.35)
        assert a["clips"][0]["sentences"][1]["start_seconds"] == pytest.approx(0.75)
        assert b["clips"][0]["sentences"][1]["start_seconds"] == pytest.approx(0.4)
    else:
        assert a["duration_seconds"] == b["duration_seconds"]
        assert [(c["start_seconds"], c["duration_seconds"]) for c in a["clips"]] == [
            (c["start_seconds"], c["duration_seconds"]) for c in b["clips"]
        ]
    restored = ASMRService(service.config()).comparison_record(result["id"])
    assert restored["a"]["id"] == a["id"] and restored["b"]["id"] == b["id"]


async def test_frozen_cloud_effect_replays_and_sentence_redo_calls_only_one_voice(service, monkeypatch):
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "key")
    body = request()
    body.clips[1].provider = "elevenlabs"
    service._cloud = AsyncMock(return_value=np.full((24000, 1), 0.02, dtype=np.float32))
    original = await service.render(body)
    assert service._cloud.await_count == 1
    redo = ASMRRequest.model_validate(original["recipe"])
    redo.clips[0].regenerate_sentences = [1]
    monkeypatch.setattr(service_module, "get_api_key", lambda key: "")
    record = await service.render(redo)
    assert speech_studio.synthesize_audio.await_count == 3
    assert service._cloud.await_count == 1
    assert record["recipe"]["clips"][1]["effect_source_id"] == original["recipe"]["clips"][1]["effect_source_id"]
    assert record["recipe"]["clips"][0]["source_ids"][0] == original["recipe"]["clips"][0]["source_ids"][0]
    assert record["speech_cache"] == {"reused_segments": 1, "synthesized_segments": 1, "forced_segments": 1}


async def test_frozen_sample_keeps_working_when_original_sample_is_removed(service):
    sample = await service.import_sample(wav(np.ones(24000) * 0.03), "素材")
    body = request()
    body.clips[1].provider = "local_sample"
    body.clips[1].sample_id = sample["id"]
    original = await service.render(body)
    service.sample_path(sample["id"], service.config()).unlink()
    replay = await service.render(ASMRRequest.model_validate(original["recipe"]))
    assert service.audio_path(replay["id"]).read_bytes() == service.audio_path(original["id"]).read_bytes()


@pytest.mark.parametrize("failure", ["unchanged", "legacy", "corrupt", "gap", "duration"])
async def test_invalid_comparison_fails_before_render_and_leaves_no_pair(service, failure):
    original = await service.render(request(sentence_motion="sentence_gaps"))
    path = service.audio_path(original["id"]).with_suffix(".json")
    kwargs = {"baseline_id": original["id"], "axis": "spatial", "spatial_mode": "pan"}
    if failure == "unchanged":
        kwargs["spatial_mode"] = "near_ear"
    elif failure == "legacy":
        original["recipe"]["clips"][1].pop("effect_source_id")
        path.write_text(json.dumps(original), encoding="utf-8")
    elif failure == "corrupt":
        source = original["recipe"]["clips"][1]["effect_source_id"]
        (service.storage(service.config()) / "effect_sources" / f"{source}.wav").write_bytes(b"broken")
    elif failure == "gap":
        kwargs.update(axis="silence", sentence_gap_seconds=0)
    else:
        service._config_override["max_duration_seconds"] = 1.5
        kwargs.update(axis="silence", sentence_gap_seconds=2)
    service._render = AsyncMock()
    with pytest.raises(ValueError):
        await service.compare(ASMRComparisonRequest(**kwargs))
    service._render.assert_not_awaited()
    assert len(service.history()) == 1
    assert not list((service.storage(service.config()) / "comparisons").glob("*.json"))


async def test_stereo_only_source_is_not_claimed_to_be_spatialized(service):
    original = await service.render(ASMRRequest(clips=[ASMRClip(
        kind="effect", provider="procedural", effect="tap", duration_seconds=0.5,
    )]))
    path = service.audio_path(original["id"]).with_suffix(".json")
    original["clips"][0]["channels"] = 2
    path.write_text(json.dumps(original), encoding="utf-8")
    with pytest.raises(ValueError, match="变化"):
        await service.compare(ASMRComparisonRequest(baseline_id=original["id"], axis="spatial"))


async def test_pair_and_single_render_share_busy_lock(service):
    original = await service.render(request())
    async with service._busy:
        with pytest.raises(RuntimeError):
            await service.compare(ASMRComparisonRequest(baseline_id=original["id"], axis="effects"))
        with pytest.raises(RuntimeError):
            await service.render(request())


def test_pair_uses_common_safety_gain_without_increasing_quiet_version():
    records = [{"output_subtype": "PCM_24", "quality": {
        "peak_gain": gain, "sample_peak_dbfs": -6, "oversampled_peak_dbfs": -5,
        "rms_dbfs": -20, "attenuation_db": 0,
    }} for gain in [0.5, 1]]
    raw = wav(np.ones((4800, 2), dtype=np.float32) * 0.1)
    output = shared_peak_attenuation(records, [raw, raw])
    assert output[0] == raw
    assert records[0]["quality"]["peak_gain"] == records[1]["quality"]["peak_gain"] == 0.5
    samples, _ = sf.read(io.BytesIO(output[1]))
    assert samples.max() == pytest.approx(0.05, abs=1e-6)
    assert records[1]["quality"]["rms_dbfs"] == pytest.approx(-26.021)


async def test_comparison_preference_and_multiple_marks_survive_restart(service):
    original = await service.render(request())
    group = await service.compare(ASMRComparisonRequest(baseline_id=original["id"], axis="effects"))
    feedback = ASMRComparisonFeedback(preference="b", note="少一点音效更舒服")
    service.save_comparison_feedback(group["id"], feedback)
    a_id, b_id = group["a_id"], group["b_id"]
    service.save_feedback(a_id, ASMRFeedback(comfort=4))
    await asyncio.gather(*[asyncio.to_thread(service.add_feedback_mark, a_id, ASMRFeedbackMark(
        at_seconds=second, note=f"标记 {second}", comfort=score,
    )) for second, score in [(0.1, 3), (0.4, 5)]])
    restarted = ASMRService(service.config())
    saved = restarted.comparison_record(group["id"])
    assert saved["feedback"] == feedback.model_dump()
    assert saved["a"]["feedback"] == {"comfort": 4, "note": ""}
    assert len(saved["a"]["feedback_marks"]) == 2
    assert {item["at_seconds"] for item in saved["a"]["feedback_marks"]} == {0.1, 0.4}
    assert saved["b"]["feedback_marks"] == []
    assert next(item for item in restarted.history() if item["id"] == b_id)["feedback_marks"] == []


async def test_new_routes_validate_access_and_feedback_bounds(service):
    original = await service.render(request())
    async with client(service) as api:
        response = await api.post("/api/asmr/comparisons", json={"baseline_id": original["id"], "axis": "effects"})
        assert response.status_code == 200, response.text
        group = response.json()
        path = f"/api/asmr/comparisons/{group['id']}"
        assert (await api.get(path)).status_code == 200
        assert (await api.put(path + "/feedback", json={"preference": "b"})).status_code == 200
        assert (await api.put(path + "/feedback", json={"preference": "unknown"})).status_code == 422
        mark_path = f"/api/asmr/renders/{group['a_id']}/marks"
        assert (await api.post(mark_path, json={"at_seconds": 0.2, "note": "喜欢这里"})).status_code == 200
        for bad in [{"note": "缺位置"}, {"at_seconds": 0.2}, {"at_seconds": 200, "note": "超长"},
                    {"at_seconds": -0.1, "comfort": 3}]:
            assert (await api.post(mark_path, json=bad)).status_code == 422
        assert (await api.get("/api/asmr/comparisons/missing")).status_code == 404
        assert (await api.post("/api/asmr/comparisons", json={"baseline_id": "0" * 32, "axis": "effects"})).status_code == 404
    async with client(service, host="192.168.1.5") as api:
        assert (await api.get(path)).status_code == 403
        assert (await api.post(mark_path, json={"at_seconds": 0.2, "comfort": 3})).status_code == 403
        assert (await api.post("/api/asmr/comparisons", json={"baseline_id": original["id"], "axis": "effects"})).status_code == 403


async def test_failed_pair_commit_cleans_up_both_versions(service, monkeypatch):
    original = await service.render(request())
    original_save = service._save
    count = 0

    def fail_second(*args):
        nonlocal count
        count += 1
        if count == 2:
            raise OSError("disk full")
        return original_save(*args)

    monkeypatch.setattr(service, "_save", fail_second)
    with pytest.raises(OSError):
        await service.compare(ASMRComparisonRequest(baseline_id=original["id"], axis="effects"))
    assert [record["id"] for record in service.history()] == [original["id"]]
    assert not service._busy.locked()
    assert service._speech_cache_stats is None


async def test_corrupt_marks_are_not_silently_overwritten(service):
    original = await service.render(request())
    path = service.audio_path(original["id"]).with_suffix(".marks.json")
    path.write_text("{}", encoding="utf-8")
    assert service.render_record(original["id"])["feedback_marks"] == []
    with pytest.raises(ValueError):
        service.add_feedback_mark(original["id"], ASMRFeedbackMark(at_seconds=0.1, note="新标记"))
    assert path.read_text(encoding="utf-8") == "{}"
