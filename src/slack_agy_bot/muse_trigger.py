"""On-demand Meta Muse wake-up via Muse Mail (@muse.ai)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from email.message import EmailMessage
import logging
import re
import smtplib
from typing import Any

import aiohttp

from .config import BotConfig

logger = logging.getLogger(__name__)

_SUBJECT_PREVIEW_LIMIT = 60
_CONTEXT_SNIPPET_LIMIT = 2000


@dataclass(frozen=True)
class MuseTriggerRequest:
    """Parameters describing a single wake-up request sent to Meta Muse."""

    channel_id: str
    thread_ts: str
    instruction: str
    channel_name: str | None = None
    permalink: str | None = None
    context_snippet: str | None = None
    requested_by: str | None = None


@dataclass(frozen=True)
class MuseTriggerResult:
    """Outcome of dispatching a Muse Mail wake-up request."""

    ok: bool
    transport: str
    recipient: str
    error: str | None = None


def build_muse_email(request: MuseTriggerRequest) -> tuple[str, str]:
    """Build the (subject, body) pair sent to Muse's @muse.ai mailbox."""
    clean_channel_name = (request.channel_name or "").strip().lstrip("#")
    channel_label = f"#{clean_channel_name}" if clean_channel_name else request.channel_id

    collapsed = re.sub(r"[\r\n\t]+", " ", request.instruction).strip()
    preview = collapsed[:_SUBJECT_PREVIEW_LIMIT]
    if len(collapsed) > _SUBJECT_PREVIEW_LIMIT:
        preview = f"{preview}…"
    subject = f"[Slack Muse] {channel_label} | {preview}" if preview else f"[Slack Muse] {channel_label}"

    lines = [
        "這是一則來自 Slack Antigravity Bot 的按需喚醒通知，請立即前往指定 Slack Thread 讀取上下文並回覆。",
        "",
        "[Slack 位置]",
        f"Channel ID: {request.channel_id}",
    ]
    if clean_channel_name:
        lines.append(f"Channel Name: #{clean_channel_name}")
    lines.append(f"Thread TS: {request.thread_ts}")
    if request.permalink:
        lines.append(f"Thread Link: {request.permalink}")
    if request.requested_by:
        lines.append(f"Requested By: {request.requested_by}")

    lines.extend(
        [
            "",
            "[指令 / 請求]",
            request.instruction.strip(),
        ]
    )

    snippet = (request.context_snippet or "").strip()
    if snippet:
        if len(snippet) > _CONTEXT_SNIPPET_LIMIT:
            snippet = snippet[-_CONTEXT_SNIPPET_LIMIT:]
        lines.extend(
            [
                "",
                "[近期 Thread 摘要]",
                snippet,
            ]
        )

    lines.extend(
        [
            "",
            "[執行規則]",
            f"1. 請使用 Slack 連接器讀取 Channel ID `{request.channel_id}`、Thread TS `{request.thread_ts}` 的完整討論上下文。",
            "2. 請直接將回覆發佈在同一個 Slack Thread（務必帶入相同的 `thread_ts`），使用繁體中文與 Slack mrkdwn 格式。",
            "3. 若「[指令 / 請求]」開頭符合 `!` 指令（例如 `!status`、`!usage`、`!summary`、`!critique`、`!search`、`!brief`、`!detail`、`!handoff`、`!memory`、`!help`），請嚴格依照 `slack-commands` 規則執行。",
            "4. 回覆內容中請勿 mention `@Antigravity`，以避免互相觸發造成迴圈。",
        ]
    )
    return subject, "\n".join(lines)


class MuseTrigger:
    """Dispatches wake-up emails to Muse Mail via HTTPS webhook or SMTP."""

    def __init__(self, config: BotConfig, timeout_seconds: float = 20.0) -> None:
        self.config = config
        self.timeout_seconds = timeout_seconds

    @property
    def transport(self) -> str:
        """Return active transport name ('webhook', 'smtp', or 'none')."""
        return self.config.muse_transport

    @property
    def enabled(self) -> bool:
        """Return True when a valid transport and recipient are configured."""
        return self.config.muse_trigger_enabled

    @property
    def recipient(self) -> str:
        """Return the configured @muse.ai recipient email address (or empty string)."""
        return self.config.muse_email_to or ""

    async def send(self, request: MuseTriggerRequest) -> MuseTriggerResult:
        """Send a wake-up email to Muse using the configured transport."""
        if not self.enabled:
            return MuseTriggerResult(
                ok=False,
                transport="none",
                recipient=self.recipient,
                error="Muse 喚醒尚未設定",
            )

        subject, body = build_muse_email(request)
        if self.transport == "webhook":
            return await self._send_webhook(subject, body)
        if self.transport == "smtp":
            return await self._send_smtp(subject, body)
        return MuseTriggerResult(
            ok=False,
            transport=self.transport,
            recipient=self.recipient,
            error=f"不支援的傳輸方式：{self.transport}",
        )

    async def _send_webhook(self, subject: str, body: str) -> MuseTriggerResult:
        url = self.config.muse_webhook_url or ""
        payload = {
            "secret": self.config.muse_webhook_secret or "",
            "to": self.recipient,
            "subject": subject,
            "body": body,
        }
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload, allow_redirects=True) as resp:
                    text = await resp.text()
                    if resp.status >= 400:
                        short = text.strip().replace("\n", " ")[:200]
                        return MuseTriggerResult(
                            ok=False,
                            transport="webhook",
                            recipient=self.recipient,
                            error=f"HTTP {resp.status}: {short}" if short else f"HTTP {resp.status}",
                        )
                    data: Any = None
                    try:
                        data = await resp.json(content_type=None)
                    except Exception:
                        data = None
                    if isinstance(data, dict) and data.get("ok") is False:
                        err = str(data.get("error") or "Webhook returned ok=false")
                        return MuseTriggerResult(
                            ok=False,
                            transport="webhook",
                            recipient=self.recipient,
                            error=err,
                        )
                    return MuseTriggerResult(
                        ok=True,
                        transport="webhook",
                        recipient=self.recipient,
                    )
        except Exception as exc:
            logger.warning("Failed to trigger Muse via webhook: %s", exc)
            return MuseTriggerResult(
                ok=False,
                transport="webhook",
                recipient=self.recipient,
                error=str(exc),
            )

    def _send_smtp_sync(self, subject: str, body: str) -> None:
        host = self.config.muse_smtp_host or ""
        port = self.config.muse_smtp_port
        user = self.config.muse_smtp_user or ""
        password = self.config.muse_smtp_password or ""
        sender = self.config.muse_smtp_from or user

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = self.recipient
        msg.set_content(body, charset="utf-8")

        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=self.timeout_seconds) as server:
                server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=self.timeout_seconds) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(user, password)
                server.send_message(msg)

    async def _send_smtp(self, subject: str, body: str) -> MuseTriggerResult:
        try:
            await asyncio.to_thread(self._send_smtp_sync, subject, body)
            return MuseTriggerResult(
                ok=True,
                transport="smtp",
                recipient=self.recipient,
            )
        except Exception as exc:
            logger.warning("Failed to trigger Muse via SMTP: %s", exc)
            return MuseTriggerResult(
                ok=False,
                transport="smtp",
                recipient=self.recipient,
                error=str(exc),
            )
