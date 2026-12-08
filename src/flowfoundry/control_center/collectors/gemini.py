"""Gemini CLI health collector backed by the shared provider probe."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable

from ...orchestration.discovery import ProviderDiscovery, ProviderStatus
from ...orchestration.registry import default_registry
from ..model import FailureState, Kind, Observation, Quality, SourceClass, isoformat

PROVIDER = "google"
SOURCE = "gemini.cli.capability"


def collect_gemini(
    *,
    now: datetime,
    home: Path,
    which: Callable[[str], str | None] = shutil.which,
    status: ProviderStatus | None = None,
) -> Observation:
    """Expose bounded Gemini account capability without credential material."""

    if status is None:
        registry = default_registry().select(("gemini-worker",))
        status = ProviderDiscovery(
            registry,
            executable_lookup=which,
            auth_timeout_seconds=12.0,
            gemini_settings_path=home / ".gemini" / "settings.json",
        ).inspect()[0]

    known_failures = {item.value for item in FailureState}
    failure = status.health if status.health in known_failures else FailureState.UNKNOWN.value
    if not status.installed:
        failure = FailureState.UNAVAILABLE.value
    windows = [
        {
            "id": "provider",
            "used_percent": None,
            "remaining_percent": None,
            "resets_at": None,
            "quality": Quality.UNKNOWN.value,
        }
    ]
    return Observation(
        kind=Kind.HEALTH.value,
        provider=PROVIDER,
        account_label=status.auth_method,
        quality=Quality.UNKNOWN.value,
        source=SOURCE,
        observed_at=status.checked_at or isoformat(now) or "",
        payload={
            "display_name": "Gemini CLI",
            "installed": status.installed,
            "executable_path": status.executable_path,
            "cli_version": status.cli_version,
            "authenticated": status.authentication_state == "verified",
            "authentication_state": status.authentication_state,
            "auth_method": status.auth_method,
            "execution": status.request_capability,
            "reason": status.availability_reason,
            "error_message": status.error_message,
            "quota": status.quota_status,
            "quota_quality": status.quota_quality,
            "retryable": status.retryable,
            "windows": windows,
            "note": "Quota remains UNKNOWN unless the official CLI exposes it.",
        },
        source_class=SourceClass.LOCAL.value,
        failure_state=failure,
        last_error=status.error_message or status.availability_reason,
    )
