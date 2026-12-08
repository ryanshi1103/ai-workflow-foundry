"""Provider discovery without credential disclosure; remote probes are opt-in."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from ..providers.descriptors import PROVIDER_DESCRIPTORS
from ..workspace.providers.config import (
    claude_profile_provider,
    prepare_claude_profile_environment,
)
from .models import AgentSpec
from .registry import AgentRegistry

_AUTH_ENV = {
    item.provider_id: item.auth_environment_names for item in PROVIDER_DESCRIPTORS
}

_CODEX_AUTH_TIMEOUT_SECONDS = 3.0
_AUTH_OUTPUT_LIMIT = 4_096
_XAI_DISCOVERY_OUTPUT_LIMIT = 65_536
_XAI_MODELS_ENDPOINT = "https://api.x.ai/v1/models"

CommandRunner = Callable[
    [tuple[str, ...], float, Mapping[str, str] | None],
    subprocess.CompletedProcess[str],
]
XaiAuthProbe = Callable[[str, str, float], str]


def _run_command(
    command: tuple[str, ...],
    timeout_seconds: float,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one fixed discovery command without a shell or inherited stdin."""

    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
        env=dict(environment) if environment is not None else None,
    )


def _probe_xai_authentication(
    api_key: str,
    model: str,
    timeout_seconds: float,
) -> str:
    """Verify an xAI key and model grant without making an inference request."""

    request = urllib.request.Request(
        _XAI_MODELS_ENDPOINT,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            raw = response.read(_XAI_DISCOVERY_OUTPUT_LIMIT + 1)
            if response.status != 200 or len(raw) > _XAI_DISCOVERY_OUTPUT_LIMIT:
                return "unverified"
        payload = json.loads(raw)
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return "unverified"
        available = {
            str(item["id"])
            for item in entries
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        }
        return "verified" if model in available else "model_unavailable"
    except urllib.error.HTTPError as exc:
        return "not_authenticated" if exc.code in {401, 403} else "unverified"
    except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError):
        return "unverified"


def credential_sources(provider: str) -> tuple[str, ...]:
    """Return credential variable names only, never their values."""

    return _AUTH_ENV.get(provider, ())


@dataclass(frozen=True)
class ProviderStatus:
    agent_id: str
    provider: str
    model: str
    executable: str
    installed: bool
    availability: str
    readiness: str
    authentication_state: str
    runtime_profile: str | None
    provider_identity_state: str
    credential_sources: tuple[str, ...]
    setup_action: str | None
    health: str = "UNKNOWN"
    auth_method: str = "unknown"
    request_capability: str = "unknown"
    availability_reason: str | None = None
    error_message: str | None = None
    quota_status: str = "UNKNOWN"
    quota_quality: str = "UNKNOWN"
    retryable: bool | None = None
    checked_at: str | None = None
    executable_path: str | None = None
    cli_version: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "agent_id": self.agent_id,
            "provider": self.provider,
            "model": self.model,
            "executable": self.executable,
            "installed": self.installed,
            "availability": self.availability,
            "readiness": self.readiness,
            "authentication_state": self.authentication_state,
            "runtime_profile": self.runtime_profile,
            "provider_identity_state": self.provider_identity_state,
            "credential_sources": list(self.credential_sources),
            "setup_action": self.setup_action,
            "health": self.health,
            "auth_method": self.auth_method,
            "request_capability": self.request_capability,
            "availability_reason": self.availability_reason,
            "error_message": self.error_message,
            "quota_status": self.quota_status,
            "quota_quality": self.quota_quality,
            "retryable": self.retryable,
            "checked_at": self.checked_at,
            "executable_path": self.executable_path,
            "cli_version": self.cli_version,
        }


class ProviderDiscovery:
    def __init__(
        self,
        registry: AgentRegistry,
        *,
        executable_lookup: Callable[[str], str | None] = shutil.which,
        environ: Mapping[str, str] | None = None,
        command_runner: CommandRunner | None = None,
        auth_timeout_seconds: float = _CODEX_AUTH_TIMEOUT_SECONDS,
        verify_remote: bool = False,
        xai_auth_probe: XaiAuthProbe | None = None,
        gemini_settings_path: Path | None = None,
    ) -> None:
        self.source = registry
        self.executable_lookup = executable_lookup
        self.environ = os.environ if environ is None else environ
        self.command_runner = command_runner or _run_command
        self.auth_timeout_seconds = max(0.1, auth_timeout_seconds)
        self.verify_remote = verify_remote
        self.xai_auth_probe = xai_auth_probe or _probe_xai_authentication
        self.gemini_settings_path = gemini_settings_path or (
            Path.home() / ".gemini" / "settings.json"
        )

    def inspect(self) -> tuple[ProviderStatus, ...]:
        return tuple(self._status(agent) for agent in self.source.list())

    def registry(self) -> AgentRegistry:
        statuses = {status.agent_id: status for status in self.inspect()}
        return AgentRegistry(
            replace(
                agent,
                # A present executable is not an executable provider.  Runtime
                # health, authentication and account capability must all reach
                # READY before the router may select it.
                availability=statuses[agent.id].readiness == "READY",
                readiness=statuses[agent.id].readiness,
                authentication_state=statuses[agent.id].authentication_state,
                provider_identity_state=statuses[agent.id].provider_identity_state,
            )
            for agent in self.source.list()
        )

    def _status(self, agent: AgentSpec) -> ProviderStatus:
        executable = agent.command_template[0] if agent.command_template else ""
        resolved_executable = self.executable_lookup(executable) if executable else None
        installed = bool(resolved_executable)
        sources = credential_sources(agent.provider)
        provider_identity_state = self._provider_identity_state(agent)
        health = "UNKNOWN"
        auth_method = "unknown"
        request_capability = "unknown"
        availability_reason = None
        error_message = None
        quota_status = "UNKNOWN"
        quota_quality = "UNKNOWN"
        retryable: bool | None = None
        cli_version: str | None = None
        checked_at = datetime.now(timezone.utc).isoformat()
        if agent.local:
            authentication_state = "not_required"
        elif (
            agent.provider == "codex"
            and installed
            and provider_identity_state == "verified"
        ):
            authentication_state = self._codex_authentication_state(
                str(resolved_executable)
            )
        elif (
            agent.provider in {"claude", "deepseek"}
            and installed
            and provider_identity_state == "verified"
        ):
            authentication_state = self._claude_profile_authentication_state(
                str(resolved_executable), agent.runtime_profile
            )
        elif (
            agent.provider == "gemini"
            and installed
            and provider_identity_state == "verified"
        ):
            gemini = self._gemini_runtime_state(str(resolved_executable))
            authentication_state = gemini["authentication_state"]
            health = gemini["health"]
            auth_method = gemini["auth_method"]
            request_capability = gemini["request_capability"]
            availability_reason = gemini["availability_reason"]
            error_message = gemini.get("error_message")
            retryable = gemini["retryable"]
            version_result = self._bounded_auth_status(
                (str(resolved_executable), "--version"), environment=None
            )
            if version_result is not None and version_result.returncode == 0:
                version_lines = (version_result.stdout or "").strip().splitlines()
                cli_version = version_lines[0] if version_lines else None
        elif (
            agent.provider == "grok"
            and installed
            and provider_identity_state == "verified"
        ):
            authentication_state = self._grok_authentication_state(agent.model)
        elif agent.provider == "doubao" and provider_identity_state == "verified":
            extended = self._extended_probe("doubao", None)
            authentication_state = str(extended["authentication_state"])
            health = str(extended["health"])
            auth_method = str(extended.get("auth_method") or "unknown")
            request_capability = str(extended["request_capability"])
            quota_status = str(extended.get("quota_status") or "UNKNOWN")
            quota_quality = str(extended.get("quota_quality") or "UNKNOWN")
            error_message = extended.get("error_message") or extended.get("human_boundary")
            retryable = bool(extended.get("retryable"))
            installed = bool(extended.get("credential_present"))
        elif (
            agent.provider in {"muse", "codebuddy"}
            and installed
            and provider_identity_state == "verified"
        ):
            extended = self._extended_probe(agent.provider, str(resolved_executable))
            authentication_state = str(extended["authentication_state"])
            health = str(extended["health"])
            auth_method = str(extended.get("auth_method") or "unknown")
            request_capability = str(extended["request_capability"])
            quota_status = str(extended.get("quota_status") or "UNKNOWN")
            quota_quality = str(extended.get("quota_quality") or "UNKNOWN")
            error_message = extended.get("error_message") or extended.get("human_boundary")
            retryable = bool(extended.get("retryable"))
            cli_version = extended.get("cli_version") if isinstance(extended.get("cli_version"), str) else None
        elif any(name in self.environ and bool(self.environ[name]) for name in sources):
            authentication_state = "configured"
        elif installed:
            authentication_state = "unverified"
        else:
            authentication_state = "unconfigured"

        if not installed and agent.provider != "doubao":
            setup_action = f"install or configure the {executable or agent.provider} runtime"
            availability = "unavailable"
            readiness = "UNAVAILABLE"
            health = "UNAVAILABLE"
            request_capability = "unavailable"
            availability_reason = "cli_not_installed"
            retryable = False
        elif agent.provider == "doubao" and health != "AVAILABLE":
            setup_action = (
                "use an existing Volcano Ark Coding Plan credential; "
                "FlowFoundry did not open billing or generate a key"
            )
            availability = "unavailable"
            readiness = health
            request_capability = "unavailable" if request_capability == "unknown" else request_capability
        elif agent.provider == "gemini" and health != "AVAILABLE":
            setup_action = self._gemini_setup_action(health)
            availability = "unavailable"
            readiness = health
        elif (
            authentication_state in {"verified", "not_required"}
            and provider_identity_state in {"verified", "not_required"}
        ):
            setup_action = None
            availability = "available"
            readiness = "READY"
            if health == "UNKNOWN":
                health = "AVAILABLE"
            if request_capability == "unknown":
                request_capability = "available"
            if retryable is None:
                retryable = True
        else:
            setup_action = (
                "run `codex login` to authenticate"
                if agent.provider == "codex"
                and authentication_state == "not_authenticated"
                else (
                    "run `claude auth login` to authenticate"
                    if agent.provider == "claude"
                    and authentication_state == "not_authenticated"
                    else (
                        "authenticate the DeepSeek-compatible profile"
                        if agent.provider == "deepseek"
                        and authentication_state == "not_authenticated"
                        else (
                            "set XAI_API_KEY in the operator environment"
                            if agent.provider == "grok"
                            and authentication_state == "not_authenticated"
                            else (
                                f"grant this xAI key access to {agent.model}"
                                if agent.provider == "grok"
                                and authentication_state == "model_unavailable"
                                else (
                                "run `flowfoundry team providers --verify-remote` "
                                "to verify xAI authentication"
                                if agent.provider == "grok"
                                and authentication_state == "configured"
                                else f"verify {agent.provider} CLI authentication when first needed"
                                )
                            )
                        )
                    )
                )
            )
            availability = "available_unverified"
            readiness = "AVAILABLE_UNVERIFIED"
            if health == "UNKNOWN" and authentication_state == "not_authenticated":
                health = "AUTH_REQUIRED"
                availability_reason = "authentication_required"
                retryable = False
        return ProviderStatus(
            agent_id=agent.id,
            provider=agent.provider,
            model=agent.model,
            executable=executable,
            installed=installed,
            availability=availability,
            readiness=readiness,
            authentication_state=authentication_state,
            runtime_profile=agent.runtime_profile,
            provider_identity_state=provider_identity_state,
            credential_sources=sources,
            setup_action=setup_action,
            health=health,
            auth_method=auth_method,
            request_capability=request_capability,
            availability_reason=availability_reason,
            error_message=error_message,
            quota_status=quota_status,
            quota_quality=quota_quality,
            retryable=retryable,
            checked_at=checked_at,
            executable_path=str(resolved_executable) if resolved_executable else None,
            cli_version=cli_version,
        )

    @staticmethod
    def _gemini_setup_action(health: str) -> str:
        if health == "UNSUPPORTED_ACCOUNT_TIER":
            return (
                "Gemini CLI personal OAuth execution is unsupported; choose another "
                "connected provider, or explicitly choose a future API key, Vertex, "
                "enterprise, or Antigravity integration route"
            )
        if health == "AUTH_REQUIRED":
            return "run the official Gemini CLI and complete Google sign-in"
        if health in {"QUOTA_EXHAUSTED", "RATE_LIMITED"}:
            return "wait for the provider limit to reset or choose another connected provider"
        if health == "NETWORK_ERROR":
            return "restore network access and retry the Gemini capability check"
        return "verify Gemini CLI account capability before execution"

    def _extended_probe(self, provider: str, executable: str | None) -> dict[str, object]:
        """Reuse the provider adapter probe. No inference call and no secret copy."""

        def runner(
            command: tuple[str, ...],
            timeout_seconds: float,
            environment: Mapping[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout_seconds
            completed = self._bounded_auth_status(command, environment=environment)
            if completed is None:
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="")
            return completed

        moment = datetime.now(timezone.utc)
        home = Path.home()
        if provider == "muse":
            from ..executors.muse import inspect_muse

            return inspect_muse(
                which=lambda name: executable if name == "muse" else None,
                runner=runner,
                environ=self.environ,
                home=home,
                now=moment,
            )
        if provider == "codebuddy":
            from ..executors.codebuddy import inspect_codebuddy

            return inspect_codebuddy(
                which=lambda name: executable if name == "codebuddy" else None,
                runner=runner,
                environ=self.environ,
                home=home,
                now=moment,
            )
        from ..executors.doubao import inspect_doubao

        return inspect_doubao(environ=self.environ, home=home, now=moment)

    @staticmethod
    def _provider_identity_state(agent: AgentSpec) -> str:
        """Verify that an agent is bound to the declared provider profile."""

        if agent.local:
            return "not_required"
        if agent.provider == "codex":
            return (
                "verified"
                if agent.runtime_profile == "codex_native"
                else "unverified"
            )
        if agent.provider == "grok":
            return "verified" if agent.runtime_profile == "xai_responses" else "unverified"
        if agent.provider == "gemini":
            return "verified" if agent.runtime_profile == "gemini_cli" else "unverified"
        if agent.provider == "muse":
            return "verified" if agent.runtime_profile == "muse_cli" else "unverified"
        if agent.provider == "codebuddy":
            return "verified" if agent.runtime_profile == "codebuddy_cli" else "unverified"
        if agent.provider == "doubao":
            return "verified" if agent.runtime_profile == "ark_coding_plan" else "unverified"
        if agent.provider in {"claude", "deepseek"}:
            return (
                "verified"
                if agent.runtime_profile is not None
                and claude_profile_provider(agent.runtime_profile) == agent.provider
                else "unverified"
            )
        return "unverified"

    def _gemini_auth_method(self) -> str:
        """Read only Gemini's selected auth category, never credential material."""

        try:
            settings = json.loads(self.gemini_settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return "unknown"
        if not isinstance(settings, dict):
            return "unknown"
        security = settings.get("security")
        auth = security.get("auth") if isinstance(security, dict) else None
        selected = auth.get("selectedType") if isinstance(auth, dict) else None
        return {
            "oauth-personal": "personal_oauth",
            "gemini-api-key": "api_key",
            "vertex-ai": "vertex",
        }.get(str(selected), "unknown")

    def _gemini_runtime_state(self, executable: str) -> dict[str, object]:
        """Classify a fixed, non-inference Gemini CLI capability probe.

        ``--list-sessions`` initializes the configured auth backend without
        sending a model prompt.  Gemini CLI 0.62 currently returns exit zero
        even when the personal tier is rejected, so classification deliberately
        uses bounded observable output rather than the return code alone.
        """

        auth_method = self._gemini_auth_method()
        completed = self._bounded_auth_status(
            (executable, "--list-sessions"), environment=None
        )
        if completed is None:
            return {
                "authentication_state": "unverified",
                "auth_method": auth_method,
                "health": "UNKNOWN",
                "request_capability": "unknown",
                "availability_reason": "capability_probe_unavailable",
                "retryable": True,
            }
        output = " ".join(
            f"{completed.stdout or ''}\n{completed.stderr or ''}".split()
        )
        folded = output.casefold()
        unsupported = (
            "ineligibletiererror" in folded
            or "unsupported_client" in folded
            or "no longer supported for gemini code assist for individuals" in folded
        )
        if unsupported:
            return {
                "authentication_state": "verified",
                "auth_method": auth_method,
                "health": "UNSUPPORTED_ACCOUNT_TIER",
                "request_capability": "unavailable",
                "availability_reason": "unsupported_account_tier",
                "error_message": (
                    "Gemini CLI rejected personal OAuth: UNSUPPORTED_CLIENT "
                    "(Gemini Code Assist for individuals)."
                ),
                "retryable": False,
            }
        if any(
            marker in folded
            for marker in (
                "no authentication method selected",
                "please set an auth method",
                "login required",
                "not authenticated",
            )
        ):
            return {
                "authentication_state": "not_authenticated",
                "auth_method": auth_method,
                "health": "AUTH_REQUIRED",
                "request_capability": "unavailable",
                "availability_reason": "authentication_required",
                "retryable": False,
            }
        if "quota" in folded and any(
            marker in folded for marker in ("exhausted", "exceeded", "resource_exhausted")
        ):
            return {
                "authentication_state": "verified",
                "auth_method": auth_method,
                "health": "QUOTA_EXHAUSTED",
                "request_capability": "unavailable",
                "availability_reason": "quota_exhausted",
                "retryable": True,
            }
        if "rate limit" in folded or "rate_limit" in folded:
            return {
                "authentication_state": "verified",
                "auth_method": auth_method,
                "health": "RATE_LIMITED",
                "request_capability": "unavailable",
                "availability_reason": "rate_limited",
                "retryable": True,
            }
        if any(
            marker in folded
            for marker in (
                "enotfound",
                "econnrefused",
                "network error",
                "network socket",
                "failed to fetch",
                "etimedout",
                "eai_again",
            )
        ):
            return {
                "authentication_state": "unverified",
                "auth_method": auth_method,
                "health": "NETWORK_ERROR",
                "request_capability": "unknown",
                "availability_reason": "network_error",
                "retryable": True,
            }
        if "error authenticating:" in folded:
            return {
                "authentication_state": "unverified",
                "auth_method": auth_method,
                "health": "PROVIDER_ERROR",
                "request_capability": "unknown",
                "availability_reason": "provider_error",
                "retryable": True,
            }
        if completed.returncode == 0:
            return {
                "authentication_state": (
                    "verified" if auth_method != "unknown" else "unverified"
                ),
                "auth_method": auth_method,
                "health": "AVAILABLE",
                "request_capability": "available",
                "availability_reason": None,
                "retryable": True,
            }
        return {
            "authentication_state": (
                "verified" if auth_method != "unknown" else "unverified"
            ),
            "auth_method": auth_method,
            "health": "PROVIDER_ERROR",
            "request_capability": "unknown",
            "availability_reason": "provider_error",
            "retryable": True,
        }

    def _grok_authentication_state(self, model: str) -> str:
        """Classify xAI API-key readiness; network verification is explicit."""

        api_key = self.environ.get("XAI_API_KEY")
        if not api_key:
            return "not_authenticated"
        if not self.verify_remote:
            return "configured"
        return self.xai_auth_probe(api_key, model, self.auth_timeout_seconds)

    def _codex_authentication_state(self, executable: str) -> str:
        """Classify only the documented, non-inference Codex login status."""

        completed = self._bounded_auth_status(
            (executable, "login", "status"), environment=None
        )
        if completed is None:
            return "unverified"

        output = " ".join(
            f"{completed.stdout or ''}\n{completed.stderr or ''}".casefold().split()
        )
        not_authenticated = (
            "not logged in",
            "not authenticated",
            "unauthenticated",
            "login required",
        )
        if any(pattern in output for pattern in not_authenticated):
            return "not_authenticated"
        if completed.returncode == 0 and any(
            pattern in output for pattern in ("logged in", "authenticated")
        ):
            return "verified"
        return "unverified"

    def _claude_profile_authentication_state(
        self,
        executable: str,
        runtime_profile: str | None,
    ) -> str:
        """Probe Claude-compatible auth in the real provider profile context."""

        if runtime_profile is None:
            return "unverified"
        environment = dict(self.environ)
        try:
            prepare_claude_profile_environment(runtime_profile, environment)
        except ValueError:
            return "unverified"

        completed = self._bounded_auth_status(
            (executable, "auth", "status", "--json"),
            environment=environment,
        )
        if completed is None:
            return "unverified"
        try:
            status = json.loads(completed.stdout or "")
        except (json.JSONDecodeError, TypeError):
            return "unverified"
        if not isinstance(status, dict):
            return "unverified"
        logged_in = status.get("loggedIn")
        if type(logged_in) is not bool:
            return "unverified"
        if not logged_in:
            return "not_authenticated"
        return "verified" if completed.returncode == 0 else "unverified"

    def _bounded_auth_status(
        self,
        command: tuple[str, ...],
        *,
        environment: Mapping[str, str] | None,
    ) -> subprocess.CompletedProcess[str] | None:
        """Run one internal fixed-argv status probe and reject oversized output."""

        try:
            completed = self.command_runner(
                command,
                self.auth_timeout_seconds,
                environment,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if len(stdout) + len(stderr) > _AUTH_OUTPUT_LIMIT:
            return None
        return completed
