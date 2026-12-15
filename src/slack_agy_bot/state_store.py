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


@dataclass(frozen=True)
class ThreadPreference:
    """Per-thread model preference and pending prompt awaiting approval."""

    channel_id: str
    thread_ts: str
    preferred_model: str | None
    pending_prompt: str | None
    updated_at: str


@dataclass(frozen=True)
class QuotaWatcher:
    """Registered Slack thread awaiting Claude quota reset notification."""

    channel_id: str
    thread_ts: str
    user_id: str
    reset_at: str | None
    created_at: str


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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS thread_preferences (
                    channel_id TEXT NOT NULL,
                    thread_ts TEXT NOT NULL,
                    preferred_model TEXT,
                    pending_prompt TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_id, thread_ts)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bot_policy (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS quota_watchers (
                    channel_id TEXT NOT NULL,
                    thread_ts TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    reset_at TEXT,
                    created_at TEXT NOT NULL,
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

    def get_thread_preference(
        self,
        channel_id: str,
        thread_ts: str,
    ) -> ThreadPreference | None:
        """Return stored ThreadPreference for a Slack thread, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT channel_id, thread_ts, preferred_model, pending_prompt, updated_at
                FROM thread_preferences
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
        if row is None:
            return None
        return ThreadPreference(
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            preferred_model=row["preferred_model"],
            pending_prompt=row["pending_prompt"],
            updated_at=row["updated_at"],
        )

    def set_thread_model(
        self,
        channel_id: str,
        thread_ts: str,
        model: str | None,
    ) -> ThreadPreference:
        """Set or clear the preferred model for a Slack thread (preserving pending_prompt)."""
        updated_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO thread_preferences (
                    channel_id, thread_ts, preferred_model, pending_prompt, updated_at
                )
                VALUES (?, ?, ?, NULL, ?)
                ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                    preferred_model = excluded.preferred_model,
                    updated_at = excluded.updated_at
                """,
                (channel_id, thread_ts, model, updated_at),
            )
            row = conn.execute(
                """
                SELECT channel_id, thread_ts, preferred_model, pending_prompt, updated_at
                FROM thread_preferences
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
        return ThreadPreference(
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            preferred_model=row["preferred_model"],
            pending_prompt=row["pending_prompt"],
            updated_at=row["updated_at"],
        )

    def set_pending_prompt(
        self,
        channel_id: str,
        thread_ts: str,
        prompt: str | None,
    ) -> ThreadPreference:
        """Store or clear a pending prompt awaiting Google approval (preserving preferred_model)."""
        updated_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO thread_preferences (
                    channel_id, thread_ts, preferred_model, pending_prompt, updated_at
                )
                VALUES (?, ?, NULL, ?, ?)
                ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                    pending_prompt = excluded.pending_prompt,
                    updated_at = excluded.updated_at
                """,
                (channel_id, thread_ts, prompt, updated_at),
            )
            row = conn.execute(
                """
                SELECT channel_id, thread_ts, preferred_model, pending_prompt, updated_at
                FROM thread_preferences
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            ).fetchone()
        return ThreadPreference(
            channel_id=row["channel_id"],
            thread_ts=row["thread_ts"],
            preferred_model=row["preferred_model"],
            pending_prompt=row["pending_prompt"],
            updated_at=row["updated_at"],
        )

    def get_google_allowed(self) -> bool:
        """Return whether the user has explicitly allowed fallback to Google/Gemini models."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM bot_policy WHERE key = 'google_allowed'",
            ).fetchone()
        if row is None:
            return False
        return str(row["value"]).strip().lower() == "true"

    def set_google_allowed(self, allowed: bool) -> None:
        """Persist whether Google/Gemini fallback models are allowed."""
        updated_at = datetime.now(timezone.utc).isoformat()
        val = "true" if allowed else "false"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO bot_policy (key, value, updated_at)
                VALUES ('google_allowed', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (val, updated_at),
            )

    def upsert_quota_watcher(
        self,
        channel_id: str,
        thread_ts: str,
        user_id: str,
        reset_at: str | None,
    ) -> QuotaWatcher:
        """Register or update a thread awaiting Claude quota reset notification."""
        created_at = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO quota_watchers (
                    channel_id, thread_ts, user_id, reset_at, created_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_id, thread_ts) DO UPDATE SET
                    user_id = excluded.user_id,
                    reset_at = excluded.reset_at,
                    created_at = excluded.created_at
                """,
                (channel_id, thread_ts, user_id, reset_at, created_at),
            )
        return QuotaWatcher(
            channel_id=channel_id,
            thread_ts=thread_ts,
            user_id=user_id,
            reset_at=reset_at,
            created_at=created_at,
        )

    def list_quota_watchers(self) -> list[QuotaWatcher]:
        """Return all registered Claude quota reset watchers."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT channel_id, thread_ts, user_id, reset_at, created_at
                FROM quota_watchers
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [
            QuotaWatcher(
                channel_id=row["channel_id"],
                thread_ts=row["thread_ts"],
                user_id=row["user_id"],
                reset_at=row["reset_at"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def delete_quota_watcher(self, channel_id: str, thread_ts: str) -> bool:
        """Delete a registered quota watcher. Returns True if removed."""
        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM quota_watchers
                WHERE channel_id = ? AND thread_ts = ?
                """,
                (channel_id, thread_ts),
            )
        return cursor.rowcount > 0
