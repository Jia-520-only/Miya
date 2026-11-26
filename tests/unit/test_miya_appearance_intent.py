"""Expression choices are scoped proposals, delivered only with an actual desktop ACK."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from core.ai_client import AIMessage, OpenAIClient
from core.miya_appearance_intent import FOLLOW_TOOL, appearance_turn, choose_expression, follow_tool, new_appearance_turn
from core.miya_life_journal import LifeEventJournal
from core.miya_spine import MiyaSpine
from core.web_api.miya_api import MiyaAPI


def context(**overrides):
    return {"platform": "desktop", "message_type": "private", "session_id": "desk", "user_id": "reader",
            "message_id": "test-input", **overrides}


def test_only_configured_keys_on_the_original_turn():
    for bad in (None, [], ["base"], ["/tmp/private.png"], [1], {"smile": True}):
        assert new_appearance_turn("desk", "reader", "test-input", bad) is None
    turn = new_appearance_turn("desk", "reader", "test-input", ["smile", "thoughtful"])
    assert follow_tool(context()) is None
    with appearance_turn(turn):
        properties = follow_tool(context())["function"]["parameters"]["properties"]
        assert properties["expression"]["enum"] == ["smile", "thoughtful", "base"]
        assert "reply_text" not in properties
        for invalid in ({"session_id": "elsewhere"}, {"user_id": "another"}, {"message_id": "stale"},
                        {"message_type": "group"}, {"platform": "qq"}, {"_screen_companion_share": "film"}):
            assert 'rejected' in choose_expression(context(**invalid), {"expression": "smile"})
        for invalid in ({"expression": "surprised"}, {"expression": "smile", "path": "x"}, {"expression": []},
                        {"expression": "smile", "reply_text": "你好"}):
            assert 'rejected' in choose_expression(context(), invalid)
        assert 'proposed' in choose_expression(context(), {"expression": "thoughtful"})
        assert 'rejected' in choose_expression(context(), {"expression": "smile"})
    assert turn.chosen == "thoughtful"
    assert follow_tool(context()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exposed", [True, False])
async def test_model_choice_stays_on_the_scoped_tool_path(monkeypatch, exposed):
    model = OpenAIClient(api_key="test", base_url="https://api.example.test/v1", model="test")
    call = SimpleNamespace(id="choose", type="function", function=SimpleNamespace(
        name=FOLLOW_TOOL, arguments='{"expression":"smile"}',
    ))
    final = SimpleNamespace(content="这个可真好笑。", tool_calls=[])
    create = AsyncMock(side_effect=[SimpleNamespace(choices=[SimpleNamespace(message=answer)]) for answer in (
        SimpleNamespace(content="", tool_calls=[call]), final,
    )])
    monkeypatch.setattr(model, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    model.set_tool_context(context())
    turn = new_appearance_turn("desk", "reader", "test-input", ["smile"])
    with appearance_turn(turn):
        tools = [follow_tool(context())] if exposed else [{"type": "function", "function": {"name": "other"}}]
        reply = await model.chat([AIMessage(role="user", content="test")], tools=tools, use_miya_prompt=False)
    assert reply == final.content
    assert turn.chosen == ("smile" if exposed else None)
    assert ('"proposed"' if exposed else '"rejected"') in create.call_args.kwargs["messages"][-1]["content"]
    assert 'rejected' in await model._dispatch_tool_execution(FOLLOW_TOOL, {}, context())


@pytest.mark.asyncio
async def test_only_ack_in_the_original_local_desktop_chat_releases_choice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("core.miya_spine._spine_instance", MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db")))
    choices = []

    async def respond(msg):
        if follow_tool(msg.content):
            choices.append(msg.content["content"])
            assert json.loads(choose_expression(msg.content, {"expression": "smile"}))["status"] == "proposed"
        return "我笑了。"

    commit = AsyncMock()
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(
        process_perception_cross_platform=respond, commit_displayed_desktop_reply=commit,
    )).router)

    def client(host="127.0.0.1", origin="miya-app://dist"):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 45000)),
                                 base_url="http://localhost", headers={"Origin": origin})

    base = {"usg_id": "reader", "session_id": "desk", "platform": "desktop", "await_display_receipt": True,
            "appearance_expressions": ["smile"], "screen_companion_session_id": None}
    async with client() as local, client("192.0.2.10") as remote, client(origin="https://example.test") as foreign:
        off = await local.post("/api/chat/send", json={**base, "message": "disabled", "appearance_expressions": []})
        shared = await local.post("/api/chat/send", json={**base, "message": "film", "screen_companion_session_id": uuid4().hex})
        assert off.json()["success"] and shared.json()["success"] and not choices
        res = await local.post("/api/chat/send", json={**base, "message": "ordinary chat"})
        assert res.json()["success"] and "appearance_expression" not in res.json()
        assert choices == ["ordinary chat"]
        receipt = {"session_id": "desk", "reply_id": res.json()["reply_id"]}
        for untrusted in (remote, foreign):
            assert (await untrusted.post("/api/chat/displayed", json=receipt)).status_code == 403
        assert (await local.post("/api/chat/displayed", json={**receipt, "session_id": "other"})).status_code == 404
        assert not commit.called
        assert (await local.post("/api/chat/displayed", json=receipt)).json() == {"success": True, "appearance_expression": "smile"}
        commit.assert_awaited_once()
        assert "appearance_expression" not in commit.await_args.args[0]


@pytest.mark.asyncio
async def test_desktop_management_releases_choice_only_after_original_displayed_reply(monkeypatch, tmp_path):
    from core.miya_external_appearance import ExternalAppearance

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("core.miya_spine._spine_instance", MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db")))
    bridge = ExternalAppearance()
    monkeypatch.setattr("core.miya_external_appearance.external_appearance", bridge)
    lease = str(uuid4())

    def poll():
        return bridge.poll(lease, [], managed=True, visible=False, allow_external=False)

    assert poll() is None

    async def respond(msg):
        assert json.loads(choose_expression(msg.content, {"action": "show"}))["status"] == "proposed"
        return "我来打开。"

    commit = AsyncMock()
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(
        process_perception_cross_platform=respond, commit_displayed_desktop_reply=commit,
    )).router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                 headers={"Origin": "miya-app://dist"}) as client:
        response = await client.post("/api/chat/send", json={"message": "开小窗", "session_id": "desk",
            "user_id": "reader", "platform": "desktop", "await_display_receipt": True, "input_id": uuid4().hex})
        assert response.json()["success"], response.json()
        reply_id = response.json()["reply_id"]
        assert poll() is None
        receipt = {"session_id": "desk", "reply_id": reply_id}
        assert (await client.post("/api/chat/displayed", json={**receipt, "session_id": "other"})).status_code == 404
        assert (await client.post("/api/chat/displayed", json=receipt)).json() == {"success": True}
        assert poll() == {"platform": "desktop", "action": "show"}
        assert (await client.post("/api/chat/displayed", json=receipt)).status_code == 200
        assert poll() is None
        commit.assert_awaited_once()
