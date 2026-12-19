"""Configuration loading and validation for slack-agy-bot."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Mapping

from dotenv import load_dotenv


DEFAULT_CLAUDE_SONNET_MODEL = "claude-sonnet-5-5-medium"
DEFAULT_CLAUDE_OPUS_MODEL = "claude-opus-5-5-high"
DEFAULT_GOOGLE_MODEL = "gemini-4-neon-medium"


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def is_claude_model(model: str) -> bool:
    """Return True when the model slug targets an Anthropic Claude model."""
    return model.strip().lower().startswith("claude-")


def is_google_model(model: str) -> bool:
    """Return True when the model slug targets a Google/Gemini model."""
    return not is_claude_model(model)


def parse_bool(value: str | None, default: bool = True) -> bool:
    """Parse common boolean strings into a bool."""
    if value is None or value.strip() == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str | None, default: int, name: str, minimum: int) -> int:
    """Parse an integer configuration value and enforce a lower bound."""
    if value is None or value.strip() == "":
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from exc
    if parsed < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


def _parse_float(value: str | None, default: float, name: str, minimum: float) -> float:
    """Parse a float configuration value and enforce a lower bound."""
    if value is None or value.strip() == "":
        return default
    try:
        parsed = float(value.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {value!r}") from exc
    if parsed < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {parsed}")
    return parsed


@dataclass(frozen=True)
class BotConfig:
    """Validated runtime configuration for SlackAgyBot."""

    slack_bot_token: str
    slack_app_token: str
    allowed_user_ids: frozenset[str]
    agy_bin: str
    agy_workspace: Path
    agy_sandbox: bool
    agy_timeout: str
    agy_model: str | None
    agy_effort: str | None
    state_db_path: Path
    max_concurrent_runs: int
    max_thread_context_messages: int
    log_level: str
    claude_sonnet_model: str = DEFAULT_CLAUDE_SONNET_MODEL
    claude_opus_model: str = DEFAULT_CLAUDE_OPUS_MODEL
    google_fallback_model: str = DEFAULT_GOOGLE_MODEL
    require_google_approval: bool = True
    claude_low_quota_warn_pct: int = 10
    agy_mode: str = "auto"
    agy_routing_mode: str = "auto"
    quota_watch_interval_seconds: int = 300
    muse_email_to: str | None = None
    muse_webhook_url: str | None = None
    muse_webhook_secret: str | None = None
    muse_smtp_host: str | None = None
    muse_smtp_port: int = 465
    muse_smtp_user: str | None = None
    muse_smtp_password: str | None = None
    muse_smtp_from: str | None = None
    muse_default_channel_name: str | None = None
    muse_slack_user_id: str | None = None
    discuss_default_rounds: int = 2
    discuss_max_rounds: int = 3
    discuss_muse_wait_timeout_seconds: int = 180
    discuss_poll_interval_seconds: float = 5.0
    discuss_muse_settle_seconds: float = 4.0

    @property
    def default_model(self) -> str:
        """Return the default model slug, preferring Claude Sonnet when AGY_MODEL is unset."""
        return self.agy_model or self.claude_sonnet_model

    @property
    def muse_transport(self) -> str:
        """Return the active Muse Mail transport ('webhook', 'smtp', or 'none')."""
        if not self.muse_email_to:
            return "none"
        if self.muse_webhook_url:
            return "webhook"
        if self.muse_smtp_host and self.muse_smtp_user and self.muse_smtp_password:
            return "smtp"
        return "none"

    @property
    def muse_trigger_enabled(self) -> bool:
        """Return True when Muse Mail wake-up is fully configured."""
        return self.muse_transport != "none"


def load_config(
    env_path: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> BotConfig:
    """Load and validate configuration from environment variables (and optional .env)."""
    if environ is None:
        load_dotenv(dotenv_path=env_path)
        env: Mapping[str, str] = os.environ
    else:
        env = environ

    bot_token = (env.get("SLACK_BOT_TOKEN") or "").strip()
    if not bot_token.startswith("xoxb-"):
        raise ConfigError("SLACK_BOT_TOKEN is required and must start with 'xoxb-'.")

    app_token = (env.get("SLACK_APP_TOKEN") or "").strip()
    if not app_token.startswith("xapp-"):
        raise ConfigError("SLACK_APP_TOKEN is required and must start with 'xapp-'.")

    raw_allowed = env.get("ALLOWED_USER_IDS") or ""
    allowed_user_ids = frozenset(
        item.strip() for item in raw_allowed.split(",") if item.strip()
    )
    if not allowed_user_ids:
        raise ConfigError(
            "ALLOWED_USER_IDS must contain at least one Slack User ID (fail-closed)."
        )

    agy_bin = (env.get("AGY_BIN") or "agy").strip() or "agy"
    workspace_raw = (env.get("AGY_WORKSPACE") or "~/workspace").strip() or "~/workspace"
    agy_workspace = Path(workspace_raw).expanduser().resolve()

    agy_sandbox = parse_bool(env.get("AGY_SANDBOX"), default=True)
    agy_timeout = (env.get("AGY_TIMEOUT") or "10m").strip() or "10m"

    agy_model_raw = (env.get("AGY_MODEL") or "").strip()
    agy_model = agy_model_raw or None

    agy_effort_raw = (env.get("AGY_EFFORT") or "").strip()
    agy_effort = agy_effort_raw or None

    db_raw = (env.get("STATE_DB_PATH") or "./data/state.db").strip() or "./data/state.db"
    state_db_path = Path(db_raw).expanduser().resolve()

    max_concurrent_runs = _parse_int(
        env.get("MAX_CONCURRENT_RUNS"),
        default=2,
        name="MAX_CONCURRENT_RUNS",
        minimum=1,
    )
    max_thread_context_messages = _parse_int(
        env.get("MAX_THREAD_CONTEXT_MESSAGES"),
        default=30,
        name="MAX_THREAD_CONTEXT_MESSAGES",
        minimum=0,
    )
    log_level = (env.get("LOG_LEVEL") or "INFO").strip().upper() or "INFO"

    claude_sonnet_model = (
        env.get("AGY_SONNET_MODEL") or DEFAULT_CLAUDE_SONNET_MODEL
    ).strip() or DEFAULT_CLAUDE_SONNET_MODEL
    claude_opus_model = (
        env.get("AGY_OPUS_MODEL") or DEFAULT_CLAUDE_OPUS_MODEL
    ).strip() or DEFAULT_CLAUDE_OPUS_MODEL
    google_fallback_model = (
        env.get("AGY_GOOGLE_MODEL") or DEFAULT_GOOGLE_MODEL
    ).strip() or DEFAULT_GOOGLE_MODEL
    require_google_approval = parse_bool(
        env.get("REQUIRE_GOOGLE_APPROVAL"),
        default=True,
    )
    claude_low_quota_warn_pct = _parse_int(
        env.get("CLAUDE_LOW_QUOTA_WARN_PCT"),
        default=10,
        name="CLAUDE_LOW_QUOTA_WARN_PCT",
        minimum=0,
    )
    agy_mode = (env.get("AGY_MODE") if env.get("AGY_MODE") is not None else "auto").strip()
    agy_routing_mode = (env.get("AGY_ROUTING_MODE") or "auto").strip().lower() or "auto"
    if agy_routing_mode not in {"auto", "sonnet"}:
        raise ConfigError(
            f"AGY_ROUTING_MODE must be 'auto' or 'sonnet', got {agy_routing_mode!r}"
        )
    quota_watch_interval_seconds = _parse_int(
        env.get("QUOTA_WATCH_INTERVAL_SECONDS"),
        default=300,
        name="QUOTA_WATCH_INTERVAL_SECONDS",
        minimum=10,
    )

    muse_email_to = (env.get("MUSE_EMAIL_TO") or "").strip() or None
    muse_webhook_url = (env.get("MUSE_WEBHOOK_URL") or "").strip() or None
    if muse_webhook_url and not muse_webhook_url.lower().startswith(("http://", "https://")):
        raise ConfigError(
            f"MUSE_WEBHOOK_URL must start with 'http://' or 'https://', got {muse_webhook_url!r}"
        )
    muse_webhook_secret = (env.get("MUSE_WEBHOOK_SECRET") or "").strip() or None
    muse_smtp_host = (env.get("MUSE_SMTP_HOST") or "").strip() or None
    muse_smtp_port = _parse_int(
        env.get("MUSE_SMTP_PORT"),
        default=465,
        name="MUSE_SMTP_PORT",
        minimum=1,
    )
    muse_smtp_user = (env.get("MUSE_SMTP_USER") or "").strip() or None
    muse_smtp_password = (env.get("MUSE_SMTP_PASSWORD") or "").strip() or None
    muse_smtp_from = (env.get("MUSE_SMTP_FROM") or "").strip() or None
    muse_default_channel_name = (env.get("MUSE_DEFAULT_CHANNEL_NAME") or "").strip() or None
    muse_slack_user_id = (env.get("MUSE_SLACK_USER_ID") or "").strip() or None
    discuss_default_rounds = _parse_int(
        env.get("DISCUSS_DEFAULT_ROUNDS"),
        default=2,
        name="DISCUSS_DEFAULT_ROUNDS",
        minimum=1,
    )
    discuss_max_rounds = _parse_int(
        env.get("DISCUSS_MAX_ROUNDS"),
        default=3,
        name="DISCUSS_MAX_ROUNDS",
        minimum=1,
    )
    if discuss_default_rounds > discuss_max_rounds:
        raise ConfigError(
            f"DISCUSS_DEFAULT_ROUNDS ({discuss_default_rounds}) cannot exceed "
            f"DISCUSS_MAX_ROUNDS ({discuss_max_rounds})."
        )
    discuss_muse_wait_timeout_seconds = _parse_int(
        env.get("DISCUSS_MUSE_WAIT_TIMEOUT_SECONDS"),
        default=180,
        name="DISCUSS_MUSE_WAIT_TIMEOUT_SECONDS",
        minimum=10,
    )
    discuss_poll_interval_seconds = _parse_float(
        env.get("DISCUSS_POLL_INTERVAL_SECONDS"),
        default=5.0,
        name="DISCUSS_POLL_INTERVAL_SECONDS",
        minimum=1.0,
    )
    discuss_muse_settle_seconds = _parse_float(
        env.get("DISCUSS_MUSE_SETTLE_SECONDS"),
        default=4.0,
        name="DISCUSS_MUSE_SETTLE_SECONDS",
        minimum=0.0,
    )

    return BotConfig(
        slack_bot_token=bot_token,
        slack_app_token=app_token,
        allowed_user_ids=allowed_user_ids,
        agy_bin=agy_bin,
        agy_workspace=agy_workspace,
        agy_sandbox=agy_sandbox,
        agy_timeout=agy_timeout,
        agy_model=agy_model,
        agy_effort=agy_effort,
        state_db_path=state_db_path,
        max_concurrent_runs=max_concurrent_runs,
        max_thread_context_messages=max_thread_context_messages,
        log_level=log_level,
        claude_sonnet_model=claude_sonnet_model,
        claude_opus_model=claude_opus_model,
        google_fallback_model=google_fallback_model,
        require_google_approval=require_google_approval,
        claude_low_quota_warn_pct=claude_low_quota_warn_pct,
        agy_mode=agy_mode,
        agy_routing_mode=agy_routing_mode,
        quota_watch_interval_seconds=quota_watch_interval_seconds,
        muse_email_to=muse_email_to,
        muse_webhook_url=muse_webhook_url,
        muse_webhook_secret=muse_webhook_secret,
        muse_smtp_host=muse_smtp_host,
        muse_smtp_port=muse_smtp_port,
        muse_smtp_user=muse_smtp_user,
        muse_smtp_password=muse_smtp_password,
        muse_smtp_from=muse_smtp_from,
        muse_default_channel_name=muse_default_channel_name,
        muse_slack_user_id=muse_slack_user_id,
        discuss_default_rounds=discuss_default_rounds,
        discuss_max_rounds=discuss_max_rounds,
        discuss_muse_wait_timeout_seconds=discuss_muse_wait_timeout_seconds,
        discuss_poll_interval_seconds=discuss_poll_interval_seconds,
        discuss_muse_settle_seconds=discuss_muse_settle_seconds,
    )
