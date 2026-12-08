"""Portable provider and permission configuration for workspace launches.

Only provider-independent, machine-safe settings live here. Authentication,
tokens, generated profiles, endpoints, and local network metadata remain in
the user's own provider configuration directories.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path

CLAUDE_PERMISSION_MODES = {
    "m": {"mode": "default", "name": "Manual", "bypass": False},
    "e": {"mode": "acceptEdits", "name": "acceptEdits", "bypass": False},
    "p": {"mode": "plan", "name": "plan (只分析)", "bypass": False},
    "a": {"mode": "auto", "name": "auto", "bypass": False},
    "b": {
        "mode": "bypassPermissions",
        "name": "bypassPermissions",
        "bypass": True,
    },
}

CODEX_PROFILES = {
    "m": {
        "profile": "gpt56-sol-manual",
        "name": "手动确认 (workspace-write + on-request)",
        "is_full": False,
    },
    "p": {
        "profile": "gpt56-sol-readonly",
        "name": "只读规划 (read-only + never)",
        "is_full": False,
    },
    "a": {
        "profile": "gpt56-sol-auto",
        "name": "项目内自动执行 (workspace-write + never)",
        "is_full": False,
    },
    "b": {
        "profile": "gpt56-sol-full",
        "name": "完全访问 ⚠️ (danger-full-access + never)",
        "is_full": True,
    },
}

# Official Grok Build per-launch permission/sandbox profiles, verified against
# Grok Build 1.0.34.  These arguments are deliberately session-local: CC never
# edits ~/.grok/config.toml and Grok remains responsible for authentication,
# sessions, and its native TUI.  Level 1 uses explicit deny rules because the
# CLI's read-only/strict sandboxes cannot initialize on this host; ``dontAsk``
# also denies any tool that is not explicitly allowed.
GROK_PERMISSION_LEVELS = {
    1: {
        "name": "只读规划",
        "detail": "workspace · dontAsk · Read/Grep only",
        "args": (
            "--permission-mode",
            "dontAsk",
            "--allow",
            "Read",
            "--allow",
            "Grep",
            "--deny",
            "Edit",
            "--deny",
            "Bash",
            "--deny",
            "MCPTool",
            "--deny",
            "WebFetch",
            "--deny",
            "WebSearch",
            "--sandbox",
            "workspace",
            "--no-subagents",
            "--disable-web-search",
        ),
        "is_full": False,
    },
    2: {
        "name": "项目内自动修改",
        "detail": "workspace · acceptEdits",
        "args": ("--permission-mode", "acceptEdits", "--sandbox", "workspace"),
        "is_full": False,
    },
    3: {
        "name": "手动确认",
        "detail": "workspace · default (Ask)",
        "args": ("--permission-mode", "default", "--sandbox", "workspace"),
        "is_full": False,
    },
    4: {
        "name": "完全访问",
        "detail": "sandbox off · always-approve",
        "args": ("--always-approve", "--sandbox", "off"),
        "is_full": True,
    },
}

# Gemini CLI 0.62.0 values observed from the installed official CLI.  Runtime
# enforcement remains UNVERIFIED_RUNTIME for this host because the authenticated
# personal OAuth tier is rejected before a model turn can exercise tools.
# The supplemental admin policy remains active even in yolo mode and preserves
# FlowFoundry's independent human-authority boundary.
GEMINI_PERMISSION_LEVELS = {
    1: {
        "name": "只读规划",
        "detail": "plan · sandbox · UNVERIFIED_RUNTIME",
        "args": ("--approval-mode", "plan", "--sandbox"),
        "approval_mode": "plan",
        "sandbox": "requested",
        "runtime_verification": "UNVERIFIED_RUNTIME",
        "is_full": False,
    },
    2: {
        "name": "项目内自动修改",
        "detail": "auto_edit · sandbox · UNVERIFIED_RUNTIME",
        "args": ("--approval-mode", "auto_edit", "--sandbox"),
        "approval_mode": "auto_edit",
        "sandbox": "requested",
        "runtime_verification": "UNVERIFIED_RUNTIME",
        "is_full": False,
    },
    3: {
        "name": "手动确认",
        "detail": "default · sandbox · UNVERIFIED_RUNTIME",
        "args": ("--approval-mode", "default", "--sandbox"),
        "approval_mode": "default",
        "sandbox": "requested",
        "runtime_verification": "UNVERIFIED_RUNTIME",
        "is_full": False,
    },
    4: {
        "name": "完全访问",
        "detail": "yolo · authority policy · UNVERIFIED_RUNTIME",
        "args": ("--approval-mode", "yolo"),
        "approval_mode": "yolo",
        "sandbox": "not_requested",
        "runtime_verification": "UNVERIFIED_RUNTIME",
        "is_full": True,
    },
}


def gemini_authority_policy() -> Path:
    """Return the packaged Founder-authority policy used for every launch."""

    return Path(__file__).with_name("gemini-authority.toml")

PROVIDER_NAMES = {
    "c": "Claude (Anthropic 原生)",
    "d": "DeepSeek V4 Pro",
    "o": "OpenAI Codex (GPT-5.6 Sol)",
    "g": "Grok Build (官方 CLI)",
    "m": "Gemini (官方 CLI)",
}

CLAUDE_NATIVE_PROFILE = "claude_native"
DEEPSEEK_COMPATIBLE_PROFILE = "deepseek_compatible"

_CLAUDE_PROFILE_PROVIDERS = {
    CLAUDE_NATIVE_PROFILE: "claude",
    DEEPSEEK_COMPATIBLE_PROFILE: "deepseek",
}

_ANTHROPIC_ENVIRONMENT_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_EFFORT_LEVEL",
)


def claude_config_dir(provider: str, *, home: Path | None = None) -> Path:
    """Return the isolated Claude-compatible config directory for a provider."""
    provider_home = home or Path.home()
    directory = ".claude-deepseek" if provider == "deepseek" else ".claude-native"
    return provider_home / directory


def claude_runtime_profile(provider: str) -> str | None:
    """Return the declared runtime profile for one Claude-compatible provider."""

    return {
        "claude": CLAUDE_NATIVE_PROFILE,
        "deepseek": DEEPSEEK_COMPATIBLE_PROFILE,
    }.get(provider)


def claude_profile_provider(runtime_profile: str) -> str | None:
    """Resolve a profile to its provider identity without inspecting credentials."""

    return _CLAUDE_PROFILE_PROVIDERS.get(runtime_profile)


def prepare_claude_profile_environment(
    runtime_profile: str,
    environment: MutableMapping[str, str] | None = None,
) -> MutableMapping[str, str]:
    """Prepare exactly the environment used by one declared provider profile."""

    provider = claude_profile_provider(runtime_profile)
    if provider is None:
        raise ValueError(f"unknown Claude-compatible runtime profile: {runtime_profile}")
    target = environment if environment is not None else os.environ
    target["CLAUDE_CONFIG_DIR"] = str(claude_config_dir(provider))
    if provider == "claude":
        for key in _ANTHROPIC_ENVIRONMENT_KEYS:
            target.pop(key, None)
    return target


def prepare_claude_environment(
    provider: str,
    environment: MutableMapping[str, str] | None = None,
) -> MutableMapping[str, str]:
    """Select a provider config without importing credentials into FlowFoundry."""
    runtime_profile = claude_runtime_profile(provider)
    if runtime_profile is None:
        raise ValueError(f"unknown Claude-compatible provider: {provider}")
    return prepare_claude_profile_environment(runtime_profile, environment)
