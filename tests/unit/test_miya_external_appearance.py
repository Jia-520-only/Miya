"""The external bridge pairs approved accounts with a live window and adapter receipts."""
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from core.ai_client import AIMessage, OpenAIClient
from core.miya_appearance_intent import FOLLOW_TOOL, appearance_turn, choose_expression, follow_tool
from hub.decision_hub import DecisionHub
from core.miya_external_appearance import (
    TURN_TTL, ExternalAppearance, ExternalAppearanceReceipt, authorized,
)
from core.unified_permission import UnifiedPermissionEngine, get_permission_engine
from core.unified_platform_impl.message_mixin import MessageMixin
from core.unified_platform_impl.weixin_ilink_platform import WeixinIlinkPlatform
from core.web_api.miya_api import MiyaAPI


@pytest.fixture
def owners(tmp_path, monkeypatch):
    path = tmp_path / "permissions.json"
    path.write_text(json.dumps({"superadmins": {
        "owner": {"ids": {"desktop": "owner-desktop", "qqofficial": "open-id", "lark": ["lark-id"],
                          "weixin_ilink": ["owner-wechat"], "future_connector": ["segmented-id"]}},
        "second": {"ids": {"wecom": "employee"}},
    }}))
    engine = UnifiedPermissionEngine(str(path))
    monkeypatch.setattr("core.unified_permission._global_engine", engine)
    return path


def test_uses_existing_primary_owner_without_separate_platform_list(owners):
    assert get_permission_engine().is_superadmin("employee", platform="wecom")
    assert authorized("qqofficial", "open-id")
    assert authorized("weixin_ilink", "owner-wechat")
    assert authorized("future_connector", "segmented-id")
    assert not authorized("qqofficial", "other-account")
    assert not authorized("lark", "open-id")  # same spelling on another platform is not a binding
    assert not authorized("wecom", "employee")  # another superadmin is not the device owner
    owners.unlink()
    assert not authorized("qqofficial", "open-id")


@pytest.mark.parametrize("platform", ["qqofficial", "lark", "wecom", "weixin_ilink", "future_connector"])
def test_bridge_only_releases_a_single_expression_after_acceptance(platform):
    current = [1.0]
    allowed = [True]
    bridge = ExternalAppearance(lambda p, s: p == platform and s == "owner" and allowed[0], lambda: current[0])

    def prepare(key, *, sender="owner", kind="private", group="", media=False):
        return bridge.prepare(platform, sender, key, "message", message_type=kind, group_id=group, has_media=media)

    assert not prepare("no-window")
    assert bridge.poll("window", ["smile"]) is None
    assert not prepare("guest-input", sender="guest")
    assert not prepare("group-input", kind="group", group="room")
    assert not prepare("media-input", media=True)
    capture = prepare("remote-id")
    assert capture
    assert not prepare("remote-id")
    ctx = dict(platform=platform, sender_id="owner", user_id="canonical-owner", message_type="private",
               _life_correlation_id="message")
    with appearance_turn(capture.turn):
        assert follow_tool(ctx)
        assert not follow_tool({**ctx, "sender_id": "guest"})
        assert not follow_tool({**ctx, "_life_correlation_id": "different-turn"})
        assert not follow_tool({**ctx, "group_id": 12})
        assert json.loads(choose_expression(ctx, {"expression": "surprised"}))["status"] == "rejected"
        assert json.loads(choose_expression(ctx, {"expression": "smile"}))["status"] == "proposed"
    assert not follow_tool(ctx)
    assert bridge.poll("window", ["smile"]) is None
    bridge.accepted(capture)
    assert bridge.poll("window", ["smile"]) == {"platform": platform, "expression": "smile"}
    bridge.accepted(capture)
    assert bridge.poll("window", ["smile"]) is None
    assert not prepare("throttled")
    current[0] += 20
    assert not prepare("expired-lease")
    bridge.poll("fresh-window", ["smile"])
    second = prepare("second")
    second.turn.chosen = "smile"
    bridge.poll("after-switch", ["smile"])
    bridge.accepted(second)
    assert bridge.poll("after-switch", ["smile"]) is None
    third = prepare("third")
    third.turn.chosen = "smile"
    bridge.accepted(third)
    allowed[0] = False
    assert bridge.poll("after-switch", ["smile"]) is None


@pytest.mark.parametrize("case", ["slow_reply", "expired_turn", "window_replaced", "window_withdrawn", "newer_reply"])
def test_late_reply_requires_original_live_window_and_current_turn(case, caplog):
    current = 1.0
    bridge = ExternalAppearance(lambda *_: True, lambda: current)

    def prepare(key):
        return bridge.prepare("weixin_ilink", "owner", key, key, message_type="private", group_id="", has_media=False)

    def poll(window="original", **options):
        return bridge.poll(window, ["smile", "thoughtful"], managed=True, **options)

    def advance(seconds):
        nonlocal current
        for _ in range(int(seconds // 2)):
            current += 2
            assert poll() is None
        current += seconds % 2
        assert poll() is None

    poll()
    capture = prepare("slow-input")
    advance(45.39)
    capture.turn.chosen = "smile"
    advance(61.08 if case != "expired_turn" else TURN_TTL)
    if case == "window_replaced":
        assert poll("other") is None
    if case == "window_withdrawn":
        assert poll(allow_external=False) is None
    if case == "newer_reply":
        newer = prepare("new-input")
        newer.turn.action = "show"
        newer.turn.chosen = "thoughtful"
        bridge.accepted(newer)
    with caplog.at_level("INFO", logger="core.miya_external_appearance"):
        bridge.accepted(capture)
    if case == "slow_reply":
        assert poll() == {"platform": "weixin_ilink", "expression": "smile"}
        assert "106.47" in caplog.text
    elif case == "newer_reply":
        assert poll() == {"platform": "weixin_ilink", "action": "show", "expression": "thoughtful"}
        assert "superseded" in caplog.text
    else:
        assert poll() is None
        assert ("turn_expired" if case == "expired_turn" else "lease_changed_or_expired") in caplog.text


@pytest.fixture
def routed_bridge(owners, monkeypatch):
    bridge = ExternalAppearance()
    monkeypatch.setattr("core.miya_external_appearance.external_appearance", bridge)
    monkeypatch.setattr("webnet.ToolNet.pipelines.content_pipeline.get_pipeline",
                        lambda: SimpleNamespace(detect_and_process=AsyncMock(return_value=[])))
    monkeypatch.setattr("core.platform_awareness.get_platform_awareness",
                        lambda: SimpleNamespace(record_activity=lambda *_: None))
    bridge.poll("window", ["smile"])
    return bridge


def wire_model(adapter, expected_tool):
    async def model(message):
        ctx = {**message.content, "_life_correlation_id": str(message.content.get("message_id") or message.message_id)}
        assert bool(follow_tool(ctx)) is expected_tool
        if expected_tool:
            assert json.loads(choose_expression(ctx, {"expression": "smile"}))["status"] == "proposed"
        return "只回文字"

    adapter._miya_core = SimpleNamespace(decision_hub=SimpleNamespace(process_perception_cross_platform=model))
    adapter._tts_should_local = lambda: False
    adapter._after_route = AsyncMock()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,sender,with_receipt,expected_tool", [
    ("private", "segmented-id", True, True),
    ("private", "segmented-id", False, False),
    ("private", "guest", True, False),
    ("group", "segmented-id", True, False),
])
async def test_common_message_assembly_requires_owner_private_text_and_receipt(
        kind, sender, with_receipt, expected_tool, routed_bridge):
    adapter = MessageMixin()
    adapter.platform_id = "future_connector"
    wire_model(adapter, expected_tool)
    receipt = ExternalAppearanceReceipt("incoming") if with_receipt else None
    reply = await adapter.route_to_decision_hub("开心", sender, message_type=kind,
                                                group_id="room" if kind == "group" else "",
                                                extra={"is_owner": True}, appearance_receipt=receipt)
    assert reply == "只回文字"
    assert routed_bridge.poll("window", ["smile"]) is None
    if receipt:
        receipt.accepted()
    assert routed_bridge.poll("window", ["smile"]) == (
        {"platform": "future_connector", "expression": "smile"} if expected_tool else None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted,is_text,inline_reply", [
    (True, True, "只回文字"), (False, True, "只回文字"),
    (True, True, None), (True, True, "  "), (True, True, "x" * 501), (True, False, None),
])
async def test_ilink_only_sends_text_and_releases_after_platform_receipt(
        accepted, is_text, inline_reply, routed_bridge, monkeypatch):
    sdk = ModuleType("weixin_ilink_client")
    sdk.MessageItemType = SimpleNamespace(TEXT=1, IMAGE=2, VOICE=3, FILE=4, VIDEO=5)
    monkeypatch.setitem(sys.modules, "weixin_ilink_client", sdk)
    adapter = WeixinIlinkPlatform()
    wire_model(adapter, is_text)
    model = OpenAIClient(api_key="test", base_url="https://api.example.test/v1", model="test")
    hub = object.__new__(DecisionHub)
    hub.ai_client = model
    arguments = {"expression": "smile"}
    if inline_reply is not None:
        arguments["reply_text"] = inline_reply
    call = SimpleNamespace(id="choose", type="function", function=SimpleNamespace(
        name=FOLLOW_TOOL, arguments=json.dumps(arguments),
    ))
    final = SimpleNamespace(content="只回文字", tool_calls=[])
    answers = [SimpleNamespace(content="", tool_calls=[call]), final] if is_text else [final]
    create = AsyncMock(side_effect=[SimpleNamespace(choices=[SimpleNamespace(message=answer)]) for answer in answers])
    monkeypatch.setattr(model, "client", SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))))

    async def respond(message):
        perception = message.content
        perception["_life_correlation_id"] = str(perception.get("message_id") or message.message_id)
        tool = follow_tool(perception)
        assert bool(tool) is is_text
        if tool:
            assert "reply_text" in tool["function"]["parameters"]["properties"]
        # The production reply context uses the canonical user ID when available.
        tool_context = {"platform": "weixin_ilink", "message_type": "private", "user_id": "canonical-owner"}
        hub._set_reply_tool_context(tool_context, perception)
        return await model.chat([AIMessage(role="user", content="test")], tools=[tool] if tool else [], use_miya_prompt=False)

    adapter._miya_core.decision_hub.process_perception_cross_platform = respond

    async def send_text(sender, response, *, context_token):
        assert (sender, response, context_token) == ("owner-wechat", "只回文字", "test-context")
        assert routed_bridge.poll("window", ["smile"]) is None
        if not accepted:
            raise RuntimeError("platform refused the message")
        return SimpleNamespace(client_id="accepted")

    adapter._client = SimpleNamespace(send_text=AsyncMock(side_effect=send_text))
    adapter._client_ready = True
    items = [SimpleNamespace(type=sdk.MessageItemType.TEXT, text="开心")]
    if not is_text:
        items.append(SimpleNamespace(type=99))
    await adapter._handle_inbound_message(SimpleNamespace(message_id=7, from_user_id="owner-wechat",
                                                        context_token="test-context", items=items))
    adapter._client.send_text.assert_awaited_once()
    assert create.await_count == (2 if is_text and inline_reply != "只回文字" else 1)
    if create.await_count == 2:
        assert json.loads(create.call_args.kwargs["messages"][-1]["content"])["status"] == "proposed"
    assert routed_bridge.poll("window", ["smile"]) == (
        {"platform": "weixin_ilink", "expression": "smile"} if accepted and is_text else None
    )


@pytest.mark.asyncio
async def test_external_poll_requires_a_local_native_window(monkeypatch):
    bridge = ExternalAppearance()
    monkeypatch.setattr("core.miya_external_appearance.external_appearance", bridge)
    app = FastAPI()
    app.include_router(MiyaAPI(decision_hub=SimpleNamespace()).router)
    path = "/api/desktop/appearance/external/poll"
    request = {"lease": "a" * 36, "expressions": ["smile"]}
    native = {"X-Miya-Desktop-Evidence": "appearance-v1"}
    for host, headers, status in [("192.0.2.2", native, 403), ("127.0.0.1", {}, 403),
                                  ("127.0.0.1", {**native, "Origin": "miya-app://dist"}, 403),
                                  ("127.0.0.1", native, 200)]:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(host, 5000)),
                                     base_url="http://localhost", headers=headers) as client:
            response = await client.post(path, json=request)
            assert response.status_code == status
            if status == 200:
                assert response.json() == {"next": None}
                assert (await client.post(path, json={**request, "expressions": ["unknown"]})).status_code == 422
                diagnostics = await client.get("/api/desktop/appearance/external/status", headers=native)
                assert diagnostics.status_code == 200
                assert diagnostics.json() == {
                    "identity_policy": "primary_owner", "window_connected": True, "last_source": None,
                }
            else:
                assert bridge.lease is None


def test_managed_window_uses_current_receipt_even_when_closed(owners):
    bridge = ExternalAppearance()

    def poll(*, enabled=True, visible=False):
        return bridge.poll("window", ["smile"], managed=enabled, visible=visible)

    def prepare(id, sender="owner-wechat"):
        return bridge.prepare("weixin_ilink", sender, id, id, message_type="private", group_id="", has_media=False)

    assert poll() is None
    assert prepare("guest", "guest") is None
    stale, show = prepare("early"), prepare("later")
    for capture, args in ((stale, {"action": "hide"}), (show, {"action": "show", "expression": "smile"})):
        ctx = {"platform": "weixin_ilink", "sender_id": "owner-wechat", "message_type": "private",
               "_life_correlation_id": capture.turn.input_id}
        with appearance_turn(capture.turn):
            assert "action" in follow_tool(ctx)["function"]["parameters"]["properties"]
            assert json.loads(choose_expression(ctx, {"expression": "smile"}))["status"] == "rejected"
            assert json.loads(choose_expression(ctx, args))["status"] == "proposed"
            assert json.loads(choose_expression(ctx, args))["status"] == "rejected"
    assert poll() is None
    bridge.accepted(show)
    bridge.accepted(stale)
    assert poll() == {"platform": "weixin_ilink", "action": "show", "expression": "smile"}
    revoked = prepare("revoked")
    revoked.turn.action = "hide"
    poll(enabled=False, visible=True)
    bridge.accepted(revoked)
    assert poll(enabled=False, visible=True) is None
