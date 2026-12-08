"""Doubao / Volcano Ark adapter.

The preferred route is the official Coding Plan OpenAI-compatible API.
/usr/bin/ark on this host is KDE Ark and is never treated as the provider.
No purchase, payment binding, cookie scrape, or key generation is attempted.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping

from ..providers.runtime import isoformat, scrub_public
from .cli_common import ADAPTER_CAPABILITIES, execution_result, redact_text

PROVIDER_ID = "doubao"
DISPLAY_NAME = "Doubao / Volcano Ark"
CODING_PLAN_BASE = "https://ark.cn-beijing.volces.com/api/coding/v3"
# Anthropic-compatible Coding Plan base. Recorded, not the default route.
ANTHROPIC_CODING_BASE = "https://ark.cn-beijing.volces.com/api/coding"
METERED_BASE = "https://ark.cn-beijing.volces.com/api/v3"
AUTH_ENV = ("ARK_API_KEY", "VOLCENGINE_API_KEY")
AUTH_PATHS = (".volcengine", ".ark")
DEFAULT_MODEL = "ark-code-latest"


def _key(environ: Mapping[str, str]) -> str:
    for name in AUTH_ENV:
        value = environ.get(name) or ""
        if value:
            return value
    return ""


def _credential_dir(home: Path) -> bool:
    return any((home / relative).exists() for relative in AUTH_PATHS)


def inspect_doubao(
    *,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
    now: datetime | None = None,
    opener: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    del opener
    moment = now or datetime.now().astimezone()
    environment = os.environ if environ is None else environ
    home_dir = home or Path.home()
    present = bool(_key(environment)) or _credential_dir(home_dir)
    observed_at = isoformat(moment)
    health = "UNKNOWN" if present else "WAITING_HUMAN_AUTH"
    return {
        "provider": PROVIDER_ID,
        "display_name": DISPLAY_NAME,
        "route": "volcano-ark-coding-plan",
        "base_url": CODING_PLAN_BASE,
        "installed": present,
        "credential_present": present,
        "authenticated": bool(_key(environment)),
        "authentication_state": "configured" if _key(environment) else (
            "unverified" if present else "not_authenticated"
        ),
        "request_capability": "unknown" if present else "unavailable",
        "health": health,
        "quota_status": "UNKNOWN",
        "quota_quality": "UNKNOWN",
        "remaining_percent": None,
        "resets_at": None,
        "observed_at": observed_at,
        "stale": False,
        "cost_mode": "UNKNOWN",
        "capabilities": list(ADAPTER_CAPABILITIES),
        "session_id": None,
        "retryable": not present,
        "setup_action": None
        if present
        else (
            "Volcano Ark Coding Plan needs an existing key in the provider "
            "credential store. FlowFoundry did not open billing or generate a key."
        ),
        "human_boundary": None if _key(environment) else "NO_EXISTING_ACCOUNT",
        "error_message": None
        if _key(environment)
        else (
            "No Volcengine session or Coding Plan key is stored. "
            "No console login, purchase, or key generation was performed."
        ),
        "kde_ark_ignored": True,
        "anthropic_base_url": ANTHROPIC_CODING_BASE,
        "anthropic_route": "volcano-ark-coding-plan-anthropic",
        "metered_base_url": METERED_BASE,
        "alternate_routes_selected": False,
    }


def _route_and_cost(base: str) -> tuple[str, str]:
    """Label the requested base. The Coding Plan stays included; metered is explicit."""

    normalized = base.rstrip("/")
    metered = METERED_BASE.rstrip("/")
    coding = CODING_PLAN_BASE.rstrip("/")
    anthropic = ANTHROPIC_CODING_BASE.rstrip("/")
    if normalized == metered or normalized.startswith(metered + "/"):
        return "volcano-ark-metered", "METERED"
    if normalized == coding or normalized.startswith(coding + "/"):
        return "volcano-ark-coding-plan", "INCLUDED"
    if normalized == anthropic or normalized.startswith(anthropic + "/"):
        return "volcano-ark-coding-plan-anthropic", "INCLUDED"
    return "volcano-ark-custom", "UNKNOWN"


def _status_for_http(code: int, body: str) -> str:
    folded = body.casefold()
    if code in {401, 403}:
        return "auth_required"
    if code == 402 or any(
        marker in folded
        for marker in ("plan", "entitlement", "subscription", "套餐", "未开通", "权益")
    ):
        return "plan_required"
    if code == 429 or any(
        marker in folded for marker in ("rate limit", "rate_limit", "请求过于频繁")
    ):
        return "rate_limited"
    if any(marker in folded for marker in ("额度不足", "配额不足", "配额已用")) or (
        "quota" in folded
        and any(marker in folded for marker in ("exhaust", "exceed", "insufficient"))
    ):
        return "quota_exhausted"
    return "error"


def _message_from_completion(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            return delta["content"]
    if isinstance(payload.get("response"), str):
        return payload["response"]
    return ""


def _remaining_percent(payload: dict[str, Any]) -> float | None:
    quota = payload.get("quota")
    if isinstance(quota, dict) and isinstance(quota.get("remaining_percent"), (int, float)):
        return float(quota["remaining_percent"])
    return None


def execute_doubao(
    prompt: str,
    *,
    environ: Mapping[str, str] | None = None,
    opener: Callable[..., Any] | None = None,
    model: str = DEFAULT_MODEL,
    stream: bool = False,
    base_url: str | None = None,
) -> dict[str, Any]:
    environment = os.environ if environ is None else environ
    key = _key(environment)
    base = (base_url or CODING_PLAN_BASE).rstrip("/")
    route, cost_mode = _route_and_cost(base)
    if not key:
        result = execution_result(
            status="auth_required",
            errors=["Doubao / Volcano Ark has no API key in the environment"],
            health="WAITING_HUMAN_AUTH",
        )
        result["route"] = "volcano-ark-coding-plan"
        result["base_url"] = CODING_PLAN_BASE
        return result
    url = f"{base}/chat/completions"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": stream,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
        },
        method="POST",
    )
    command = {"method": "POST", "url": url, "model": model, "stream": stream}
    open_request = opener or urllib.request.urlopen
    try:
        response = open_request(request, timeout=30)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        status = _status_for_http(exc.code, raw)
        result = execution_result(
            status=status,
            errors=[redact_text(raw or exc, 500)],
            command=[f"POST {url}"],
            health={
                "auth_required": "AUTH_REQUIRED",
                "plan_required": "PLAN_REQUIRED",
                "rate_limited": "RATE_LIMITED",
                "quota_exhausted": "QUOTA_EXHAUSTED",
            }.get(status, "PROVIDER_ERROR"),
        )
        result["cost_mode"] = cost_mode
        result["route"] = route
        result["base_url"] = base
        return scrub_public(result)
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return execution_result(
            status="error",
            errors=[redact_text(exc, 300)],
            command=[f"POST {url}"],
            health="NETWORK_ERROR",
        )
    if hasattr(response, "__enter__"):
        with response:
            raw_bytes = response.read()
            code = getattr(response, "status", None) or getattr(response, "code", 200)
    else:
        raw_bytes = response.read()
        code = getattr(response, "status", None) or getattr(response, "code", 200)
    raw = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)
    if int(code) >= 400:
        status = _status_for_http(int(code), raw)
        return execution_result(status=status, errors=[redact_text(raw, 500)], command=[f"POST {url}"])
    if stream:
        parts: list[str] = []
        usage = None
        session_id = None
        for line in raw.splitlines():
            piece = line.strip()
            if not piece or piece == "data: [DONE]" or piece == "[DONE]":
                continue
            if piece.startswith("data:"):
                piece = piece[5:].strip()
            try:
                event = json.loads(piece)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                parts.append(_message_from_completion(event))
                if isinstance(event.get("usage"), dict):
                    usage = event["usage"]
                if event.get("id"):
                    session_id = str(event["id"])[:128]
        result = execution_result(
            status="completed",
            agent_response="".join(parts),
            session_id=session_id,
            usage=usage,
            command=[f"POST {url}"],
            health="AVAILABLE",
        )
    else:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return execution_result(
                status="error",
                errors=["Doubao response was not JSON"],
                command=[f"POST {url}"],
                health="PROVIDER_ERROR",
            )
        if not isinstance(payload, dict):
            payload = {}
        remaining = _remaining_percent(payload)
        result = execution_result(
            status="completed",
            agent_response=_message_from_completion(payload),
            session_id=str(payload["id"])[:128] if payload.get("id") else None,
            usage=payload.get("usage") if isinstance(payload.get("usage"), dict) else None,
            command=[f"POST {url}"],
            health="AVAILABLE",
        )
        if remaining is None:
            result["quota_quality"] = "UNKNOWN"
            result["remaining_percent"] = None
        else:
            result["quota_quality"] = "EXACT_OFFICIAL"
            result["remaining_percent"] = remaining
            result["quota_status"] = f"{remaining:g}%"
    result["cost_mode"] = cost_mode
    result["route"] = route
    result["base_url"] = base
    result["command_meta"] = command
    return scrub_public(result)


def request_doubao_specialist(
    prompt: str,
    *,
    responsible_worker: str,
    **kwargs: Any,
) -> dict[str, Any]:
    result = execute_doubao(prompt, **kwargs)
    result["role"] = "specialist"
    result["responsible_worker"] = responsible_worker
    result["ownership_transferred"] = False
    return result
