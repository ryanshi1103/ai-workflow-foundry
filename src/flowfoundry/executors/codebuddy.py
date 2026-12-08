"""Tencent CodeBuddy CLI adapter. The desktop WorkBuddy app is not the executor."""

from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from .cli_common import (
    ADAPTER_CAPABILITIES,
    base_probe,
    call_runner,
    classify_auth_text,
    combined_output,
    default_runner,
    execution_result,
    parse_json_result,
    redact_text,
)

PROVIDER_ID = "codebuddy"
DISPLAY_NAME = "Tencent WorkBuddy / CodeBuddy"
AUTH_ENV = ("CODEBUDDY_API_KEY",)
AUTH_PATHS = (".codebuddy", ".config/codebuddy", ".codebuddy.json")
LOCAL_CLI_VERSION: str | None = None


def inspect_codebuddy(
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    now: datetime | None = None,
    probe_help: bool = False,
) -> dict[str, Any]:
    moment = now or datetime.now().astimezone()
    probe = base_probe(
        provider=PROVIDER_ID,
        display_name=DISPLAY_NAME,
        executable="codebuddy",
        now=moment,
        which=which,
        runner=runner,
        environ=environ,
        home=home,
        auth_env=AUTH_ENV,
        auth_paths=AUTH_PATHS,
        route="codebuddy -p",
        cost_mode="UNKNOWN",
        probe_help=probe_help,
    )
    probe["capabilities"] = list(ADAPTER_CAPABILITIES)
    probe["brand_note"] = "CodeBuddy CLI is the execution provider. Desktop WorkBuddy is not driven."
    if probe["health"] == "WAITING_HUMAN_AUTH":
        probe["human_boundary"] = "OTHER"
        probe["error_message"] = (
            "CodeBuddy CLI opened the official browser login and is waiting for account approval."
        )
    return probe


def execute_codebuddy(
    prompt: str,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    cwd: Path | None = None,
    permission_ceiling: int = 1,
    allow_tools: bool = False,
    resume_session: str | None = None,
    output_format: str = "json",
    fallback_model: str | None = None,
    model: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    del cwd
    lookup = which or __import__("shutil").which
    resolved = lookup("codebuddy")
    if not resolved:
        return execution_result(
            status="unavailable",
            errors=["codebuddy CLI is not installed"],
            health="UNAVAILABLE",
        )
    if output_format not in {"text", "json", "stream-json"}:
        output_format = "json"
    command = [resolved, "-p", prompt, "--output-format", output_format]
    if model:
        command.extend(["--model", model])
    if fallback_model:
        command.extend(["--fallback-model", fallback_model])
    if resume_session:
        command.extend(["--resume", resume_session])
    if allow_tools and permission_ceiling >= 3:
        command.append("--dangerously-skip-permissions")
    run = runner or default_runner
    try:
        completed = call_runner(
            run,
            tuple(command),
            30,
            os.environ if environ is None else environ,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return execution_result(
            status="error",
            errors=[redact_text(exc, 300)],
            command=command,
            health="PROVIDER_ERROR",
        )
    events, summary = parse_json_result(completed.stdout or "")
    if not summary["final_message"]:
        summary["final_message"] = redact_text(completed.stdout or "", 4000)
    health = classify_auth_text(combined_output(completed))
    status = "completed" if completed.returncode == 0 and not health else "error"
    if health == "PLAN_REQUIRED":
        status = "plan_required"
    elif health == "RATE_LIMITED":
        status = "rate_limited"
    elif health == "QUOTA_EXHAUSTED":
        status = "quota_exhausted"
    elif health == "WAITING_HUMAN_AUTH":
        status = "auth_required"
    return execution_result(
        status=status,
        agent_response=summary["final_message"],
        session_id=summary["session_id"],
        usage=summary["usage"],
        events=events,
        errors=summary["errors"],
        command=command,
        health=health,
    )


def parse_codebuddy_stream(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return parse_json_result(text)


def request_codebuddy_specialist(
    prompt: str,
    *,
    responsible_worker: str,
    **kwargs: Any,
) -> dict[str, Any]:
    result = execute_codebuddy(prompt, **kwargs)
    result["role"] = "specialist"
    result["responsible_worker"] = responsible_worker
    result["ownership_transferred"] = False
    return result
