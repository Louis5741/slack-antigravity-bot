"""Tests for configuration loading and fail-closed validation."""

from pathlib import Path
import pytest

from slack_agy_bot.config import (
    ConfigError,
    DEFAULT_CLAUDE_OPUS_MODEL,
    DEFAULT_CLAUDE_SONNET_MODEL,
    DEFAULT_GOOGLE_MODEL,
    is_claude_model,
    is_google_model,
    load_config,
)


def _base_env() -> dict[str, str]:
    return {
        "SLACK_BOT_TOKEN": "xoxb-test-token",
        "SLACK_APP_TOKEN": "xapp-test-token",
        "ALLOWED_USER_IDS": "U111, U222",
    }


def test_load_config_valid_defaults() -> None:
    cfg = load_config(environ=_base_env())
    assert cfg.slack_bot_token == "xoxb-test-token"
    assert cfg.slack_app_token == "xapp-test-token"
    assert cfg.allowed_user_ids == frozenset({"U111", "U222"})
    assert cfg.agy_bin == "agy"
    assert cfg.agy_sandbox is True
    assert cfg.agy_timeout == "10m"
    assert cfg.agy_model is None
    assert cfg.agy_effort is None
    assert cfg.max_concurrent_runs == 2
    assert cfg.max_thread_context_messages == 30
    assert cfg.agy_workspace == Path("~/workspace").expanduser().resolve()
    assert cfg.claude_sonnet_model == DEFAULT_CLAUDE_SONNET_MODEL
    assert cfg.claude_opus_model == DEFAULT_CLAUDE_OPUS_MODEL
    assert cfg.google_fallback_model == DEFAULT_GOOGLE_MODEL
    assert cfg.default_model == DEFAULT_CLAUDE_SONNET_MODEL
    assert cfg.require_google_approval is True
    assert cfg.claude_low_quota_warn_pct == 10
    assert cfg.agy_mode == "auto"
    assert cfg.agy_routing_mode == "auto"
    assert cfg.quota_watch_interval_seconds == 300


def test_load_config_fail_closed_when_allowlist_empty() -> None:
    env = _base_env()
    env["ALLOWED_USER_IDS"] = " ,  "
    with pytest.raises(ConfigError, match="ALLOWED_USER_IDS"):
        load_config(environ=env)


def test_load_config_fail_closed_when_allowlist_missing() -> None:
    env = _base_env()
    del env["ALLOWED_USER_IDS"]
    with pytest.raises(ConfigError, match="ALLOWED_USER_IDS"):
        load_config(environ=env)


def test_load_config_validates_token_prefixes() -> None:
    env = _base_env()
    env["SLACK_BOT_TOKEN"] = "invalid-token"
    with pytest.raises(ConfigError, match="SLACK_BOT_TOKEN"):
        load_config(environ=env)

    env = _base_env()
    env["SLACK_APP_TOKEN"] = "xoxb-wrong-prefix"
    with pytest.raises(ConfigError, match="SLACK_APP_TOKEN"):
        load_config(environ=env)


def test_load_config_optional_fields() -> None:
    env = _base_env()
    env.update(
        {
            "AGY_SANDBOX": "false",
            "AGY_MODEL": "gemini-4-neon",
            "AGY_EFFORT": "high",
            "MAX_CONCURRENT_RUNS": "3",
            "MAX_THREAD_CONTEXT_MESSAGES": "0",
            "LOG_LEVEL": "debug",
        }
    )
    cfg = load_config(environ=env)
    assert cfg.agy_sandbox is False
    assert cfg.agy_model == "gemini-4-neon"
    assert cfg.agy_effort == "high"
    assert cfg.max_concurrent_runs == 3
    assert cfg.max_thread_context_messages == 0
    assert cfg.log_level == "DEBUG"


def test_claude_and_google_model_helpers_and_overrides() -> None:
    env = _base_env()
    env.update(
        {
            "AGY_SONNET_MODEL": "claude-sonnet-5-5-high",
            "AGY_OPUS_MODEL": "claude-opus-5-5-medium",
            "AGY_GOOGLE_MODEL": "gemini-4-carbon-medium",
            "REQUIRE_GOOGLE_APPROVAL": "false",
            "CLAUDE_LOW_QUOTA_WARN_PCT": "15",
            "AGY_MODE": "",
            "AGY_ROUTING_MODE": "sonnet",
            "QUOTA_WATCH_INTERVAL_SECONDS": "120",
        }
    )
    cfg = load_config(environ=env)
    assert cfg.default_model == "claude-sonnet-5-5-high"
    assert cfg.claude_opus_model == "claude-opus-5-5-medium"
    assert cfg.google_fallback_model == "gemini-4-carbon-medium"
    assert cfg.require_google_approval is False
    assert cfg.claude_low_quota_warn_pct == 15
    assert cfg.agy_mode == ""
    assert cfg.agy_routing_mode == "sonnet"
    assert cfg.quota_watch_interval_seconds == 120

    assert is_claude_model("claude-sonnet-5-5-medium") is True
    assert is_claude_model("Claude-Opus-5-5-High") is True
    assert is_google_model("claude-sonnet-5-5-medium") is False
    assert is_google_model("gemini-4-neon-medium") is True


def test_muse_mail_config_defaults_transports_and_validation() -> None:
    default_cfg = load_config(environ=_base_env())
    assert default_cfg.muse_email_to is None
    assert default_cfg.muse_transport == "none"
    assert default_cfg.muse_trigger_enabled is False
    assert default_cfg.muse_smtp_port == 465

    # Webhook takes precedence over SMTP when both are configured
    both_env = _base_env()
    both_env.update(
        {
            "MUSE_EMAIL_TO": "agent@muse.ai",
            "MUSE_WEBHOOK_URL": "https://script.google.com/macros/s/id/exec",
            "MUSE_WEBHOOK_SECRET": "secret123",
            "MUSE_SMTP_HOST": "smtp.gmail.com",
            "MUSE_SMTP_USER": "me@gmail.com",
            "MUSE_SMTP_PASSWORD": "pw",
            "MUSE_DEFAULT_CHANNEL_NAME": "ai-room",
        }
    )
    both_cfg = load_config(environ=both_env)
    assert both_cfg.muse_transport == "webhook"
    assert both_cfg.muse_trigger_enabled is True
    assert both_cfg.muse_default_channel_name == "ai-room"

    # SMTP fallback when webhook is unset
    smtp_env = _base_env()
    smtp_env.update(
        {
            "MUSE_EMAIL_TO": "agent@muse.ai",
            "MUSE_SMTP_HOST": "smtp.gmail.com",
            "MUSE_SMTP_PORT": "587",
            "MUSE_SMTP_USER": "me@gmail.com",
            "MUSE_SMTP_PASSWORD": "pw",
            "MUSE_SMTP_FROM": "sender@gmail.com",
        }
    )
    smtp_cfg = load_config(environ=smtp_env)
    assert smtp_cfg.muse_transport == "smtp"
    assert smtp_cfg.muse_trigger_enabled is True
    assert smtp_cfg.muse_smtp_port == 587
    assert smtp_cfg.muse_smtp_from == "sender@gmail.com"

    # Invalid webhook URL raises ConfigError
    bad_env = _base_env()
    bad_env["MUSE_WEBHOOK_URL"] = "ftp://invalid.example.com"
    with pytest.raises(ConfigError, match="MUSE_WEBHOOK_URL"):
        load_config(environ=bad_env)
