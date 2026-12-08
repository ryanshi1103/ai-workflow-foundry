"""DeepSeek collector using the existing isolated Claude-compatible profile."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

from ...workspace.providers.config import prepare_claude_environment
from ..model import FailureState, Kind, Observation, Quality, SourceClass, isoformat
from .claude import parse_jsonl_usage

PROVIDER = "deepseek"
SOURCE = "deepseek.compatible-profile.local"

AuthRunner = Callable[[str, dict[str, str]], tuple[int, str, str]]


def _default_auth_runner(binary: str, environment: dict[str, str]) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            [binary, "auth", "status", "--json"],
            env=environment,
            text=True,
            capture_output=True,
            timeout=4,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return completed.returncode, completed.stdout, completed.stderr


def _auth_state(raw: str) -> tuple[bool | None, str]:
    try:
        payload = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None, "unknown"
    if not isinstance(payload, dict):
        return None, "unknown"
    logged_in = payload.get("loggedIn")
    if not isinstance(logged_in, bool):
        logged_in = None
    method = str(payload.get("authMethod") or "unknown")
    if method not in {"api_key_helper", "api_key", "oauth", "unknown"}:
        method = "unknown"
    return logged_in, method


def _local_usage(profile: Path) -> tuple[dict[str, int], bool]:
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "messages": 0,
    }
    seen = False
    projects = profile / "projects"
    if projects.is_dir():
        for path in projects.rglob("*.jsonl"):
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                continue
            seen = True
            chunk = parse_jsonl_usage(lines)
            for key, value in chunk.items():
                totals[key] += value
    return totals, seen


def collect_deepseek(
    *,
    now: datetime,
    home: Path,
    which: Callable[[str], str | None] = shutil.which,
    run_auth: AuthRunner = _default_auth_runner,
) -> Observation:
    """Return truthful local readiness/usage; subscription quota stays unknown."""

    binary = which("claude")
    profile = home / ".claude-deepseek"
    window = {
        "id": "provider",
        "used_percent": None,
        "remaining_percent": None,
        "resets_at": None,
        "quality": Quality.UNKNOWN.value,
    }
    base_payload = {
        "display_name": "DeepSeek",
        "installed": bool(binary),
        "windows": [window],
        "remaining_quota": Quality.UNKNOWN.value,
        "reset": Quality.UNKNOWN.value,
        "note": "Local token totals are not remaining subscription quota.",
    }
    if not binary:
        return Observation.unknown(
            kind=Kind.QUOTA.value,
            provider=PROVIDER,
            source=SOURCE,
            now=now,
            failure_state=FailureState.PROVIDER_ERROR.value,
            last_error="Claude-compatible CLI is not on PATH",
            source_class=SourceClass.LOCAL.value,
            payload=base_payload | {"authentication_state": "unknown"},
        )

    totals, usage_seen = _local_usage(profile)
    environment = os.environ.copy()
    prepare_claude_environment(PROVIDER, environment)
    # The snapshot API accepts an explicit home for deterministic tests and
    # alternate workspaces. Keep the reused provider environment preparation,
    # then pin the isolated profile to that same home.
    environment["CLAUDE_CONFIG_DIR"] = str(profile)
    returncode, stdout, stderr = run_auth(binary, environment)
    logged_in, auth_method = _auth_state(stdout)
    if returncode == 0 and logged_in is True:
        health = FailureState.AVAILABLE.value
        authentication_state = "verified"
        last_error = None
    elif logged_in is False:
        health = FailureState.AUTH_REQUIRED.value
        authentication_state = "not_authenticated"
        last_error = "DeepSeek-compatible profile is not authenticated"
    else:
        health = FailureState.PROVIDER_ERROR.value
        authentication_state = "unknown"
        detail = (stderr or "DeepSeek-compatible auth status unavailable").strip()
        last_error = detail[-300:]
    return Observation(
        kind=Kind.QUOTA.value,
        provider=PROVIDER,
        account_label="default",
        quality=Quality.EXACT_LOCAL.value,
        source=SOURCE,
        observed_at=isoformat(now) or "",
        payload=base_payload
        | {
            "authentication_state": authentication_state,
            "auth_method": auth_method,
            "local_tokens": totals if usage_seen else None,
        },
        source_class=SourceClass.LOCAL.value,
        failure_state=health,
        last_error=last_error,
    )
