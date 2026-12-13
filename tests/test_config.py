"""Tests for configuration loading and fail-closed validation."""

from pathlib import Path
import pytest

from slack_agy_bot.config import ConfigError, load_config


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
