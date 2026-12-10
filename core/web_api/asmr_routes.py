"""Local desktop ASMR authoring endpoints."""

import asyncio
import logging

import aiohttp
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from starlette.responses import FileResponse

from config.config_utils import get_text_message
from core.asmr.models import (
    ASMRComparisonFeedback, ASMRComparisonRequest, ASMRFeedback, ASMRFeedbackMark, ASMRRequest,
    ASMRSessionRequest, ASMRSampleMetadata,
)
from core.asmr.service import ASMRService
from core.web_api.desktop_access import require_local_desktop

logger = logging.getLogger(__name__)


class ASMRRoutes:
    def __init__(self, service: ASMRService | None = None):
        self.service = service or ASMRService()
        self.router = APIRouter(prefix="/api/asmr", tags=["ASMR"], dependencies=[Depends(require_local_desktop)])
        self._setup_routes()

    def get_router(self):
        return self.router

    def _setup_routes(self):
        @self.router.get("/capabilities")
        async def capabilities():
            return self.service.capabilities()

        @self.router.get("/renders")
        async def history():
            return {"renders": await asyncio.to_thread(self.service.history)}

        @self.router.post("/renders")
        async def render(body: ASMRRequest):
            try:
                return await self.service.render(body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from exc
            except (TimeoutError, aiohttp.ClientError) as exc:
                raise HTTPException(502, "声音服务连接失败或超时，请检查本地服务或云端配置。") from exc
            except Exception as exc:
                logger.error("ASMR rendering failed: %s", type(exc).__name__)
                raise HTTPException(500, "ASMR 生成失败，请检查服务配置和本地存储空间。") from exc

        @self.router.post("/sessions")
        async def start_session(body: ASMRSessionRequest):
            try:
                return await self.service.start_session(body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from exc

        @self.router.get("/sessions/{session_id}")
        async def session(session_id: str):
            try:
                return await asyncio.to_thread(self.service.session, session_id)
            except FileNotFoundError as exc:
                raise HTTPException(404, "找不到这段实时陪伴。") from exc

        @self.router.post("/sessions/{session_id}/cancel")
        async def cancel_session(session_id: str):
            try:
                return await self.service.cancel_session(session_id)
            except FileNotFoundError as exc:
                raise HTTPException(404, "找不到这段实时陪伴。") from exc

        @self.router.get("/renders/{render_id}/audio")
        async def audio(render_id: str, download: bool = False):
            try:
                path = self.service.audio_path(render_id)
            except FileNotFoundError as exc:
                raise HTTPException(404, "找不到这段 ASMR 音频。") from exc
            return FileResponse(
                path,
                media_type="audio/wav",
                filename=f"miya-asmr-{render_id}.wav",
                content_disposition_type="attachment" if download else "inline",
            )

        @self.router.post("/renders/{render_id}/quality")
        async def analyze_quality(render_id: str):
            try:
                return await asyncio.to_thread(self.service.analyze_render, render_id)
            except FileNotFoundError as exc:
                raise HTTPException(404, get_text_message("asmr", "missing_render")) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except Exception as exc:
                logger.error("ASMR quality analysis failed: %s", type(exc).__name__)
                raise HTTPException(500, "声音检查失败，请检查音频文件及本地存储空间。") from exc

        @self.router.post("/comparisons")
        async def compare(body: ASMRComparisonRequest):
            try:
                return await self.service.compare(body)
            except FileNotFoundError as exc:
                raise HTTPException(404, get_text_message("asmr", "missing_render")) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(409, str(exc)) from exc
            except TimeoutError as exc:
                raise HTTPException(504, "A/B 对比处理超时，请缩短作品后重试。") from exc
            except Exception as exc:
                logger.error("ASMR comparison failed: %s", type(exc).__name__)
                raise HTTPException(500, "A/B 对比保存失败，请检查本地存储空间。") from exc

        @self.router.get("/comparisons/{comparison_id}")
        async def comparison(comparison_id: str):
            try:
                return await asyncio.to_thread(self.service.comparison_record, comparison_id)
            except FileNotFoundError as exc:
                raise HTTPException(404, "找不到这组 A/B 对比。") from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @self.router.put("/comparisons/{comparison_id}/feedback")
        async def comparison_feedback(comparison_id: str, body: ASMRComparisonFeedback):
            try:
                return await asyncio.to_thread(self.service.save_comparison_feedback, comparison_id, body)
            except FileNotFoundError as exc:
                raise HTTPException(404, "找不到这组 A/B 对比。") from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @self.router.post("/samples")
        async def import_sample(request: Request, title: str = Query(default="WAV", max_length=80)):
            limit = self.service.config()["max_audio_bytes"]
            chunks = []
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "音效素材文件过大。")
                chunks.append(chunk)
            try:
                return await self.service.import_sample(b"".join(chunks), title)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @self.router.get("/samples/{sample_id}/audio")
        async def sample_audio(sample_id: str):
            try:
                path = self.service.sample_path(sample_id, self.service.config())
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from exc
            return FileResponse(path, media_type="audio/wav", content_disposition_type="inline")

        @self.router.put("/samples/{sample_id}/metadata")
        async def sample_metadata(sample_id: str, body: ASMRSampleMetadata):
            try:
                return await asyncio.to_thread(self.service.save_sample_metadata, sample_id, body)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @self.router.put("/renders/{render_id}/feedback")
        async def feedback(render_id: str, body: ASMRFeedback):
            try:
                return await asyncio.to_thread(self.service.save_feedback, render_id, body)
            except FileNotFoundError as exc:
                raise HTTPException(404, get_text_message("asmr", "missing_render")) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

        @self.router.post("/renders/{render_id}/marks")
        async def feedback_mark(render_id: str, body: ASMRFeedbackMark):
            try:
                return await asyncio.to_thread(self.service.add_feedback_mark, render_id, body)
            except FileNotFoundError as exc:
                raise HTTPException(404, get_text_message("asmr", "missing_render")) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
