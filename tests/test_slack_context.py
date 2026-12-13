"""Tests for Slack mention stripping and incremental thread context collection."""

from typing import Any
import pytest

from slack_agy_bot.slack_context import (
    AuthorResolver,
    build_prompt,
    collect_thread_context,
    strip_bot_mention,
)


class _FakeSlackClient:
    def __init__(self, replies: list[dict[str, Any]], users: dict[str, str] | None = None) -> None:
        self._replies = replies
        self._users = users or {}

    async def conversations_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"messages": self._replies, "response_metadata": {}}

    async def users_info(self, user: str) -> dict[str, Any]:
        name = self._users.get(user, user)
        return {"user": {"id": user, "profile": {"display_name": name}}}


def test_strip_bot_mention() -> None:
    assert strip_bot_mention("<@U999> 幫我查一下", "U999") == "幫我查一下"
    assert strip_bot_mention("hello <@U999|Antigravity> world", "U999") == "hello world"
    assert strip_bot_mention("no mention", "U999") == "no mention"


@pytest.mark.asyncio
async def test_collect_initial_thread_context_includes_muse_and_human() -> None:
    replies = [
        {"ts": "100.001", "user": "U111", "text": "我們要做新功能"},
        {"ts": "100.002", "bot_id": "BMUSE", "bot_profile": {"name": "Muse"}, "text": "建議分三步實作"},
        {"ts": "100.003", "user": "U111", "text": "<@UAGY> 照 Muse 的建議開始"},
    ]
    client = _FakeSlackClient(replies, users={"U111": "Louis"})
    ctx = await collect_thread_context(
        client=client,
        channel_id="C1",
        thread_ts="100.001",
        current_ts="100.003",
        bot_user_id="UAGY",
        last_seen_ts=None,
        author_resolver=AuthorResolver(),
        max_messages=30,
    )
    assert [(m.author, m.text) for m in ctx] == [
        ("Louis", "我們要做新功能"),
        ("Muse", "建議分三步實作"),
    ]
    prompt = build_prompt("照 Muse 的建議開始", ctx, is_resuming=False)
    assert "[Slack Thread Context Before This Request]" in prompt
    assert "- [Muse]: 建議分三步實作" in prompt
    assert "[Current User Request]\n照 Muse 的建議開始" in prompt


@pytest.mark.asyncio
async def test_collect_incremental_context_skips_old_and_self_messages() -> None:
    replies = [
        {"ts": "100.001", "user": "U111", "text": "old"},
        {"ts": "100.004", "user": "UAGY", "bot_id": "BAGY", "text": "Antigravity old reply"},
        {"ts": "100.005", "bot_id": "BMUSE", "bot_profile": {"name": "Muse"}, "text": "補充一個邊界條件"},
        {"ts": "100.006", "user": "UAGY", "bot_id": "BAGY", "text": "should be skipped too"},
        {"ts": "100.007", "user": "U111", "text": "<@UAGY> 把補充條件加上"},
    ]
    client = _FakeSlackClient(replies, users={"U111": "Louis"})
    ctx = await collect_thread_context(
        client=client,
        channel_id="C1",
        thread_ts="100.001",
        current_ts="100.007",
        bot_user_id="UAGY",
        last_seen_ts="100.004",
        author_resolver=AuthorResolver(),
        max_messages=30,
    )
    assert [(m.ts, m.author, m.text) for m in ctx] == [
        ("100.005", "Muse", "補充一個邊界條件"),
    ]
    prompt = build_prompt("把補充條件加上", ctx, is_resuming=True)
    assert "[New Slack Thread Messages Since Your Last Reply]" in prompt
