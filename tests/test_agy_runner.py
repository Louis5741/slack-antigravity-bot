"""Tests for AgyRunner command building, JSON parsing, and error recovery."""

import asyncio
import json
from pathlib import Path

import pytest

from slack_agy_bot.agy_runner import (
    AgyRunner,
    format_reset_time_taipei,
    looks_like_quota_error,
    parse_usage_json,
)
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
        "--mode",
        "auto",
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


def test_build_command_per_call_model_override(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, agy_model="claude-sonnet-5-5-medium")
    runner = AgyRunner(cfg)
    cmd = runner.build_command("hi", model="claude-opus-5-5-high")
    idx = cmd.index("--model")
    assert cmd[idx + 1] == "claude-opus-5-5-high"


def test_parse_usage_json_and_helpers() -> None:
    sample = json.dumps(
        {
            "status": "SUCCESS",
            "response": "usage summary",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {
                                    "id": "gemini-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.79,
                                    "reset_time": "2026-12-20T13:22:00Z",
                                },
                                {
                                    "id": "gemini-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.76,
                                    "reset_time": "2026-12-15T17:46:18Z",
                                },
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {
                                    "id": "3p-weekly",
                                    "name": "Weekly Limit Remaining",
                                    "window": "weekly",
                                    "remaining_fraction": 0.08,
                                },
                                {
                                    "id": "3p-5h",
                                    "name": "Five Hour Limit Remaining",
                                    "window": "5h",
                                    "remaining_fraction": 0.0,
                                    "reset_time": "2026-12-15T17:46:18Z",
                                },
                            ],
                        },
                    ]
                },
            },
        }
    )
    snap = parse_usage_json(sample)
    assert snap is not None
    assert snap.claude_5h is not None and snap.claude_5h.remaining_pct == 0
    assert snap.claude_weekly is not None and snap.claude_weekly.remaining_pct == 8
    assert snap.gemini_5h is not None and snap.gemini_5h.remaining_pct == 76
    assert snap.gemini_weekly is not None and snap.gemini_weekly.remaining_pct == 79
    assert snap.claude_exhausted is True
    assert snap.claude_min_remaining_pct == 0
    assert snap.claude_reset_time == "2026-12-15T17:46:18Z"
    assert format_reset_time_taipei("2026-12-15T17:46:18Z") == "2026-12-16 01:46 (UTC+8)"
    assert looks_like_quota_error("Weekly limit reached for Claude", "") is True
    assert looks_like_quota_error("HTTP 429 resource_exhausted", "") is True
    assert looks_like_quota_error("SyntaxError in file", "") is False


class _FakeStreamStdout:
    def __init__(self, lines: list[bytes], delay: float = 0.0) -> None:
        self._lines = list(lines)
        self._delay = delay

    async def readline(self) -> bytes:
        if self._delay:
            await asyncio.sleep(self._delay)
        if not self._lines:
            return b""
        return self._lines.pop(0)


class _FakeStreamProcess:
    def __init__(self, lines: list[bytes], delay: float = 0.0) -> None:
        self.returncode = 0
        self.stdout = _FakeStreamStdout(lines, delay=delay)
        self.stderr = _FakeStreamStdout([])
        self.terminated = False

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.terminated = True
        self.returncode = -9

    async def wait(self) -> int:
        return self.returncode


class _FakeStreamReader:
    def __init__(self, data: bytes = b"") -> None:
        self._data = data

    async def read(self) -> bytes:
        return self._data


@pytest.mark.asyncio
async def test_run_streaming_emits_progress_and_returns_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = [
        b'{"event":"init","conversation_id":"conv-stream-1","init":{"model":"claude-sonnet-5-5-medium"}}\n',
        b'{"event":"step_update","step_update":{"conversation_id":"conv-stream-1","step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"Hello "}}\n',
        b'{"event":"step_update","step_update":{"conversation_id":"conv-stream-1","step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"world!"}}\n',
        b'{"event":"result","result":{"conversation_id":"conv-stream-1","status":"SUCCESS","response":"Hello world!","duration_seconds":0.8}}\n',
    ]
    proc = _FakeStreamProcess(lines)
    proc.stderr = _FakeStreamReader(b"")  # type: ignore[assignment]

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeStreamProcess:
        assert "stream-json" in cmd
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AgyRunner(_make_config(tmp_path))
    events = []
    res = await runner.run(
        "say hi",
        on_progress=lambda p: events.append(p),
        cancel_event=asyncio.Event(),
    )
    assert res.ok is True
    assert res.conversation_id == "conv-stream-1"
    assert res.response == "Hello world!"
    assert len(events) == 3
    assert events[-1].text_preview == "Hello world!"


@pytest.mark.asyncio
async def test_run_streaming_cancel_terminates_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = [
        b'{"event":"init","conversation_id":"conv-cancel-1","init":{"model":"claude-sonnet-5-5-medium"}}\n',
        b'{"event":"step_update","step_update":{"step_index":1,"state":"ACTIVE","step_type":"agent_response","text_delta":"partial"}}\n',
    ]
    proc = _FakeStreamProcess(lines, delay=0.2)
    proc.stderr = _FakeStreamReader(b"")  # type: ignore[assignment]

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeStreamProcess:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    runner = AgyRunner(_make_config(tmp_path))
    cancel_event = asyncio.Event()

    async def trigger_cancel() -> None:
        await asyncio.sleep(0.05)
        cancel_event.set()

    asyncio.create_task(trigger_cancel())
    res = await runner.run("long task", cancel_event=cancel_event)
    assert res.ok is False
    assert res.status == "CANCELLED"
    assert proc.terminated is True
