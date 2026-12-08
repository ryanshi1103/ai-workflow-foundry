"""Muse Code adapter. Official CLI only; no Muse App scraping and no purchases."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ..providers.runtime import isoformat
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

PROVIDER_ID = "muse"
DISPLAY_NAME = "Muse Code"
AUTH_ENV = ("META_API_KEY", "MODEL_API_KEY")
AUTH_PATHS = (".muse", ".config/muse", ".local/share/muse")
_REGION_OBSERVATION = Path(".config") / "muse" / "flowfoundry-observation.json"


def _region_not_supported(home: Path) -> bool:
    """True when a prior official login observed a region block. The file has no secrets."""

    path = home / _REGION_OBSERVATION
    if not path.is_file():
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("reason") == "REGION_NOT_SUPPORTED"


def inspect_muse(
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
        executable="muse",
        now=moment,
        which=which,
        runner=runner,
        environ=environ,
        home=home,
        auth_env=AUTH_ENV,
        auth_paths=AUTH_PATHS,
        route="muse exec",
        cost_mode="UNKNOWN",
        probe_help=probe_help,
    )
    probe["capabilities"] = list(ADAPTER_CAPABILITIES)
    if probe["health"] == "WAITING_HUMAN_AUTH" and _region_not_supported(home or Path.home()):
        probe.update(
            health="BLOCKED_EXTERNAL",
            reason="REGION_NOT_SUPPORTED",
            request_capability="unavailable",
            retryable=False,
            authenticated=False,
            quota_quality="UNKNOWN",
            quota_status="UNKNOWN",
            remaining_percent=None,
            human_boundary="REGION_NOT_SUPPORTED",
            error_message="模型 API 未对你所在地区开放",
        )
        return probe
    if probe["health"] == "WAITING_HUMAN_AUTH":
        probe["human_boundary"] = "OTHER"
        probe["error_message"] = (
            "Muse login is waiting for browser approval of the official device code."
        )
    if probe["health"] == "UNKNOWN" and probe["authenticated"]:
        probe["note"] = (
            "A Muse credential is present, but entitlement and remaining quota "
            "were not observed. UNKNOWN is not zero, and AVAILABLE is not assumed."
        )
    return probe


def execute_muse(
    prompt: str,
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    cwd: Path | None = None,
    permission_ceiling: int = 1,
    allow_tools: bool = False,
    resume_session: str | None = None,
    help_text: str = "",
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    del permission_ceiling, allow_tools
    lookup = which or __import__("shutil").which
    resolved = lookup("muse")
    if not resolved:
        return execution_result(
            status="unavailable",
            errors=["muse CLI is not installed"],
            health="UNAVAILABLE",
        )
    folded_help = help_text.casefold()
    if resume_session and "no-session" in folded_help:
        return execution_result(
            status="unsupported",
            errors=["this Muse build has no confirmed session resume"],
            health="UNKNOWN",
        )
    # Muse Code 1.4.2 headless contract: `muse exec --json` and
    # `muse exec --json --session-id <uuid>`. `muse resume` is the interactive picker.
    command = [resolved, "exec", "--json"]
    if resume_session:
        command.extend(["--session-id", resume_session])
    command.append(prompt)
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
    output = combined_output(completed)
    health = classify_auth_text(output)
    events, summary = parse_json_result(completed.stdout or "")
    if not summary["final_message"]:
        summary["final_message"] = redact_text(completed.stdout or "", 4000)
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


def parse_muse_stream(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return parse_json_result(text)


def request_muse_specialist(
    prompt: str,
    *,
    responsible_worker: str,
    **kwargs: Any,
) -> dict[str, Any]:
    result = execute_muse(prompt, **kwargs)
    result["role"] = "specialist"
    result["responsible_worker"] = responsible_worker
    result["ownership_transferred"] = False
    return result


def observed_at(now: datetime) -> str:
    return isoformat(now)
