"""
艺术画板 API 路由
提供 AI 绘画生成、画廊管理、引擎查询等接口
"""

import asyncio
import logging
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool
from starlette.responses import Response

from core.web_api.desktop_access import require_local_desktop
from core.web_api.miya_creative_library import INPUT_LIMIT, normalized_reference

logger = logging.getLogger("web_api.art")


class ArtReference(BaseModel):
    role: Literal["reference_image", "style_reference", "scene_reference", "pose_reference"]
    image_data: str = Field(min_length=1, max_length=4 * ((INPUT_LIMIT + 2) // 3))


class ArtGenerateRequest(BaseModel):
    prompt: str
    provider: str = ""
    negative_prompt: str = ""
    width: int = 1024
    height: int = 1024
    steps: int = 30
    cfg_scale: float = 7.0
    seed: Optional[int] = None
    num_images: int = 1
    style: str = ""


class DesktopArtGenerateRequest(ArtGenerateRequest):
    references: list[ArtReference] = Field(min_length=1, max_length=4)
    confirm_reference_upload: StrictBool = False


class ArtRoutes:
    """艺术画板 API 路由模块"""

    def __init__(self, web_net=None, decision_hub=None):
        self.web_net = web_net
        self.decision_hub = decision_hub
        self._manager = None
        self._storage = None

    @property
    def manager(self):
        if self._manager is None:
            from webnet.artnet import ArtProviderManager

            self._manager = ArtProviderManager()
            self._manager.load_providers()
        return self._manager

    @property
    def storage(self):
        if self._storage is None:
            from webnet.artnet import ArtStorage

            self._storage = ArtStorage()
        return self._storage

    def get_router(self) -> APIRouter:
        router = APIRouter(prefix="/api/art", tags=["Art"])

        @router.get("/providers")
        async def list_providers():
            infos = self.manager.get_provider_infos()
            availability = await self.manager.check_availability()
            for info in infos:
                info["available"] = availability.get(info["name"], False)
            return {"success": True, "providers": infos}

        @router.get("/providers/refresh")
        async def refresh_providers():
            self.manager.load_providers()
            return await list_providers()

        @router.post("/generate")
        async def generate_art(req: ArtGenerateRequest):
            return await run_generation(req)

        @router.post("/generate-with-references")
        async def generate_with_references(req: DesktopArtGenerateRequest, request: Request):
            await require_local_desktop(request)
            if not req.prompt.strip():
                raise HTTPException(422, "请填写画面描述。")
            if req.provider not in {"comfyui", "proxy_image"}:
                raise HTTPException(422, "使用参考图时，请明确选择本机 ComfyUI 或中转站绘图。")
            if req.provider == "proxy_image" and req.confirm_reference_upload is not True:
                raise HTTPException(403, "请选择允许上传本次选中的参考图后再生成。")
            if len({ref.role for ref in req.references}) != len(req.references):
                raise HTTPException(422, "每种用途只能选择一张图。")
            if req.provider == "comfyui" and (req.num_images != 1 or any(
                not 512 <= size <= 2048 or size % 32 for size in (req.width, req.height)
            )):
                raise HTTPException(422, "本机参考图一次生成一张，宽高须为 512–2048 范围内 32 的倍数。")
            try:
                references = await asyncio.to_thread(
                    lambda: {ref.role: normalized_reference(ref.image_data) for ref in req.references}
                )
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            return await run_generation(req, references)

        async def run_generation(req: ArtGenerateRequest, references: dict[str, bytes] | None = None):
            if references and req.provider == "comfyui":
                from core.web_api.miya_art_references import draw_local_reference

                result = await draw_local_reference(req.prompt, req.negative_prompt, req.width,
                                                    req.height, req.seed, references)
            else:
                result = await self.manager.generate(
                    prompt=req.prompt,
                    provider=req.provider,
                    negative_prompt=req.negative_prompt,
                    width=req.width,
                    height=req.height,
                    steps=req.steps,
                    cfg_scale=req.cfg_scale,
                    seed=req.seed,
                    num_images=req.num_images,
                    style=req.style,
                    **({"reference_images": references} if references else {}),
                )

            saved_entries = []
            if result.success and result.images:
                saved_entries = self.storage.save_batch(
                    result.images,
                    task_id=result.task_id,
                    provider=result.provider,
                    prompt=result.prompt,
                )

            return {
                "success": result.success,
                "task_id": result.task_id,
                "provider": result.provider,
                "model": result.model,
                "prompt": result.prompt,
                "image_count": len(result.images),
                "images": saved_entries,
                "seed": result.seed,
                "width": result.width,
                "height": result.height,
                "generation_time": result.generation_time,
                "error": result.error,
            }

        @router.get("/gallery")
        async def list_gallery(
            provider: str = "",
            limit: int = 50,
            offset: int = 0,
        ):
            images = self.storage.list_images(provider=provider, limit=limit, offset=offset)
            return {"success": True, "images": images, "total": len(images)}

        @router.get("/image/{filename}")
        async def get_image(filename: str):
            data = self.storage.get(filename)
            if data is None:
                raise HTTPException(status_code=404, detail="图片不存在")
            return Response(content=data, media_type="image/png")

        @router.get("/entry/{image_id}")
        async def get_entry(image_id: str):
            entry = self.storage.get_entry(image_id)
            if entry is None:
                raise HTTPException(status_code=404, detail="条目不存在")
            return {"success": True, "entry": entry}

        @router.delete("/image/{image_id}")
        async def delete_image(image_id: str):
            ok = self.storage.delete(image_id)
            return {"success": ok}

        @router.delete("/gallery/clear")
        async def clear_gallery():
            count = self.storage.delete_all()
            return {"success": True, "deleted": count}

        @router.get("/stats")
        async def get_stats():
            return {"success": True, "stats": self.storage.stats()}

        @router.post("/mcp/generate")
        async def mcp_generate(req: ArtGenerateRequest):
            """供 MCP 服务内部调用 — 弥娅主动绘画"""
            return await run_generation(req)

        return router
