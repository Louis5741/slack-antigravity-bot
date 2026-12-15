"""Smart automatic routing between Claude Sonnet and Claude Opus."""

from __future__ import annotations

_COMPLEXITY_KEYWORDS = (
    "架構",
    "重構",
    "系統設計",
    "深度分析",
    "詳細規劃",
    "深入",
    "完整方案",
    "根因",
    "除錯",
    "排錯",
    "效能優化",
    "安全性審查",
    "程式碼審查",
    "code review",
    "architect",
    "refactor",
    "system design",
    "root cause",
    "deep dive",
    "migration",
    "trade-off",
    "tradeoff",
    "debug",
    "optimize",
    "audit",
    "security review",
)


def choose_claude_model(
    prompt: str,
    sonnet_model: str,
    opus_model: str,
) -> tuple[str, str]:
    """Select Claude Opus for complex tasks and Claude Sonnet for routine tasks."""
    stripped = prompt.strip()
    lowered = stripped.lower()

    for keyword in _COMPLEXITY_KEYWORDS:
        if keyword in lowered:
            return opus_model, f"複雜度關鍵字「{keyword}」"

    if len(stripped) >= 500:
        return opus_model, "長篇複雜需求"

    if "```" in stripped and len(stripped) >= 200:
        return opus_model, "包含多段程式碼"

    return sonnet_model, "一般任務"
