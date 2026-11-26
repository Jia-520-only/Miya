"""Persistent snapshots of chat messages saved for read-only replay."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import uuid4


ALLOWED_ROLES = {"user", "assistant"}
MAX_MESSAGES = 60
MAX_TITLE_LENGTH = 120
MAX_CONTENT_LENGTH = 12000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ConversationRecollections:
    """Small SQLite-backed store; saved messages are immutable snapshots."""

    def __init__(self, db_path: str | Path | None = None):
        configured = db_path or os.getenv("MIYA_RECOLLECTION_DB") or "data/recollections.db"
        self.db_path = Path(configured)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS recollections (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recollection_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recollection_id TEXT NOT NULL REFERENCES recollections(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    source_message_id TEXT,
                    role TEXT NOT NULL,
                    sender TEXT,
                    content TEXT NOT NULL,
                    timestamp TEXT,
                    audio_path TEXT,
                    audio_source TEXT,
                    UNIQUE(recollection_id, position)
                );
                CREATE TABLE IF NOT EXISTS recollection_illustrations (
                    recollection_id TEXT PRIMARY KEY REFERENCES recollections(id) ON DELETE CASCADE,
                    image BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recollections_created
                    ON recollections(created_at DESC);
                """
            )

    @staticmethod
    def _validate_message(message: Any) -> dict[str, Any]:
        if not isinstance(message, dict):
            raise ValueError("每条回忆消息都必须是对象。")
        role = message.get("role")
        if role not in ALLOWED_ROLES:
            raise ValueError("回忆只能保存用户和弥娅的消息。")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("回忆消息不能是空内容。")
        if len(content) > MAX_CONTENT_LENGTH:
            raise ValueError(f"单条回忆消息不能超过 {MAX_CONTENT_LENGTH} 个字符。")

        def optional_text(key: str, limit: int | None = None) -> str | None:
            value = message.get(key)
            if value is None:
                return None
            if not isinstance(value, str):
                raise ValueError(f"字段 {key} 必须是文本。")
            value = value.strip()
            if limit and len(value) > limit:
                raise ValueError(f"字段 {key} 超出长度限制。")
            return value or None

        return {
            "source_message_id": optional_text("source_message_id", 160),
            "role": role,
            "sender": optional_text("sender", 120),
            "content": content,
            "timestamp": optional_text("timestamp", 80),
            # Audio binding is intentionally read-only metadata for now. The API does
            # not accept arbitrary paths from the browser; future server-side capture
            # can populate these fields through a trusted path.
            "audio_path": None,
            "audio_source": None,
        }

    def create(self, *, title: str, session_id: str, messages: list[dict[str, Any]]) -> dict[str, Any]:
        title = title.strip() if isinstance(title, str) else ""
        session_id = session_id.strip() if isinstance(session_id, str) else ""
        if not title:
            raise ValueError("回忆标题不能为空。")
        if len(title) > MAX_TITLE_LENGTH:
            raise ValueError(f"回忆标题不能超过 {MAX_TITLE_LENGTH} 个字符。")
        if not session_id or len(session_id) > 160:
            raise ValueError("缺少有效的聊天会话。")
        if not isinstance(messages, list) or not messages:
            raise ValueError("至少选择一条消息才能保存回忆。")
        if len(messages) > MAX_MESSAGES:
            raise ValueError(f"一次最多保存 {MAX_MESSAGES} 条消息。")

        snapshot = [self._validate_message(message) for message in messages]
        recollection_id = uuid4().hex
        created_at = _now()
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO recollections(id, title, session_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (recollection_id, title, session_id, created_at, created_at),
            )
            conn.executemany(
                """
                INSERT INTO recollection_messages(
                    recollection_id, position, source_message_id, role, sender,
                    content, timestamp, audio_path, audio_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        recollection_id,
                        position,
                        item["source_message_id"],
                        item["role"],
                        item["sender"],
                        item["content"],
                        item["timestamp"],
                        item["audio_path"],
                        item["audio_source"],
                    )
                    for position, item in enumerate(snapshot)
                ],
            )
        return self.get(recollection_id)  # type: ignore[return-value]

    def list(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT r.id, r.title, r.session_id, r.created_at, r.updated_at,
                       COUNT(m.id) AS message_count,
                       MIN(m.timestamp) AS first_message_at,
                       MAX(m.timestamp) AS last_message_at
                FROM recollections r
                LEFT JOIN recollection_messages m ON m.recollection_id = r.id
                GROUP BY r.id
                ORDER BY r.created_at DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, recollection_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT id, title, session_id, created_at, updated_at,
                       EXISTS(SELECT 1 FROM recollection_illustrations WHERE recollection_id = r.id) AS has_illustration
                FROM recollections r WHERE id = ?
                """,
                (recollection_id,),
            ).fetchone()
            if row is None:
                return None
            messages = conn.execute(
                """
                SELECT position, source_message_id, role, sender, content, timestamp,
                       audio_path, audio_source
                FROM recollection_messages
                WHERE recollection_id = ? ORDER BY position ASC
                """,
                (recollection_id,),
            ).fetchall()
        result = dict(row)
        result["has_illustration"] = bool(result["has_illustration"])
        result["messages"] = [dict(message) for message in messages]
        return result

    def get_illustration(self, recollection_id: str) -> bytes | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT image FROM recollection_illustrations WHERE recollection_id = ?", (recollection_id,),
            ).fetchone()
        return bytes(row["image"]) if row else None

    def set_illustration(self, recollection_id: str, image: bytes) -> bool:
        with self._connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO recollection_illustrations(recollection_id, image)
                SELECT id, ? FROM recollections WHERE id = ?
                ON CONFLICT(recollection_id) DO UPDATE SET image = excluded.image
                """,
                (image, recollection_id),
            )
            return cursor.rowcount > 0

    def remove_illustration(self, recollection_id: str) -> bool:
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM recollection_illustrations WHERE recollection_id = ?", (recollection_id,),
            )
            return cursor.rowcount > 0

    def delete(self, recollection_id: str) -> bool:
        with self._connection() as conn:
            cursor = conn.execute("DELETE FROM recollections WHERE id = ?", (recollection_id,))
            return cursor.rowcount > 0


store = ConversationRecollections()
