"""Provider runtime facts. Unknown quota stays unknown and is never stored as zero."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

EXACT_QUALITIES = frozenset({"EXACT_OFFICIAL", "EXACT_LOCAL"})
QUALITY_VALUES = frozenset(
    {
        "EXACT_OFFICIAL",
        "EXACT_LOCAL",
        "OFFICIAL_UNSTABLE",
        "OBSERVED_INTERNAL",
        "ESTIMATED",
        "UNKNOWN",
    }
)
COST_MODES = frozenset({"INCLUDED", "FREE_CREDIT", "METERED", "PAID_PLAN", "UNKNOWN"})

_SECRET_KEY = re.compile(
    r"(secret|password|authorization|cookie|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|credential|private[_-]?key|chain[_-]?of[_-]?thought|"
    r"hidden[_-]?reasoning|^reasoning$|^thought$|^thinking$)",
    re.IGNORECASE,
)
_SECRET_VALUE = re.compile(
    r"(?i)\b(sk-[a-z0-9_-]{8,}|bearer\s+[a-z0-9._~+/=-]{8,})\b"
)
_REDACTED = "[redacted]"


class CostMode:
    INCLUDED = "INCLUDED"
    FREE_CREDIT = "FREE_CREDIT"
    METERED = "METERED"
    PAID_PLAN = "PAID_PLAN"
    UNKNOWN = "UNKNOWN"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(value: datetime | None) -> str:
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def scrub_public(value: Any) -> Any:
    """Drop hidden reasoning and credential material from a public payload."""

    if isinstance(value, str):
        return _SECRET_VALUE.sub(_REDACTED, value)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if _SECRET_KEY.search(name):
                continue
            cleaned[name] = scrub_public(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [scrub_public(item) for item in value]
    return value


@dataclass(frozen=True)
class QuotaWindow:
    id: str
    remaining_percent: float | None
    resets_at: str | None
    quality: str
    observed_at: str
    stale: bool = False

    def __post_init__(self) -> None:
        quality = self.quality if self.quality in QUALITY_VALUES else "UNKNOWN"
        object.__setattr__(self, "quality", quality)
        if quality == "UNKNOWN":
            object.__setattr__(self, "remaining_percent", None)
        elif self.remaining_percent is not None:
            remaining = float(self.remaining_percent)
            if remaining < 0 or remaining > 100:
                object.__setattr__(self, "remaining_percent", None)
                object.__setattr__(self, "quality", "UNKNOWN")
            else:
                object.__setattr__(self, "remaining_percent", remaining)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProviderRuntimeState:
    provider: str
    display_name: str
    account_label: str
    installed: bool
    authenticated: bool
    authentication_state: str
    request_capability: str
    health: str
    windows: tuple[QuotaWindow, ...] = ()
    quota_quality: str = "UNKNOWN"
    observed_at: str = ""
    stale: bool = False
    cost_mode: str = "UNKNOWN"
    capabilities: tuple[str, ...] = ()
    latency_ms: int | None = None
    session_id: str | None = None
    coding_ability: int = 3
    cli_version: str | None = None
    executable_path: str | None = None
    error_message: str | None = None
    retryable: bool | None = None
    auth_method: str = "unknown"
    setup_action: str | None = None
    route: str | None = None
    help_verified: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        quality = self.quota_quality if self.quota_quality in QUALITY_VALUES else "UNKNOWN"
        object.__setattr__(self, "quota_quality", quality)
        cost_mode = self.cost_mode if self.cost_mode in COST_MODES else "UNKNOWN"
        object.__setattr__(self, "cost_mode", cost_mode)
        if self.session_id is not None:
            object.__setattr__(self, "session_id", str(self.session_id)[:128] or None)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["windows"] = [window.to_dict() for window in self.windows]
        payload.pop("extra", None)
        public_extra = scrub_public(self.extra)
        if isinstance(public_extra, dict):
            payload.update(public_extra)
        return scrub_public(payload)


def exact_remaining(state: ProviderRuntimeState) -> float | None:
    """Lowest fresh exact remaining percent, or None when nothing exact is known."""

    values: list[float] = []
    for window in state.windows:
        if window.stale or window.quality not in EXACT_QUALITIES:
            continue
        if window.remaining_percent is None:
            continue
        values.append(window.remaining_percent)
    if not values:
        return None
    return min(values)


def unknown_window(window_id: str, observed_at: str) -> QuotaWindow:
    return QuotaWindow(
        id=window_id,
        remaining_percent=None,
        resets_at=None,
        quality="UNKNOWN",
        observed_at=observed_at,
        stale=False,
    )


def quota_label(state: ProviderRuntimeState) -> str:
    remaining = exact_remaining(state)
    if remaining is None:
        return "UNKNOWN"
    rendered = f"{remaining:g}%"
    return rendered
