"""Async wrapper around the Antigravity CLI (`agy -p`) headless mode."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import os
from typing import Any

from .config import BotConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgyResult:
    """Normalized result from a headless `agy -p` invocation."""

    ok: bool
    conversation_id: str
    response: str
    error: str | None
    status: str
    duration_seconds: float | None
    stderr: str
    retried_fresh: bool = False


def _parse_json_envelope(stdout_text: str) -> dict[str, Any] | None:
    """Extract the JSON envelope printed by `agy --output-format json`."""
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: scan lines from the bottom in case diagnostic output preceded JSON.
    for line in reversed(stripped.splitlines()):
        candidate = line.strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _looks_like_missing_conversation(error_text: str, stderr_text: str) -> bool:
    """Detect whether agy failed because a resumed conversation ID is invalid/missing."""
    combined = f"{error_text}\n{stderr_text}".lower()
    if "conversation" not in combined:
        return False
    return any(
        marker in combined
        for marker in ("not found", "does not exist", "invalid", "expired", "unknown")
    )


def _append_auth_hint_if_needed(error_text: str, stderr_text: str) -> str:
    """Add actionable guidance when agy fails due to headless auth/keyring issues."""
    combined = f"{error_text}\n{stderr_text}".lower()
    if "authentication required" in combined or "keyring" in combined or "secret-service" in combined:
        return (
            f"{error_text}\n\n"
            "💡 排查提示：GCP VM 上的 `agy` 尚未完成登入或背景服務無法讀取系統 keyring。"
            "請 SSH 進 VM 執行一次 `agy` 完成 Remote SSH OAuth 登入，並確認 "
            "`systemctl --user` 與 `loginctl enable-linger` 已啟用（詳見 DEPLOY_GCP.md）。"
        )
    return error_text


class AgyRunner:
    """Executes Antigravity CLI prompts inside the configured workspace."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def build_command(
        self,
        prompt: str,
        conversation_id: str | None = None,
    ) -> list[str]:
        """Construct the `agy` CLI command list."""
        cmd = [
            self.config.agy_bin,
            "-p",
            prompt,
            "--output-format",
            "json",
            "--print-timeout",
            self.config.agy_timeout,
            "--disable-slash-commands",
        ]
        if self.config.agy_sandbox:
            cmd.append("--sandbox")
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        if self.config.agy_model:
            cmd.extend(["--model", self.config.agy_model])
        if self.config.agy_effort:
            cmd.extend(["--effort", self.config.agy_effort])
        return cmd

    async def _exec_once(
        self,
        prompt: str,
        conversation_id: str | None = None,
    ) -> AgyResult:
        self.config.agy_workspace.mkdir(parents=True, exist_ok=True)
        cmd = self.build_command(prompt, conversation_id=conversation_id)
        child_env = dict(os.environ)
        # Prevent concurrent background self-updater advisory locks in headless runs.
        child_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.config.agy_workspace),
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return AgyResult(
                ok=False,
                conversation_id="",
                response="",
                error=(
                    f"找不到 Antigravity CLI 執行檔 `{self.config.agy_bin}`。"
                    "請確認 VM 上已安裝 `agy` 並設定正確的 `AGY_BIN` 路徑。"
                ),
                status="ERROR",
                duration_seconds=None,
                stderr="",
            )

        stdout_bytes, stderr_bytes = await proc.communicate()
        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        envelope = _parse_json_envelope(stdout_text)
        if envelope is None:
            detail = stderr_text or stdout_text.strip() or f"exit code {proc.returncode}"
            err = _append_auth_hint_if_needed(
                f"agy 執行失敗（無法解析 JSON 輸出，exit={proc.returncode}）：{detail[:800]}",
                stderr_text,
            )
            return AgyResult(
                ok=False,
                conversation_id="",
                response="",
                error=err,
                status="ERROR",
                duration_seconds=None,
                stderr=stderr_text,
            )

        status = str(envelope.get("status") or ("SUCCESS" if proc.returncode == 0 else "ERROR"))
        conv_id = str(envelope.get("conversation_id") or conversation_id or "")
        response_text = str(envelope.get("response") or "")
        raw_error = str(envelope.get("error") or "")
        duration = envelope.get("duration_seconds")
        duration_seconds = float(duration) if isinstance(duration, (int, float)) else None

        if proc.returncode == 0 and status == "SUCCESS":
            return AgyResult(
                ok=True,
                conversation_id=conv_id,
                response=response_text.strip(),
                error=None,
                status=status,
                duration_seconds=duration_seconds,
                stderr=stderr_text,
            )

        base_error = raw_error or stderr_text or f"agy exited with status={status} (code={proc.returncode})"
        final_error = _append_auth_hint_if_needed(base_error, stderr_text)
        return AgyResult(
            ok=False,
            conversation_id=conv_id,
            response=response_text.strip(),
            error=final_error,
            status=status,
            duration_seconds=duration_seconds,
            stderr=stderr_text,
        )

    async def run(
        self,
        prompt: str,
        conversation_id: str | None = None,
    ) -> AgyResult:
        """Run a prompt via `agy`, automatically falling back to a fresh conversation if resume fails."""
        result = await self._exec_once(prompt, conversation_id=conversation_id)
        if (
            not result.ok
            and conversation_id
            and _looks_like_missing_conversation(result.error or "", result.stderr)
        ):
            logger.warning(
                "Conversation %s could not be resumed; retrying with a fresh conversation.",
                conversation_id,
            )
            fresh = await self._exec_once(prompt, conversation_id=None)
            return AgyResult(
                ok=fresh.ok,
                conversation_id=fresh.conversation_id,
                response=fresh.response,
                error=fresh.error,
                status=fresh.status,
                duration_seconds=fresh.duration_seconds,
                stderr=fresh.stderr,
                retried_fresh=True,
            )
        return result

    async def get_version(self) -> str:
        """Return the installed `agy --version` string or an error summary."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.agy_bin,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return f"not found ({self.config.agy_bin})"

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except asyncio.TimeoutError:
            proc.kill()
            return "timeout checking version"

        out = stdout_bytes.decode("utf-8", errors="replace").strip()
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        return out or err or f"exit={proc.returncode}"
