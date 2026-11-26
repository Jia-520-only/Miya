"""Local creative presets and consent-gated picture cards for desktop chat."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import UUID4, BaseModel, Field

from core.miya_picture_intent import PictureProposal, PictureTurn
from core.path_resolver import get_data_dir
from core.web_api.chat_appearance import require_electron_main
from core.web_api.desktop_access import require_local_desktop, resolve_chat_user
from core.web_api.desktop_reply import RECEIPT_TTL, DesktopReplies, valid_desktop_session
from core.web_api.miya_art_references import COLLECTION_STYLE, local_reference_parameters
from core.web_api.miya_creative_library import INPUT_LIMIT, CreativeLibrary

logger = logging.getLogger(__name__)
OFFER_COOLDOWN = 600.0
DRAW_TIMEOUT = 1200.0
RESULT_TTL = 1800.0
MAX_CARDS = 64
MAX_WINDOW_PNG = 8 * 1024 * 1024
NO_STORE = {"Cache-Control": "no-store"}


def local_workshop():
    from mcpserver.art_service.comfyui import ComfyUIWorkshop

    return ComfyUIWorkshop(data_dir=get_data_dir() / "artwork" / "miya_creations")


def local_owner(user_id: str) -> str:
    return str(resolve_chat_user(user_id))


class PresetWrite(BaseModel):
    id: UUID4 | None = None
    kind: Literal["outfit", "place", "style"]
    name: str = Field(min_length=1, max_length=60)
    description: str = Field(min_length=1, max_length=600)
    image_data: str | None = Field(default=None, max_length=4 * ((INPUT_LIMIT + 2) // 3))


class CardScope(BaseModel):
    session_id: str = Field(max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    reply_id: str = Field(pattern=r"^[0-9a-f]{32}$")


@dataclass
class PictureCard:
    scope: tuple[str, str]
    reply_id: str
    proposal: PictureProposal
    issued_at: float
    expires_at: float
    state: str = "offered"
    message: str = ""
    image: Path | None = None

    def status(self) -> dict:
        return {"state": self.state, "message": self.message}


class MiyaCreative:
    def __init__(self, replies: DesktopReplies, library: CreativeLibrary | None = None, workshop_factory=local_workshop):
        self.replies = replies
        self.library = library if library is not None else CreativeLibrary(get_data_dir() / "miya" / "creative_library.sqlite3")
        self.workshop_factory = workshop_factory
        self.cards: dict[str, PictureCard] = {}
        self.drawing: asyncio.Task | None = None

    def _available(self, owner: str, now: float) -> bool:
        for key, card in list(self.cards.items()):
            if now >= card.expires_at:
                del self.cards[key]
        return len(self.cards) < MAX_CARDS and not any(
            card.scope[1] == owner and now - card.issued_at < OFFER_COOLDOWN for card in self.cards.values()
        )

    def turn(self, session: str, owner: str, input_id: str, *, autonomous: bool = False,
             manual: bool = True) -> PictureTurn | None:
        if not self._available(owner, time.monotonic()):
            return None
        return PictureTurn((session, owner), input_id, lambda: self.library.list(owner, include_style=False),
                           lambda choice: self.library.selection(owner, choice), autonomous=autonomous, manual=manual)

    def managed_turn(self, session: str, owner: str, input_id: str, *, platform: str, sender: str) -> PictureTurn | None:
        if self.drawing is not None and not self.drawing.done():
            return None
        turn = self.turn(session, owner, input_id, autonomous=True, manual=False)
        if turn:
            turn.managed, turn.platform, turn.sender = True, platform, sender
        return turn

    def start_managed(self, turn: PictureTurn, share: Callable[[Path], None]) -> None:
        """Start once the originating text receipt confirms delivery."""
        now = time.monotonic()
        proposal = turn.proposal
        if not turn.managed or not proposal or proposal.mode not in {"draft", "share"}:
            return
        if (self.drawing is not None and not self.drawing.done()) or not self._available(turn.scope[1], now):
            logger.info("[弥娅创作] 暂缓自主作画 | platform=%s | 已有任务或处于冷却期", turn.platform)
            return
        if not self._claim_autonomous():
            logger.info("[弥娅创作] 暂缓自主作画 | platform=%s | 本机额度已用完或暂不可用", turn.platform)
            return
        logger.info("[弥娅创作] 文字回执已确认，自主作画开始 | platform=%s | mode=%s", turn.platform, proposal.mode)
        # Keep the cooldown record internal. No chat card or media URL is sent to an adapter.
        card = PictureCard(turn.scope, "", proposal, now, now + DRAW_TIMEOUT + RESULT_TTL, state="drawing")
        self.cards[uuid4().hex] = card

        async def generate():
            await self._generate(card)
            if proposal.mode == "share" and card.state == "ready" and card.image:
                share(card.image)

        self.drawing = asyncio.create_task(generate(), name="miya-managed-picture")

    def _claim_autonomous(self) -> bool:
        try:
            return self.library.claim_autonomous_drawing(time.time())
        except (OSError, sqlite3.Error):
            return False

    def offer(self, turn: PictureTurn | None, reply_id: str) -> dict | None:
        now = time.monotonic()
        if turn is None or turn.proposal is None or not self._available(turn.scope[1], now):
            return None
        key = uuid4().hex
        proposal = turn.proposal
        if not (turn.manual if proposal.mode == "ask" else turn.autonomous):
            return None
        ttl = RECEIPT_TTL if proposal.mode == "ask" else 30.0
        self.cards[key] = PictureCard(turn.scope, reply_id, proposal, now, now + ttl)
        return {"id": key, "prompt": proposal.prompt if proposal.mode != "draft" else "",
                "mode": proposal.mode, "expires_in_ms": int(ttl * 1000)}

    def discard_session(self, session: str) -> None:
        for key, card in list(self.cards.items()):
            if card.scope[0] == session:
                del self.cards[key]

    def _card(self, key: str, scope: CardScope) -> PictureCard:
        card = self.cards.get(key)
        if (card is None or time.monotonic() >= card.expires_at or card.reply_id != scope.reply_id
                or not valid_desktop_session(scope.session_id)
                or card.scope != (scope.session_id, local_owner(scope.user_id))):
            raise HTTPException(404, "这张递图卡已失效，或不属于当前对话。")
        return card

    async def _generate(self, card: PictureCard) -> None:
        started = time.monotonic()
        try:
            async with asyncio.timeout(DRAW_TIMEOUT):
                try:
                    parameters, scene = await asyncio.to_thread(self.library.selection, card.scope[1], card.proposal)
                except LookupError:
                    card.state, card.message = "error", "所选衣服或地点已删除，请让弥娅重新选。"
                    return
                parameters.update(num_images=1, allow_transparency=False)
                workshop = self.workshop_factory()
                references = {"scene_reference": scene} if scene is not None else {}
                style = await asyncio.to_thread(self.library.style, card.scope[1])
                if style is None:
                    try:
                        style = await asyncio.to_thread((self.library.path.parent / COLLECTION_STYLE).read_bytes)
                    except FileNotFoundError:
                        pass  # Existing installs can still draw with the original main reference.
                if style is not None:
                    references["style_reference"] = style
                parameters.update(await local_reference_parameters(workshop, references))
                result = await workshop.handle({"action": "generate", "workflow": "miya_reference",
                                                "prompt": card.proposal.prompt, "parameters_json": parameters})
                if result.get("status") != "queued":
                    raise ValueError("drawing was not queued")
                prompt_id = str(UUID(result["prompt_id"]))
                logger.info("[弥娅创作] ComfyUI 已排队 | task=%s | seconds=%.2f", prompt_id, time.monotonic() - started)
                while True:
                    result = await workshop.handle({"action": "get_task", "prompt_id": prompt_id, "wait_seconds": 15})
                    state = result.get("status")
                    if state not in {"queued", "running"}:
                        break
                    await asyncio.sleep(2)
                if state == "needs_review":
                    card.state = "needs_review"
                    card.message = "候选图未通过不透明 PNG 检查，没有放进聊天。"
                    return
                paths = result.get("local_paths", [])
                if state != "success" or len(paths) != 1:
                    raise ValueError("no deliverable picture")
                image = Path(paths[0]).resolve()
                if (not image.is_relative_to((workshop.data_dir / prompt_id).resolve())
                        or image.suffix.lower() != ".png" or not image.is_file()):
                    raise ValueError("invalid local drawing output")
                card.image, card.state = image, "ready"
        except TimeoutError:
            card.state, card.message = "error", "本机绘图等待超时。任务可能仍在 ComfyUI 队列中，未自动重试。"
        except Exception:
            logger.warning("Miya desktop picture failed", exc_info=True)
            card.state, card.message = "error", "这次没拿到成图，请检查本机 ComfyUI 和弥娅的月光主参考图。"
        finally:
            finished = time.monotonic()
            card.expires_at = finished + RESULT_TTL
            logger.info("[弥娅创作] 绘图结束 | state=%s | seconds=%.2f", card.state, finished - started)

    async def start(self, key: str, scope: CardScope, *, autonomous: bool = False) -> dict:
        card = self._card(key, scope)
        if autonomous != (card.proposal.mode != "ask"):
            raise HTTPException(404, "此绘图意向不能通过这个入口启动。")
        if card.state != "offered":
            return card.status()
        self.replies.require_displayed(scope.session_id, scope.reply_id, card.scope[1])
        if self.drawing is not None and not self.drawing.done():
            raise HTTPException(409, "弥娅还在画上一张，请稍后再点。")
        if autonomous and not self._claim_autonomous():
            card.state = "error"
            card.message = "未启动：本机自主创作额度已用完或暂不可用。"
            return card.status()
        card.state = "drawing"
        card.expires_at = time.monotonic() + DRAW_TIMEOUT + RESULT_TTL
        self.drawing = asyncio.create_task(self._generate(card), name="miya-desktop-picture")
        return card.status()

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/api/desktop/creative", dependencies=[Depends(require_local_desktop)])

        def library_call(method, *args):
            try:
                return method(*args)
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except (OSError, sqlite3.Error) as exc:
                raise HTTPException(503, "本机素材库暂时不可用。") from exc

        @router.get("/library")
        def list_entries(user_id: str, response: Response):
            response.headers.update(NO_STORE)
            return {"entries": library_call(self.library.list, local_owner(user_id))}

        @router.post("/library")
        def save_entry(user_id: str, body: PresetWrite):
            return {"id": library_call(self.library.save, local_owner(user_id), body.id,
                                       body.kind, body.name, body.description, body.image_data)}

        @router.delete("/library/{entry_id}", status_code=204)
        def delete_entry(entry_id: UUID4, user_id: str):
            library_call(self.library.delete, local_owner(user_id), entry_id)
            return Response(status_code=204)

        @router.get("/library/{entry_id}/image")
        def entry_image(entry_id: UUID4, user_id: str):
            png = library_call(self.library.image, local_owner(user_id), entry_id)
            return Response(png, media_type="image/png", headers=NO_STORE)

        @router.post("/offers/{key}/start")
        async def start_card(key: str, scope: CardScope):
            return await self.start(key, scope)

        @router.post("/offers/{key}/begin-autonomous")
        async def begin_autonomous(key: str, scope: CardScope):
            status = await self.start(key, scope, autonomous=True)
            # The caller can initiate a private draft, but never inspect its progress or image.
            return {"state": "private"} if self._card(key, scope).proposal.mode == "draft" else status

        @router.post("/offers/{key}/status")
        async def card_status(key: str, scope: CardScope):
            card = self._card(key, scope)
            if card.proposal.mode == "draft":
                raise HTTPException(404, "没有可打开的分享卡。")
            return card.status()

        def ready_image(key: str, scope: CardScope):
            card = self._card(key, scope)
            if (card.proposal.mode == "draft" or card.state != "ready"
                    or not card.image or not card.image.is_file()):
                raise HTTPException(404, "没有可打开的成图。")
            return card

        @router.post("/offers/{key}/follow-image", dependencies=[Depends(require_electron_main)])
        def follow_image(key: str, scope: CardScope):
            card = ready_image(key, scope)
            if card.proposal.mode != "share":
                raise HTTPException(404, "这张图没有自动展示授权。")
            return window_png_response(card.image)

        @router.post("/offers/{key}/image")
        async def card_image(key: str, scope: CardScope):
            card = ready_image(key, scope)
            return FileResponse(card.image, media_type="image/png", headers=NO_STORE)

        return router


def window_png_response(image: Path) -> Response:
    try:
        with image.open("rb") as stream:
            png = stream.read(MAX_WINDOW_PNG + 1)
    except OSError as exc:
        raise HTTPException(404, "这张画暂时无法打开。") from exc
    if len(png) > MAX_WINDOW_PNG or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(422, "小窗只接受不超过 8 MiB 的本机 PNG。")
    return Response(png, media_type="image/png", headers=NO_STORE)
