"""
OneBot / NapCat 平台适配器

基于 OneBot v11 反向 WebSocket 协议。
支持 QQ (NapCat、LLOneBot、Lagrange 等)。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from datetime import datetime, timezone, UTC
from pathlib import Path
from typing import Any, Dict, Optional

from core.unified_platform.base import BasePlatform

from .message_mixin import MessageMixin

logger = logging.getLogger("Miya.Platform.OneBot")


class OneBotPlatform(MessageMixin, BasePlatform):
    """OneBot / NapCat 平台"""

    tts_delivery_in_adapter = True
    platform_id = "aiocqhttp"
    platform_name = "OneBot/NapCat"
    health_check_interval = 30.0
    # Keep the platform lifecycle aware of the listener task.  The listener also
    # retries while NapCat is starting, but BasePlatform must be able to wait for
    # that task instead of marking the platform offline after one short probe.
    auto_reconnect = True

    # 社交能力声明
    supports_like = True
    supports_poke = True
    supports_emoji_reaction = True
    supports_group_members = True

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        BasePlatform.__init__(self, config)
        self._ws_url = self._read_ws_url()
        self._bot_qq = os.getenv("QQ_BOT_QQ", self.config.get("bot_qq", ""))
        self._ws: Optional[Any] = None
        self._connected = False
        self._connected_event = asyncio.Event()
        self._shutting_down = False
        self._pending_echoes: Dict[str, asyncio.Future] = {}
        self._history_recovery_task: Optional[asyncio.Task] = None
        self._loaded_config: dict = {}
        self._process_locks: Dict[str, asyncio.Lock] = {}
        self._poke_cooldown: Dict[str, float] = {}  # user_id → last_poke_time
        self._hub_refs_set = False
        self._queue_initialized = False
        # 群聊忙时消息合并缓冲: group_id → [消息上下文, ...]（缓解多人同时@时处理不过来）
        self._pending_group_messages: Dict[str, list] = {}
        self._group_event_queues: Dict[str, asyncio.Queue] = {}
        self._group_event_workers: Dict[str, asyncio.Task] = {}
        # 群成员缓存: group_id → (timestamp, [member_info_dict, ...])
        self._group_member_cache: Dict[int, tuple] = {}
        # 群文件上传缓存: group_id → [(user_id, file_name, file_size, timestamp), ...]
        self._recent_uploads: Dict[int, list] = {}
        # 文件/图片发送串行锁：NapCat 并发上传多文件易触发限流/失败
        self._file_send_lock = asyncio.Lock()
        # 事件消息后台任务集合（WS 接收循环不得被长耗时 AI 管线阻塞）
        self._event_tasks: set = set()

    @staticmethod
    def _read_ws_url() -> str:
        """从 .env 读取 OneBot WebSocket 地址"""
        ws_url = os.getenv("QQ_ONEBOT_WS_URL", "")
        if ws_url:
            return ws_url
        # 回退: 反向 WS 模式 — 弥娅监听，NapCat 主动连接
        return "ws://127.0.0.1:3001"

    @property
    def _config_data(self) -> dict:
        if not self._loaded_config:
            self._loaded_config = self._load_qq_config()
        return self._loaded_config

    def _load_qq_config(self) -> dict:
        """加载 qq_config.yaml 配置"""
        try:
            from pathlib import Path

            import yaml

            config_path = Path(__file__).parent.parent.parent / "config" / "qq_config.yaml"
            if config_path.exists():
                with open(config_path, "r", encoding="utf-8") as f:
                    full = yaml.safe_load(f) or {}
                    qq = full.get("qq", {})
                    compatibility = full.get("compatibility", {})
                    onebot_compatibility = compatibility.get("onebot", {})
                    return {
                        "superadmin_qq": os.getenv("QQ_SUPERADMIN_QQ", ""),
                        "group_whitelist": qq.get("access_control", {}).get("group_whitelist", []),
                        "group_blacklist": qq.get("access_control", {}).get("group_blacklist", []),
                        "user_whitelist": qq.get("access_control", {}).get("user_whitelist", []),
                        "user_blacklist": qq.get("access_control", {}).get("user_blacklist", []),
                        "access_control_enabled": qq.get("access_control", {}).get("enabled", False),
                        "max_message_length": qq.get("commands", {}).get("qq_max_message_length", 200),
                        "image_analysis_enabled": qq.get("image_recognition", {})
                        .get("ai_analysis", {})
                        .get("enabled", True),
                        "image_analysis_timeout": qq.get("image_recognition", {})
                        .get("ai_analysis", {})
                        .get("timeout", 30),
                        "image_transport": onebot_compatibility.get("image_transport", "base64"),
                        "file_transport": onebot_compatibility.get("file_transport", "base64"),
                    }
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 加载 qq_config.yaml 失败: {e}")
        return {}

    # ============ 决策中心引用登记 ============

    def _ensure_decision_hub_refs(self):
        """一次性设置决策中心引用 & 启动调度器 & 注册 M-Link 节点"""
        self._hub_refs_set = True
        try:
            miya = getattr(self, "_miya_core", None)
            if not miya or not hasattr(miya, "decision_hub"):
                return
            miya.decision_hub.onebot_client = self
            miya.decision_hub.qq_net = self
            logger.info(f"[{self.platform_id}] DecisionHub 引用已登记")
        except Exception as e:
            logger.debug(f"[{self.platform_id}] DecisionHub 引用登记失败: {e}")

        # 启动调度器（定时任务 / 主动聊天 / 时段问候）
        try:
            miya = getattr(self, "_miya_core", None)
            if miya and hasattr(miya, "scheduler") and miya.scheduler:
                from hub.scheduler import set_global_scheduler

                miya.scheduler.onebot_client = self
                miya.scheduler.main_event_loop = asyncio.get_running_loop()
                set_global_scheduler(miya.scheduler)
                # 注入跨平台分发器，让定时任务支持所有平台（微信/QQ/飞书/Telegram 等）
                if (
                    hasattr(miya, "decision_hub")
                    and miya.decision_hub
                    and getattr(miya.scheduler, "cross_platform_sender", None) is None
                ):
                    miya.scheduler.cross_platform_sender = miya.decision_hub._dispatch_proactive_message
                    logger.info(f"[{self.platform_id}] 调度器跨平台分发器已注入")
                if not getattr(miya.scheduler, "_started", False):
                    miya.scheduler.start_background()
                    logger.info(f"[{self.platform_id}] 调度器已启动")
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 调度器启动失败: {e}")

        # 注册 M-Link 节点
        try:
            miya = getattr(self, "_miya_core", None)
            if miya and hasattr(miya, "mlink") and miya.mlink:
                miya.mlink.register_node(
                    "onebot_platform",
                    [
                        "onebot_group_chat",
                        "onebot_private_chat",
                        "onebot_command",
                        "onebot_message_history",
                        "onebot_poke",
                        "onebot_multimedia",
                        "onebot_image_analysis",
                    ],
                )
                logger.info(f"[{self.platform_id}] M-Link 节点已注册")
        except Exception as e:
            logger.debug(f"[{self.platform_id}] M-Link 节点注册失败: {e}")

    # ============ 访问控制 ============

    def _is_group_allowed(self, group_id: str) -> bool:
        cfg = self._config_data
        if not cfg.get("access_control_enabled", False):
            return True
        try:
            gid = int(group_id)
        except ValueError:
            return True
        blacklist = cfg.get("group_blacklist", [])
        if gid in blacklist:
            logger.debug(f"[{self.platform_id}] 群黑名单拦截: {gid}")
            return False
        whitelist = cfg.get("group_whitelist", [])
        if whitelist:
            return gid in whitelist
        return True

    def _is_user_allowed(self, user_id: str) -> bool:
        cfg = self._config_data
        if not cfg.get("access_control_enabled", False):
            return True
        try:
            uid = int(user_id)
        except ValueError:
            return True
        blacklist = cfg.get("user_blacklist", [])
        if uid in blacklist:
            logger.debug(f"[{self.platform_id}] 用户黑名单拦截: {uid}")
            return False
        whitelist = cfg.get("user_whitelist", [])
        if whitelist:
            return uid in whitelist
        return True

    # ============ @ 检测 ============

    def _is_at_bot(self, message, bot_qq: str) -> bool:
        if isinstance(message, str):
            return f"@{bot_qq}" in message or f"[CQ:at,qq={bot_qq}]" in message
        for seg in message:
            if isinstance(seg, dict) and seg.get("type") == "at":
                at_qq = str(seg.get("data", {}).get("qq", ""))
                if at_qq == bot_qq:
                    return True
        return False

    def _extract_at_list(self, message) -> list:
        import re

        at_list = []
        if isinstance(message, str):
            for m in re.finditer(r"\[CQ:at,qq=(\d+)\]", message):
                with contextlib.suppress(ValueError):
                    at_list.append(int(m.group(1)))
            return at_list
        for seg in message:
            if isinstance(seg, dict) and seg.get("type") == "at":
                at_qq = seg.get("data", {}).get("qq")
                if at_qq:
                    with contextlib.suppress(ValueError, TypeError):
                        at_list.append(int(at_qq))
        return at_list

    def _direct_image_analysis_allowed(
        self,
        content: str = "",
        *,
        message_type: str = "group",
        is_at_bot: bool = False,
        is_owner: bool = False,
        user_id: str = "",
        group_id: str = "",
    ) -> bool:
        """判断当前消息中的直接图片是否允许进入视觉模型。

        图片消息在进入视觉模型前必须经过这一层检查，否则 DecisionHub
        后置的群聊守卫虽然会丢弃回复，视觉模型调用产生的 token 消耗却已经
        发生。私聊直接图片不在这里分析，需通过引用图片分支触发；引用消息
        由调用方单独处理，因此不在这里作为触发条件判断。
        """
        if message_type != "group":
            # 私聊：主人发的图片直接进入视觉分析（本地千问优先，成本可控）
            return bool(is_owner)
        if is_at_bot or is_owner:
            return True

        try:
            from core.text_loader import get_chatbot_keywords

            content_lower = (content or "").lower()
            if any(kw.lower() in content_lower for kw in get_chatbot_keywords()):
                return True
        except Exception:
            # 关键词配置不可用时继续检查其它条件；对图片消息宁可跳过分析，
            # 也不要在无法确认触发条件时调用视觉模型。
            pass

        # 关闭“仅关键词触发”后，活跃会话可继续触发回复。配置/谛听不可用
        # 时保持默认的关键词模式，避免无意放行图片视觉分析。
        try:
            from config.config_utils import get_qq_config

            keyword_only = bool(get_qq_config("qq", "features", "passive_chat_keyword_only", default=True))
        except Exception:
            keyword_only = True

        if not keyword_only:
            try:
                from memory.diteng_listener import get_diting

                if get_diting().is_user_active_with_bot(str(group_id), str(user_id)):
                    return True
            except Exception:
                pass

        return False

    def _reply_image_analysis_allowed(
        self,
        content: str = "",
        *,
        message_type: str = "group",
        is_at_bot: bool = False,
        is_owner: bool = False,
        user_id: str = "",
        group_id: str = "",
        reply_to_bot: bool = False,
    ) -> bool:
        """判断引用消息中的图片是否允许进入视觉模型。"""
        if message_type != "group" or reply_to_bot:
            return True
        return self._direct_image_analysis_allowed(
            content,
            message_type=message_type,
            is_at_bot=is_at_bot,
            is_owner=is_owner,
            user_id=user_id,
            group_id=group_id,
        )

    # ============ 群名解析 (OneBot 专用) ============

    async def _resolve_group_name(self, group_id: str) -> str:
        try:
            info = await self._call_onebot_api("get_group_info", {"group_id": int(group_id)})
            if isinstance(info, dict):
                return info.get("group_name", "")
        except Exception:
            pass
        return ""

    async def _do_connect(self) -> bool:
        try:
            import aiohttp

            self._shutting_down = False

            # 清理已死亡的任务，防止 accumulate dead tasks
            self._tasks[:] = [t for t in self._tasks if not t.done()]

            # 如果已有后台任务在运行，不重复创建；等待它完成握手。
            if self._tasks:
                try:
                    await asyncio.wait_for(self._connected_event.wait(), timeout=15.0)
                except asyncio.TimeoutError as exc:
                    raise ConnectionError(f"OneBot WebSocket 尚未连接: {self._ws_url}") from exc
                return bool(self._connected and self._ws is not None)

            self._ws = None
            self._connected = False
            self._connected_event.clear()

            async def listen_loop():
                retry_delay = 1
                while not self._shutting_down:
                    try:
                        async with aiohttp.ClientSession() as session:
                            token = os.getenv("QQ_ONEBOT_TOKEN", "").strip()
                            headers = {"Authorization": f"Bearer {token}"} if token else None
                            async with session.ws_connect(self._ws_url, headers=headers) as ws:
                                self._ws = ws
                                self._connected = True
                                self._connected_event.set()
                                logger.info(f"[{self.platform_id}] 已连接到 {self._ws_url}")
                                retry_delay = 1
                                await self._stop_group_history_recovery()
                                self._history_recovery_task = asyncio.create_task(
                                    self._recover_recent_group_history_with_retry(),
                                    name="onebot_group_history_recovery",
                                )

                                async for msg in ws:
                                    if msg.type == aiohttp.WSMsgType.TEXT:
                                        data = json.loads(msg.data)
                                        # 处理 echo 响应（必须优先、即时读取）
                                        echo = data.get("echo")
                                        if echo and echo in self._pending_echoes:
                                            self._pending_echoes.pop(echo).set_result(data)
                                            continue
                                        # 事件消息：交给后台任务处理。若在此处直接 await，
                                        # 长耗时的 AI 决策管线会阻塞整个接收循环，
                                        # 导致 echo 应答无法读取、所有 API 调用超时
                                        await self._dispatch_event(data)
                                    elif msg.type == aiohttp.WSMsgType.ERROR:
                                        logger.error(f"[{self.platform_id}] WebSocket 错误")
                                        break

                                # A clean server-side close also ends the async
                                # iterator without raising.  Mark it offline so
                                # health checks and the retry loop can recover.
                                self._connected = False
                                self._ws = None
                                self._connected_event.clear()
                                await self._stop_group_history_recovery()
                                if not self._shutting_down:
                                    logger.warning(
                                        f"[{self.platform_id}] WebSocket 已关闭，{retry_delay}s 后重连"
                                    )
                                    await asyncio.sleep(retry_delay)
                                    retry_delay = min(retry_delay * 2, 30)

                    except asyncio.CancelledError:
                        await self._stop_group_history_recovery()
                        logger.info(f"[{self.platform_id}] listen_loop 任务取消")
                        break
                    except Exception as e:
                        await self._stop_group_history_recovery()
                        if self._shutting_down:
                            break
                        if retry_delay <= 4:
                            logger.warning(f"[{self.platform_id}] 连接断开: {e}, {retry_delay}s 后重连")
                        else:
                            logger.debug(f"[{self.platform_id}] 连接断开: {e}, {retry_delay}s 后重连")
                        self._connected = False
                        self._ws = None
                        self._connected_event.clear()
                        await asyncio.sleep(retry_delay)
                        retry_delay = min(retry_delay * 2, 30)

                self._connected = False
                self._ws = None

            listen_task = asyncio.create_task(listen_loop())
            self._tasks.append(listen_task)
            try:
                await asyncio.wait_for(self._connected_event.wait(), timeout=15.0)
            except asyncio.TimeoutError as exc:
                # Keep the listener alive: NapCat can finish starting after the
                # initial connect attempt and the next lifecycle retry will wait
                # on the same task.
                raise ConnectionError(f"OneBot WebSocket 尚未连接: {self._ws_url}") from exc
            return bool(self._connected and self._ws is not None)

        except ConnectionError:
            # Let BasePlatform's reconnect policy own the retry loop. Returning
            # False here would make the daemon report a plain connect failure
            # while the listener quietly retried in the background.
            raise
        except ImportError:
            logger.error(f"[{self.platform_id}] 请安装 aiohttp")
            return False
        except Exception as e:
            logger.error(f"[{self.platform_id}] 连接异常: {e}", exc_info=True)
            return False

    async def _handle_onebot_message(self, data: Dict):
        """处理 OneBot 消息"""
        try:
            post_type = data.get("post_type", "")
            if post_type == "message":
                await self._handle_chat_message(data)
            elif post_type == "notice":
                await self._handle_notice(data)
            elif post_type == "request":
                logger.debug(f"[{self.platform_id}] 请求: {data.get('request_type')}")
        except Exception as e:
            logger.error(f"[{self.platform_id}] 消息处理异常: {e}")

    async def _dispatch_event(self, data: Dict):
        """将 OneBot 事件交给后台任务处理（不阻塞 WS 接收循环）

        同一会话内的消息顺序由 _process_locks（按会话加锁）保证；
        不同会话可并发处理。任务异常已在此兜底，避免“从未被检索的异常”。

        群聊原始消息先持久化，之后的触发预过滤只控制是否进入 AI 回复管线。
        事件任务数超限时仍可能跳过 AI 回复，但不会跳过原始历史归档。
        """
        await self._archive_group_event(data)
        if not self._should_dispatch(data):
            return

        if data.get("post_type") == "message" and data.get("message_type") == "group":
            self._enqueue_group_event(data)
            return

        async def _run():
            try:
                await self._handle_onebot_message(data)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[{self.platform_id}] 事件后台处理异常: {e}", exc_info=True)

        task = asyncio.create_task(_run())
        self._event_tasks.add(task)
        task.add_done_callback(self._event_tasks.discard)

    def _enqueue_group_event(self, data: Dict) -> None:
        """Queue group triggers behind one bounded worker per group."""
        group_id = str(data.get("group_id", "") or "")
        if not group_id:
            logger.warning("[%s] 群消息缺少 group_id，跳过 AI 处理", self.platform_id)
            return

        queue = self._group_event_queues.get(group_id)
        if queue is None:
            if len(self._event_tasks) >= self._max_event_tasks():
                logger.warning(
                    "[%s] 事件任务积压(%s)，群 %s 触发消息已归档但跳过 AI 处理",
                    self.platform_id, len(self._event_tasks), group_id,
                )
                return
            queue = asyncio.Queue(maxsize=self._group_worker_queue_size())
            self._group_event_queues[group_id] = queue
            worker = asyncio.create_task(
                self._run_group_event_worker(group_id, queue),
                name=f"onebot_group_events_{group_id}",
            )
            self._group_event_workers[group_id] = worker
            self._event_tasks.add(worker)
            worker.add_done_callback(self._event_tasks.discard)

        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            logger.warning(
                "[%s] 群 %s 触发队列已满(size=%s)，消息 %s 已归档但跳过 AI 处理",
                self.platform_id, group_id, queue.qsize(), data.get("message_id"),
            )

    async def _run_group_event_worker(self, group_id: str, queue: asyncio.Queue) -> None:
        """Debounce a short burst, then coalesce only consecutive messages by sender."""
        idle_timeout = max(5.0, self._group_burst_window() * 4)
        try:
            while True:
                try:
                    first = await asyncio.wait_for(queue.get(), timeout=idle_timeout)
                except asyncio.TimeoutError:
                    return

                batch = [first]
                deadline = asyncio.get_running_loop().time() + self._group_burst_window()
                while len(batch) < self._group_batch_max():
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        batch.append(await asyncio.wait_for(queue.get(), timeout=remaining))
                    except asyncio.TimeoutError:
                        break

                event_batches = (
                    self._coalesce_group_events(batch)
                    if self._group_batching_enabled()
                    else [[event] for event in batch]
                )
                for events in event_batches:
                    try:
                        event = events[0] if len(events) == 1 else self._merge_group_events(events)
                        await self._handle_onebot_message(event)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("[%s] 群 %s 批量消息处理失败", self.platform_id, group_id)
        finally:
            if self._group_event_workers.get(group_id) is asyncio.current_task():
                self._group_event_workers.pop(group_id, None)
                self._group_event_queues.pop(group_id, None)

    @staticmethod
    def _coalesce_group_events(events: list[Dict]) -> list[list[Dict]]:
        """Coalesce only adjacent plain text/@ events from the same sender."""
        batches: list[list[Dict]] = []
        for event in events:
            sender = event.get("sender") or {}
            sender_id = str(sender.get("user_id", "") or "")
            message = event.get("message")
            segments = message if isinstance(message, list) else []
            text = "".join(
                str((segment.get("data") or {}).get("text", ""))
                for segment in segments
                if isinstance(segment, dict) and segment.get("type") == "text"
            )
            safe = bool(sender_id) and bool(segments) and all(
                isinstance(segment, dict) and segment.get("type") in {"text", "at"}
                for segment in segments
            ) and not text.lstrip().startswith("/")
            if (
                safe and batches and len(batches[-1]) < 15
                and str((batches[-1][-1].get("sender") or {}).get("user_id", "")) == sender_id
                and OneBotPlatform._is_coalescible_group_event(batches[-1][-1])
            ):
                batches[-1].append(event)
            else:
                batches.append([event])
        return batches

    @staticmethod
    def _is_coalescible_group_event(event: Dict) -> bool:
        sender = event.get("sender") or {}
        segments = event.get("message")
        if not sender.get("user_id") or not isinstance(segments, list) or not segments:
            return False
        if not all(
            isinstance(segment, dict) and segment.get("type") in {"text", "at"}
            for segment in segments
        ):
            return False
        text = "".join(
            str((segment.get("data") or {}).get("text", ""))
            for segment in segments if segment.get("type") == "text"
        )
        return not text.lstrip().startswith("/")

    @staticmethod
    def _merge_group_events(events: list[Dict]) -> Dict:
        merged = dict(events[-1])
        messages = []
        at_segments = []
        seen_at = set()
        for event in events:
            segments = event.get("message") or []
            text = "".join(
                str((segment.get("data") or {}).get("text", ""))
                for segment in segments if segment.get("type") == "text"
            ).strip()
            if text:
                messages.append(text)
            for segment in segments:
                if segment.get("type") == "at":
                    target = str((segment.get("data") or {}).get("qq", ""))
                    if target not in seen_at:
                        seen_at.add(target)
                        at_segments.append(segment)

        combined = [{"type": "text", "data": {"text": f"[短时间连续消息 {len(events)} 条]\n" + "\n".join(messages)}}]
        merged["message"] = [*at_segments, *combined]
        merged["raw_message"] = merged["message"]
        merged["batch_message_ids"] = [str(event.get("message_id", "")) for event in events if event.get("message_id")]
        merged["batch_count"] = len(events)
        return merged

    @staticmethod
    def _group_burst_window() -> float:
        try:
            from config.config_utils import get_qq_config

            if not get_qq_config("qq", "message_batching", "enabled", default=True):
                return 0.0
            return max(0.0, float(get_qq_config("qq", "message_batching", "burst_window_seconds", default=0.6)))
        except Exception:
            return 0.6

    @staticmethod
    def _group_worker_queue_size() -> int:
        try:
            from config.config_utils import get_qq_config

            return max(1, int(get_qq_config("qq", "message_batching", "queue_size", default=60)))
        except Exception:
            return 60

    async def _archive_group_event(self, data: Dict) -> bool:
        """Persist every allowed group message before reply-trigger filtering."""
        if data.get("post_type") != "message" or data.get("message_type") != "group":
            return True

        sender = data.get("sender") or {}
        group_id = str(data.get("group_id", "") or "")
        sender_id = str(sender.get("user_id", "") or "")
        if not group_id or not sender_id:
            return False
        self_id = str(data.get("self_id") or self.config.get("bot_qq") or "")
        if self_id and sender_id == self_id:
            return True

        try:
            if not self._is_group_allowed(group_id) or not self._is_user_allowed(sender_id):
                return True
        except Exception as exc:
            logger.warning(
                "[%s] 无法确认群消息归档权限: %s", self.platform_id, exc,
            )
            return False

        raw_message = data.get("message", data.get("raw_message", ""))
        segments = raw_message if isinstance(raw_message, list) else []
        text_parts = []
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            segment_type = str(segment.get("type", ""))
            segment_data = segment.get("data") or {}
            if segment_type == "text":
                text_parts.append(str(segment_data.get("text", "")))
            elif segment_type == "at":
                text_parts.append(f"@{segment_data.get('name') or segment_data.get('qq', '')}")
            elif segment_type in {"image", "video", "record", "file", "face", "reply"}:
                text_parts.append(f"[{segment_type}]")
        text = "".join(text_parts) if segments else str(raw_message or "")

        source_time = data.get("time")
        try:
            event_epoch = float(source_time)
            event_timestamp = datetime.fromtimestamp(event_epoch, UTC).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            event_epoch = time.time()
            event_timestamp = datetime.fromtimestamp(event_epoch, UTC).isoformat()

        try:
            from core.unified_message_store import get_unified_message_store

            store = get_unified_message_store()
            record_id = None
            for attempt in range(3):
                record_id = await store.record_message(
                    platform_id=self.platform_id,
                    user_id=sender_id,
                    sender_id=sender_id,
                    sender_name=str(sender.get("card") or sender.get("nickname") or sender_id),
                    content={
                        "text": text,
                        "segments": segments,
                        "message_type": "group",
                        "timestamp_epoch": event_epoch,
                        "message_id": str(data.get("message_id", "") or ""),
                    },
                    direction="in",
                    message_id=str(data.get("message_id", "") or ""),
                    reply_to_message_id=next((
                        str((segment.get("data") or {}).get("id", ""))
                        for segment in segments if segment.get("type") == "reply"
                    ), None),
                    group_id=group_id,
                    timestamp=event_timestamp,
                )
                if record_id is not None:
                    break
                if attempt < 2:
                    await asyncio.sleep(0.05 * (2 ** attempt))
            if record_id is None:
                logger.error(
                    "[%s] 群消息归档重试后仍失败 group=%s message=%s",
                    self.platform_id, group_id, data.get("message_id"),
                )
                return False
            return True
        except Exception:
            logger.exception(
                "[%s] 群消息原始历史写入失败 group=%s message=%s",
                self.platform_id, group_id, data.get("message_id"),
            )
            return False

    async def _recover_recent_group_history(self, completed_groups: Optional[set[str]] = None) -> bool:
        """Best-effort replay of recent QQ history after each successful reconnect."""
        if completed_groups is None:
            completed_groups = set()
        try:
            groups = await self.get_group_list()
            if not groups:
                logger.warning(
                    "[%s] 重连后未取得群列表，跳过本轮历史回填（将由重试任务再次尝试）",
                    self.platform_id,
                )
                return False
        except Exception as exc:
            logger.warning("[%s] 重连群历史回填失败（在线消息归档仍继续）: %s", self.platform_id, exc)
            return False

        failed_groups = []
        for group in groups:
            group_id = str(group.get("group_id", "") if isinstance(group, dict) else group)
            if not group_id or group_id in completed_groups:
                continue
            try:
                if not self._is_group_allowed(group_id):
                    continue
                if await self._recover_group_history(group_id):
                    completed_groups.add(group_id)
                    continue
            except Exception as exc:
                logger.warning("[%s] 群 %s 历史回填异常: %s", self.platform_id, group_id, exc)
            failed_groups.append(group_id)
        if failed_groups:
            logger.warning(
                "[%s] 本轮群历史回填未完成，待重试群: %s",
                self.platform_id, ", ".join(failed_groups),
            )
        return not failed_groups

    async def _recover_group_history(self, group_id: str) -> bool:
        """Recover one group; an unavailable history must not count as success."""
        from core.unified_message_store import get_unified_message_store

        store = get_unified_message_store()
        previous = await store.query_messages(
            platform_id=self.platform_id, group_id=group_id, direction="in", limit=1,
        )
        previous_time = 0.0
        if previous:
            raw = previous[0].get("raw_content") or {}
            try:
                previous_time = float(raw.get("timestamp_epoch", 0) or 0)
            except (TypeError, ValueError):
                pass
            if not previous_time:
                try:
                    previous_time = datetime.fromisoformat(previous[0]["timestamp"]).timestamp()
                except (KeyError, TypeError, ValueError, OverflowError, OSError):
                    pass

        result = await self.get_group_msg_history(int(group_id), message_seq=0, count=100)
        history = result.get("messages", result.get("message")) if isinstance(result, dict) else result
        if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
            return False

        def _event_time(item: dict) -> float:
            try:
                return float(item.get("time", 0) or 0)
            except (TypeError, ValueError, OverflowError):
                return 0.0

        history.sort(key=_event_time)
        if history and previous_time:
            oldest_time = _event_time(history[0])
            if oldest_time > previous_time + 2:
                logger.warning(
                    "[%s] 群 %s 重连历史可能有缺口: 本地最后时间 %.0f, NapCat 最早可见时间 %.0f",
                    self.platform_id, group_id, previous_time, oldest_time,
                )

        archive_ok = True
        for message in history:
            replay = dict(message)
            replay.update({
                "post_type": "message", "message_type": "group",
                "group_id": group_id, "self_id": self._bot_qq,
            })
            if not await self._archive_group_event(replay):
                archive_ok = False
        logger.info(
            "[%s] 群 %s 重连后检查最近 %s 条可见历史，归档%s",
            self.platform_id, group_id, len(history), "完成" if archive_ok else "未完成",
        )
        return archive_ok

    async def _stop_group_history_recovery(self) -> None:
        task = self._history_recovery_task
        self._history_recovery_task = None
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _recover_recent_group_history_with_retry(self) -> None:
        """Wait for NapCat's API to become ready, then retry history recovery.

        NapCat can accept the WebSocket connection before its group list/history
        APIs are ready. A single immediate request therefore loses the recovery
        opportunity even though the bot is already online.
        """
        completed_groups: set[str] = set()
        for attempt, delay in enumerate((2.0, 5.0, 12.0), start=1):
            try:
                await asyncio.sleep(delay)
                if self._shutting_down:
                    return
                recovered = await self._recover_recent_group_history(completed_groups)
                if recovered:
                    logger.info(
                        "[%s] 重连历史回填任务完成（第 %s 次尝试）",
                        self.platform_id,
                        attempt,
                    )
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[%s] 重连历史回填第 %s 次尝试失败: %s",
                    self.platform_id,
                    attempt,
                    exc,
                )
        logger.warning(
            "[%s] 重连历史回填在 %s 次尝试后仍未完成；后续在线消息仍会继续归档",
            self.platform_id,
            3,
        )

    def _should_dispatch(self, data: Dict) -> bool:
        """群聊回复预过滤：不触发弥娅回复的群消息不进入 AI 管线。

        保留条件（任一满足）：
        - 非群聊事件（私聊/通知/请求）
        - @了机器人 / 机器人QQ未知（保守放行）
        - 超级管理员发送
        - 包含自动回复关键词（弥娅/亲爱的等，与决策层一致）
        - 包含引用回复段（需查询引用内容才能判断是否回复弥娅）
        - 包含媒体段（图片/文件/语音，需要进一步解析）
        - 非“仅关键词触发”模式下，用户仍在与弥娅活跃对话

        注意：斜杠命令本身不构成群聊触发条件 —— 群聊中必须@或带触发关键词
        才能执行命令（与决策层群聊命令守卫一致）。
        """
        try:
            if data.get("post_type") != "message":
                return True
            if data.get("message_type", "private") != "group":
                return True

            message = data.get("message", data.get("raw_message", ""))
            bot_qq = str(self.config.get("bot_qq") or data.get("self_id", "") or "")
            if self._is_at_bot(message, bot_qq) if bot_qq else True:
                return True

            sender = data.get("sender", {})
            user_id = str(sender.get("user_id", ""))

            # 超管豁免
            try:
                from core.unified_permission import get_permission_engine

                if get_permission_engine().is_superadmin(user_id, platform=self.platform_id):
                    return True
            except Exception:
                pass

            # 解析文本内容与特殊消息段
            content = ""
            has_media = False
            has_reply = False
            if isinstance(message, list):
                for seg in message:
                    seg_type = (seg or {}).get("type", "")
                    if seg_type == "text":
                        content += (seg.get("data") or {}).get("text", "")
                    elif seg_type in ("image", "video", "record", "file"):
                        has_media = True
                    elif seg_type == "reply":
                        has_reply = True
            else:
                content = str(message)
                if any(tag in content for tag in ("[CQ:image", "[CQ:video", "[CQ:record", "[CQ:file", "[CQ:reply")):
                    has_media = True

            if has_media or has_reply:
                return True

            # 触发关键词（与决策层群聊关键词检测一致）
            try:
                from core.text_loader import get_chatbot_keywords

                content_lower = content.lower()
                if any(kw.lower() in content_lower for kw in get_chatbot_keywords()):
                    return True
            except Exception:
                pass

            # 活跃对话（仅非“仅关键词触发”模式）
            try:
                from config.config_utils import get_qq_config

                keyword_only = bool(
                    get_qq_config("qq", "features", "passive_chat_keyword_only", default=True)
                )
                if not keyword_only:
                    from memory.diteng_listener import get_diting

                    if get_diting().is_user_active_with_bot(str(data.get("group_id", "")), user_id):
                        return True
            except Exception:
                return True  # 谛听状态不可用时保守放行

            logger.debug(f"[{self.platform_id}] 群消息不触发回复，原始消息已归档: {content[:40]}")
            return False
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 触发预过滤异常，保守放行: {e}")
            return True

    @staticmethod
    def _max_event_tasks() -> int:
        """事件后台任务数上限（从 qq_config 读取）"""
        try:
            from config.config_utils import get_qq_config

            return int(get_qq_config("qq", "performance", "max_event_tasks", default=100) or 100)
        except Exception:
            return 100

    def _notify_scheduler_online(self, user_id: str):
        """通知调度器用户上线（条件触发支持）"""
        try:
            from hub.scheduler import get_global_scheduler

            s = get_global_scheduler()
            if s and s._running:
                s.notify_user_online(user_id)
                logger.debug(f"[{self.platform_id}] 调度器已通知: 用户 {user_id} 在线")
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 通知调度器失败: {e}")

    async def _handle_notice(self, data: Dict):
        """处理通知事件（拍一拍等）"""
        notice_type = data.get("notice_type", "")
        if notice_type == "notify":
            sub_type = data.get("sub_type", "")
            if sub_type == "poke":
                target_id = str(data.get("target_id", ""))
                user_id = str(data.get("user_id", ""))
                self_id = str(data.get("self_id", ""))
                group_id = str(data.get("group_id", "")) if data.get("group_id") else ""

                bot_qq = self.config.get("bot_qq", "") or self_id
                is_bot_poked = str(target_id) == str(bot_qq) or str(target_id) == str(self_id)

                logger.info(f"[{self.platform_id}] 拍一拍: target={target_id}, bot_qq={bot_qq}, is_bot={is_bot_poked}")

                if is_bot_poked:
                    # 拍一拍冷却 (15s)
                    now = asyncio.get_event_loop().time()
                    last = self._poke_cooldown.get(user_id, 0)
                    if now - last < 15:
                        logger.debug(f"[{self.platform_id}] 拍一拍冷却: {user_id}")
                        return
                    self._poke_cooldown[user_id] = now

                    # 第一层：瞬间回复固定文字 + 随机表情包
                    from core.config_loader import load_text_config

                    poke_text = load_text_config().get("poke_responses", {}).get("local_emoji", "")
                    await self._send_onebot_poke_reply(user_id, group_id, poke_text)

                    # 第二层：异步走 AI 生成情感回复
                    content = f"[拍一拍] 用户 {user_id} 拍了拍你"
                    ai_response = await self.route_to_decision_hub(
                        content=content,
                        user_id=user_id,
                        user_name=user_id,
                        message_type="private" if not group_id else "group",
                        group_id=group_id,
                    )
                    if ai_response and self._ws and self._connected:
                        action = "send_group_msg" if group_id else "send_private_msg"
                        target = "group_id" if group_id else "user_id"
                        target_val = int(group_id) if group_id else int(user_id)
                        await self._ws.send_str(
                            json.dumps(
                                {
                                    "action": action,
                                    "params": {
                                        target: target_val,
                                        "message": [
                                            {
                                                "type": "text",
                                                "data": {"text": ai_response},
                                            }
                                        ],
                                    },
                                }
                            )
                        )
            else:
                logger.info(f"[{self.platform_id}] notify: {sub_type}")
                # input_status = 对方正在输入 → 通知调度器用户在线
                if sub_type == "input_status":
                    user_id = str(data.get("user_id", ""))
                    if user_id:
                        self._notify_scheduler_online(user_id)
        elif notice_type in ("group_increase", "group_decrease"):
            logger.info(f"[{self.platform_id}] 群变动: {notice_type}")
        elif notice_type == "group_upload":
            await self._handle_group_upload(data)
        else:
            logger.info(f"[{self.platform_id}] 通知: {notice_type}")

    async def _handle_group_upload(self, data: Dict):
        """处理群文件上传通知，缓存文件信息并自动下载到本地"""
        try:
            group_id = int(data.get("group_id", 0))
            user_id = str(data.get("user_id", ""))
            file_info = data.get("file", {})
            file_name = file_info.get("name", "")
            file_size = file_info.get("size", 0)
            file_id = file_info.get("id", "")
            busid = file_info.get("busid", 0)

            if not group_id or not file_name:
                return

            entry = {
                "user_id": user_id,
                "file_name": file_name,
                "file_size": file_size,
                "file_id": file_id,
                "busid": busid,
                "timestamp": time.time(),
                "local_path": "",  # 下载后填充
            }

            # 尝试自动下载文件到 Miya 内部目录
            try:
                url = await self.get_group_file_url(group_id, file_id)
                if url:
                    download_dir = Path(__file__).resolve().parent.parent.parent / "data" / "downloads"
                    download_dir.mkdir(parents=True, exist_ok=True)
                    local_path = str(download_dir / file_name)
                    success = await self.download_group_file(url, local_path)
                    if success and Path(local_path).exists():
                        entry["local_path"] = local_path
                        logger.info(f"[{self.platform_id}] 群文件已自动下载: {file_name} → {local_path}")
            except Exception as e:
                logger.debug(f"[{self.platform_id}] 自动下载群文件失败: {e}")

            if group_id not in self._recent_uploads:
                self._recent_uploads[group_id] = []
            self._recent_uploads[group_id].append(entry)

            # 只保留最近 30 分钟内的上传
            cutoff = time.time() - 1800
            self._recent_uploads[group_id] = [e for e in self._recent_uploads[group_id] if e["timestamp"] > cutoff]

            logger.info(f"[{self.platform_id}] 群文件上传缓存: group={group_id}, user={user_id}, file={file_name}")
        except Exception as e:
            logger.warning(f"[{self.platform_id}] 处理群文件上传失败: {e}")

    def _get_recent_uploads(self, group_id: int, user_id: str = "") -> list:
        """获取最近的群文件上传记录"""
        uploads = self._recent_uploads.get(group_id, [])
        if user_id:
            uploads = [u for u in uploads if u["user_id"] == user_id]
        # 只返回最近 5 分钟内的
        cutoff = time.time() - 300
        return [u for u in uploads if u["timestamp"] > cutoff]

    async def _send_onebot_poke_reply(self, user_id: str, group_id: str, text: str):
        """拍一拍回复：文字 + data/emoji 随机图"""
        import random

        is_group = bool(group_id)
        action = "send_group_msg" if is_group else "send_private_msg"
        target = "group_id" if is_group else "user_id"
        target_val = int(group_id) if is_group else int(user_id)

        logger.info(f"[{self.platform_id}] 发送拍一拍回复: {text[:30]}...")
        await self._ws.send_str(
            json.dumps(
                {
                    "action": action,
                    "params": {
                        target: target_val,
                        "message": [{"type": "text", "data": {"text": text}}],
                    },
                }
            )
        )
        try:
            # NapCat may run in a Linux container while Miya runs on Windows.
            emoji_dir = Path(__file__).resolve().parents[2] / "data" / "emoji"
            allowed_extensions = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
            images = [
                path
                for path in emoji_dir.rglob("*")
                if path.is_file() and path.suffix.lower() in allowed_extensions
            ] if emoji_dir.is_dir() else []
            if images:
                image_path = str(random.choice(images))
                file_ref = await self._get_onebot_image_ref(image_path)
                if not file_ref:
                    return
                logger.info(f"[{self.platform_id}] 发送随机表情: {image_path[-30:]}")
                await self._ws.send_str(
                    json.dumps(
                        {
                            "action": action,
                            "params": {
                                target: target_val,
                                "message": [{"type": "image", "data": {"file": file_ref}}],
                            },
                        }
                    )
                )
        except Exception as e:
            logger.warning(f"[{self.platform_id}] emoji发送失败: {e}")

    # 发送类（非幂等）动作：echo 超时时消息可能已经送达，禁止 HTTP 重发回退
    _SEND_ACTIONS = {
        "send_private_msg",
        "send_group_msg",
        "send_like",
        "group_poke",
        "friend_poke",
        "set_msg_emoji_like",
        "upload_group_file",
        "upload_private_file",
        "delete_msg",
        "set_group_ban",
    }

    async def _call_onebot_api(
        self, action: str, params: Dict, timeout: float = 3.0, *, detailed: bool = False
    ) -> Optional[Dict]:
        """调用 OneBot API — 优先 WebSocket echo；查询类动作失败才回退 HTTP。

        发送类动作（消息/文件/点赞/拍一拍）非幂等：echo 超时并不意味着发送失败
        （NapCat 上传图片/文件后才应答，耗时常超过 3 秒），此时通过 HTTP 重发
        会造成群聊/私聊收到重复消息。因此发送类动作：
        - 使用至少 15s 的 echo 超时；媒体上传可显式延长到 120s
        - 永不回退 HTTP 重发
        - 超时时返回 {"echo_timeout": True} 标记，视为"结果未知但已处理"

        detailed=True 的查询会保留失败响应；已收到明确失败时不再通过 HTTP
        重发，只有连接异常或超时才回退，供历史回填区分空列表和请求失败。
        """
        if not self._ws or not self._connected:
            if detailed:
                return {"_miya_status": "error", "error": "WebSocket 未连接"}
            return None

        is_send = action in self._SEND_ACTIONS
        # 调用方可为媒体上传显式提供更长窗口（例如 120s）；普通文字发送
        # 仍使用 15s，避免异常连接长期占用任务。
        effective_timeout = max(15.0, float(timeout)) if is_send else timeout
        echo = f"miya_{action}_{id(params)}"
        future: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending_echoes[echo] = future
        transport_error = "OneBot 查询失败"
        try:
            await self._ws.send_str(
                json.dumps(
                    {
                        "action": action,
                        "params": params,
                        "echo": echo,
                    }
                )
            )
            result = await asyncio.wait_for(future, timeout=effective_timeout)
            if result and result.get("status") == "ok":
                return result.get("data")
            if is_send or detailed:
                # NapCat 明确返回失败状态 → 不重试，避免重复发送
                if detailed:
                    return {"_miya_status": "failed", "response": result or {}}
                return None
        except asyncio.TimeoutError:
            transport_error = f"WebSocket echo 超时({effective_timeout:.0f}s)"
            if is_send:
                if detailed:
                    return {"_miya_status": "timeout"}
                logger.warning(
                    f"[{self.platform_id}] {action} echo 超时({effective_timeout:.0f}s)："
                    f"消息可能已送达，跳过 HTTP 重发以避免重复发送"
                )
                return {"status": "ok", "data": {"echo_timeout": True}}
        except Exception as e:
            transport_error = str(e)
            if is_send:
                if detailed:
                    return {"_miya_status": "error", "error": str(e)}
                logger.warning(f"[{self.platform_id}] {action} WS 发送异常，跳过 HTTP 重发: {e}")
                return None
        finally:
            self._pending_echoes.pop(echo, None)

        # 查询类动作：WS 失败时回退 HTTP API (NapCat 默认 port 3000)
        try:
            import aiohttp

            http_url = f"http://127.0.0.1:3000/{action}"
            async with (
                aiohttp.ClientSession() as session,
                session.post(http_url, json=params, timeout=aiohttp.ClientTimeout(total=3)) as resp,
            ):
                if resp.status == 200:
                    data = await resp.json()
                    if data.get("status") == "ok":
                        return data.get("data")
                    if detailed:
                        return {"_miya_status": "failed", "response": data}
                transport_error = f"HTTP 状态码 {resp.status}"
        except Exception as exc:
            transport_error = f"{transport_error}; HTTP: {exc}"
        if detailed:
            return {"_miya_status": "error", "error": transport_error}
        return None

    async def _handle_chat_message(self, data: Dict):
        """处理聊天消息 (v2 — 完整功能迁移自 qq_main.py)"""
        import re as _re

        msg_type = data.get("message_type", "private")
        sender = data.get("sender", {})
        raw_message = data.get("raw_message", data.get("message", ""))

        # === 1. 基础信息 ===
        user_id = str(sender.get("user_id", ""))
        sender_card = sender.get("card", "")
        sender_nickname = sender.get("nickname", "")
        user_name = sender_card or sender_nickname or user_id
        group_id_str = str(data.get("group_id", ""))
        bot_qq = str(self.config.get("bot_qq") or data.get("self_id", "") or "")

        # === 2. 自身消息过滤 ===
        if user_id and bot_qq and str(user_id) == str(bot_qq):
            return

        # === 2.5. 决策中心引用登记（一次性） ===
        if not self._hub_refs_set:
            self._ensure_decision_hub_refs()

        # === 3. 群聊 / 用户黑白名单 ===
        if group_id_str and not self._is_group_allowed(group_id_str):
            return
        if not self._is_user_allowed(user_id):
            return

        # === 4. 发送者角色 ===
        sender_role = sender.get("role", "member")
        sender.get("title", "")

        # === 5. @检测 + at列表 ===
        # 优先使用结构化 message 数组（现代 OneBot 的 raw_message 不含 CQ 码）
        message_array = data.get("message", raw_message)
        is_at_bot = self._is_at_bot(message_array, bot_qq) if bot_qq else True
        at_list = self._extract_at_list(message_array)

        # === 6. 消息段解析（text / reply / image / file / face） ===
        reply_id = ""
        image_segments = []
        voice_segments = []
        file_segments = []
        face_only = False
        content = ""

        if isinstance(raw_message, list):
            face_seg_count = 0
            for p in raw_message:
                seg_type = p.get("type", "")
                seg_data = p.get("data", {})
                if seg_type == "text":
                    content += seg_data.get("text", "")
                elif seg_type == "reply":
                    reply_id = str(seg_data.get("id", ""))
                elif seg_type == "image":
                    image_segments.append(p)
                elif seg_type == "file":
                    file_segments.append(
                        {
                            "file_id": seg_data.get("id", seg_data.get("file", "")),
                            "name": seg_data.get("name", ""),
                            "size": seg_data.get("size", 0),
                            "file_type": seg_data.get("type", ""),
                        }
                    )
                elif seg_type == "face":
                    face_seg_count += 1
                elif seg_type == "video":
                    image_segments.append(p)  # 视频同图片处理
                elif seg_type == "record":
                    voice_segments.append(p)
            # 是否纯表情消息
            non_face = [p for p in raw_message if p.get("type") != "face"]
            face_only = face_seg_count > 0 and not non_face
        else:
            content = str(raw_message)
            reply_match = _re.search(r"\[CQ:reply,id=(\d+)\]", content)
            if reply_match:
                reply_id = reply_match.group(1)
            # 从 CQ 字符串提取图片
            if "[CQ:image" in content:
                cq_images = _re.findall(r"\[CQ:image,file=([^,\]]+)", content)
                for fid in cq_images:
                    image_segments.append({"type": "image", "data": {"file": fid}})
            content = _re.sub(r"\[CQ:[^\]]+\]", "", content).strip()

        content = content.strip()

        # === 7. 超级管理员检测 ===
        is_owner = False
        try:
            from core.unified_permission import get_permission_engine

            is_owner = get_permission_engine().is_superadmin(user_id, platform=self.platform_id)
        except Exception:
            pass

        # === 8. 自动保存所有图片（在任何拦截之前） ===
        has_direct_images = bool(image_segments)
        if has_direct_images:
            asyncio.ensure_future(self._auto_save_images(image_segments, user_id))
            # 字符串格式的 CQ 图片也保存（可能在过滤前漏掉）
        if isinstance(raw_message, str) and "[CQ:image" in raw_message:
            asyncio.ensure_future(self._auto_save_string_images(raw_message, user_id))

        # === 9. 图片 / 表情预过滤 ===
        # 群聊中的直接图片只有在 @、关键词、超管或活跃会话触发时才进入
        # 视觉模型；私聊直接图片不自动分析；引用消息由后面的引用处理分支
        # 单独分析。
        direct_image_analysis_allowed = True
        if has_direct_images:
            direct_image_analysis_allowed = self._direct_image_analysis_allowed(
                content,
                message_type=msg_type,
                is_at_bot=is_at_bot,
                is_owner=is_owner,
                user_id=user_id,
                group_id=group_id_str,
            )
        if (
            msg_type == "group"
            and has_direct_images
            and not reply_id
            and not direct_image_analysis_allowed
            and not file_segments
            and not voice_segments
        ):
            logger.debug(f"[{self.platform_id}] 预过滤未触发的群聊图片消息: group={group_id_str}")
            return
        if msg_type == "group" and not is_at_bot and not is_owner and face_only and not content:
            logger.debug(f"[{self.platform_id}] 预过滤纯表情群消息: group={group_id_str}")
            return

        # === 9. 直接图片 AI 视觉分析 ===
        extra = {
            "message_id": str(data.get("message_id", "") or ""),
            "batch_message_ids": data.get("batch_message_ids", []),
            "batch_count": int(data.get("batch_count", 1) or 1),
        }
        try:
            extra["timestamp"] = datetime.fromtimestamp(float(data.get("time")), UTC).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            pass
        extra["at_list"] = at_list
        if at_list and group_id_str and msg_type == "group":
            names = await self.resolve_at_names(int(group_id_str), at_list)
            if names:
                extra["at_names"] = names
        has_media = has_direct_images

        if has_direct_images and not reply_id and direct_image_analysis_allowed:
            # 直接发送的图片（非引用）→ 下载 + 视觉分析
            for seg in image_segments[:2]:
                img_data = seg.get("data", {})
                image_bytes = await self._download_reference_image(img_data)
                if not image_bytes:
                    continue
                asyncio.ensure_future(self._auto_save_image_bytes(image_bytes, user_id, img_data))
                try:
                    from core.image_vision_router import analyze_image_with_route

                    result = await analyze_image_with_route(image_bytes)
                    if result.get("success"):
                        extra["image_analysis"] = result
                        extra["has_image"] = True
                        extra["has_media"] = True
                        has_media = True
                        if not content:
                            content = f"[图片]"
                        # 视觉融合 — 注入感知上下文
                        if result.get("provider") != "local":
                            try:
                                from core.miya_multimodal_fusion import get_multimodal_fusion

                                fusion = get_multimodal_fusion()
                                fusion.process_qq_image(image_bytes, image_url="")
                            except Exception:
                                pass
                    break
                except Exception as e:
                    logger.debug(f"[{self.platform_id}] 直接图片分析失败: {e}")

        # === 语音消息处理: 下载 + AP听觉 + STT ===
        if voice_segments:
            for seg in voice_segments[:2]:
                try:
                    voice_bytes = await self._download_reference_image(seg.get("data", {}))
                    if voice_bytes:
                        from core.miya_multimodal_fusion import get_multimodal_fusion

                        fusion = get_multimodal_fusion()
                        info = fusion.process_qq_voice(voice_bytes)
                        if info.get("transcript"):
                            content = f"[语音: {info['transcript']}] " + content
                        elif info.get("has_voice"):
                            content = f"[语音 {info['duration_ms']:.0f}ms] " + content
                        break
                except Exception as e:
                    logger.debug(f"[{self.platform_id}] 语音处理失败: {e}")

        # === 10. 自动保存直接图片 ===
        if has_direct_images:
            asyncio.ensure_future(self._auto_save_images(image_segments, user_id))

        # === 11. 文件附件 ===
        if file_segments:
            extra["files"] = file_segments
            has_media = True

        # === 11b. 群文件上传引用检测 ===
        # QQ群文件没有本地路径，需要AI先用 group_file_downloader 下载再 analyze_file
        # 这里注入文件元信息为文本提示，让AI知道有文件需要下载分析
        # 图片/引用消息中的“看看/分析”不能被误判成群文件请求。
        # 只有确实没有任何图片、引用或文件段时，才关联最近群文件。
        if not file_segments and not image_segments and not reply_id and msg_type == "group" and group_id_str:
            file_keywords = ("文件", "文档", "分析", "看看", "附件", "pdf", "doc", "xls", "ppt", "txt")
            if any(kw in content.lower() for kw in file_keywords):
                recent = self._get_recent_uploads(int(group_id_str), user_id)
                if recent:
                    latest = recent[-1]
                    local = latest.get("local_path", "")
                    if local and Path(local).exists():
                        hint = (
                            f"\n[系统提示] 用户刚上传了文件 '{latest['file_name']}'，"
                            f"已自动下载到本地: {local}"
                            f"\n可直接使用 analyze_file 工具分析，file_path='{local}'"
                        )
                        content = content + hint
                    else:
                        hint = (
                            f"\n[系统提示] 用户 {user_id} 在 {latest['timestamp']:.0f} 秒前上传了群文件: "
                            f"'{latest['file_name']}' ({latest['file_size']} 字节)"
                            f"\n如需分析此文件，请使用 group_file_downloader 工具下载，"
                            f"参数: group_id={group_id_str}, file_name='{latest['file_name']}'"
                        )
                        content = content + hint
                    has_media = True
                    logger.info(f"[{self.platform_id}] 关联最近上传文件: {latest['file_name']} → 消息 '{content[:30]}'")
                else:
                    # 没有缓存的上传记录，提示用户先上传
                    content = content + (
                        f"\n[系统提示] 用户提到了'文件'，但未检测到最近的文件上传。"
                        f"请询问用户具体要分析哪个文件，或让用户先上传文件到群聊。"
                    )

        # === 纯图片消息拦截（无文字、非引用）→ 不触发对话 ===
        # 单独发送图片时不回复，只有"图片 + 文字"一起发送才回复
        if has_direct_images and not reply_id and not voice_segments and (not content or content == "[图片]"):
            logger.debug(f"[{self.platform_id}] 纯图片消息（无文字）不触发对话")
            return

        if not content and not has_media and not reply_id:
            return

        # === 12. 引用消息处理（文本 / 图片视觉分析） ===
        if reply_id:
            logger.info(f"[{self.platform_id}] 尝试获取引用: id={reply_id}")
            reply_data = await self._call_onebot_api("get_msg", {"message_id": int(reply_id)})
            if reply_data:
                logger.info(f"[{self.platform_id}] 引用获取成功: {str(reply_data)[:80]}")
                reply_data.get("sender", {}).get("nickname", "")
                reply_raw = reply_data.get("message", "")
                # 调试日志
                logger.debug(
                    f"[{self.platform_id}] reply_raw type={type(reply_raw).__name__}, "
                    f"len={len(reply_raw) if hasattr(reply_raw, '__len__') else 'N/A'}"
                )
                # reply_to_bot 检测
                reply_sender_id = str(reply_data.get("sender", {}).get("user_id", ""))
                extra["reply_to_bot"] = reply_sender_id == bot_qq
                reply_image_analysis_allowed = self._reply_image_analysis_allowed(
                    content,
                    message_type=msg_type,
                    is_at_bot=is_at_bot,
                    is_owner=is_owner,
                    user_id=user_id,
                    group_id=group_id_str,
                    reply_to_bot=extra["reply_to_bot"],
                )
                # 提取引用文本
                reply_content = ""
                reply_has_images = False
                if isinstance(reply_raw, list):
                    reply_content = "".join(
                        s.get("data", {}).get("text", "") for s in reply_raw if s.get("type") == "text"
                    )
                    # 同时提取引用消息中的文件信息
                    for s in reply_raw:
                        if s.get("type") == "file":
                            sd = s.get("data", {})
                            file_segments.append(
                                {
                                    "file_id": sd.get("id", sd.get("file", "")),
                                    "name": sd.get("name", ""),
                                    "size": sd.get("size", 0),
                                    "file_type": sd.get("type", ""),
                                    "source": "reply",
                                }
                            )
                        if s.get("type") in ("image", "video"):
                            reply_has_images = True
                else:
                    reply_content = _re.sub(r"\[CQ:[^\]]+\]", "", str(reply_raw)).strip()
                if reply_content:
                    extra["reply_to_id"] = reply_id
                    extra["reply_content"] = reply_content
                    content = f'[回复"{reply_content}"] {content}'
                if isinstance(reply_raw, list) and reply_has_images:
                    # 引用图片即使视觉模型失败，也仍然是已收到的媒体消息。
                    # 这样后续不会被“看看/分析”误判成群文件请求。
                    has_media = True
                    if not reply_image_analysis_allowed:
                        logger.debug(
                            f"[{self.platform_id}] 跳过未触发的群聊引用图片视觉分析: "
                            f"group={group_id_str}, reply_id={reply_id}"
                        )
                    else:
                        reply_image_segs = [s for s in reply_raw if s.get("type") in ("image", "video")]
                        analyzed = False
                        analysis_error = ""
                        for seg in reply_image_segs[:2]:
                            img_data = seg.get("data", {})
                            image_bytes = await self._download_reference_image(img_data)
                            if not image_bytes:
                                analysis_error = "OneBot get_image/图片 URL 下载失败"
                                continue
                            asyncio.ensure_future(self._auto_save_image_bytes(image_bytes, user_id, img_data))
                            try:
                                from core.image_vision_router import analyze_image_with_route

                                result = await analyze_image_with_route(image_bytes)
                                if result.get("success"):
                                    extra["image_analysis"] = result
                                    extra["has_image"] = True
                                    has_media = True
                                    desc = result.get("description") or "图片"
                                    content = f"[回复图片: {desc[:100]}] {content}"
                                    analyzed = True
                                    logger.info(f"[{self.platform_id}] 引用图片分析完成: {desc[:50]}...")
                                    break
                                analysis_error = str(
                                    result.get("error_message")
                                    or result.get("description")
                                    or "视觉模型未返回有效结果"
                                )
                            except Exception as e:
                                analysis_error = str(e)
                                logger.warning(f"[{self.platform_id}] 引用图片视觉分析失败: {e}")
                        if not analyzed:
                            if not reply_content:
                                content = f"[回复图片] {content}"
                            extra["image_analysis_error"] = analysis_error or "引用图片未能完成视觉分析"
                            logger.warning(
                                f"[{self.platform_id}] 引用图片未完成分析: {extra['image_analysis_error']}"
                            )
                elif "[CQ:image" in str(reply_raw):
                    # 字符串格式的引用图片 — 也尝试下载分析
                    has_media = True
                    if not reply_image_analysis_allowed:
                        logger.debug(
                            f"[{self.platform_id}] 跳过未触发的群聊引用图片(CQ)视觉分析: "
                            f"group={group_id_str}, reply_id={reply_id}"
                        )
                    else:
                        cq_files = _re.findall(r"\[CQ:image,file=([^,\]]+)", str(reply_raw))
                        analyzed_str = False
                        analysis_error = ""
                        for fid in cq_files[:2]:
                            image_bytes = await self._download_reference_image({"file": fid})
                            if not image_bytes:
                                analysis_error = "OneBot get_image/图片 URL 下载失败"
                                continue
                            asyncio.ensure_future(self._auto_save_image_bytes(image_bytes, user_id, {"file": fid}))
                            try:
                                from core.image_vision_router import analyze_image_with_route

                                result = await analyze_image_with_route(image_bytes)
                                if result.get("success"):
                                    extra["image_analysis"] = result
                                    extra["has_image"] = True
                                    has_media = True
                                    desc = result.get("description") or "图片"
                                    content = f"[回复图片: {desc[:100]}] {content}"
                                    analyzed_str = True
                                    logger.info(f"[{self.platform_id}] 引用图片(CQ)分析完成: {desc[:50]}...")
                                    break
                                analysis_error = str(
                                    result.get("error_message")
                                    or result.get("description")
                                    or "视觉模型未返回有效结果"
                                )
                            except Exception as e:
                                analysis_error = str(e)
                                logger.warning(f"[{self.platform_id}] 引用图片(CQ)视觉分析失败: {e}")
                        if not analyzed_str:
                            content = f"[回复图片] {content}"
                            extra["image_analysis_error"] = analysis_error or "引用图片未能完成视觉分析"
            else:
                logger.warning(f"[{self.platform_id}] 引用获取失败: id={reply_id}")

        if not content and not has_media:
            return

        # === 13. 群名解析 ===
        group_name = ""
        if group_id_str and msg_type == "group":
            group_name = await self._resolve_group_name(group_id_str)

        # === 13. 谛听 / 全局记忆 (decision_hub 已内置) ===

        if has_media:
            extra["has_media"] = True

        logger.debug(f"[{self.platform_id}] 收到消息: {content[:50]}, reply_id={reply_id}, is_at={is_at_bot}")

        # === 16. 路由到决策中心（按会话加锁，私聊与群聊可并发处理） ===
        conv_key = f"private_{user_id}" if msg_type == "private" else f"group_{group_id_str}"
        if conv_key not in self._process_locks:
            self._process_locks[conv_key] = asyncio.Lock()
        lock = self._process_locks[conv_key]

        if msg_type == "group":
            # 群聊走合并窗口：群锁忙时后续触发消息进入缓冲，
            # 当前处理完成后合并成一次请求，避免多人同时@时排队处理不过来
            await self._route_group_with_merge(
                lock=lock,
                data=data,
                content=content,
                user_id=user_id,
                user_name=user_name,
                group_id=group_id_str,
                group_name=group_name,
                sender_role=sender_role,
                is_at_bot=is_at_bot,
                extra=extra,
            )
        else:
            async with lock:
                response = await self.route_to_decision_hub(
                    content=content,
                    user_id=user_id,
                    user_name=user_name,
                    message_type=msg_type,
                    group_id=group_id_str,
                    group_name=group_name,
                    sender_role=sender_role,
                    is_at_bot=is_at_bot,
                    extra=extra,
                )

            if response:
                await self._send_onebot_reply(data, response)
            elif has_media and not is_at_bot:
                pass

    async def _route_group_with_merge(
        self,
        lock: asyncio.Lock,
        data: Dict,
        content: str,
        user_id: str,
        user_name: str,
        group_id: str,
        group_name: str,
        sender_role: str,
        is_at_bot: bool,
        extra: Dict,
    ) -> None:
        """群聊消息路由（合并窗口优化）。

        群锁空闲：直接处理并回复，随后冲刷合并缓冲。
        群锁忙：把消息放入缓冲，待当前处理完成后合并成一次请求处理，
        避免多人同时@时同群消息排长队导致"处理不过来"。
        """
        if self._group_batching_enabled() and lock.locked():
            pending = self._pending_group_messages.setdefault(group_id, [])
            max_messages = self._group_batch_max()
            if len(pending) >= max_messages:
                logger.warning(
                    f"[{self.platform_id}] 群 {group_id} 消息缓冲已满({max_messages})，等待处理: {content[:30]}"
                )
                await self._flush_group_pending(group_id, lock)
            else:
                pending.append(
                    {
                        "data": data,
                        "content": content,
                        "user_id": user_id,
                        "user_name": user_name,
                        "group_id": group_id,
                        "group_name": group_name,
                        "sender_role": sender_role,
                        "is_at_bot": is_at_bot,
                        "extra": extra,
                    }
                )
                logger.info(
                    f"[{self.platform_id}] 群 {group_id} 处理中，消息进入缓冲 ({len(pending)}): {content[:30]}"
                )
                return

        async with lock:
            response = await self.route_to_decision_hub(
                content=content,
                user_id=user_id,
                user_name=user_name,
                message_type="group",
                group_id=group_id,
                group_name=group_name,
                sender_role=sender_role,
                is_at_bot=is_at_bot,
                extra=extra,
            )
            if response:
                await self._send_onebot_reply(data, response)

        # 释放锁后再冲刷合并缓冲（asyncio.Lock 不可重入，必须在锁外调用）
        await self._flush_group_pending(group_id, lock)

    async def _flush_group_pending(self, group_id: str, lock: asyncio.Lock) -> None:
        """按原发送者逐条处理缓冲消息，最多连续处理 3 批。"""
        for _ in range(3):
            pending = self._pending_group_messages.pop(group_id, None)
            if not pending:
                return
            logger.info(f"[{self.platform_id}] 逐条处理群 {group_id} 的 {len(pending)} 条缓冲消息")
            for item in pending:
                async with lock:
                    response = await self.route_to_decision_hub(
                        content=item["content"],
                        user_id=item["user_id"],
                        user_name=item["user_name"],
                        message_type="group",
                        group_id=group_id,
                        group_name=item.get("group_name", ""),
                        sender_role=item.get("sender_role", "member"),
                        is_at_bot=item.get("is_at_bot", True),
                        extra=item.get("extra") or {},
                    )
                    if response:
                        await self._send_onebot_reply(item["data"], response)

    def _group_batching_enabled(self) -> bool:
        """群聊消息合并窗口开关（从 qq_config.yaml 读取）"""
        try:
            from config.config_utils import get_qq_config

            return bool(get_qq_config("qq", "message_batching", "enabled", default=True))
        except Exception:
            return True

    def _group_batch_max(self) -> int:
        """合并缓冲最大消息数（超过则丢弃新消息，防止无限积压）"""
        try:
            from config.config_utils import get_qq_config

            return int(get_qq_config("qq", "message_batching", "max_messages", default=15) or 15)
        except Exception:
            return 15

    async def _send_onebot_reply(self, original: Dict, text: str):
        """发送 OneBot 回复（根据 TTS 配置自动选择文字/语音）"""
        if not self._ws or not self._connected:
            return

        msg_type = original.get("message_type", "private")
        target_id = original.get("sender", {}).get("user_id") if msg_type == "private" else original.get("group_id")

        use_voice = self._tts_should_voice() and self._tts_platform_supports_voice()

        if (use_voice or self._tts_should_local()) and text.strip():
            logger.info(f"[{self.platform_id}] TTS 语音模式回复")
            audio_path, result = await self._tts_process(text, msg_type=msg_type, target_id=target_id)
            if result:
                return

        # 文字模式或 TTS 回退
        max_len = self._config_data.get("max_message_length", 200)
        for chunk in self._split_message(text, max_len):
            chunk = self.resolve_at_mentions(chunk)
            reply_data = {
                "action": "send_msg",
                "params": {
                    "message_type": msg_type,
                    "message": chunk,
                },
            }
            if msg_type == "private":
                reply_data["params"]["user_id"] = original.get("sender", {}).get("user_id")
            elif msg_type == "group":
                reply_data["params"]["group_id"] = original.get("group_id")
                reply_data["params"]["message"] = chunk
            try:
                await self._ws.send_str(json.dumps(reply_data))
                if len(chunk) < len(text):
                    await asyncio.sleep(0.3)
            except Exception as e:
                logger.error(f"[{self.platform_id}] 发送回复异常: {e}")
                break

    async def _tts_send_voice(self, audio_path: str, text: str, **kwargs) -> bool:
        """发送语音到 OneBot（record 结构化段 + file:// 本地路径，由 NapCat 自动上传）"""
        import os as _os

        if not self._ws or not self._connected:
            return False
        msg_type = kwargs.get("msg_type", "private")
        target_id = kwargs.get("target_id", "")

        file_uri = f"file:///{audio_path.replace(_os.sep, '/')}"
        reply_data = {
            "action": "send_msg",
            "params": {
                "message_type": msg_type,
                "message": [{"type": "record", "data": {"file": file_uri}}],
            },
        }
        if msg_type == "private":
            reply_data["params"]["user_id"] = target_id
        elif msg_type == "group":
            reply_data["params"]["group_id"] = target_id

        await self._ws.send_str(json.dumps(reply_data))
        logger.info(f"[{self.platform_id}] 语音消息已发送")
        return True

    # ============ OneBot API 辅助 ============

    async def send_group_message(self, group_id: int, message: str) -> bool:
        """发送群消息"""
        if not self._ws or not self._connected:
            return False
        try:
            segments = self.message_to_segments(message)
            await self._ws.send_str(
                json.dumps(
                    {
                        "action": "send_group_msg",
                        "params": {
                            "group_id": group_id,
                            "message": segments,
                        },
                    }
                )
            )
            logger.info(f"[{self.platform_id}] 群消息已发送到 {group_id}")
            return True
        except Exception as e:
            logger.error(f"[{self.platform_id}] 发送群消息失败: {e}")
            return False

    async def send_private_message(self, user_id: int, message: str) -> bool:
        """发送私聊消息"""
        if not self._ws or not self._connected:
            return False
        try:
            message = self.resolve_at_mentions(message)
            segments = self.message_to_segments(message)
            await self._ws.send_str(
                json.dumps(
                    {
                        "action": "send_private_msg",
                        "params": {
                            "user_id": user_id,
                            "message": segments,
                        },
                    }
                )
            )
            logger.info(f"[{self.platform_id}] 私聊消息已发送给 {user_id}")
            return True
        except Exception as e:
            logger.error(f"[{self.platform_id}] 发送私聊消息失败: {e}")
            return False

    async def send_like(self, user_id: int, times: int = 1) -> bool:
        """给用户点赞，并确认 OneBot 返回状态。"""
        result = await self._call_onebot_api("send_like", {"user_id": user_id, "times": times}, detailed=True)
        return not (isinstance(result, dict) and result.get("_miya_status"))

    async def send_poke(self, user_id: int, group_id: int = 0) -> bool:
        """拍一拍用户，并确认 OneBot 返回状态。"""
        if group_id:
            result = await self._call_onebot_api(
                "group_poke", {"group_id": group_id, "user_id": user_id}, detailed=True
            )
        else:
            result = await self._call_onebot_api("friend_poke", {"user_id": user_id}, detailed=True)
        return not (isinstance(result, dict) and result.get("_miya_status"))

    async def upload_image(self, file_path: str) -> Optional[str]:
        """返回可发送的图片 file 引用（file:// URI）。

        NapCat / 新版 OneBot 实现不支持 upload_image API（报
        "不支持的API upload_image"），故不再调用该 API，而是直接返回
        file:// 本地路径 URI，由 NapCat 在发送消息时自动上传。
        对标表情包系统与语音发送（_send_voice）的结构化消息段做法。
        """
        import os as _os

        if not _os.path.exists(file_path):
            logger.warning(f"[{self.platform_id}] 图片文件不存在: {file_path}")
            return None
        abs_path = _os.path.abspath(file_path).replace(_os.sep, "/")
        return f"file:///{abs_path}"

    def _get_onebot_image_transport(self) -> str:
        """Return image transport mode: ``file``, ``base64`` or default ``base64``.

        ``file`` is suitable when NapCat runs on the same host.  ``base64``
        works across Docker/host boundaries and is therefore the default.
        ``QQ_ONEBOT_IMAGE_TRANSPORT`` overrides the YAML setting at runtime.
        """
        configured = os.getenv("QQ_ONEBOT_IMAGE_TRANSPORT", "").strip().lower()
        if not configured:
            configured = str(self._config_data.get("image_transport", "base64")).strip().lower()
        return configured if configured in {"file", "base64"} else "base64"

    @staticmethod
    def _summarize_file_ref(file_ref: Any) -> str:
        """为日志压缩媒体引用，避免把完整 base64 编码刷到终端。"""
        if not file_ref:
            return "-"
        ref = str(file_ref)
        if ref.startswith("base64://"):
            encoded_length = len(ref) - len("base64://")
            approx_bytes = encoded_length * 3 // 4
            return f"base64://<约{approx_bytes / 1024:.1f}KB, 编码{encoded_length}字符>"
        if ref.startswith("file://"):
            return f"file://<本地路径:{os.path.basename(ref.rstrip('/'))}>"
        if len(ref) > 96:
            return f"{ref[:32]}...<{len(ref)}字符>"
        return ref

    async def _get_onebot_image_ref(self, file_path: str) -> Optional[str]:
        """Build the OneBot image ``file`` value for the selected transport."""
        if not os.path.exists(file_path):
            logger.warning(f"[{self.platform_id}] 图片文件不存在: {file_path}")
            return None

        if self._get_onebot_image_transport() == "file":
            return await self.upload_image(file_path)

        try:
            import base64

            with open(file_path, "rb") as image_file:
                return "base64://" + base64.b64encode(image_file.read()).decode("ascii")
        except OSError as exc:
            logger.warning(f"[{self.platform_id}] 图片读取失败: {file_path}: {exc}")
            return None

    def _get_onebot_file_transport(self) -> str:
        """Return file transport mode: ``file`` or ``base64`` (default)."""
        configured = os.getenv("QQ_ONEBOT_FILE_TRANSPORT", "").strip().lower()
        if not configured:
            configured = str(self._config_data.get("file_transport", "base64")).strip().lower()
        return configured if configured in {"file", "base64"} else "base64"

    async def _get_onebot_file_ref(self, file_path: str) -> Optional[str]:
        """Build the OneBot file segment reference for either deployment mode."""
        if not os.path.exists(file_path):
            logger.warning(f"[{self.platform_id}] 文件不存在: {file_path}")
            return None

        if self._get_onebot_file_transport() == "file":
            return await self.upload_file(file_path)

        try:
            import base64

            with open(file_path, "rb") as source:
                return "base64://" + base64.b64encode(source.read()).decode("ascii")
        except OSError as exc:
            logger.warning(f"[{self.platform_id}] 文件读取失败: {file_path}: {exc}")
            return None

    async def send_image(
        self,
        target: str = "",
        image_path: str = "",
        file_data: Optional[bytes] = None,
        file_name: str = "",
        caption: str = "",
        **kwargs,
    ) -> bool:
        """发送图片（统一接口，兼容 BasePlatform.send_image 签名）

        供 send_platform_file 等跨平台工具调用。内部通过 upload_image 拿到
        file:// 本地路径引用后，用结构化消息段发送，由 NapCat 自动上传。
        """
        import os as _os
        import tempfile

        msg_type = kwargs.get("message_type", "private")
        if msg_type not in ("private", "group"):
            msg_type = "private"

        tmp_path = None
        try:
            if file_data and not image_path:
                suffix = _os.path.splitext(file_name or "image.png")[1] or ".png"
                tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
                tmp_path = tmp.name
                tmp.write(file_data)
                tmp.close()
                image_path = tmp_path

            if not image_path or not _os.path.exists(image_path):
                logger.warning(f"[{self.platform_id}] 图片文件不存在: {image_path}")
                return False

            file_id = await self._get_onebot_image_ref(image_path)
            if not file_id:
                logger.warning(f"[{self.platform_id}] 图片上传失败: {image_path}")
                return False

            segments = []
            if caption:
                segments.append({"type": "text", "data": {"text": caption}})
            segments.append({"type": "image", "data": {"file": file_id}})

            try:
                target_id = int(target)
            except (TypeError, ValueError):
                target_id = target

            if not self._ws or not self._connected:
                logger.warning(f"[{self.platform_id}] 图片发送失败(未连接): {target}")
                return False

            if msg_type == "group":
                params = {"group_id": target_id, "message": segments}
                action = "send_group_msg"
            else:
                params = {"user_id": target_id, "message": segments}
                action = "send_private_msg"

            # 与文字消息相同的直发路径（不等待 echo 回执），避免 NapCat 上传
            # 耗时长/确认事件超时时白等 15 秒或触发重发
            try:
                await self._ws.send_str(json.dumps({"action": action, "params": params}))
            except Exception as e:
                logger.warning(f"[{self.platform_id}] 图片发送失败: {target}: {e}")
                return False
            self._record_message_out()
            logger.info(f"[{self.platform_id}] 图片已发送到 {target} (file_ref={self._summarize_file_ref(file_id)})")
            return True
        finally:
            if tmp_path and _os.path.exists(tmp_path):

                def _cleanup(p=tmp_path):
                    with contextlib.suppress(Exception):
                        if _os.path.exists(p):
                            _os.unlink(p)

                asyncio.get_event_loop().call_later(30, _cleanup)

    @staticmethod
    def cq_at(qq: int) -> str:
        return f"[CQ:at,qq={qq}]"

    @staticmethod
    def resolve_at_mentions(text: str) -> str:
        """将 @数字 转换为 [CQ:at,qq=数字] 格式，让 QQ 渲染为 @昵称卡片"""
        import re

        return re.sub(r"@(\d{5,15})", r"[CQ:at,qq=\1]", text)

    @staticmethod
    def _build_structured_message(text: str) -> list:
        """将包含 @<QQ号> 的文本拆分为结构化消息段，确保 @ 正确渲染"""
        import re

        segments = []
        last_end = 0
        for m in re.finditer(r"@(\d{5,15})", text):
            if m.start() > last_end:
                segments.append({"type": "text", "data": {"text": text[last_end : m.start()]}})
            segments.append({"type": "at", "data": {"qq": m.group(1)}})
            last_end = m.end()
        if last_end < len(text):
            segments.append({"type": "text", "data": {"text": text[last_end:]}})
        return segments or [{"type": "text", "data": {"text": text}}]

    @staticmethod
    def message_to_segments(message: str) -> list:
        """将包含 CQ 码的字符串解析为 OneBot 消息段数组"""
        import re

        CQ_PATTERN = re.compile(r"\[CQ:([a-zA-Z0-9_-]+),?([^\]]*)\]")
        segments: list = []
        last_pos = 0

        for match in CQ_PATTERN.finditer(message):
            text_part = message[last_pos : match.start()]
            if text_part:
                segments.append({"type": "text", "data": {"text": text_part}})
            cq_type = match.group(1)
            cq_args_str = match.group(2)
            data: dict = {}
            if cq_args_str:
                for arg_pair in cq_args_str.split(","):
                    if "=" in arg_pair:
                        k, v = arg_pair.split("=", 1)
                        data[k.strip()] = v.strip()
            segments.append({"type": cq_type, "data": data})
            last_pos = match.end()

        remaining_text = message[last_pos:]
        if remaining_text:
            segments.append({"type": "text", "data": {"text": remaining_text}})

        return segments or [{"type": "text", "data": {"text": message}}]

    async def resolve_at_names(self, group_id: int, at_list: list) -> dict:
        """解析 @列表中的 QQ 号 → 显示名映射（card > nickname > QQ号）"""
        result = {}
        if not at_list or not group_id:
            return result

        now = time.time()
        cached = self._group_member_cache.get(group_id)
        members = None
        if cached and now - cached[0] < 300:
            members = cached[1]

        if members is None:
            member_list = await self.get_group_member_list(group_id)
            if member_list:
                members = member_list
                self._group_member_cache[group_id] = (now, members)

        if not members:
            return result

        for qq in at_list:
            qq_str = str(qq)
            name = qq_str
            for m in members:
                if str(m.get("user_id")) == qq_str:
                    name = m.get("card") or m.get("nickname") or qq_str
                    break
            result[qq_str] = name

        return result

    @staticmethod
    def cq_image(file: str) -> str:
        return f"[CQ:image,file={file}]"

    @staticmethod
    def cq_face(face_id: int) -> str:
        return f"[CQ:face,id={face_id}]"

    # ============ 扩展 OneBot API ============

    async def get_group_info(self, group_id: int) -> Optional[dict]:
        return await self._call_onebot_api("get_group_info", {"group_id": group_id})

    async def get_group_list(self) -> Optional[list]:
        result = await self._call_onebot_api("get_group_list", {}, timeout=10.0)
        return result if isinstance(result, list) else None

    async def get_group_member_list(self, group_id: int) -> Optional[list]:
        result = await self._call_onebot_api("get_group_member_list", {"group_id": group_id})
        return result if isinstance(result, list) else None

    async def get_group_member_info(self, group_id: int, user_id: int, no_cache: bool = False) -> Optional[dict]:
        return await self._call_onebot_api(
            "get_group_member_info",
            {"group_id": group_id, "user_id": user_id, "no_cache": no_cache},
        )

    async def get_friend_list(self) -> Optional[list]:
        result = await self._call_onebot_api("get_friend_list", {})
        return result if isinstance(result, list) else None

    async def get_stranger_info(self, user_id: int, no_cache: bool = False) -> Optional[dict]:
        return await self._call_onebot_api("get_stranger_info", {"user_id": user_id, "no_cache": no_cache})

    async def get_group_msg_history(self, group_id: int, message_seq: int = 0, count: int = 20) -> Optional[dict]:
        result = await self._call_onebot_api(
            "get_group_msg_history",
            {"group_id": group_id, "message_seq": message_seq, "count": count},
            timeout=10.0,
            detailed=True,
        )
        if isinstance(result, dict) and result.get("_miya_status"):
            response = result.get("response") or {}
            reason = response.get("message") or response.get("wording") or result.get("error") or "未知错误"
            logger.warning(
                "[%s] 群 %s 历史暂不可用 retcode=%s: %s",
                self.platform_id, group_id, response.get("retcode", "unknown"), reason,
            )
            return None
        return result

    async def get_msg(self, message_id: int) -> Optional[dict]:
        return await self._call_onebot_api("get_msg", {"message_id": message_id})

    async def get_forward_msg(self, forward_id: str) -> Optional[dict]:
        return await self._call_onebot_api("get_forward_msg", {"id": forward_id})

    async def send_face_message(
        self,
        face_id: int = 0,
        msg_type: str = "private",
        target_id: int = 0,
        target_type: str = "",
    ):
        """发送 QQ 内置表情（兼容两种参数签名）"""
        # 兼容 QQOneBotClient 风格: (target_type, target_id, face_id)
        if target_type and not face_id:
            face_id = target_id if isinstance(target_id, int) and target_id > 0 else 0
            target_id_val = target_id
            msg_type_val = target_type
        else:
            target_id_val = target_id
            msg_type_val = msg_type

        cq = self.cq_face(face_id)
        if self._ws and self._connected:
            params = {"message_type": msg_type_val, "message": cq}
            if msg_type_val == "private":
                params["user_id"] = target_id_val
            else:
                params["group_id"] = target_id_val
            await self._ws.send_str(json.dumps({"action": "send_msg", "params": params}))
            return {"status": "ok"}

    async def send_image_message(
        self,
        target_type: str = "",
        target_id: int = 0,
        image_data: bytes = b"",
        image_name: str = "",
        msg_type: str = "",
    ):
        """发送图片消息（兼容两种参数签名，结构化消息段）"""
        import os
        import tempfile

        if not image_data:
            return None
        if not target_type:
            target_type = msg_type or "private"

        # 写入临时文件，再按 OneBot 图片传输模式构造结构化消息段。
        tmp = tempfile.NamedTemporaryFile(suffix=os.path.splitext(image_name)[1] or ".png", delete=False)
        tmp_path = tmp.name
        tmp.close()
        with open(tmp_path, "wb") as f:
            f.write(image_data)

        try:
            file_ref = await self._get_onebot_image_ref(tmp_path)
            if not file_ref:
                return None
            segments = [{"type": "image", "data": {"file": file_ref}}]
            if self._ws and self._connected:
                params = {"message_type": target_type, "message": segments}
                if target_type == "private":
                    params["user_id"] = target_id
                else:
                    params["group_id"] = target_id
                await self._ws.send_str(json.dumps({"action": "send_msg", "params": params}))
                return {"status": "ok"}
            return None
        finally:

            def _cleanup(p=tmp_path):
                with contextlib.suppress(Exception):
                    if os.path.exists(p):
                        os.unlink(p)

            asyncio.get_event_loop().call_later(30, _cleanup)

    async def send_group_image(self, group_id: int, image_path: str, caption: str = ""):
        """发送群图片消息（结构化消息段 + file:// 本地路径，由 NapCat 自动上传）"""
        import os as _os

        if not _os.path.exists(image_path):
            logger.warning(f"[{self.platform_id}] 图片文件不存在: {image_path}")
            return None
        if not self._ws or not self._connected:
            return None

        file_id = await self._get_onebot_image_ref(image_path)
        if not file_id:
            logger.warning(f"[{self.platform_id}] 图片上传失败: {image_path}")
            return None

        segments = []
        if caption:
            segments.append({"type": "text", "data": {"text": caption}})
        segments.append({"type": "image", "data": {"file": file_id}})

        result = await self._call_onebot_api("send_group_msg", {"group_id": group_id, "message": segments})
        if result is None:
            logger.warning(f"[{self.platform_id}] 群图片发送失败: {group_id}")
            return None
        logger.info(f"[{self.platform_id}] 群图片已发送到 {group_id} (file_ref={self._summarize_file_ref(file_id)})")
        return {"status": "ok"}

    async def send_private_image(self, user_id: int, image_path: str, caption: str = ""):
        """发送私聊图片消息（结构化消息段 + file:// 本地路径，由 NapCat 自动上传）"""
        import os as _os

        if not _os.path.exists(image_path):
            logger.warning(f"[{self.platform_id}] 图片文件不存在: {image_path}")
            return None
        if not self._ws or not self._connected:
            return None

        file_id = await self._get_onebot_image_ref(image_path)
        if not file_id:
            logger.warning(f"[{self.platform_id}] 图片上传失败: {image_path}")
            return None

        segments = []
        if caption:
            segments.append({"type": "text", "data": {"text": caption}})
        segments.append({"type": "image", "data": {"file": file_id}})

        result = await self._call_onebot_api("send_private_msg", {"user_id": user_id, "message": segments})
        if result is None:
            logger.warning(f"[{self.platform_id}] 私聊图片发送失败: {user_id}")
            return None
        logger.info(f"[{self.platform_id}] 私聊图片已发送给 {user_id} (file_ref={self._summarize_file_ref(file_id)})")
        return {"status": "ok"}

    async def send_group_file(self, group_id: int, file_path: str, caption: str = ""):
        """发送群文件消息（结构化 file 段，支持本地 URI/base64 双模式）"""
        if not self._ws or not self._connected:
            return None
        ok = await self._do_send_onebot_file(
            file_path, os.path.basename(file_path), caption, "group", str(group_id)
        )
        return {"status": "ok"} if ok else None

    async def send_private_file(self, user_id: int, file_path: str, caption: str = ""):
        """发送私聊文件消息（结构化 file 段，支持本地 URI/base64 双模式）"""
        if not self._ws or not self._connected:
            return None
        ok = await self._do_send_onebot_file(
            file_path, os.path.basename(file_path), caption, "private", str(user_id)
        )
        return {"status": "ok"} if ok else None

    async def download_image(self, url: str) -> Optional[bytes]:
        """从 URL 下载图片数据"""
        try:
            import aiohttp

            async with (
                aiohttp.ClientSession() as session,
                session.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp,
            ):
                if resp.status == 200:
                    return await resp.read()
        except Exception as e:
            logger.error(f"[{self.platform_id}] 下载图片失败: {e}")
        return None

    async def upload_file(self, file_path: str) -> Optional[str]:
        """返回可发送的文件 file 引用（file:// URI）。

        NapCat / 新版 OneBot 实现不支持 upload_file API（同 upload_image），
        故直接返回 file:// 本地路径 URI，由 NapCat 在发送时自动上传。
        """
        import os as _os

        if not _os.path.exists(file_path):
            logger.warning(f"[{self.platform_id}] 文件不存在: {file_path}")
            return None
        abs_path = _os.path.abspath(file_path).replace(_os.sep, "/")
        return f"file:///{abs_path}"

    async def upload_group_file(self, group_id: int, file_path: str, filename: str) -> bool:
        """上传文件到群文件"""
        import os as _os

        try:
            await self._call_onebot_api(
                "upload_group_file",
                {
                    "group_id": group_id,
                    "file": f"file:///{file_path.replace(_os.sep, '/')}",
                    "name": filename,
                },
            )
            return True
        except Exception as e:
            logger.error(f"[{self.platform_id}] 上传群文件失败: {e}")
            return False

    async def upload_private_file(self, user_id: int, file_path: str, filename: str) -> bool:
        """上传文件到私聊"""
        # OneBot v11 没有专门的私聊文件上传 API，用 send_private_file 代替
        return bool(await self.send_private_file(user_id, file_path, filename))

    async def get_group_root_files(self, group_id: int) -> dict:
        """获取群根目录文件列表"""
        result = await self._call_onebot_api("get_group_root_files", {"group_id": group_id})
        if isinstance(result, dict):
            return result
        return {"files": [], "folders": []}

    async def get_group_files(self, group_id: int, folder_id: str) -> dict:
        """获取群文件夹内的文件列表"""
        result = await self._call_onebot_api(
            "get_group_files",
            {"group_id": group_id, "folder_id": folder_id},
        )
        if isinstance(result, dict):
            return result
        return {"files": [], "folders": []}

    async def get_group_file_url(self, group_id: int, file_id: str) -> Optional[str]:
        """获取群文件下载链接"""
        result = await self._call_onebot_api(
            "get_group_file_url",
            {"group_id": group_id, "file_id": file_id},
        )
        if isinstance(result, dict):
            return result.get("url")
        return None

    async def download_group_file(self, url: str, save_path: str) -> bool:
        """下载群文件到本地"""
        try:
            import aiohttp

            async with (
                aiohttp.ClientSession() as session,
                session.get(url, timeout=aiohttp.ClientTimeout(total=300)) as response,
            ):
                if response.status == 200:
                    with open(save_path, "wb") as f:
                        async for chunk in response.content.iter_chunked(8192):
                            f.write(chunk)
                    return True
        except Exception as e:
            logger.error(f"[{self.platform_id}] 下载群文件失败: {e}")
        return False

    async def get_group_admin_list(self, group_id: int) -> list:
        """获取群管理员列表"""
        members = await self.get_group_member_list(group_id)
        if not members:
            return []
        return [m.get("user_id") for m in members if m.get("role") in ("admin", "owner")]

    async def set_msg_emoji_like(self, message_id: int, emoji_id: str) -> bool:
        """给消息设置表情表态"""
        try:
            result = await self._call_onebot_api(
                "set_msg_emoji_like",
                {"message_id": message_id, "emoji_id": emoji_id},
                detailed=True,
            )
            return not (isinstance(result, dict) and result.get("_miya_status"))
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 表情表态失败: {e}")
            return False

    def _find_named_emoji(self, name: str) -> Optional[Path]:
        """在本地表情包仓库中按名称查找"""
        from pathlib import Path as _Path

        emoji_dirs = ["data/emoji", "data"]
        name_lower = name.lower()
        for d in emoji_dirs:
            root = _Path(d)
            if not root.exists():
                continue
            for img_file in root.rglob("*"):
                if img_file.suffix.lower() not in (
                    ".gif",
                    ".jpg",
                    ".jpeg",
                    ".png",
                    ".webp",
                    ".bmp",
                ):
                    continue
                stem = img_file.stem.lower()
                # 忽略 tmp 前缀的自动保存文件
                if stem.startswith("tmp"):
                    continue
                if name_lower in stem or stem in name_lower:
                    return img_file
        return None

    async def _download_reference_image(self, image_data: dict) -> Optional[bytes]:
        """下载引用消息中的图片

        OneBot 图片消息段: {"type": "image", "data": {"url": "...", "file": "..."}}
        优先 OneBot get_image API（返回 base64），失败回退直接 HTTP 下载 url
        """
        import base64 as _base64

        file_id = image_data.get("file", "")
        url = image_data.get("url", "")

        # 方案1: 通过 OneBot API get_image（最可靠，返回 base64 编码的文件）
        if file_id:
            result = await self._call_onebot_api("get_image", {"file": file_id})
            if isinstance(result, dict):
                b64 = result.get("file") or result.get("data")
                if b64:
                    try:
                        raw = _base64.b64decode(b64)
                        if len(raw) > 1024:  # 至少 1KB 才算是有效图片
                            logger.debug(f"[{self.platform_id}] OneBot get_image 成功: {len(raw) / 1024:.1f}KB")
                            return raw
                    except Exception as e:
                        logger.debug(f"[{self.platform_id}] base64 解码失败: {e}")

        # 方案2: 直接 HTTP 下载 url（QQ 内部 url 可能过期或需要特定 header）
        if url:
            try:
                import aiohttp

                headers = {
                    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"),
                    "Referer": "https://qun.qq.com/",
                }
                async with (
                    aiohttp.ClientSession() as session,
                    session.get(
                        url,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp,
                ):
                    if resp.status == 200:
                        raw = await resp.read()
                        if len(raw) > 1024:
                            logger.debug(f"[{self.platform_id}] HTTP 下载成功(url): {len(raw) / 1024:.1f}KB")
                            return raw
                        else:
                            logger.debug(f"[{self.platform_id}] HTTP 下载数据过小: {len(raw)}B")
            except Exception as e:
                logger.debug(f"[{self.platform_id}] 直接下载图片失败(url): {e}")

        logger.debug(f"[{self.platform_id}] 图片下载失败: file={self._summarize_file_ref(file_id)}")
        return None

    async def _auto_save_images(self, image_segments: list, user_id: str):
        """自动保存消息中的图片到表情包仓库（消息段格式）"""
        for seg in image_segments[:3]:  # 单条消息最多保存3张
            img_data = seg.get("data", {})
            image_bytes = await self._download_reference_image(img_data)
            if image_bytes:
                try:
                    from utils.auto_emoji_saver import get_auto_emoji_saver

                    saver = get_auto_emoji_saver()
                    await saver.auto_save_emoji(int(user_id), image_bytes, image_info=img_data)
                except Exception as e:
                    logger.debug(f"[{self.platform_id}] 自动保存图片失败: {e}")

    async def _auto_save_string_images(self, raw_message: str, user_id: str):
        """自动保存 CQ 字符串格式消息中的图片"""
        import re as _re

        cq_images = _re.findall(r"\[CQ:image,file=([^,\]]+)", raw_message)
        for file_id in cq_images[:3]:
            image_bytes = await self._download_reference_image({"file": file_id})
            if image_bytes:
                try:
                    from utils.auto_emoji_saver import get_auto_emoji_saver

                    saver = get_auto_emoji_saver()
                    await saver.auto_save_emoji(
                        int(user_id),
                        image_bytes,
                        image_info={"file_name": file_id},
                    )
                except Exception as e:
                    logger.debug(f"[{self.platform_id}] 自动保存图片失败(CQ): {e}")

    async def _auto_save_image_bytes(self, image_bytes: bytes, user_id: str, image_info: Optional[Dict] = None):
        """保存已下载的图片字节到表情包仓库"""
        try:
            from utils.auto_emoji_saver import get_auto_emoji_saver

            saver = get_auto_emoji_saver()
            await saver.auto_save_emoji(int(user_id), image_bytes, image_info=image_info)
        except Exception as e:
            logger.debug(f"[{self.platform_id}] 自动保存图片失败(bytes): {e}")

    async def _do_disconnect(self):
        self._shutting_down = True
        self._connected = False
        self._connected_event.clear()
        await self._stop_group_history_recovery()
        workers = list(self._group_event_workers.values())
        for worker in workers:
            if not worker.done():
                worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._group_event_workers.clear()
        self._group_event_queues.clear()
        if self._ws:
            with contextlib.suppress(Exception):
                await self._ws.close()
        self._ws = None

    async def _do_health_check(self) -> bool:
        return self._connected and self._ws is not None

    async def _do_send_file(self, target: str, outbound_file: Any, **kwargs) -> bool:
        """OneBot 文件发送实现"""
        if not self._ws or not self._connected:
            logger.warning(f"[{self.platform_id}] WebSocket 未连接")
            return False

        try:
            msg_type = kwargs.get("message_type", "private")
            caption = getattr(outbound_file, "caption", "") or kwargs.get("caption", "")

            if outbound_file.is_local and outbound_file.file_path:
                file_path = outbound_file.file_path
                if not os.path.exists(file_path):
                    logger.warning(f"[{self.platform_id}] 文件不存在: {file_path}")
                    return False
            elif outbound_file.is_bytes and outbound_file.file_data:
                import tempfile

                suffix = outbound_file.extension or ""
                with tempfile.NamedTemporaryFile(
                    delete=False, suffix=f".{suffix}" if suffix else "", prefix="miya_send_"
                ) as tmp:
                    tmp.write(outbound_file.file_data)
                    file_path = tmp.name
                try:
                    result = await self._do_send_onebot_file(
                        file_path, outbound_file.file_name, caption, msg_type, target
                    )
                finally:

                    def _cleanup(p=file_path):
                        try:
                            if os.path.exists(p):
                                os.unlink(p)
                        except OSError:
                            pass

                    asyncio.get_event_loop().call_later(30, _cleanup)
                return result
            elif outbound_file.is_url:
                return await self.send_file_from_url(
                    target,
                    outbound_file.metadata.get("url", ""),
                    file_name=outbound_file.file_name,
                    caption=caption,
                    message_type=msg_type,
                )
            else:
                logger.warning(f"[{self.platform_id}] 无效的 OutboundFile")
                return False

            result = await self._do_send_onebot_file(file_path, outbound_file.file_name, caption, msg_type, target)
            return result

        except Exception as e:
            logger.error(f"[{self.platform_id}] 发送文件异常: {e}")
            return False

    async def _do_send_onebot_file(
        self, file_path: str, file_name: str, caption: str, msg_type: str, target: str
    ) -> bool:
        """OneBot 文件/图片发送 — 均走 file:// 结构化段（NapCat 自动上传），echo 确认。

        串行化发送：NapCat 并发上传多文件容易触发限流导致大批失败，
        串行后每次发送都能在 echo 超时窗口内完成，且不会重复发送。
        """
        async with self._file_send_lock:
            return await self._send_onebot_file_inner(file_path, file_name, caption, msg_type, target)

    async def _send_onebot_file_inner(
        self, file_path: str, file_name: str, caption: str, msg_type: str, target: str
    ) -> bool:
        """单文件发送核心逻辑（需在 _file_send_lock 内调用）。"""
        import os as _os

        is_image = self._is_image_file(file_path)
        file_size = _os.path.getsize(file_path)

        try:
            target_id = int(target)
        except (TypeError, ValueError):
            target_id = target

        segments: list = []
        if caption:
            segments.append({"type": "text", "data": {"text": caption}})

        transport = self._get_onebot_image_transport() if is_image else self._get_onebot_file_transport()
        if is_image:
            file_id = await self._get_onebot_image_ref(file_path)
            if not file_id:
                logger.warning(f"[{self.platform_id}] 图片上传失败: {file_path}")
                return False
            segments.append({"type": "image", "data": {"file": file_id}})
        else:
            file_id = await self._get_onebot_file_ref(file_path)
            if not file_id:
                logger.warning(f"[{self.platform_id}] 文件上传失败: {file_path}")
                return False
            segments.append({"type": "file", "data": {"file": file_id}})

        action = "send_private_msg" if msg_type == "private" else "send_group_msg"
        params: dict = {"message": segments}
        if msg_type == "private":
            params["user_id"] = target_id
        else:
            params["group_id"] = target_id

        # 文件/图片上传必须等待 NapCat 的真实 echo 回执。
        # 旧实现只 send_str 后立即返回，导致 rich media transfer failed
        # 仍被上层误报为“已发送”。大文件给 NapCat 更长的上传窗口，且
        # detailed=True 能区分明确失败与超时未知状态。
        result = await self._call_onebot_api(action, params, timeout=120.0, detailed=True)
        result_status = result.get("_miya_status") if isinstance(result, dict) else None
        if not result or result_status in {"failed", "error", "timeout"}:
            status = result_status or "failed"

            # Docker 中 NapCat 通常看不到宿主机路径。若 file:// 明确失败，
            # 安全地改用 base64 重试；明确失败意味着首个请求未送达，
            # 不会因重试制造重复文件。超时则不重试，避免未知状态下重复投递。
            if status == "failed" and transport == "file":
                try:
                    import base64

                    with open(file_path, "rb") as source:
                        fallback_ref = "base64://" + base64.b64encode(source.read()).decode("ascii")
                    fallback_params = {**params, "message": [
                        *([{"type": "text", "data": {"text": caption}}] if caption else []),
                        {"type": "image" if is_image else "file", "data": {"file": fallback_ref}},
                    ]}
                    logger.warning(
                        "[%s] %s 传输失败，切换 base64 兜底: %s",
                        self.platform_id,
                        "图片" if is_image else "文件",
                        file_name,
                    )
                    result = await self._call_onebot_api(
                        action, fallback_params, timeout=120.0, detailed=True
                    )
                    result_status = result.get("_miya_status") if isinstance(result, dict) else None
                    if not result or result_status in {"failed", "error", "timeout"}:
                        status = result_status or "failed"
                except (OSError, ValueError) as exc:
                    logger.warning("[%s] base64 兜底准备失败: %s", self.platform_id, exc)

            result_status = result.get("_miya_status") if isinstance(result, dict) else None
            if not result or result_status in {"failed", "error", "timeout"}:
                logger.warning(
                    "[%s] %s发送未确认成功: target=%s status=%s size=%sB",
                    self.platform_id,
                    "图片" if is_image else "文件",
                    target,
                    status,
                    file_size,
                )
                return False

        self._record_message_out()
        logger.info(f"[{self.platform_id}] 文件已发送: {file_name} -> {target} (action={action}, size={file_size}B)")
        return True

    @staticmethod
    def _is_image_file(file_path: str) -> bool:
        ext = os.path.splitext(file_path)[1].lower()
        return ext in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".ico"}
