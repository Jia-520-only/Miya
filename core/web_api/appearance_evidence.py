"""Appearance receipts: device-local by default; scoped only after a grant."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import UUID4, BaseModel, ConfigDict

from core.miya_life_event import LifeEventType, MiyaEvent
from core.miya_soul_state import LifecyclePhase
from core.miya_spine import get_existing_spine
from core.web_api.chat_appearance import ChatAppearance, require_electron_main
from core.web_api.desktop_access import require_local_desktop

_DETAILS = {
    "presented": (True, "形象窗已收到素材呈现信号；不代表用户看到了"),
    "load_failed": (False, "形象素材加载或解码失败"),
    "unknown_timeout": (None, "形象窗在观察期内没有收到呈现信号"),
    "closed_before_presentation": (None, "形象窗关闭时还没有呈现确认"),
    "replaced_before_presentation": (None, "形象素材切换时还没有呈现确认"),
    "interrupted_before_presentation": (None, "形象窗中断时还没有呈现确认"),
    "closed_after_presentation": (True, "已确认呈现的形象窗已关闭"),
    "replaced_after_presentation": (True, "已确认呈现的形象素材已切换"),
    "interrupted_after_presentation": (True, "已确认呈现的形象展示后来中断"),
}


class AppearanceEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    presentation_id: UUID4
    media_id: UUID4
    media_kind: Literal["image", "video"]
    conversation_scoped: bool = False
    status: Literal[
        "presented", "load_failed", "unknown_timeout", "closed_before_presentation",
        "replaced_before_presentation", "interrupted_before_presentation", "closed_after_presentation",
        "replaced_after_presentation", "interrupted_after_presentation",
    ]


def create_router(chat: ChatAppearance | None = None) -> APIRouter:
    router = APIRouter()

    @router.post("/api/desktop/appearance/evidence", status_code=204,
                 dependencies=[Depends(require_local_desktop), Depends(require_electron_main)])
    async def accept_appearance_evidence(body: AppearanceEvidence) -> Response:
        return record_appearance_evidence(body, chat)

    return router


def record_appearance_evidence(body: AppearanceEvidence, chat: ChatAppearance | None) -> Response:
    spine = get_existing_spine()
    if spine is None or spine.phase == LifecyclePhase.SHUTDOWN:
        raise HTTPException(503, "生命事件总线不可用。")

    delivery_id = str(body.presentation_id)
    ended = body.status.endswith("_after_presentation")
    success, summary = _DETAILS[body.status]
    if body.conversation_scoped:
        if chat is None:
            raise HTTPException(404, "没有找到已授权的会话展示。")
        chat.record(body, success, summary, spine=spine)
        return Response(status_code=204)
    spine.emit_event(MiyaEvent(
        LifeEventType.ACTION_RESULT, source="desktop", actor="miya",
        correlation_id=delivery_id, event_id=f"appearance:{delivery_id}:{'end' if ended else 'outcome'}",
        payload={
            "platform": "desktop", "session_id": "desktop_appearance_device",
            "kind": "presentation", "action": "appearance.end" if ended else "appearance.present",
            "action_id": f"appearance:{delivery_id}", "delivery_id": delivery_id,
            "result": {
                "status": body.status, "success": success, "summary": summary,
                "media_id": str(body.media_id), "media_kind": body.media_kind,
            },
        },
    ))
    return Response(status_code=204)


router = create_router()
