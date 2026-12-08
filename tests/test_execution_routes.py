from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import unittest
from pathlib import Path

from flowfoundry.executors import (
    ExecutorResult,
    classify_executor_failure,
    resolve_route_executor,
)
from flowfoundry.executors.route_runtime import parse_agent_stream

from flowfoundry.orchestration.commander import select_execution_route
from flowfoundry.providers.routes import (
    API_SPECIALIST,
    COMMANDER_ELIGIBLE,
    AgentRuntime,
    ExecutionRoute,
    ModelProfile,
    ProviderConnector,
    RouteCatalog,
    RouteQuota,
    default_route_catalog,
    credential_domain_compatible,
    map_connector_error,
    overlay_compatibility_routes,
    overlay_qwen_verification,
    route_inventory,
)

NOW = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)


def test_semantic_types_are_distinct() -> None:
    assert ProviderConnector is not ModelProfile
    assert ModelProfile is not AgentRuntime
    assert AgentRuntime is not ExecutionRoute


def test_china_contracts_keep_regions_accounts_and_fault_domains_distinct() -> None:
    catalog = default_route_catalog()
    coding = catalog.routes["alibaba-cn-coding-plan-qwen3-coder-plus-qwen-code"]
    token = catalog.routes["alibaba-cn-tokenplan-qwen-qwencode"]
    standard = catalog.routes["alibaba-cn-standard-qwen-qwencode"]
    assert len({coding.connector_id, token.connector_id, standard.connector_id}) == 3
    assert {coding.account_scope, token.account_scope, standard.account_scope} == {
        "Coding Plan",
        "Token Plan",
        "Standard API",
    }
    assert {coding.execution_state, token.execution_state, standard.execution_state} == {
        "CONFIGURED"
    }
    assert not any(route.commander_eligible for route in (coding, token, standard))

    moonshot = catalog.routes["moonshot-cn-kimi-api"]
    alibaba = catalog.routes["alibaba-cn-standard-kimi-k3-api"]
    assert moonshot.model_profile_id == alibaba.model_profile_id == "kimi-k3"
    assert moonshot.route_id != alibaba.route_id
    assert moonshot.fault_domain != alibaba.fault_domain

    cn_glm = catalog.routes["bigmodel-cn-glm-api"]
    global_glm = catalog.routes["zai-global-glm-api"]
    assert cn_glm.model_profile_id == global_glm.model_profile_id == "glm-5.3"
    assert (cn_glm.region, global_glm.region) == ("CN", "GLOBAL")
    assert cn_glm.connector_id != global_glm.connector_id
    assert catalog.routes[
        "alibaba-cn-standard-minimax-m3-api"
    ].upstream_dependencies == ("minimax",)


def test_api_only_route_cannot_become_worker() -> None:
    catalog = default_route_catalog()
    api_route = catalog.routes["moonshot-cn-kimi-api"]
    assert api_route.runtime_id is None
    assert api_route.capability == API_SPECIALIST
    assert not api_route.worker_verified
    with unittest.TestCase().assertRaisesRegex(ValueError, "must be API_SPECIALIST"):
        replace(api_route, capability=COMMANDER_ELIGIBLE)


def test_configured_and_api_execution_do_not_pass_worker_gate() -> None:
    route = default_route_catalog().routes["moonshot-cn-kimi-api"]
    auth_only = replace(
        route,
        auth_state="AUTH_VERIFIED",
        execution_state="AUTH_VERIFIED",
        health="AVAILABLE",
    )
    api_executed = replace(auth_only, execution_state="EXECUTION_VERIFIED")
    assert not auth_only.worker_verified
    assert not api_executed.worker_verified
    assert not api_executed.commander_eligible

    evidence = {
        "route_id": "alibaba-cn-standard-qwen-qwencode",
        "auth_state": "AUTH_VERIFIED",
        "execution_state": "WORKER_VERIFIED",
        "cost_mode": "FREE_CREDIT",
        "observed_at": "2026-10-03T19:49:28+08:00",
        "gates": {
            "read_only": True,
            "safe_edit": True,
            "shell": True,
            "test": True,
            "permission_ceiling": True,
            "resume": True,
            "cleanup": False,
        },
    }
    catalog = overlay_qwen_verification(default_route_catalog(), evidence)
    route = catalog.routes["alibaba-cn-standard-qwen-qwencode"]
    assert route.auth_state == "AUTH_VERIFIED"
    assert route.execution_state == "EXECUTION_VERIFIED"
    assert route.permission_ceiling == 0
    assert not route.worker_verified

    evidence["gates"]["cleanup"] = True
    catalog = overlay_qwen_verification(default_route_catalog(), evidence)
    route = catalog.routes["alibaba-cn-standard-qwen-qwencode"]
    assert route.execution_state == "WORKER_VERIFIED"
    assert route.health == "AVAILABLE"
    assert route.cost_mode == "FREE_CREDIT"
    assert route.permission_ceiling == 3
    assert route.worker_verified
    assert catalog.routes["deepseek-compat"].execution_state == "UNVERIFIED"


def test_legacy_compatibility_overlay_preserves_live_truth() -> None:
    cards = [
        {
            "provider": "openai",
            "health": "AVAILABLE",
            "quality": "EXACT_OFFICIAL",
            "observed_at": "2026-10-03T12:00:00+00:00",
            "windows": [
                {
                    "id": "five_hour",
                    "remaining_percent": 82,
                    "resets_at": "2026-10-03T15:00:00+00:00",
                }
            ],
            "payload": {
                "installed": True,
                "authenticated": True,
                "request_capability": "available",
                "cost_mode": "INCLUDED",
            },
        },
        {
            "provider": "xai",
            "health": "AVAILABLE",
            "quality": "UNKNOWN",
            "observed_at": "2026-10-03T12:00:00+00:00",
            "windows": [],
            "payload": {
                "installed": True,
                "authenticated": True,
                "request_capability": "available",
            },
        },
        {
            "provider": "google",
            "health": "UNAVAILABLE",
            "quality": "UNKNOWN",
            "observed_at": "2026-10-03T12:00:00+00:00",
            "windows": [],
            "payload": {"installed": False, "authenticated": False},
        },
    ]
    catalog = overlay_compatibility_routes(default_route_catalog(), cards)
    codex = catalog.routes["codex-compat"]
    grok = catalog.routes["grok-compat"]
    gemini = catalog.routes["gemini-compat"]
    assert codex.worker_verified and codex.quota.remaining == 82
    assert grok.worker_verified
    assert gemini.health == "UNAVAILABLE" and not gemini.commander_eligible


def test_route_inventory_groups_routes_without_hard_coded_denominator() -> None:
    catalog = default_route_catalog()
    inventory = route_inventory(catalog)
    by_family = {item["family"]: item for item in inventory}
    assert by_family["Kimi"]["route_count"] >= 3
    assert by_family["GLM"]["route_count"] >= 4
    assert sum(item["route_count"] for item in inventory) == len(catalog.routes)
    assert all(route["quota"]["remaining"] is None for route in by_family["Kimi"]["routes"])


def _selection_catalog() -> RouteCatalog:
    connectors = [
        ProviderConnector("a", "A", "CN", "plan", "native", None, "oauth", fault_domain="fd-a"),
        ProviderConnector("b", "B", "CN", "plan", "native", None, "oauth", fault_domain="fd-b"),
        ProviderConnector("c", "C", "CN", "plan", "native", None, "oauth", fault_domain="fd-a"),
    ]
    models = [ModelProfile("m", "M", ("a", "b", "c"))]
    runtimes = [AgentRuntime("agent", "Agent", "agent", ("shell", "tests"), installed=True)]
    routes = [
        ExecutionRoute(
            route_id=route_id,
            connector_id=connector_id,
            model_profile_id="m",
            remote_model_id="m",
            runtime_id="agent",
            region="CN",
            account_scope="plan",
            protocol="native",
            capability=COMMANDER_ELIGIBLE,
            auth_state="AUTH_VERIFIED",
            execution_state="WORKER_VERIFIED",
            health="AVAILABLE",
            quota=RouteQuota(remaining, "plan", None, "EXACT_OFFICIAL", NOW.isoformat()),
            cost_mode=cost,
            permission_ceiling=ceiling,
            fault_domain=fault,
            last_verified=NOW.isoformat(),
        )
        for route_id, connector_id, fault, remaining, cost, ceiling in (
            ("route-a", "a", "fd-a", 99, "INCLUDED", 3),
            ("route-b", "b", "fd-b", 40, "FREE_CREDIT", 3),
            ("route-c", "c", "fd-a", 100, "INCLUDED", 1),
        )
    ]
    return RouteCatalog(connectors=connectors, models=models, runtimes=runtimes, routes=routes)


def test_commander_route_selection_honors_fault_domain_tools_and_permission() -> None:
    catalog = _selection_catalog()
    selected, why = select_execution_route(
        catalog,
        now=NOW,
        outgoing_route_id="route-a",
        required_tools=("shell", "tests"),
        required_permission=2,
    )
    assert selected is not None and selected.route_id == "route-b"
    assert "fd-b" in why

    selected, _ = select_execution_route(
        catalog,
        now=NOW,
        required_tools=("filesystem",),
    )
    assert selected is None


def test_quota_is_route_scoped_and_unknown_is_not_zero() -> None:
    catalog = _selection_catalog()
    changed = replace(
        catalog.routes["route-b"],
        quota=RouteQuota(5, "plan", None, "EXACT_OFFICIAL", NOW.isoformat()),
    )
    updated = catalog.with_routes(
        changed if route.route_id == "route-b" else route
        for route in catalog.routes.values()
    )
    assert updated.routes["route-b"].quota.remaining == 5
    assert updated.routes["route-a"].quota.remaining == 99
    assert default_route_catalog().routes["moonshot-cn-kimi-api"].quota.remaining is None


def test_credential_domains_and_offline_error_contracts() -> None:
    assert credential_domain_compatible(
        "alibaba-modelstudio-cn-coding-plan", "CODING_PLAN"
    )
    assert not credential_domain_compatible(
        "alibaba-modelstudio-cn-coding-plan", "STANDARD_API"
    )
    assert map_connector_error(
        "zai-global", provider_code="1315", http_status=429
    ) == "CREDENTIAL_DOMAIN_MISMATCH"
    assert map_connector_error(
        "minimax-cn", provider_code=2056, http_status=429
    ) == "PLAN_QUOTA_EXHAUSTED"
    assert map_connector_error(
        "moonshot-cn", provider_code="exceeded_current_quota_error", http_status=429
    ) == "QUOTA_EXHAUSTED"
    assert map_connector_error(
        "bigmodel-cn", provider_code=None, http_status=503
    ) == "UNAVAILABLE"


def test_compatibility_routes_resolve_existing_worker_executors() -> None:
    catalog = default_route_catalog()
    expected = {
        "codex-compat": "codex",
        "claude-compat": "claude",
        "grok-compat": "grok",
        "gemini-compat": "gemini",
        "deepseek-compat": "deepseek",
    }
    for route_id, executor_id in expected.items():
        resolved = resolve_route_executor(
            catalog.routes[route_id],
            root=Path("."),
            permission_level=1,
            timeout_seconds=10,
        )
        assert resolved.executor_id == executor_id
        assert resolved.builtin_codex is (executor_id == "codex")


def test_executor_failures_normalize_for_runtime_failover() -> None:
    cases = (
        ("HTTP 429 too many requests", "RATE_LIMITED"),
        ("quota exceeded for this account", "QUOTA_EXHAUSTED"),
        ("login required", "AUTH_CAPABILITY_LOST"),
        ("network error: ECONNREFUSED", "NETWORK_ERROR"),
        ("permission denied", "PERMISSION_DENIED"),
        ("unclassified process failure", "EXECUTION_ERROR"),
    )
    for error, expected in cases:
        result = ExecutorResult(status="failed", output="", errors=(error,))
        assert classify_executor_failure(result) == expected


def test_grok_acp_stream_keeps_public_messages_and_tool_evidence() -> None:
    lines = (
        '{"method":"session/update","params":{"sessionId":"grok-session",'
        '"update":{"sessionUpdate":"agent_thought_chunk","content":{"type":"text","text":"private"}}}}',
        '{"method":"session/update","params":{"sessionId":"grok-session",'
        '"update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"Checking tests."}}}}',
        '{"method":"session/update","params":{"sessionId":"grok-session",'
        '"update":{"sessionUpdate":"tool_call","title":"Run tests",'
        '"rawInput":{"command":"python -m unittest -v"},"status":"completed"}}}',
    )
    _events, parsed = parse_agent_stream("\n".join(lines), cwd=Path("/tmp/project"))
    assert parsed["session_id"] == "grok-session"
    assert parsed["final_message"] == "Checking tests."
    assert "private" not in parsed["final_message"]
    assert parsed["commands"][0]["command"] == "python -m unittest -v"


class ExecutionRouteTests(unittest.TestCase):
    test_semantic_types_are_distinct = staticmethod(test_semantic_types_are_distinct)
    test_china_contracts_keep_regions_accounts_and_fault_domains_distinct = staticmethod(
        test_china_contracts_keep_regions_accounts_and_fault_domains_distinct
    )
    test_api_only_route_cannot_become_worker = staticmethod(
        test_api_only_route_cannot_become_worker
    )
    test_configured_and_api_execution_do_not_pass_worker_gate = staticmethod(
        test_configured_and_api_execution_do_not_pass_worker_gate
    )
    test_legacy_compatibility_overlay_preserves_live_truth = staticmethod(
        test_legacy_compatibility_overlay_preserves_live_truth
    )
    test_route_inventory_groups_routes_without_hard_coded_denominator = staticmethod(
        test_route_inventory_groups_routes_without_hard_coded_denominator
    )
    test_commander_route_selection_honors_fault_domain_tools_and_permission = staticmethod(
        test_commander_route_selection_honors_fault_domain_tools_and_permission
    )
    test_quota_is_route_scoped_and_unknown_is_not_zero = staticmethod(
        test_quota_is_route_scoped_and_unknown_is_not_zero
    )
    test_credential_domains_and_offline_error_contracts = staticmethod(
        test_credential_domains_and_offline_error_contracts
    )
    test_compatibility_routes_resolve_existing_worker_executors = staticmethod(
        test_compatibility_routes_resolve_existing_worker_executors
    )
    test_executor_failures_normalize_for_runtime_failover = staticmethod(
        test_executor_failures_normalize_for_runtime_failover
    )
    test_grok_acp_stream_keeps_public_messages_and_tool_evidence = staticmethod(
        test_grok_acp_stream_keeps_public_messages_and_tool_evidence
    )


if __name__ == "__main__":
    unittest.main()
