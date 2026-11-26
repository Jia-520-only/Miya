from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from memory.context_identity import ContextIdentity, effective_group_id, platform_family
from memory.event_time import clock_context, local_datetime, time_label

logger = logging.getLogger(__name__)


def timestamp_value(value: Any) -> float:
    parsed = local_datetime(value)
    return parsed.timestamp() if parsed else 0.0


@dataclass
class ContextMessage:
    role: str
    content: str
    timestamp: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContextSnapshot:
    identity: ContextIdentity
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    messages: list[ContextMessage] = field(default_factory=list)
    memory_context: str = ""
    screen_context: str = ""
    vision_context: str = ""
    working_context: str = ""
    pending_context: str = ""
    errors: list[str] = field(default_factory=list)

    def prompt_text(self, max_chars: int = 8000) -> str:
        parts = ["【弥娅时间感知】\n" + clock_context()]
        if self.messages:
            lines = []
            for message in self.messages[-12:]:
                metadata = message.metadata or {}
                sender_name = str(metadata.get("sender_name") or "").strip()
                sender_id = str(
                    metadata.get("platform_user_id") or metadata.get("sender_id") or ""
                ).strip()
                is_group = bool(metadata.get("group_id") or metadata.get("conversation_scope") == "group")
                if message.role == "assistant":
                    speaker = "弥娅"
                elif is_group:
                    speaker = sender_name or "群成员"
                    if sender_id and sender_id not in speaker:
                        speaker = f"{speaker}[{sender_id}]"
                    speaker = f"群成员 {speaker}"
                else:
                    speaker = sender_name or message.role
                source = f"群聊 {metadata.get('group_id')}" if is_group else "私聊"
                privacy = metadata.get("source_privacy") or metadata.get("privacy_level")
                private_source = (
                    metadata.get("conversation_scope") == "private"
                    or metadata.get("visibility") == "private"
                    or privacy == "private"
                    or metadata.get("do_not_share") is True
                )
                privacy_label = "[私聊来源]" if private_source else ""
                lines.append(
                    f"- [{time_label(message.timestamp)}][{source}]{privacy_label} "
                    f"{speaker}: {message.content[:350]}"
                )
            parts.append("【近期对话】\n" + "\n".join(lines))
        parts.extend(part for part in (
            self.memory_context, self.working_context, self.pending_context,
            self.screen_context, self.vision_context,
        ) if part)
        return "\n\n".join(parts)[:max_chars]


class ContextAssembler:
    """A request-scoped view of dialogue, recall, senses and unfinished intent."""

    def __init__(self, memory_net: Any = None, history_manager: Any = None):
        self.history_manager = history_manager or getattr(memory_net, "conversation_history", None)

    async def load_dialogue(self, identity: ContextIdentity, limit: int = 50) -> list[ContextMessage]:
        if limit <= 0 or not (identity.user_id or identity.group_id):
            return []
        sources: list[tuple[str, Any]] = []
        if self.history_manager:
            for session_id in identity.session_ids:
                try:
                    messages = await self.history_manager.get_history(session_id, limit=limit)
                    for message in messages or []:
                        metadata = dict(getattr(message, "metadata", {}) or {})
                        if identity.explicit_session and identity.platform == "desktop":
                            owner = metadata.get("canonical_user_id") or metadata.get("user_id")
                            stored_platform = metadata.get("platform") or metadata.get("source_platform")
                            if (owner and owner not in identity.aliases) or stored_platform not in {None, "desktop"}:
                                continue
                        cached_group = identity.group_id if session_id.startswith(f"group_{identity.group_id}_") else ""
                        metadata.setdefault("group_id", cached_group)
                        metadata.setdefault("conversation_scope", "group" if cached_group else "private")
                        metadata.setdefault("platform_user_id", identity.platform_user_id)
                        metadata.setdefault("canonical_user_id", identity.user_id)
                        metadata.setdefault("platform", identity.platform)
                        sources.append(("cache", ContextMessage(
                            message.role, message.content, str(message.timestamp), metadata,
                        )))
                except Exception as exc:
                    logger.warning("[ContextAssembler] 会话缓存读取失败 session=%s: %s", session_id, exc)
        try:
            from memory import get_dialogue_history
            from core.unified_platform.platform_type import MiyaPlatform

            platforms = sorted(MiyaPlatform.qq_family()) if platform_family(identity.platform) == "qq" else [identity.platform]
            if identity.group_id and not identity.explicit_session:
                history = await get_dialogue_history(group_id=identity.group_id, platforms=platforms, limit=limit)
                user_history = await get_dialogue_history(user_id=identity.user_id, limit=limit)
                history = list({id(message): message for message in [*history, *user_history]}.values())
            elif identity.explicit_session and identity.platform == "desktop":
                # Keep personal recall available through MemoryBus, but never
                # mix other chats into an explicitly selected desktop transcript.
                history = await get_dialogue_history(session_id=identity.session_id, platform="desktop", limit=limit)
                history = [m for m in (history or []) if getattr(m, "user_id", identity.user_id) in identity.aliases]
            elif identity.explicit_session:
                history = await get_dialogue_history(session_id=identity.session_id, limit=limit)
                user_history = await get_dialogue_history(user_id=identity.user_id, limit=limit)
                history = list({id(message): message for message in [*history, *user_history]}.values())
            else:
                history = await get_dialogue_history(user_id=identity.user_id, limit=limit)
            sources.extend(("unified", message) for message in history or [])
            if identity.platform == "qqofficial" and not identity.group_id:
                private_history = await get_dialogue_history(
                    session_id=identity.session_id, platform=identity.platform,
                    private_only=True, limit=limit,
                )
                sources.extend(("unified", message) for message in private_history or [])
        except Exception as exc:
            logger.warning("[ContextAssembler] 统一对话读取失败: %s", exc)

        if identity.group_id:
            try:
                from core.unified_message_store import get_unified_message_store

                archive_store = get_unified_message_store()
                archive_platforms = (
                    sorted(MiyaPlatform.qq_family())
                    if platform_family(identity.platform) == "qq"
                    else [identity.platform]
                )
                archived = []
                for archive_platform in archive_platforms:
                    archived.extend(await archive_store.query_messages(
                        platform_id=archive_platform,
                        group_id=identity.group_id,
                        direction="in",
                        limit=limit,
                    ))
                # Keep compatibility with older adapters that used a QQ family
                # label instead of the concrete OneBot platform ID.
                if not archived and identity.platform not in archive_platforms:
                    archived = await archive_store.query_messages(
                        platform_id=identity.platform,
                        group_id=identity.group_id,
                        direction="in",
                        limit=limit,
                    )
                for item in archived:
                    message_id = str(item.get("message_id") or "")
                    metadata = {
                        "group_id": identity.group_id,
                        "platform_user_id": str(item.get("sender_id") or ""),
                        "sender_id": str(item.get("sender_id") or ""),
                        "sender_name": str(item.get("sender_name") or ""),
                        "conversation_scope": "group",
                        "memory_event_id": (
                            f"{platform_family(identity.platform)}:{identity.group_id}:{message_id}" if message_id else ""
                        ),
                        "source": "message_archive",
                    }
                    sources.append(("archive", ContextMessage(
                        "user", str(item.get("content", "")), str(item.get("timestamp", "")), metadata,
                    )))
            except Exception as exc:
                logger.warning("[ContextAssembler] 群消息归档读取失败 group=%s: %s", identity.group_id, exc)

        result: list[tuple[str, ContextMessage]] = []
        seen_ids: set[tuple[str, str]] = set()
        for origin, message in sources:
            metadata = dict(getattr(message, "metadata", {}) or {})
            group = effective_group_id(message)
            metadata.setdefault("group_id", group)
            metadata.setdefault("platform", getattr(message, "platform", "") or identity.platform)
            metadata.setdefault("conversation_scope", "group" if group else "private")
            receipt_session = metadata.get("receipt_private_session")
            if receipt_session and (
                identity.group_id or receipt_session != identity.session_id
                or metadata["platform"] != identity.platform
                or metadata.get("canonical_user_id") not in identity.aliases
            ):
                continue
            if identity.group_id:
                # The user timeline spans private chats and other groups. Other
                # members enter through the current group's query/archive only.
                sender = str(getattr(message, "user_id", "") or metadata.get("canonical_user_id") or "")
                if group != identity.group_id and sender not in identity.aliases:
                    continue
            role = str(getattr(message, "role", "user"))
            content = str(getattr(message, "content", ""))
            stamp = str(getattr(message, "timestamp", "") or getattr(message, "created_at", ""))
            event_id = metadata.get("memory_event_id") or metadata.get("delivery_id") or getattr(message, "id", "")
            key = (str(event_id), role)
            if event_id and key in seen_ids:
                continue
            sender_id = metadata.get("platform_user_id", metadata.get("user_id", ""))

            def _sender_id(message: ContextMessage) -> str:
                return message.metadata.get("platform_user_id", message.metadata.get("user_id", ""))

            duplicate = next((previous for previous_origin, previous in result if (
                previous_origin != origin and previous.role == role and previous.content == content
                and not (identity.explicit_session and identity.platform == "desktop"
                         and metadata.get("memory_event_id") and previous.metadata.get("memory_event_id"))
                and (
                    effective_group_id(previous) == group
                    or (previous_origin == "cache" and bool(identity.group_id))
                )
                and stamp and previous.timestamp
                and abs(timestamp_value(stamp) - timestamp_value(previous.timestamp)) < 2
                and not (sender_id and _sender_id(previous) and sender_id != _sender_id(previous))
            )), None)
            if duplicate:
                continue
            if event_id:
                seen_ids.add(key)
            result.append((origin, ContextMessage(role, content, stamp, metadata)))
        messages = [message for _, message in result]
        messages.sort(key=lambda message: timestamp_value(message.timestamp))
        return messages[-limit:]

    @staticmethod
    def can_read_senses(identity: ContextIdentity) -> bool:
        from memory.identity_resolver import get_identity_resolver

        owner = get_identity_resolver().owner_canonical_id
        return bool(owner and identity.user_id == owner and not identity.group_id)

    @staticmethod
    def senses(identity: ContextIdentity) -> tuple[str, str]:
        if not ContextAssembler.can_read_senses(identity):
            return "", ""
        screen = ""
        camera = ""
        try:
            from miya_senses.sensors.screen_aware import get_screen_aware

            sensor = get_screen_aware()
            screen = sensor.build_timeline_card(max_entries=8) if sensor else ""
        except Exception as exc:
            logger.debug("[ContextAssembler] 屏幕上下文不可用: %s", exc)
        try:
            from mcpserver.screen_vision.vision_context import vision_context_card

            camera = vision_context_card()
        except Exception as exc:
            logger.debug("[ContextAssembler] 摄像头上下文不可用: %s", exc)
        return screen, camera

    async def build(
        self, identity: ContextIdentity, query: str = "", limit: int = 20,
        messages: list[Any] | None = None, recall: bool = True,
    ) -> ContextSnapshot:
        snapshot = ContextSnapshot(identity)
        snapshot.messages = messages if messages is not None else await self.load_dialogue(identity, limit)
        snapshot.screen_context, snapshot.vision_context = self.senses(identity)
        if recall and identity.user_id and query.strip():
            try:
                from memory.cognitive_engine import get_cognitive_engine

                history = [{"role": message.role, "content": message.content} for message in snapshot.messages]
                snapshot.memory_context = await asyncio.wait_for(get_cognitive_engine().build_context(
                    user_input=query, conversation_history=history, limit=5,
                    user_id=identity.user_id, group_id=identity.group_id or None, platform=identity.platform,
                ), timeout=6)
            except Exception as exc:
                snapshot.errors.append("recall")
                logger.warning("[ContextAssembler] 记忆召回失败 trace=%s: %s", snapshot.trace_id, exc)
        try:
            from memory.working_memory import get_working_memory

            working = get_working_memory()
            snapshot.working_context = working.get_folded_background(session_id=identity.session_id) or ""
            if identity.group_id:
                snapshot.working_context += "\n" + (working.build_prompt_context(identity.group_id) or "")
        except Exception as exc:
            logger.debug("[ContextAssembler] 工作记忆不可用: %s", exc)
        try:
            from core.proactive_chat import get_proactive_chat_system

            system = get_proactive_chat_system()
            target = identity.group_id or identity.platform_user_id
            key = int(target) if target.isdigit() else target
            intent = system._pending_intents.get(key)
            if intent:
                snapshot.pending_context = "【尚未完成的意图】\n" + str(intent.context_summary)[:500]
        except Exception as exc:
            logger.debug("[ContextAssembler] 主动意图不可用: %s", exc)
        return snapshot
