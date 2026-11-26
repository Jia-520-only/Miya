import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from core.proactive_coordinator import ProactiveCoordinator
from core.web_api import screen_companion as companion
from core.web_api.miya_api import MiyaAPI


@pytest.mark.parametrize("proactive,quiet", [(False, False), (True, True), (True, False)])
def test_companion_policy_and_delivery(monkeypatch, proactive, quiet):
    app = FastAPI()
    record_output = AsyncMock()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(record_screen_companion_output=record_output)).router)
    ai = Mock(chat=AsyncMock(return_value="She paused before answering."))
    default_delivery = Mock(return_value=True)
    coordinator = ProactiveCoordinator()
    coordinator.configure(ai_client=ai, send_callback=default_delivery)
    context_provider = AsyncMock(return_value="Earlier companion speech")
    coordinator.set_context_provider(context_provider)
    monkeypatch.setattr(coordinator, "_in_quiet_hours", lambda: quiet)
    monkeypatch.setattr(companion, "get_proactive_coordinator", lambda: coordinator)
    monkeypatch.setattr(companion, "SUBTITLE_GAP", 0)

    def ocr(text, *, include_accessibility):
        assert not include_accessibility
        return {"status": "success", "elements": [
            {"text": text, "bbox": (0.3, 0.78, 0.7, 0.84), "confidence": 0.98}
        ] if text else []}

    monkeypatch.setattr(companion, "analyze_local_screen", ocr)

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
            root = "/api/screen/companion"
            started = await client.post(root, json={"proactive": True} if proactive else {})
            assert started.is_success, started.text
            session_id = started.json()["session_id"]
            url = f"{root}/{session_id}"

            async def frame(text=""):
                response = await client.post(url + "/frame", json={"image_data": text})
                assert response.is_success, response.text
                return response.json()

            try:
                expected = ai.chat.return_value if proactive and not quiet else ""
                for reaction in (expected, ""):
                    await frame("First caption")
                    await frame("Second caption")
                    assert not (await frame())["reaction"]
                    task = companion._sessions[session_id].pending
                    if task:
                        await task
                    if reaction:
                        record_output.assert_not_awaited()
                    result = await frame()
                    assert result["captions"][-2:] == ["First caption", "Second caption"]
                    assert result["reaction"] == reaction
                    if reaction:
                        record_output.assert_awaited_once_with(
                            reaction, session_id=session_id, delivery_id=result["delivery_id"],
                        )
                    assert not (await frame())["reaction"]
                if not expected:
                    ai.chat.assert_not_awaited()
                if expected:
                    assert context_provider.await_args.args[3]["companion_session_id"] == session_id
                    messages = ai.chat.await_args.kwargs["messages"]
                    assert "Earlier companion speech" in messages[-1].content
                else:
                    context_provider.assert_not_awaited()
                assert record_output.await_count == bool(expected)
                assert len(coordinator._sent_at) == bool(expected)
                default_delivery.assert_not_called()
            finally:
                assert (await client.delete(url)).is_success
            assert (await client.post(url + "/frame", json={"image_data": ""})).status_code == 404

    asyncio.run(run())


@pytest.mark.parametrize("operation", ["frame", "ask"])
def test_ending_drops_in_flight_request(monkeypatch, operation):
    async def run():
        app = FastAPI()
        app.include_router(companion.create_screen_companion_router())
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release_ocr = threading.Event()

        def ocr(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release_ocr.wait(5)
            return {"status": "success", "elements": []}

        async def answer(*args):
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(companion, "analyze_local_screen", ocr)
        monkeypatch.setattr(companion.ScreenVisionService, "_vision_mode", lambda *_: "cloud")
        monkeypatch.setattr(companion, "_validate_camera_image", lambda _: None)
        monkeypatch.setattr(companion.ScreenVisionService, "_analyze_with_miya_vision", answer)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1234)), base_url="http://test") as client:
            root = "/api/screen/companion"
            session_id = (await client.post(root, json={})).json()["session_id"]
            url = f"{root}/{session_id}"
            pending = asyncio.create_task(client.post(f"{url}/{operation}", json={"image_data": "test"}))
            try:
                await asyncio.wait_for(started.wait(), 2)
                assert (await client.delete(url)).is_success
            finally:
                release_ocr.set()
            assert (await asyncio.wait_for(pending, 2)).status_code == 404
            assert session_id not in companion._sessions

    asyncio.run(run())


def test_idle_session_expires(monkeypatch):
    async def run():
        monkeypatch.setattr(companion, "SESSION_TTL", 0.0)
        session_id = (await companion.start_companion(companion.CompanionOptions()))["session_id"]
        await asyncio.sleep(0.01)
        assert session_id not in companion._sessions

    asyncio.run(run())

def test_subtitle_skips_malformed_ocr_elements():
    result = {
        "elements": [
            {"text": "坏坐标", "bbox": [0.2, "oops", 0.8, 0.9], "confidence": 0.99},
            {"text": "坏置信度", "bbox": [0.2, 0.78, 0.8, 0.86], "confidence": float("nan")},
            {"text": "合法字幕", "bbox": [0.3, 0.78, 0.7, 0.86], "confidence": 0.98},
            {"text": "缺字段"},
            "不是对象",
        ]
    }

    assert companion._subtitle(result) == "合法字幕"

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local", "cloud"])
async def test_question_uses_existing_memory_and_delivers_only_real_replies(monkeypatch, tmp_path, mode):
    from core import miya_spine
    from core.miya_life_event import LifeEventType
    from core.miya_life_journal import LifeEventJournal
    from hub.decision_hub import DecisionHub
    from memory.context_identity import ContextIdentity

    hub = object.__new__(DecisionHub)
    store = AsyncMock()
    hub.memory_manager = SimpleNamespace(store_unified_memory=store)
    spine = miya_spine.MiyaSpine(event_journal=LifeEventJournal(tmp_path / "life.sqlite3"))
    monkeypatch.setattr(miya_spine, "_spine_instance", spine)
    monkeypatch.setattr(companion.ScreenVisionService, "_vision_mode", lambda *_: mode)
    monkeypatch.setattr(companion, "_validate_camera_image", lambda _: None)
    vision = AsyncMock(return_value="她把钥匙留在了桌上。")
    monkeypatch.setattr(companion.ScreenVisionService, "_analyze_with_miya_vision", vision)
    app = FastAPI()
    app.include_router(companion.create_screen_companion_router(hub))
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        root = "/api/screen/companion"
        session_id = (await client.post(root, json={})).json()["session_id"]
        url = f"{root}/{session_id}"
        try:
            response = await client.post(url + "/ask", json={"image_data": "not stored", "question": "她留下了什么？"})
            assert response.is_success
            data = response.json()
        finally:
            await client.delete(url)
    receipts = [event for event in spine.event_history if event.event_type == LifeEventType.ACTION_RESULT]
    if mode == "local":
        assert data["kind"] == "captions"
        assert not data["delivery_id"]
        vision.assert_not_awaited()
        store.assert_not_awaited()
        assert not receipts
        return
    assert data["message"] == vision.return_value
    received, spoken = store.await_args_list
    assert received.kwargs == {"role": "user"}
    assert spoken.kwargs == {"role": "assistant"}
    assert received.args[0]["content"] == "她留下了什么？"
    event = spoken.args[0]
    assert event["response"] == data["message"]
    assert "session_id" not in event  # same timeline as the default desktop conversation
    assert ContextIdentity.from_perception(event) == ContextIdentity.from_perception({
        "platform": "desktop", "user_id": ContextIdentity.resolve("desktop_user").user_id,
    })
    assert event["_meta"] == {
        "source": "screen_companion", "delivery_id": data["delivery_id"],
        "delivery_status": "handed_off", "companion_session_id": session_id,
    }
    assert len(receipts) == 1
    assert receipts[0].correlation_id == data["delivery_id"]
    assert receipts[0].payload["result"]["status"] == "handed_off"
    assert receipts[0].payload["result"]["success"] is None
    recalled = spine.recall_action_experiences(
        user_id=event["user_id"], platform="desktop", query="刚才陪看时你说过什么",
    )
    assert [item["correlation_id"] for item in recalled] == [data["delivery_id"]]


@pytest.mark.asyncio
async def test_remote_client_cannot_create_desktop_companion_session():
    app = FastAPI()
    app.include_router(companion.create_screen_companion_router())
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/screen/companion", json={})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_companion_context_only_includes_prior_speech_from_the_same_share(monkeypatch):
    from hub.decision_hub import DecisionHub
    from memory.context_assembler import ContextAssembler, ContextMessage
    from memory.context_identity import ContextIdentity

    hub = object.__new__(DecisionHub)
    hub.memory_net = None
    source = {"source": "screen_companion", "companion_session_id": "share"}
    messages = [
        ContextMessage("assistant", "previous speech", "", source),
        ContextMessage("assistant", "another window", "", {**source, "companion_session_id": "other"}),
        ContextMessage("user", "private question", "", source),
        ContextMessage("assistant", "private chat", "", {}),
        ContextMessage("assistant", "group chat", "", {**source, "group_id": "group"}),
    ]
    monkeypatch.setattr(ContextAssembler, "load_dialogue", AsyncMock(return_value=messages))
    identity = ContextIdentity.resolve("desktop_user", "", "desktop")
    assert await hub._screen_companion_context(identity, "share") == '同一次陪看里已经说过的话：["previous speech"]'
    assert await hub._screen_companion_context(identity, "unknown") == ""


@pytest.mark.asyncio
async def test_foreground_turn_keeps_seeing_but_drops_unspoken_comment(monkeypatch):
    session = companion.CompanionSession(proactive=True)
    monkeypatch.setitem(companion._sessions, "share", session)
    now = companion.time.monotonic()
    session.observe("Still relevant", now - 2)
    session.reaction = companion.CompanionReaction("Not said yet", "delivery", now + 10)
    started = asyncio.Event()

    async def pending_comment():
        started.set()
        await asyncio.Future()

    session.pending = asyncio.create_task(pending_comment())
    pending = session.pending
    await started.wait()
    with companion.companion_chat_turn("share"):
        with companion.companion_chat_turn("share"):
            assert session.chat_turns == 2
        assert session.chat_turns == 1
        assert session.take_reaction(now) is None
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not session.observe("During the reply", now)
        assert not session.observe("We can still see", now + 1)
        assert not session.observe("", now + 10)
        assert "We can still see" in companion.companion_chat_context("share")["recent_ocr_subtitles"]
    assert session.chat_turns == 0
    assert not session.observe("", now + 11)
    session.observe("Next scene", now + 12)
    session.observe("Next subtitle", now + 13)
    assert session.observe("", now + 20) == ["Next scene", "Next subtitle"]


def test_chat_context_uses_only_fresh_ocr_and_ends_with_share(monkeypatch):
    session = companion.CompanionSession()
    monkeypatch.setitem(companion._sessions, "share", session)
    assert companion.companion_chat_context("") == {"state": "not_shared"}
    assert companion.companion_chat_context("share") == {"state": "no_fresh_observation"}
    now = companion.time.monotonic()
    session.observe("Expired subtitle", now - 32)
    session.observe("Bridge subtitle", now - 6)
    session.observe("Current subtitle", now - 1)
    assert companion.companion_chat_context("share") == {
        "state": "sharing", "recent_ocr_subtitles": ["Bridge subtitle", "Current subtitle"],
    }
    session.last_frame_at = now - companion.REACTION_FRESHNESS - 1
    assert companion.companion_chat_context("share") == {"state": "no_fresh_observation"}
    companion._remove("share")
    assert companion.companion_chat_context("share") == {"state": "ended"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "platform", "send_handle", "expected"), [
    ("127.0.0.1", "desktop", True, True),
    ("192.0.2.1", "desktop", True, False),
    ("127.0.0.1", "qq", True, False),
    ("127.0.0.1", "desktop", False, False),
])
async def test_normal_chat_routes_the_share_reference_without_rewriting_the_message(
    monkeypatch, host, platform, send_handle, expected,
):
    # The API passes the capability, not an OCR prompt or image in the user message.
    share_id = "a" * 32
    session = companion.CompanionSession()
    session.observe("We are watching this", companion.time.monotonic())
    monkeypatch.setitem(companion._sessions, share_id, session)

    async def reply(message):
        perception = message.content
        assert perception["content"] == "你刚才怎么看？"
        assert bool(perception.get("_screen_companion_share")) is expected
        assert session.chat_turns == int(expected)
        assert "We are watching this" not in str(perception)
        if expected:
            assert companion.companion_chat_context(perception["_screen_companion_share"])["recent_ocr_subtitles"] == [
                "We are watching this",
            ]
        from fastapi import HTTPException

        # Stop before the route's unrelated persistence/playback effects.
        raise HTTPException(status_code=418, detail="reached hub")

    handler = AsyncMock(side_effect=reply)
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(process_perception_cross_platform=handler)).router)
    transport = httpx.ASGITransport(app=app, client=(host, 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        body = {"message": "你刚才怎么看？", "platform": platform}
        if send_handle:
            body["screen_companion_session_id"] = share_id
        response = await client.post("/api/chat/send", json=body)
    assert "reached hub" in response.json()["error"]
    handler.assert_awaited_once()
    perception = handler.await_args.args[0].content
    assert bool(perception.get("_screen_companion_share")) is expected
    assert session.chat_turns == 0
