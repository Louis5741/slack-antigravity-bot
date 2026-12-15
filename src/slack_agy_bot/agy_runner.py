"""Async wrapper around the Antigravity CLI (`agy -p`) headless mode."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import inspect
import json
import logging
import os
import time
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


@dataclass(frozen=True)
class StreamProgress:
    """Incremental progress emitted by `agy --output-format stream-json`."""

    step_type: str
    state: str
    text_preview: str
    elapsed_seconds: float
    model: str | None = None


ProgressCallback = Callable[[StreamProgress], Awaitable[None] | None]


@dataclass(frozen=True)
class QuotaBucket:
    """Single quota bucket returned by `agy usage --json`."""

    id: str
    name: str
    window: str
    remaining_fraction: float
    reset_time: str | None = None

    @property
    def remaining_pct(self) -> int:
        """Return remaining percentage rounded to integer 0..100."""
        clamped = max(0.0, min(1.0, self.remaining_fraction))
        return round(clamped * 100)


@dataclass(frozen=True)
class QuotaSnapshot:
    """Parsed Claude and Gemini quota limits from `agy usage --json`."""

    claude_5h: QuotaBucket | None
    claude_weekly: QuotaBucket | None
    gemini_5h: QuotaBucket | None
    gemini_weekly: QuotaBucket | None
    raw_text: str = ""

    @property
    def claude_exhausted(self) -> bool:
        """Return True if either Claude 5-hour or weekly quota has reached 0."""
        if self.claude_5h is not None and self.claude_5h.remaining_fraction <= 0.0:
            return True
        if self.claude_weekly is not None and self.claude_weekly.remaining_fraction <= 0.0:
            return True
        return False

    @property
    def claude_min_remaining_pct(self) -> int | None:
        """Return the minimum remaining percentage across available Claude buckets."""
        buckets = [b for b in (self.claude_5h, self.claude_weekly) if b is not None]
        if not buckets:
            return None
        return min(b.remaining_pct for b in buckets)

    @property
    def claude_reset_time(self) -> str | None:
        """Return the reset_time of the exhausted or earliest-resetting Claude bucket."""
        if self.claude_5h is not None and self.claude_5h.remaining_fraction <= 0.0:
            return self.claude_5h.reset_time
        if self.claude_weekly is not None and self.claude_weekly.remaining_fraction <= 0.0:
            return self.claude_weekly.reset_time
        for bucket in (self.claude_5h, self.claude_weekly):
            if bucket is not None and bucket.reset_time:
                return bucket.reset_time
        return None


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


def _parse_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one NDJSON line emitted by `agy --output-format stream-json`."""
    stripped = line.strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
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


_QUOTA_ERROR_MARKERS = (
    "quota",
    "rate limit",
    "rate_limit",
    "resource_exhausted",
    "limit reached",
    "limit exceeded",
    "insufficient quota",
    "out of quota",
    "weekly limit",
    "5-hour limit",
    "five hour limit",
    "429",
)


def looks_like_quota_error(error_text: str, stderr_text: str) -> bool:
    """Detect whether an agy failure was caused by model quota or rate-limit exhaustion."""
    combined = f"{error_text}\n{stderr_text}".lower()
    return any(marker in combined for marker in _QUOTA_ERROR_MARKERS)


_TAIPEI_TZ = timezone(timedelta(hours=8))


def format_reset_time_taipei(iso_str: str | None) -> str:
    """Format an ISO-8601 UTC timestamp in Asia/Taipei (UTC+8) for Slack display."""
    if not iso_str or not iso_str.strip():
        return "（未提供）"
    raw = iso_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return iso_str.strip()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone(_TAIPEI_TZ)
    return local_dt.strftime("%Y-%m-%d %H:%M (UTC+8)")


def parse_usage_json(stdout_text: str) -> QuotaSnapshot | None:
    """Parse `agy usage --json` output into a structured QuotaSnapshot."""
    envelope = _parse_json_envelope(stdout_text)
    if envelope is None:
        return None
    command = envelope.get("command")
    if not isinstance(command, dict):
        return None
    data = command.get("data")
    if not isinstance(data, dict):
        return None
    groups = data.get("groups")
    if not isinstance(groups, list):
        return None

    claude_5h: QuotaBucket | None = None
    claude_weekly: QuotaBucket | None = None
    gemini_5h: QuotaBucket | None = None
    gemini_weekly: QuotaBucket | None = None

    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or "").lower()
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for raw_bucket in buckets:
            if not isinstance(raw_bucket, dict):
                continue
            b_id = str(raw_bucket.get("id") or "")
            window = str(raw_bucket.get("window") or "").lower()
            try:
                fraction = float(raw_bucket.get("remaining_fraction", 0.0))
            except (TypeError, ValueError):
                fraction = 0.0
            reset_raw = raw_bucket.get("reset_time")
            bucket = QuotaBucket(
                id=b_id,
                name=str(raw_bucket.get("name") or b_id),
                window=window,
                remaining_fraction=fraction,
                reset_time=str(reset_raw) if reset_raw else None,
            )

            lower_id = b_id.lower()
            if lower_id == "3p-5h" or ("claude" in group_name and window == "5h"):
                claude_5h = bucket
            elif lower_id == "3p-weekly" or ("claude" in group_name and window == "weekly"):
                claude_weekly = bucket
            elif lower_id == "gemini-5h" or ("gemini" in group_name and window == "5h"):
                gemini_5h = bucket
            elif lower_id == "gemini-weekly" or ("gemini" in group_name and window == "weekly"):
                gemini_weekly = bucket

    if not any((claude_5h, claude_weekly, gemini_5h, gemini_weekly)):
        return None

    return QuotaSnapshot(
        claude_5h=claude_5h,
        claude_weekly=claude_weekly,
        gemini_5h=gemini_5h,
        gemini_weekly=gemini_weekly,
        raw_text=str(envelope.get("response") or "").strip(),
    )


class AgyRunner:
    """Executes Antigravity CLI prompts inside the configured workspace."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def build_command(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
        output_format: str = "json",
    ) -> list[str]:
        """Construct the `agy` CLI command list."""
        cmd = [
            self.config.agy_bin,
            "-p",
            prompt,
            "--output-format",
            output_format,
            "--print-timeout",
            self.config.agy_timeout,
            "--disable-slash-commands",
        ]
        if self.config.agy_mode:
            cmd.extend(["--mode", self.config.agy_mode])
        if self.config.agy_sandbox:
            cmd.append("--sandbox")
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        effective_model = model if model is not None else self.config.agy_model
        if effective_model:
            cmd.extend(["--model", effective_model])
        if self.config.agy_effort:
            cmd.extend(["--effort", self.config.agy_effort])
        return cmd

    async def _terminate_process(self, proc: Any) -> None:
        """Gracefully terminate and reap a subprocess."""
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                return
            await proc.wait()

    def _result_from_envelope(
        self,
        envelope: dict[str, Any],
        returncode: int | None,
        conversation_id: str | None,
        stderr_text: str,
        fallback_response: str = "",
    ) -> AgyResult:
        status = str(envelope.get("status") or ("SUCCESS" if returncode == 0 else "ERROR"))
        conv_id = str(envelope.get("conversation_id") or conversation_id or "")
        response_text = str(envelope.get("response") or fallback_response or "")
        raw_error = str(envelope.get("error") or "")
        duration = envelope.get("duration_seconds")
        duration_seconds = float(duration) if isinstance(duration, (int, float)) else None

        if returncode == 0 and status == "SUCCESS":
            return AgyResult(
                ok=True,
                conversation_id=conv_id,
                response=response_text.strip(),
                error=None,
                status=status,
                duration_seconds=duration_seconds,
                stderr=stderr_text,
            )

        base_error = (
            raw_error
            or stderr_text
            or f"agy exited with status={status} (code={returncode})"
        )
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

    async def _exec_once(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
    ) -> AgyResult:
        self.config.agy_workspace.mkdir(parents=True, exist_ok=True)
        cmd = self.build_command(
            prompt,
            conversation_id=conversation_id,
            model=model,
            output_format="json",
        )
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

        return self._result_from_envelope(
            envelope=envelope,
            returncode=proc.returncode,
            conversation_id=conversation_id,
            stderr_text=stderr_text,
        )

    async def _exec_streaming_once(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgyResult:
        self.config.agy_workspace.mkdir(parents=True, exist_ok=True)
        cmd = self.build_command(
            prompt,
            conversation_id=conversation_id,
            model=model,
            output_format="stream-json",
        )
        child_env = dict(os.environ)
        child_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        started_at = time.monotonic()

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

        assert proc.stdout is not None
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(proc.stderr.read())

        conv_id = conversation_id or ""
        active_model = model
        accumulated_parts: list[str] = []
        raw_non_json: list[str] = []
        result_payload: dict[str, Any] | None = None

        async def _emit(step_type: str, state: str) -> None:
            if on_progress is None:
                return
            preview = "".join(accumulated_parts).strip()
            progress = StreamProgress(
                step_type=step_type,
                state=state,
                text_preview=preview,
                elapsed_seconds=max(0.0, time.monotonic() - started_at),
                model=active_model,
            )
            maybe = on_progress(progress)
            if inspect.isawaitable(maybe):
                await maybe

        cancelled = False
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break

            read_task = asyncio.create_task(proc.stdout.readline())
            if cancel_event is None:
                raw_line = await read_task
            else:
                cancel_task = asyncio.create_task(cancel_event.wait())
                done, pending = await asyncio.wait(
                    {read_task, cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except asyncio.CancelledError:
                        pass
                if cancel_task in done and cancel_event.is_set():
                    cancelled = True
                    break
                raw_line = read_task.result()

            if not raw_line:
                break

            line_text = raw_line.decode("utf-8", errors="replace").strip()
            if not line_text:
                continue

            obj = _parse_stream_line(line_text)
            if obj is None:
                raw_non_json.append(line_text)
                continue

            event_type = str(obj.get("event") or "")
            if obj.get("conversation_id"):
                conv_id = str(obj["conversation_id"])

            if event_type == "init":
                init_data = obj.get("init")
                if isinstance(init_data, dict) and init_data.get("model"):
                    active_model = str(init_data["model"])
                await _emit("init", "ACTIVE")
            elif event_type == "step_update":
                step = obj.get("step_update")
                if isinstance(step, dict):
                    if step.get("conversation_id"):
                        conv_id = str(step["conversation_id"])
                    step_type = str(step.get("step_type") or "working")
                    state = str(step.get("state") or "ACTIVE")
                    delta = step.get("text_delta")
                    if step_type == "agent_response" and isinstance(delta, str) and delta:
                        accumulated_parts.append(delta)
                    await _emit(step_type, state)
            elif event_type == "result":
                res_obj = obj.get("result")
                if isinstance(res_obj, dict):
                    result_payload = res_obj

        if cancelled:
            await self._terminate_process(proc)
            stderr_bytes = await stderr_task
            stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
            return AgyResult(
                ok=False,
                conversation_id=conv_id,
                response="",
                error="任務已由使用者中止。",
                status="CANCELLED",
                duration_seconds=max(0.0, time.monotonic() - started_at),
                stderr=stderr_text,
            )

        await proc.wait()
        stderr_bytes = await stderr_task
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if result_payload is not None:
            return self._result_from_envelope(
                envelope=result_payload,
                returncode=proc.returncode,
                conversation_id=conv_id or conversation_id,
                stderr_text=stderr_text,
                fallback_response="".join(accumulated_parts),
            )

        accumulated = "".join(accumulated_parts).strip()
        if proc.returncode == 0 and accumulated:
            return AgyResult(
                ok=True,
                conversation_id=conv_id,
                response=accumulated,
                error=None,
                status="SUCCESS",
                duration_seconds=max(0.0, time.monotonic() - started_at),
                stderr=stderr_text,
            )

        detail = stderr_text or "\n".join(raw_non_json[-5:]).strip() or f"exit code {proc.returncode}"
        err = _append_auth_hint_if_needed(
            f"agy 執行失敗（exit={proc.returncode}）：{detail[:800]}",
            stderr_text,
        )
        return AgyResult(
            ok=False,
            conversation_id=conv_id,
            response=accumulated,
            error=err,
            status="ERROR",
            duration_seconds=max(0.0, time.monotonic() - started_at),
            stderr=stderr_text,
        )

    async def run(
        self,
        prompt: str,
        conversation_id: str | None = None,
        model: str | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AgyResult:
        """Run a prompt via `agy`, automatically falling back to a fresh conversation if resume fails."""
        if on_progress is None and cancel_event is None:
            result = await self._exec_once(prompt, conversation_id=conversation_id, model=model)
        else:
            result = await self._exec_streaming_once(
                prompt,
                conversation_id=conversation_id,
                model=model,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        if (
            not result.ok
            and result.status != "CANCELLED"
            and conversation_id
            and _looks_like_missing_conversation(result.error or "", result.stderr)
        ):
            logger.warning(
                "Conversation %s could not be resumed; retrying with a fresh conversation.",
                conversation_id,
            )
            if on_progress is None and cancel_event is None:
                fresh = await self._exec_once(prompt, conversation_id=None, model=model)
            else:
                fresh = await self._exec_streaming_once(
                    prompt,
                    conversation_id=None,
                    model=model,
                    on_progress=on_progress,
                    cancel_event=cancel_event,
                )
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

    async def get_usage(self) -> QuotaSnapshot | None:
        """Fetch account quota usage via `agy usage --json`."""
        child_env = dict(os.environ)
        child_env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        try:
            proc = await asyncio.create_subprocess_exec(
                self.config.agy_bin,
                "usage",
                "--json",
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            return None

        try:
            stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except asyncio.TimeoutError:
            proc.kill()
            return None

        if proc.returncode != 0:
            return None
        return parse_usage_json(stdout_bytes.decode("utf-8", errors="replace"))
