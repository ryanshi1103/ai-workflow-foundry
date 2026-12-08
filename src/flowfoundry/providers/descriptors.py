"""Static provider facts shared by routing, discovery, UI, and execution.

Health, authentication, quota, latency, and session state deliberately do not
live here.  Those facts are refreshed by the existing collectors at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    card_provider_id: str
    display_name: str
    connector_id: str
    model_profile_id: str
    runtime_id: str
    route_id: str
    collector_id: str
    executor_id: str
    agent_id: str | None
    command: str
    region: str
    account_scope: str
    fault_domain: str
    runtime_profile: str
    capabilities: tuple[str, ...]
    auth_environment_names: tuple[str, ...] = ()
    global_default: bool = False
    worker_acceptance_verified: bool = False
    coding_ability: int = 3
    cost_mode: str = "UNKNOWN"


PROVIDER_DESCRIPTORS = (
    ProviderDescriptor(
        "codex", "openai", "Codex", "openai-codex", "codex-current",
        "codex-cli", "codex-compat", "codex", "codex", "codex-builder",
        "codex", "GLOBAL", "Codex session", "openai", "codex_native",
        ("read_project", "edit_files", "shell", "tests"),
        ("OPENAI_API_KEY",), True, True, 5, "INCLUDED",
    ),
    ProviderDescriptor(
        "claude", "anthropic", "Claude Code", "anthropic-claude",
        "claude-current", "claude-code", "claude-compat", "claude", "claude",
        "claude-architect", "claude", "GLOBAL", "Claude session", "anthropic",
        "claude_native", ("read_project", "edit_files", "shell", "tests"),
        ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), True, False, 4, "UNKNOWN",
    ),
    ProviderDescriptor(
        "grok", "xai", "Grok Build", "xai-grok", "grok-current", "grok-build",
        "grok-compat", "grok", "grok", None, "grok", "GLOBAL",
        "Grok Build session", "xai", "grok_build",
        ("read_project", "edit_files", "shell", "tests"),
        ("XAI_API_KEY",), True, True, 4, "INCLUDED",
    ),
    ProviderDescriptor(
        "gemini", "google", "Gemini CLI", "google-gemini", "gemini-current",
        "gemini-cli", "gemini-compat", "gemini", "gemini", "gemini-worker",
        "gemini", "GLOBAL", "Gemini session", "google", "gemini_cli",
        ("read_project", "edit_files", "shell", "tests"),
        ("GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"), True, False, 4, "UNKNOWN",
    ),
    ProviderDescriptor(
        "deepseek", "deepseek", "DeepSeek", "deepseek-runtime",
        "deepseek-current", "deepseek-runtime", "deepseek-compat", "deepseek",
        "deepseek", "deepseek-reviewer", "claude", "CN", "existing runtime",
        "deepseek", "deepseek_compatible",
        ("read_project", "edit_files", "shell", "tests"),
        ("DEEPSEEK_API_KEY",), False, True, 3, "UNKNOWN",
    ),
    ProviderDescriptor(
        "muse", "muse", "Muse Code", "meta-muse", "muse-current", "muse-cli",
        "muse-compat", "muse", "muse", "muse-worker", "muse", "GLOBAL",
        "Muse account", "meta", "muse_cli",
        ("read_project", "edit_files", "shell", "tests"),
        ("META_API_KEY", "MODEL_API_KEY"), False, False, 4, "UNKNOWN",
    ),
    ProviderDescriptor(
        "codebuddy", "codebuddy", "Tencent WorkBuddy / CodeBuddy",
        "tencent-codebuddy", "codebuddy-current", "codebuddy-cli",
        "codebuddy-compat", "codebuddy", "codebuddy", "codebuddy-worker",
        "codebuddy", "CN", "CodeBuddy account", "tencent", "codebuddy_cli",
        ("read_project", "edit_files", "shell", "tests"),
        ("CODEBUDDY_API_KEY",), False, False, 4, "UNKNOWN",
    ),
    ProviderDescriptor(
        "doubao", "doubao", "Doubao / Volcano Ark", "volcengine-doubao",
        "doubao-current", "doubao-ark", "doubao-compat", "doubao", "doubao",
        "doubao-worker", "doubao-ark", "CN", "Coding Plan", "volcengine",
        "ark_coding_plan", ("read_project",),
        ("ARK_API_KEY", "VOLCENGINE_API_KEY"), False, False, 4, "PAID_PLAN",
    ),
)

BY_PROVIDER = {item.provider_id: item for item in PROVIDER_DESCRIPTORS}
BY_CARD_PROVIDER = {item.card_provider_id: item for item in PROVIDER_DESCRIPTORS}
BY_ROUTE = {item.route_id: item for item in PROVIDER_DESCRIPTORS}
BY_RUNTIME = {item.runtime_id: item for item in PROVIDER_DESCRIPTORS}


def descriptor_for_provider(provider_id: str) -> ProviderDescriptor | None:
    return BY_PROVIDER.get(provider_id)


def descriptor_for_card(provider_id: str) -> ProviderDescriptor | None:
    return BY_CARD_PROVIDER.get(provider_id)


def descriptor_for_route(route_id: str) -> ProviderDescriptor | None:
    return BY_ROUTE.get(route_id)


def descriptor_for_runtime(runtime_id: str) -> ProviderDescriptor | None:
    return BY_RUNTIME.get(runtime_id)
