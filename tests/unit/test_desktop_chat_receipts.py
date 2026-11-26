import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from core.conversation_history import ConversationHistoryManager
from core.web_api import conversation_recollections
from core.web_api.desktop_reply import DesktopReplies
from core.web_api.miya_api import MiyaAPI
from hub.decision_hub import DecisionHub
from hub.memory_manager import MemoryManager
from memory.context_assembler import ContextAssembler
from memory.context_identity import ContextIdentity


def client(app, host="127.0.0.1", origin="miya-app://dist"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 40000)),
        base_url="http://localhost", headers={"Origin": origin},
    )


def turn(session, content):
    return {"session_id": session, "message": content, "usg_id": "desktop-test", "await_display_receipt": True}


@pytest.mark.asyncio
async def test_only_displayed_desktop_reply_enters_spoken_history_in_the_original_session(monkeypatch, tmp_path):
    from core.miya_spine import MiyaSpine

    monkeypatch.chdir(tmp_path)
    spine = MiyaSpine()
    monkeypatch.setattr("core.miya_spine._spine_instance", spine)
    cache = ConversationHistoryManager()
    rows = []

    async def store_dialogue(**values):
        rows.append(SimpleNamespace(**values))
        return values["metadata"]["memory_event_id"]

    async def get_dialogue_history(session_id=None, platform=None, **_):
        # A broad user-only retrieval deliberately sees both sessions.
        return [row for row in rows if (session_id is None or row.session_id == session_id)
                and (platform is None or row.platform == platform)]

    monkeypatch.setattr("memory.get_dialogue_history", get_dialogue_history)
    monkeypatch.setattr("memory.working_memory.get_working_memory", lambda: SimpleNamespace(add_message=lambda **_: None))
    monkeypatch.setattr("memory.lifebook.get_lifebook", lambda: None)
    monkeypatch.setattr("hub.decision_hub.get_historian", lambda: SimpleNamespace(process_after_response=AsyncMock()))
    monkeypatch.setattr("core.conversation_manager.get_conversation_manager", lambda: SimpleNamespace(get_history=AsyncMock(return_value=[])))
    hub = object.__new__(DecisionHub)
    hub.memory_net = SimpleNamespace(conversation_history=cache)
    hub.memory_manager = object.__new__(MemoryManager)
    hub.memory_manager.memory_net = hub.memory_net
    hub.memory_manager.time_tracker = None
    hub.memory_manager._bus = SimpleNamespace(store_dialogue=store_dialogue)
    hub.proactive_chat = None
    hub._last_soul_output = {"reflection": "unrelated shared state"}

    async def handle(message):
        p = message.content
        assert p["_desktop_receipt_required"] is True
        assert ContextIdentity.from_perception(p).explicit_session
        await hub.memory_manager.store_user_message(p)
        if p["session_id"] == "room-a":
            p["_turn_soul_output"] = {"reflection": "room-a only"}
        return f"reply to {p['content']}"

    hub.process_perception_cross_platform = handle
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=hub).router)
    async with client(app) as http:
        a, b = await asyncio.gather(
            http.post("/api/chat/send", json=turn("room-a", "only in A")),
            http.post("/api/chat/send", json=turn("room-b", "only in B")),
        )
        a, b = a.json(), b.json()
        assert a["session_id"] == "room-a" and a["soul"] == {"reflection": "room-a only"}, a
        assert b["session_id"] == "room-b" and b["soul"] is None, b
        assert all(row.role == "user" for row in rows)
        before = await http.get("/api/chat/get_session", params={"session_id": "room-b"})
        assert [v["content"] for v in before.json()["data"]["history"]] == ["only in B"]
        wrong = await http.post("/api/chat/displayed", json={"session_id": "room-b", "reply_id": a["reply_id"]})
        assert wrong.status_code == 404
        valid = {"session_id": "room-a", "reply_id": a["reply_id"]}
        duplicates = await asyncio.gather(*(http.post("/api/chat/displayed", json=valid) for _ in range(3)))
        assert all(r.status_code == 200 for r in duplicates)
        assert [row.content for row in rows if row.role == "assistant"] == ["reply to only in A"]
        first = await http.get("/api/chat/get_session", params={"session_id": "room-a"})
        history = first.json()["data"]["history"]
        assert [row["message_id"] for row in history] == [a["input_id"], a["reply_id"]]
        assert history[-1]["reply_to_message_id"] == a["input_id"]
        a_events = [event for event in spine.event_history if event.correlation_id == a["input_id"]]
        receipts = [event.payload["result"] for event in a_events if event.event_type == "action.result"]
        assert [receipt["status"] for receipt in receipts] == ["handed_off", "displayed"]
        assert [receipt["success"] for receipt in receipts] == [None, True]
        context = ContextAssembler(hub.memory_net)
        for session, expected in (("room-a", ["only in A", "reply to only in A"]), ("room-b", ["only in B"])):
            identity = ContextIdentity.resolve("desktop-test", platform="desktop", session_id=session)
            assert [m.content for m in await context.load_dialogue(identity)] == expected
        await cache.flush()
        sessions = await http.get("/api/chat/sessions")
        assert {item["session_id"] for item in sessions.json()["data"]} == {"room-a", "room-b"}

    async with client(app, host="192.0.2.40") as remote:
        assert (await remote.post("/api/chat/send", json=turn("room-b", "remote"))).status_code == 403
        assert (await remote.post("/api/chat/displayed", json=valid)).status_code == 403
        sessions = await remote.get("/api/chat/sessions")
        assert sessions.json()["data"] == []


@pytest.mark.asyncio
async def test_retry_failed_receipt_and_never_promote_an_expired_draft(monkeypatch):
    replies = DesktopReplies()
    p = {"session_id": "one", "user_id": "user", "message_id": "input", "content": "hi"}
    reply_id = await replies.handoff(p, "draft")
    commit = AsyncMock(side_effect=[OSError("temporary failure"), None])
    with pytest.raises(HTTPException) as rejected:
        await replies.displayed("one", reply_id, commit)
    assert rejected.value.status_code == 503
    await replies.displayed("one", reply_id, commit)
    await replies.displayed("one", reply_id, commit)
    assert commit.await_count == 2
    expired = await replies.handoff(p, "never displayed")
    monkeypatch.setattr(replies._pending[expired], "expires_at", 0)
    with pytest.raises(HTTPException) as missing:
        await replies.displayed("one", expired, commit)
    assert missing.value.status_code == 404
    assert commit.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("host,origin,allowed", [
    ("127.0.0.1", "miya-app://dist", True),
    ("::1", "http://localhost:5173", True),
    ("192.0.2.7", "miya-app://dist", False),
    ("127.0.0.1", "https://untrusted.example", False),
    ("127.0.0.1", "null", False),
])
async def test_recollection_routes_check_desktop_access_before_read_or_write(monkeypatch, host, origin, allowed):
    app = FastAPI()
    app.include_router(conversation_recollections.router)
    store = SimpleNamespace(list=lambda: [], create=lambda **_: {}, get=lambda _: {}, delete=lambda _: True)
    monkeypatch.setattr(conversation_recollections, "_store", store)
    async with client(app, host=host, origin=origin) as http:
        for method, path, body in (
            ("GET", "", None), ("GET", "/one", None), ("DELETE", "/one", None),
            ("POST", "", {"title": "one", "session_id": "one", "messages": [{"role": "user", "content": "one"}]}),
        ):
            response = await http.request(method, f"/api/recollections{path}", json=body)
            assert response.status_code == (200 if allowed else 403), response.text


@pytest.mark.asyncio
async def test_adjacent_identical_desktop_replies_keep_their_distinct_ids(monkeypatch):
    meta = {"canonical_user_id": "reader", "platform": "desktop"}
    first = SimpleNamespace(role="assistant", content="是呀", timestamp="2026-10-01T12:00:00", metadata={
        **meta, "memory_event_id": "first",
    })
    second = SimpleNamespace(role="assistant", content="是呀", timestamp="2026-10-01T12:00:01", metadata={
        **meta, "memory_event_id": "second",
    }, user_id="reader")
    monkeypatch.setattr("memory.get_dialogue_history", AsyncMock(return_value=[second]))
    context = ContextAssembler(history_manager=SimpleNamespace(get_history=AsyncMock(return_value=[first])))
    messages = await context.load_dialogue(ContextIdentity.resolve("reader", platform="desktop", session_id="room"))
    assert [msg.metadata["memory_event_id"] for msg in messages] == ["first", "second"]
