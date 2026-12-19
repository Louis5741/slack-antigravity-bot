"""Tests for SlackAgyBot authorization, meta-commands, context forwarding, and locking."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from slack_agy_bot.agy_runner import AgyResult, QuotaBucket, QuotaSnapshot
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


def _make_usage(
    claude_5h: float = 1.0,
    claude_weekly: float = 1.0,
    gemini_5h: float = 0.8,
    gemini_weekly: float = 0.8,
) -> QuotaSnapshot:
    return QuotaSnapshot(
        claude_5h=QuotaBucket("3p-5h", "5h", "5h", claude_5h, "2026-12-15T17:46:18Z"),
        claude_weekly=QuotaBucket("3p-weekly", "weekly", "weekly", claude_weekly, "2026-12-20T13:22:00Z"),
        gemini_5h=QuotaBucket("gemini-5h", "5h", "5h", gemini_5h, "2026-12-15T17:46:18Z"),
        gemini_weekly=QuotaBucket("gemini-weekly", "weekly", "weekly", gemini_weekly, "2026-12-20T13:22:00Z"),
    )


class _FakeRunner:
    def __init__(
        self,
        response_text: str = "All done!",
        delay: float = 0.0,
        usage: QuotaSnapshot | None = None,
        fail_claude_with_quota: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str | None, str | None]] = []
        self.response_text = response_text
        self.delay = delay
        self.usage = usage
        self.fail_claude_with_quota = fail_claude_with_quota
        self._seq = 0

    async def run(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
    ) -> AgyResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        self._seq += 1
        self.calls.append((prompt, conversation_id, model))
        if self.fail_claude_with_quota and model and model.startswith("claude-"):
            return AgyResult(
                ok=False,
                conversation_id=conversation_id or "",
                response="",
                error="Claude quota limit reached",
                status="ERROR",
                duration_seconds=0.1,
                stderr="",
            )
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
        return "agy 1.5.31"

    async def get_usage(self) -> QuotaSnapshot | None:
        return self.usage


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
    runner = _FakeRunner(usage=_make_usage(claude_5h=0.9, claude_weekly=0.85))
    bot = _make_bot(tmp_path, runner=runner)
    bot.state_store.upsert_session("C1", "100.001", "conv-xyz", "100.002")
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !status"},
        client,
    )
    assert len(runner.calls) == 0
    assert "conv-xyz" in client.posted[-1]["text"]
    assert "agy 1.5.31" in client.posted[-1]["text"]
    assert "claude-sonnet-5-5-medium" in client.posted[-1]["text"]
    assert "90%" in client.posted[-1]["text"]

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
    sent_prompt, sent_conv, sent_model = runner.calls[0]
    assert sent_conv is None
    assert sent_model == "claude-sonnet-5-5-medium"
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


@pytest.mark.asyncio
async def test_sonnet_and_opus_switching(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage())
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !opus"},
        client,
    )
    assert "claude-opus-5-5-high" in client.posted[-1]["text"]

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> design schema"},
        client,
    )
    assert runner.calls[-1][2] == "claude-opus-5-5-high"

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !sonnet quick question"},
        client,
    )
    assert runner.calls[-1][2] == "claude-sonnet-5-5-medium"
    assert runner.calls[-1][0] == "quick question"


@pytest.mark.asyncio
async def test_claude_exhausted_blocks_google_until_explicit_allow_google(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage(claude_5h=0.0, claude_weekly=0.2))
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> implement auth"},
        client,
    )
    assert len(runner.calls) == 0
    assert "!allow-google" in client.posted[-1]["text"]
    assert ("add", "C1", "100.002", "warning") in client.reactions

    # Direct !model gemini-* must also be refused before !allow-google
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !model gemini-4-neon-medium"},
        client,
    )
    assert "尚未允許" in client.posted[-1]["text"]

    # !allow-google grants fallback and immediately executes the pending prompt
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !allow-google"},
        client,
    )
    assert bot.state_store.get_google_allowed() is True
    assert len(runner.calls) == 1
    assert runner.calls[0][2] == "gemini-4-neon-medium"
    assert "implement auth" in runner.calls[0][0]

    # When Claude quota recovers (>0%), next message automatically uses Claude again!
    runner.usage = _make_usage(claude_5h=0.5, claude_weekly=0.5)
    bot._usage_cache = None
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.005", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> next task"},
        client,
    )
    assert runner.calls[-1][2] == "claude-sonnet-5-5-medium"


@pytest.mark.asyncio
async def test_runtime_quota_error_and_allow_google_once(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage(claude_5h=0.0, claude_weekly=0.0), fail_claude_with_quota=True)
    # Pretend cached usage didn't trigger pre-check (None initially) to hit runtime fallback path
    runner.usage = None
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> run job"},
        client,
    )
    assert len(runner.calls) == 1
    assert runner.calls[0][2] == "claude-sonnet-5-5-medium"
    assert "!allow-google" in client.posted[-1]["text"]

    # !allow-google once runs pending prompt once with Google while keeping persistent policy False
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !allow-google once"},
        client,
    )
    assert bot.state_store.get_google_allowed() is False
    assert len(runner.calls) == 2
    assert runner.calls[1][2] == "gemini-4-neon-medium"
    assert "run job" in runner.calls[1][0]


@pytest.mark.asyncio
async def test_claude_only_and_usage_command(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage(claude_5h=0.05, claude_weekly=0.4))
    bot = _make_bot(tmp_path, runner=runner)
    bot.state_store.set_google_allowed(True)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !claude-only"},
        client,
    )
    assert bot.state_store.get_google_allowed() is False
    assert "僅用 Claude" in client.posted[-1]["text"]

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !usage"},
        client,
    )
    assert "5%" in client.posted[-1]["text"]
    assert "40%" in client.posted[-1]["text"]

    # Low-quota warning appended when Claude <= 10%
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> check"},
        client,
    )
    assert "Claude 額度偏低" in client.posted[-1]["text"]


class _UpdatingFakeClient(_FakeClient):
    def __init__(self, replies: list[dict[str, Any]] | None = None) -> None:
        super().__init__(replies=replies)
        self.updated: list[dict[str, Any]] = []

    async def chat_update(self, **kwargs: Any) -> dict[str, Any]:
        self.updated.append(kwargs)
        return {"ok": True, "ts": kwargs["ts"]}


class _StreamingFakeRunner(_FakeRunner):
    async def run(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
        on_progress: Any = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgyResult:
        from slack_agy_bot.agy_runner import StreamProgress

        self._seq += 1
        self.calls.append((prompt, conversation_id, model))
        if on_progress is not None:
            maybe = on_progress(
                StreamProgress(
                    step_type="agent_response",
                    state="ACTIVE",
                    text_preview="Streaming draft...",
                    elapsed_seconds=3.0,
                    model=model,
                )
            )
            if asyncio.iscoroutine(maybe):
                await maybe
        if self.delay:
            step = 0.02
            elapsed = 0.0
            while elapsed < self.delay:
                if cancel_event is not None and cancel_event.is_set():
                    return AgyResult(
                        ok=False,
                        conversation_id=conversation_id or "",
                        response="",
                        error="任務已由使用者中止。",
                        status="CANCELLED",
                        duration_seconds=elapsed,
                        stderr="",
                    )
                await asyncio.sleep(step)
                elapsed += step
        if cancel_event is not None and cancel_event.is_set():
            return AgyResult(
                ok=False,
                conversation_id=conversation_id or "",
                response="",
                error="任務已由使用者中止。",
                status="CANCELLED",
                duration_seconds=0.0,
                stderr="",
            )
        return AgyResult(
            ok=True,
            conversation_id=conversation_id or f"conv-{self._seq}",
            response=self.response_text,
            error=None,
            status="SUCCESS",
            duration_seconds=0.5,
            stderr="",
        )


@pytest.mark.asyncio
async def test_auto_routing_escalates_complex_tasks_to_opus(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage())
    bot = _make_bot(tmp_path, runner=runner)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> hello"},
        client,
    )
    assert runner.calls[-1][2] == "claude-sonnet-5-5-medium"

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> 請幫我設計系統架構"},
        client,
    )
    assert runner.calls[-1][2] == "claude-opus-5-5-high"

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !auto"},
        client,
    )
    assert "智慧自動分流" in client.posted[-1]["text"]


@pytest.mark.asyncio
async def test_streaming_progress_card_and_stop_command(tmp_path: Path) -> None:
    runner = _StreamingFakeRunner(response_text="Final streamed answer", delay=0.2)
    bot = _make_bot(tmp_path, runner=runner)
    client = _UpdatingFakeClient()

    # Normal run updates progress card in-place with final response
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> run fast"},
        client,
    )
    assert len(client.posted) == 1
    assert any(
        "✅" in u["text"] and "Final streamed answer" in u["text"] and u["blocks"] == []
        for u in client.updated
    )

    # Running task can be cancelled mid-flight via !stop without waiting on thread lock
    client2 = _UpdatingFakeClient()
    runner.delay = 2.0
    task = asyncio.create_task(
        bot.handle_message_event(
            {"channel": "C1", "ts": "200.002", "thread_ts": "200.001", "user": "U_OWNER", "text": "<@UAGY> slow task"},
            client2,
        )
    )
    await asyncio.sleep(0.05)
    await bot.handle_message_event(
        {"channel": "C1", "ts": "200.003", "thread_ts": "200.001", "user": "U_OWNER", "text": "<@UAGY> !stop"},
        client2,
    )
    await task
    assert any("已中止" in u["text"] for u in client2.updated)
    assert ("add", "C1", "200.002", "octagonal_sign") in client2.reactions


@pytest.mark.asyncio
async def test_interactive_buttons_and_quota_watcher_recovery(tmp_path: Path) -> None:
    runner = _FakeRunner(usage=_make_usage(claude_5h=0.0, claude_weekly=0.5))
    bot = _make_bot(tmp_path, runner=runner)
    client = _UpdatingFakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> build feature"},
        client,
    )
    assert len(runner.calls) == 0
    assert "blocks" in client.posted[-1]
    assert len(bot.state_store.list_quota_watchers()) == 1

    # Unauthorized button click is ignored
    await bot.handle_allow_google_action(
        {
            "user": {"id": "U_STRANGER"},
            "channel": {"id": "C1"},
            "message": {"ts": "200.011", "thread_ts": "100.001"},
            "actions": [{"value": "C1|100.001"}],
        },
        client,
        persistent=True,
    )
    assert bot.state_store.get_google_allowed() is False

    # Wait-reset button updates message and keeps watcher
    await bot.handle_wait_reset_action(
        {
            "user": {"id": "U_OWNER"},
            "channel": {"id": "C1"},
            "message": {"ts": "200.011", "thread_ts": "100.001"},
            "actions": [{"value": "C1|100.001|2026-12-15T17:46:18Z"}],
        },
        client,
    )
    assert "已設定提醒" in client.updated[-1]["text"]

    # Quota recovers -> watcher notifies user with run-pending button
    runner.usage = _make_usage(claude_5h=1.0, claude_weekly=0.9)
    notified = await bot.check_quota_watchers_once(client)
    assert notified == 1
    assert bot.state_store.list_quota_watchers() == []
    assert "Claude 額度已恢復" in client.posted[-1]["text"]
    assert "blocks" in client.posted[-1]

    # Clicking run_pending_claude resumes pending task using Claude
    await bot.handle_run_pending_claude_action(
        {
            "user": {"id": "U_OWNER"},
            "channel": {"id": "C1"},
            "message": {"ts": client.posted[-1]["ts"], "thread_ts": "100.001"},
            "actions": [{"value": "C1|100.001"}],
        },
        client,
    )
    assert len(runner.calls) == 1
    assert runner.calls[0][2] == "claude-sonnet-5-5-medium"
    assert "build feature" in runner.calls[0][0]


class _SlackResponseObj:
    """Mimics slack_sdk AsyncSlackResponse (not a subclass of dict)."""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self._data[key]


class _RealLikeSlackClient(_UpdatingFakeClient):
    async def auth_test(self) -> Any:
        return _SlackResponseObj({"user_id": "UAGY", "user": "antigravity", "team": "T1"})

    async def users_info(self, user: str) -> Any:
        return _SlackResponseObj({"user": {"id": user, "profile": {"display_name": "Louis"}}})

    async def chat_postMessage(self, **kwargs: Any) -> Any:
        raw = await super().chat_postMessage(**kwargs)
        return _SlackResponseObj(raw)


@pytest.mark.asyncio
async def test_async_slack_response_object_updates_progress_and_clears_button(
    tmp_path: Path,
) -> None:
    runner = _StreamingFakeRunner(response_text="All clear!", delay=0.05)
    bot = _make_bot(tmp_path, runner=runner)
    client = _RealLikeSlackClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> status"},
        client,
    )

    assert len(client.posted) == 1
    assert "啟動中" in client.posted[0]["text"]
    assert len(client.updated) >= 1
    final_update = client.updated[-1]
    assert final_update["ts"] == client.posted[0]["ts"]
    assert final_update["blocks"] == []
    assert "✅" in final_update["text"]
    assert "All clear!" in final_update["text"]


class _FakeMuseTrigger:
    def __init__(self, enabled: bool = True, ok: bool = True, error: str | None = None) -> None:
        self.enabled = enabled
        self.transport = "webhook" if enabled else "none"
        self.recipient = "agent@muse.ai" if enabled else ""
        self._ok = ok
        self._error = error
        self.requests: list[Any] = []

    async def send(self, request: Any) -> Any:
        from slack_agy_bot.muse_trigger import MuseTriggerResult

        self.requests.append(request)
        return MuseTriggerResult(
            ok=self._ok,
            transport=self.transport,
            recipient=self.recipient,
            error=self._error,
        )


def _make_bot_with_muse(
    tmp_path: Path,
    muse_trigger: Any,
    runner: Any = None,
) -> SlackAgyBot:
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
        muse_trigger=muse_trigger,
    )


@pytest.mark.asyncio
async def test_help_and_status_show_muse_state(tmp_path: Path) -> None:
    unconfigured = _FakeMuseTrigger(enabled=False)
    bot = _make_bot_with_muse(tmp_path, muse_trigger=unconfigured)
    client = _FakeClient()

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !help"},
        client,
    )
    assert "!muse" in client.posted[-1]["text"]
    assert "!discuss" in client.posted[-1]["text"]

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !status"},
        client,
    )
    assert "未設定" in client.posted[-1]["text"]

    configured = _FakeMuseTrigger(enabled=True)
    bot2 = _make_bot_with_muse(tmp_path / "bot2", muse_trigger=configured)
    await bot2.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !status"},
        client,
    )
    assert "已啟用" in client.posted[-1]["text"]
    assert "agent@muse.ai" in client.posted[-1]["text"]


@pytest.mark.asyncio
async def test_muse_command_unconfigured_success_and_failure(tmp_path: Path) -> None:
    client = _FakeClient()

    # Unconfigured shows setup hint
    bot_off = _make_bot_with_muse(tmp_path / "off", muse_trigger=_FakeMuseTrigger(enabled=False))
    await bot_off.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !muse !status"},
        client,
    )
    assert "MUSE_EMAIL_TO" in client.posted[-1]["text"]

    # Configured with instruction
    trigger_ok = _FakeMuseTrigger(enabled=True, ok=True)
    bot_ok = _make_bot_with_muse(tmp_path / "ok", muse_trigger=trigger_ok)
    await bot_ok.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !muse !status"},
        client,
    )
    assert len(trigger_ok.requests) == 1
    assert trigger_ok.requests[0].instruction == "!status"
    assert "已透過 Muse Mail 喚醒" in client.posted[-1]["text"]
    assert ("add", "C1", "100.003", "white_check_mark") in client.reactions

    # Bare !muse uses default instruction
    await bot_ok.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !muse"},
        client,
    )
    assert len(trigger_ok.requests) == 2
    assert "最新對話" in trigger_ok.requests[1].instruction

    # Failure reacts with x
    trigger_fail = _FakeMuseTrigger(enabled=True, ok=False, error="timeout")
    bot_fail = _make_bot_with_muse(tmp_path / "fail", muse_trigger=trigger_fail)
    await bot_fail.handle_message_event(
        {"channel": "C1", "ts": "100.005", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !muse hi"},
        client,
    )
    assert "喚醒 Muse 失敗" in client.posted[-1]["text"]
    assert "timeout" in client.posted[-1]["text"]
    assert ("add", "C1", "100.005", "x") in client.reactions


class _DiscussClient(_UpdatingFakeClient):
    """Fake Slack client that records posted messages into thread replies."""

    async def chat_postMessage(self, **kwargs: Any) -> dict[str, Any]:
        resp = await super().chat_postMessage(**kwargs)
        self.replies.append(
            {
                "ts": resp["ts"],
                "user": "UAGY",
                "text": kwargs.get("text", ""),
            }
        )
        return resp

    def add_external_reply(self, user: str, text: str, bot_id: str | None = None) -> str:
        self._msg_seq += 1
        ts = f"200.{self._msg_seq:03d}"
        msg: dict[str, Any] = {"ts": ts, "user": user, "text": text}
        if bot_id:
            msg["bot_id"] = bot_id
            msg["bot_profile"] = {"name": "Muse"}
        self.replies.append(msg)
        return ts


class _AutoReplyingMuseTrigger:
    def __init__(
        self,
        client: _DiscussClient,
        replies: list[tuple[str, str]],
        user_id: str = "U_MUSE_ALT",
    ) -> None:
        self.enabled = True
        self.transport = "webhook"
        self.recipient = "agent@muse.ai"
        self.requests: list[Any] = []
        self._client = client
        self._pending = list(replies)
        self._user_id = user_id
        self.sent_event = asyncio.Event()

    async def send(self, request: Any) -> Any:
        from slack_agy_bot.muse_trigger import MuseTriggerResult

        self.requests.append(request)
        self.sent_event.set()
        if self._pending:
            text, target_user = self._pending.pop(0)
            self._client.add_external_reply(user=target_user or self._user_id, text=text)
        return MuseTriggerResult(
            ok=True,
            transport=self.transport,
            recipient=self.recipient,
        )


def _make_discuss_bot(
    tmp_path: Path,
    muse_trigger: Any,
    runner: Any = None,
    **cfg_overrides: Any,
) -> SlackAgyBot:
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
        "discuss_default_rounds": 2,
        "discuss_max_rounds": 3,
        "discuss_muse_wait_timeout_seconds": 10,
        "discuss_poll_interval_seconds": 0.01,
        "discuss_muse_settle_seconds": 0.0,
    }
    defaults.update(cfg_overrides)
    cfg = BotConfig(**defaults)
    return SlackAgyBot(
        config=cfg,
        state_store=StateStore(cfg.state_db_path),
        runner=runner or _FakeRunner(),
        muse_trigger=muse_trigger,
    )


@pytest.mark.asyncio
async def test_discuss_validation_and_multi_round_default_2(tmp_path: Path) -> None:
    client = _DiscussClient()
    runner = _FakeRunner(response_text="AGY proposal.")

    # Empty topic shows usage hint
    trigger_idle = _AutoReplyingMuseTrigger(client, [])
    bot = _make_discuss_bot(tmp_path / "ok", muse_trigger=trigger_idle, runner=runner)
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss"},
        client,
    )
    assert len(runner.calls) == 0
    assert len(trigger_idle.requests) == 0

    # Out-of-range round count rejected
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss 5 cache design"},
        client,
    )
    assert len(runner.calls) == 0
    assert "1～3" in client.posted[-1]["text"]

    # Unconfigured blocks before running Antigravity
    bot_off = _make_discuss_bot(tmp_path / "off", muse_trigger=_FakeMuseTrigger(enabled=False), runner=runner)
    await bot_off.handle_message_event(
        {"channel": "C1", "ts": "100.004", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss cache design"},
        client,
    )
    assert len(runner.calls) == 0
    assert "MUSE_EMAIL_TO" in client.posted[-1]["text"]

    # Default 2-round discuss (multi-digit year topic must NOT be parsed as round count)
    trigger_2r = _AutoReplyingMuseTrigger(
        client,
        [
            ("Muse critique round 1: watch TTL stampede.", "U_MUSE_ALT"),
            ("Muse critique round 2: final check looks solid.", "U_MUSE_ALT"),
        ],
    )
    bot_2r = _make_discuss_bot(tmp_path / "r2", muse_trigger=trigger_2r, runner=runner)
    await bot_2r.handle_message_event(
        {"channel": "C1", "ts": "100.005", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss 2026 cache roadmap"},
        client,
    )
    # 2 discussion rounds + 1 final synthesis = 3 AGY calls, 2 Muse wake-ups
    assert len(runner.calls) == 3
    assert len(trigger_2r.requests) == 2
    assert "第 1/2 回合" in runner.calls[0][0]
    assert "2026 cache roadmap" in runner.calls[0][0]
    assert "第 2/2 回合" in runner.calls[1][0]
    assert "watch TTL stampede" in runner.calls[1][0]
    assert "最終收斂結論" in runner.calls[2][0]
    assert "final check looks solid" in runner.calls[2][0]
    assert "第 1/2 回合" in trigger_2r.requests[0].instruction
    assert "第 2/2 回合" in trigger_2r.requests[1].instruction
    assert ("add", "C1", "100.005", "white_check_mark") in client.reactions


@pytest.mark.asyncio
async def test_discuss_3_rounds_and_failure_does_not_wake_muse(tmp_path: Path) -> None:
    client = _DiscussClient()
    runner = _FakeRunner(response_text="AGY turn.")
    trigger_3r = _AutoReplyingMuseTrigger(
        client,
        [
            ("Muse R1 note", "U_MUSE_ALT"),
            ("Muse R2 note", "U_MUSE_ALT"),
            ("Muse R3 final note", "U_MUSE_ALT"),
        ],
    )
    bot = _make_discuss_bot(tmp_path / "r3", muse_trigger=trigger_3r, runner=runner)
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss 3 db migration"},
        client,
    )
    # 3 rounds + final synthesis = 4 AGY calls, 3 Muse wake-ups
    assert len(runner.calls) == 4
    assert len(trigger_3r.requests) == 3
    assert "Muse R1 note" in runner.calls[1][0]
    assert "Muse R2 note" in runner.calls[2][0]
    assert "Muse R3 final note" in runner.calls[3][0]

    # Antigravity fails -> does NOT wake Muse
    class _FailingRunner(_FakeRunner):
        async def run(self, prompt: str, conversation_id: str | None = None, model: str | None = None) -> AgyResult:
            return AgyResult(
                ok=False,
                conversation_id="",
                response="",
                error="boom",
                status="ERROR",
                duration_seconds=0.1,
                stderr="",
            )

    trigger_never = _FakeMuseTrigger(enabled=True, ok=True)
    bot_fail = _make_discuss_bot(tmp_path / "fail", muse_trigger=trigger_never, runner=_FailingRunner())
    await bot_fail.handle_message_event(
        {"channel": "C1", "ts": "100.005", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss db schema"},
        client,
    )
    assert len(trigger_never.requests) == 0


@pytest.mark.asyncio
async def test_discuss_timeout_stops_after_round_1(tmp_path: Path) -> None:
    client = _DiscussClient()
    runner = _FakeRunner(response_text="AGY round 1.")
    trigger_silent = _FakeMuseTrigger(enabled=True, ok=True)
    bot = _make_discuss_bot(
        tmp_path / "timeout",
        muse_trigger=trigger_silent,
        runner=runner,
        discuss_muse_wait_timeout_seconds=0.05,
        discuss_poll_interval_seconds=0.01,
    )
    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss queue design"},
        client,
    )
    assert len(runner.calls) == 1
    assert len(trigger_silent.requests) == 1
    assert any("逾時" in u["text"] for u in client.updated)
    assert ("add", "C1", "100.002", "warning") in client.reactions


@pytest.mark.asyncio
async def test_discuss_stop_cancels_while_waiting_for_muse(tmp_path: Path) -> None:
    client = _DiscussClient()
    runner = _FakeRunner(response_text="AGY round 1.")
    trigger_silent = _AutoReplyingMuseTrigger(client, [])
    bot = _make_discuss_bot(
        tmp_path / "stop",
        muse_trigger=trigger_silent,
        runner=runner,
        discuss_muse_wait_timeout_seconds=5,
        discuss_poll_interval_seconds=0.02,
    )
    task = asyncio.create_task(
        bot.handle_message_event(
            {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss api design"},
            client,
        )
    )
    await asyncio.wait_for(trigger_silent.sent_event.wait(), timeout=2.0)
    await asyncio.sleep(0.03)

    await bot.handle_message_event(
        {"channel": "C1", "ts": "100.003", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !stop"},
        client,
    )
    await asyncio.wait_for(task, timeout=2.0)
    assert len(runner.calls) == 1
    assert any("已中止雙 AI 討論" in u["text"] for u in client.updated)
    assert ("add", "C1", "100.002", "octagonal_sign") in client.reactions


@pytest.mark.asyncio
async def test_discuss_filters_by_muse_slack_user_id(tmp_path: Path) -> None:
    client = _DiscussClient()
    runner = _FakeRunner(response_text="AGY response.")
    trigger = _AutoReplyingMuseTrigger(client, [])
    bot = _make_discuss_bot(
        tmp_path / "filter",
        muse_trigger=trigger,
        runner=runner,
        muse_slack_user_id="U_ONLY_MUSE",
        discuss_muse_wait_timeout_seconds=2,
        discuss_poll_interval_seconds=0.01,
    )
    task = asyncio.create_task(
        bot.handle_message_event(
            {"channel": "C1", "ts": "100.002", "thread_ts": "100.001", "user": "U_OWNER", "text": "<@UAGY> !discuss 1 auth flow"},
            client,
        )
    )
    await asyncio.wait_for(trigger.sent_event.wait(), timeout=2.0)
    await asyncio.sleep(0.03)

    # A random bystander message must NOT advance the round
    client.add_external_reply(user="U_BYSTANDER", text="ignore me please")
    await asyncio.sleep(0.05)
    assert len(runner.calls) == 1

    # Now the configured Muse user replies -> triggers final synthesis
    client.add_external_reply(user="U_ONLY_MUSE", text="real muse critique")
    await asyncio.wait_for(task, timeout=2.0)
    assert len(runner.calls) == 2
    assert "real muse critique" in runner.calls[1][0]
