"""Tests for automatic Sonnet/Opus complexity routing."""

from slack_agy_bot.model_router import choose_claude_model

SONNET = "claude-sonnet-5-5-medium"
OPUS = "claude-opus-5-5-high"


def test_simple_prompts_route_to_sonnet() -> None:
    model, reason = choose_claude_model("幫我寫一個 hello world", SONNET, OPUS)
    assert model == SONNET
    assert reason == "一般任務"

    model2, _ = choose_claude_model("What is the weather in Taipei?", SONNET, OPUS)
    assert model2 == SONNET


def test_complex_keywords_and_length_route_to_opus() -> None:
    model, reason = choose_claude_model("請幫我設計這套微服務的系統設計與架構", SONNET, OPUS)
    assert model == OPUS
    assert "架構" in reason or "系統設計" in reason

    model_en, _ = choose_claude_model("Please debug and find the root cause", SONNET, OPUS)
    assert model_en == OPUS

    long_prompt = "x" * 500
    model_long, reason_long = choose_claude_model(long_prompt, SONNET, OPUS)
    assert model_long == OPUS
    assert "長篇" in reason_long

    code_prompt = "請檢查以下程式碼問題：\n```python\n" + ("print(1)\n" * 30) + "```"
    model_code, _ = choose_claude_model(code_prompt, SONNET, OPUS)
    assert model_code == OPUS
