"""Response formatting, code-fence-safe chunking, and large-output summaries."""

from __future__ import annotations

import re

MAX_SLACK_CHUNK_CHARS = 3500
FILE_UPLOAD_THRESHOLD_CHARS = 12000

_FENCE_RE = re.compile(r"^```(.*)$")


def _update_fence_state(line: str, current_fence: str | None) -> str | None:
    """Track whether we are currently inside a Markdown ``` code fence."""
    match = _FENCE_RE.match(line.strip())
    if not match:
        return current_fence
    if current_fence is None:
        return match.group(1).strip()
    return None


def split_slack_message(
    text: str,
    max_len: int = MAX_SLACK_CHUNK_CHARS,
) -> list[str]:
    """Split a long response into Slack-safe chunks while preserving code fences."""
    stripped = text.strip()
    if not stripped:
        return ["_(空白回覆)_"]
    if len(stripped) <= max_len:
        return [stripped]

    chunks: list[str] = []
    lines = stripped.splitlines(keepends=True)

    current_parts: list[str] = []
    current_len = 0
    open_fence: str | None = None

    def flush_chunk() -> None:
        nonlocal current_parts, current_len
        if not current_parts:
            return
        body = "".join(current_parts).rstrip()
        if open_fence is not None:
            body = f"{body}\n```"
        if body:
            chunks.append(body)
        current_parts = []
        current_len = 0
        if open_fence is not None:
            reopen = f"```{open_fence}\n" if open_fence else "```\n"
            current_parts.append(reopen)
            current_len = len(reopen)

    # Reserve room for closing ``` when inside a code block.
    reserve = 12

    for line in lines:
        if len(line) > max_len - reserve:
            if current_parts:
                flush_chunk()
            step = max(200, max_len - reserve)
            for idx in range(0, len(line), step):
                piece = line[idx : idx + step]
                chunks.append(piece.rstrip())
            open_fence = _update_fence_state(line, open_fence)
            continue

        if current_len + len(line) > max_len - reserve and current_parts:
            flush_chunk()

        current_parts.append(line)
        current_len += len(line)
        open_fence = _update_fence_state(line, open_fence)

    if current_parts:
        tail = "".join(current_parts).strip()
        if tail and tail not in {"```", f"```{open_fence}" if open_fence else "```"}:
            if open_fence is not None and not tail.endswith("```"):
                tail = f"{tail}\n```"
            chunks.append(tail)

    return chunks or [stripped[:max_len]]


def should_upload_as_file(
    text: str,
    threshold: int = FILE_UPLOAD_THRESHOLD_CHARS,
) -> bool:
    """Return True when the reply is large enough to upload as response.md."""
    return len(text.strip()) > threshold


def make_preview_summary(text: str, max_len: int = 1500) -> str:
    """Create a concise preview message when the full response is uploaded as a file."""
    cleaned = text.strip()
    if len(cleaned) <= max_len:
        return cleaned
    preview = cleaned[:max_len].rstrip()
    # Close dangling code fence in preview if needed.
    if preview.count("```") % 2 == 1:
        preview = f"{preview}\n```"
    return (
        f"{preview}\n\n"
        "---\n"
        "📎 回覆內容較長，完整結果已附檔上傳為 `response.md`。"
    )
