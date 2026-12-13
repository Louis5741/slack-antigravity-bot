"""SQLite persistence mapping Slack threads to agy conversation IDs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3


@dataclass(frozen=True)
class ThreadSession:
    """Stored Antigravity conversation state for a single Slack thread."""

    channel_id: str
    thread_ts: str
    conversation_id: str
    last_seen_ts: str
    updated_at: str


class StateStore:
    """Manages thread-to-conversation mappings in a local SQLite database."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_sessions (
                    channel_id TEXT NOT NULL,
                    thread_ts TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    last_seen_ts TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, thread_ts)
                )
                """
            )

    def get_session(self, channel_id: str, thread_ts: str) -> ThreadSession | None:
        """Return the stored ThreadSession for a Slack thread, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT channel_id, thread_ts, conversation_id, last_seen_ts, updated_at
                FROM thread_sessions
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
        if row is None:
            return None
        return ThreadSession(
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            conversation_id=row["conversation_id"],
            last_seen_ts=row["last_seen_ts"],
            updated_at=row["updated_at"],
        )

    def upsert_session(
        self,
        channel_id: str,
        thread_ts: str,
        conversation_id: str,
        last_seen_ts: str,
    ) -> ThreadSession:
        """Create or update the conversation mapping for a Slack thread."""
        updated_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO thread_sessions (
                    channel_id, thread_ts, conversation_id, last_seen_ts, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                    conversation_id = excluded.conversation_id,
                    last_seen_ts = excluded.last_seen_ts,
                    updated_at = excluded.updated_at
                """,
                (channel_id, thread_ts, conversation_id, last_seen_ts, updated_at),
            )
        return ThreadSession(
            channel_id=channel_id,
            thread_ts=thread_ts,
            conversation_id=conversation_id,
            last_seen_ts=last_seen_ts,
            updated_at=updated_at,
        )

    def delete_session(self, channel_id: str, thread_ts: str) -> bool:
        """Delete a thread session. Returns True if a row was removed."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM thread_sessions
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            )
        return cursor.rowcount > 0
