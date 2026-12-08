"""Thin execution-route catalog layered over the existing provider runtime.

The catalog is descriptive.  Existing executors remain the source of execution
behaviour; compatibility routes only project their observed state.
"""

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterable, Mapping

from .descriptors import (
    PROVIDER_DESCRIPTORS,
    descriptor_for_card,
    descriptor_for_route,
)
from .runtime import COST_MODES, ProviderRuntimeState, QuotaWindow

API_SPECIALIST = "API_SPECIALIST"
READ_ONLY_AGENT = "READ_ONLY_AGENT"
WORKER = "WORKER"
COMMANDER_ELIGIBLE = "COMMANDER_ELIGIBLE"

REGIONS = frozenset({"CN", "GLOBAL", "US", "EU"})
ROUTE_CAPABILITIES = frozenset(
    {API_SPECIALIST, READ_ONLY_AGENT, WORKER, COMMANDER_ELIGIBLE}
)
EXECUTION_STATES = frozenset(
    {
        "CONTRACT_ONLY",
        "CONFIGURED",
        "AUTH_VERIFIED",
        "EXECUTION_VERIFIED",
        "WORKER_VERIFIED",
        "UNVERIFIED",
    }
)


@dataclass(frozen=True)
class ProviderConnector:
    connector_id: str
    provider_name: str
    region: str
    account_scope: str
    protocol: str
    endpoint: str | None
    auth_type: str
    health: str = "UNKNOWN"
    quota_capability: str = "UNKNOWN"
    cost_mode: str = "UNKNOWN"
    fault_domain: str = ""
    source: str = ""
    last_verified: str = ""

    def __post_init__(self) -> None:
        if self.region not in REGIONS:
            raise ValueError(f"unsupported region: {self.region}")
        if self.cost_mode not in COST_MODES:
            raise ValueError(f"unsupported cost mode: {self.cost_mode}")
        if not self.fault_domain:
            raise ValueError("connector requires an explicit fault_domain")


@dataclass(frozen=True)
class ModelProfile:
    model_id: str
    family: str
    provider_availability: tuple[str, ...]
    context_tokens: int | None = None
    modalities: tuple[str, ...] = ("text",)
    coding_capabilities: tuple[str, ...] = ()
    tool_capabilities: tuple[str, ...] = ()
    status: str = "UNKNOWN"
    source: str = ""
    last_verified: str = ""


@dataclass(frozen=True)
class AgentRuntime:
    runtime_id: str
    display_name: str
    command: str | None
    capabilities: tuple[str, ...]
    installed: bool = False
    session_resume: bool = False
    source: str = ""
    last_verified: str = ""


@dataclass(frozen=True)
class RouteQuota:
    remaining: float | None = None
    window: str | None = None
    reset_at: str | None = None
    quality: str = "UNKNOWN"
    observed_at: str = ""

    def __post_init__(self) -> None:
        if self.quality == "UNKNOWN":
            object.__setattr__(self, "remaining", None)


@dataclass(frozen=True)
class ExecutionRoute:
    route_id: str
    connector_id: str
    model_profile_id: str
    remote_model_id: str
    runtime_id: str | None
    region: str
    account_scope: str
    protocol: str
    capability: str
    auth_state: str
    execution_state: str
    health: str
    quota: RouteQuota = field(default_factory=RouteQuota)
    cost_mode: str = "UNKNOWN"
    permission_ceiling: int = 0
    fault_domain: str = ""
    last_verified: str = ""
    legacy_provider: str | None = None
    required_tools: tuple[str, ...] = ()
    upstream_dependencies: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.region not in REGIONS:
            raise ValueError(f"unsupported region: {self.region}")
        if self.capability not in ROUTE_CAPABILITIES:
            raise ValueError(f"unsupported route capability: {self.capability}")
        if self.execution_state not in EXECUTION_STATES:
            raise ValueError(f"unsupported execution state: {self.execution_state}")
        if self.cost_mode not in COST_MODES:
            raise ValueError(f"unsupported cost mode: {self.cost_mode}")
        if not self.fault_domain:
            raise ValueError("route requires an explicit fault_domain")
        if self.runtime_id is None and self.capability != API_SPECIALIST:
            raise ValueError("a route without AgentRuntime must be API_SPECIALIST")

    @property
    def worker_verified(self) -> bool:
        return (
            self.runtime_id is not None
            and self.capability in {WORKER, COMMANDER_ELIGIBLE}
            and self.auth_state in {"AUTH_VERIFIED", "NOT_REQUIRED"}
            and self.execution_state == "WORKER_VERIFIED"
            and self.health == "AVAILABLE"
        )

    @property
    def commander_eligible(self) -> bool:
        return (
            self.runtime_id is not None
            and self.capability in {WORKER, COMMANDER_ELIGIBLE}
            and self.auth_state in {"AUTH_VERIFIED", "NOT_REQUIRED"}
            and self.execution_state in {"EXECUTION_VERIFIED", "WORKER_VERIFIED"}
            and self.health == "AVAILABLE"
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["worker_verified"] = self.worker_verified
        payload["commander_eligible"] = self.commander_eligible
        return payload


class RouteCatalog:
    """Small in-memory registry; intentionally not a provider framework."""

    def __init__(
        self,
        *,
        connectors: Iterable[ProviderConnector] = (),
        models: Iterable[ModelProfile] = (),
        runtimes: Iterable[AgentRuntime] = (),
        routes: Iterable[ExecutionRoute] = (),
    ) -> None:
        self.connectors = _index(connectors, "connector_id")
        self.models = _index(models, "model_id")
        self.runtimes = _index(runtimes, "runtime_id")
        self.routes = _index(routes, "route_id")
        self.validate()

    def validate(self) -> None:
        for route in self.routes.values():
            connector = self.connectors.get(route.connector_id)
            model = self.models.get(route.model_profile_id)
            if connector is None:
                raise ValueError(f"unknown connector: {route.connector_id}")
            if model is None:
                raise ValueError(f"unknown model: {route.model_profile_id}")
            if route.runtime_id is not None and route.runtime_id not in self.runtimes:
                raise ValueError(f"unknown runtime: {route.runtime_id}")
            if route.connector_id not in model.provider_availability:
                raise ValueError(
                    f"{route.model_profile_id} is not available from {route.connector_id}"
                )
            expected = (connector.region, connector.account_scope, connector.fault_domain)
            actual = (route.region, route.account_scope, route.fault_domain)
            if actual != expected:
                raise ValueError(f"route domain disagrees with connector: {route.route_id}")

    def with_routes(self, routes: Iterable[ExecutionRoute]) -> "RouteCatalog":
        return RouteCatalog(
            connectors=self.connectors.values(),
            models=self.models.values(),
            runtimes=self.runtimes.values(),
            routes=routes,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "connectors": [asdict(item) for item in self.connectors.values()],
            "models": [asdict(item) for item in self.models.values()],
            "runtimes": [asdict(item) for item in self.runtimes.values()],
            "routes": [item.to_dict() for item in self.routes.values()],
        }


def _index(items: Iterable[Any], field_name: str) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for item in items:
        key = str(getattr(item, field_name))
        if key in output:
            raise ValueError(f"duplicate {field_name}: {key}")
        output[key] = item
    return output


VERIFIED = "2026-10-03"


def default_route_catalog() -> RouteCatalog:
    """Return compatibility routes plus Phase-1 China connector contracts."""

    connectors = [
        _connector(
            item.connector_id,
            item.display_name,
            item.region,
            item.account_scope,
            "native-cli",
            None,
            "existing-session",
            item.fault_domain,
            item.cost_mode,
        )
        for item in PROVIDER_DESCRIPTORS
    ] + [
        _connector("alibaba-modelstudio-cn-coding-plan", "Alibaba ModelStudio", "CN", "Coding Plan", "openai-compatible", "https://coding.dashscope.aliyuncs.com/v1", "api-key", "alibaba-cn", "PAID_PLAN", "official:qwen-code-coding-plan", "BAILIAN_CLI_OR_CONSOLE"),
        _connector("alibaba-modelstudio-cn-token-plan", "Alibaba ModelStudio", "CN", "Token Plan", "openai-compatible", "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "api-key", "alibaba-cn", "PAID_PLAN", "official:modelstudio-token-plan", "BAILIAN_CLI_OR_CONSOLE"),
        _connector("alibaba-modelstudio-cn-standard-api", "Alibaba ModelStudio", "CN", "Standard API", "openai-compatible", "https://dashscope.aliyuncs.com/compatible-mode/v1", "api-key", "alibaba-cn", "METERED", "official:modelstudio-api-reference"),
        _connector("alibaba-modelstudio-cn-workspace-api", "Alibaba ModelStudio", "CN", "Standard API Workspace", "openai-compatible", "https://{workspace_id}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "api-key", "alibaba-cn", "METERED", "official:modelstudio-model-contracts"),
        _connector("moonshot-cn", "Moonshot AI", "CN", "Direct API", "openai-compatible", "https://api.moonshot.cn/v1", "api-key", "moonshot-cn", "METERED", "official:moonshot-api", "BALANCE_API"),
        _connector("bigmodel-cn", "BigModel", "CN", "Direct API", "openai-compatible", "https://open.bigmodel.cn/api/paas/v4", "api-key", "bigmodel-cn", "METERED", "official:bigmodel-api", "CONSOLE_OR_REACTIVE_ERROR"),
        _connector("zai-global", "Z.AI", "GLOBAL", "International API", "openai-compatible", "https://api.z.ai/api/paas/v4", "api-key", "zai-global", "METERED", "official:zai-api", "REACTIVE_ERROR"),
        _connector("minimax-cn", "MiniMax", "CN", "Direct API", "openai-compatible", "https://api.minimax.cn/v1", "api-key", "minimax-cn", "METERED", "official:minimax-api", "CONSOLE_ONLY"),
    ]
    models = [
        _model(item.model_profile_id, item.display_name, (item.connector_id,))
        for item in PROVIDER_DESCRIPTORS
    ] + [
        _model("qwen3-coder-plus", "Qwen", ("alibaba-modelstudio-cn-coding-plan",), source="https://help.aliyun.com/en/model-studio/coding-plan"),
        _model("qwen3.8-max", "Qwen", ("alibaba-modelstudio-cn-token-plan", "alibaba-modelstudio-cn-standard-api"), source="https://help.aliyun.com/en/model-studio/getting-started/models"),
        _model("kimi-k2.5", "Kimi", ("alibaba-modelstudio-cn-coding-plan",), source="https://help.aliyun.com/en/model-studio/coding-plan"),
        _model("kimi-k3", "Kimi", ("moonshot-cn", "alibaba-modelstudio-cn-workspace-api"), context_tokens=1_000_000, modalities=("text", "image"), source="https://platform.kimi.com/docs/models"),
        _model("glm-5", "GLM", ("alibaba-modelstudio-cn-coding-plan",), source="https://help.aliyun.com/en/model-studio/coding-plan"),
        _model("glm-5.3", "GLM", ("bigmodel-cn", "zai-global", "alibaba-modelstudio-cn-workspace-api"), context_tokens=1_000_000, source="https://docs.bigmodel.cn/cn/guide/models/text/glm-5.3"),
        _model("MiniMax-M2.5", "MiniMax", ("alibaba-modelstudio-cn-coding-plan",), source="https://help.aliyun.com/en/model-studio/coding-plan"),
        _model("MiniMax-M3", "MiniMax", ("minimax-cn", "alibaba-modelstudio-cn-workspace-api"), context_tokens=1_000_000, modalities=("text", "image", "video"), source="https://platform.minimax.cn/docs/guides/text-generation"),
    ]
    runtimes = [
        AgentRuntime(
            runtime_id=item.runtime_id,
            display_name=item.display_name,
            command=item.command,
            capabilities=item.capabilities,
            installed=shutil.which(item.command) is not None,
            session_resume=item.runtime_id != "gemini-cli",
            last_verified=VERIFIED,
        )
        for item in PROVIDER_DESCRIPTORS
    ] + [
        AgentRuntime(
            runtime_id="qwen-code",
            display_name="Qwen Code",
            command="qwen",
            capabilities=("read_project", "edit_files", "shell", "tests"),
            installed=shutil.which("qwen") is not None,
            session_resume=True,
            last_verified=VERIFIED,
        )
    ]
    routes = [
        _compat(
            item.route_id,
            item.connector_id,
            item.model_profile_id,
            item.runtime_id,
            item.region,
            item.account_scope,
            item.fault_domain,
            item.provider_id,
        )
        for item in PROVIDER_DESCRIPTORS
    ] + [
        _route("alibaba-cn-coding-plan-qwen3-coder-plus-qwen-code", "alibaba-modelstudio-cn-coding-plan", "qwen3-coder-plus", "qwen-code", "CN", "Coding Plan", WORKER, "PAID_PLAN", "alibaba-cn"),
        _route("alibaba-cn-tokenplan-qwen-qwencode", "alibaba-modelstudio-cn-token-plan", "qwen3.8-max", "qwen-code", "CN", "Token Plan", WORKER, "PAID_PLAN", "alibaba-cn"),
        _route("alibaba-cn-standard-qwen-qwencode", "alibaba-modelstudio-cn-standard-api", "qwen3.8-max", "qwen-code", "CN", "Standard API", WORKER, "METERED", "alibaba-cn"),
        _route("alibaba-cn-codingplan-kimi-qwencode", "alibaba-modelstudio-cn-coding-plan", "kimi-k2.5", "qwen-code", "CN", "Coding Plan", WORKER, "PAID_PLAN", "alibaba-cn"),
        _route("alibaba-cn-codingplan-glm-qwencode", "alibaba-modelstudio-cn-coding-plan", "glm-5", "qwen-code", "CN", "Coding Plan", WORKER, "PAID_PLAN", "alibaba-cn"),
        _route("alibaba-cn-codingplan-minimax-qwencode", "alibaba-modelstudio-cn-coding-plan", "MiniMax-M2.5", "qwen-code", "CN", "Coding Plan", WORKER, "PAID_PLAN", "alibaba-cn"),
        _route("alibaba-cn-standard-kimi-k3-api", "alibaba-modelstudio-cn-workspace-api", "kimi-k3", None, "CN", "Standard API Workspace", API_SPECIALIST, "METERED", "alibaba-cn"),
        _route("alibaba-cn-standard-glm-5.3-api", "alibaba-modelstudio-cn-workspace-api", "glm-5.3", None, "CN", "Standard API Workspace", API_SPECIALIST, "METERED", "alibaba-cn"),
        _route("alibaba-cn-standard-minimax-m3-api", "alibaba-modelstudio-cn-workspace-api", "MiniMax-M3", None, "CN", "Standard API Workspace", API_SPECIALIST, "METERED", "alibaba-cn", remote_model_id="MiniMax/MiniMax-M3", upstream_dependencies=("minimax",)),
        _route("moonshot-cn-kimi-api", "moonshot-cn", "kimi-k3", None, "CN", "Direct API", API_SPECIALIST, "METERED", "moonshot-cn"),
        _route("bigmodel-cn-glm-api", "bigmodel-cn", "glm-5.3", None, "CN", "Direct API", API_SPECIALIST, "METERED", "bigmodel-cn"),
        _route("zai-global-glm-api", "zai-global", "glm-5.3", None, "GLOBAL", "International API", API_SPECIALIST, "METERED", "zai-global"),
        _route("minimax-cn-direct-api", "minimax-cn", "MiniMax-M3", None, "CN", "Direct API", API_SPECIALIST, "METERED", "minimax-cn"),
    ]
    return RouteCatalog(connectors=connectors, models=models, runtimes=runtimes, routes=routes)


def _connector(
    connector_id: str,
    name: str,
    region: str,
    scope: str,
    protocol: str,
    endpoint: str | None,
    auth_type: str,
    fault_domain: str,
    cost_mode: str = "UNKNOWN",
    source: str = "compatibility adapter",
    quota_capability: str = "ROUTE_SCOPED",
) -> ProviderConnector:
    return ProviderConnector(
        connector_id=connector_id,
        provider_name=name,
        region=region,
        account_scope=scope,
        protocol=protocol,
        endpoint=endpoint,
        auth_type=auth_type,
        quota_capability=quota_capability,
        cost_mode=cost_mode,
        fault_domain=fault_domain,
        source=source,
        last_verified=VERIFIED,
    )


def _model(
    model_id: str,
    family: str,
    connectors: tuple[str, ...],
    *,
    context_tokens: int | None = None,
    modalities: tuple[str, ...] = ("text",),
    source: str = "compatibility adapter",
) -> ModelProfile:
    return ModelProfile(
        model_id=model_id,
        family=family,
        provider_availability=connectors,
        context_tokens=context_tokens,
        modalities=modalities,
        coding_capabilities=("metadata_only",),
        tool_capabilities=("route_dependent",),
        status="CATALOGED",
        source=source,
        last_verified=VERIFIED,
    )


def _compat(
    route_id: str,
    connector_id: str,
    model_id: str,
    runtime_id: str,
    region: str,
    scope: str,
    fault_domain: str,
    legacy_provider: str,
) -> ExecutionRoute:
    return ExecutionRoute(
        route_id=route_id,
        connector_id=connector_id,
        model_profile_id=model_id,
        remote_model_id=model_id,
        runtime_id=runtime_id,
        region=region,
        account_scope=scope,
        protocol="native-cli",
        capability=COMMANDER_ELIGIBLE,
        auth_state="UNKNOWN",
        execution_state="UNVERIFIED",
        health="UNKNOWN",
        cost_mode="UNKNOWN",
        permission_ceiling=3,
        fault_domain=fault_domain,
        legacy_provider=legacy_provider,
    )


def _route(
    route_id: str,
    connector_id: str,
    model_id: str,
    runtime_id: str | None,
    region: str,
    scope: str,
    capability: str,
    cost_mode: str,
    fault_domain: str,
    *,
    remote_model_id: str | None = None,
    upstream_dependencies: tuple[str, ...] = (),
) -> ExecutionRoute:
    return ExecutionRoute(
        route_id=route_id,
        connector_id=connector_id,
        model_profile_id=model_id,
        remote_model_id=remote_model_id or model_id,
        runtime_id=runtime_id,
        region=region,
        account_scope=scope,
        protocol="openai-compatible",
        capability=capability,
        auth_state="AUTH_REQUIRED",
        execution_state="CONFIGURED",
        health="AUTH_REQUIRED",
        cost_mode=cost_mode,
        permission_ceiling=0,
        fault_domain=fault_domain,
        last_verified="",
        upstream_dependencies=upstream_dependencies,
    )


_CARD_PROVIDER = {
    item.card_provider_id: item.provider_id for item in PROVIDER_DESCRIPTORS
}


def overlay_compatibility_routes(
    catalog: RouteCatalog, cards: Iterable[Mapping[str, Any]]
) -> RouteCatalog:
    """Overlay live legacy card truth without changing any legacy executor."""

    by_provider = {
        _CARD_PROVIDER.get(str(card.get("provider")), str(card.get("provider"))): card
        for card in cards
    }
    updated: list[ExecutionRoute] = []
    for route in catalog.routes.values():
        if not route.legacy_provider or route.legacy_provider not in by_provider:
            updated.append(route)
            continue
        card = by_provider[route.legacy_provider]
        payload = card.get("payload") if isinstance(card.get("payload"), dict) else {}
        health = str(card.get("health") or "UNKNOWN")
        authenticated = bool(payload.get("authenticated")) or health == "AVAILABLE"
        request_capability = str(payload.get("request_capability") or "")
        executable = bool(payload.get("installed")) or health not in {"UNAVAILABLE"}
        descriptor = descriptor_for_card(str(card.get("provider")))
        accepted_worker = bool(descriptor and descriptor.worker_acceptance_verified)
        available = (
            health == "AVAILABLE"
            and authenticated
            and request_capability == "available"
            and accepted_worker
        )
        window = next(iter(card.get("windows") or []), {})
        remaining = window.get("remaining_percent") if isinstance(window, dict) else None
        quality = str(card.get("quality") or "UNKNOWN")
        if not isinstance(remaining, (float, int)):
            # Exact local token usage is not exact remaining quota.
            quality = "UNKNOWN"
        quota = RouteQuota(
            remaining=remaining if isinstance(remaining, (float, int)) else None,
            window=str(window.get("id") or "") or None if isinstance(window, dict) else None,
            reset_at=window.get("resets_at") if isinstance(window, dict) else None,
            quality=quality,
            observed_at=str(card.get("observed_at") or ""),
        )
        updated.append(
            replace(
                route,
                auth_state="AUTH_VERIFIED" if authenticated else str(payload.get("authentication_state") or health),
                execution_state="WORKER_VERIFIED" if available and executable else "UNVERIFIED",
                health=health,
                quota=quota,
                cost_mode=str(payload.get("cost_mode") or route.cost_mode),
                last_verified=str(card.get("observed_at") or route.last_verified),
            )
        )
    return catalog.with_routes(updated)


_QWEN_STANDARD_ROUTE_ID = "alibaba-cn-standard-qwen-qwencode"
_QWEN_WORKER_GATES = (
    "read_only",
    "safe_edit",
    "shell",
    "test",
    "permission_ceiling",
    "resume",
    "cleanup",
)


def overlay_qwen_verification(
    catalog: RouteCatalog, evidence: Mapping[str, Any] | None
) -> RouteCatalog:
    """Apply local Qwen acceptance evidence without making it catalog truth.

    The default catalog remains portable and fail-closed.  A route reaches
    WORKER_VERIFIED only when every observed worker gate is explicitly true.
    """

    if not evidence or evidence.get("route_id") != _QWEN_STANDARD_ROUTE_ID:
        return catalog
    route = catalog.routes.get(_QWEN_STANDARD_ROUTE_ID)
    if route is None or evidence.get("auth_state") != "AUTH_VERIFIED":
        return catalog

    requested_state = str(evidence.get("execution_state") or "AUTH_VERIFIED")
    execution_verified = requested_state in {
        "EXECUTION_VERIFIED",
        "WORKER_VERIFIED",
    }
    gates = evidence.get("gates")
    worker_verified = (
        requested_state == "WORKER_VERIFIED"
        and isinstance(gates, Mapping)
        and all(gates.get(name) is True for name in _QWEN_WORKER_GATES)
    )
    execution_state = (
        "WORKER_VERIFIED"
        if worker_verified
        else "EXECUTION_VERIFIED"
        if execution_verified
        else "AUTH_VERIFIED"
    )
    cost_mode = str(evidence.get("cost_mode") or route.cost_mode)
    if cost_mode not in COST_MODES:
        cost_mode = route.cost_mode
    observed_at = str(evidence.get("observed_at") or "")
    verified = replace(
        route,
        auth_state="AUTH_VERIFIED",
        execution_state=execution_state,
        health="AVAILABLE" if execution_verified else "AUTH_VERIFIED",
        cost_mode=cost_mode,
        permission_ceiling=3 if worker_verified else 0,
        last_verified=observed_at,
    )
    return catalog.with_routes(
        verified if item.route_id == verified.route_id else item
        for item in catalog.routes.values()
    )


def route_inventory(catalog: RouteCatalog) -> list[dict[str, Any]]:
    """Compact model-family summary for Control Center drill-down."""

    groups: dict[str, list[dict[str, Any]]] = {}
    for route in catalog.routes.values():
        connector = catalog.connectors[route.connector_id]
        model = catalog.models[route.model_profile_id]
        runtime = catalog.runtimes.get(route.runtime_id or "")
        groups.setdefault(model.family, []).append(
            {
                **route.to_dict(),
                "provider_name": connector.provider_name,
                "model_id": model.model_id,
                "runtime_name": runtime.display_name if runtime else "API Specialist",
            }
        )
    return [
        {
            "family": family,
            "route_count": len(routes),
            "available_count": sum(r["health"] == "AVAILABLE" for r in routes),
            "routes": sorted(routes, key=lambda item: item["route_id"]),
        }
        for family, routes in sorted(groups.items())
    ]


def route_to_runtime_state(route: ExecutionRoute, catalog: RouteCatalog) -> ProviderRuntimeState:
    """Project a route into the existing Commander scorer."""

    runtime = catalog.runtimes.get(route.runtime_id or "")
    windows: tuple[QuotaWindow, ...] = ()
    if route.quota.window:
        windows = (
            QuotaWindow(
                id=route.quota.window,
                remaining_percent=route.quota.remaining,
                resets_at=route.quota.reset_at,
                quality=route.quota.quality,
                observed_at=route.quota.observed_at,
            ),
        )
    descriptor = descriptor_for_route(route.route_id)
    return ProviderRuntimeState(
        provider=route.route_id,
        display_name=descriptor.display_name if descriptor else route.route_id,
        account_label=route.account_scope,
        installed=bool(runtime and runtime.installed),
        authenticated=route.auth_state in {"AUTH_VERIFIED", "NOT_REQUIRED"},
        authentication_state=route.auth_state,
        request_capability="available" if route.commander_eligible else "unavailable",
        health=route.health,
        windows=windows,
        quota_quality=route.quota.quality,
        observed_at=route.quota.observed_at or route.last_verified,
        cost_mode=route.cost_mode,
        capabilities=runtime.capabilities if runtime else (),
        coding_ability=descriptor.coding_ability if descriptor else 3,
        route=route.route_id,
        extra={
            "route_id": route.route_id,
            "provider_id": descriptor.provider_id if descriptor else route.legacy_provider,
            "runtime_id": route.runtime_id,
            "fault_domain": route.fault_domain,
            "permission_ceiling": route.permission_ceiling,
        },
    )


ERROR_MAPS: dict[str, dict[str, str]] = {
    "moonshot-cn": {
        "invalid_authentication_error": "AUTH_REQUIRED",
        "incorrect_api_key_error": "AUTH_REQUIRED",
        "credential_domain_mismatch": "CREDENTIAL_DOMAIN_MISMATCH",
        "exceeded_current_quota_error": "QUOTA_EXHAUSTED",
        "rate_limit_reached_error": "RATE_LIMITED",
        "engine_overloaded_error": "DEGRADED",
    },
    "bigmodel-cn": {
        "1000": "AUTH_REQUIRED",
        "1001": "AUTH_REQUIRED",
        "1005": "WAITING_HUMAN_AUTH",
        "1113": "QUOTA_EXHAUSTED",
        "1211": "MODEL_UNAVAILABLE",
        "1302": "RATE_LIMITED",
        "1315": "CREDENTIAL_DOMAIN_MISMATCH",
    },
    "zai-global": {
        "1000": "AUTH_REQUIRED",
        "1001": "AUTH_REQUIRED",
        "1005": "WAITING_HUMAN_AUTH",
        "1113": "QUOTA_EXHAUSTED",
        "1211": "MODEL_UNAVAILABLE",
        "1302": "RATE_LIMITED",
        "1315": "CREDENTIAL_DOMAIN_MISMATCH",
    },
    "minimax-cn": {
        "1002": "RATE_LIMITED",
        "1004": "AUTH_REQUIRED",
        "1008": "QUOTA_EXHAUSTED",
        "2045": "RATE_LIMITED",
        "2049": "AUTH_REQUIRED",
        "2056": "PLAN_QUOTA_EXHAUSTED",
    },
}


def map_connector_error(
    connector_id: str, *, provider_code: str | int | None, http_status: int | None = None
) -> str:
    """Normalize a provider error without merging account or route state."""

    mapped = ERROR_MAPS.get(connector_id, {}).get(str(provider_code or ""))
    if mapped:
        return mapped
    return {
        401: "AUTH_REQUIRED",
        403: "PERMISSION_DENIED",
        404: "MODEL_UNAVAILABLE",
        429: "RATE_LIMITED",
        500: "DEGRADED",
        503: "UNAVAILABLE",
        504: "DEGRADED",
    }.get(http_status, "PROVIDER_ERROR")


_ALIBABA_CREDENTIAL_DOMAINS = {
    "alibaba-modelstudio-cn-coding-plan": "CODING_PLAN",
    "alibaba-modelstudio-cn-token-plan": "TOKEN_PLAN",
    "alibaba-modelstudio-cn-standard-api": "STANDARD_API",
    "alibaba-modelstudio-cn-workspace-api": "STANDARD_API",
}


def credential_domain_compatible(connector_id: str, credential_domain: str) -> bool:
    """Check only credential class, never credential material."""

    expected = _ALIBABA_CREDENTIAL_DOMAINS.get(connector_id)
    return expected is None or expected == credential_domain
