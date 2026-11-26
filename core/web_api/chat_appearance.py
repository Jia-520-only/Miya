"""Explicit private desktop chat generation and one-use appearance grants."""

import json
import logging
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import UUID4, BaseModel, ConfigDict, Field

from core.miya_life_event import LifeEventType, MiyaEvent
from core.miya_soul_state import LifecyclePhase
from core.miya_spine import get_existing_spine
from core.path_resolver import get_config_dir, get_data_dir
from core.web_api.desktop_access import require_local_desktop, resolve_chat_user
from core.web_api.desktop_reply import valid_desktop_session

logger = logging.getLogger(__name__)
IMAGE_MAX = 8 * 1024 * 1024
ART_TTL, GRANT_TTL, ATTEMPT_TTL = 1800, 60, 86400
HEADER = "X-Miya-Desktop-Evidence"
ART_DIR = Path("artwork") / "appearance"


class ChatScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    usg_id: str = Field(min_length=1, max_length=128)

    def scope(self) -> tuple[str, str]:
        if not valid_desktop_session(self.session_id) or self.session_id == "desktop_appearance_device":
            raise HTTPException(400, "桌面会话 ID 无效。")
        return self.session_id, resolve_chat_user(self.usg_id or self.user_id)


class Generate(ChatScope):
    prompt: str = Field(min_length=1, max_length=2000)


class Authorize(ChatScope):
    artifact_id: UUID4


class Redeem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant_id: UUID4
    presentation_id: UUID4
    media_id: UUID4


@dataclass(frozen=True)
class Artifact:
    id: UUID
    scope: tuple[str, str]
    generation_id: UUID
    task_id: str
    prompt_id: str
    png: bytes
    expiry: float

    def ids(self) -> dict:
        ids = {"generation_id": str(self.generation_id), "task_id": self.task_id, "artifact_id": str(self.id)}
        if self.prompt_id:
            ids["comfy_prompt_id"] = self.prompt_id
        return ids


@dataclass
class Attempt:
    scope: tuple[str, str]
    artifact_ids: dict
    presentation_id: UUID
    media_id: UUID
    expiry: float
    outcome: str | None = None
    ended: bool = False


def require_electron_main(request: Request) -> None:
    # Same local-process boundary as the device-only publisher, not authentication
    # against arbitrary native programs on this device.
    if ("origin" in request.headers or "sec-fetch-site" in request.headers
            or request.headers.get(HEADER) != "appearance-v1"):
        raise HTTPException(403, "此操作只接受桌面进程。")


def publish(scope: tuple[str, str], ids: dict, action: str, action_id: str, status: str,
            success: bool | None, summary: str, *, delivery_id: str = "", spine=None) -> None:
    spine = spine if spine is not None else get_existing_spine()
    if spine is None or spine.phase == LifecyclePhase.SHUTDOWN:
        raise HTTPException(503, "生命事件总线不可用。")
    event = MiyaEvent(
        LifeEventType.ACTION_RESULT, source="desktop", actor="miya", event_id=f"{action}:{action_id}",
        correlation_id=ids["generation_id"], payload={
            "platform": "desktop", "session_id": scope[0], "user_id": scope[1],
            "kind": "generation" if action == "art.generate" else "presentation",
            "action": action, "action_id": action_id, "delivery_id": delivery_id,
            "result": {**ids, "status": status, "success": success, "summary": summary},
        },
    )
    # Fail closed before issuing an artifact/grant if its journal record cannot
    # be written. Claimed here means durably recorded, not that a frame was rendered.
    try:
        spine.emit_event(event, claim=True)
    except Exception as exc:
        raise HTTPException(503, "形象行动回执暂时无法保存。") from exc


class ChatAppearance:
    def __init__(self, generate=None, *, data_dir: Path | None = None):
        self._generate = generate
        self._data_dir = data_dir
        self._artifacts: dict[UUID, Artifact] = {}
        self._grants: dict[UUID, tuple[UUID, float]] = {}
        self._attempts: dict[UUID, Attempt] = {}
        self._jobs: dict[tuple[str, str], object | None] = {}

    async def _comfyui(self, prompt: str):
        if self._generate is None:
            from webnet.artnet.providers.comfyui import ComfyUIProvider

            config_dir = get_config_dir() / "artnet"
            try:
                settings = json.loads((config_dir / "providers.json").read_text(encoding="utf-8"))["providers"]["comfyui"]
                if not settings.get("enabled"):
                    raise ValueError("ComfyUI is disabled")
                # Use a known image graph rather than picking the first checkpoint
                # in ComfyUI's mixed image/video checkpoint list.
                if not settings.get("workflow"):
                    settings["workflow"] = json.loads((config_dir / "comfyui_workflows" / "image.json").read_text(encoding="utf-8"))
                self._generate = ComfyUIProvider(settings).generate
            except (KeyError, OSError, ValueError, AttributeError, TypeError) as exc:
                raise HTTPException(503, "ComfyUI 图像工作流未启用或无法读取。") from exc
        return await self._generate(prompt=prompt, provider="comfyui", num_images=1)

    def _image_path(self, artifact_id: UUID) -> Path:
        return (self._data_dir or get_data_dir()) / ART_DIR / f"{artifact_id}.png"

    def _save(self, artifact: Artifact) -> Path:
        path = self._image_path(artifact.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".miya-", suffix=".tmp", delete=False) as out:
                temp = Path(out.name)
                out.write(artifact.png)
                out.flush()
                os.fsync(out.fileno())
            temp.replace(path)
            return path
        finally:
            if temp is not None:
                with suppress(OSError):
                    temp.unlink(missing_ok=True)

    async def status(self, body: ChatScope) -> dict:
        scope = body.scope()
        spine = get_existing_spine()
        if spine is None or spine.phase == LifecyclePhase.SHUTDOWN:
            raise HTTPException(503, "生命事件总线不可用。")
        try:
            generation, receipt = spine.latest_desktop_image(session_id=scope[0], user_id=scope[1])
        except Exception as exc:
            raise HTTPException(503, "暂时无法读取形象回执。") from exc
        result = generation["payload"]["result"] if generation else {}
        presentation = receipt["payload"]["result"] if receipt else {}
        self._prune()
        artifact_id = UUID(result["artifact_id"]) if result.get("artifact_id") else None
        save_status = result.get("save_status", "not_saved")
        file_path = None
        if artifact_id and save_status == "saved":
            path = self._image_path(artifact_id)
            if path.is_file():
                file_path = (Path("data") / ART_DIR / path.name).as_posix()
            else:
                save_status = "missing"
        status = presentation.get("status", "not_requested")
        if status == "authorized" and UUID(presentation["presentation_id"]) not in self._attempts:
            status = "unknown_after_restart"
        return {
            "generation_status": result.get("status", "not_requested"),
            "generation_active": self._jobs.get(scope) is not None,
            "save_status": save_status,
            "saved_path": file_path,
            "presentation_status": status,
            "artifact_id": str(artifact_id) if artifact_id and artifact_id in self._artifacts else None,
        }

    def _prune(self):
        now = monotonic()
        self._artifacts = {k: v for k, v in self._artifacts.items() if v.expiry > now}
        self._grants = {k: v for k, v in self._grants.items() if v[1] > now and v[0] in self._artifacts}
        self._attempts = {k: v for k, v in self._attempts.items() if v.expiry > now}

    def discard_session(self, session_id: str):
        self._artifacts = {k: v for k, v in self._artifacts.items() if v.scope[0] != session_id}
        self._attempts = {k: v for k, v in self._attempts.items() if v.scope[0] != session_id}
        for scope in self._jobs:
            if scope[0] == session_id:
                self._jobs[scope] = None
        self._prune()

    async def generate(self, body: Generate) -> dict:
        scope = body.scope()
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(400, "请输入绘图提示词。")
        self._prune()
        if scope in self._jobs or len(self._jobs) >= 2:
            raise HTTPException(429, "桌面对话已有绘图任务正在进行。")
        job = self._jobs[scope] = object()
        generation_id = uuid4()
        try:
            publish(scope, {"generation_id": str(generation_id)}, "art.generate", f"{generation_id}:request",
                    "requested", None, "已请求 ComfyUI 生成；尚没有生成或展示回执")
            try:
                result = await self._comfyui(prompt)
            except HTTPException:
                if self._jobs.get(scope) is job:
                    publish(scope, {"generation_id": str(generation_id)}, "art.generate", str(generation_id),
                            "output_unconfirmed", None, "绘图服务没有返回可交接的图片；没有展示。")
                raise
            if self._jobs.get(scope) is not job:
                raise HTTPException(410, "原桌面对话已清理。")
            png = result.images[0] if result.success and result.task_id else b""
            if len(png) > IMAGE_MAX or not png.startswith(b"\x89PNG\r\n\x1a\n"):
                ids = {"generation_id": str(generation_id), "task_id": str(result.task_id or "")[:128]}
                summary = "这次 ComfyUI 未返回可交接的 PNG，或图片超过 8 MiB；没有展示。"
                publish(scope, ids, "art.generate", str(generation_id), "output_unconfirmed", None, summary)
                raise HTTPException(502, summary)
            artifact = Artifact(uuid4(), scope, generation_id, str(result.task_id)[:128],
                                str(result.metadata.get("comfy_prompt_id") or "")[:128], png, monotonic() + ART_TTL)
            save_status = "saved"
            path = None
            try:
                path = self._save(artifact)
            except OSError:
                save_status = "save_failed"
                logger.exception("Could not save desktop appearance PNG")
            ids = {**artifact.ids(), "save_status": save_status}
            try:
                publish(scope, ids, "art.generate", str(artifact.generation_id), "generated", True,
                        "图片已生成并收到 PNG，未授权或确认在形象窗展示")
            except Exception:
                if path is not None:
                    with suppress(OSError):
                        path.unlink(missing_ok=True)
                raise
            if len(self._artifacts) >= 8:
                del self._artifacts[next(iter(self._artifacts))]
            self._artifacts[artifact.id] = artifact
            return ids
        finally:
            self._jobs.pop(scope, None)

    async def authorize(self, body: Authorize) -> dict:
        scope = body.scope()
        self._prune()
        artifact = self._artifacts.get(body.artifact_id)
        if artifact is None or artifact.scope != scope:
            raise HTTPException(404, "原对话的生成素材不存在或展示授权期已过。")
        if len(self._grants) >= 32:
            raise HTTPException(429, "展示授权暂时已满。")
        grant_id = uuid4()
        self._grants[grant_id] = (artifact.id, monotonic() + GRANT_TTL)
        return {"grant_id": str(grant_id)}

    async def redeem(self, body: Redeem) -> Response:
        self._prune()
        grant = self._grants.get(body.grant_id)
        if grant is None:
            raise HTTPException(404, "展示授权已使用或已过期。")
        if body.presentation_id in self._attempts or len(self._attempts) >= 512:
            raise HTTPException(409, "展示编号冲突或回执暂时已满。")
        artifact = self._artifacts[grant[0]]
        ids = {**artifact.ids(), "presentation_id": str(body.presentation_id), "media_id": str(body.media_id)}
        publish(artifact.scope, ids, "appearance.authorize", str(body.presentation_id), "authorized", None,
                "已授权本次形象窗展示；尚无呈现确认", delivery_id=str(body.presentation_id))
        del self._grants[body.grant_id]
        self._attempts[body.presentation_id] = Attempt(artifact.scope, ids, body.presentation_id, body.media_id,
                                                       monotonic() + ATTEMPT_TTL)
        return Response(artifact.png, media_type="image/png", headers={"Cache-Control": "no-store"})

    def record(self, body, success: bool | None, summary: str, *, spine=None):
        self._prune()
        attempt = self._attempts.get(body.presentation_id)
        if attempt is None or attempt.media_id != body.media_id or body.media_kind != "image":
            raise HTTPException(404, "找不到本次已授权的展示。")
        ended = body.status.endswith("_after_presentation")
        if ended:
            if attempt.outcome != "presented":
                raise HTTPException(409, "没有收到本次展示的呈现确认。")
            if attempt.ended:
                return
        elif attempt.outcome is not None:
            return  # do not replace an accepted outcome with a late callback
        publish(attempt.scope, attempt.artifact_ids, "appearance.end" if ended else "appearance.present",
                str(attempt.presentation_id), body.status, success, summary,
                delivery_id=str(attempt.presentation_id), spine=spine)
        if ended:
            attempt.ended = True
        else:
            attempt.outcome = body.status

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/api/desktop/appearance/chat", dependencies=[Depends(require_local_desktop)])
        router.add_api_route("/status", self.status, methods=["POST"])
        router.add_api_route("/generate", self.generate, methods=["POST"])
        router.add_api_route("/authorize", self.authorize, methods=["POST"])
        router.add_api_route("/redeem", self.redeem, methods=["POST"], dependencies=[Depends(require_electron_main)])
        return router
