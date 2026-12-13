"""Tests for SlackAgyBot authorization, meta-commands, context forwarding, and locking."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from slack_agy_bot.agy_runner import AgyResult
from slack_agy_bot.bot import SlackAgyBot
from slack_agy_bot.config import BotConfig
from slack_agy_bot.state_store import StateStore


class _FakeClient:
    def __init__(self, replies: list[dict[str, Any]] | None = None) -> None:
        self.replies = replies or []
        self.posted: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, str, str, str]] = []
        self._msg_seq = 10

    async def auth_test(self) -> dict[str, Any]:
        return {"user_id": "UAGY", "user": "antigravity", "team": "T1"}

    async def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": self.replies, "response_metadata": {}}

    async def users_info(self, user: str) -> dict[str, Any]:
        return {"user": {"id": user, "profile": {"display_name": "Louis"}}}

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        self._msg_seq += 1
        ts = f"200.{self._msg_seq:03d}"
        self.posted.append({**kwargs, "ts": ts})
        return {"ok": True, "ts": ts}

    async def files_upload_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        return {"ok": True}

    async def reactions_add(self, channel: str, timestamp: str, name: str) -> None:
        self.reactions.append(("add", channel, timestamp, name))

    async def reactions_remove(self, channel: str, timestamp: str, name: str) -> None:
        self.reactions.append(("remove", channel, timestamp, name))


class _FakeRunner:
    def __init__(self, response_text: str = "All done!", delay: float = 0.0) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.response_text = response_text
        self.delay = delay
        self._seq = 0

    async def run(self, prompt: str, conversation_id: str | None = None) -> AgyResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        self._seq += 1
        self.calls.append((prompt, conversation_id))
        conv = conversation_id or f"conv-{self._seq}"
        return AgyResult(
            ok=True,
            conversation_id=conv,
            response=self.response_text,
            error=None,
            status="SUCCESS",
            duration_seconds=0.5,
            stderr="",
        )

    async def get_version(self) -> str:
        return "agy 2.40.0"


def _make_bot(tmp_path: Path, runner: Any = None) -> SlackAgyBot:
    cfg = BotConfig(
        slack_bot_token="xoxb-test",
        slack_app_token="xapp-test",
        allowed_user_ids=frozenset({"U_OWNER"}),
        agy_bin="agy",
        agy_workspace=tmp_path / "workspace",
        agy_sandbox=True,
        agy_timeout="10m",
        agy_model=None,
        agy_effort=None,
        state_db_path=tmp_path / "state.db",
        max_concurrent_runs=2,
        max_thread_context_messages=30,
        log_level="INFO",
    )
    return SlackAgyBot(
        config=cfg,
        state_store=StateStore(cfg.state_db_path),
        runner=runner or _FakeRunner(),
    )


def test_is_authorized_event_filters_bots_subtypes_and_unknown_users(tmp_path: Path) -> None:
    bot = _make_bot(tmp_path)
    assert bot.is_authorized_event({"user": "U_OWNER", "text": "hi"}) is True
    assert bot.is_authorized_event({"user": "U_OWNER", "bot_id": "B123"}) is False
    assert bot.is_authorized_event({"user": "U_OWNER", "subtype": "message_changed"}) is False
    assert bot.is_authorized_event({"user": "U_STRANGER", "text": "hi"}) is False


@pytest.mark.asyncio
async def test_meta_commands_status_and_reset(tmp_path: Path) -> None:
    runner = _FakeRunner()
    bot = _make_bot(tmp_path, runner=runner)
    bot.state_store.upsert_session("C1", "100.001", "conv-xyz", "100.002")
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !status"},
        client,
    )
    assert len(runner.calls) == 0
    assert "conv-xyz" in client.posted[-1]["text"]
    assert "agy 2.40.0" in client.posted[-1]["text"]

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !reset"},
        client,
    )
    assert bot.state_store.get_session("C1", "100.001") is None
    assert "已清除" in client.posted[-1]["text"]


@pytest.mark.asyncio
async def test_thread_flow_with_muse_context_and_reactions(tmp_path: Path) -> None:
    runner = _FakeRunner(response_text="Implemented based on Muse's spec.")
    bot = _make_bot(tmp_path, runner=runner)
    replies = [
        {"ts": "100.001", "bot_id": "BMUSE", "bot_profile": {"name": "Muse"}, "text": "Use FastAPI"},
        {"ts": "100.002", "user": "U_OWNER", "text": "<@UAGY> build it"},
    ]
    client = _FakeClient(replies=replies)

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> build it"},
        client,
    )

    assert len(runner.calls) == 1
    sent_prompt, sent_conv = runner.calls[0]
    assert sent_conv is None
    assert "[Muse]: Use FastAPI" in sent_prompt
    assert "build it" in sent_prompt

    assert client.posted[-1]["text"] == "Implemented based on Muse's spec."
    assert client.reactions == [
        ("add", "C1", "100.002", "eyes"),
        ("remove", "C1", "100.002", "eyes"),
        ("add", "C1", "100.002", "white_check_mark"),
    ]
    saved = bot.state_store.get_session("C1", "100.001")
    assert saved is not None
    assert saved.conversation_id == "conv-1"


@pytest.mark.asyncio
async def test_large_response_uploads_markdown_file(tmp_path: Path) -> None:
    runner = _FakeRunner(response_text="A" * 13000)
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "D1", "channel_type": "im", "ts": "100.001", "user": "U_OWNER", "text": "dump"},
        client,
    )
    assert len(client.uploads) == 1
    assert client.uploads[0]["filename"] == "response.md"
    assert len(client.uploads[0]["content"]) == 13000


@pytest.mark.asyncio
async def test_same_thread_concurrent_messages_serialize_and_resume(tmp_path: Path) -> None:
    runner = _FakeRunner(response_text="ok", delay=0.05)
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    ev1 = {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> first"}
    ev2 = {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> second"}

    await asyncio.gather(
        bot.handle_message_event(ev1, client),
        bot.handle_message_event(ev2, client),
    )

    assert len(runner.calls) == 2
    assert runner.calls[0][1] is None
    assert runner.calls[1][1] == "conv-1"
