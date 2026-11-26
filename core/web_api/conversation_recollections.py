"""HTTP endpoints for user-created, read-only conversation recollections."""

from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.conversation_recollections import ConversationRecollections, MAX_MESSAGES
from core.web_api.desktop_access import require_local_desktop


router = APIRouter(
    prefix="/api/recollections", tags=["Recollections"], dependencies=[Depends(require_local_desktop)],
)
_store = ConversationRecollections()

MAX_ILLUSTRATION_BYTES = 8 * 1024 * 1024
ILLUSTRATION_TYPES = {"image/png", "image/jpeg", "image/webp"}


def _normalize_illustration(data: bytes) -> bytes:
    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as source:
            if max(source.size) > 4096 or getattr(source, "is_animated", False):
                raise ValueError("请选择边长不超过 4096 像素的静态图片。")
            picture = ImageOps.exif_transpose(source).convert("RGBA")
            picture.thumbnail((1600, 1600))
            picture.info.clear()  # Persist the illustration, not camera/location or authoring metadata.
            output = BytesIO()
            picture.save(output, format="WEBP", quality=90)
            return output.getvalue()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取这张图片，请选择 PNG、JPEG 或 WebP 静态图片。") from exc


class RecollectionMessage(BaseModel):
    role: str
    content: str
    sender: str | None = None
    timestamp: str | None = None
    source_message_id: str | None = None


class CreateRecollection(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    session_id: str = Field(min_length=1, max_length=160)
    messages: list[RecollectionMessage] = Field(min_length=1, max_length=MAX_MESSAGES)


@router.get("")
async def list_recollections():
    return {"recollections": _store.list()}


@router.post("")
async def create_recollection(request: CreateRecollection):
    try:
        return _store.create(
            title=request.title,
            session_id=request.session_id,
            messages=[message.model_dump() for message in request.messages],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/{recollection_id}")
async def get_recollection(recollection_id: str):
    result = _store.get(recollection_id)
    if result is None:
        raise HTTPException(status_code=404, detail="这段回忆不存在。")
    return result


@router.get("/{recollection_id}/illustration")
async def get_illustration(recollection_id: str):
    image = await run_in_threadpool(_store.get_illustration, recollection_id)
    if image is None:
        raise HTTPException(status_code=404, detail="这段回忆还没有配图。")
    return Response(
        image, media_type="image/webp",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.put("/{recollection_id}/illustration")
async def set_illustration(recollection_id: str, request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() not in ILLUSTRATION_TYPES:
        raise HTTPException(status_code=415, detail="请选择 PNG、JPEG 或 WebP 静态图片。")
    declared_length = request.headers.get("content-length", "")
    if declared_length.isdecimal() and int(declared_length) > MAX_ILLUSTRATION_BYTES:
        raise HTTPException(status_code=413, detail="回忆配图不能超过 8 MB。")
    buffer = bytearray()
    async for chunk in request.stream():
        if len(buffer) + len(chunk) > MAX_ILLUSTRATION_BYTES:
            raise HTTPException(status_code=413, detail="回忆配图不能超过 8 MB。")
        buffer.extend(chunk)
    try:
        picture = await run_in_threadpool(_normalize_illustration, bytes(buffer))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not await run_in_threadpool(_store.set_illustration, recollection_id, picture):
        raise HTTPException(status_code=404, detail="这段回忆不存在。")
    return {"success": True}


@router.delete("/{recollection_id}/illustration")
async def remove_illustration(recollection_id: str):
    return {"removed": await run_in_threadpool(_store.remove_illustration, recollection_id)}


@router.delete("/{recollection_id}")
async def delete_recollection(recollection_id: str):
    if not _store.delete(recollection_id):
        raise HTTPException(status_code=404, detail="这段回忆不存在。")
    return {"success": True}
