"""Shared non-interactive CLI probe helpers for official coding agents."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ..providers.runtime import isoformat, scrub_public

Runner = Callable[..., subprocess.CompletedProcess[str]]
_SECRET_VALUE = re.compile(r"(?i)\b(sk-[a-z0-9_-]{8,}|bearer\s+[a-z0-9._~+/=-]{8,})\b")
ADAPTER_CAPABILITIES = (
    "detect",
    "inspect_health",
    "inspect_quota",
    "execute",
    "stream_events",
    "resume",
    "cancel",
    "capabilities",
)


def call_runner(
    runner: Runner,
    command: tuple[str, ...],
    timeout: float,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return runner(command, timeout, environment)
    except TypeError:
        return runner(command, timeout)


def default_runner(
    command: tuple[str, ...],
    timeout: float,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=dict(environment) if environment is not None else None,
    )


def redact_text(value: object, limit: int = 4000) -> str:
    text = _SECRET_VALUE.sub("[redacted]", str(value or ""))
    return text[:limit]


def combined_output(completed: subprocess.CompletedProcess[str] | None) -> str:
    if completed is None:
        return ""
    return f"{completed.stdout or ''}\n{completed.stderr or ''}"


def classify_auth_text(text: str) -> str | None:
    """Map observable CLI text to a health state. None means no decisive marker."""

    folded = " ".join(text.casefold().split())
    if any(
        marker in folded
        for marker in (
            "plan required",
            "subscription required",
            "no entitlement",
            "entitlement",
            "upgrade your plan",
            "payment required",
        )
    ):
        return "PLAN_REQUIRED"
    if any(marker in folded for marker in ("rate limit", "rate_limit", "too many requests")):
        return "RATE_LIMITED"
    if "quota" in folded and any(
        marker in folded for marker in ("exhausted", "exceeded", "insufficient")
    ):
        return "QUOTA_EXHAUSTED"
    if any(
        marker in folded
        for marker in (
            "not logged",
            "not authenticated",
            "login required",
            "sign in",
            "unauthorized",
            "authentication required",
        )
    ):
        return "WAITING_HUMAN_AUTH"
    return None


_AUTH_FILENAMES = frozenset(
    {"auth.json", "credentials.json", "credentials", "oauth.json", "session.json"}
)


def credential_present(home: Path, relative_paths: tuple[str, ...]) -> bool:
    """True only for a credential-shaped file. A CLI data directory is not a login."""

    for relative in relative_paths:
        path = home / relative
        if path.is_file() and path.name.casefold() in _AUTH_FILENAMES:
            return True
        if not path.is_dir():
            continue
        try:
            children = list(path.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_file() and child.name.casefold() in _AUTH_FILENAMES:
                return True
    return False


def env_present(environ: Mapping[str, str], names: tuple[str, ...]) -> bool:
    return any(bool(environ.get(name)) for name in names)


def version_line(completed: subprocess.CompletedProcess[str] | None) -> str | None:
    if completed is None or completed.returncode != 0:
        return None
    lines = redact_text(completed.stdout, 200).strip().splitlines()
    return lines[0][:80] if lines else None


def base_probe(
    *,
    provider: str,
    display_name: str,
    executable: str,
    now: datetime,
    which: Callable[[str], str | None] | None = None,
    runner: Runner | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    auth_env: tuple[str, ...] = (),
    auth_paths: tuple[str, ...] = (),
    route: str | None = None,
    cost_mode: str = "UNKNOWN",
    probe_help: bool = False,
) -> dict[str, Any]:
    lookup = which or shutil.which
    run = runner or default_runner
    environment = os.environ if environ is None else environ
    home_dir = home or Path.home()
    observed_at = isoformat(now)
    resolved = lookup(executable)
    probe: dict[str, Any] = {
        "provider": provider,
        "display_name": display_name,
        "installed": bool(resolved),
        "executable_path": resolved,
        "cli_version": None,
        "authenticated": False,
        "authentication_state": "unconfigured",
        "auth_method": "unknown",
        "request_capability": "unavailable",
        "health": "UNAVAILABLE",
        "quota_status": "UNKNOWN",
        "quota_quality": "UNKNOWN",
        "remaining_percent": None,
        "resets_at": None,
        "observed_at": observed_at,
        "stale": False,
        "cost_mode": cost_mode,
        "capabilities": list(ADAPTER_CAPABILITIES),
        "session_id": None,
        "error_message": None,
        "retryable": False,
        "help_verified": False,
        "setup_action": f"install the official {display_name} CLI",
        "route": route,
        "human_boundary": None,
    }
    if not resolved:
        return probe
    try:
        version = call_runner(run, (resolved, "--version"), 8, environment)
    except (OSError, subprocess.TimeoutExpired):
        probe["health"] = "UNKNOWN"
        probe["request_capability"] = "unknown"
        probe["error_message"] = "version probe failed"
        probe["retryable"] = True
        return probe
    probe["cli_version"] = version_line(version)
    help_text = ""
    if probe_help:
        try:
            help_result = call_runner(run, (resolved, "--help"), 8, environment)
            help_text = combined_output(help_result)
            probe["help_verified"] = help_result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            probe["help_verified"] = False
    marker = classify_auth_text(combined_output(version) + "\n" + help_text)
    has_env = env_present(environment, auth_env)
    has_file = credential_present(home_dir, auth_paths)
    if marker == "PLAN_REQUIRED":
        probe.update(
            authenticated=has_env or has_file,
            authentication_state="verified" if has_env or has_file else "unverified",
            health="PLAN_REQUIRED",
            request_capability="unavailable",
            setup_action=f"{display_name} has no usable entitlement; no purchase was attempted",
            retryable=False,
        )
        return probe
    if marker in {"RATE_LIMITED", "QUOTA_EXHAUSTED"}:
        probe.update(
            authenticated=True,
            authentication_state="verified",
            health=marker,
            request_capability="unavailable",
            retryable=True,
        )
        return probe
    if has_env:
        probe.update(
            authenticated=True,
            authentication_state="configured",
            auth_method="api_key",
            request_capability="unknown",
            health="UNKNOWN",
            setup_action=None,
            retryable=True,
        )
        return probe
    if has_file:
        probe.update(
            authenticated=True,
            authentication_state="unverified",
            auth_method="provider_store",
            request_capability="unknown",
            health="UNKNOWN",
            setup_action=None,
            retryable=True,
        )
        return probe
    probe.update(
        authenticated=False,
        authentication_state="not_authenticated",
        auth_method="browser",
        health="WAITING_HUMAN_AUTH",
        request_capability="unavailable",
        human_boundary="browser sign-in, device code, or an existing official credential",
        setup_action=(
            f"reuse an existing {display_name} login, or complete the official "
            "browser sign-in. FlowFoundry will not ask for a pasted key."
        ),
        retryable=False,
    )
    return probe


def parse_json_result(text: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "final_message": "",
        "session_id": None,
        "usage": None,
        "errors": [],
        "malformed_events": 0,
    }
    stripped = text.strip()
    if not stripped:
        return events, summary
    lines = stripped.splitlines()
    parsed_any = False
    for line in lines:
        piece = line.strip()
        if not piece or piece == "[DONE]":
            continue
        if piece.startswith("data:"):
            piece = piece[5:].strip()
        try:
            event = json.loads(piece)
        except json.JSONDecodeError:
            summary["malformed_events"] += 1
            continue
        if not isinstance(event, dict):
            summary["malformed_events"] += 1
            continue
        parsed_any = True
        events.append(event)
        _absorb_event(event, summary)
    if not parsed_any and summary["malformed_events"]:
        summary["final_message"] = redact_text(stripped)
        summary["malformed_events"] = 0
    return events, summary


def _absorb_event(event: dict[str, Any], summary: dict[str, Any]) -> None:
    public = scrub_public(event)
    if not isinstance(public, dict):
        return
    for key in ("session_id", "sessionId"):
        if public.get(key) and not summary["session_id"]:
            summary["session_id"] = str(public[key])[:128]
    metadata = public.get("metadata")
    if isinstance(metadata, dict) and metadata.get("session_id") and not summary["session_id"]:
        summary["session_id"] = str(metadata["session_id"])[:128]
    for key in ("response", "result", "final_message"):
        if isinstance(public.get(key), str):
            summary["final_message"] += public[key]
    message = public.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        summary["final_message"] += message["content"]
    delta = public.get("delta")
    if isinstance(delta, str):
        summary["final_message"] += delta
    if isinstance(public.get("usage"), dict):
        summary["usage"] = public["usage"]
    if public.get("type") == "error" or public.get("error"):
        error = public.get("error")
        summary["errors"].append(redact_text(error if error else public.get("message"), 500))


def execution_result(
    *,
    status: str,
    agent_response: str = "",
    session_id: str | None = None,
    usage: dict[str, Any] | None = None,
    events: list[dict[str, Any]] | None = None,
    errors: list[str] | None = None,
    command: list[str] | None = None,
    health: str | None = None,
) -> dict[str, Any]:
    return scrub_public(
        {
            "status": status,
            "agent_response": redact_text(agent_response),
            "session_id": session_id,
            "usage": usage,
            "events": events or [],
            "errors": [redact_text(item, 500) for item in (errors or [])],
            "ownership_transferred": False,
            "role": "worker",
            "command": command or [],
            "health": health,
            "quota_status": "UNKNOWN",
            "quota_quality": "UNKNOWN",
            "remaining_percent": None,
        }
    )
