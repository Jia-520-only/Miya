"""Miya's own camera loop must feed the path that turns seeing into speaking.

Written after measuring a real gap. ``core/vision_context`` is the store the
camera-aware proactive trigger reads, and it was written *only* by the desktop
browser's frame handover (``/api/camera/result`` and ``camera_event``). With no
window open her autonomous loop still looked every thirty seconds and still
wrote impressions - but the event trigger read an empty store, so a wave or a
sit-down seen by her own eyes could never become a line.

Four places held camera state and only one of them was wired to her voice. These
tests pin the wiring rather than the storage, because that is where the failure
was: the function existed and nothing called it.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _clear_camera_events() -> None:
    """Drop the process-local camera events so each test sees only its own."""
    from core.vision_context import get_vision_context

    store = get_vision_context()
    store._events.clear()  # noqa: SLF001 - there is no public reset, by design


@pytest.fixture()
def chat_system(monkeypatch):
    from core.proactive_chat import get_proactive_chat_system

    system = get_proactive_chat_system()

    class _AI:
        async def chat(self, **_kwargs):
            return "刚看到你挥手啦。"

    monkeypatch.setattr(system, "ai_client", _AI(), raising=False)
    monkeypatch.setattr("core.camera_control.read_state",
                        lambda: {"autonomous": True, "mode": "companion"}, raising=False)
    system._last_camera_event_key = ""  # noqa: SLF001
    system._last_camera_event_time = 0.0  # noqa: SLF001
    system._last_trigger_by_type.clear()  # noqa: SLF001
    return system


def test_a_reading_from_her_own_loop_is_readable_by_the_trigger():
    from core.vision_context import get_vision_context, record_camera_event

    _clear_camera_events()
    record_camera_event(
        kind="wave",
        summary="看到你在画面里，像是在跟你挥手。",
        confidence=0.9,
        mode="autonomous",
        camera_indices=[0],
        faces=1,
    )

    event = get_vision_context().latest(source="camera")
    assert event is not None, "她自己的观察必须写进这条主动链路读的存储"
    assert event["kind"] == "wave"
    assert event["status"] == "success"
    assert event["source"] == "camera"
    assert time.time() - float(event["timestamp"]) < 5
    assert event["camera_indices"] == [0]


def test_a_raw_camera_event_does_not_bypass_miyas_own_voice_decision(chat_system):
    """A stored sensor event is context, not an automatic message proposal."""
    from core.vision_context import record_camera_event

    _clear_camera_events()
    record_camera_event(kind="wave", summary="像是在跟你挥手。", confidence=0.9)

    result = asyncio.run(chat_system._check_and_respond_once(1523878699))

    assert result is None or not result.should_respond
    _clear_camera_events()


def test_active_download_blocks_a_contradictory_proactive_reply(chat_system, monkeypatch):
    from core.proactive_chat import ChatContext

    target_id = 1523878699
    chat_system._context_cache[target_id] = ChatContext(
        chat_type="private", target_id=target_id, platform="weixin_ilink",
    )
    monkeypatch.setattr(chat_system, "_is_in_quiet_hours", lambda: False)
    monkeypatch.setattr(chat_system, "_check_cooldown", lambda _target: True)
    monkeypatch.setattr(chat_system, "_check_rate_limits", lambda _target: True)
    monkeypatch.setattr("core.jmcomic_jobs.download_busy", lambda *_args: True)

    result = asyncio.run(chat_system._check_and_respond_once(target_id, "继续下载"))

    assert result is None


def test_states_are_not_published_as_events():
    """A gesture is an event; "still" and "sitting" are states.

    Publishing states here would have her comment every time he simply sat
    quietly - the activity tracker already owns those, and it requires a
    duration before believing them.
    """
    from mcpserver.screen_vision.vision_agent import _GESTURE_EVENT_KINDS

    assert {"wave", "sit_down", "stand_up", "walk"} <= set(_GESTURE_EVENT_KINDS)
    assert not ({"still", "sitting", "standing", "typing", "low_confidence"}
                & set(_GESTURE_EVENT_KINDS))


def test_the_observation_loop_actually_publishes_them():
    """Source-level, because the disease here is "nobody calls it".

    The store, the trigger and the gesture list can all be correct while the
    loop that sees Jia never writes to any of them.
    """
    source = (ROOT / "mcpserver" / "screen_vision" / "vision_agent.py").read_text(encoding="utf-8")
    assert "record_camera_event" in source, \
        "自主观察循环没有把事件写进主动链路读的存储"


def test_camera_state_changes_are_booked_as_events_not_small_talk():
    """Source-level: the send callback must tell the coordinator which budget.

    Camera state changes reach the coordinator through the generic send callback,
    which defaulted to the *voice* allowance. The log showed the consequence -
    "来源 camera 的发言配额已满" - while the separate event allowance sat unused,
    so an arrival could be refused as if it were small talk.
    """
    source = (ROOT / "hub" / "decision_hub.py").read_text(encoding="utf-8")
    assert "EVENT if trigger_type == \"camera_aware\"" in source, \
        "摄像头状态变化必须走事件额度，而不是和她的话抢发言额度"
