"""Slack Bolt Socket Mode bot bridging Slack threads to Antigravity CLI."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import inspect
import logging
import re
import time
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from .agy_runner import (
    AgyResult,
    AgyRunner,
    QuotaSnapshot,
    StreamProgress,
    format_reset_time_taipei,
    looks_like_quota_error,
)
from .config import BotConfig, is_claude_model, is_google_model
from .formatting import (
    make_preview_summary,
    should_upload_as_file,
    split_slack_message,
)
from .model_router import choose_claude_model
from .muse_trigger import MuseTrigger, MuseTriggerRequest
from .slack_context import (
    AuthorResolver,
    build_prompt,
    collect_thread_context,
    strip_bot_mention,
    ts_to_decimal,
)
from .state_store import StateStore

logger = logging.getLogger(__name__)

_ALLOWED_SUBTYPES = {None, "file_share"}
_USAGE_CACHE_TTL_SECONDS = 60.0
_PROGRESS_UPDATE_INTERVAL_SECONDS = 2.5


def _slack_get(resp: Any, key: str) -> Any:
    """Safely read a key from a dict or Slack SDK AsyncSlackResponse object."""
    if resp is None:
        return None
    getter = getattr(resp, "get", None)
    if callable(getter):
        return getter(key)
    return None

_STEP_LABELS = {
    "init": "正在啟動工作階段",
    "user_input": "已送出提示詞，模型思考中",
    "agent_response": "正在產生回覆",
    "tool_call": "正在執行工具",
    "command_run": "正在執行指令",
}


def _build_progress_blocks(
    status_text: str,
    channel_id: str,
    thread_ts: str,
) -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": status_text},
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "⏹️ 中止任務"},
                    "style": "danger",
                    "action_id": "stop_run",
                    "value": f"{channel_id}|{thread_ts}",
                }
            ],
        },
    ]


def _build_google_approval_blocks(
    alert_text: str,
    channel_id: str,
    thread_ts: str,
    reset_iso: str | None,
) -> list[dict[str, Any]]:
    return [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": alert_text},
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "✅ 僅這次用 Google"},
                    "style": "primary",
                    "action_id": "allow_google_once",
                    "value": f"{channel_id}|{thread_ts}",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "🔓 允許備援用 Google"},
                    "action_id": "allow_google_persist",
                    "value": f"{channel_id}|{thread_ts}",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "⏰ 等重置通知我"},
                    "action_id": "wait_claude_reset",
                    "value": f"{channel_id}|{thread_ts}|{reset_iso or ''}",
                },
            ],
        },
    ]


def _build_quota_recovered_blocks(
    text: str,
    channel_id: str,
    thread_ts: str,
    has_pending: bool,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text},
        }
    ]
    if has_pending:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "▶️ 立即執行剛才暫停的任務"},
                        "style": "primary",
                        "action_id": "run_pending_claude",
                        "value": f"{channel_id}|{thread_ts}",
                    }
                ],
            }
        )
    return blocks


@dataclass(frozen=True)
class _PromptAction:
    """Resolved prompt and model override after parsing optional shortcut commands."""

    prompt: str
    override_model: str | None = None
    allow_google_once: bool = False
    discuss_rounds: int = 0


def _parse_discuss_args(
    rest: str,
    default_rounds: int,
    max_rounds: int,
) -> tuple[int, str] | tuple[None, str]:
    """Parse optional single-digit round count prefix for `!discuss`."""
    cleaned = rest.strip()
    match = re.match(r"^(\d)\s+(.+)$", cleaned, flags=re.DOTALL)
    if match:
        count = int(match.group(1))
        topic = match.group(2).strip()
        if 1 <= count <= max_rounds:
            return count, topic
        return (
            None,
            f"討論回合數請設在 1～{max_rounds} 之間（預設 {default_rounds}），"
            "例如：`!discuss 2 題目` 或 `!discuss 3 題目`。",
        )
    return default_rounds, cleaned


def _format_bucket_line(label: str, pct: int | None, reset_time: str | None) -> str:
    if pct is None:
        return f"• {label}：未知"
    reset_text = f"（重置：{format_reset_time_taipei(reset_time)}）" if reset_time else ""
    return f"• {label}：`{pct}%`{reset_text}"


def _format_quota_summary(usage: QuotaSnapshot | None) -> str:
    if usage is None:
        return "_（無法取得 `agy usage` 額度資訊）_"
    lines = ["*Claude（優先使用）*"]
    lines.append(
        _format_bucket_line(
            "5 小時剩餘",
            usage.claude_5h.remaining_pct if usage.claude_5h else None,
            usage.claude_5h.reset_time if usage.claude_5h else None,
        )
    )
    lines.append(
        _format_bucket_line(
            "每週剩餘",
            usage.claude_weekly.remaining_pct if usage.claude_weekly else None,
            usage.claude_weekly.reset_time if usage.claude_weekly else None,
        )
    )
    lines.append("*Google / Gemini（需允許才可用）*")
    lines.append(
        _format_bucket_line(
            "5 小時剩餘",
            usage.gemini_5h.remaining_pct if usage.gemini_5h else None,
            usage.gemini_5h.reset_time if usage.gemini_5h else None,
        )
    )
    lines.append(
        _format_bucket_line(
            "每週剩餘",
            usage.gemini_weekly.remaining_pct if usage.gemini_weekly else None,
            usage.gemini_weekly.reset_time if usage.gemini_weekly else None,
        )
    )
    return "\n".join(lines)


class SlackAgyBot:
    """Coordinates Slack events, security filtering, thread state, and `agy` runs."""

    def __init__(
        self,
        config: BotConfig,
        state_store: StateStore | None = None,
        runner: AgyRunner | None = None,
        app: AsyncApp | None = None,
        author_resolver: AuthorResolver | None = None,
        muse_trigger: MuseTrigger | None = None,
    ) -> None:
        self.config = config
        self.state_store = state_store or StateStore(config.state_db_path)
        self.runner = runner or AgyRunner(config)
        self.author_resolver = author_resolver or AuthorResolver()
        self.muse_trigger = muse_trigger or MuseTrigger(config)
        self.app = app or AsyncApp(token=config.slack_bot_token)
        self._thread_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._active_cancels: dict[tuple[str, str], asyncio.Event] = {}
        self._active_discussions: dict[tuple[str, str], asyncio.Event] = {}
        self._channel_name_cache: dict[str, str | None] = {}
        self._semaphore = asyncio.Semaphore(config.max_concurrent_runs)
        self._bot_user_id: str | None = None
        self._usage_cache: tuple[float, QuotaSnapshot] | None = None
        self._watcher_task: asyncio.Task[None] | None = None

        self._register_handlers()

    async def _get_usage(self, force_refresh: bool = False) -> QuotaSnapshot | None:
        now = time.monotonic()
        if not force_refresh and self._usage_cache is not None:
            cached_at, cached_usage = self._usage_cache
            if now - cached_at < _USAGE_CACHE_TTL_SECONDS:
                return cached_usage

        get_usage_fn = getattr(self.runner, "get_usage", None)
        if not callable(get_usage_fn):
            return None
        try:
            usage = await get_usage_fn()
        except Exception as exc:
            logger.debug("Failed to fetch agy usage: %s", exc)
            return None
        if usage is not None:
            self._usage_cache = (time.monotonic(), usage)
        return usage

    def _build_google_approval_alert(
        self,
        usage: QuotaSnapshot | None,
        reason: str,
    ) -> str:
        lines = [
            f"⚠️ *{reason}*",
            f"目前已鎖定不可自動切換到 Google 模型（`{self.config.google_fallback_model}`），先暫停這則任務並保留內容，等待你的允許。",
            "",
            _format_quota_summary(usage),
            "",
            "*請選擇下一步：*",
            f"• 輸入 `!allow-google`：允許在 Claude 額度用完時改用 `{self.config.google_fallback_model}`，並**立即重跑剛才這則訊息**（Claude 額度恢復後會自動切回 Claude）。",
            "• 輸入 `!allow-google once`：**僅這一次**允許使用 Google 模型跑剛才這則訊息。",
            "• 等 Claude 額度重置後再重傳，或輸入 `!claude-only` 維持嚴格僅用 Claude。",
        ]
        return "\n".join(lines)

    def _get_thread_lock(self, channel_id: str, thread_ts: str) -> asyncio.Lock:
        key = (channel_id, thread_ts)
        lock = self._thread_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._thread_locks[key] = lock
        return lock

    def is_authorized_event(self, event: Mapping[str, Any]) -> bool:
        """Allow only non-bot messages from users listed in ALLOWED_USER_IDS."""
        if event.get("bot_id"):
            return False
        if event.get("subtype") not in _ALLOWED_SUBTYPES:
            return False
        user_id = event.get("user")
        if not isinstance(user_id, str) or user_id not in self.config.allowed_user_ids:
            return False
        return True

    def _register_handlers(self) -> None:
        @self.app.event("app_mention")
        async def _on_app_mention(event: dict[str, Any], client: Any) -> None:
            await self.handle_message_event(event, client)

        @self.app.event("message")
        async def _on_message(event: dict[str, Any], client: Any) -> None:
            # Channel messages are handled exclusively via `app_mention` to avoid duplicates.
            if event.get("channel_type") != "im":
                return
            await self.handle_message_event(event, client)

        @self.app.action("stop_run")
        async def _on_stop_run(ack: Any, body: dict[str, Any], client: Any) -> None:
            await ack()
            await self.handle_stop_action(body, client)

        @self.app.action("allow_google_once")
        async def _on_allow_google_once(ack: Any, body: dict[str, Any], client: Any) -> None:
            await ack()
            await self.handle_allow_google_action(body, client, persistent=False)

        @self.app.action("allow_google_persist")
        async def _on_allow_google_persist(ack: Any, body: dict[str, Any], client: Any) -> None:
            await ack()
            await self.handle_allow_google_action(body, client, persistent=True)

        @self.app.action("wait_claude_reset")
        async def _on_wait_reset(ack: Any, body: dict[str, Any], client: Any) -> None:
            await ack()
            await self.handle_wait_reset_action(body, client)

        @self.app.action("run_pending_claude")
        async def _on_run_pending_claude(ack: Any, body: dict[str, Any], client: Any) -> None:
            await ack()
            await self.handle_run_pending_claude_action(body, client)

    async def _ensure_bot_user_id(self, client: Any) -> str | None:
        if self._bot_user_id is not None:
            return self._bot_user_id
        try:
            auth = await client.auth_test()
            uid = _slack_get(auth, "user_id")
            if uid:
                self._bot_user_id = str(uid)
        except Exception as exc:
            logger.debug("auth_test failed while resolving bot_user_id: %s", exc)
        return self._bot_user_id

    async def _safe_react(
        self,
        client: Any,
        action: str,
        channel_id: str,
        timestamp: str,
        emoji: str,
    ) -> None:
        try:
            method = (
                client.reactions_add
                if action == "add"
                else client.reactions_remove
            )
            await method(channel=channel_id, timestamp=timestamp, name=emoji)
        except Exception as exc:
            logger.debug("Reaction %s (%s) ignored: %s", action, emoji, exc)

    def _effective_thread_model_label(self, channel_id: str, thread_ts: str) -> str:
        pref = self.state_store.get_thread_preference(channel_id, thread_ts)
        if pref and pref.preferred_model:
            if pref.preferred_model == "auto":
                return f"auto（{self.config.claude_sonnet_model} / {self.config.claude_opus_model}）"
            return pref.preferred_model
        if self.config.agy_routing_mode == "auto":
            return f"auto（{self.config.claude_sonnet_model} / {self.config.claude_opus_model}）"
        return self.config.default_model

    def _resolve_target_model(
        self,
        prompt: str,
        channel_id: str,
        thread_ts: str,
        override_model: str | None,
    ) -> tuple[str, str | None]:
        """Return (model_slug, routing_reason_if_auto_escalated)."""
        if override_model:
            return override_model, None
        pref = self.state_store.get_thread_preference(channel_id, thread_ts)
        preferred = pref.preferred_model if pref and pref.preferred_model else None
        if preferred == "auto":
            chosen, reason = choose_claude_model(
                prompt,
                self.config.claude_sonnet_model,
                self.config.claude_opus_model,
            )
            return chosen, reason
        if preferred is not None:
            return preferred, None
        if self.config.agy_routing_mode == "auto":
            chosen, reason = choose_claude_model(
                prompt,
                self.config.claude_sonnet_model,
                self.config.claude_opus_model,
            )
            return chosen, reason
        return self.config.default_model, None

    def _runner_supports_streaming(self) -> bool:
        try:
            params = inspect.signature(self.runner.run).parameters
        except (TypeError, ValueError):
            return False
        return "on_progress" in params and "cancel_event" in params

    async def _safe_chat_update(
        self,
        client: Any,
        channel_id: str,
        ts: str,
        text: str,
        blocks: list[dict[str, Any]] | None = None,
    ) -> bool:
        update_fn = getattr(client, "chat_update", None)
        if not callable(update_fn):
            return False
        kwargs: dict[str, Any] = {
            "channel": channel_id,
            "ts": ts,
            "text": text,
        }
        if blocks is not None:
            kwargs["blocks"] = blocks
        try:
            await update_fn(**kwargs)
            return True
        except Exception as exc:
            logger.warning("chat_update failed for %s/%s: %s", channel_id, ts, exc)
            return False

    def _extract_action_context(
        self,
        body: Mapping[str, Any],
    ) -> tuple[str, str, str, str, str]:
        """Extract (user_id, channel_id, thread_ts, message_ts, value) from a Block Kit action."""
        user_obj = body.get("user") or {}
        user_id = str(user_obj.get("id") or "")
        actions = body.get("actions") or []
        first_action = actions[0] if isinstance(actions, list) and actions else {}
        value = str(first_action.get("value") or "") if isinstance(first_action, dict) else ""

        channel_obj = body.get("channel") or {}
        message_obj = body.get("message") or {}
        container_obj = body.get("container") or {}

        channel_id = str(
            channel_obj.get("id")
            or container_obj.get("channel_id")
            or ""
        )
        message_ts = str(
            message_obj.get("ts")
            or container_obj.get("message_ts")
            or ""
        )
        thread_ts = str(
            message_obj.get("thread_ts")
            or container_obj.get("thread_ts")
            or message_ts
        )

        if value:
            parts = value.split("|")
            if len(parts) >= 2:
                if parts[0]:
                    channel_id = parts[0]
                if parts[1]:
                    thread_ts = parts[1]

        return user_id, channel_id, thread_ts, message_ts, value

    async def handle_stop_action(self, body: Mapping[str, Any], client: Any) -> None:
        """Handle clicking the [中止任務] button on a progress card."""
        user_id, channel_id, thread_ts, message_ts, _ = self._extract_action_context(body)
        if user_id not in self.config.allowed_user_ids:
            logger.warning("Ignored unauthorized stop_run action from user=%s", user_id)
            return
        if not channel_id or not thread_ts:
            return

        key = (channel_id, thread_ts)
        cancel_event = self._active_cancels.get(key)
        discuss_cancel = self._active_discussions.get(key)
        if cancel_event is not None or discuss_cancel is not None:
            if cancel_event is not None:
                cancel_event.set()
            if discuss_cancel is not None:
                discuss_cancel.set()
            if message_ts:
                await self._safe_chat_update(
                    client,
                    channel_id,
                    message_ts,
                    "⏹️ 正在中止這個任務…",
                    blocks=[],
                )
        elif message_ts:
            await self._safe_chat_update(
                client,
                channel_id,
                message_ts,
                "這個任務已經結束。",
                blocks=[],
            )

    async def handle_allow_google_action(
        self,
        body: Mapping[str, Any],
        client: Any,
        persistent: bool,
    ) -> None:
        """Handle clicking [僅這次用 Google] or [允許備援用 Google]."""
        user_id, channel_id, thread_ts, message_ts, _ = self._extract_action_context(body)
        if user_id not in self.config.allowed_user_ids:
            logger.warning("Ignored unauthorized allow_google action from user=%s", user_id)
            return
        if not channel_id or not thread_ts:
            return

        if persistent:
            self.state_store.set_google_allowed(True)
            status_msg = (
                f"✅ 已允許在 Claude 額度用完時改用 `{self.config.google_fallback_model}`"
                "（Claude 額度恢復後會自動切回 Claude）。"
            )
        else:
            status_msg = f"✅ 已授權這一次使用 Google 模型 `{self.config.google_fallback_model}`。"

        if message_ts:
            await self._safe_chat_update(client, channel_id, message_ts, status_msg, blocks=[])

        pref = self.state_store.get_thread_preference(channel_id, thread_ts)
        if pref and pref.pending_prompt:
            pending = pref.pending_prompt
            self.state_store.set_pending_prompt(channel_id, thread_ts, None)
            self.state_store.delete_quota_watcher(channel_id, thread_ts)
            await self._run_prompt_in_thread(
                prompt=pending,
                channel_id=channel_id,
                thread_ts=thread_ts,
                event_ts=message_ts or thread_ts,
                user_id=user_id,
                client=client,
                override_model=self.config.google_fallback_model,
                allow_google_once=True,
                context_before_ts=f"{time.time():.6f}",
            )
        elif not persistent:
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="目前沒有待執行的暫停任務；若要單次指定 Google 模型，可用 `!allow-google once <問題>`。",
            )

    async def handle_wait_reset_action(self, body: Mapping[str, Any], client: Any) -> None:
        """Handle clicking [等重置通知我]."""
        user_id, channel_id, thread_ts, message_ts, value = self._extract_action_context(body)
        if user_id not in self.config.allowed_user_ids:
            logger.warning("Ignored unauthorized wait_claude_reset action from user=%s", user_id)
            return
        if not channel_id or not thread_ts:
            return

        parts = value.split("|")
        reset_iso = parts[2] if len(parts) >= 3 and parts[2] else None
        self.state_store.upsert_quota_watcher(channel_id, thread_ts, user_id, reset_iso)
        reset_display = format_reset_time_taipei(reset_iso) if reset_iso else "下次重置時間"
        msg = (
            f"⏰ 已設定提醒！我會持續檢查 Claude 額度（預計重置：{reset_display}），"
            "一旦恢復就會在這個 Thread 通知你。"
        )
        if message_ts:
            await self._safe_chat_update(client, channel_id, message_ts, msg, blocks=[])
        else:
            await client.chat_postMessage(channel=channel_id, thread_ts=thread_ts, text=msg)

    async def handle_run_pending_claude_action(
        self,
        body: Mapping[str, Any],
        client: Any,
    ) -> None:
        """Handle clicking [立即執行剛才暫停的任務] after Claude quota recovers."""
        user_id, channel_id, thread_ts, message_ts, _ = self._extract_action_context(body)
        if user_id not in self.config.allowed_user_ids:
            logger.warning("Ignored unauthorized run_pending_claude action from user=%s", user_id)
            return
        if not channel_id or not thread_ts:
            return

        if message_ts:
            await self._safe_chat_update(
                client,
                channel_id,
                message_ts,
                "▶️ 已收到，正在以 Claude 重新執行剛才暫停的任務…",
                blocks=[],
            )

        pref = self.state_store.get_thread_preference(channel_id, thread_ts)
        if not (pref and pref.pending_prompt):
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="這個 Thread 目前沒有待執行的暫停任務。",
            )
            return

        pending = pref.pending_prompt
        self.state_store.set_pending_prompt(channel_id, thread_ts, None)
        await self._run_prompt_in_thread(
            prompt=pending,
            channel_id=channel_id,
            thread_ts=thread_ts,
            event_ts=message_ts or thread_ts,
            user_id=user_id,
            client=client,
            context_before_ts=f"{time.time():.6f}",
        )

    async def check_quota_watchers_once(self, client: Any) -> int:
        """Check registered quota watchers and notify Slack threads when Claude recovers."""
        watchers = self.state_store.list_quota_watchers()
        if not watchers:
            return 0

        usage = await self._get_usage(force_refresh=True)
        if usage is None or usage.claude_exhausted:
            return 0

        notified = 0
        c5 = f"{usage.claude_5h.remaining_pct}%" if usage.claude_5h else "?"
        cw = f"{usage.claude_weekly.remaining_pct}%" if usage.claude_weekly else "?"
        for watcher in watchers:
            pref = self.state_store.get_thread_preference(
                watcher.channel_id,
                watcher.thread_ts,
            )
            has_pending = bool(pref and pref.pending_prompt)
            mention = f"<@{watcher.user_id}> " if watcher.user_id else ""
            text = (
                f"{mention}🎉 *Antigravity Claude 額度已恢復！*（5h `{c5}` / 每週 `{cw}`）"
            )
            if has_pending:
                text += "\n點擊下方按鈕即可立即以 Claude 繼續執行剛才暫停的任務。"
            blocks = _build_quota_recovered_blocks(
                text=text,
                channel_id=watcher.channel_id,
                thread_ts=watcher.thread_ts,
                has_pending=has_pending,
            )
            try:
                await client.chat_postMessage(
                    channel=watcher.channel_id,
                    thread_ts=watcher.thread_ts,
                    text=text,
                    blocks=blocks,
                )
                self.state_store.delete_quota_watcher(
                    watcher.channel_id,
                    watcher.thread_ts,
                )
                notified += 1
            except Exception as exc:
                logger.warning(
                    "Failed to notify quota recovery for %s/%s: %s",
                    watcher.channel_id,
                    watcher.thread_ts,
                    exc,
                )
        return notified

    async def _quota_watcher_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.quota_watch_interval_seconds)
            try:
                await self.check_quota_watchers_once(self.app.client)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Quota watcher loop iteration failed: %s", exc)

    async def _resolve_channel_name(self, client: Any, channel_id: str) -> str | None:
        if channel_id in self._channel_name_cache:
            return self._channel_name_cache[channel_id]

        name: str | None = None
        conv_info_fn = getattr(client, "conversations_info", None)
        if callable(conv_info_fn):
            try:
                resp = await conv_info_fn(channel=channel_id)
                channel_obj = _slack_get(resp, "channel")
                if isinstance(channel_obj, Mapping):
                    raw_name = channel_obj.get("name")
                    if raw_name:
                        name = str(raw_name).strip().lstrip("#") or None
            except Exception as exc:
                logger.debug("Could not resolve channel name for %s: %s", channel_id, exc)

        if not name and self.config.muse_default_channel_name:
            name = self.config.muse_default_channel_name.strip().lstrip("#") or None
        self._channel_name_cache[channel_id] = name
        return name

    async def _resolve_permalink(
        self,
        client: Any,
        channel_id: str,
        message_ts: str,
    ) -> str | None:
        permalink_fn = getattr(client, "chat_getPermalink", None)
        if not callable(permalink_fn):
            return None
        try:
            resp = await permalink_fn(channel=channel_id, message_ts=message_ts)
            raw = _slack_get(resp, "permalink")
            return str(raw) if raw else None
        except Exception as exc:
            logger.debug("Could not resolve permalink for %s/%s: %s", channel_id, message_ts, exc)
            return None

    def _muse_not_configured_hint(self) -> str:
        return "\n".join(
            [
                "尚未設定 **Muse Mail 喚醒** 功能，請先在 `.env` 設定後重啟 Bot：",
                "• `MUSE_EMAIL_TO=你的@muse.ai`",
                "• 方式一（**推薦，GCP `e2-micro` 不會被擋 SMTP**）：設定 `MUSE_WEBHOOK_URL` 與 `MUSE_WEBHOOK_SECRET`（使用 `deploy/muse_mail_bridge.gs` 部署 Google Apps Script Web App）。",
                "• 方式二（SMTP 備援）：設定 `MUSE_SMTP_HOST`、`MUSE_SMTP_USER`、`MUSE_SMTP_PASSWORD`。",
            ]
        )

    async def _trigger_muse_in_thread(
        self,
        instruction: str,
        channel_id: str,
        thread_ts: str,
        event_ts: str,
        client: Any,
        *,
        react: bool = True,
        context_before_ts: str | None = None,
        status_prefix: str | None = None,
        with_stop_button: bool = False,
    ) -> tuple[bool, str | None]:
        if not self.muse_trigger.enabled:
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=self._muse_not_configured_hint(),
            )
            return False, None

        if react and event_ts:
            await self._safe_react(client, "add", channel_id, event_ts, "eyes")

        channel_name = await self._resolve_channel_name(client, channel_id)
        permalink = await self._resolve_permalink(client, channel_id, thread_ts)
        bot_user_id = await self._ensure_bot_user_id(client)
        context_messages = await collect_thread_context(
            client=client,
            channel_id=channel_id,
            thread_ts=thread_ts,
            current_ts=context_before_ts or event_ts or thread_ts,
            bot_user_id=bot_user_id,
            last_seen_ts=None,
            author_resolver=self.author_resolver,
            max_messages=6,
        )
        context_snippet = "\n".join(
            f"- [{item.author}]: {item.text}" for item in context_messages
        )

        result = await self.muse_trigger.send(
            MuseTriggerRequest(
                channel_id=channel_id,
                thread_ts=thread_ts,
                instruction=instruction,
                channel_name=channel_name,
                permalink=permalink,
                context_snippet=context_snippet or None,
            )
        )
        if result.ok:
            preview = " ".join(instruction.split())
            if len(preview) > 120:
                preview = f"{preview[:120]}…"
            prefix = status_prefix or ""
            msg_text = (
                f"{prefix}📨 已透過 Muse Mail 喚醒 Muse（`{result.transport}` → `{result.recipient}`）\n"
                f"• 指令：`{preview}`\n"
                "• 預計 15～40 秒內 Muse 會直接回覆在這個 Thread。"
            )
            post_kwargs: dict[str, Any] = {
                "channel": channel_id,
                "thread_ts": thread_ts,
                "text": msg_text,
            }
            if with_stop_button and callable(getattr(client, "chat_update", None)):
                post_kwargs["blocks"] = _build_progress_blocks(msg_text, channel_id, thread_ts)
            resp = await client.chat_postMessage(**post_kwargs)
            ts_val = _slack_get(resp, "ts")
            if react and event_ts:
                await self._safe_react(client, "remove", channel_id, event_ts, "eyes")
                await self._safe_react(client, "add", channel_id, event_ts, "white_check_mark")
            return True, str(ts_val) if ts_val else None

        await client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text=f"❌ 喚醒 Muse 失敗（`{result.transport}`）：`{result.error or '未知錯誤'}`",
        )
        if react and event_ts:
            await self._safe_react(client, "remove", channel_id, event_ts, "eyes")
            await self._safe_react(client, "add", channel_id, event_ts, "x")
        return False, None

    async def _latest_thread_ts(
        self,
        client: Any,
        channel_id: str,
        thread_ts: str,
        fallback_ts: str,
    ) -> str:
        try:
            resp = await client.conversations_replies(
                channel=channel_id,
                ts=thread_ts,
                limit=100,
            )
            messages = _slack_get(resp, "messages") or []
            best_ts = fallback_ts
            best_dec = ts_to_decimal(fallback_ts)
            for msg in messages:
                msg_ts = str(msg.get("ts") or "")
                if not msg_ts:
                    continue
                msg_dec = ts_to_decimal(msg_ts)
                if msg_dec > best_dec:
                    best_dec = msg_dec
                    best_ts = msg_ts
            return best_ts
        except Exception as exc:
            logger.debug("Could not fetch latest thread ts for %s/%s: %s", channel_id, thread_ts, exc)
            return fallback_ts

    def _is_muse_reply_message(
        self,
        msg: Mapping[str, Any],
        bot_user_id: str | None,
    ) -> bool:
        text = str(msg.get("text") or "").strip()
        files = msg.get("files")
        if not text and not files:
            return False
        msg_user = msg.get("user")
        if bot_user_id and msg_user == bot_user_id:
            return False
        if self.config.muse_slack_user_id:
            return msg_user == self.config.muse_slack_user_id
        return msg_user not in self.config.allowed_user_ids

    async def _wait_for_muse_reply(
        self,
        client: Any,
        channel_id: str,
        thread_ts: str,
        after_ts: str,
        bot_user_id: str | None,
        cancel_event: asyncio.Event,
    ) -> tuple[str | None, bool]:
        after_dec = ts_to_decimal(after_ts)
        deadline = time.monotonic() + self.config.discuss_muse_wait_timeout_seconds

        def _find_latest_muse_ts(messages: list[dict[str, Any]]) -> str | None:
            latest_ts: str | None = None
            latest_dec = after_dec
            for msg in messages:
                msg_ts = str(msg.get("ts") or "")
                if not msg_ts:
                    continue
                msg_dec = ts_to_decimal(msg_ts)
                if msg_dec <= after_dec:
                    continue
                if not self._is_muse_reply_message(msg, bot_user_id):
                    continue
                if latest_ts is None or msg_dec > latest_dec:
                    latest_dec = msg_dec
                    latest_ts = msg_ts
            return latest_ts

        while True:
            if cancel_event.is_set():
                return None, True

            try:
                resp = await client.conversations_replies(
                    channel=channel_id,
                    ts=thread_ts,
                    limit=100,
                )
                messages = _slack_get(resp, "messages") or []
                found_ts = _find_latest_muse_ts(messages)
            except Exception as exc:
                logger.debug("Polling Muse reply failed in %s/%s: %s", channel_id, thread_ts, exc)
                found_ts = None

            if found_ts is not None:
                if self.config.discuss_muse_settle_seconds > 0:
                    try:
                        await asyncio.wait_for(
                            cancel_event.wait(),
                            timeout=self.config.discuss_muse_settle_seconds,
                        )
                        return None, True
                    except asyncio.TimeoutError:
                        pass
                    try:
                        resp = await client.conversations_replies(
                            channel=channel_id,
                            ts=thread_ts,
                            limit=100,
                        )
                        messages = _slack_get(resp, "messages") or []
                        settled_ts = _find_latest_muse_ts(messages)
                        if settled_ts is not None:
                            found_ts = settled_ts
                    except Exception as exc:
                        logger.debug("Final Muse reply fetch failed in %s/%s: %s", channel_id, thread_ts, exc)
                return found_ts, False

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, False

            try:
                await asyncio.wait_for(
                    cancel_event.wait(),
                    timeout=min(self.config.discuss_poll_interval_seconds, remaining),
                )
                return None, True
            except asyncio.TimeoutError:
                continue

    async def _run_discuss_session(
        self,
        topic: str,
        rounds: int,
        channel_id: str,
        thread_ts: str,
        event_ts: str,
        user_id: str,
        client: Any,
    ) -> None:
        key = (channel_id, thread_ts)
        if key in self._active_discussions:
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="這個 Thread 目前已經有一場進行中的雙 AI 討論（可先輸入 `!stop` 中止）。",
            )
            return

        discuss_cancel = asyncio.Event()
        self._active_discussions[key] = discuss_cancel
        bot_user_id = await self._ensure_bot_user_id(client)
        await self._safe_react(client, "add", channel_id, event_ts, "eyes")
        final_emoji = "white_check_mark"
        next_context_before_ts: str | None = None

        try:
            for round_idx in range(1, rounds + 1):
                if round_idx == 1:
                    agy_prompt = (
                        f"【雙 AI 討論｜第 1/{rounds} 回合：Antigravity 初始觀點】\n"
                        f"題目：{topic}\n\n"
                        "請提出你結構化的分析、具體方案與取捨理由，供接下來的交叉討論使用。"
                    )
                else:
                    agy_prompt = (
                        f"【雙 AI 討論｜第 {round_idx}/{rounds} 回合：回應 Muse 質疑並深化修正】\n"
                        f"原題目：{topic}\n\n"
                        "請仔細閱讀上方 Thread 中 Muse 剛才的回覆：\n"
                        "1. 指出哪些質疑或盲點有道理，並直接修正／強化方案。\n"
                        "2. 若有你不同意的論點，提出具體理由或反證。\n"
                        "3. 聚焦剩餘關鍵分歧，不要重複雙方已經達成共識的部分。"
                    )

                ok = await self._run_prompt_in_thread(
                    prompt=agy_prompt,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    event_ts=event_ts,
                    user_id=user_id,
                    client=client,
                    context_before_ts=next_context_before_ts,
                    react=False,
                )
                if discuss_cancel.is_set():
                    final_emoji = "octagonal_sign"
                    await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text="⏹️ 已中止雙 AI 討論。",
                    )
                    return
                if not ok:
                    final_emoji = "warning"
                    return

                latest_before_muse = await self._latest_thread_ts(
                    client,
                    channel_id,
                    thread_ts,
                    event_ts,
                )
                muse_context_before = str(ts_to_decimal(latest_before_muse) + Decimal("0.000001"))

                if round_idx == 1:
                    muse_instruction = (
                        f"!critique 【雙 AI 討論 第 1/{rounds} 回合】"
                        f"請先閱讀剛才 Antigravity 在這個 Thread 針對「{topic[:120]}」的提案，"
                        "指出其中最關鍵的 3～5 個盲點、風險或不同觀點，並提出替代思路。"
                    )
                elif round_idx < rounds:
                    muse_instruction = (
                        f"!critique 【雙 AI 討論 第 {round_idx}/{rounds} 回合】"
                        "請閱讀 Antigravity 剛才針對你質疑所做的回應與修正，"
                        "指出哪些問題已解決、哪些關鍵漏洞仍未解決或出現新風險，聚焦尚未收斂的核心分歧。"
                    )
                else:
                    muse_instruction = (
                        f"!critique 【雙 AI 討論 第 {round_idx}/{rounds} 回合（Muse 最終檢核）】"
                        "請閱讀 Antigravity 最新修正方案，確認目前方案是否仍有致命風險，"
                        "並給出你的最終立場與補充建議，接著將由 Antigravity 做最終結案總結。"
                    )

                wake_ok, wait_card_ts = await self._trigger_muse_in_thread(
                    instruction=muse_instruction,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    event_ts=event_ts,
                    client=client,
                    react=False,
                    context_before_ts=muse_context_before,
                    status_prefix=f"💬 雙 AI 討論（第 {round_idx}/{rounds} 回合）｜",
                    with_stop_button=True,
                )
                if not wake_ok:
                    final_emoji = "x"
                    return

                muse_reply_ts, cancelled = await self._wait_for_muse_reply(
                    client=client,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    after_ts=latest_before_muse,
                    bot_user_id=bot_user_id,
                    cancel_event=discuss_cancel,
                )
                if cancelled:
                    final_emoji = "octagonal_sign"
                    cancel_text = f"⏹️ 已中止雙 AI 討論（於第 {round_idx}/{rounds} 回合等待 Muse 時中止）。"
                    if not (
                        wait_card_ts
                        and await self._safe_chat_update(
                            client,
                            channel_id,
                            wait_card_ts,
                            cancel_text,
                            blocks=[],
                        )
                    ):
                        await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=cancel_text,
                        )
                    return

                if muse_reply_ts is None:
                    final_emoji = "warning"
                    timeout_text = (
                        f"⏰ 等待 Muse 第 {round_idx}/{rounds} 回合回覆逾時"
                        f"（超過 {self.config.discuss_muse_wait_timeout_seconds} 秒），已結束自動接力。"
                        "若 Muse 稍後回覆，你隨時可以直接 `@Antigravity` 繼續。"
                    )
                    if not (
                        wait_card_ts
                        and await self._safe_chat_update(
                            client,
                            channel_id,
                            wait_card_ts,
                            timeout_text,
                            blocks=[],
                        )
                    ):
                        await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=timeout_text,
                        )
                    return

                if wait_card_ts:
                    await self._safe_chat_update(
                        client,
                        channel_id,
                        wait_card_ts,
                        f"✅ 已收到 Muse 第 {round_idx}/{rounds} 回合回覆，Antigravity 接續中…",
                        blocks=[],
                    )
                next_context_before_ts = str(ts_to_decimal(muse_reply_ts) + Decimal("0.000001"))

            synthesis_prompt = (
                "【雙 AI 討論｜最終收斂結論】\n"
                f"原題目：{topic}\n\n"
                f"已完成 {rounds} 回合的 Antigravity × Muse 交叉討論。"
                "請整合這個 Thread 中雙方的觀點，輸出一份精簡、可執行的最終結案報告：\n"
                "1. **最終推薦方案**\n"
                "2. **採納的 Muse 關鍵建議**\n"
                "3. **仍需注意的風險與取捨**\n"
                "4. **具體下一步行動清單**"
            )
            final_ok = await self._run_prompt_in_thread(
                prompt=synthesis_prompt,
                channel_id=channel_id,
                thread_ts=thread_ts,
                event_ts=event_ts,
                user_id=user_id,
                client=client,
                context_before_ts=next_context_before_ts,
                react=False,
            )
            if not final_ok:
                final_emoji = "warning"
        except Exception as exc:
            final_emoji = "x"
            logger.exception("Unhandled error during discuss session in %s/%s", channel_id, thread_ts)
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=f"❌ 雙 AI 討論發生未預期錯誤：`{exc}`",
            )
        finally:
            self._active_discussions.pop(key, None)
            await self._safe_react(client, "remove", channel_id, event_ts, "eyes")
            await self._safe_react(client, "add", channel_id, event_ts, final_emoji)

    async def _handle_meta_command(
        self,
        command: str,
        channel_id: str,
        thread_ts: str,
        client: Any,
        event_ts: str = "",
    ) -> tuple[bool, _PromptAction | None]:
        raw = command.strip()
        parts = raw.split(maxsplit=1)
        head = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if head == "!help" and not rest:
            lines = [
                "*Antigravity Bot 常用指令*",
                "• `!status`：查看 Bot、模型、額度、Thread ID 與 Muse 喚醒狀態",
                "• `!usage`：即時查詢 Claude / Gemini 剩餘額度",
                "• `!auto` / `!sonnet` / `!opus`：切換這個 Thread 的模型（後方可接問題單次使用）",
                "• `!model [模型名稱|default]`：查看或指定模型",
                "• `!allow-google [once <問題>]` / `!claude-only`：管理 Google 備援模型權限",
                "• `!stop`：中止這個 Thread 執行中的任務",
                "• `!reset`（或 `!new`）：清除這個 Thread 的對話記憶",
                "",
                "*Meta Muse 協作喚醒（需設定 Muse Mail）*",
                "• `!muse <指令或問題>`：透過 Muse Mail 喚醒 Muse 並要求回覆在這個 Thread",
                "• `!muse !status` / `!muse !critique`：轉交 `slack-commands` 指令給 Muse",
                "• `!discuss [2|3] <題目>`：Antigravity × Muse 自動來回交叉討論（預設 2 回合，最多 3 回合，可用 `!stop` 中止）",
            ]
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="\n".join(lines),
            )
            return True, None

        if head == "!muse":
            instruction = rest or "請讀取這個 Slack Thread 的最新對話並回覆你的觀點。"
            await self._trigger_muse_in_thread(
                instruction=instruction,
                channel_id=channel_id,
                thread_ts=thread_ts,
                event_ts=event_ts,
                client=client,
                react=True,
            )
            return True, None

        if head == "!discuss":
            if not rest:
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=(
                        f"請在 `!discuss` 後面輸入要討論的題目（預設 {self.config.discuss_default_rounds} 回合，"
                        f"最多 {self.config.discuss_max_rounds} 回合，例如：`!discuss 3 題目`）。"
                    ),
                )
                return True, None
            if not self.muse_trigger.enabled:
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=self._muse_not_configured_hint(),
                )
                return True, None
            if (channel_id, thread_ts) in self._active_discussions:
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text="這個 Thread 目前已經有一場進行中的雙 AI 討論（可先輸入 `!stop` 中止）。",
                )
                return True, None
            rounds_or_none, topic_or_err = _parse_discuss_args(
                rest,
                self.config.discuss_default_rounds,
                self.config.discuss_max_rounds,
            )
            if rounds_or_none is None:
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=topic_or_err,
                )
                return True, None
            return False, _PromptAction(prompt=topic_or_err, discuss_rounds=rounds_or_none)

        if head == "!stop" and not rest:
            key = (channel_id, thread_ts)
            cancel_event = self._active_cancels.get(key)
            discuss_cancel = self._active_discussions.get(key)
            if cancel_event is not None or discuss_cancel is not None:
                if cancel_event is not None:
                    cancel_event.set()
                if discuss_cancel is not None:
                    discuss_cancel.set()
                msg = "⏹️ 正在中止這個 Thread 執行中的任務…"
            else:
                msg = "這個 Thread 目前沒有執行中的任務。"
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=msg,
            )
            return True, None

        if head in {"!reset", "!new"} and not rest:
            deleted = self.state_store.delete_session(channel_id, thread_ts)
            self.state_store.set_pending_prompt(channel_id, thread_ts, None)
            self.state_store.delete_quota_watcher(channel_id, thread_ts)
            msg = (
                "已清除這個 Thread 的 Antigravity 對話記憶，下次提問將開啟全新對話。"
                if deleted
                else "這個 Thread 目前沒有儲存的對話記憶。"
            )
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=msg,
            )
            return True, None

        if head == "!usage" and not rest:
            usage = await self._get_usage(force_refresh=True)
            google_allowed = self.state_store.get_google_allowed()
            policy_label = (
                "已允許（Claude 用完時可暫用 Google）"
                if google_allowed
                else "嚴格限制（僅用 Claude，用完須允許）"
            )
            text = (
                "*Antigravity 帳號額度狀態*\n"
                f"• Google 模型策略：`{policy_label}`\n\n"
                f"{_format_quota_summary(usage)}"
            )
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=text,
            )
            return True, None

        if head == "!auto":
            if rest:
                chosen, _ = choose_claude_model(
                    rest,
                    self.config.claude_sonnet_model,
                    self.config.claude_opus_model,
                )
                return False, _PromptAction(prompt=rest, override_model=chosen)
            self.state_store.set_thread_model(channel_id, thread_ts, "auto")
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=(
                    "已將這個 Thread 設為 **智慧自動分流（`auto`）**：\n"
                    f"• 一般任務 → `{self.config.claude_sonnet_model}`\n"
                    f"• 架構／除錯／長篇複雜任務 → `{self.config.claude_opus_model}`"
                ),
            )
            return True, None

        if head == "!sonnet":
            if rest:
                return False, _PromptAction(
                    prompt=rest,
                    override_model=self.config.claude_sonnet_model,
                )
            self.state_store.set_thread_model(
                channel_id,
                thread_ts,
                self.config.claude_sonnet_model,
            )
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=f"已將這個 Thread 切換為 Sonnet：`{self.config.claude_sonnet_model}`",
            )
            return True, None

        if head == "!opus":
            if rest:
                return False, _PromptAction(
                    prompt=rest,
                    override_model=self.config.claude_opus_model,
                )
            self.state_store.set_thread_model(
                channel_id,
                thread_ts,
                self.config.claude_opus_model,
            )
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=f"已將這個 Thread 切換為 Opus：`{self.config.claude_opus_model}`",
            )
            return True, None

        if head == "!model":
            if not rest:
                current = self._effective_thread_model_label(channel_id, thread_ts)
                lines = [
                    "*Thread 模型設定*",
                    f"• 目前模式／模型：`{current}`",
                    f"• 預設 Sonnet（`!sonnet`）：`{self.config.claude_sonnet_model}`",
                    f"• 搭配 Opus（`!opus`）：`{self.config.claude_opus_model}`",
                    f"• 備援 Google（需允許）：`{self.config.google_fallback_model}`",
                    "• 切換方式：`!auto`、`!sonnet`、`!opus`、`!model <模型名稱>`、`!model default`",
                ]
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text="\n".join(lines),
                )
                return True, None

            normalized_arg = rest.strip()
            if normalized_arg.lower() in {"default", "reset"}:
                self.state_store.set_thread_model(channel_id, thread_ts, None)
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=f"已將這個 Thread 還原為預設模式（`{self.config.agy_routing_mode}`）。",
                )
                return True, None

            if (
                is_google_model(normalized_arg)
                and self.config.require_google_approval
                and not self.state_store.get_google_allowed()
            ):
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=(
                        f"⛔ 目前尚未允許使用 Google 模型（`{normalized_arg}`）。\n"
                        "若確認要放行 Google 模型，請先輸入 `!allow-google`。"
                    ),
                )
                return True, None

            self.state_store.set_thread_model(channel_id, thread_ts, normalized_arg)
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=f"已將這個 Thread 模型切換為：`{normalized_arg}`",
            )
            return True, None

        if head == "!allow-google":
            rest_lower = rest.lower()
            if rest_lower == "once" or rest_lower.startswith("once "):
                inline_prompt = rest[4:].strip() if len(rest) > 4 else ""
                if inline_prompt:
                    return False, _PromptAction(
                        prompt=inline_prompt,
                        override_model=self.config.google_fallback_model,
                        allow_google_once=True,
                    )
                pref = self.state_store.get_thread_preference(channel_id, thread_ts)
                if pref and pref.pending_prompt:
                    pending = pref.pending_prompt
                    self.state_store.set_pending_prompt(channel_id, thread_ts, None)
                    return False, _PromptAction(
                        prompt=pending,
                        override_model=self.config.google_fallback_model,
                        allow_google_once=True,
                    )
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=(
                        "這個 Thread 目前沒有待執行的暫停任務。\n"
                        f"若要單次使用 `{self.config.google_fallback_model}`，請輸入：`!allow-google once <你的問題>`"
                    ),
                )
                return True, None

            if not rest:
                self.state_store.set_google_allowed(True)
                self.state_store.delete_quota_watcher(channel_id, thread_ts)
                pref = self.state_store.get_thread_preference(channel_id, thread_ts)
                if pref and pref.pending_prompt:
                    pending = pref.pending_prompt
                    self.state_store.set_pending_prompt(channel_id, thread_ts, None)
                    await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text=(
                            f"✅ 已允許在 Claude 額度用完時改用 `{self.config.google_fallback_model}`"
                            "（Claude 額度恢復後仍會自動優先使用 Claude）。正在立即執行剛才暫停的任務…"
                        ),
                    )
                    return False, _PromptAction(
                        prompt=pending,
                        override_model=self.config.google_fallback_model,
                        allow_google_once=True,
                    )
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=(
                        f"✅ 已允許使用 Google 模型（`{self.config.google_fallback_model}`）作為 Claude 額度用完時的備援。\n"
                        "（只要 Claude 還有額度仍會優先使用 Claude；隨時可用 `!claude-only` 關閉。）"
                    ),
                )
                return True, None

        if head in {"!claude-only", "!deny-google"} and not rest:
            self.state_store.set_google_allowed(False)
            pref = self.state_store.get_thread_preference(channel_id, thread_ts)
            if pref and pref.preferred_model and is_google_model(pref.preferred_model):
                self.state_store.set_thread_model(channel_id, thread_ts, None)
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=(
                    "🔒 已切換回嚴格 **僅用 Claude** 模式（禁止未授權切換到 Google 模型）。\n"
                    f"預設優先使用：`{self.config.default_model}`"
                ),
            )
            return True, None

        if head == "!status" and not rest:
            session = self.state_store.get_session(channel_id, thread_ts)
            version = await self.runner.get_version()
            usage = await self._get_usage(force_refresh=True)
            active_model = self._effective_thread_model_label(channel_id, thread_ts)
            google_allowed = self.state_store.get_google_allowed()
            claude_5h = f"{usage.claude_5h.remaining_pct}%" if usage and usage.claude_5h else "未知"
            claude_wk = f"{usage.claude_weekly.remaining_pct}%" if usage and usage.claude_weekly else "未知"
            gem_5h = f"{usage.gemini_5h.remaining_pct}%" if usage and usage.gemini_5h else "未知"
            gem_wk = f"{usage.gemini_weekly.remaining_pct}%" if usage and usage.gemini_weekly else "未知"
            muse_status = (
                f"已啟用（`{self.muse_trigger.transport}` → `{self.muse_trigger.recipient}`）"
                if self.muse_trigger.enabled
                else "未設定（設定 `MUSE_EMAIL_TO` 後可用 `!muse` / `!discuss`）"
            )
            lines = [
                "*Antigravity Bot 狀態*",
                f"• `agy` 版本：`{version}`",
                f"• 目前 Thread 模型：`{active_model}`",
                f"• 優先模型（Sonnet / Opus）：`{self.config.claude_sonnet_model}` / `{self.config.claude_opus_model}`",
                f"• Google 模型權限：`{'已允許' if google_allowed else '未允許（僅限 Claude）'}`（備援：`{self.config.google_fallback_model}`）",
                f"• Claude 剩餘額度：5h `{claude_5h}` / 每週 `{claude_wk}`",
                f"• Gemini 剩餘額度：5h `{gem_5h}` / 每週 `{gem_wk}`",
                f"• 執行模式：`{self.config.agy_mode or 'default'}` | Sandbox：`{'on' if self.config.agy_sandbox else 'off'}` | Timeout：`{self.config.agy_timeout}`",
                f"• 工作目錄：`{self.config.agy_workspace}`",
                f"• Thread 對話 ID：`{session.conversation_id if session else '（尚未建立）'}`",
                f"• Muse 喚醒：{muse_status}",
            ]
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="\n".join(lines),
            )
            return True, None

        return False, _PromptAction(prompt=raw)

    def _google_is_permitted(self, allow_google_once: bool) -> bool:
        return (
            allow_google_once
            or (not self.config.require_google_approval)
            or self.state_store.get_google_allowed()
        )

    async def handle_message_event(self, event: dict[str, Any], client: Any) -> None:
        """Process an authorized Slack app_mention or direct message event."""
        if not self.is_authorized_event(event):
            logger.warning(
                "Ignored unauthorized/bot event user=%s bot_id=%s subtype=%s",
                event.get("user"),
                event.get("bot_id"),
                event.get("subtype"),
            )
            return

        channel_id = str(event.get("channel") or "")
        event_ts = str(event.get("ts") or "")
        thread_ts = str(event.get("thread_ts") or event_ts)
        user_id = str(event.get("user") or "")
        if not channel_id or not event_ts:
            return

        bot_user_id = await self._ensure_bot_user_id(client)
        raw_prompt = strip_bot_mention(str(event.get("text") or ""), bot_user_id)
        if not raw_prompt:
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text=(
                    "請在 `@Antigravity` 後面輸入指令"
                    "（常用：`!help`、`!status`、`!usage`、`!auto`、`!sonnet`、`!opus`、`!stop`、`!reset`、`!muse`、`!discuss`）。"
                ),
            )
            return

        handled, action = await self._handle_meta_command(
            raw_prompt,
            channel_id,
            thread_ts,
            client,
            event_ts=event_ts,
        )
        if handled or action is None:
            return

        if action.discuss_rounds > 0:
            await self._run_discuss_session(
                topic=action.prompt,
                rounds=action.discuss_rounds,
                channel_id=channel_id,
                thread_ts=thread_ts,
                event_ts=event_ts,
                user_id=user_id,
                client=client,
            )
            return

        await self._run_prompt_in_thread(
            prompt=action.prompt,
            channel_id=channel_id,
            thread_ts=thread_ts,
            event_ts=event_ts,
            user_id=user_id,
            client=client,
            override_model=action.override_model,
            allow_google_once=action.allow_google_once,
        )

    async def _run_prompt_in_thread(
        self,
        prompt: str,
        channel_id: str,
        thread_ts: str,
        event_ts: str,
        user_id: str,
        client: Any,
        override_model: str | None = None,
        allow_google_once: bool = False,
        context_before_ts: str | None = None,
        react: bool = True,
    ) -> bool:
        bot_user_id = await self._ensure_bot_user_id(client)
        lock = self._get_thread_lock(channel_id, thread_ts)
        async with lock:
            if react:
                await self._safe_react(client, "add", channel_id, event_ts, "eyes")
            status_emoji = "white_check_mark"
            progress_ts: str | None = None
            progress_finalized = False
            supports_update = callable(getattr(client, "chat_update", None))
            cancel_event = asyncio.Event()
            self._active_cancels[(channel_id, thread_ts)] = cancel_event
            try:
                target_model, auto_reason = self._resolve_target_model(
                    prompt=prompt,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    override_model=override_model,
                )
                fallback_note = ""

                if is_google_model(target_model):
                    if not self._google_is_permitted(allow_google_once):
                        self.state_store.set_pending_prompt(channel_id, thread_ts, prompt)
                        usage = await self._get_usage()
                        if user_id:
                            self.state_store.upsert_quota_watcher(
                                channel_id,
                                thread_ts,
                                user_id,
                                usage.claude_reset_time if usage else None,
                            )
                        status_emoji = "warning"
                        alert_text = self._build_google_approval_alert(
                            usage,
                            f"目前指定模型為 Google 模型 `{target_model}`，但尚未獲得你的允許",
                        )
                        await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=alert_text,
                            blocks=_build_google_approval_blocks(
                                alert_text,
                                channel_id,
                                thread_ts,
                                usage.claude_reset_time if usage else None,
                            ),
                        )
                        return False
                else:
                    usage = await self._get_usage()
                    if usage is not None and usage.claude_exhausted:
                        if self._google_is_permitted(allow_google_once):
                            target_model = self.config.google_fallback_model
                            fallback_note = (
                                f"_(Claude 額度已用完，依你先前允許改用 Google 模型 `{target_model}`)_\n\n"
                            )
                        else:
                            self.state_store.set_pending_prompt(channel_id, thread_ts, prompt)
                            if user_id:
                                self.state_store.upsert_quota_watcher(
                                    channel_id,
                                    thread_ts,
                                    user_id,
                                    usage.claude_reset_time,
                                )
                            status_emoji = "warning"
                            alert_text = self._build_google_approval_alert(
                                usage,
                                "Antigravity 的 Claude 額度已用完！",
                            )
                            await client.chat_postMessage(
                                channel=channel_id,
                                thread_ts=thread_ts,
                                text=alert_text,
                                blocks=_build_google_approval_blocks(
                                    alert_text,
                                    channel_id,
                                    thread_ts,
                                    usage.claude_reset_time,
                                ),
                            )
                            return False

                session = self.state_store.get_session(channel_id, thread_ts)
                context_messages = await collect_thread_context(
                    client=client,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    current_ts=context_before_ts or event_ts,
                    bot_user_id=bot_user_id,
                    last_seen_ts=session.last_seen_ts if session else None,
                    author_resolver=self.author_resolver,
                    max_messages=self.config.max_thread_context_messages,
                )
                full_prompt = build_prompt(
                    user_prompt=prompt,
                    context_messages=context_messages,
                    is_resuming=session is not None,
                )

                routing_badge = ""
                if auto_reason and target_model == self.config.claude_opus_model:
                    routing_badge = f"（自動升級 Opus：{auto_reason}）"

                if supports_update:
                    initial_text = f"⏳ `{target_model}` 啟動中…{routing_badge}"
                    try:
                        prog_resp = await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=initial_text,
                            blocks=_build_progress_blocks(initial_text, channel_id, thread_ts),
                        )
                        ts_val = _slack_get(prog_resp, "ts")
                        if ts_val:
                            progress_ts = str(ts_val)
                    except Exception as exc:
                        logger.warning("Could not post initial progress card: %s", exc)

                last_progress_update = 0.0

                async def _on_progress(progress: StreamProgress) -> None:
                    nonlocal last_progress_update
                    if not progress_ts:
                        return
                    now = time.monotonic()
                    if now - last_progress_update < _PROGRESS_UPDATE_INTERVAL_SECONDS:
                        return
                    last_progress_update = now
                    step_label = _STEP_LABELS.get(progress.step_type, f"執行中（{progress.step_type}）")
                    elapsed = int(progress.elapsed_seconds)
                    status_line = f"⏳ `{progress.model or target_model}` 執行中（{elapsed}s）｜{step_label}{routing_badge}"
                    if progress.text_preview:
                        snippet = progress.text_preview[-300:]
                        if len(progress.text_preview) > 300:
                            snippet = f"…{snippet}"
                        status_line = f"{status_line}\n\n{snippet}"
                    await self._safe_chat_update(
                        client,
                        channel_id,
                        progress_ts,
                        status_line,
                        blocks=_build_progress_blocks(status_line, channel_id, thread_ts),
                    )

                async def _invoke_runner(model_slug: str) -> AgyResult:
                    if self._runner_supports_streaming():
                        return await self.runner.run(
                            full_prompt,
                            conversation_id=session.conversation_id if session else None,
                            model=model_slug,
                            on_progress=_on_progress,
                            cancel_event=cancel_event,
                        )
                    return await self.runner.run(
                        full_prompt,
                        conversation_id=session.conversation_id if session else None,
                        model=model_slug,
                    )

                async with self._semaphore:
                    result = await _invoke_runner(target_model)

                if result.status == "CANCELLED":
                    status_emoji = "octagonal_sign"
                    cancel_text = f"⏹️ 已中止這次任務（模型 `{target_model}`）。"
                    if progress_ts:
                        progress_finalized = await self._safe_chat_update(
                            client,
                            channel_id,
                            progress_ts,
                            cancel_text,
                            blocks=[],
                        )
                    else:
                        await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=cancel_text,
                        )
                    return False

                if (
                    not result.ok
                    and is_claude_model(target_model)
                    and looks_like_quota_error(result.error or "", result.stderr)
                ):
                    refreshed_usage = await self._get_usage(force_refresh=True)
                    if self._google_is_permitted(allow_google_once):
                        target_model = self.config.google_fallback_model
                        fallback_note = (
                            f"_(Claude 額度已達上限，依你先前允許改用 Google 模型 `{target_model}`)_\n\n"
                        )
                        async with self._semaphore:
                            result = await _invoke_runner(target_model)
                        if result.status == "CANCELLED":
                            status_emoji = "octagonal_sign"
                            cancel_text = f"⏹️ 已中止這次任務（模型 `{target_model}`）。"
                            if progress_ts:
                                progress_finalized = await self._safe_chat_update(
                                    client,
                                    channel_id,
                                    progress_ts,
                                    cancel_text,
                                    blocks=[],
                                )
                            else:
                                await client.chat_postMessage(
                                    channel=channel_id,
                                    thread_ts=thread_ts,
                                    text=cancel_text,
                                )
                            return False
                    else:
                        self.state_store.set_pending_prompt(channel_id, thread_ts, prompt)
                        if user_id:
                            self.state_store.upsert_quota_watcher(
                                channel_id,
                                thread_ts,
                                user_id,
                                refreshed_usage.claude_reset_time if refreshed_usage else None,
                            )
                        status_emoji = "warning"
                        alert_text = self._build_google_approval_alert(
                            refreshed_usage,
                            "Antigravity 的 Claude 額度已用完！",
                        )
                        blocks = _build_google_approval_blocks(
                            alert_text,
                            channel_id,
                            thread_ts,
                            refreshed_usage.claude_reset_time if refreshed_usage else None,
                        )
                        if progress_ts and await self._safe_chat_update(
                            client,
                            channel_id,
                            progress_ts,
                            alert_text,
                            blocks=blocks,
                        ):
                            progress_finalized = True
                            return False
                        await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=alert_text,
                            blocks=blocks,
                        )
                        return False

                if not result.ok:
                    status_emoji = "x"
                    err_text = f"❌ Antigravity 執行失敗（模型 `{target_model}`）：\n{result.error or '未知錯誤'}"
                    if progress_ts and await self._safe_chat_update(
                        client,
                        channel_id,
                        progress_ts,
                        err_text,
                        blocks=[],
                    ):
                        progress_finalized = True
                        return False
                    await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text=err_text,
                    )
                    return False

                # Clear any stale pending prompt on a successful execution.
                pref = self.state_store.get_thread_preference(channel_id, thread_ts)
                if pref and pref.pending_prompt:
                    self.state_store.set_pending_prompt(channel_id, thread_ts, None)

                reply_text = result.response or "_（Antigravity 已完成執行，無文字輸出）_"
                if result.retried_fresh:
                    reply_text = f"_(原對話已失效，已自動開啟新對話繼續)_\n\n{reply_text}"
                if fallback_note:
                    reply_text = f"{fallback_note}{reply_text}"
                if progress_ts:
                    duration_part = (
                        f"（{result.duration_seconds:.1f}s）"
                        if result.duration_seconds is not None
                        else ""
                    )
                    done_header = f"✅ `{target_model}`{duration_part}{routing_badge}\n\n"
                    reply_text = f"{done_header}{reply_text}"

                post_usage_warning = ""
                if is_claude_model(target_model):
                    post_usage = await self._get_usage(force_refresh=True)
                    if post_usage is not None:
                        if post_usage.claude_exhausted and not self._google_is_permitted(False):
                            if user_id:
                                self.state_store.upsert_quota_watcher(
                                    channel_id,
                                    thread_ts,
                                    user_id,
                                    post_usage.claude_reset_time,
                                )
                            post_usage_warning = (
                                "\n\n---\n"
                                "⚠️ *提醒：Antigravity 的 Claude 額度剛剛已用完（0%）*。"
                                f"接下來需要你允許（`!allow-google` 或 `!allow-google once`）才會改用 Google 模型 `{self.config.google_fallback_model}`。"
                            )
                        elif (
                            self.config.claude_low_quota_warn_pct > 0
                            and post_usage.claude_min_remaining_pct is not None
                            and post_usage.claude_min_remaining_pct <= self.config.claude_low_quota_warn_pct
                        ):
                            c5 = f"{post_usage.claude_5h.remaining_pct}%" if post_usage.claude_5h else "?"
                            cw = f"{post_usage.claude_weekly.remaining_pct}%" if post_usage.claude_weekly else "?"
                            post_usage_warning = (
                                f"\n\n_⚠️ Claude 額度偏低：5h `{c5}` / 每週 `{cw}`_"
                            )

                if post_usage_warning and not should_upload_as_file(reply_text):
                    reply_text = f"{reply_text}{post_usage_warning}"
                    post_usage_warning = ""

                last_reply_ts = event_ts
                if should_upload_as_file(reply_text):
                    preview = make_preview_summary(reply_text)
                    if post_usage_warning:
                        preview = f"{preview}{post_usage_warning}"
                    if progress_ts and await self._safe_chat_update(
                        client,
                        channel_id,
                        progress_ts,
                        preview,
                        blocks=[],
                    ):
                        progress_finalized = True
                        last_reply_ts = progress_ts
                    else:
                        post_resp = await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=preview,
                        )
                        ts_val = _slack_get(post_resp, "ts")
                        if ts_val:
                            last_reply_ts = str(ts_val)
                    await client.files_upload_v2(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        filename="response.md",
                        title="Antigravity Response",
                        content=reply_text,
                    )
                else:
                    chunks = split_slack_message(reply_text)
                    for idx, chunk in enumerate(chunks):
                        if idx == 0 and progress_ts and await self._safe_chat_update(
                            client,
                            channel_id,
                            progress_ts,
                            chunk,
                            blocks=[],
                        ):
                            progress_finalized = True
                            last_reply_ts = progress_ts
                        else:
                            post_resp = await client.chat_postMessage(
                                channel=channel_id,
                                thread_ts=thread_ts,
                                text=chunk,
                            )
                            ts_val = _slack_get(post_resp, "ts")
                            if ts_val:
                                last_reply_ts = str(ts_val)

                if result.conversation_id:
                    self.state_store.upsert_session(
                        channel_id=channel_id,
                        thread_ts=thread_ts,
                        conversation_id=result.conversation_id,
                        last_seen_ts=last_reply_ts,
                    )
                return True
            except Exception as exc:
                status_emoji = "x"
                logger.exception("Unhandled error processing Slack event in %s/%s", channel_id, thread_ts)
                err_msg = f"❌ Bot 發生未預期錯誤：`{exc}`"
                if progress_ts and await self._safe_chat_update(
                    client,
                    channel_id,
                    progress_ts,
                    err_msg,
                    blocks=[],
                ):
                    progress_finalized = True
                else:
                    await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text=err_msg,
                    )
                return False
            finally:
                if progress_ts and not progress_finalized:
                    await self._safe_chat_update(
                        client,
                        channel_id,
                        progress_ts,
                        "ℹ️ 任務已結束。",
                        blocks=[],
                    )
                self._active_cancels.pop((channel_id, thread_ts), None)
                if react:
                    await self._safe_react(client, "remove", channel_id, event_ts, "eyes")
                    await self._safe_react(client, "add", channel_id, event_ts, status_emoji)

    async def start(self) -> None:
        """Verify bot identity and run the Slack Socket Mode event loop."""
        auth = await self.app.client.auth_test()
        self._bot_user_id = str(auth.get("user_id") or "")
        logger.info(
            "Connected to Slack as user_id=%s bot_user=%s team=%s",
            self._bot_user_id,
            auth.get("user"),
            auth.get("team"),
        )
        self._watcher_task = asyncio.create_task(self._quota_watcher_loop())
        handler = AsyncSocketModeHandler(self.app, self.config.slack_app_token)
        try:
            await handler.start_async()
        finally:
            if self._watcher_task is not None:
                self._watcher_task.cancel()
                try:
                    await self._watcher_task
                except asyncio.CancelledError:
                    pass
