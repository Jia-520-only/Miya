"""Short-lived desktop handoffs. Only confirmed text becomes spoken dialogue."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from uuid import uuid4

from fastapi import HTTPException

from core.miya_action import track_action

logger = logging.getLogger(__name__)
_SESSION = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")
RECEIPT_TTL = 600.0
INVITATION_TTL = 120.0
MAX_HANDOFFS = 256


def valid_desktop_session(value: object) -> bool:
    return isinstance(value, str) and bool(_SESSION.fullmatch(value)) and not value.startswith(("user_", "group_"))


@dataclass
class DesktopHandoff:
    session_id: str
    scope: dict
    expires_at: float
    perception: dict | None
    committing: asyncio.Task | None = None
    expiry: asyncio.TimerHandle | None = None
    invitation_expires_at: float = 0.0
    appearance_expression: str | None = None
    on_displayed: Callable[[], None] | None = None


class DesktopReplies:
    """Staged text is process-local, bounded, and deliberately not recovered as speech."""

    def __init__(self):
        self._pending: dict[str, DesktopHandoff] = {}

    def _expire(self, reply_id: str) -> None:
        item = self._pending.pop(reply_id, None)
        if item and item.expiry:
            item.expiry.cancel()

    def discard_session(self, session_id: str) -> None:
        for reply_id, item in list(self._pending.items()):
            if item.session_id == session_id and not item.committing:
                self._expire(reply_id)

    async def handoff(self, perception: dict, response: str, *, companion_invitation: bool = False,
                      appearance_expression: str | None = None, on_displayed: Callable[[], None] | None = None) -> str:
        reply_id = uuid4().hex
        scope = {
            "platform": "desktop",
            "session_id": perception["session_id"],
            "user_id": perception["user_id"],
            "request_id": perception["message_id"],
            "message_id": reply_id,
            "delivery_id": reply_id,
        }
        if len(self._pending) >= MAX_HANDOFFS:
            completed = next((key for key, entry in self._pending.items() if entry.perception is None), None)
            if completed is None:
                raise HTTPException(503, "桌面消息回执暂时已满。")
            self._expire(completed)
        # Keep only the material needed by the spoken-memory path. No screenshots,
        # prompt evidence, provider scratchpad, or tool context survive the turn.
        spoken = {
            "platform": "desktop", "message_type": "private",
            "session_id": scope["session_id"], "user_id": scope["user_id"],
            "content": perception["content"], "response": response,
            "_tts_client_playback": perception.get("_tts_client_playback", False),
            "message_id": reply_id, "reply_to_message_id": scope["request_id"],
            "_meta": {
                "source": "desktop_turn", "source_message_id": reply_id,
                "memory_event_id": f"desktop::{reply_id}", "delivery_status": "displayed",
                "reply_to_message_id": scope["request_id"],
            },
        }
        item = DesktopHandoff(scope["session_id"], scope, time.monotonic() + RECEIPT_TTL, spoken,
                              appearance_expression=appearance_expression, on_displayed=on_displayed)
        if companion_invitation:
            item.invitation_expires_at = time.monotonic() + INVITATION_TTL
        item.expiry = asyncio.get_running_loop().call_later(RECEIPT_TTL, self._expire, reply_id)
        self._pending[reply_id] = item
        async with track_action("message.handoff", scope, kind="delivery") as feedback:
            feedback.result = {"status": "handed_off", "success": None, "summary": "等待桌面显示回执"}
        return reply_id

    def companion_invitation(self, reply_id: str) -> dict:
        item = self._pending[reply_id]
        return {"expires_in_ms": max(0, int((item.invitation_expires_at - time.monotonic()) * 1000))}

    def take_companion_invitation(self, session_id: str, reply_id: str) -> dict:
        item = self._pending.get(reply_id)
        if not item or item.session_id != session_id or item.invitation_expires_at <= time.monotonic():
            raise HTTPException(404, "这次选窗邀请已失效，可以再叫弥娅一起看。")
        if item.perception is not None:
            raise HTTPException(409, "请等这条回复显示后再选窗。")
        # Atomic before any await. A reply is not a reusable sharing grant.
        item.invitation_expires_at = 0.0
        return item.scope.copy()

    def require_displayed(self, session_id: str, reply_id: str, user_id: str) -> None:
        item = self._pending.get(reply_id)
        if (not item or item.session_id != session_id or str(item.scope["user_id"]) != user_id
                or item.expires_at <= time.monotonic()):
            raise HTTPException(404, "这条桌面回复已失效。")
        if item.perception is not None:
            raise HTTPException(409, "请等原对话里的回复显示后再画。")

    async def displayed(self, session_id: str, reply_id: str, commit) -> str | None:
        item = self._pending.get(reply_id)
        if not item or item.session_id != session_id or item.expires_at <= time.monotonic():
            raise HTTPException(404, "桌面回复回执无效或已过期。")
        if item.perception is None:
            return item.appearance_expression  # duplicate acknowledgement
        if item.committing is None:
            # One commit per reply even if a client retries while the first ACK
            # is still in progress or the HTTP caller disconnects.
            item.committing = asyncio.create_task(self._commit(item, commit), name="desktop-reply-displayed")
        try:
            await asyncio.shield(item.committing)
            return item.appearance_expression
        except Exception as exc:
            logger.warning("桌面回复记忆写入失败 reply=%s: %s", reply_id, exc)
            raise HTTPException(503, "桌面回复回执暂时无法保存。") from exc

    @staticmethod
    async def _commit(item: DesktopHandoff, commit) -> None:
        try:
            spoken = item.perception
            if spoken is None:
                return
            await commit(spoken)
            item.perception = None
            on_displayed, item.on_displayed = item.on_displayed, None
            if on_displayed is not None:
                on_displayed()
            async with track_action("message.display", item.scope, kind="delivery") as feedback:
                feedback.result = {"status": "displayed", "success": True, "summary": "桌面消息已显示"}
            if item.invitation_expires_at > time.monotonic():
                async with track_action("screen_companion.invite", item.scope, kind="companion") as feedback:
                    feedback.result = {"status": "awaiting_consent", "success": None, "summary": "已邀请选窗，尚未共享"}
        finally:
            item.committing = None
