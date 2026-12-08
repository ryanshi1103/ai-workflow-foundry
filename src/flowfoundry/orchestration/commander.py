"""Quota-aware commander ownership transfer on top of the existing run state.

A specialist result never changes the responsible commander. A formal transfer
persists one handoff envelope beside the FlowFoundry run and a small team
runtime file. Hidden reasoning and credentials are not part of either record.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from ..providers.descriptors import PROVIDER_DESCRIPTORS
from ..providers.runtime import (
    EXACT_QUALITIES,
    ProviderRuntimeState,
    exact_remaining,
    isoformat,
    quota_label,
    scrub_public,
)
from ..providers.routes import ExecutionRoute, RouteCatalog, route_to_runtime_state

SCHEMA = "flowfoundry.commander_handoff.v1"
TEAM_SCHEMA = "flowfoundry.team_runtime_state.v1"
HANDOFF_STATE_VERSION = 1
DEFAULT_RESERVE_PERCENT = 10.0
DEFAULT_COOLDOWN_SECONDS = 15 * 60
REFRESH_NORMAL_SECONDS = 180
REFRESH_BEFORE_EXPENSIVE_SECONDS = 60

HARD_REASONS = {
    "QUOTA_EXHAUSTED": "QUOTA_EXHAUSTED",
    "RATE_LIMITED": "RATE_LIMITED",
    "UNSUPPORTED_ACCOUNT_TIER": "UNSUPPORTED_ACCOUNT_TIER",
    "PLAN_REQUIRED": "UNSUPPORTED_ACCOUNT_TIER",
    "UNAVAILABLE": "PROVIDER_UNAVAILABLE",
    "PROVIDER_UNAVAILABLE": "PROVIDER_UNAVAILABLE",
    "AUTH_REQUIRED": "AUTH_CAPABILITY_LOST",
    "WAITING_HUMAN_AUTH": "AUTH_CAPABILITY_LOST",
    "AUTH_CAPABILITY_LOST": "AUTH_CAPABILITY_LOST",
    "PROVIDER_ERROR": "PROVIDER_UNAVAILABLE",
    "NETWORK_ERROR": "PROVIDER_UNAVAILABLE",
}
LOW_QUOTA_REASON = "LOW_ACTIVE_WINDOW_QUOTA"
EXCLUDED_HEALTH = frozenset(
    {
        "UNAVAILABLE",
        "AUTH_REQUIRED",
        "WAITING_HUMAN_AUTH",
        "PLAN_REQUIRED",
        "UNSUPPORTED_ACCOUNT_TIER",
        "QUOTA_EXHAUSTED",
        "RATE_LIMITED",
        "PROVIDER_UNAVAILABLE",
        "AUTH_CAPABILITY_LOST",
        "NETWORK_ERROR",
        "PROVIDER_ERROR",
    }
)
_COST_SCORE = {
    "INCLUDED": 30,
    "FREE_CREDIT": 28,
    "UNKNOWN": 10,
    "PAID_PLAN": 5,
    "METERED": 0,
}
_CARD_PROVIDER = {
    item.card_provider_id: item.provider_id for item in PROVIDER_DESCRIPTORS
}


class ProviderStateStale(RuntimeError):
    """Raised when a commander decision is attempted on an unrefreshed probe."""


class HandoffRejected(ValueError):
    """Raised when an envelope is missing facts the incoming commander must ack."""


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _aware(parsed)


def state_signature(state: ProviderRuntimeState) -> tuple[Any, ...]:
    windows = tuple(
        (window.id, window.remaining_percent, window.quality, window.stale)
        for window in state.windows
    )
    return (
        state.health,
        state.request_capability,
        state.quota_quality,
        state.authentication_state,
        windows,
    )


def needs_refresh(state: ProviderRuntimeState, *, now: datetime, reason: str) -> bool:
    """Normal probes wait minutes. Transfers, activation, and limit errors do not."""

    if reason in {
        "commander_transfer",
        "after_activation",
        "after_rate_limit",
        "after_quota_error",
    }:
        return True
    observed = _parse_time(state.observed_at)
    if observed is None or state.stale:
        return True
    limit = REFRESH_BEFORE_EXPENSIVE_SECONDS if reason == "expensive" else REFRESH_NORMAL_SECONDS
    return (_aware(now) - observed).total_seconds() > limit


def require_fresh(
    state: ProviderRuntimeState, *, now: datetime, max_age_seconds: float
) -> None:
    observed = _parse_time(state.observed_at)
    if observed is None or state.stale:
        raise ProviderStateStale(f"{state.provider} quota was not refreshed")
    age = (_aware(now) - observed).total_seconds()
    if age > max_age_seconds:
        raise ProviderStateStale(f"{state.provider} observation is stale")


def transfer_reason(
    state: ProviderRuntimeState,
    *,
    reserve_percent: float = DEFAULT_RESERVE_PERCENT,
) -> str | None:
    """Return a hard or exact-quota reason. Unknown quota is not a reason."""

    mapped = HARD_REASONS.get(state.health)
    if mapped:
        return mapped
    if state.request_capability == "unavailable":
        return "PROVIDER_UNAVAILABLE"
    if state.quota_quality not in EXACT_QUALITIES:
        return None
    remaining = exact_remaining(state)
    if remaining is None:
        return None
    if remaining <= 0:
        return "QUOTA_EXHAUSTED"
    if remaining <= reserve_percent:
        return LOW_QUOTA_REASON
    return None


def _cooldown_blocks(
    state: ProviderRuntimeState,
    cooldowns: Mapping[str, Any],
    now: datetime,
) -> bool:
    record = cooldowns.get(state.provider)
    if not isinstance(record, dict):
        return False
    retry_after = _parse_time(str(record.get("retry_after") or ""))
    if retry_after is None or _aware(now) >= retry_after:
        return False
    previous = record.get("signature")
    current = list(state_signature(state))
    return previous == current


def eligible_commander(
    state: ProviderRuntimeState,
    *,
    now: datetime,
    cooldowns: Mapping[str, Any] | None = None,
    permission_ceiling: int | None = None,
    required_permission: int = 1,
) -> bool:
    if state.health != "AVAILABLE" or state.request_capability != "available":
        return False
    if state.health in EXCLUDED_HEALTH:
        return False
    if not state.installed and state.provider != "local":
        return False
    if not state.authenticated:
        return False
    if permission_ceiling is not None and required_permission > permission_ceiling:
        return False
    if _cooldown_blocks(state, cooldowns or {}, now):
        return False
    remaining = exact_remaining(state)
    if (
        remaining is not None
        and state.quota_quality in EXACT_QUALITIES
        and remaining <= 0
    ):
        return False
    return True


def _quota_score(state: ProviderRuntimeState) -> float:
    remaining = exact_remaining(state)
    if remaining is None:
        return 55.0
    return remaining


def select_commander(
    candidates: list[ProviderRuntimeState],
    *,
    now: datetime,
    outgoing: str | None = None,
    cooldowns: Mapping[str, Any] | None = None,
    needed_capabilities: tuple[str, ...] = (),
    permission_ceiling: int | None = None,
) -> tuple[ProviderRuntimeState | None, str]:
    """Pick a commander by capability and quota, with included usage as a tie bias."""

    needed = set(needed_capabilities)
    ranked: list[tuple[tuple[Any, ...], ProviderRuntimeState]] = []
    for state in candidates:
        if state.provider == outgoing:
            continue
        if not eligible_commander(
            state,
            now=now,
            cooldowns=cooldowns,
            permission_ceiling=permission_ceiling,
        ):
            continue
        overlap = len(needed.intersection(state.capabilities))
        key = (
            state.coding_ability,
            overlap,
            _COST_SCORE.get(state.cost_mode, 0),
            _quota_score(state),
            -float(state.latency_ms or 0),
            state.provider,
        )
        ranked.append((key, state))
    if not ranked:
        return None, "no available provider with request capability and a compatible ceiling"
    ranked.sort(key=lambda item: item[0], reverse=True)
    chosen = ranked[0][1]
    why = (
        f"available request capability, coding ability {chosen.coding_ability}, "
        f"capability overlap {len(needed.intersection(chosen.capabilities))}, "
        f"cost_mode {chosen.cost_mode}, quota {quota_label(chosen)}"
    )
    return chosen, why


def select_execution_route(
    catalog: RouteCatalog,
    *,
    now: datetime,
    outgoing_route_id: str | None = None,
    allowed_route_ids: frozenset[str] | None = None,
    needed_capabilities: tuple[str, ...] = (),
    required_tools: tuple[str, ...] = (),
    required_permission: int = 1,
    cooldowns: Mapping[str, Any] | None = None,
) -> tuple[ExecutionRoute | None, str]:
    """Select a verified route while preserving the existing Commander scorer.

    Eligibility is route-first.  Only after health, execution, permissions and
    runtime tools pass are candidates projected into the legacy scorer.
    """

    outgoing = catalog.routes.get(outgoing_route_id or "")
    required = set(required_tools)
    candidates: list[ExecutionRoute] = []
    for route in catalog.routes.values():
        runtime = catalog.runtimes.get(route.runtime_id or "")
        if route.route_id == outgoing_route_id or not route.worker_verified:
            continue
        if allowed_route_ids is not None and route.route_id not in allowed_route_ids:
            continue
        if route.permission_ceiling < required_permission:
            continue
        if runtime is None or not required.issubset(runtime.capabilities):
            continue
        candidates.append(route)

    if outgoing is not None:
        diverse = [r for r in candidates if r.fault_domain != outgoing.fault_domain]
        if diverse:
            candidates = diverse

    states = [route_to_runtime_state(route, catalog) for route in candidates]
    selected, why = select_commander(
        states,
        now=now,
        cooldowns=cooldowns,
        needed_capabilities=needed_capabilities,
        permission_ceiling=required_permission,
    )
    if selected is None:
        return None, why
    route = catalog.routes[selected.provider]
    diversity = (
        f", fault domain {route.fault_domain} differs from outgoing"
        if outgoing is not None and route.fault_domain != outgoing.fault_domain
        else f", fault domain {route.fault_domain}"
    )
    return route, why + diversity


def overlapping_files(specialists: list[Mapping[str, Any]]) -> list[str]:
    owner: dict[str, str] = {}
    conflicts: list[str] = []
    for specialist in specialists:
        provider = str(specialist.get("provider") or "")
        for path in specialist.get("files") or []:
            text = str(path)
            previous = owner.get(text)
            if previous and previous != provider and text not in conflicts:
                conflicts.append(text)
            owner[text] = provider
    return conflicts


def _public_state(state: ProviderRuntimeState) -> dict[str, Any]:
    value = {
        "provider": state.provider,
        "display_name": state.display_name,
        "account_label": state.account_label,
        "installed": state.installed,
        "authenticated": state.authenticated,
        "request_capability": state.request_capability,
        "health": state.health,
        "quota": {
            "remaining_percent": exact_remaining(state),
            "label": quota_label(state),
            "quality": state.quota_quality,
            "windows": [window.to_dict() for window in state.windows],
            "observed_at": state.observed_at,
            "stale": state.stale,
        },
        "cost_mode": state.cost_mode,
        "capabilities": list(state.capabilities),
        "latency_ms": state.latency_ms,
        "session_id": state.session_id,
        "route": state.route,
    }
    value.update(
        {
            key: state.extra.get(key)
            for key in ("route_id", "provider_id", "runtime_id", "permission_ceiling")
            if state.extra.get(key) is not None
        }
    )
    return value


def _worker_identity(state: ProviderRuntimeState, *, reason: str | None = None) -> dict[str, Any]:
    identity = {
        "provider": state.extra.get("provider_id") or state.provider,
        "route": state.extra.get("route_id") or state.route or state.provider,
        "runtime": state.extra.get("runtime_id"),
        "session": state.session_id,
        "quota": _commander_quota(state),
        "health": state.health,
        "observed_at": state.observed_at,
    }
    if reason:
        identity["failure_reason"] = reason
    return identity


def _commander_quota(state: ProviderRuntimeState) -> dict[str, Any]:
    return {
        "remaining_percent": exact_remaining(state),
        "label": quota_label(state),
        "quality": state.quota_quality,
        "windows": [window.to_dict() for window in state.windows],
        "observed_at": state.observed_at,
        "stale": state.stale,
        "health": state.health,
    }


@dataclass(frozen=True)
class TransferResult:
    ownership_transferred: bool
    reason: str | None
    envelope: dict[str, Any] | None
    acknowledgment: dict[str, Any] | None
    blocked: str | None = None
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ownership_transferred": self.ownership_transferred,
            "reason": self.reason,
            "blocked": self.blocked,
            "path": self.path,
            "envelope": self.envelope,
            "acknowledgment": self.acknowledgment,
        }


def build_envelope(
    *,
    outgoing: ProviderRuntimeState,
    incoming: ProviderRuntimeState,
    team: list[ProviderRuntimeState],
    reason: str,
    why_selected: str,
    goal: str,
    current_phase: str,
    completed: list[Any],
    next_action: str,
    repo_state: Mapping[str, Any],
    active_files: list[str],
    test_state: Mapping[str, Any],
    decisions: list[Any],
    do_not_reopen: list[Any],
    blockers: list[Any],
    specialists: list[Mapping[str, Any]],
    evidence: Mapping[str, Any],
    permission_ceiling: int | None,
    external_boundaries: list[Any],
    now: datetime,
    ownership_transferred: bool,
    kind: str = "commander_transfer",
) -> dict[str, Any]:
    conflicts = overlapping_files(specialists)
    public_blockers = [str(item) for item in blockers]
    if conflicts:
        public_blockers.append(
            "parallel file overlap: " + ", ".join(conflicts)
        )
    sessions = {
        state.provider: state.session_id
        for state in team
        if state.session_id
    }
    if outgoing.session_id:
        sessions[outgoing.provider] = outgoing.session_id
    if incoming.session_id:
        sessions[incoming.provider] = incoming.session_id
    envelope = {
        "schema": SCHEMA,
        "kind": kind,
        "handoff_state_version": HANDOFF_STATE_VERSION,
        "ownership_transferred": ownership_transferred,
        "transfer": {
            "from": outgoing.provider,
            "to": incoming.provider,
            "reason": reason,
            "timestamp": isoformat(_aware(now)),
        },
        "goal": goal,
        "current_phase": current_phase,
        "completed": list(completed),
        "next_action": next_action,
        "repo_state": {
            "branch": repo_state.get("branch"),
            "head": repo_state.get("head"),
            "dirty_files": list(repo_state.get("dirty_files") or []),
            "relevant_commits": list(repo_state.get("relevant_commits") or []),
        },
        "active_files": list(active_files),
        "test_state": {
            "PASS": list(test_state.get("PASS") or []),
            "FAIL": list(test_state.get("FAIL") or []),
            "NOT_RUN": list(test_state.get("NOT_RUN") or []),
        },
        "decisions": list(decisions),
        "do_not_reopen": list(do_not_reopen),
        "blockers": public_blockers,
        "provider_team_state": [_public_state(state) for state in team],
        "outgoing_commander": {
            "provider": outgoing.provider,
            "session": outgoing.session_id,
            "quota": _commander_quota(outgoing),
            "reason_for_handoff": reason,
            "health": outgoing.health,
            "observed_at": outgoing.observed_at,
            "quality": outgoing.quota_quality,
        },
        "incoming_commander": {
            "provider": incoming.provider,
            "session": incoming.session_id,
            "quota": _commander_quota(incoming),
            "health": incoming.health,
            "why_selected": why_selected,
            "observed_at": incoming.observed_at,
        },
        "outgoing_worker": _worker_identity(outgoing, reason=reason),
        "incoming_worker": _worker_identity(incoming) | {"selection_reason": why_selected},
        "active_specialists": [dict(item) for item in specialists],
        "evidence": dict(evidence),
        "permission_ceiling": permission_ceiling,
        "external_boundaries": list(external_boundaries),
        "session_references": sessions,
    }
    return scrub_public(envelope)


def acknowledge(
    envelope: Mapping[str, Any], incoming: ProviderRuntimeState
) -> dict[str, Any]:
    """Machine acknowledgement of the facts the new commander must continue from."""

    required = (
        "handoff_state_version",
        "goal",
        "current_phase",
        "repo_state",
        "next_action",
        "active_specialists",
        "provider_team_state",
        "permission_ceiling",
        "outgoing_commander",
        "incoming_commander",
    )
    missing = [key for key in required if key not in envelope]
    if missing:
        raise HandoffRejected("handoff missing " + ", ".join(missing))
    if not incoming.observed_at:
        raise HandoffRejected("incoming commander quota was not refreshed")
    repo = envelope.get("repo_state")
    if not isinstance(repo, dict) or "head" not in repo:
        raise HandoffRejected("handoff repo state has no HEAD")
    quota_state = {}
    for item in envelope.get("provider_team_state") or []:
        if not isinstance(item, dict):
            continue
        quota = item.get("quota") if isinstance(item.get("quota"), dict) else {}
        quota_state[str(item.get("provider"))] = {
            "remaining_percent": quota.get("remaining_percent"),
            "label": quota.get("label") or "UNKNOWN",
            "quality": quota.get("quality") or "UNKNOWN",
            "health": item.get("health"),
            "observed_at": quota.get("observed_at"),
            "cost_mode": item.get("cost_mode") or "UNKNOWN",
        }
    available = [
        item.get("provider")
        for item in envelope.get("provider_team_state") or []
        if isinstance(item, dict)
        and item.get("health") == "AVAILABLE"
        and item.get("request_capability") == "available"
    ]
    acknowledgment = {
        "accepted": True,
        "handoff_state_version": envelope["handoff_state_version"],
        "goal": envelope["goal"],
        "current_phase": envelope["current_phase"],
        "head": repo.get("head"),
        "dirty_files": list(repo.get("dirty_files") or []),
        "next_action": envelope["next_action"],
        "active_specialists": envelope["active_specialists"],
        "available_providers": available,
        "quota_state": quota_state,
        "permission_ceiling": envelope["permission_ceiling"],
        "commander": incoming.provider,
        "incoming_quota": _commander_quota(incoming),
        "outgoing_quota": (envelope.get("outgoing_commander") or {}).get("quota"),
        "ownership_transferred": bool(envelope.get("ownership_transferred")),
    }
    return scrub_public(acknowledgment)


def record_cooldown(
    cooldowns: dict[str, Any],
    state: ProviderRuntimeState,
    *,
    reason: str,
    now: datetime,
    retry_after_seconds: float = DEFAULT_COOLDOWN_SECONDS,
) -> dict[str, Any]:
    updated = dict(cooldowns)
    moment = _aware(now)
    updated[state.provider] = {
        "reason": reason,
        "failed_at": isoformat(moment),
        "retry_after": isoformat(moment + timedelta(seconds=retry_after_seconds)),
        "signature": list(state_signature(state)),
    }
    return updated


def transfer_commander(
    *,
    outgoing: ProviderRuntimeState,
    candidates: list[ProviderRuntimeState],
    goal: str,
    current_phase: str,
    completed: list[Any],
    next_action: str,
    repo_state: Mapping[str, Any],
    active_files: list[str] | None = None,
    test_state: Mapping[str, Any] | None = None,
    decisions: list[Any] | None = None,
    do_not_reopen: list[Any] | None = None,
    blockers: list[Any] | None = None,
    specialists: list[Mapping[str, Any]] | None = None,
    evidence: Mapping[str, Any] | None = None,
    permission_ceiling: int | None = None,
    external_boundaries: list[Any] | None = None,
    now: datetime,
    reserve_percent: float = DEFAULT_RESERVE_PERCENT,
    cooldowns: Mapping[str, Any] | None = None,
    needed_capabilities: tuple[str, ...] = ("implementation",),
    max_age_seconds: float = 120,
    root: Path | None = None,
    run_id: str | None = None,
    kind: str = "commander_transfer",
) -> TransferResult:
    """Refresh-gated commander or worker handoff. Unknown quota does not transfer."""

    require_fresh(outgoing, now=now, max_age_seconds=max_age_seconds)
    for candidate in candidates:
        require_fresh(candidate, now=now, max_age_seconds=max_age_seconds)
    reason = transfer_reason(outgoing, reserve_percent=reserve_percent)
    if reason is None:
        return TransferResult(False, None, None, None)
    if kind == "worker_handoff" and outgoing.provider:
        ownership = False
    else:
        ownership = True
    chosen, why = select_commander(
        candidates,
        now=now,
        outgoing=outgoing.provider,
        cooldowns=cooldowns,
        needed_capabilities=needed_capabilities,
        permission_ceiling=permission_ceiling,
    )
    if chosen is None:
        return TransferResult(False, reason, None, None, blocked="NO_ELIGIBLE_COMMANDER")
    team = []
    seen: set[str] = set()
    for state in [outgoing, *candidates, chosen]:
        if state.provider in seen:
            continue
        seen.add(state.provider)
        team.append(state)
    envelope = build_envelope(
        outgoing=outgoing,
        incoming=chosen,
        team=team,
        reason=reason,
        why_selected=why,
        goal=goal,
        current_phase=current_phase,
        completed=list(completed),
        next_action=next_action,
        repo_state=repo_state,
        active_files=list(active_files or []),
        test_state=dict(test_state or {}),
        decisions=list(decisions or []),
        do_not_reopen=list(do_not_reopen or []),
        blockers=list(blockers or []),
        specialists=list(specialists or []),
        evidence=dict(evidence or {}),
        permission_ceiling=permission_ceiling,
        external_boundaries=list(external_boundaries or []),
        now=now,
        ownership_transferred=ownership,
        kind="commander_transfer" if ownership else "worker_handoff",
    )
    acknowledgment = acknowledge(envelope, chosen)
    path = None
    if root is not None and run_id:
        path = str(
            persist_handoff(
                root,
                run_id,
                envelope,
                acknowledgment,
                cooldowns=record_cooldown(
                    dict(cooldowns or {}),
                    outgoing,
                    reason=reason,
                    now=now,
                ),
            )
        )
    return TransferResult(ownership, reason, envelope, acknowledgment, path=path)


def fallback_worker(
    *,
    failed: ProviderRuntimeState,
    commander: ProviderRuntimeState,
    candidates: list[ProviderRuntimeState],
    task_state: Mapping[str, Any],
    now: datetime,
    **kwargs: Any,
) -> TransferResult:
    """Continue a failed worker. Transfer the goal only when the commander failed."""

    kind = (
        "commander_transfer"
        if failed.provider == commander.provider
        else "worker_handoff"
    )
    outgoing = failed if kind == "commander_transfer" else failed
    result = transfer_commander(
        outgoing=outgoing,
        candidates=candidates,
        now=now,
        kind=kind,
        **kwargs,
    )
    if result.envelope is not None:
        result.envelope["bounded_task_state"] = scrub_public(dict(task_state))
        if kind == "worker_handoff":
            result.envelope["ownership_transferred"] = False
            result.envelope["responsible_commander"] = commander.provider
    return result


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(scrub_public(payload), indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        handle.write(text)
        temporary = Path(handle.name)
    temporary.replace(path)


def team_state_path(root: Path) -> Path:
    return root / ".flowfoundry" / "team" / "runtime-state.json"


def handoff_path(root: Path, run_id: str) -> Path:
    return root / ".flowfoundry" / "do" / run_id / "commander-handoff.json"


def persist_handoff(
    root: Path,
    run_id: str,
    envelope: Mapping[str, Any],
    acknowledgment: Mapping[str, Any],
    *,
    cooldowns: Mapping[str, Any] | None = None,
) -> Path:
    path = handoff_path(root, run_id)
    _atomic_json(
        path,
        {"envelope": envelope, "acknowledgment": acknowledgment},
    )
    incoming = envelope.get("incoming_worker") if isinstance(envelope, Mapping) else {}
    outgoing = envelope.get("outgoing_worker") if isinstance(envelope, Mapping) else {}
    transfer = envelope.get("transfer") if isinstance(envelope.get("transfer"), dict) else {}
    commander_name = str((incoming or {}).get("provider") or "")
    next_candidate = next(
        (
            item
            for item in envelope.get("provider_team_state") or []
            if isinstance(item, Mapping)
            and item.get("health") == "AVAILABLE"
            and item.get("request_capability") == "available"
            and item.get("route_id") != (incoming or {}).get("route")
        ),
        None,
    )
    team_payload = {
        "schema": TEAM_SCHEMA,
        "updated_at": transfer.get("timestamp"),
        "commander": {
            "provider": commander_name,
            "display_name": commander_name,
            "execution_route": (incoming or {}).get("route"),
            "runtime": (incoming or {}).get("runtime"),
            "health": (incoming or {}).get("health"),
            "quota_label": ((incoming or {}).get("quota") or {}).get("label")
            if isinstance((incoming or {}).get("quota"), dict)
            else "UNKNOWN",
            "observed_at": (incoming or {}).get("observed_at"),
        },
        "previous": {
            "provider": (outgoing or {}).get("provider"),
            "display_name": (outgoing or {}).get("provider"),
            "execution_route": (outgoing or {}).get("route"),
            "runtime": (outgoing or {}).get("runtime"),
            "reason": (outgoing or {}).get("failure_reason"),
            "at": transfer.get("timestamp"),
            "quota": (outgoing or {}).get("quota"),
        }
        if envelope.get("ownership_transferred")
        else None,
        "specialists": envelope.get("active_specialists") or [],
        "next_candidate": {
            "provider": next_candidate.get("provider_id"),
            "display_name": next_candidate.get("display_name"),
            "execution_route": next_candidate.get("route_id"),
            "runtime": next_candidate.get("runtime_id"),
            "health": next_candidate.get("health"),
            "quota_label": (next_candidate.get("quota") or {}).get("label"),
        }
        if isinstance(next_candidate, Mapping)
        else None,
        "handoff_summary": {
            "goal": envelope.get("goal"),
            "current_phase": envelope.get("current_phase"),
            "next_action": envelope.get("next_action"),
            "reason": transfer.get("reason"),
            "at": transfer.get("timestamp"),
            "from": transfer.get("from"),
            "to": transfer.get("to"),
            "run_id": run_id,
        },
        "cooldowns": dict(cooldowns or {}),
        "ownership_transferred": bool(envelope.get("ownership_transferred")),
    }
    _atomic_json(team_state_path(root), team_payload)
    return path


def load_team_state(root: Path) -> dict[str, Any] | None:
    path = team_state_path(root)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return scrub_public(payload)


def team_view(
    cards: list[Mapping[str, Any]], persisted: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Compact team panel. Missing quota is UNKNOWN, never zero."""

    providers = []
    for card in cards:
        windows = card.get("windows") or []
        known = [
            window
            for window in windows
            if isinstance(window, dict)
            and isinstance(window.get("remaining_percent"), (int, float))
            and window.get("quality") in EXACT_QUALITIES
        ]
        if known:
            quota_text = " · ".join(
                f"{window.get('id') or 'quota'} {window['remaining_percent']:g}%"
                for window in known[:2]
            )
            quality = str(known[0].get("quality"))
        else:
            quota_text = "UNKNOWN"
            quality = "UNKNOWN"
        payload = card.get("payload") if isinstance(card.get("payload"), dict) else {}
        providers.append(
            {
                "provider": _CARD_PROVIDER.get(str(card.get("provider")), str(card.get("provider"))),
                "card_provider": card.get("provider"),
                "display_name": card.get("display_name") or card.get("provider"),
                "health": card.get("health") or "UNKNOWN",
                "quota_label": quota_text,
                "quality": quality,
                "observed_at": card.get("observed_at"),
                "cost_mode": payload.get("cost_mode") or "UNKNOWN",
                "request_capability": payload.get("execution") or payload.get("request_capability"),
            }
        )
    commander = None
    previous = None
    specialists: list[Any] = []
    summary = None
    next_candidate = None
    if persisted:
        commander = persisted.get("commander")
        previous = persisted.get("previous")
        specialists = list(persisted.get("specialists") or [])
        summary = persisted.get("handoff_summary")
        next_candidate = persisted.get("next_candidate")
    return scrub_public(
        {
            "commander": commander,
            "previous": previous,
            "specialists": specialists,
            "providers": providers,
            "handoff_summary": summary,
            "next_candidate": next_candidate,
        }
    )
