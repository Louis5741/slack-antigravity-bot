"""Tests for Slack message chunking and large response file upload thresholds."""

from slack_agy_bot.formatting import (
    make_preview_summary,
    should_upload_as_file,
    split_slack_message,
)


def test_split_short_message_unchanged() -> None:
    assert split_slack_message("hello world", max_len=100) == ["hello world"]


def test_split_preserves_code_fences_across_chunks() -> None:
    code_lines = "\n".join(f"print({i})" for i in range(40))
    text = f"Intro\n```python\n{code_lines}\n```\nOutro"
    chunks = split_slack_message(text, max_len=180)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 180
        # Every chunk should have balanced triple backticks.
        assert chunk.count("```") % 2 == 0
    assert any(chunk.startswith("```python\n") for chunk in chunks[1:])


def test_large_output_triggers_file_upload_and_preview() -> None:
    big = "x" * 13000
    assert should_upload_as_file(big) is True
    preview = make_preview_summary(big, max_len=200)
    assert "response.md" in preview
    assert len(preview) < 400
