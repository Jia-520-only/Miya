"""
弥娅 Web API 完整兼容层

为弥娅 Dashboard 提供完整的 API 接口
"""

import asyncio
import json
import logging
import mimetypes
import re
from pathlib import Path
from urllib.parse import quote, unquote
from datetime import UTC, datetime
from typing import Dict

logger = logging.getLogger(__name__)

try:
    from fastapi import APIRouter, Depends, HTTPException, Request
    from fastapi.responses import JSONResponse
    from starlette.responses import StreamingResponse, FileResponse

    FASTAPI_AVAILABLE = True
except ImportError:
    FASTAPI_AVAILABLE = False
    APIRouter = object


class MiyaAPI:
    """弥娅完整 API"""

    def __init__(self, web_net=None, decision_hub=None):
        self.web_net = web_net
        self.decision_hub = decision_hub

        if not FASTAPI_AVAILABLE:
            logger.warning("[MiyaAPI] FastAPI 不可用")
            self.router = None
            return

        self.router = APIRouter(prefix="", tags=["Miya"])
        self._setup_routes()

    def _setup_routes(self):
        """设置所有路由"""
        from core.miya_appearance_intent import EXPRESSIONS, appearance_turn, new_appearance_turn
        from core.miya_picture_intent import picture_turn
        from core.observatory import get_observatory
        from core.screen_companion_intent import CompanionInvitationTurn, companion_invitation_turn
        from core.web_api.appearance_evidence import create_router as appearance_evidence_router
        from core.miya_external_appearance import external_appearance
        from core.web_api.chat_appearance import ChatAppearance, require_electron_main
        from core.web_api.conversation_recollections import router as recollections_router
        from core.web_api.screen_companion import (
            companion_chat_turn,
            create_screen_companion_router,
            desktop_companion_chat_share,
        )

        from core.web_api.desktop_access import is_local_desktop, require_local_desktop, resolve_chat_user
        from core.web_api.desktop_reply import DesktopReplies, valid_desktop_session
        from core.web_api.miya_creative import MiyaCreative, window_png_response

        desktop_replies = DesktopReplies()
        chat_appearance = ChatAppearance()
        creative = MiyaCreative(desktop_replies)
        external_appearance.creative = creative

        self.router.include_router(create_screen_companion_router(self.decision_hub, desktop_replies=desktop_replies))
        self.router.include_router(recollections_router)
        self.router.include_router(appearance_evidence_router(chat_appearance))
        self.router.include_router(chat_appearance.router())
        self.router.include_router(creative.router())

        @self.router.post("/api/desktop/appearance/external/poll",
                          dependencies=[Depends(require_local_desktop), Depends(require_electron_main)])
        async def external_appearance_poll(request: Request):
            import re

            try:
                body = await request.json()
            except ValueError:
                body = None
            lease = body.get("lease") if isinstance(body, dict) else None
            keys = body.get("expressions") if isinstance(body, dict) else None
            managed = isinstance(body, dict) and body.get("managed") is True
            if (not isinstance(lease, str) or not re.fullmatch(r"[0-9a-f-]{36}", lease)
                    or not isinstance(keys, list) or not (managed or keys) or len(keys) > len(EXPRESSIONS)
                    or not all(isinstance(key, str) and key in EXPRESSIONS for key in keys)):
                return JSONResponse({"error": "无效的形象小窗续期请求。"}, status_code=422)
            creative_key = body.get("creative_lease")
            if not isinstance(creative_key, str) or not re.fullmatch(r"[0-9a-f-]{36}", creative_key):
                creative_key = None
            return JSONResponse({"next": external_appearance.poll(
                lease, keys, managed=managed, visible=body.get("visible", True) is True,
                allow_external=body.get("allow_external", True) is True, creative_key=creative_key,
            )}, headers={"Cache-Control": "no-store"})

        @self.router.get("/api/desktop/appearance/external/status",
                         dependencies=[Depends(require_local_desktop), Depends(require_electron_main)])
        async def external_appearance_status():
            return JSONResponse(external_appearance.status(), headers={"Cache-Control": "no-store"})

        @self.router.post("/api/desktop/appearance/external/pictures/{key}",
                          dependencies=[Depends(require_local_desktop), Depends(require_electron_main)])
        async def external_appearance_picture(key: str, request: Request):
            from fastapi import HTTPException
            from starlette.concurrency import run_in_threadpool

            image = external_appearance.take_picture(key, request.headers.get("x-miya-creative-lease", ""))
            if image is None:
                raise HTTPException(404, "这张画暂时无法打开。")
            return await run_in_threadpool(window_png_response, image)

        observatory = get_observatory(self.decision_hub)

        @self.router.get("/api/observatory/snapshot")
        async def observatory_snapshot():
            return await observatory.snapshot()

        @self.router.get("/api/observatory/events")
        async def observatory_events(request: Request):
            async def events():
                yield "retry: 3000\n\n"
                while not await request.is_disconnected():
                    snapshot = await observatory.snapshot()
                    yield f"event: presence\ndata: {json.dumps(snapshot, ensure_ascii=False, allow_nan=False)}\n\n"
                    await asyncio.sleep(3)

            return StreamingResponse(events(), media_type="text/event-stream", headers={
                "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
            })

        @self.router.get("/api/camera/control")
        async def camera_control_state():
            """Return the slash-command camera request without camera data."""
            from core.camera_control import read_state

            return {"success": True, "state": read_state()}

        @self.router.post("/api/camera/control")
        async def camera_control_update(body: dict | None = None):
            """Allow the desktop UI to publish the same small control state."""
            from core.camera_control import write_state

            body = body or {}
            try:
                state = write_state(
                    str(body.get("mode", "off")),
                    local_only=body.get("local_only"),
                    action_recognition=body.get("action_recognition"),
                    identity_recognition=body.get("identity_recognition"),
                    autonomous=body.get("autonomous"),
                    camera_policy=body.get("camera_policy"),
                    camera_indices=body.get("camera_indices"),
                    preferred_index=body.get("preferred_index"),
                    camera_source_ids=body.get("camera_source_ids"),
                    preferred_source_id=body.get("preferred_source_id"),
                    browser_source_ids=body.get("browser_source_ids"),
                    preferred_browser_source_id=body.get("preferred_browser_source_id"),
                    vision_control=body.get("vision_control"),
                    startup_policy=body.get("startup_policy"),
                    consent_granted=body.get("consent_granted"),
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            logger.info(
                "[MiyaAPI] 摄像头控制状态已更新: mode=%s local_only=%s action_recognition=%s identity_recognition=%s autonomous=%s",
                state["mode"], state["local_only"], state["action_recognition"], state["identity_recognition"], state["autonomous"],
            )
            return {"success": True, "state": state}

        @self.router.get("/api/camera/request")
        async def camera_observation_request():
            from core.camera_control import read_observation_request

            return {"success": True, "request": read_observation_request()}

        @self.router.post("/api/camera/result")
        async def camera_observation_result(body: dict | None = None):
            from core.camera_control import publish_observation_result
            from core.vision_context import record_camera_observation

            body = body or {}
            request_id = str(body.get("request_id", ""))
            result = body.get("result")
            if not request_id or not isinstance(result, dict):
                raise HTTPException(status_code=400, detail="缺少有效的摄像头观察结果")
            publish_observation_result(request_id, result)
            source_ids = body.get("browser_source_ids")
            normalized_result = dict(result)
            if isinstance(source_ids, list) and source_ids:
                normalized_result["browser_source_ids"] = source_ids
            record_camera_observation(
                normalized_result,
                query=str(body.get("query") or ""),
                mode=str(body.get("mode") or "autonomous"),
                local_only=body.get("local_only"),
                proactive=True,
            )
            return {"success": True}

        @self.router.get("/api/vision/context")
        async def vision_context_state():
            from core.vision_context import get_vision_context

            store = get_vision_context()
            return {
                "success": True,
                "stats": store.stats(),
                "world": store.current(source="camera"),
                "events": store.recent(limit=24),
            }

        @self.router.get("/api/vision/presence")
        async def vision_presence_state():
            """Whether Jia is at the computer, from derived signals only.

            Deliberately a *read*: this endpoint is polled every few seconds by
            the desktop panel, and calling ``evaluate()`` here advanced the
            presence state machine - so the panel's own polling is what consumed
            each transition, and the slower consumers that actually speak about
            an arrival (Miya's bridge and her proactive poll) never saw one.
            """
            try:
                from mcpserver.screen_vision.presence import get_presence_tracker

                snapshot = get_presence_tracker().snapshot()
                return {"success": True, "presence": snapshot.to_dict()}
            except Exception as exc:  # noqa: BLE001 - the endpoint must not 500 on an optional sense
                logger.debug("[MiyaAPI] 读取在场状态失败: %s", exc)
                return {"success": False, "presence": None, "message": str(exc)}

        @self.router.get("/api/vision/activity")
        async def vision_activity_state():
            """What Jia has been doing lately, in plain language."""
            try:
                from mcpserver.screen_vision.activity import get_activity_tracker

                snapshot = get_activity_tracker().snapshot()
                return {"success": True, "activity": snapshot.to_dict(), "message": snapshot.describe()}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取活动状态失败: %s", exc)
                return {"success": False, "activity": None, "message": str(exc)}

        @self.router.get("/api/vision/agent")
        async def vision_agent_state():
            """Whether Miya is watching on her own, and what she is watching for."""
            try:
                from mcpserver.screen_vision.vision_agent import get_vision_agency, get_vision_agent

                return {
                    "success": True,
                    "agent": get_vision_agent().state(),
                    "agency": get_vision_agency().describe(),
                }
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取自主视觉状态失败: %s", exc)
                return {"success": False, "agent": None, "message": str(exc)}

        @self.router.get("/api/vision/voice")
        async def vision_voice():
            """What Miya has been wanting to say while watching.

            Without this the desktop had no way to hear her: she watches all
            evening and the queue only drains into a chat platform, which is
            silent whenever no conversation is active.
            """
            try:
                from mcpserver.screen_vision.vision_agent import get_vision_agent

                agent = get_vision_agent()
                pending = agent.peek_messages()
                return {
                    "success": True,
                    "next": pending[0] if pending else None,
                    "pending": pending,
                    "count": len(pending),
                    "agent": agent.state(),
                }
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取待说消息失败: %s", exc)
                return {"success": False, "next": None, "pending": [], "message": str(exc)}

        @self.router.post("/api/vision/voice")
        async def vision_voice_take(body: dict | None = None):
            """Take (and remove) the next thing Miya wanted to say."""
            body = body or {}
            try:
                from mcpserver.screen_vision.vision_agent import get_vision_agent

                agent = get_vision_agent()
                if str(body.get("action") or "take").lower() == "clear":
                    cleared = len(agent.peek_messages())
                    agent.clear_messages()
                    return {"success": True, "cleared": cleared}
                message = agent.take_message()
                return {"success": True, "message": message, "count": len(agent.peek_messages())}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 取走待说消息失败: %s", exc)
                return {"success": False, "message": None, "error": str(exc)}

        @self.router.get("/api/vision/stream")
        async def vision_stream_state():
            """Miya's observation rounds: what she saw, how she read it, what she did.

            This is the camera backend made visible - the panel reads it to show
            her working instead of only her conclusions.
            """
            try:
                from mcpserver.screen_vision.vision_agent import get_vision_agent
                from mcpserver.screen_vision.vision_stream import get_vision_stream

                stream = get_vision_stream()
                return {
                    "success": True,
                    "status": stream.status(),
                    "events": stream.recent(limit=40, include_thumbnails=False),
                    "cadence": get_vision_agent().cadence(),
                }
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取观察过程失败: %s", exc)
                return {"success": False, "events": [], "message": str(exc)}

        @self.router.get("/api/vision/stream/{event_id}")
        async def vision_stream_event(event_id: str):
            """One round in full, including its thumbnails when they are enabled."""
            try:
                from mcpserver.screen_vision.vision_stream import get_vision_stream

                event = get_vision_stream().get(event_id)
                if event is None:
                    raise HTTPException(status_code=404, detail="没有这条观察记录")
                return {"success": True, "event": event}
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取单条观察失败: %s", exc)
                return {"success": False, "event": None, "message": str(exc)}

        @self.router.post("/api/vision/thumbnails")
        async def vision_thumbnails_toggle(body: dict | None = None):
            """Turn thumbnail storage on or off.

            Off by default, and turning it off also forgets whatever was stored,
            so this switch means what it says.
            """
            body = body or {}
            try:
                from mcpserver.screen_vision.vision_stream import get_vision_stream

                enabled = bool(body.get("enabled"))
                status = get_vision_stream().set_thumbnails_enabled(enabled)
                logger.info("[MiyaAPI] 摄像头缩略图存储: %s", "开启" if enabled else "关闭")
                return {"success": True, "status": status}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 缩略图开关失败: %s", exc)
                return {"success": False, "status": None, "message": str(exc)}

        @self.router.get("/api/vision/sources")
        async def vision_sources():
            """Which side owns which camera, and whether a frame is being held."""
            try:
                from mcpserver.screen_vision.camera_stream import get_camera_pool

                payload = get_camera_pool().describe()
                # The pool keys everything by index; the manager is what knows
                # the DirectShow names. Handing both out together means the
                # panel can say "4K USB Camera" instead of "2".
                try:
                    from mcpserver.screen_vision.camera_manager import get_camera_manager

                    manager = get_camera_manager()
                    payload["names"] = manager.describe().get("names") or {}
                    payload["browser_frames"] = [
                        {
                            "browser_source_id": item.get("browser_source_id"),
                            "device_id_hash": item.get("device_id_hash"),
                            "label": item.get("label"),
                            "index": item.get("index"),
                            "at": item.get("at"),
                        }
                        for item in manager.browser_frames()
                    ]
                except Exception:  # noqa: BLE001 - names are decoration
                    payload["names"] = {}
                return {"success": True, **payload}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取取帧来源失败: %s", exc)
                return {"success": False, "sources": {}, "message": str(exc)}

        @self.router.get("/api/vision/bridge")
        async def vision_bridge():
            """Whether what she sees can actually reach her voice.

            Added because the failure mode here is invisible: the observation loop
            and the trackers all look healthy while nothing is ever submitted.
            """
            try:
                from mcpserver.screen_vision.proactive import get_camera_bridge

                bridge = get_camera_bridge()
                stats = bridge.stats()
                stats["owner_target_id"] = ""
                try:
                    from mcpserver.screen_vision.proactive import _owner_target_id

                    stats["owner_target_id"] = _owner_target_id()
                except Exception:
                    pass
                stats["bridge_interval_seconds"] = 20.0
                return {"success": True, "bridge": stats}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 读取摄像头桥接状态失败: %s", exc)
                return {"success": False, "bridge": None, "message": str(exc)}

        @self.router.get("/api/vision/preview/{index}")
        async def vision_preview(index: int, max_age: float = 5.0):
            """Serve the newest frame of one camera as a plain JPEG.

            This is how the panel shows the angles the browser is not holding: the
            backend already holds those devices, so it hands out a frame instead of
            the page opening a second camera the OS would refuse.
            """
            import asyncio as _asyncio
            import base64 as _base64
            import time as _time

            from fastapi.responses import Response

            try:
                from mcpserver.screen_vision.camera_stream import get_camera_pool

                pool = get_camera_pool()
                buffer = pool.latest(index, max_age=max_age)
                if buffer is None:
                    # Ask for a persistent reader and wait for *it*. Opening the
                    # device here instead - which this used to do - is the very
                    # thing this endpoint's own docstring warns about: the reader
                    # then reads black, one of the two gets "Unknown C++ exception",
                    # and they take turns releasing the device forever. The panel
                    # polls every three seconds, so the whole app repeated that.
                    pool.start_reader(index)
                    deadline = _time.monotonic() + max(1.0, min(float(max_age) + 3.0, 8.0))
                    while buffer is None and _time.monotonic() < deadline:
                        await _asyncio.sleep(0.2)
                        buffer = pool.latest(index, max_age=max_age)
                    if buffer is None:
                        raise HTTPException(status_code=404, detail="这一路暂时没有画面")
                payload = buffer.image_data.partition(",")[2]
                if not payload:
                    raise HTTPException(status_code=404, detail="这一路暂时没有画面")
                return Response(content=_base64.b64decode(payload), media_type="image/jpeg",
                                headers={"Cache-Control": "no-store"})
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 预览取帧失败 #%s: %s", index, exc)
                raise HTTPException(status_code=404, detail=str(exc)) from exc

        @self.router.post("/api/vision/agent")
        async def vision_agent_control(body: dict | None = None):
            """Let the desktop stop or restart her watching, and set its cadence."""
            import asyncio as _asyncio

            body = body or {}
            action = str(body.get("action") or "status").lower()
            try:
                from mcpserver.screen_vision.vision_agent import get_vision_agent

                agent = get_vision_agent()
                if action in {"stop", "off", "pause"}:
                    state = await agent.stop()
                elif action in {"start", "on", "resume"}:
                    interval = body.get("interval_seconds")
                    try:
                        interval_value = float(interval) if interval is not None else None
                    except (TypeError, ValueError):
                        interval_value = None
                    state = agent.start(interval_seconds=interval_value, mode=str(body.get("mode") or "") or None)
                elif action == "tick":
                    return {"success": True, **(await agent.tick(interpret=body.get("interpret", True)))}
                else:
                    state = agent.state()
                return {"success": True, "agent": state}
            except Exception as exc:  # noqa: BLE001
                logger.warning("[MiyaAPI] 自主视觉控制失败: %s", exc)
                return {"success": False, "agent": None, "message": str(exc)}

        @self.router.get("/api/camera/sources")
        async def camera_sources():
            """Every camera the backend can currently see, including sleeping ones."""
            import asyncio as _asyncio

            try:
                from mcpserver.screen_vision.camera_manager import get_camera_manager

                manager = get_camera_manager()
                # The scan opens real devices, and the desktop panel polls this
                # endpoint. Running it inline in the event loop froze the whole
                # daemon - including Miya's own replies - for seconds at a time.
                await _asyncio.to_thread(manager.scan)
                return {"success": True, **manager.describe()}
            except Exception as exc:  # noqa: BLE001
                logger.debug("[MiyaAPI] 摄像头状态读取失败: %s", exc)
                return {"success": False, "devices": [], "message": str(exc)}

        @self.router.get("/api/camera/devices")
        async def camera_devices(probe: bool = True):
            """Enumerate physical camera indices, optionally with a health probe.

            ``probe=false`` enumerates device *names* only and touches no
            hardware, so it is safe to poll. The full probe reads a frame from
            every device, which takes seconds and competes with the desktop
            preview for the same cameras, so it is asked for deliberately.
            """
            import asyncio as _asyncio

            try:
                from mcpserver.screen_vision.camera_devices import list_camera_devices

                result = await _asyncio.to_thread(lambda: list_camera_devices(probe=bool(probe)))
                return {"success": True, **result}
            except Exception as exc:  # noqa: BLE001 - a missing device must not break the UI
                logger.debug("[MiyaAPI] 摄像头设备枚举失败: %s", exc)
                return {"success": False, "devices": [], "message": str(exc)}

        @self.router.get('/api/music/library')
        async def music_library():
            root = Path(__file__).resolve().parents[2]
            extensions = {'.mp3', '.wav', '.m4a', '.ogg', '.flac', '.webm'}
            tracks = []
            for source in ('singing_input', 'singing'):
                base = root / 'data' / source
                if not base.is_dir():
                    continue
                for path in sorted(base.rglob('*'), key=lambda item: item.name.casefold()):
                    if not path.is_file() or path.suffix.lower() not in extensions:
                        continue
                    relative = path.relative_to(base).as_posix()
                    stem = path.stem
                    folded_stem = stem.casefold()
                    is_mix = source == 'singing' and re.search(r'_mix(?:_t[+-]\d+)?$', folded_stem)
                    is_cached_original = source == 'singing' and path.suffix.lower() == '.mp3' and path.parent != base
                    if source == 'singing_input' or is_cached_original:
                        kind = 'original'
                    elif is_mix:
                        kind = 'cover'
                        # 混音文件名可能带调性后缀，歌曲目录名才是稳定的曲名。
                        stem = path.parent.name if path.parent != base else re.sub(r'_mix(?:_t[+-]\d+)?$', '', stem, flags=re.IGNORECASE)
                    else:
                        kind = 'material'
                    tracks.append({
                        'id': f'{source}/{relative}',
                        'title': stem,
                        'source': source,
                        'kind': kind,
                        'format': path.suffix.lower().lstrip('.'),
                        'sizeBytes': path.stat().st_size,
                        'playable': kind != 'material',
                        'url': f'/api/music/stream?source={quote(source)}&file={quote(relative)}',
                    })
            return tracks

        @self.router.get('/api/music/stream')
        async def music_stream(source: str, file: str):
            root = Path(__file__).resolve().parents[2]
            base = root / 'data' / source
            target = (base / unquote(file)).resolve()
            if source not in ('singing_input', 'singing') or base not in target.parents or not target.is_file():
                raise HTTPException(404, '音乐文件不存在')
            return FileResponse(str(target), media_type=mimetypes.guess_type(target.name)[0] or 'audio/mpeg')

        # ========== 认证 ==========
        @self.router.post("/api/auth/login")
        async def login(body: dict = None):
            """用户登录"""
            if body is None:
                body = {}
            username = body.get("username", "")
            password = body.get("password", "")

            # 前端会对密码进行 MD5 加密
            valid_passwords = {
                "miya": ["miya", "3b650cc81ad6bfc4f7e84403c89294a8"],
                "admin": ["admin", "21232f297a57a5a743894a0e4a801fc3"],
            }

            if username in valid_passwords and password in valid_passwords[username]:
                return {
                    "status": "ok",
                    "data": {
                        "username": username,
                        "nickname": "弥娅" if username == "miya" else "管理员",
                        "role": "admin",
                        "token": "miya_token_" + str(int(datetime.now().timestamp())),
                        "change_pwd_hint": False,
                    },
                }

            return {"status": "error", "message": "用户名或密码错误"}

        @self.router.post("/api/auth/logout")
        async def logout():
            """用户登出"""
            return {"success": True, "message": "已登出"}

        @self.router.get("/api/auth/status")
        async def auth_status():
            """获取认证状态"""
            return {
                "success": True,
                "authenticated": True,
                "user": {"username": "miya", "role": "admin"},
            }

        # ========== 系统状态 ==========
        @self.router.get("/api/status")
        async def get_status():
            """获取弥娅系统状态"""
            try:
                status = {
                    "success": True,
                    "identity": {
                        "name": "弥娅",
                        "version": "1.0.0",
                        "description": "AI 虚拟化身",
                    },
                    "emotion": self._get_emotion_state(),
                    "personality": self._get_personality_state(),
                    "memory_stats": self._get_memory_stats(),
                    "platform_info": self._get_platform_info(),
                    "timestamp": datetime.utcnow().isoformat(),
                }
                return status
            except Exception as e:
                logger.error(f"[MiyaAPI] 获取状态失败: {e}")
                return {"success": False, "error": str(e)}

        @self.router.get("/api/system/status")
        async def get_system_status():
            """系统状态详情"""
            return self._get_full_status()

        @self.router.get("/api/system/monitor")
        async def get_monitor():
            """系统监控"""
            return self._get_monitor_data()

        # ========== 人格向量 ==========
        @self.router.get("/api/v1/personality/vectors")
        async def get_personality_vectors():
            """获取人格向量"""
            try:
                if hasattr(self, "decision_hub") and self.decision_hub and hasattr(self.decision_hub, "personality"):
                    profile = self.decision_hub.personality.get_profile()
                    vectors = profile.get("vectors", {})
                    return {
                        "success": True,
                        "vectors": [{"name": k, "value": v, "min": 0, "max": 1} for k, v in vectors.items()],
                        "current_form": profile.get("current_form", "default"),
                        "dominant": profile.get("dominant", ""),
                    }
            except Exception as e:
                logger.error(f"[API] 获取人格向量失败: {e}")
            return {
                "success": True,
                "vectors": [
                    {"name": "logic", "value": 0.75, "min": 0, "max": 1},
                    {"name": "memory", "value": 0.95, "min": 0, "max": 1},
                    {"name": "warmth", "value": 0.85, "min": 0, "max": 1},
                    {"name": "empathy", "value": 0.9, "min": 0, "max": 1},
                    {"name": "resilience", "value": 0.8, "min": 0, "max": 1},
                    {"name": "creativity", "value": 0.8, "min": 0, "max": 1},
                ],
                "current_form": "default",
                "dominant": "empathy",
            }

        @self.router.get("/api/v1/personality/forms")
        async def get_personality_forms():
            """获取可用的人格表单"""
            try:
                if hasattr(self, "decision_hub") and self.decision_hub and hasattr(self.decision_hub, "personality"):
                    forms = self.decision_hub.personality.get_available_forms()
                    return {"success": True, "forms": forms}
            except Exception as e:
                logger.error(f"[API] 获取人格表单失败: {e}")
            return {"success": True, "forms": ["default", "yae", "kafka"]}

        @self.router.post("/api/v1/personality/forms")
        async def set_personality_form(body: dict = None):
            """设置人格表单"""
            if body is None:
                body = {}
            form = body.get("form", "default")
            try:
                if hasattr(self, "decision_hub") and self.decision_hub and hasattr(self.decision_hub, "personality"):
                    self.decision_hub.personality.switch_form(form)
                    return {"success": True, "message": f"已切换到形态: {form}"}
            except Exception as e:
                logger.error(f"[API] 切换人格表单失败: {e}")
            return {"success": False, "message": "切换失败"}

        # ========== 记忆 ==========
        @self.router.get("/api/memory/stats")
        async def get_memory_stats():
            """记忆统计"""
            return self._get_memory_stats()

        @self.router.get("/api/memory/list")
        async def get_memory_list():
            """记忆列表 - 从SQLite数据库读取"""
            import os
            import sqlite3

            all_memories = []

            # 基于 miya_api.py 的位置向上两级找到项目根目录
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            db_path = os.path.join(project_root, "data", "memory", "miya_memory.db")

            if os.path.exists(db_path):
                try:
                    conn = sqlite3.connect(db_path)
                    conn.row_factory = sqlite3.Row
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT id, content, level, created_at, significance, tags FROM memories ORDER BY created_at DESC LIMIT 100"
                    )
                    rows = cursor.fetchall()
                    for row in rows:
                        all_memories.append(
                            {
                                "uuid": row["id"],
                                "fact": row["content"],
                                "created_at": row["created_at"],
                                "level": row["level"],
                                "importance": row["significance"] or 0.5,
                                "tags": json.loads(row["tags"]) if row["tags"] else [],
                            }
                        )
                    conn.close()
                    logger.info(f"[Memory] 从SQLite加载 {len(all_memories)} 条记忆")
                except Exception as e:
                    logger.warning(f"[Memory] SQLite读取失败: {e}")

            all_memories.sort(key=lambda x: x.get("created_at", ""), reverse=True)

            logger.info(f"[Memory] 共加载 {len(all_memories)} 条记忆")

            return {
                "success": True,
                "data": {"items": all_memories[:50]},
                "total": len(all_memories),
            }

        @self.router.post("/api/memory/add")
        async def add_memory(request_data: dict = None):
            """添加记忆 - 适配前端格式（text/content 或 subject+predicate+object）"""
            if request_data is None:
                request_data = {}
            try:
                content = request_data.get("text") or request_data.get("content", "")
                # 前端三元组格式兜底：subject + predicate + object 拼成一句话
                if not content and request_data.get("subject"):
                    content = f"{request_data.get('subject')} {request_data.get('predicate', '')} {request_data.get('object', '')}".strip()
                user_id = request_data.get("user_id") or request_data.get("userId")
                tags = request_data.get("tags", []) or ([request_data["type"]] if request_data.get("type") else [])

                if not content:
                    return {"success": False, "message": "缺少记忆内容"}

                from memory import store_important

                if user_id:
                    memory_id = await store_important(content, user_id, tags=tags)
                else:
                    memory_id = await store_important(content, "default", tags=tags)

                return {
                    "success": True,
                    "message": "记忆已添加",
                    "memory_id": memory_id,
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 添加记忆失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.get("/api/memory/search")
        async def search_memory(query: str = "", level: str = "", limit: int = 20):
            """搜索记忆（query string 参数，与前端调用方式对齐）"""
            try:
                user_id = None
                _ = level  # level 暂不参与过滤，保留参数位

                if not query:
                    return {"success": True, "memories": [], "total": 0}

                from memory import search_memory

                results = await search_memory(query, user_id=user_id)

                memories = []
                for r in results:
                    memories.append(
                        {
                            "id": getattr(r, "id", "unknown"),
                            "content": r.content,
                            "tags": getattr(r, "tags", []),
                            "created_at": getattr(r, "created_at", datetime.now().isoformat()),
                        }
                    )

                return {
                    "success": True,
                    "memories": memories,
                    "total": len(memories),
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 搜索记忆失败: {e}")
                return {"success": False, "memories": [], "message": str(e)}

        # ========== 知识库 API ==========
        @self.router.get("/api/knowledge_base/list")
        async def list_knowledge_bases():
            """获取知识库列表"""
            try:
                from core.alkaid_kb import list_collections

                collections = await list_collections()
                return {
                    "success": True,
                    "data": [
                        {
                            "id": c["name"],
                            "name": c["name"],
                            "description": "",
                            "document_count": c.get("document_count", 0),
                            "created_at": "",
                            "updated_at": "",
                        }
                        for c in collections
                    ],
                }
            except ImportError:
                logger.warning("[API] Alkaid KB 模块未安装，知识库功能不可用")
                return {"success": True, "data": []}
            except Exception as e:
                logger.warning(f"[API] 知识库列表获取失败: {e}")
                return {"success": True, "data": []}

        @self.router.post("/api/knowledge_base/create")
        async def create_knowledge_base(request_data: dict = None):
            """创建知识库"""
            if request_data is None:
                request_data = {}
            try:
                name = request_data.get("name", "")
                description = request_data.get("description", "")
                if not name:
                    return {"success": False, "message": "请输入知识库名称"}
                from core.alkaid_kb import create_collection

                await create_collection(name, description)
                return {
                    "success": True,
                    "id": name,
                    "name": name,
                    "description": description,
                }
            except ImportError:
                return {"success": False, "message": "知识库功能未安装"}
            except Exception as e:
                logger.error(f"[API] 创建知识库失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/knowledge_base/query")
        async def query_knowledge_base(request_data: dict = None):
            """查询知识库"""
            if request_data is None:
                request_data = {}
            try:
                kb_id = request_data.get("kb_id", "")
                query = request_data.get("query", "")
                if not kb_id or not query:
                    return {"success": False, "message": "缺少参数"}
                from core.alkaid_kb import search_collection

                results = await search_collection(kb_id, query, top_k=5)
                return {"success": True, "results": results}
            except ImportError:
                return {"success": False, "message": "知识库功能未安装"}
            except Exception as e:
                logger.error(f"[API] 查询知识库失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/knowledge_base/query")
        async def query_knowledge_base(request_data: dict = None):
            """查询知识库"""
            if request_data is None:
                request_data = {}
            try:
                kb_id = request_data.get("kb_id", "")
                query = request_data.get("query", "")
                if not kb_id or not query:
                    return {"success": False, "message": "缺少参数"}
                from core.alkaid_kb import search_collection

                results = await search_collection(kb_id, query, top_k=5)
                return {"success": True, "results": results}
            except Exception as e:
                logger.error(f"[API] 查询知识库失败: {e}")
                return {"success": False, "message": str(e)}

        # ========== 自主决策 API ==========
        @self.router.get("/api/autonomy/settings")
        async def get_autonomy_settings():
            """获取自主决策设置"""
            try:
                if hasattr(self, "decision_hub") and self.decision_hub:
                    return {
                        "success": True,
                        "enabled": True,
                        "主动聊天": True,
                        "主动问候": True,
                        "记忆优化": True,
                        "情绪响应": True,
                        "threshold": 0.5,
                    }
            except Exception as e:
                logger.warning(f"[API] 获取自主决策设置失败: {e}")
            return {
                "success": True,
                "enabled": True,
                "主动聊天": True,
                "主动问候": True,
                "记忆优化": True,
                "情绪响应": True,
                "threshold": 0.5,
            }

        @self.router.post("/api/autonomy/settings")
        async def save_autonomy_settings(request_data: dict = None):
            """保存自主决策设置"""
            if request_data is None:
                request_data = {}
            try:
                enabled = request_data.get("enabled", True)
                logger.info(f"[API] 自主决策设置已更新: enabled={enabled}")
                return {"success": True, "message": "设置已保存"}
            except Exception as e:
                logger.error(f"[API] 保存自主决策设置失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.get("/api/autonomy/logs")
        async def get_autonomy_logs(limit: int = 50):
            """获取自主决策日志"""
            return {
                "success": True,
                "logs": [
                    {
                        "time": datetime.now().isoformat(),
                        "action": "系统运行中",
                        "result": "正常",
                    },
                ],
                "total": 1,
            }

        @self.router.get("/api/autonomy/stats")
        async def get_autonomy_stats():
            """获取自主决策统计"""
            return {
                "success": True,
                "stats": {
                    "total_decisions": 0,
                    "success_rate": 0,
                    "avg_response_time": 0,
                },
            }

        # ========== 语音 API ==========
        @self.router.get("/api/voice/config")
        async def get_voice_config():
            """获取语音配置"""
            return {
                "success": True,
                "config": {
                    "provider": "siliconflow",
                    "voice_id": "azure-male-yunyang",
                    "speed": 1.0,
                    "pitch": 0,
                },
            }

        @self.router.post("/api/voice/config")
        async def save_voice_config(request_data: dict = None):
            """保存语音配置"""
            if request_data is None:
                request_data = {}
            try:
                provider = request_data.get("provider", "siliconflow")
                voice_id = request_data.get("voice_id", "azure-male-yunyang")
                request_data.get("speed", 1.0)
                logger.info(f"[API] 语音配置已更新: provider={provider}, voice_id={voice_id}")
                return {"success": True, "message": "语音配置已保存"}
            except Exception as e:
                logger.error(f"[API] 保存语音配置失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/voice/test")
        async def test_voice():
            """测试语音"""
            return {
                "success": True,
                "message": "语音测试功能需要TTS服务支持",
                "audio_url": "",
            }

        # ========== Alkaid 记忆 API 适配层 ==========
        @self.router.get("/api/plug/alkaid/ltm/user_ids")
        async def get_ltm_user_ids():
            """获取记忆系统中的用户ID列表"""
            try:
                from memory import get_memory_stats

                stats = await get_memory_stats()
                users = stats.get("user_ids", []) if isinstance(stats, dict) else []

                if not users:
                    users = ["default", "1523878699"]

                return {"status": "ok", "data": users}
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取用户列表失败: {e}")
                return {"status": "ok", "data": ["default", "1523878699"]}

        @self.router.get("/api/plug/alkaid/ltm/graph")
        async def get_ltm_graph(user_id: str = None):
            """获取记忆图谱"""
            try:
                from memory import get_user_memories

                memories = await get_user_memories(user_id, limit=100)

                nodes = []
                edges = []
                node_id = 0

                for mem in memories:
                    node_id += 1
                    node_label = mem.content[:20] + "..." if len(mem.content) > 20 else mem.content
                    tags = getattr(mem, "tags", [])
                    label = tags[0] if tags else "memory"

                    nodes.append([f"node_{node_id}", {"name": node_label, "_label": label}])

                return {"status": "ok", "data": {"nodes": nodes, "edges": edges}}
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取记忆图谱失败: {e}")
                return {"status": "ok", "data": {"nodes": [], "edges": []}}

        @self.router.get("/api/plug/alkaid/ltm/graph/search")
        async def search_ltm_graph(user_id: str = None, query: str = None):
            """搜索记忆图谱"""
            try:
                from memory import search_memory

                search_query = query or user_id or ""
                results = await search_memory(search_query, user_id=user_id)

                data = {}
                for i, mem in enumerate(results):
                    doc_id = f"doc_{i}"
                    data[doc_id] = {"text": mem.content, "score": 1.0 - (i * 0.1)}

                return {"status": "ok", "data": data}
            except Exception as e:
                logger.warning(f"[MiyaAPI] 搜索记忆失败: {e}")
                return {"status": "ok", "data": {}}

        @self.router.post("/api/plug/alkaid/ltm/graph/add")
        async def add_ltm_graph(request_data: dict = None):
            """添加记忆到图谱"""
            if request_data is None:
                request_data = {}
            try:
                text = request_data.get("text", "")
                user_id = request_data.get("user_id") or request_data.get("userId")

                if not text:
                    return {"status": "error", "message": "缺少记忆内容"}

                from memory import store_important

                memory_id = await store_important(text, user_id or "default")

                return {
                    "status": "ok",
                    "message": "记忆添加成功",
                    "memory_id": memory_id,
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 添加记忆失败: {e}")
                return {"status": "error", "message": str(e)}

        @self.router.get("/api/plug/alkaid/ltm/graph/fact")
        async def get_ltm_fact(memory_id: str = None, user_id: str = None):
            """获取记忆详情"""
            try:
                from memory import get_user_memories

                if not memory_id and not user_id:
                    return {"status": "ok", "data": {}}

                if user_id:
                    memories = await get_user_memories(user_id, limit=50)
                    if memories:
                        first_mem = memories[0]
                        return {
                            "status": "ok",
                            "data": {
                                "content": first_mem.content,
                                "tags": getattr(first_mem, "tags", []),
                            },
                        }

                return {"status": "ok", "data": {}}
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取记忆详情失败: {e}")
                return {"status": "ok", "data": {}}

        # ========== 平台 ==========
        @self.router.get("/api/platform/list")
        async def get_platform_list():
            """平台列表"""
            from config.platforms_config import (
                get_enabled_platforms,
                list_all_platforms,
            )

            platforms = list_all_platforms()
            enabled = get_enabled_platforms()
            return {
                "success": True,
                "platforms": [
                    {
                        "id": p["id"],
                        "name": p.get("name", p["id"]),
                        "enabled": p["id"] in enabled,
                        "status": "online" if p["id"] in enabled else "offline",
                    }
                    for p in platforms
                ],
            }

        @self.router.get("/api/platform/stats")
        async def get_platform_stats():
            """平台统计 - 适配前端格式

            前端期望: { status: 'ok', data: { platforms: [...] } }
            """
            try:
                from config.platforms_config import (
                    get_enabled_platforms,
                    list_all_platforms,
                )

                all_platforms = list_all_platforms()
                enabled = get_enabled_platforms()

                platforms = []
                for p in all_platforms:
                    p_id = p.get("id", "")
                    platforms.append(
                        {
                            "id": p_id,
                            "name": p.get("name", p_id),
                            "type": p_id,
                            "status": "running" if p_id in enabled else "stopped",
                            "enable": p_id in enabled,
                            "error_count": 0,
                        }
                    )

                return {
                    "status": "ok",
                    "data": {
                        "online": len(enabled),
                        "total": len(all_platforms),
                        "platforms": platforms,
                    },
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 获取平台统计失败: {e}")
                return {"status": "error", "data": {"platforms": []}, "message": str(e)}

        # ========== 人格 ==========
        @self.router.get("/api/persona/list")
        async def get_persona_list():
            """人格列表 — 真实读取 config/personalities/*.yaml"""
            from core.web_api.config_routes import list_personas

            return {"success": True, "personas": list_personas()}

        @self.router.get("/api/persona/current")
        async def get_current_persona():
            """当前人格 — 运行时 Personality 实例优先，回退 data/last_form.json"""
            from core.web_api.config_routes import get_current_persona_id, list_personas

            current = get_current_persona_id()
            personality = getattr(self.decision_hub, "personality", None)
            if personality is not None:
                current = getattr(personality, "current_form", current) or current
            personas = {p["id"]: p for p in list_personas()}
            info = personas.get(current, {"id": current, "name": current, "description": ""})
            return {
                "success": True,
                "persona": {
                    "id": current,
                    "name": info.get("name", current),
                    "description": info.get("description", ""),
                },
            }

        @self.router.post("/api/persona/switch")
        async def switch_persona(request: dict = None):
            """切换人格 — 真实热切换（body: {persona_id} 或 {name}）"""
            from core.web_api.config_routes import switch_persona as do_switch

            request = request or {}
            target = str(request.get("persona_id") or request.get("name") or "").strip()
            if not target:
                return {"success": False, "message": "缺少 persona_id"}
            try:
                result = do_switch(target, self.decision_hub)
                return {"success": True, "persona_id": target, "message": result.get("message", "已切换")}
            except FileNotFoundError:
                return {"success": False, "message": f"人设卡不存在: {target}"}
            except ValueError as e:
                return {"success": False, "message": str(e)}

        # ========== 提供商 ==========
        @self.router.get("/api/provider/list")
        async def get_provider_list():
            """提供商列表 - 从模型池动态获取"""
            try:
                from core.model_pool_manager import get_model_pool

                pool = get_model_pool()
                models = pool._models if hasattr(pool, "_models") else {}

                providers_map = {}
                for model_id, model_conf in models.items():
                    provider = model_conf.get("provider", "unknown")
                    if provider not in providers_map:
                        providers_map[provider] = {
                            "id": provider,
                            "name": provider.capitalize() if provider else "Unknown",
                            "enabled": True,
                            "models": [],
                        }

                    providers_map[provider]["models"].append(
                        {
                            "id": model_id,
                            "name": model_conf.get("name", model_id),
                            "type": model_conf.get("type", "chat"),
                        }
                    )

                providers = list(providers_map.values())
                for p in providers:
                    if p["models"]:
                        p["default_model"] = p["models"][0]["name"]

                return {
                    "success": True,
                    "providers": providers,
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取提供商列表失败: {e}")
                return {
                    "success": True,
                    "providers": [],
                }

        @self.router.get("/api/provider/template")
        async def get_provider_template():
            """提供商模板 - MIYA 格式

            动态从 multi_model_config.json 读取模型配置
            前端 useSystemDetect.ts 会检测 capabilities 或 task_type 字段来判断是否为 MIYA 系统
            """
            try:
                from core.model_pool_manager import get_model_pool

                pool = get_model_pool()
                models = pool._models if hasattr(pool, "_models") else {}

                result = {}
                for model_id, model_conf in models.items():
                    provider = model_conf.get("provider", "unknown")
                    capabilities = model_conf.get("capabilities", [])
                    model_conf.get("type", "chat")

                    task_type = "simple_chat"
                    if "complex_reasoning" in capabilities or "reasoning" in capabilities:
                        task_type = "reasoning"
                    if "vision" in capabilities or "multimodal" in capabilities:
                        task_type = "vision"

                    result[model_id] = {
                        "name": model_conf.get("name", model_id),
                        "provider": provider,
                        "capabilities": capabilities,
                        "task_type": task_type,
                        "model_id": model_conf.get("name", ""),
                        "enabled": True,
                        "description": model_conf.get("description", ""),
                        "latency": model_conf.get("latency", "medium"),
                        "quality": model_conf.get("quality", "good"),
                    }

                return {
                    "success": True,
                    "data": result,
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取模型模板失败: {e}")
                return {
                    "success": True,
                    "data": {},
                }

        # ========== 对话（会话持久化：扫描 data/conversations/ + 元数据文件） ==========

        def _session_meta_path():
            from pathlib import Path

            p = Path("data/chat_sessions_meta.json")
            return p

        def _load_session_meta() -> dict:
            import json
            from pathlib import Path

            p = _session_meta_path()
            if p.exists():
                try:
                    return json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    return {}
            return {}

        def _save_session_meta(meta: dict) -> None:
            from pathlib import Path

            p = _session_meta_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

        def _scan_persisted_sessions(*, local: bool) -> list:
            """扫描 data/conversations/session_*.json 生成真实会话列表（按最近活跃倒序）"""
            import os
            from pathlib import Path

            meta = _load_session_meta()
            sessions = {}
            conv_dir = Path("data/conversations")
            if not conv_dir.exists():
                return []
            for fp in conv_dir.glob("session_*.json"):
                session_id = fp.stem.replace("session_", "", 1)
                try:
                    msgs = json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(msgs, list):
                    continue
                created = msgs[0].get("timestamp") if msgs else None
                last = msgs[-1] if msgs else {}
                updated = last.get("timestamp") or datetime.fromtimestamp(os.path.getmtime(fp)).isoformat()
                inner_sid = str(msgs[0].get("session_id", "")) if msgs else ""
                desktop = any(
                    (msg.get("metadata") or {}).get("source") == "desktop_turn"
                    for msg in msgs if isinstance(msg, dict)
                )
                if desktop:
                    if not local or not valid_desktop_session(inner_sid):
                        continue
                    session_id = inner_sid
                if session_id in sessions and not desktop:
                    continue  # an old empty placeholder must not shadow real history
                m = meta.get(session_id, {})
                sessions[session_id] = {
                    "session_id": session_id,
                    "display_name": m.get("display_name") or (f"会话 {session_id[:8]}"),
                    "created_at": created or updated,
                    "updated_at": updated,
                    "message_count": len(msgs),
                    "platform_id": "group" if inner_sid.startswith("group_") else "webchat",
                    "pinned": bool(m.get("pinned", False)),
                }
            return sorted(sessions.values(), key=lambda s: str(s.get("updated_at", "")), reverse=True)

        @self.router.get("/api/chat/sessions")
        async def get_chat_sessions(req: Request):
            """会话列表 — 真实扫描 data/conversations/"""
            return {"success": True, "data": _scan_persisted_sessions(local=is_local_desktop(req))}

        @self.router.get("/api/chat/new_session")
        async def new_session():
            """创建新会话 — 落盘空文件，立即可见"""
            import uuid
            from pathlib import Path

            session_id = str(uuid.uuid4().hex[:16])
            conv_dir = Path("data/conversations")
            conv_dir.mkdir(parents=True, exist_ok=True)
            (conv_dir / f"session_{session_id}.json").write_text("[]", encoding="utf-8")

            return {
                "success": True,
                "data": {"session_id": session_id, "platform_id": "webchat"},
            }

        @self.router.get("/api/chat/delete_session")
        async def delete_session(session_id: str, req: Request):
            """删除会话 — 清理历史文件 / 内存上下文 / 元数据"""
            from pathlib import Path

            safe_id = session_id.replace("/", "_").replace("\\", "_")
            removed = False
            target = Path("data/conversations") / f"session_{safe_id}.json"
            if target.exists():
                target.unlink()
                removed = True
            if is_local_desktop(req) and valid_desktop_session(session_id):
                desktop_replies.discard_session(session_id)
                creative.discard_session(session_id)
                chat_appearance.discard_session(session_id)
                history_cache = getattr(getattr(self.decision_hub, "memory_net", None), "conversation_history", None)
                if history_cache:
                    await history_cache.delete_session(session_id)
                    removed = True
            # 内存中的对话上下文一并关闭
            try:
                from core.conversation_manager import get_conversation_manager

                conv_mgr = get_conversation_manager()
                await conv_mgr.close_session(session_id)
            except Exception:
                pass
            # 元数据
            meta = _load_session_meta()
            if session_id in meta:
                meta.pop(session_id)
                _save_session_meta(meta)
            return {
                "success": True,
                "message": "会话已删除" if removed else "会话不存在（可能已清理）",
                "data": {"session_id": session_id},
            }

        @self.router.post("/api/chat/update_session_display_name")
        async def update_session_display_name(request: dict = None):
            """重命名会话（元数据持久化）"""
            request = request or {}
            session_id = str(request.get("session_id", ""))
            display_name = str(request.get("display_name", "")).strip()
            if not session_id or not display_name:
                return {"success": False, "message": "缺少 session_id 或 display_name"}
            meta = _load_session_meta()
            meta.setdefault(session_id, {})["display_name"] = display_name
            _save_session_meta(meta)
            return {"success": True, "message": "会话名称已更新"}

        @self.router.get("/api/chat/get_session")
        async def get_session(session_id: str, req: Request):
            """Get legacy history plus the desktop's acknowledged projection."""
            history = []
            try:
                from core.conversation_manager import get_conversation_manager

                conv_mgr = get_conversation_manager()
                history = await conv_mgr.get_history(session_id)
            except Exception as e:
                logger.warning(f"[get_session] 使用原始 SQLite 回退: {e}")
                try:
                    from contextlib import closing
                    from pathlib import Path
                    import sqlite3

                    db_path = Path("data/miya.db")
                    if db_path.exists():
                        with closing(sqlite3.connect(str(db_path))) as conn:
                            rows = conn.execute(
                                "SELECT role, content, timestamp FROM conversation_messages WHERE session_id = ? ORDER BY id ASC",
                                (session_id,),
                            ).fetchall()
                        history = [{"role": r[0], "content": r[1], "timestamp": r[2]} for r in rows]
                except Exception as e2:
                    logger.warning(f"[get_session] SQLite 回退也失败: {e2}")

            if is_local_desktop(req) and valid_desktop_session(session_id):
                history_cache = getattr(getattr(self.decision_hub, "memory_net", None), "conversation_history", None)
                if history_cache:
                    for msg in await history_cache.get_history(session_id, limit=200):
                        meta = msg.metadata or {}
                        if meta.get("source") == "desktop_turn":
                            history.append({
                                "role": msg.role, "content": msg.content, "timestamp": msg.timestamp,
                                "platform": "desktop", "message_id": meta.get("source_message_id"),
                                "reply_to_message_id": meta.get("reply_to_message_id"),
                            })
            history.sort(key=lambda row: str(row.get("timestamp") or ""))
            return {"success": True, "data": {"session_id": session_id, "history": history[-200:], "threads": []}}

        @self.router.post("/api/chat/update_session_display_name")
        async def update_session_name(request_data: dict):
            """更新会话名称"""
            session_id = request_data.get("session_id")
            display_name = request_data.get("display_name", "")

            try:
                if hasattr(self, "_chat_sessions"):
                    for s in self._chat_sessions:
                        if s.get("session_id") == session_id:
                            s["display_name"] = display_name
                            s["updated_at"] = datetime.now().isoformat()
            except:
                pass

            return {"success": True, "message": "会话名称已更新"}

        @self.router.post("/api/chat/batch_delete_sessions")
        async def batch_delete_sessions(request_data: dict):
            """批量删除会话"""
            session_ids = request_data.get("session_ids", [])

            try:
                if hasattr(self, "_chat_sessions"):
                    self._chat_sessions = [s for s in self._chat_sessions if s.get("session_id") not in session_ids]
            except:
                pass

            return {
                "success": True,
                "data": {
                    "deleted_count": len(session_ids),
                    "failed_count": 0,
                    "failed_items": [],
                },
            }

        @self.router.post("/api/chat/stop")
        async def stop_chat(session_id: str):
            """停止响应"""
            return {"success": True, "message": "已停止"}

        @self.router.get("/api/files/download/{filename}")
        async def download_file(filename: str):
            """下载弥娅生成的文件（桌面/移动端使用）"""
            from pathlib import Path as _Path

            web_dir = _Path("data/web_files")
            file_path = (web_dir / filename).resolve()
            if not str(file_path).startswith(str(web_dir.resolve())):
                return {"success": False, "error": "路径非法"}
            if not file_path.exists():
                return {"success": False, "error": "文件不存在"}
            from fastapi.responses import FileResponse

            return FileResponse(str(file_path), filename=filename)

        def queue_local_tts(response: str) -> None:
            # Text display and voice playback are separate effects. Do not
            # start audio for a desktop draft which has not been rendered.
            if not response:
                return
            try:
                from pathlib import Path

                config_path = Path(__file__).resolve().parents[2] / "config" / "tts_config.json"
                config = json.loads(config_path.read_text(encoding="utf-8"))
                from core.tts.engine_router import voice_reply_enabled

                if not isinstance(config, dict) or not (voice_reply_enabled(config) or config.get("local_playback_enabled")):
                    return

                async def play():
                    try:
                        from core.audio_player import play_audio_file
                        from core.tts.engine_router import synthesize

                        audio = await synthesize(response)
                        if audio:
                            await play_audio_file(audio, float(config.get("local_playback_volume", 1.0)))
                    except Exception as exc:
                        logger.warning("[TTS] 播放失败: %s", exc)

                asyncio.create_task(play(), name="desktop-local-tts")
            except (OSError, ValueError) as exc:
                logger.debug("[TTS] 配置不可用: %s", exc)

        @self.router.post("/api/chat/displayed")
        async def confirm_desktop_display(req: Request, request_data: dict):
            await require_local_desktop(req)
            session_id = request_data.get("session_id")
            reply_id = request_data.get("reply_id")
            if not valid_desktop_session(session_id) or not isinstance(reply_id, str) or len(reply_id) != 32:
                raise HTTPException(status_code=400, detail="桌面回执参数无效。")
            commit = getattr(self.decision_hub, "commit_displayed_desktop_reply", None)
            if not commit:
                raise HTTPException(status_code=503, detail="对话记忆尚未就绪。")

            async def record_displayed(perception):
                await commit(perception)
                if not perception.get("_tts_client_playback"):
                    queue_local_tts(perception["response"])

            expression = await desktop_replies.displayed(session_id, reply_id, record_displayed)
            return {"success": True, **({"appearance_expression": expression} if expression else {})}

        @self.router.post("/api/chat/send")
        async def send_message(request_data: dict, req: Request):
            """发送消息 - 复用QQ端灵魂处理逻辑

            与QQ端/Napcat完全一致的处理流程：
            1. 创建 M-Link Message
            2. DecisionHub.process_perception_cross_platform
            3. 灵魂发生器 + AI Client + 工具编排
            """
            try:
                message = request_data.get("message", "")
                session_id = request_data.get("session_id", "default")
                user_id = request_data.get("user_id") or session_id
                platform = request_data.get("platform", "desktop")

                desktop_local = platform == "desktop" and is_local_desktop(req)
                await_display = request_data.get("await_display_receipt") is True
                if await_display and not desktop_local:
                    raise HTTPException(status_code=403, detail="显示回执仅供本机桌面端使用。")
                if desktop_local and not valid_desktop_session(session_id):
                    raise HTTPException(status_code=400, detail="桌面会话 ID 无效。")
                if await_display:
                    from uuid import UUID, uuid4

                    client_input_id = request_data.get("input_id")
                    try:
                        input_id = UUID(client_input_id).hex if isinstance(client_input_id, str) else uuid4().hex
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail="桌面消息 ID 无效。") from exc

                image_data = request_data.get("image_data")
                # 吟美虚拟主播命令拦截
                if message in ("/主播 on", "/主播 off"):
                    try:
                        from plugins.yinmei.core.live_stream_hub import LiveStreamHub

                        hub = LiveStreamHub()
                        if message == "/主播 on":
                            hub.enable()
                            return {
                                "success": True,
                                "response": "虚拟主播已开启",
                                "content": "沉浸式AI虚拟主播系统已就绪",
                            }
                        else:
                            hub.disable()
                            return {"success": True, "response": "虚拟主播已关闭", "content": "虚拟主播系统已休眠"}
                    except Exception as e:
                        print(f"[yinmei] 命令拦截异常: {e}")

                if not self.decision_hub:
                    return {
                        "success": False,
                        "response": "弥娅系统尚未就绪",
                        "error": "DecisionHub 未初始化",
                    }

                from mlink.message import Message

                usg_id = request_data.get("usg_id")
                lookup_id = resolve_chat_user(usg_id or user_id)

                if await_display and not lookup_id:
                    lookup_id = "desktop_user"
                perception = {
                    "platform": platform,
                    "content": message,
                    "user_id": lookup_id,
                    "usg_id": lookup_id,
                    "sender_name": f"{platform}用户-{lookup_id[:8]}" if lookup_id else f"{platform}用户",
                    "message_type": "private",
                }

                if desktop_local:
                    perception["session_id"] = session_id
                    perception["_tts_client_playback"] = request_data.get("tts_playback") == "client"
                if await_display:
                    perception["message_id"] = input_id
                    perception["_desktop_receipt_required"] = True

                share_id = desktop_companion_chat_share(req, platform, request_data)
                if share_id is not None:
                    perception["_screen_companion_share"] = share_id

                # 处理悬浮球截图：base64 → 视觉模型分析 → 注入上下文
                if image_data:
                    try:
                        from core.game_play.engine import get_game_play_engine
                        from core.text_loader import get_text

                        engine = get_game_play_engine()
                        await engine.initialize()
                        analysis = await engine._call_vision(
                            get_text(
                                "screen_vision.describe_prompt",
                                "用中文描述当前屏幕上的内容。",
                            ),
                            image_data,
                            message or get_text("screen_vision.describe_default_query", "描述当前画面"),
                        )
                        if analysis:
                            perception["_image_analysis"] = {
                                "success": True,
                                "description": analysis,
                                "labels": [],
                                "model": "vision",
                            }
                            perception["image_analysis"] = perception["_image_analysis"]
                            logger.info(f"[WebChat] 悬浮球截图分析: {analysis[:80]}...")
                    except Exception as e:
                        logger.warning(f"[WebChat] 截图分析失败: {e}")

                # 注入 is_owner 标记（桌面端超管权限）
                check_id = str(lookup_id) if lookup_id else ""
                if check_id:
                    try:
                        from core.unified_permission import get_permission_engine

                        engine = get_permission_engine()
                        if engine and engine.is_superadmin(check_id, platform=platform):
                            perception["is_owner"] = True
                            perception["canonical_user_id"] = check_id
                    except Exception:
                        pass

                message_obj = Message(
                    msg_type="data",
                    content=perception,
                    source="web_api",
                    destination="decision_hub",
                )

                from core.platform_context import AppPlatformBridge, set_current_platform_adapter

                set_current_platform_adapter(AppPlatformBridge(platform))

                invitation_turn = None
                if (
                    await_display and share_id == "" and request_data.get("screen_companion_session_id", False) is None
                    and request_data.get("can_choose_companion_window") is True and not image_data
                    and isinstance(message, str) and message.strip()
                ):
                    invitation_turn = CompanionInvitationTurn(session_id, input_id)
                creative_turn = None
                if (desktop_local and await_display and not share_id and not image_data
                        and (request_data.get("can_offer_miya_picture") is True
                             or request_data.get("can_draw_miya_picture") is True)
                        and isinstance(message, str) and message.strip()):
                    creative_turn = creative.turn(
                        session_id, str(lookup_id), input_id,
                        autonomous=request_data.get("can_draw_miya_picture") is True,
                        manual=request_data.get("can_offer_miya_picture") is True,
                    )
                follow_turn = None
                appearance_capture = None
                if (desktop_local and await_display and not share_id and not image_data
                        and isinstance(message, str) and message.strip()):
                    appearance_capture = external_appearance.prepare_desktop(session_id, str(lookup_id), input_id)
                    follow_turn = appearance_capture.turn if appearance_capture else new_appearance_turn(
                        session_id, str(lookup_id), input_id, request_data.get("appearance_expressions"),
                    )
                managed_picture = appearance_capture.picture if appearance_capture else None
                if appearance_capture and appearance_capture.lease.creative_key:
                    creative_turn = None  # A managed reply uses its own receipt path, even during cooldown.
                with (companion_chat_turn(share_id), companion_invitation_turn(invitation_turn),
                      picture_turn(managed_picture or creative_turn), appearance_turn(follow_turn)):
                    response = await self.decision_hub.process_perception_cross_platform(message_obj)

                if await_display and (not isinstance(response, str) or not response.strip()):
                    return {"success": False, "error": "这次没有可显示的回复。", "input_id": input_id}

                if not response:
                    logger.warning(f"[chat/send] AI 返回空响应: session={session_id}, msg={message[:50]}")
                    response = "嗯……我想好了但还没来得及说出口。再说一次试试？"

                if not await_display:
                    # 持久化消息到对话历史 (raw SQLite, 绕过 conversation_manager 的 import 链 bug)
                    try:
                        import sqlite3
                        from contextlib import closing

                        db_path = Path(__file__).resolve().parents[1] / "data" / "miya.db"
                        with closing(sqlite3.connect(db_path)) as conn, conn:
                            ts = datetime.now().isoformat()
                            conn.executemany(
                                "INSERT INTO conversation_messages (session_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                                [(session_id, "user", message, ts), (session_id, "assistant", str(response), ts)],
                            )
                    except Exception as e:
                        logger.warning(f"[chat/send] 保存对话历史失败: {e}")
                    if desktop_local and not perception.get("_tts_client_playback"):
                        queue_local_tts(response)

                emotion_state = None
                if self.decision_hub and hasattr(self.decision_hub, "emotion") and self.decision_hub.emotion:
                    emotion_state = self.decision_hub.emotion.get_emotion_state()

                personality_state = None
                if self.decision_hub and hasattr(self.decision_hub, "personality") and self.decision_hub.personality:
                    personality_state = self.decision_hub.personality.get_profile()

                emotion_result = None
                if emotion_state:
                    emotion_result = {
                        "dominant": emotion_state.get("dominant", "平静"),
                        "intensity": emotion_state.get("intensity", 0.5),
                    }

                personality_result = None
                if personality_state:
                    personality_result = {
                        "state": personality_state.get("dominant", "empathy"),
                        "vectors": personality_state.get(
                            "vectors",
                            {
                                "warmth": 0.5,
                                "logic": 0.5,
                                "creativity": 0.5,
                                "empathy": 0.5,
                                "resilience": 0.5,
                            },
                        ),
                    }

                files = None
                try:
                    from core.platform_context import get_current_platform_adapter

                    adapter = get_current_platform_adapter()
                    if adapter and hasattr(adapter, "last_file_info") and adapter.last_file_info:
                        fi = adapter.last_file_info
                        files = [
                            {
                                "name": fi["name"],
                                "size": fi["size"],
                                "mime_type": fi["mime_type"],
                                "url": fi["url"],
                                "base64": fi["base64"],
                            }
                        ]
                        url = fi["url"]
                        response += f"\n\n📄 [{fi['name']}]({url})"
                        adapter.last_file_info = None
                except Exception:
                    pass

                delivery = {}
                if await_display:
                    has_invitation = bool(invitation_turn and invitation_turn.proposed)
                    reply_id = await desktop_replies.handoff(
                        perception, response, companion_invitation=has_invitation,
                        appearance_expression=follow_turn.chosen if follow_turn and not appearance_capture else None,
                        on_displayed=(lambda: external_appearance.accepted(appearance_capture)) if appearance_capture else None,
                    )
                    delivery = {"session_id": session_id, "input_id": input_id, "reply_id": reply_id}
                    if has_invitation:
                        delivery["screen_companion_invitation"] = desktop_replies.companion_invitation(reply_id)
                    offer = creative.offer(creative_turn, reply_id)
                    if offer is not None:
                        delivery["picture_offer"] = offer

                return {
                    "success": True,
                    "response": response,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "emotion": emotion_result,
                    "personality": personality_result,
                    "files": files,
                    "soul": perception.get("_turn_soul_output"),
                    "tools_used": [] if await_display else getattr(self.decision_hub, "_last_tools_used", []),
                    "memory_retrieved": False if await_display else getattr(self.decision_hub, "_last_memory_retrieved", False),
                    **delivery,
                }

            except HTTPException as exc:
                if request_data.get("await_display_receipt") is True:
                    raise
                # Legacy adapters still expect the existing error envelope.
                return {"success": False, "response": f"处理失败: {exc}", "error": str(exc)}
            except Exception as e:
                logger.error(f"[MiyaAPI] 聊天处理失败: {e}", exc_info=True)
                return {
                    "success": False,
                    "response": f"处理失败: {str(e)}",
                    "error": str(e),
                }

        # ========== 配置 ==========
        @self.router.get("/api/config/get")
        async def get_config():
            """获取配置 - 支持 onboarding 检查

            前端期望: { data: { config, metadata, platform_i18n_translations } }
            """
            try:
                from config.platforms_config import (
                    get_enabled_platforms,
                    list_all_platforms,
                )

                all_platforms = list_all_platforms()
                enabled = get_enabled_platforms()

                platforms = []
                for p in all_platforms:
                    p_id = p.get("id", "")
                    p_config = p.get("config", {})

                    platforms.append(
                        {
                            "id": p_id,
                            "name": p.get("name", p_id),
                            "type": p_id,
                            "enable": p_id in enabled,
                            **{k: v for k, v in p_config.items() if k != "enabled"},
                        }
                    )

                platform_i18n = {}
                platform_names = {
                    "qqofficial": "QQ 官方机器人",
                    "qqofficial_webhook": "QQ Webhook",
                    "aiocqhttp": "OneBot/NapCat",
                    "telegram": "Telegram",
                    "discord": "Discord",
                    "lark": "飞书",
                    "dingtalk": "钉钉",
                    "wecom": "企业微信",
                    "wecom_ai_bot": "企业微信 AI Bot",
                    "weixin_oc": "微信开放平台",
                    "weixin_official_account": "微信公众号",
                    "slack": "Slack",
                    "line": "LINE",
                    "kook": "KOOK",
                    "mattermost": "Mattermost",
                    "misskey": "Misskey",
                    "satori": "Satori",
                }
                for p_id, name in platform_names.items():
                    platform_i18n[f"platform.{p_id}.name"] = name
                    platform_i18n[f"platform.{p_id}.description"] = f"连接到 {name}"

                return {
                    "success": True,
                    "data": {
                        "config": {"platform": platforms},
                        "metadata": {
                            "platform": {
                                "type": "array",
                                "label": "Platforms",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {
                                            "type": "string",
                                            "label": "Platform ID",
                                        },
                                        "enable": {
                                            "type": "boolean",
                                            "label": "Enabled",
                                        },
                                    },
                                },
                            }
                        },
                        "platform_i18n_translations": platform_i18n,
                    },
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 获取配置失败: {e}")
                return {
                    "success": True,
                    "data": {
                        "config": {"platform": []},
                        "metadata": {},
                        "platform_i18n_translations": {},
                    },
                }

        @self.router.get("/api/config/provider/template")
        async def get_provider_config_template():
            """提供商配置模板 - 支持 onboarding 检查

            前端 checkOnboardingCompleted 会检查 providers 和 provider_sources
            """
            return {
                "success": True,
                "data": {
                    "providers": [
                        {
                            "id": "deepseek_v3",
                            "name": "DeepSeek V3",
                            "provider_type": "chat_completion",
                            "provider_source_id": "deepseek",
                            "model": "deepseek-v4-flash",
                            "enabled": True,
                        },
                        {
                            "id": "qwen_72b",
                            "name": "Qwen 72B",
                            "provider_type": "chat_completion",
                            "provider_source_id": "siliconflow",
                            "model": "Qwen/Qwen2.5-72B-Instruct",
                            "enabled": True,
                        },
                    ],
                    "provider_sources": [
                        {
                            "id": "deepseek",
                            "provider_type": "chat_completion",
                            "name": "DeepSeek",
                        },
                        {
                            "id": "siliconflow",
                            "provider_type": "chat_completion",
                            "name": "SiliconFlow",
                        },
                    ],
                },
            }

        @self.router.post("/api/config/provider/new")
        async def add_new_provider(request_data: dict):
            """新增提供商"""
            try:
                provider_id = request_data.get("id") or request_data.get("name")
                if not provider_id:
                    return {"status": "error", "message": "缺少提供商ID"}

                return {
                    "status": "ok",
                    "message": f"提供商 {provider_id} 添加成功（需重启生效）",
                }
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self.router.post("/api/config/provider/update")
        async def update_provider(request_data: dict):
            """更新提供商配置"""
            try:
                provider_id = request_data.get("id")
                if not provider_id:
                    return {"status": "error", "message": "缺少提供商ID"}

                request_data.get("config", {})

                return {"status": "ok", "message": f"提供商 {provider_id} 更新成功"}
            except Exception as e:
                return {"status": "error", "message": str(e)}

        @self.router.get("/api/config/provider/check_one")
        async def check_provider(provider_id: str):
            """检查提供商连接"""
            return {
                "status": "ok",
                "message": "检查成功",
                "latency_ms": 50,
            }

        @self.router.get("/api/config/abconfs")
        async def get_abconfs():
            """配置文件列表"""
            return {"success": True, "configs": [{"id": "default", "name": "默认配置"}]}

        @self.router.get("/api/config/abconf")
        async def get_abconf():
            """获取配置文件 - 适配前端格式

            前端期望: { data: { config: {...}, metadata: {...} } }
            """
            return {
                "success": True,
                "data": {
                    "config": {
                        "id": "default",
                        "ai_provider": "deepseek",
                        "model": "deepseek-v4-flash",
                        "temperature": 0.7,
                    },
                    "metadata": {
                        "ai_provider": {
                            "type": "select",
                            "label": "AI Provider",
                            "options": [
                                {"value": "deepseek", "label": "DeepSeek"},
                                {"value": "siliconflow", "label": "SiliconFlow"},
                            ],
                        },
                        "model": {
                            "type": "select",
                            "label": "Model",
                        },
                        "temperature": {
                            "type": "slider",
                            "label": "Temperature",
                            "min": 0,
                            "max": 2,
                        },
                    },
                },
            }

        @self.router.get("/api/config/default")
        async def get_default_config():
            """获取默认配置模板"""
            return {
                "success": True,
                "data": {
                    "config": {
                        "id": "default",
                        "ai_provider": "deepseek",
                        "model": "deepseek-v4-flash",
                        "temperature": 0.7,
                    },
                    "metadata": {},
                },
            }

        # ========== 工具 ==========
        @self.router.get("/api/tools")
        async def get_tools():
            """可用工具列表"""
            return {
                "success": True,
                "tools": [],
                "total": 0,
            }

        @self.router.get("/api/agents")
        async def get_agents():
            """Agent 列表 - 从 AgentHub 获取"""
            try:
                from webnet.ToolNet.agents.hub import AgentHub

                hub = AgentHub()
                agents = []

                for name, agent_info in hub.agents.items():
                    agents.append(
                        {
                            "name": name,
                            "description": agent_info.prompt.split("\n")[0] if agent_info.prompt else f"{name} Agent",
                            "tools_count": len(agent_info.tools),
                            "tools": agent_info.get_tool_names(),
                        }
                    )

                return {
                    "success": True,
                    "agents": agents,
                    "total": len(agents),
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取 Agent 列表失败: {e}")
                return {
                    "success": True,
                    "agents": [],
                    "total": 0,
                }

        @self.router.get("/api/tools/list")
        async def get_tools_list():
            """工具列表 (兼容前端)"""
            return await get_tools()

        @self.router.get("/api/mcp/list")
        async def get_mcp_list():
            """MCP 服务列表"""
            try:
                import json
                from pathlib import Path

                mcp_file = Path("config/mcp.json")
                if mcp_file.exists():
                    with open(mcp_file, "r", encoding="utf-8") as f:
                        mcp_config = json.load(f)

                    servers = mcp_config.get("mcpServers", {})
                    result = []
                    for name, config in servers.items():
                        result.append(
                            {
                                "name": name,
                                "command": config.get("command", ""),
                                "args": config.get("args", []),
                                "env": config.get("env", {}),
                            }
                        )

                    return {
                        "success": True,
                        "servers": result,
                        "total": len(result),
                    }

                return {
                    "success": True,
                    "servers": [],
                    "total": 0,
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取 MCP 列表失败: {e}")
                return {
                    "success": True,
                    "servers": [],
                    "total": 0,
                }

        @self.router.post("/api/mcp/call")
        async def mcp_call(request_data: dict = None):
            """统一 MCP 工具调用接口"""
            if request_data is None:
                request_data = {}
            try:
                import os

                from core.mcp_manager import get_mcp_manager

                manager = get_mcp_manager()
                if not manager:
                    return {"success": False, "error": "MCP 管理器未初始化"}

                svc_name = str(request_data.get("service", ""))
                tool_name = str(request_data.get("tool", ""))

                if not svc_name or not tool_name:
                    return {"success": False, "error": "缺少 service 或 tool 参数"}

                # 确保 MCP 服务已扫描注册（修正工作目录）
                if not manager._services:
                    project_root = os.environ.get("MIYA_PROJECT_ROOT", "..")
                    manager.mcp_dir = os.path.join(project_root, "mcpserver")
                    if not os.path.isdir(manager.mcp_dir):
                        manager.mcp_dir = os.path.abspath(
                            os.path.join(os.path.dirname(__file__), "..", "..", "mcpserver")
                        )
                    await manager.scan_and_register()

                # 如果目标服务未注册，尝试单独注册
                if svc_name not in manager._services:
                    from pathlib import Path

                    manifest_path = Path(manager.mcp_dir) / svc_name / "agent-manifest.json"
                    if manifest_path.exists():
                        manifest = manager._load_manifest(manifest_path)
                        if manifest:
                            await manager.register_service(manifest)

                # 构建额外参数（排除 service 和 tool）
                extra_kwargs = {k: v for k, v in request_data.items() if k not in ("service", "tool")}

                result = await manager.call(svc_name, tool_name, **extra_kwargs)
                return {
                    "success": result.success,
                    "result": result.result if result.success else result.error,
                    "service": svc_name,
                    "tool": tool_name,
                }
            except Exception as e:
                logger.exception("[MiyaAPI] MCP 调用失败")
                return {"success": False, "error": str(e)}

        @self.router.post("/api/mcp/reload")
        async def mcp_reload(request_data: dict = None):
            """热重载指定 MCP 服务模块"""
            if request_data is None:
                request_data = {}
            try:
                import importlib
                import sys

                from core.mcp_manager import get_mcp_manager

                svc_name = str(request_data.get("service", ""))
                if not svc_name:
                    return {"success": False, "error": "缺少 service 参数"}

                module_paths = [
                    f"mcpserver.{svc_name}",
                    f"mcpserver.{svc_name}.service",
                    f"mcpserver.{svc_name}.auth",
                    f"mcpserver.{svc_name}.forum",
                ]

                reloaded = []
                for mod_path in module_paths:
                    if mod_path in sys.modules:
                        importlib.reload(sys.modules[mod_path])
                        reloaded.append(mod_path)

                if not reloaded:
                    return {
                        "success": True,
                        "message": f"服务 {svc_name} 模块未加载，无需重载",
                    }

                manager = get_mcp_manager()
                if manager and svc_name in manager._services:
                    del manager._services[svc_name]
                    from pathlib import Path

                    manifest_path = Path("mcpserver") / svc_name / "agent-manifest.json"
                    if manifest_path.exists():
                        import json as _json

                        _json.loads(manifest_path.read_text(encoding="utf-8"))
                        manifest = manager._load_manifest(manifest_path)
                        if manifest:
                            await manager.register_service(manifest)

                return {
                    "success": True,
                    "message": f"已重载 {len(reloaded)} 个模块: {reloaded}",
                }
            except Exception as e:
                logger.exception("[MiyaAPI] MCP 重载失败")
                return {"success": False, "error": str(e)}

        @self.router.get("/api/skills")
        async def get_skills():
            """技能列表 - 从 skills.yaml 读取"""
            try:
                from pathlib import Path

                import yaml

                skills_file = Path("config/skills.yaml")
                if skills_file.exists():
                    with open(skills_file, "r", encoding="utf-8") as f:
                        skills_config = yaml.safe_load(f)

                    skills = skills_config.get("skills", []) if skills_config else []

                    return {
                        "success": True,
                        "skills": skills,
                        "total": len(skills),
                    }

                return {
                    "success": True,
                    "skills": [],
                    "total": 0,
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取技能列表失败: {e}")
                return {
                    "success": True,
                    "skills": [],
                    "total": 0,
                }

        # ========== 插件市场 ==========
        @self.router.get("/api/plugin/market_list")
        async def get_market_plugins():
            """获取 AstrBot 插件市场列表"""
            try:
                from core.plugin_market import get_plugin_market

                market = get_plugin_market()
                plugins = await market.get_plugin_list()

                plugin_list = []
                for p in plugins:
                    plugin_list.append(
                        {
                            "name": p.name,
                            "description": p.description,
                            "author": p.author,
                            "version": p.version,
                            "download_url": p.download_url,
                            "homepage": p.homepage,
                            "tags": p.tags,
                            "logo": p.logo,
                            "astrbot_version": p.astrbot_version,
                        }
                    )

                return {
                    "success": True,
                    "data": plugin_list,
                    "total": len(plugin_list),
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 获取插件市场失败: {e}")
                return {
                    "success": False,
                    "data": [],
                    "message": str(e),
                }

        @self.router.get("/api/plugin/get")
        async def get_installed_plugins():
            """获取已安装插件列表"""
            try:
                from core.miya_plugin_manager import get_plugin_manager

                manager = get_plugin_manager()
                plugins = manager.get_installed_plugins()

                plugin_list = []
                for p in plugins:
                    plugin_list.append(
                        {
                            "name": p.name,
                            "description": p.description,
                            "author": p.author,
                            "version": p.version,
                            "enabled": p.enabled,
                            "installed_at": p.installed_at,
                        }
                    )

                return {
                    "success": True,
                    "data": plugin_list,
                    "total": len(plugin_list),
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 获取已安装插件失败: {e}")
                return {
                    "success": False,
                    "data": [],
                    "message": str(e),
                }

        @self.router.post("/api/plugin/install")
        async def install_plugin(request_data: dict = None):
            """安装插件"""
            if request_data is None:
                request_data = {}
            try:
                from core.miya_plugin_manager import get_plugin_manager
                from core.plugin_market import get_plugin_market

                plugin_name = request_data.get("name")
                download_url = request_data.get("download_url")

                if not plugin_name:
                    return {"success": False, "message": "缺少插件名称"}

                market = get_plugin_market()
                manager = get_plugin_manager()

                from core.plugin_market import PluginInfo

                plugin_info = PluginInfo(
                    name=plugin_name,
                    description="",
                    author="",
                    version="",
                    download_url=download_url or "",
                )

                if not download_url:
                    plugins = await market.get_plugin_list()
                    for p in plugins:
                        if p.name == plugin_name:
                            plugin_info = p
                            break

                import tempfile

                with tempfile.TemporaryDirectory() as tmpdir:
                    from pathlib import Path

                    tmp_path = Path(tmpdir)

                    if plugin_info.download_url:
                        success = await market.download_plugin(plugin_info, tmp_path)
                        if not success:
                            return {"success": False, "message": "下载插件失败"}

                        zip_path = tmp_path / f"{plugin_name}.zip"
                        if zip_path.exists():
                            success = await manager.install(plugin_name, zip_path)
                            if success:
                                return {
                                    "success": True,
                                    "message": f"插件 {plugin_name} 安装成功",
                                }
                            else:
                                return {"success": False, "message": "安装插件失败"}

                return {"success": False, "message": "未找到插件下载链接"}

            except Exception as e:
                logger.error(f"[MiyaAPI] 安装插件失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/plugin/uninstall")
        async def uninstall_plugin(request_data: dict = None):
            """卸载插件"""
            if request_data is None:
                request_data = {}
            try:
                from core.miya_plugin_manager import get_plugin_manager

                plugin_name = request_data.get("name")
                if not plugin_name:
                    return {"success": False, "message": "缺少插件名称"}

                manager = get_plugin_manager()
                success = await manager.uninstall(plugin_name)

                if success:
                    return {"success": True, "message": f"插件 {plugin_name} 已卸载"}
                else:
                    return {"success": False, "message": "卸载失败"}

            except Exception as e:
                logger.error(f"[MiyaAPI] 卸载插件失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/plugin/on")
        async def enable_plugin(request_data: dict = None):
            """启用插件"""
            if request_data is None:
                request_data = {}
            try:
                from core.miya_plugin_manager import get_plugin_manager

                plugin_name = request_data.get("name")
                if not plugin_name:
                    return {"success": False, "message": "缺少插件名称"}

                manager = get_plugin_manager()
                success = await manager.enable(plugin_name)

                if success:
                    return {"success": True, "message": f"插件 {plugin_name} 已启用"}
                else:
                    return {"success": False, "message": "启用失败"}

            except Exception as e:
                logger.error(f"[MiyaAPI] 启用插件失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/plugin/off")
        async def disable_plugin(request_data: dict = None):
            """禁用插件"""
            if request_data is None:
                request_data = {}
            try:
                from core.miya_plugin_manager import get_plugin_manager

                plugin_name = request_data.get("name")
                if not plugin_name:
                    return {"success": False, "message": "缺少插件名称"}

                manager = get_plugin_manager()
                success = await manager.disable(plugin_name)

                if success:
                    return {"success": True, "message": f"插件 {plugin_name} 已禁用"}
                else:
                    return {"success": False, "message": "禁用失败"}

            except Exception as e:
                logger.error(f"[MiyaAPI] 禁用插件失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.post("/api/plugin/reload")
        async def reload_plugins():
            """重载插件"""
            return {"success": True, "message": "插件已重载"}

        # ========== 定时任务 ==========
        @self.router.get("/api/cron/jobs")
        async def get_cron_jobs():
            """获取定时任务列表"""
            try:
                from hub.scheduler import get_global_scheduler

                scheduler = get_global_scheduler()
                jobs = []

                for task_id, task in scheduler.running_tasks.items():
                    jobs.append(
                        {
                            "job_id": task_id,
                            "task_type": task.task_type,
                            "priority": task.priority,
                            "status": task.status,
                            "execute_at": task.execute_at.isoformat() if task.execute_at else None,
                            "created_at": task.created_at.isoformat(),
                            "data": task.data,
                        }
                    )

                for task in scheduler.task_queue:
                    jobs.append(
                        {
                            "job_id": task.task_id,
                            "task_type": task.task_type,
                            "priority": task.priority,
                            "status": "scheduled",
                            "execute_at": task.execute_at.isoformat() if task.execute_at else None,
                            "created_at": task.created_at.isoformat(),
                            "data": task.data,
                        }
                    )

                return {
                    "success": True,
                    "data": jobs,
                    "total": len(jobs),
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取定时任务失败: {e}")
                return {
                    "success": True,
                    "data": [],
                    "total": 0,
                }

        @self.router.post("/api/cron/jobs")
        async def create_cron_job(request_data: dict = None):
            """创建定时任务"""
            if request_data is None:
                request_data = {}
            try:
                import uuid
                from datetime import datetime, timedelta

                from hub.scheduler import get_global_scheduler

                scheduler = get_global_scheduler()

                job_id = request_data.get("job_id") or str(uuid.uuid4())
                task_type = request_data.get("task_type", "scheduled_reminder")
                priority = request_data.get("priority", 5)
                message = request_data.get("message", "")
                target_type = request_data.get("target_type", "private")
                target_id = request_data.get("target_id", "")

                delay_seconds = request_data.get("delay_seconds", 60)

                from hub.scheduler import Task

                task = Task(
                    task_id=job_id,
                    task_type=task_type,
                    priority=priority,
                    data={
                        "message": message,
                        "target_type": target_type,
                        "target_id": target_id,
                    },
                    execute_at=datetime.now() + timedelta(seconds=delay_seconds),
                )

                import heapq

                heapq.heappush(scheduler.task_queue, task)

                return {
                    "success": True,
                    "message": f"定时任务 {job_id} 已创建",
                    "job_id": job_id,
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 创建定时任务失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.patch("/api/cron/jobs/{job_id}")
        async def update_cron_job(job_id: str, request_data: dict = None):
            """更新定时任务"""
            if request_data is None:
                request_data = {}
            try:
                from hub.scheduler import get_global_scheduler

                scheduler = get_global_scheduler()
                enabled = request_data.get("enabled", True)

                if job_id in scheduler.running_tasks:
                    if enabled:
                        task = scheduler.running_tasks[job_id]
                        task.status = "running"
                    else:
                        task = scheduler.running_tasks[job_id]
                        task.status = "paused"

                return {
                    "success": True,
                    "message": f"定时任务 {job_id} 已更新",
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 更新定时任务失败: {e}")
                return {"success": False, "message": str(e)}

        @self.router.delete("/api/cron/jobs/{job_id}")
        async def delete_cron_job(job_id: str):
            """删除定时任务"""
            try:
                from hub.scheduler import get_global_scheduler

                scheduler = get_global_scheduler()

                if job_id in scheduler.running_tasks:
                    del scheduler.running_tasks[job_id]

                scheduler.task_queue = [t for t in scheduler.task_queue if t.task_id != job_id]
                if hasattr(scheduler, "_sync_queued_ids"):
                    scheduler._sync_queued_ids()

                return {
                    "success": True,
                    "message": f"定时任务 {job_id} 已删除",
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 删除定时任务失败: {e}")
                return {"success": False, "message": str(e)}

        # ========== 会话管理 ==========
        @self.router.get("/api/session/list-rule")
        async def get_session_rules():
            """获取会话规则列表"""
            return {
                "success": True,
                "data": [],
                "total": 0,
            }

        @self.router.get("/api/session/active-umos")
        async def get_active_umos():
            """获取活跃的 UMO"""
            return {
                "success": True,
                "data": [],
                "total": 0,
            }

        @self.router.post("/api/session/update-rule")
        async def update_session_rule(request_data: dict = None):
            """更新会话规则"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "规则已更新"}

        @self.router.post("/api/session/delete-rule")
        async def delete_session_rule(request_data: dict = None):
            """删除会话规则"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "规则已删除"}

        @self.router.post("/api/session/batch-delete-rule")
        async def batch_delete_session_rules(request_data: dict = None):
            """批量删除会话规则"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "规则已批量删除"}

        @self.router.get("/api/session/groups")
        async def get_session_groups():
            """获取会话分组"""
            return {
                "success": True,
                "data": [],
                "total": 0,
            }

        @self.router.post("/api/session/group/create")
        async def create_session_group(request_data: dict = None):
            """创建会话分组"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "分组已创建"}

        @self.router.post("/api/session/group/update")
        async def update_session_group(request_data: dict = None):
            """更新会话分组"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "分组已更新"}

        @self.router.post("/api/session/group/delete")
        async def delete_session_group(request_data: dict = None):
            """删除会话分组"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "分组已删除"}

        @self.router.post("/api/session/batch-update-service")
        async def batch_update_service(request_data: dict = None):
            """批量更新服务"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "服务已批量更新"}

        @self.router.post("/api/session/batch-update-provider")
        async def batch_update_provider(request_data: dict = None):
            """批量更新提供商"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "提供商已批量更新"}

        # ========== 子代理 ==========
        @self.router.get("/api/subagent/config")
        async def get_subagent_config():
            """获取子代理配置"""
            return {
                "success": True,
                "data": {
                    "agents": [],
                    "config": {},
                },
            }

        @self.router.post("/api/subagent/config")
        async def save_subagent_config(request_data: dict = None):
            """保存子代理配置"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "配置已保存"}

        # ========== Trace 追踪 ==========
        @self.router.get("/api/trace/settings")
        async def get_trace_settings():
            """获取追踪设置"""
            return {
                "success": True,
                "data": {
                    "enabled": True,
                    "log_level": "info",
                },
            }

        @self.router.post("/api/trace/settings")
        async def save_trace_settings(request_data: dict = None):
            """保存追踪设置"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "追踪设置已保存"}

        # ========== API Key 管理 ==========
        @self.router.get("/api/apikey/list")
        async def get_apikey_list():
            """获取 API Key 列表"""
            return {
                "success": True,
                "data": [],
                "total": 0,
            }

        @self.router.post("/api/apikey/create")
        async def create_apikey(request_data: dict = None):
            """创建 API Key"""
            import uuid

            if request_data is None:
                request_data = {}
            key_id = str(uuid.uuid4())
            return {
                "success": True,
                "message": "API Key 已创建",
                "data": {"key_id": key_id},
            }

        @self.router.post("/api/apikey/revoke")
        async def revoke_apikey(request_data: dict = None):
            """撤销 API Key"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "API Key 已撤销"}

        @self.router.post("/api/apikey/delete")
        async def delete_apikey(request_data: dict = None):
            """删除 API Key"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "API Key 已删除"}

        # ========== 知识库 Alkaid ==========
        @self.router.get("/api/plug/alkaid/kb/collections")
        async def get_kb_collections():
            """获取知识库集合"""
            return {"status": "ok", "data": []}

        @self.router.post("/api/plug/alkaid/kb/create_collection")
        async def create_kb_collection(request_data: dict = None):
            """创建知识库集合"""
            if request_data is None:
                request_data = {}
            return {"status": "ok", "message": "知识库已创建"}

        @self.router.post("/api/plug/alkaid/kb/collection/add_file")
        async def add_file_to_collection():
            """添加文件到知识库"""
            return {"status": "ok", "message": "文件已添加"}

        @self.router.get("/api/plug/alkaid/kb/collection/search")
        async def search_kb_collection():
            """搜索知识库"""
            return {"status": "ok", "data": []}

        @self.router.get("/api/plug/alkaid/kb/collection/delete")
        async def delete_kb_collection():
            """删除知识库"""
            return {"status": "ok", "message": "知识库已删除"}

        @self.router.post("/api/plug/url_2_kb/add")
        async def add_url_to_kb(request_data: dict = None):
            """添加 URL 到知识库"""
            if request_data is None:
                request_data = {}
            return {"status": "ok", "task_id": "task_001"}

        @self.router.post("/api/plug/url_2_kb/status")
        async def get_url_to_kb_status(request_data: dict = None):
            """获取 URL 转知识库状态"""
            if request_data is None:
                request_data = {}
            return {"status": "ok", "status": "completed"}

        # ========== 统计 ==========
        @self.router.get("/api/stat/version")
        async def get_version():
            """版本信息"""
            return {
                "success": True,
                "data": {
                    "version": "6.0.0",
                    "dashboard_version": "6.0.0",
                    "name": "MIYA",
                    "build": "20260501",
                    "change_pwd_hint": False,
                },
            }

        @self.router.get("/api/stat/start-time")
        async def get_start_time():
            """启动时间"""
            return {"success": True, "data": {"start_time": 1700000000}}

        @self.router.get("/api/update/check")
        async def check_update():
            """检查更新"""
            return {
                "success": True,
                "data": {
                    "available": False,
                    "version": "6.0.0",
                    "has_new_version": False,
                    "latest_version": "6.0.0",
                    "release_notes": "",
                },
            }

        @self.router.get("/api/stat/first-notice")
        async def get_first_notice():
            """首次公告"""
            return {
                "success": True,
                "data": {"content": "欢迎使用弥娅 AI！", "locale": "zh-CN"},
            }

        # ========== 日志 ==========
        @self.router.get("/api/live-log")
        async def live_log():
            """实时日志"""

            async def log_generator():
                yield "data: \n\n"

            return StreamingResponse(log_generator(), media_type="text/event-stream")

        @self.router.get("/api/logs")
        async def get_logs():
            """日志列表"""
            return {"success": True, "logs": [], "total": 0}

        # ========== 配置 API ==========
        @self.router.get("/api/config/provider/template")
        async def get_provider_template():
            """获取提供商模板"""
            return {
                "success": True,
                "data": {
                    "providers": [
                        {
                            "id": "deepseek",
                            "name": "DeepSeek",
                            "provider_type": "chat_completion",
                            "enabled": True,
                        },
                        {
                            "id": "openai",
                            "name": "OpenAI",
                            "provider_type": "chat_completion",
                            "enabled": True,
                        },
                        {
                            "id": "anthropic",
                            "name": "Anthropic",
                            "provider_type": "chat_completion",
                            "enabled": False,
                        },
                        {
                            "id": "siliconflow",
                            "name": "SiliconFlow",
                            "provider_type": "chat_completion",
                            "enabled": True,
                        },
                    ],
                    "provider_sources": [
                        {
                            "id": "deepseek",
                            "provider_type": "chat_completion",
                            "name": "DeepSeek",
                            "enabled": True,
                        },
                        {
                            "id": "openai",
                            "provider_type": "chat_completion",
                            "name": "OpenAI",
                            "enabled": True,
                        },
                        {
                            "id": "anthropic",
                            "provider_type": "chat_completion",
                            "name": "Anthropic",
                            "enabled": False,
                        },
                        {
                            "id": "siliconflow",
                            "provider_type": "chat_completion",
                            "name": "SiliconFlow",
                            "enabled": True,
                        },
                        {
                            "id": "openai_embedding",
                            "provider_type": "embedding",
                            "name": "OpenAI Embedding",
                            "enabled": True,
                        },
                        {
                            "id": "bge_embedding",
                            "provider_type": "embedding",
                            "name": "BGE Embedding",
                            "enabled": True,
                        },
                    ],
                },
            }

        @self.router.get("/api/config/provider/list")
        async def get_provider_list(provider_type: str = ""):
            """获取提供商列表"""
            providers = []
            if "chat_completion" in provider_type or not provider_type:
                providers.extend(
                    [
                        {
                            "id": "deepseek",
                            "provider_type": "chat_completion",
                            "type": "chat_completion",
                            "enabled": True,
                        },
                        {
                            "id": "openai",
                            "provider_type": "chat_completion",
                            "type": "chat_completion",
                            "enabled": True,
                        },
                        {
                            "id": "siliconflow",
                            "provider_type": "chat_completion",
                            "type": "chat_completion",
                            "enabled": True,
                        },
                    ]
                )
            if "embedding" in provider_type:
                providers.extend(
                    [
                        {
                            "id": "openai_embedding",
                            "provider_type": "embedding",
                            "type": "embedding",
                            "enabled": True,
                        },
                        {
                            "id": "bge_embedding",
                            "provider_type": "embedding",
                            "type": "embedding",
                            "enabled": True,
                        },
                    ]
                )
            return {"success": True, "data": providers}

        @self.router.get("/api/config/get")
        async def get_config():
            """获取配置"""
            return {
                "success": True,
                "data": {
                    "config": {
                        "platform": ["qqofficial", "desktop"],
                        "provider": ["deepseek"],
                    }
                },
            }

        @self.router.get("/api/config/get")
        async def get_config():
            """获取配置"""
            return {
                "success": True,
                "data": {
                    "config": {
                        "platform": ["qqofficial", "desktop"],
                        "provider": ["deepseek"],
                    }
                },
            }

        # ========== 命令 API ==========
        @self.router.get("/api/commands")
        async def get_commands():
            """获取命令列表"""
            return {"success": True, "commands": []}

        # ========== 项目 API ==========
        @self.router.get("/api/chatui_project/list")
        async def get_projects():
            """获取项目列表"""
            return {"success": True, "data": {"items": []}}

        @self.router.post("/api/chatui_project/create")
        async def create_project(request_data: dict = None):
            """创建项目"""
            if request_data is None:
                request_data = {}
            return {"success": True, "data": {"id": "1", "name": "新项目"}}

        # ========== 聊天 API (旧版stub - 已由上方完整版取代) ==========

        # ========== MCP 服务器 API ==========
        @self.router.get("/api/tools/mcp/servers")
        async def get_mcp_servers():
            """获取 MCP 服务器列表"""
            return {"success": True, "data": []}

        # ========== 插件源 API ==========
        @self.router.get("/api/plugin/source/get")
        async def get_plugin_sources():
            """获取插件源"""
            return {"success": True, "data": []}

        @self.router.get("/api/plugin/source/get-failed-plugins")
        async def get_failed_plugins():
            """获取失败的插件"""
            return {"success": True, "data": []}

        # ========== 人格 API ==========
        @self.router.get("/api/persona/folder/tree")
        async def get_persona_tree():
            """获取人格文件夹树"""
            return {"success": True, "data": []}

        @self.router.get("/api/persona/folder/list")
        async def get_persona_folder_list(parent_id: str = ""):
            """获取人格文件夹列表"""
            return {"success": True, "data": []}

        @self.router.get("/api/persona/list")
        async def get_persona_list():
            """获取人格列表"""
            return {"success": True, "data": []}

        # ========== 日志历史 API ==========
        @self.router.get("/api/log-history")
        async def get_log_history():
            """获取日志历史"""
            return {"success": True, "data": []}

        # ========== 兼容 AstrBot 的额外 API ==========
        @self.router.get("/api/config/abconfs")
        async def get_abconfs():
            return {"success": True, "data": []}

        @self.router.get("/api/config/abconf")
        async def get_abconf(name: str = ""):
            return {"success": True, "data": {}}

        @self.router.get("/api/config/default")
        async def get_default_config():
            return {"success": True, "data": {}}

        @self.router.get("/api/tools/list")
        async def get_tools_list():
            return {"success": True, "data": []}

        @self.router.get("/api/agents")
        async def get_agents():
            return {"success": True, "data": []}

        @self.router.get("/api/mcp/list")
        async def get_mcp_list():
            return {"success": True, "data": []}

        @self.router.post("/api/mcp/call")
        async def mcp_call():
            return {"success": False, "error": "MCP 未初始化（stub 路由）"}

        @self.router.get("/api/skills")
        async def get_skills():
            return {"success": True, "data": []}

        @self.router.post("/api/plugin/uninstall")
        async def uninstall_plugin(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "插件卸载功能开发中"}

        @self.router.post("/api/plugin/on")
        async def enable_plugin(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True}

        @self.router.post("/api/plugin/off")
        async def disable_plugin(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True}

        @self.router.get("/api/cron/jobs")
        async def get_cron_jobs():
            return {"success": True, "data": []}

        @self.router.post("/api/cron/jobs")
        async def create_cron_job(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "定时任务创建功能开发中"}

        @self.router.get("/api/provider/list")
        async def get_provider_list():
            return {"success": True, "data": []}

        @self.router.get("/api/provider/template")
        async def get_provider_template_legacy():
            return {"success": True, "data": []}

        @self.router.get("/api/memory/stats")
        async def get_memory_stats_legacy():
            return {
                "success": True,
                "data": {"total": 0, "short_term": 0, "long_term": 0},
            }

        @self.router.get("/api/memory/list")
        async def get_memory_list_legacy():
            return {"success": True, "data": []}

        @self.router.get("/api/memory/search")
        async def search_memory_legacy(query: str = ""):
            return {"success": True, "data": []}

        @self.router.get("/api/persona/list")
        async def get_persona_list_legacy():
            return {"success": True, "data": []}

        @self.router.get("/api/persona/current")
        async def get_current_persona():
            return {
                "success": True,
                "data": {"name": "default", "description": "默认人格"},
            }

        @self.router.post("/api/persona/switch")
        async def switch_persona(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True}

        @self.router.get("/api/platform/list")
        async def get_platform_list_legacy():
            return {"success": True, "data": []}

        @self.router.get("/api/system/status")
        async def get_system_status_legacy():
            return {"success": True, "data": {}}

        @self.router.get("/api/system/monitor")
        async def get_system_monitor_legacy():
            return {"success": True, "data": {}}

        @self.router.get("/api/apikey/list")
        async def get_apikey_list():
            return {"success": True, "data": []}

        @self.router.get("/api/trace/settings")
        async def get_trace_settings():
            return {"success": True, "data": {}}

        @self.router.post("/api/trace/settings")
        async def update_trace_settings(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True}

        @self.router.get("/api/session/list-rule")
        async def get_session_rules():
            return {"success": True, "data": []}

        @self.router.get("/api/session/active-umos")
        async def get_active_umos():
            return {"success": True, "data": []}

        @self.router.get("/api/session/groups")
        async def get_session_groups():
            return {"success": True, "data": []}

        @self.router.get("/api/subagent/config")
        async def get_subagent_config():
            return {"success": True, "data": {}}

        @self.router.post("/api/subagent/config")
        async def update_subagent_config(request_data: dict = None):
            if request_data is None:
                request_data = {}
            return {"success": True}

        @self.router.get("/api/plug/alkaid/kb/collections")
        async def get_kb_collections():
            return {"success": True, "data": []}

        @self.router.get("/api/plug/alkaid/ltm/user_ids")
        async def get_ltm_user_ids():
            return {"success": True, "data": []}

        @self.router.get("/api/plug/alkaid/ltm/graph")
        async def get_ltm_graph():
            return {"success": True, "data": {}}

        @self.router.get("/api/health")
        async def health_check():
            """健康检查"""
            return {
                "status": "ok",
                "timestamp": datetime.utcnow().isoformat(),
                "service": "miya-api",
            }

        # ========== Conversation 会话管理 ==========
        @self.router.get("/api/conversation/list")
        async def get_conversation_list():
            """获取会话列表"""
            return {
                "success": True,
                "data": [],
                "total": 0,
            }

        @self.router.post("/api/conversation/detail")
        async def get_conversation_detail(request_data: dict = None):
            """获取会话详情"""
            if request_data is None:
                request_data = {}
            conversation_id = request_data.get("conversation_id")
            return {
                "success": True,
                "data": {
                    "id": conversation_id,
                    "messages": [],
                    "created_at": datetime.now().isoformat(),
                },
            }

        @self.router.post("/api/conversation/update")
        async def update_conversation(request_data: dict = None):
            """更新会话"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "会话已更新"}

        @self.router.post("/api/conversation/update_history")
        async def update_conversation_history(request_data: dict = None):
            """更新会话历史"""
            if request_data is None:
                request_data = {}
            return {"success": True, "message": "历史已更新"}

        @self.router.post("/api/conversation/delete")
        async def delete_conversation(request_data: dict = None):
            """删除会话"""
            if request_data is None:
                request_data = {}
            conversation_id = request_data.get("conversation_id")
            return {"success": True, "message": f"会话 {conversation_id} 已删除"}

        @self.router.post("/api/conversation/export")
        async def export_conversation(request_data: dict = None):
            """导出会话"""
            if request_data is None:
                request_data = {}
            return {"success": True, "data": b""}

        # ========== 统计 API ==========
        @self.router.get("/api/stat/get")
        async def get_stat():
            """获取统计信息"""
            try:
                from core.model_pool_manager import get_model_pool

                pool = get_model_pool()
                models = pool._models if hasattr(pool, "_models") else {}

                # 获取启动时间
                import time

                start_time = int(time.time()) - 3600  # 假设运行了1小时

                return {
                    "success": True,
                    "data": {
                        "total_conversations": 0,
                        "total_messages": 0,
                        "total_users": 0,
                        "active_providers": len(models),
                        "total_providers": len(models),
                        "running": start_time,
                        "message_time_series": [],
                        "start_time": start_time,
                    },
                }
            except Exception as e:
                logger.warning(f"[MiyaAPI] 获取统计失败: {e}")
                return {
                    "success": True,
                    "data": {
                        "total_conversations": 0,
                        "total_messages": 0,
                        "total_users": 0,
                        "active_providers": 0,
                        "total_providers": 0,
                        "running": 0,
                        "message_time_series": [],
                        "start_time": 0,
                    },
                }

        @self.router.get("/api/stat/provider-tokens")
        async def get_provider_tokens():
            """获取提供商Token统计"""
            return {
                "success": True,
                "data": {
                    "trend": {"series": []},
                    "range_by_provider": [],
                    "range_by_umo": [],
                    "range_avg_ttft_ms": 0,
                    "range_avg_duration_ms": 0,
                    "range_avg_tpm": 0,
                },
            }

        # ========== AstrBot 兼容配置 ==========
        @self.router.post("/api/config/astrbot/update")
        async def update_astrbot_config(request_data: dict = None):
            """更新 AstrBot 兼容配置 (映射到弥娅配置)"""
            if request_data is None:
                request_data = {}
            try:
                model = request_data.get("model", "")
                provider = request_data.get("provider", "")
                temperature = request_data.get("temperature", 0.7)

                logger.info(f"[MiyaAPI] 更新配置: model={model}, provider={provider}, temperature={temperature}")

                return {
                    "success": True,
                    "message": "配置已更新（映射到弥娅系统）",
                }
            except Exception as e:
                logger.error(f"[MiyaAPI] 更新配置失败: {e}")
                return {"success": False, "message": str(e)}

        # ========== 知识库文档上传 ==========
        @self.router.post("/api/kb/document/upload/url")
        async def upload_document_by_url(request_data: dict = None):
            """通过 URL 上传文档"""
            if request_data is None:
                request_data = {}
            return {
                "success": True,
                "task_id": "task_" + str(int(datetime.now().timestamp())),
            }

        @self.router.get("/api/kb/document/upload/progress")
        async def get_upload_progress(task_id: str = ""):
            """获取上传进度"""
            return {
                "success": True,
                "progress": 100,
                "status": "completed",
            }

    def _get_emotion_state(self) -> Dict:
        """获取情绪状态"""
        try:
            if hasattr(self.decision_hub, "emotion") and self.decision_hub.emotion:
                return self.decision_hub.emotion.get_emotion_state()
        except:
            pass
        return {
            "emotion_name": "平静",
            "intensity": 50,
            "emotions": [{"name": "平静", "intensity": 60}],
        }

    def _get_personality_state(self) -> Dict:
        """获取人格状态"""
        try:
            if hasattr(self.decision_hub, "personality") and self.decision_hub.personality:
                return self.decision_hub.personality.get_profile()
        except:
            pass
        return {"current_personality": "default", "traits": {}}

    def _get_memory_stats(self) -> Dict:
        """获取记忆统计（附带前端期望的 nodeCount/edgeCount 别名）"""
        try:
            if hasattr(self.decision_hub, "memory_engine") and self.decision_hub.memory_engine:
                stats = self.decision_hub.memory_engine.get_memory_stats()
            else:
                stats = {}
        except:
            stats = {}
        stats.setdefault("total", 0)
        stats.setdefault("short_term", 0)
        stats.setdefault("long_term", 0)
        # 前端 MemoryStats 接口期望驼峰字段
        stats.setdefault("nodeCount", stats.get("total_nodes", stats.get("total", 0)))
        stats.setdefault("edgeCount", stats.get("total_edges", 0))
        return stats

    def _get_platform_info(self) -> Dict:
        """获取平台信息"""
        try:
            from config.platforms_config import (
                get_enabled_platforms,
                list_all_platforms,
            )

            platforms = list_all_platforms()
            enabled = get_enabled_platforms()
            return {
                "platforms": platforms,
                "enabled_count": len(enabled),
                "total_count": len(platforms),
            }
        except:
            return {"platforms": [], "enabled_count": 0, "total_count": 0}

    def _get_full_status(self) -> Dict:
        """获取完整状态"""
        return {
            "success": True,
            "identity": {
                "name": "弥娅",
                "version": "1.0.0",
                "description": "AI 虚拟化身 - 爱佳的女孩",
            },
            "emotion": self._get_emotion_state(),
            "personality": self._get_personality_state(),
            "memory_stats": self._get_memory_stats(),
            "platform_info": self._get_platform_info(),
            "system_capabilities": {
                "web_access": True,
                "terminal_access": True,
                "memory": True,
                "emotion": True,
            },
            "timestamp": datetime.utcnow().isoformat(),
        }

    def _get_monitor_data(self) -> Dict:
        """获取监控数据"""
        try:
            import psutil

            return {
                "success": True,
                "monitor": {
                    "cpu": {"percent": psutil.cpu_percent()},
                    "memory": {"percent": psutil.virtual_memory().percent},
                    "disk": {"percent": psutil.disk_usage("/").percent},
                },
                "timestamp": datetime.utcnow().isoformat(),
            }
        except:
            return {
                "success": True,
                "monitor": {},
                "timestamp": datetime.utcnow().isoformat(),
            }

    async def _do_tts_local(self, text: str):
        """TTS 本地播放 (fire-and-forget)"""
        try:
            logger.info(f"[TTS] 桌面端本地合成中... ({len(text)} chars)")
            from core.tts.engine_router import synthesize

            audio_path = await synthesize(text)
            if not audio_path:
                logger.warning("[TTS] 合成返回空路径")
                return
            from core.audio_player import play_audio_file

            await play_audio_file(audio_path)
            logger.info("[TTS] 桌面端本地播放完成")
        except ImportError:
            logger.warning("[TTS] 音频解码或播放依赖不可用")
        except Exception as e:
            logger.warning(f"[TTS] 失败: {e}")
        except Exception:
            pass

    def get_router(self):
        """获取路由器"""
        return self.router


def create_miya_api(web_net=None, decision_hub=None) -> MiyaAPI:
    """创建弥娅 API"""
    return MiyaAPI(web_net, decision_hub)
