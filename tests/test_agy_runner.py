"""Tests for AgyRunner command building, JSON parsing, and error recovery."""

import asyncio
import json
from pathlib import Path

import pytest

from slack_agy_bot.agy_runner import AgyRunner
from slack_agy_bot.config import BotConfig


class _FakeProcess:
    def __init__(self, returncode: int, stdout: bytes, stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        pass


def _make_config(tmp_path: Path, **overrides: object) -> BotConfig:
    defaults = {
        "slack_bot_token": "xoxb-test",
        "slack_app_token": "xapp-test",
        "allowed_user_ids": frozenset({"U1"}),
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
    return BotConfig(**defaults)  # type: ignore[arg-type]


def test_build_command_flags(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, agy_model="gemini-4-neon", agy_effort="high")
    runner = AgyRunner(cfg)
    cmd = runner.build_command("hello world", conversation_id="conv-123")
    assert cmd == [
        "agy",
        "-p",
        "hello world",
        "--output-format",
        "json",
        "--print-timeout",
        "10m",
        "--disable-slash-commands",
        "--sandbox",
        "--conversation",
        "conv-123",
        "--model",
        "gemini-4-neon",
        "--effort",
        "high",
    ]


@pytest.mark.asyncio
async def test_run_success_with_leading_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        payload = json.dumps(
            {
                "conversation_id": "conv-new-1",
                "status": "SUCCESS",
                "response": "Done!",
                "duration_seconds": 1.25,
            }
        )
        stdout = f"diagnostic banner line\n{payload}\n".encode("utf-8")
        return _FakeProcess(0, stdout)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    cfg = _make_config(tmp_path)
    runner = AgyRunner(cfg)
    res = await runner.run("list files")

    assert res.ok is True
    assert res.conversation_id == "conv-new-1"
    assert res.response == "Done!"
    assert res.duration_seconds == 1.25
    assert captured["kwargs"]["cwd"] == str(cfg.agy_workspace)  # type: ignore[index]
    assert captured["kwargs"]["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"  # type: ignore[index]


@pytest.mark.asyncio
async def test_run_retries_fresh_when_conversation_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        calls.append(list(cmd))
        if len(calls) == 1:
            payload = json.dumps(
                {
                    "conversation_id": "",
                    "status": "ERROR",
                    "response": "",
                    "error": "conversation conv-old not found",
                }
            ).encode("utf-8")
            return _FakeProcess(1, payload)
        payload = json.dumps(
            {
                "conversation_id": "conv-fresh-2",
                "status": "SUCCESS",
                "response": "Recovered!",
            }
        ).encode("utf-8")
        return _FakeProcess(0, payload)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AgyRunner(_make_config(tmp_path))
    res = await runner.run("continue", conversation_id="conv-old")

    assert len(calls) == 2
    assert "--conversation" in calls[0]
    assert "--conversation" not in calls[1]
    assert res.ok is True
    assert res.retried_fresh is True
    assert res.conversation_id == "conv-fresh-2"
    assert res.response == "Recovered!"


@pytest.mark.asyncio
async def test_run_auth_error_includes_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        return _FakeProcess(1, b"", b"Error: authentication required; secret keyring is locked")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AgyRunner(_make_config(tmp_path))
    res = await runner.run("hello")

    assert res.ok is False
    assert "DEPLOY_GCP.md" in (res.error or "")
    assert "Remote SSH OAuth" in (res.error or "")
