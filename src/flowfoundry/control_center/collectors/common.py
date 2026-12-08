"""Map a provider probe onto a Control Center observation."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from ..model import FailureState, Kind, Observation, Quality, SourceClass, isoformat


def observation_from_probe(
    probe: Mapping[str, Any],
    *,
    now: datetime,
    source: str,
) -> Observation:
    known = {item.value for item in FailureState}
    health = str(probe.get("health") or FailureState.UNKNOWN.value)
    if health not in known:
        health = FailureState.UNKNOWN.value
    quality = str(probe.get("quota_quality") or Quality.UNKNOWN.value)
    if quality not in {item.value for item in Quality}:
        quality = Quality.UNKNOWN.value
    remaining = probe.get("remaining_percent")
    if quality == Quality.UNKNOWN.value or not isinstance(remaining, (int, float)):
        remaining = None
        quality = Quality.UNKNOWN.value
    windows = [
        {
            "id": "provider",
            "used_percent": None,
            "remaining_percent": remaining,
            "resets_at": probe.get("resets_at"),
            "quality": quality,
        }
    ]
    return Observation(
        kind=Kind.HEALTH.value,
        provider=str(probe.get("provider") or "unknown"),
        account_label=str(probe.get("auth_method") or probe.get("authentication_state") or "default"),
        quality=quality,
        source=source,
        observed_at=str(probe.get("observed_at") or isoformat(now) or ""),
        payload={
            "display_name": probe.get("display_name"),
            "installed": bool(probe.get("installed")),
            "executable_path": probe.get("executable_path"),
            "cli_version": probe.get("cli_version"),
            "authenticated": bool(probe.get("authenticated")),
            "authentication_state": probe.get("authentication_state"),
            "auth_method": probe.get("auth_method"),
            "execution": probe.get("request_capability"),
            "request_capability": probe.get("request_capability"),
            "quota": probe.get("quota_status") or "UNKNOWN",
            "quota_quality": quality,
            "cost_mode": probe.get("cost_mode") or "UNKNOWN",
            "route": probe.get("route"),
            "base_url": probe.get("base_url"),
            "windows": windows,
            "setup_action": probe.get("setup_action"),
            "human_boundary": probe.get("human_boundary"),
            "help_verified": probe.get("help_verified"),
            "note": "UNKNOWN quota is not zero.",
        },
        source_class=SourceClass.LOCAL.value,
        failure_state=health,
        last_error=probe.get("error_message") or probe.get("human_boundary"),
    )
