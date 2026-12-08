"""Refresh the existing provider collectors into one executable Route Catalog."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ..control_center.collectors.claude import collect_claude
from ..control_center.collectors.codebuddy import collect_codebuddy
from ..control_center.collectors.codex import collect_codex
from ..control_center.collectors.deepseek import collect_deepseek
from ..control_center.collectors.doubao import collect_doubao
from ..control_center.collectors.gemini import collect_gemini
from ..control_center.collectors.grok import collect_grok
from ..control_center.collectors.muse import collect_muse
from ..control_center.model import FailureState, Observation, Quality, isoformat
from ..orchestration.discovery import ProviderDiscovery, ProviderStatus
from ..orchestration.registry import default_registry
from .descriptors import PROVIDER_DESCRIPTORS, ProviderDescriptor
from .routes import (
    RouteCatalog,
    default_route_catalog,
    overlay_compatibility_routes,
    overlay_qwen_verification,
)

CollectorHook = Callable[..., Observation]

_COLLECTORS: dict[str, CollectorHook] = {
    "codex": collect_codex,
    "claude": collect_claude,
    "deepseek": collect_deepseek,
    "grok": collect_grok,
    "gemini": collect_gemini,
    "muse": collect_muse,
    "codebuddy": collect_codebuddy,
    "doubao": collect_doubao,
}


def observation_card(observation: Observation) -> dict[str, Any]:
    payload = observation.payload if isinstance(observation.payload, dict) else {}
    return {
        "provider": observation.provider,
        "display_name": payload.get("display_name") or observation.provider,
        "health": observation.failure_state,
        "quality": observation.quality,
        "source": observation.source,
        "source_class": observation.source_class,
        "observed_at": observation.observed_at,
        "account_label": observation.account_label,
        "windows": payload.get("windows") or [],
        "payload": payload,
        "last_error": observation.last_error,
    }


def _unknown(descriptor: ProviderDescriptor, now: datetime, error: Exception) -> Observation:
    return Observation.unknown(
        kind="health",
        provider=descriptor.card_provider_id,
        source=f"{descriptor.collector_id}.runtime",
        now=now,
        failure_state=FailureState.PROVIDER_ERROR.value,
        last_error=str(error)[:300],
        payload={"display_name": descriptor.display_name, "windows": []},
    )


def _collect(
    descriptor: ProviderDescriptor,
    *,
    now: datetime,
    home: Path,
    hooks: Mapping[str, CollectorHook],
) -> Observation:
    collector = hooks.get(descriptor.collector_id) or _COLLECTORS[descriptor.collector_id]
    try:
        if descriptor.collector_id == "codex":
            return collector(now=now)
        return collector(now=now, home=home)
    except Exception as exc:  # collectors are isolation boundaries
        return _unknown(descriptor, now, exc)


def _discovery_statuses() -> dict[str, ProviderStatus]:
    agent_ids = tuple(
        item.agent_id
        for item in PROVIDER_DESCRIPTORS
        if item.provider_id in {"codex", "claude", "deepseek"} and item.agent_id
    )
    registry = default_registry().select(agent_ids)
    return {item.provider: item for item in ProviderDiscovery(registry).inspect()}


def _merge_discovery(
    observation: Observation,
    descriptor: ProviderDescriptor,
    status: ProviderStatus | None,
    *,
    now: datetime,
) -> Observation:
    payload = dict(observation.payload or {})
    payload.setdefault("display_name", descriptor.display_name)
    payload.setdefault("cost_mode", descriptor.cost_mode)
    payload["worker_acceptance_verified"] = descriptor.worker_acceptance_verified
    if status is not None:
        ready = status.readiness == "READY" and status.request_capability == "available"
        payload.update(
            installed=status.installed,
            executable_path=status.executable_path,
            authenticated=status.authentication_state in {"verified", "not_required"},
            authentication_state=status.authentication_state,
            auth_method=status.auth_method,
            execution=status.request_capability,
            request_capability=status.request_capability,
            runtime_profile=status.runtime_profile,
        )
        if not ready:
            observation.failure_state = status.health
            observation.last_error = status.error_message or status.availability_reason
        elif observation.failure_state in {FailureState.UNKNOWN.value, FailureState.PROVIDER_ERROR.value}:
            observation.failure_state = FailureState.AVAILABLE.value
    payload.setdefault("installed", bool(descriptor.command))
    payload.setdefault("authenticated", False)
    payload.setdefault("authentication_state", "unknown")
    payload.setdefault("request_capability", "unavailable")
    payload.setdefault("execution", payload.get("request_capability"))
    observation.payload = payload
    # This timestamp is the runtime readiness refresh.  Source-local usage
    # timestamps remain inside payload/session data and never become quota.
    observation.observed_at = isoformat(now) or ""
    return observation


def collect_provider_cards(
    *,
    now: datetime | None = None,
    home: Path | None = None,
    hooks: Mapping[str, CollectorHook] | None = None,
    enrich_discovery: bool = True,
) -> list[dict[str, Any]]:
    moment = now or datetime.now(timezone.utc)
    home_dir = home or Path.home()
    hook_map = hooks or {}
    with ThreadPoolExecutor(max_workers=len(PROVIDER_DESCRIPTORS)) as pool:
        futures = {
            item.provider_id: pool.submit(
                _collect, item, now=moment, home=home_dir, hooks=hook_map
            )
            for item in PROVIDER_DESCRIPTORS
        }
        observations = {name: future.result() for name, future in futures.items()}
    statuses = _discovery_statuses() if enrich_discovery and not hook_map else {}
    return [
        observation_card(
            _merge_discovery(
                observations[item.provider_id],
                item,
                statuses.get(item.provider_id),
                now=moment,
            )
        )
        for item in PROVIDER_DESCRIPTORS
    ]


def _qwen_verification(root: Path) -> dict[str, Any] | None:
    path = root / ".ai-session" / "qwen-route-verification.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def build_live_route_catalog(
    root: Path,
    *,
    now: datetime | None = None,
    home: Path | None = None,
    hooks: Mapping[str, CollectorHook] | None = None,
    enrich_discovery: bool = True,
) -> tuple[RouteCatalog, list[dict[str, Any]]]:
    cards = collect_provider_cards(
        now=now,
        home=home,
        hooks=hooks,
        enrich_discovery=enrich_discovery,
    )
    catalog = overlay_compatibility_routes(default_route_catalog(), cards)
    return overlay_qwen_verification(catalog, _qwen_verification(root)), cards
