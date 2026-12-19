"""Tests for Muse Mail wake-up formatting and webhook/SMTP transports."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from slack_agy_bot.config import BotConfig
from slack_agy_bot.muse_trigger import MuseTrigger, MuseTriggerRequest, build_muse_email


def _make_config(tmp_path: Path, **overrides: Any) -> BotConfig:
    defaults: dict[str, Any] = {
        "slack_bot_token": "xoxb-test",
        "slack_app_token": "xapp-test",
        "allowed_user_ids": frozenset({"U_OWNER"}),
        "agy_bin": "agy",
        "agy_workspace": tmp_path / "workspace",
        "agy_sandbox": True,
        "agy_timeout": "10m",
        "agy_model": None,
        "agy_effort": None,
        "state_db_path": tmp_path / "state.db",
        "max_concurrent_runs": 2,
        "max_thread_context_messages": 30,
        "log_level": "INFO",
    }
    defaults.update(overrides)
    return BotConfig(**defaults)


def test_build_muse_email_formats_channel_permalink_and_truncates_context() -> None:
    req = MuseTriggerRequest(
        channel_id="C123",
        thread_ts="1700000000.000100",
        channel_name="#ai-room",
        permalink="https://team.slack.com/archives/C123/p1700000000000100",
        instruction="!critique\n請檢查這個\t架構",
        context_snippet="A" * 2500,
    )
    subject, body = build_muse_email(req)
    assert subject == "[Slack Muse] #ai-room | !critique 請檢查這個 架構"
    assert "\n" not in subject
    assert "Channel ID: C123" in body
    assert "Channel Name: #ai-room" in body
    assert "Thread TS: 1700000000.000100" in body
    assert "Thread Link: https://team.slack.com/archives/C123/p1700000000000100" in body
    assert "slack-commands" in body
    assert "@Antigravity" in body
    # Ensure context snippet is truncated to 2000 chars
    snippet_section = body.split("[近期 Thread 摘要]\n", 1)[1].split("\n\n[執行規則]", 1)[0]
    assert len(snippet_section) == 2000


def test_build_muse_email_uses_channel_id_when_name_missing() -> None:
    req = MuseTriggerRequest(
        channel_id="C999",
        thread_ts="100.001",
        instruction="X" * 80,
    )
    subject, body = build_muse_email(req)
    assert subject.startswith("[Slack Muse] C999 | ")
    assert subject.endswith("…")
    assert "Channel Name:" not in body
    assert "Thread Link:" not in body


@pytest.mark.asyncio
async def test_muse_trigger_disabled_returns_none_transport(tmp_path: Path) -> None:
    trigger = MuseTrigger(_make_config(tmp_path))
    assert trigger.enabled is False
    assert trigger.transport == "none"

    result = await trigger.send(
        MuseTriggerRequest(channel_id="C1", thread_ts="1.1", instruction="!status")
    )
    assert result.ok is False
    assert result.transport == "none"
    assert result.error is not None


class _FakeResponse:
    def __init__(self, status: int, text_body: str = "", json_body: Any = None, json_exc: Exception | None = None) -> None:
        self.status = status
        self._text_body = text_body
        self._json_body = json_body
        self._json_exc = json_exc

    async def text(self) -> str:
        return self._text_body

    async def json(self, content_type: Any = None) -> Any:
        if self._json_exc is not None:
            raise self._json_exc
        return self._json_body

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _FakeSession:
    def __init__(self, response: _FakeResponse | Exception, capture: dict[str, Any]) -> None:
        self._response = response
        self._capture = capture

    def post(self, url: str, json: dict[str, Any], allow_redirects: bool = False) -> Any:
        self._capture["url"] = url
        self._capture["json"] = json
        self._capture["allow_redirects"] = allow_redirects
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_muse_trigger_webhook_success(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        muse_email_to="agent@muse.ai",
        muse_webhook_url="https://script.google.com/macros/s/abc/exec",
        muse_webhook_secret="s3cr3t",
    )
    trigger = MuseTrigger(cfg)
    capture: dict[str, Any] = {}
    fake_resp = _FakeResponse(status=200, text_body='{"ok": true}', json_body={"ok": True})

    with patch("slack_agy_bot.muse_trigger.aiohttp.ClientSession", return_value=_FakeSession(fake_resp, capture)):
        result = await trigger.send(
            MuseTriggerRequest(channel_id="C1", thread_ts="100.001", instruction="!status")
        )

    assert result.ok is True
    assert result.transport == "webhook"
    assert result.recipient == "agent@muse.ai"
    assert capture["url"] == "https://script.google.com/macros/s/abc/exec"
    assert capture["allow_redirects"] is True
    assert capture["json"]["secret"] == "s3cr3t"
    assert capture["json"]["to"] == "agent@muse.ai"
    assert "[Slack Muse] C1" in capture["json"]["subject"]


@pytest.mark.asyncio
async def test_muse_trigger_webhook_error_cases(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        muse_email_to="agent@muse.ai",
        muse_webhook_url="https://script.google.com/macros/s/abc/exec",
    )
    trigger = MuseTrigger(cfg)
    req = MuseTriggerRequest(channel_id="C1", thread_ts="100.001", instruction="!status")

    # HTTP 200 with ok=false JSON
    resp_ok_false = _FakeResponse(status=200, json_body={"ok": False, "error": "Unauthorized"})
    with patch("slack_agy_bot.muse_trigger.aiohttp.ClientSession", return_value=_FakeSession(resp_ok_false, {})):
        res = await trigger.send(req)
    assert res.ok is False
    assert "Unauthorized" in (res.error or "")

    # HTTP 500
    resp_500 = _FakeResponse(status=500, text_body="boom")
    with patch("slack_agy_bot.muse_trigger.aiohttp.ClientSession", return_value=_FakeSession(resp_500, {})):
        res = await trigger.send(req)
    assert res.ok is False
    assert "HTTP 500" in (res.error or "")
    assert "boom" in (res.error or "")

    # Network exception
    with patch("slack_agy_bot.muse_trigger.aiohttp.ClientSession", return_value=_FakeSession(RuntimeError("dns fail"), {})):
        res = await trigger.send(req)
    assert res.ok is False
    assert "dns fail" in (res.error or "")


@pytest.mark.asyncio
async def test_muse_trigger_smtp_ssl_465(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        muse_email_to="agent@muse.ai",
        muse_smtp_host="smtp.gmail.com",
        muse_smtp_port=465,
        muse_smtp_user="me@gmail.com",
        muse_smtp_password="app-password",
    )
    trigger = MuseTrigger(cfg)
    mock_server = MagicMock()
    mock_ssl_cls = MagicMock()
    mock_ssl_cls.return_value.__enter__.return_value = mock_server

    with patch("slack_agy_bot.muse_trigger.smtplib.SMTP_SSL", mock_ssl_cls):
        result = await trigger.send(
            MuseTriggerRequest(channel_id="C1", thread_ts="100.001", instruction="!help")
        )

    assert result.ok is True
    assert result.transport == "smtp"
    mock_ssl_cls.assert_called_once_with("smtp.gmail.com", 465, timeout=20.0)
    mock_server.login.assert_called_once_with("me@gmail.com", "app-password")
    mock_server.send_message.assert_called_once()
    sent_msg = mock_server.send_message.call_args[0][0]
    assert sent_msg["To"] == "agent@muse.ai"
    assert sent_msg["From"] == "me@gmail.com"


@pytest.mark.asyncio
async def test_muse_trigger_smtp_starttls_587(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        muse_email_to="agent@muse.ai",
        muse_smtp_host="smtp.gmail.com",
        muse_smtp_port=587,
        muse_smtp_user="me@gmail.com",
        muse_smtp_password="app-password",
        muse_smtp_from="alias@gmail.com",
    )
    trigger = MuseTrigger(cfg)
    mock_server = MagicMock()
    mock_smtp_cls = MagicMock()
    mock_smtp_cls.return_value.__enter__.return_value = mock_server

    with patch("slack_agy_bot.muse_trigger.smtplib.SMTP", mock_smtp_cls):
        result = await trigger.send(
            MuseTriggerRequest(channel_id="C1", thread_ts="100.001", instruction="!help")
        )

    assert result.ok is True
    assert result.transport == "smtp"
    mock_smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=20.0)
    assert mock_server.ehlo.call_count == 2
    mock_server.starttls.assert_called_once()
    mock_server.login.assert_called_once_with("me@gmail.com", "app-password")
    sent_msg = mock_server.send_message.call_args[0][0]
    assert sent_msg["From"] == "alias@gmail.com"
