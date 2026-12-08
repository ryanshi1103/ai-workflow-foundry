"""Normalize executor failures into route-level runtime states."""

from __future__ import annotations

from .base import ExecutorResult

FAILOVER_FAILURES = frozenset(
    {
        "RATE_LIMITED",
        "QUOTA_EXHAUSTED",
        "AUTH_CAPABILITY_LOST",
        "PROVIDER_UNAVAILABLE",
        "UNSUPPORTED_ACCOUNT_TIER",
    }
)


def classify_executor_failure(
    result: ExecutorResult,
    *,
    previously_authenticated: bool = True,
) -> str | None:
    if result.status == "completed" and result.agent_response:
        return None
    explicit = result.metadata.get("failure_class")
    if isinstance(explicit, str) and explicit:
        return explicit
    health = result.metadata.get("health")
    if not isinstance(health, str):
        provider_health = result.metadata.get("provider_health")
        if isinstance(provider_health, dict):
            health = provider_health.get("health")
    if health in {
        "RATE_LIMITED",
        "QUOTA_EXHAUSTED",
        "UNSUPPORTED_ACCOUNT_TIER",
        "NETWORK_ERROR",
        "PROVIDER_ERROR",
        "PERMISSION_DENIED",
        "PROVIDER_UNAVAILABLE",
        "UNAVAILABLE",
        "AUTH_CAPABILITY_LOST",
    }:
        return "PROVIDER_UNAVAILABLE" if health == "UNAVAILABLE" else health
    if health in {"AUTH_REQUIRED", "WAITING_HUMAN_AUTH"}:
        return "AUTH_CAPABILITY_LOST" if previously_authenticated else "AUTH_REQUIRED"

    text = " ".join((*result.errors, result.output)).casefold()
    if any(item in text for item in ("rate limit", "rate_limit", "too many requests", "429")):
        return "RATE_LIMITED"
    if "quota" in text and any(item in text for item in ("exhausted", "exceeded", "insufficient")):
        return "QUOTA_EXHAUSTED"
    if any(item in text for item in ("unsupported account", "unsupported_client", "ineligibletier")):
        return "UNSUPPORTED_ACCOUNT_TIER"
    if any(item in text for item in ("not authenticated", "login required", "unauthorized", "sign in")):
        return "AUTH_CAPABILITY_LOST" if previously_authenticated else "AUTH_REQUIRED"
    if any(item in text for item in ("permission denied", "not allowed", "operation not permitted")):
        return "PERMISSION_DENIED"
    if any(item in text for item in ("enotfound", "econnrefused", "network error", "timed out", "eai_again")):
        return "NETWORK_ERROR"
    return "EXECUTION_ERROR"
