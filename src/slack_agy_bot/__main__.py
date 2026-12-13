"""Entry point for running `python -m slack_agy_bot`."""

from __future__ import annotations

import asyncio
import logging
import sys

from .bot import SlackAgyBot
from .config import ConfigError, load_config


def main() -> int:
    """Load configuration, initialize SlackAgyBot, and run until interrupted."""
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"[slack-agy-bot] Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logger = logging.getLogger("slack_agy_bot")
    logger.info(
        "Starting slack-agy-bot (workspace=%s, sandbox=%s, allowlist_users=%d, max_concurrent=%d)",
        config.agy_workspace,
        config.agy_sandbox,
        len(config.allowed_user_ids),
        config.max_concurrent_runs,
    )

    bot = SlackAgyBot(config)
    try:
        asyncio.run(bot.start())
    except KeyboardInterrupt:
        logger.info("Shutting down on KeyboardInterrupt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
