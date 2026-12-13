"""Slack Bolt Socket Mode bot bridging Slack threads to Antigravity CLI."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from .agy_runner import AgyRunner
from .config import BotConfig
from .formatting import (
    make_preview_summary,
    should_upload_as_file,
    split_slack_message,
)
from .slack_context import (
    AuthorResolver,
    build_prompt,
    collect_thread_context,
    strip_bot_mention,
)
from .state_store import StateStore

logger = logging.getLogger(__name__)

_ALLOWED_SUBTYPES = {None, "file_share"}


class SlackAgyBot:
    """Coordinates Slack events, security filtering, thread state, and `agy` runs."""

    def __init__(
        self,
        config: BotConfig,
        state_store: StateStore | None = None,
        runner: AgyRunner | None = None,
        app: AsyncApp | None = None,
        author_resolver: AuthorResolver | None = None,
    ) -> None:
        self.config = config
        self.state_store = state_store or StateStore(config.state_db_path)
        self.runner = runner or AgyRunner(config)
        self.author_resolver = author_resolver or AuthorResolver()
        self.app = app or AsyncApp(token=config.slack_bot_token)
        self._thread_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._semaphore = asyncio.Semaphore(config.max_concurrent_runs)
        self._bot_user_id: str | None = None

        self._register_handlers()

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

    async def _ensure_bot_user_id(self, client: Any) -> str | None:
        if self._bot_user_id is not None:
            return self._bot_user_id
        try:
            auth = await client.auth_test()
            if isinstance(auth, dict) and auth.get("user_id"):
                self._bot_user_id = str(auth["user_id"])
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

    async def _handle_meta_command(
        self,
        command: str,
        channel_id: str,
        thread_ts: str,
        client: Any,
    ) -> bool:
        normalized = command.strip().lower()
        if normalized in {"!reset", "!new"}:
            deleted = self.state_store.delete_session(channel_id, thread_ts)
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
            return True

        if normalized == "!status":
            session = self.state_store.get_session(channel_id, thread_ts)
            version = await self.runner.get_version()
            lines = [
                "*Antigravity Bot 狀態*",
                f"• `agy` 版本：`{version}`",
                f"• 工作目錄：`{self.config.agy_workspace}`",
                f"• Sandbox：`{'on' if self.config.agy_sandbox else 'off'}`",
                f"• Timeout：`{self.config.agy_timeout}`",
                f"• 模型 / Effort：`{self.config.agy_model or 'default'}` / `{self.config.agy_effort or 'default'}`",
                f"• Thread 對話 ID：`{session.conversation_id if session else '（尚未建立）'}`",
            ]
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="\n".join(lines),
            )
            return True

        return False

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
        if not channel_id or not event_ts:
            return

        bot_user_id = await self._ensure_bot_user_id(client)
        prompt = strip_bot_mention(str(event.get("text") or ""), bot_user_id)
        if not prompt:
            await client.chat_postMessage(
                channel=channel_id,
                thread_ts=thread_ts,
                text="請在 `@Antigravity` 後面輸入指令（可用 `!status` 查看狀態、`!reset` 重置對話）。",
            )
            return

        if await self._handle_meta_command(prompt, channel_id, thread_ts, client):
            return

        lock = self._get_thread_lock(channel_id, thread_ts)
        async with lock:
            await self._safe_react(client, "add", channel_id, event_ts, "eyes")
            status_emoji = "white_check_mark"
            try:
                session = self.state_store.get_session(channel_id, thread_ts)
                context_messages = await collect_thread_context(
                    client=client,
                    channel_id=channel_id,
                    thread_ts=thread_ts,
                    current_ts=event_ts,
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

                async with self._semaphore:
                    result = await self.runner.run(
                        full_prompt,
                        conversation_id=session.conversation_id if session else None,
                    )

                if not result.ok:
                    status_emoji = "x"
                    await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text=f"❌ Antigravity 執行失敗：\n{result.error or '未知錯誤'}",
                    )
                    return

                reply_text = result.response or "_（Antigravity 已完成執行，無文字輸出）_"
                if result.retried_fresh:
                    reply_text = f"_(原對話已失效，已自動開啟新對話繼續)_\n\n{reply_text}"

                last_reply_ts = event_ts
                if should_upload_as_file(reply_text):
                    preview = make_preview_summary(reply_text)
                    post_resp = await client.chat_postMessage(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        text=preview,
                    )
                    if isinstance(post_resp, dict) and post_resp.get("ts"):
                        last_reply_ts = str(post_resp["ts"])
                    await client.files_upload_v2(
                        channel=channel_id,
                        thread_ts=thread_ts,
                        filename="response.md",
                        title="Antigravity Response",
                        content=reply_text,
                    )
                else:
                    for chunk in split_slack_message(reply_text):
                        post_resp = await client.chat_postMessage(
                            channel=channel_id,
                            thread_ts=thread_ts,
                            text=chunk,
                        )
                        if isinstance(post_resp, dict) and post_resp.get("ts"):
                            last_reply_ts = str(post_resp["ts"])

                if result.conversation_id:
                    self.state_store.upsert_session(
                        channel_id=channel_id,
                        thread_ts=thread_ts,
                        conversation_id=result.conversation_id,
                        last_seen_ts=last_reply_ts,
                    )
            except Exception as exc:
                status_emoji = "x"
                logger.exception("Unhandled error processing Slack event in %s/%s", channel_id, thread_ts)
                await client.chat_postMessage(
                    channel=channel_id,
                    thread_ts=thread_ts,
                    text=f"❌ Bot 發生未預期錯誤：`{exc}`",
                )
            finally:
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
        handler = AsyncSocketModeHandler(self.app, self.config.slack_app_token)
        await handler.start_async()
