"""Desktop intent is a proposal; only the consent routes may allocate a share."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from core.ai_client import AIMessage, OpenAIClient
from core.miya_life_journal import LifeEventJournal
from core.miya_spine import MiyaSpine
from core.screen_companion_intent import (
    INVITATION_SCHEMA,
    INVITATION_TOOL,
    CompanionInvitationTurn,
    can_offer_companion_invitation,
    companion_invitation_turn,
    companion_reply_tools,
    request_companion_invitation,
)
from core.web_api import desktop_reply, screen_companion
from core.web_api.miya_api import MiyaAPI


def turn(**overrides):
    return {
        "platform": "desktop", "session_id": "cinema", "usg_id": "reader", "message": "今晚这段，想和你一块看。",
        "await_display_receipt": True, "can_choose_companion_window": True, "screen_companion_session_id": None,
        **overrides,
    }


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(screen_companion, "_sessions", {})
    ocr = Mock(return_value={"status": "success", "elements": []})
    monkeypatch.setattr(screen_companion, "analyze_local_screen", ocr)
    spine = MiyaSpine(event_journal=LifeEventJournal(tmp_path / "events.db"))
    monkeypatch.setattr("core.miya_spine._spine_instance", spine)
    captures = []

    async def reply(msg):
        p = msg.content
        captures.append(p)
        if can_offer_companion_invitation(p) and p["content"] != "聊聊这个功能怎么设计":
            assert '"pending"' in request_companion_invitation(p, {})
            assert '"pending"' in request_companion_invitation(p, {})
            return "好呀，你想让我看哪一个窗口？"
        return "我们聊聊。"

    commit = AsyncMock()
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace(
        process_perception_cross_platform=reply, commit_displayed_desktop_reply=commit,
    )).router)
    yield app, ocr, commit, spine, captures
    for key in list(screen_companion._sessions):
        screen_companion._remove(key)


def http(app, host="127.0.0.1", origin="miya-app://dist"):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(host, 40000)),
        base_url="http://localhost", headers={"Origin": origin},
    )


async def stage(client):
    response = (await client.post("/api/chat/send", json=turn())).json()
    assert response["success"] is True, response
    assert 0 < response["screen_companion_invitation"]["expires_in_ms"] <= 120_000
    return response, {key: response[key] for key in ("session_id", "reply_id")}


def results(spine, input_id):
    return [e.payload["result"]["status"] for e in spine.event_history
            if e.correlation_id == input_id and e.event_type == "action.result"]


@pytest.mark.asyncio
async def test_invitation_requires_display_and_explicit_one_time_confirmation(rig):
    app, ocr, commit, spine, captures = rig
    async with http(app) as client:
        # A discussion with no structured tool action does not create a picker.
        text_only = await client.post("/api/chat/send", json=turn(message="聊聊这个功能怎么设计"))
        assert "screen_companion_invitation" not in text_only.json()
        response, invite = await stage(client)
        assert not screen_companion._sessions
        ocr.assert_not_called()
        assert (await client.post("/api/screen/companion", json={"invitation": invite})).status_code == 409
        assert (await client.post("/api/chat/displayed", json=invite)).status_code == 200
        commit.assert_awaited_once()
        assert (await client.post("/api/screen/companion", json={
            "invitation": {**invite, "session_id": "other"},
        })).status_code == 404
        assert results(spine, response["input_id"]) == ["handed_off", "displayed", "awaiting_consent"]
        assert not screen_companion._sessions

        attempts = await asyncio.gather(*(client.post("/api/screen/companion", json={"invitation": invite}) for _ in range(2)))
        assert sorted(attempt.status_code for attempt in attempts) == [200, 404]
        share = next(attempt.json()["session_id"] for attempt in attempts if attempt.status_code == 200)
        assert len(screen_companion._sessions) == 1
        ocr.assert_not_called()  # A handle is not a usable observation.
        assert results(spine, response["input_id"])[-1] == "awaiting_frame"

        frame = await client.post(f"/api/screen/companion/{share}/frame", json={"image_data": "test-frame"})
        assert frame.status_code == 200
        ocr.assert_called_once_with("test-frame", include_accessibility=False)
        await client.post("/api/chat/send", json=turn(session_id="other", screen_companion_session_id=share))
        assert captures[-1]["_screen_companion_share"] == ""
        await client.post("/api/chat/send", json=turn(screen_companion_session_id=share))
        assert captures[-1]["_screen_companion_share"] == share
        await client.delete(f"/api/screen/companion/{share}")
        assert (await client.post(f"/api/screen/companion/{share}/frame", json={"image_data": "late"})).status_code == 404

    assert results(spine, response["input_id"])[-3:] == ["awaiting_frame", "observed", "ended"]
    recalled = spine.recall_action_experiences(user_id="reader", platform="desktop", session_id="cinema")
    assert any(event["payload"]["action"] == "screen_companion.observe" for event in recalled)
    assert "test-frame" not in str(recalled)
    assert not spine.recall_action_experiences(user_id="reader", platform="desktop", session_id="other", query="选窗")


@pytest.mark.asyncio
async def test_denied_expired_and_full_invites_never_allocate_a_share(rig, monkeypatch):
    app, ocr, _, spine, _ = rig
    async with http(app) as client:
        response, invite = await stage(client)
        await client.post("/api/chat/displayed", json=invite)
        assert (await client.post("/api/screen/companion/invitation/decline", json=invite)).status_code == 200
        assert (await client.post("/api/screen/companion", json={"invitation": invite})).status_code == 404
        assert results(spine, response["input_id"])[-1] == "declined"
        _, expired = await stage(client)
        await client.post("/api/chat/displayed", json=expired)
        with monkeypatch.context() as clock:
            now = desktop_reply.time.monotonic()
            clock.setattr(desktop_reply, "time", SimpleNamespace(monotonic=lambda: now + 121))
            assert (await client.post("/api/screen/companion", json={"invitation": expired})).status_code == 404
        assert not screen_companion._sessions
        last, exhausted = await stage(client)
        await client.post("/api/chat/displayed", json=exhausted)
        for i in range(8):
            screen_companion._sessions[str(i)] = screen_companion.CompanionSession()
        assert (await client.post("/api/screen/companion", json={"invitation": exhausted})).status_code == 429
        assert results(spine, last["input_id"])[-1] == "failed"
        assert len(screen_companion._sessions) == 8
    ocr.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("host", "origin", "overrides", "code"), [
    ("192.0.2.4", "miya-app://dist", {}, 403),
    ("127.0.0.1", "https://remote.test", {}, 403),
    ("127.0.0.1", "miya-app://dist", {"platform": "qq"}, 403),
    ("127.0.0.1", "miya-app://dist", {"can_choose_companion_window": False}, 200),
    ("127.0.0.1", "miya-app://dist", {"screen_companion_session_id": "a" * 32}, 200),
    ("127.0.0.1", "miya-app://dist", {"screen_companion_session_id": "invalid"}, 200),
])
async def test_ineligible_turn_cannot_propose(rig, host, origin, overrides, code):
    app, ocr, _, _, _ = rig
    async with http(app, host, origin) as client:
        response = await client.post("/api/chat/send", json=turn(**overrides))
        assert response.status_code == code
        assert "screen_companion_invitation" not in response.json()
        if code == 403 and overrides.get("platform") != "qq":
            assert (await client.post("/api/screen/companion/invitation/decline", json={
                "session_id": "cinema", "reply_id": "b" * 32,
            })).status_code == 403
    ocr.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("offer", "arguments", "expected"), [
    (True, "{}", True),
    (False, "{}", False),
    (True, '{"window":"any"}', False),
])
async def test_model_function_call_only_proposes_inside_its_offered_turn(monkeypatch, offer, arguments, expected):
    legacy_capture = "mcp_screen_vision_screenshot"
    ordinary = {"type": "function", "function": {"name": "ordinary"}}
    legacy = {"type": "function", "function": {"name": legacy_capture}}
    model = OpenAIClient(api_key="test", model="cloud-model", base_url="https://api.example.test/v1")
    tool_call = SimpleNamespace(id="one", type="function", function=SimpleNamespace(
        name=INVITATION_TOOL, arguments=arguments,
    ))
    first = SimpleNamespace(content="", tool_calls=[tool_call])
    second = SimpleNamespace(content="选一个窗口吧。", tool_calls=[])
    create = AsyncMock(side_effect=[SimpleNamespace(choices=[SimpleNamespace(message=answer)]) for answer in (first, second)])
    monkeypatch.setattr(model, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))
    dispatch = AsyncMock()
    monkeypatch.setattr(model, "_execute_tool_call", dispatch)
    context = {"platform": "desktop", "message_type": "private", "session_id": "cinema", "message_id": "one",
               "_screen_companion_share": ""}
    model.set_tool_context(context)
    scope = CompanionInvitationTurn("cinema", "one")
    with companion_invitation_turn(scope):
        assert not can_offer_companion_invitation({**context, "message_id": "another"})
        tools = companion_reply_tools([ordinary, legacy], selected_window=True, offer_invitation=offer)
        assert tools == ([ordinary, INVITATION_SCHEMA] if offer else [ordinary])
        reply = await model.chat([AIMessage(role="user", content="有个片段想和你一起看。")], tools=tools, use_miya_prompt=False)
    assert reply == second.content
    assert scope.proposed is expected
    assert not can_offer_companion_invitation(context)
    assert ('"pending"' if expected else '"rejected"') in create.call_args.kwargs["messages"][-1]["content"]
    dispatch.assert_not_called()
    assert '"rejected"' in await model._dispatch_tool_execution(legacy_capture, {}, context)


@pytest.mark.asyncio
async def test_observation_failure_can_recover_and_expiry_releases_the_share(rig):
    app, ocr, _, spine, _ = rig
    ocr.side_effect = [{"status": "unavailable", "message": "OCR unavailable"}, {"status": "partial", "elements": []}]
    async with http(app) as client:
        response, invite = await stage(client)
        await client.post("/api/chat/displayed", json=invite)
        share = (await client.post("/api/screen/companion", json={"invitation": invite})).json()["session_id"]
        path = f"/api/screen/companion/{share}/frame"
        assert (await client.post(path, json={"image_data": "one"})).json()["status"] == "unavailable"
        assert screen_companion.companion_chat_context(share)["state"] == "no_fresh_observation"
        assert (await client.post(path, json={"image_data": "two"})).json()["status"] == "partial"
        assert screen_companion.companion_chat_context(share)["state"] == "sharing"
        screen_companion._expire_companion(share)
        await asyncio.sleep(0)
        assert screen_companion.companion_chat_context(share)["state"] == "ended"
    assert results(spine, response["input_id"])[-4:] == ["awaiting_frame", "unavailable", "observed", "expired"]


@pytest.mark.asyncio
async def test_inherited_context_does_not_outlive_turn():
    ctx = {"platform": "desktop", "message_type": "private", "session_id": "cinema", "message_id": "one",
           "_screen_companion_share": ""}
    closed = asyncio.Event()

    async def late_tool():
        await closed.wait()
        return request_companion_invitation(ctx, {})

    scope = CompanionInvitationTurn("cinema", "one")
    with companion_invitation_turn(scope):
        task = asyncio.create_task(late_tool())
    closed.set()
    assert '"rejected"' in await task
    assert not scope.proposed


def test_collaboration_does_not_cache_the_turn_local_tool():
    from core.model_collaboration_engine import ModelCollaborationEngine

    config = SimpleNamespace(provider="openai", name="test", base_url="https://api.example.test/v1")
    engine = object.__new__(ModelCollaborationEngine)
    client = Mock()
    engine._client_cache = {f"{config.provider}:{config.name}:{config.base_url}": client}
    normal = {"type": "function", "function": {"name": "ordinary"}}
    context = {"session_id": "new-room"}
    assert engine._create_client(config, tools=[normal, INVITATION_SCHEMA], context=context) is client
    client.set_tool_context.assert_called_once_with(context)
    assert client.set_tool_registry.call_args.args[0]() == [normal]
