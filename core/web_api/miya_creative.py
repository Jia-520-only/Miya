"""Local creative presets and consent-gated picture cards for desktop chat."""

import asyncio
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import UUID4, BaseModel, Field

from core.miya_picture_intent import PictureProposal, PictureTurn
from core.path_resolver import get_config_dir, get_data_dir
from core.web_api.chat_appearance import require_electron_main
from core.web_api.desktop_access import require_local_desktop, resolve_chat_user
from core.web_api.desktop_reply import RECEIPT_TTL, DesktopReplies, valid_desktop_session
from core.web_api.miya_art_references import COLLECTION_STYLE, local_reference_parameters
from core.web_api.miya_creative_library import INPUT_LIMIT, CreativeLibrary
from mcpserver.art_service.miya_creator import build_miya_negative_prompt, build_miya_prompt
from mcpserver.art_service.miya_reference import inspect_reference_output
from webnet.artnet.providers.proxy_image import ProxyImageProvider

logger = logging.getLogger(__name__)
MANUAL_OFFER_COOLDOWN = 600.0
MAX_MANUAL_CARDS = 64
DRAW_TIMEOUT = 1200.0
RESULT_TTL = 1800.0
MAX_WINDOW_PNG = 8 * 1024 * 1024
NO_STORE = {"Cache-Control": "no-store"}


def creation_dir() -> Path:
    return get_data_dir() / "artwork" / "miya_creations"


def cloud_provider() -> ProxyImageProvider | None:
    try:
        settings = json.loads((get_config_dir() / "artnet" / "providers.json").read_text(encoding="utf-8"))
        config = settings["providers"]["proxy_image"]
        if config.get("enabled"):
            provider = ProxyImageProvider(config)
            if provider.api_key:
                return provider
    except (OSError, KeyError, TypeError, AttributeError, ValueError):
        logger.info("[弥娅创作] 中转站绘图配置不可用")
    return None


def local_workshop():
    from mcpserver.art_service.comfyui import ComfyUIWorkshop

    return ComfyUIWorkshop(data_dir=creation_dir())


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
    engine: str | None = None
    stage: str = "queued"
    window_queued: bool = False
    fallback_reason: str = ""

    def status(self) -> dict:
        return {"state": "error" if self.state == "timed_out" else self.state, "message": self.message}


class MiyaCreative:
    def __init__(self, replies: DesktopReplies, library: CreativeLibrary | None = None,
                 workshop_factory=local_workshop, cloud_factory=cloud_provider):
        self.replies = replies
        self.library = library if library is not None else CreativeLibrary(get_data_dir() / "miya" / "creative_library.sqlite3")
        self.workshop_factory = workshop_factory
        self.cloud_factory = cloud_factory
        self.cards: dict[str, PictureCard] = {}
        self.drawing: asyncio.Task | None = None
        self._draw_lock = asyncio.Lock()

    def _expire_cards(self) -> None:
        now = time.monotonic()
        for key, card in list(self.cards.items()):
            if card.state != "drawing" and now >= card.expires_at:
                del self.cards[key]

    def _manual_available(self, owner: str, now: float) -> bool:
        manual_cards = [card for card in self.cards.values() if card.proposal.mode == "ask"]
        return len(manual_cards) < MAX_MANUAL_CARDS and not any(
            card.scope[1] == owner and now - card.issued_at < MANUAL_OFFER_COOLDOWN for card in manual_cards
        )

    def drawing_status(self, owner: str) -> list[dict]:
        self._expire_cards()
        drawings = [(key, card) for key, card in reversed(self.cards.items())
                    if card.scope[1] == owner and card.proposal.mode != "ask" and card.state != "offered"]
        # Keep the active task visible even when there are several jobs behind it.
        drawings.sort(key=lambda item: item[1].state != "drawing" or item[1].engine is None)
        return [{"id": key, "mode": card.proposal.mode, "engine": card.engine,
                 "requested_engine": card.proposal.engine, "state": card.stage if card.state == "drawing" else card.state,
                 "window_queued": card.window_queued, "message": card.message,
                 "fallback_reason": card.fallback_reason} for key, card in drawings[:8]]

    def turn(self, session: str, owner: str, input_id: str, *, autonomous: bool = False,
             manual: bool = True) -> PictureTurn | None:
        self._expire_cards()
        manual = manual and self._manual_available(owner, time.monotonic())
        if not autonomous and not manual:
            return None
        return PictureTurn((session, owner), input_id, lambda: self.library.list(owner, include_style=False),
                           lambda choice: self.library.selection(owner, choice), autonomous=autonomous, manual=manual,
                           drawing_status=(lambda: self.drawing_status(owner)) if autonomous else None)

    def managed_turn(self, session: str, owner: str, input_id: str, *, platform: str, sender: str) -> PictureTurn | None:
        turn = self.turn(session, owner, input_id, autonomous=True, manual=False)
        if turn is not None:
            turn.managed, turn.platform, turn.sender = True, platform, sender
        return turn

    def start_managed(self, turn: PictureTurn, share: Callable[[Path], bool]) -> None:
        """Enqueue once the originating text receipt confirms delivery."""
        proposal = turn.proposal
        if not turn.managed or not proposal or proposal.mode not in {"draft", "share"}:
            return
        turn.proposal = None
        now = time.monotonic()
        # Managed work has no adapter-facing card or media URL.
        card = PictureCard(turn.scope, "", proposal, now, float("inf"), state="drawing")
        self._expire_cards()
        self.cards[uuid4().hex] = card
        logger.info("[弥娅创作] 文字回执已确认，绘图已入队 | platform=%s | mode=%s | engine=%s",
                    turn.platform, proposal.mode, proposal.engine)
        self._schedule(card, share)

    def _schedule(self, card: PictureCard, share: Callable[[Path], bool] | None = None) -> None:
        async def run():
            async with self._draw_lock:
                await self._generate(card)
                if share and card.proposal.mode == "share" and card.state == "ready" and card.image:
                    card.window_queued = share(card.image)

        self.drawing = asyncio.create_task(run(), name="miya-picture")

    def offer(self, turn: PictureTurn | None, reply_id: str) -> dict | None:
        now = time.monotonic()
        if turn is None or turn.proposal is None:
            return None
        key = uuid4().hex
        proposal = turn.proposal
        if not (turn.manual if proposal.mode == "ask" else turn.autonomous):
            return None
        if proposal.mode == "ask" and not self._manual_available(turn.scope[1], now):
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
        if (card is None or (card.state != "drawing" and time.monotonic() >= card.expires_at)
                or card.reply_id != scope.reply_id
                or not valid_desktop_session(scope.session_id)
                or card.scope != (scope.session_id, local_owner(scope.user_id))):
            raise HTTPException(404, "这张递图卡已失效，或不属于当前对话。")
        return card

    async def _select_engine(self, proposal: PictureProposal):
        if proposal.mode == "ask" or proposal.engine == "comfyui":
            return "comfyui", self.workshop_factory()
        cloud = self.cloud_factory()
        if proposal.engine == "proxy_image":
            return "proxy_image", cloud
        local, depth = await self._probe_local()
        if cloud is not None and (local is None or (depth and await cloud.is_available())):
            return "proxy_image", cloud
        return "comfyui", local

    async def _probe_local(self):
        try:
            local = self.workshop_factory()
            return local, await local.queue_depth()
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
            return None, 0

    async def _generate(self, card: PictureCard) -> None:
        started = time.monotonic()
        card.stage = "selecting_engine"
        try:
            async with asyncio.timeout(DRAW_TIMEOUT):
                parameters, scene = await asyncio.to_thread(self.library.selection, card.scope[1], card.proposal)
                card.engine, provider = await self._select_engine(card.proposal)
                if provider is None:
                    card.state = "error"
                    card.message = ("中转站绘图未启用或缺少密钥。" if card.engine == "proxy_image"
                                    else "本机 ComfyUI 暂不可用，中转站绘图也未配置。")
                elif card.engine == "proxy_image":
                    await self._generate_cloud(card, provider, parameters)
                    if card.proposal.engine == "auto" and card.state in {"error", "needs_review"}:
                        await self._fall_back_to_local(card, parameters, scene)
                else:
                    await self._generate_local(card, provider, parameters, scene)
        except LookupError:
            card.state, card.message = "error", "所选衣服或地点已删除，可以重新选。"
        except TimeoutError:
            card.state, card.message = "timed_out", "等待绘图结果超时，已提交的任务可能仍在运行。"
        except (OSError, httpx.HTTPError, ValueError, KeyError, RuntimeError, sqlite3.Error):
            logger.warning("[弥娅创作] 绘图失败 | engine=%s", card.engine, exc_info=card.engine != "proxy_image")
            card.state, card.message = "error", "没有收到可用成图，请查看当前引擎状态。"
        finally:
            finished = time.monotonic()
            card.expires_at = finished + RESULT_TTL
            logger.info("[弥娅创作] 绘图结束 | engine=%s | state=%s | seconds=%.2f", card.engine, card.state, finished - started)

    async def _fall_back_to_local(self, card: PictureCard, parameters: dict, scene: bytes | None) -> None:
        cloud_state, cloud_message = card.state, card.message
        card.state, card.stage = "drawing", "checking_local_fallback"
        local, _ = await self._probe_local()
        if local is None:
            card.state = cloud_state
            return
        card.engine, card.message = "comfyui", ""
        card.fallback_reason = cloud_message
        logger.info("[弥娅创作] 云端未交付图片，改用本机 ComfyUI")
        await self._generate_local(card, local, parameters, scene)

    async def _generate_local(self, card: PictureCard, workshop, parameters: dict, scene: bytes | None) -> None:
        parameters.update(num_images=1, allow_transparency=False)
        references = {"scene_reference": scene} if scene is not None else {}
        style = await asyncio.to_thread(self.library.style, card.scope[1])
        if style is None:
            try:
                style = await asyncio.to_thread((self.library.path.parent / COLLECTION_STYLE).read_bytes)
            except FileNotFoundError:
                pass
        if style is not None:
            references["style_reference"] = style
        parameters.update(await local_reference_parameters(workshop, references))
        card.stage = "submitting"
        result = await workshop.handle({"action": "generate", "workflow": "miya_reference",
                                        "prompt": card.proposal.prompt, "parameters_json": parameters})
        if result.get("status") != "queued":
            raise ValueError("drawing was not queued")
        prompt_id = str(UUID(result["prompt_id"]))
        card.stage = "provider_queued"
        logger.info("[弥娅创作] ComfyUI 已排队 | task=%s", prompt_id)
        while True:
            result = await workshop.handle({"action": "get_task", "prompt_id": prompt_id, "wait_seconds": 0})
            state = result.get("status")
            if state not in {"queued", "running"}:
                break
            card.stage = "provider_queued" if state == "queued" else "running"
            await asyncio.sleep(2)
        paths = result.get("local_paths", [])
        if state == "needs_review":
            card.state, card.message = "needs_review", "成图有透明缺口或无法验证，未进入小窗。"
            return
        if state != "success" or len(paths) != 1:
            raise ValueError("no deliverable picture")
        image = Path(paths[0]).resolve()
        if (not image.is_relative_to((workshop.data_dir / prompt_id).resolve())
                or image.suffix.lower() != ".png" or not image.is_file()):
            raise ValueError("invalid local drawing output")
        card.image, card.state = image, "ready"

    async def _generate_cloud(self, card: PictureCard, provider: ProxyImageProvider, parameters: dict) -> None:
        profile_dir = get_config_dir() / "artnet"
        prompt = build_miya_prompt(card.proposal.prompt, scene=parameters.get("scene", ""),
                                   outfit=parameters.get("outfit", ""), style_mode="life", config_dir=profile_dir)
        card.stage = "waiting_for_cloud"
        result = await provider.generate(prompt, negative_prompt=build_miya_negative_prompt("", profile_dir),
                                         width=1024, height=1536, num_images=1)
        if not result.success or len(result.images) != 1:
            card.state = "timed_out" if result.error == "等待中转站绘图超时" else "error"
            card.message = result.error or "中转站未返回一张可用图片。"
            return
        image = await asyncio.to_thread(self._save_cloud_picture, result.images[0])
        if image is None:
            card.state, card.message = "needs_review", "云端图片未通过本机小窗的 PNG 检查。"
        else:
            card.image, card.state = image, "ready"

    @staticmethod
    def _save_cloud_picture(png: bytes) -> Path | None:
        if len(png) > MAX_WINDOW_PNG:
            return None
        directory = creation_dir() / str(uuid4())
        directory.mkdir(parents=True)
        image = directory / "scene.png"
        temporary = directory / "scene.tmp"
        try:
            temporary.write_bytes(png)
            if inspect_reference_output(temporary, allow_transparency=False):
                return None
            temporary.replace(image)
            return image
        finally:
            temporary.unlink(missing_ok=True)

    async def start(self, key: str, scope: CardScope, *, autonomous: bool = False) -> dict:
        card = self._card(key, scope)
        if autonomous != (card.proposal.mode != "ask"):
            raise HTTPException(404, "此绘图意向不能通过这个入口启动。")
        if card.state != "offered":
            return card.status()
        self.replies.require_displayed(scope.session_id, scope.reply_id, card.scope[1])
        card.state = "drawing"
        self._schedule(card)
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
