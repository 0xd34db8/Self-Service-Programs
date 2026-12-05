"""Async SQLite persistence for scene observations and chat history."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CompanionStore:
    """SQLite storage wrapper for rolling window memory and chat history."""

    def __init__(self, db_path: str | Path = "data/telewindow.db") -> None:
        self.db_path = str(db_path)
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        """Open the SQLite database and create required tables."""
        if self._conn is not None:
            return
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                should_speak INTEGER NOT NULL,
                thought TEXT NOT NULL,
                scene_summary TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                provider TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                is_error INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            """
        )
        await self._conn.commit()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("CompanionStore.init() must be called before database operations")
        return self._conn

    async def add_observation(
        self,
        *,
        should_speak: bool,
        thought: str,
        scene_summary: str,
        provider: str,
        model: str,
        created_at: str | None = None,
    ) -> int:
        """Insert a scene observation record and return its row id."""
        conn = self._require_conn()
        ts = created_at or _utc_iso()
        cursor = await conn.execute(
            """
            INSERT INTO observations (should_speak, thought, scene_summary, provider, model, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (int(bool(should_speak)), thought, scene_summary, provider, model, ts),
        )
        await conn.commit()
        return int(cursor.lastrowid or 0)

    async def get_recent_observations(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return up to `limit` most recent observations ordered oldest to newest."""
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT id, should_speak, thought, scene_summary, provider, model, created_at
            FROM observations
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cursor.fetchall()
        items = [
            {
                "id": row["id"],
                "should_speak": bool(row["should_speak"]),
                "thought": row["thought"],
                "scene_summary": row["scene_summary"],
                "provider": row["provider"],
                "model": row["model"],
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]
        return items

    async def add_chat_message(
        self,
        *,
        role: str,
        content: str,
        provider: str = "",
        model: str = "",
        is_error: bool = False,
        created_at: str | None = None,
    ) -> int:
        """Insert a chat or ambient message record and return its row id."""
        conn = self._require_conn()
        ts = created_at or _utc_iso()
        cursor = await conn.execute(
            """
            INSERT INTO chat_messages (role, content, provider, model, is_error, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (role, content, provider, model, int(bool(is_error)), ts),
        )
        await conn.commit()
        return int(cursor.lastrowid or 0)

    async def get_recent_chat_messages(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return up to `limit` recent chat messages ordered oldest to newest."""
        conn = self._require_conn()
        cursor = await conn.execute(
            """
            SELECT id, role, content, provider, model, is_error, created_at
            FROM chat_messages
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            {
                "id": row["id"],
                "role": row["role"],
                "content": row["content"],
                "provider": row["provider"],
                "model": row["model"],
                "is_error": bool(row["is_error"]),
                "created_at": row["created_at"],
            }
            for row in reversed(rows)
        ]

    async def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
