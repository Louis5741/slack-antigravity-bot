"""Slack message parsing, author resolution, and incremental thread context loading."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ContextMessage:
    """A single Slack thread message normalized for prompt injection."""

    ts: str
    author: str
    text: str


def ts_to_decimal(ts: str) -> Decimal:
    """Convert a Slack timestamp string (e.g. '1734000000.000100') to Decimal."""
    try:
        return Decimal(str(ts))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def strip_bot_mention(text: str, bot_user_id: str | None) -> str:
    """Remove Slack @bot mentions and normalize surrounding whitespace."""
    if not text:
        return ""
    cleaned = text
    if bot_user_id:
        pattern = re.compile(rf"<@{re.escape(bot_user_id)}(?:\|[^>]+)?>")
        cleaned = pattern.sub("", cleaned)
    # Collapse extra spaces around removed mentions while preserving newlines.
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in cleaned.splitlines()]
    return "\n".join(lines).strip()


class AuthorResolver:
    """Resolves and caches human and bot display names for Slack messages."""

    def __init__(self) -> None:
        self._user_cache: dict[str, str] = {}

    async def resolve_author(self, client: Any, msg: dict[str, Any]) -> str:
        """Determine a human-readable author label for a Slack message."""
        bot_profile = msg.get("bot_profile")
        if isinstance(bot_profile, dict) and bot_profile.get("name"):
            return str(bot_profile["name"])

        if msg.get("bot_id") and msg.get("username"):
            return str(msg["username"])

        user_id = msg.get("user")
        if not user_id:
            return str(msg.get("username") or msg.get("bot_id") or "Unknown")

        if user_id in self._user_cache:
            return self._user_cache[user_id]

        display = user_id
        try:
            resp = await client.users_info(user=user_id)
            user_obj = resp.get("user") if callable(getattr(resp, "get", None)) else None
            if isinstance(user_obj, dict):
                profile = user_obj.get("profile") or {}
                display = (
                    profile.get("display_name")
                    or profile.get("real_name")
                    or user_obj.get("real_name")
                    or user_obj.get("name")
                    or user_id
                )
        except Exception as exc:  # pragma: no cover - defensive Slack API fallback
            logger.debug("Failed to look up user %s: %s", user_id, exc)

        self._user_cache[user_id] = str(display)
        return str(display)


def _extract_message_text(msg: dict[str, Any], bot_user_id: str | None) -> str:
    """Extract readable text (including attached filenames if text is empty)."""
    text = strip_bot_mention(str(msg.get("text") or ""), bot_user_id)
    files = msg.get("files")
    if isinstance(files, list) and files:
        names = [str(f.get("name") or f.get("title") or "file") for f in files if isinstance(f, dict)]
        if names:
            attachment_note = f"[Attached files: {', '.join(names)}]"
            text = f"{text}\n{attachment_note}".strip() if text else attachment_note
    return text


async def collect_thread_context(
    client: Any,
    channel_id: str,
    thread_ts: str,
    current_ts: str,
    bot_user_id: str | None,
    last_seen_ts: str | None,
    author_resolver: AuthorResolver,
    max_messages: int = 30,
) -> list[ContextMessage]:
    """Fetch initial or incremental messages from a Slack thread before `current_ts`.

    When `last_seen_ts` is None (first time Antigravity joins this thread), all
    prior messages in the thread (including Muse's replies) are collected.
    When `last_seen_ts` is set (resuming), only new messages strictly after
    `last_seen_ts` and not sent by Antigravity itself are collected.
    """
    if max_messages <= 0:
        return []

    messages: list[dict[str, Any]] = []
    cursor: str | None = None
    try:
        while True:
            kwargs: dict[str, Any] = {"channel": channel_id, "ts": thread_ts, "limit": 100}
            if cursor:
                kwargs["cursor"] = cursor
            resp = await client.conversations_replies(**kwargs)
            batch = resp.get("messages") or []
            messages.extend(batch)
            meta = resp.get("response_metadata") or {}
            cursor = meta.get("next_cursor") or None
            if not cursor or len(messages) >= 500:
                break
    except Exception as exc:
        logger.warning("Could not fetch thread history for %s/%s: %s", channel_id, thread_ts, exc)
        return []

    current_dec = ts_to_decimal(current_ts)
    last_seen_dec = ts_to_decimal(last_seen_ts) if last_seen_ts else None

    collected: list[ContextMessage] = []
    for msg in messages:
        msg_ts = str(msg.get("ts") or "")
        if not msg_ts:
            continue
        msg_dec = ts_to_decimal(msg_ts)
        if msg_dec >= current_dec:
            continue

        if last_seen_dec is not None:
            if msg_dec <= last_seen_dec:
                continue
            if bot_user_id and msg.get("user") == bot_user_id:
                continue

        text = _extract_message_text(msg, bot_user_id)
        if not text:
            continue

        author = await author_resolver.resolve_author(client, msg)
        collected.append(ContextMessage(ts=msg_ts, author=author, text=text))

    if len(collected) > max_messages:
        collected = collected[-max_messages:]
    return collected


def build_prompt(
    user_prompt: str,
    context_messages: list[ContextMessage],
    is_resuming: bool,
) -> str:
    """Format thread context (if any) together with the user's current request."""
    if not context_messages:
        return user_prompt

    header = (
        "[New Slack Thread Messages Since Your Last Reply]"
        if is_resuming
        else "[Slack Thread Context Before This Request]"
    )
    lines = [header]
    for item in context_messages:
        lines.append(f"- [{item.author}]: {item.text}")
    lines.append("")
    lines.append("[Current User Request]")
    lines.append(user_prompt)
    return "\n".join(lines)
