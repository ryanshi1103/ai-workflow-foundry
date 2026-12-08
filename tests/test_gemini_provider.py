from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from flowfoundry.control_center.collectors.gemini import collect_gemini
from flowfoundry.control_center.model import FailureState, Quality
from flowfoundry.executors.gemini import (
    GeminiExecutor,
    parse_gemini_stream,
    request_gemini_specialist,
)
from flowfoundry.goal_runner import run_goal
from flowfoundry.orchestration.discovery import ProviderDiscovery, ProviderStatus
from flowfoundry.orchestration.models import TaskSpec
from flowfoundry.orchestration.registry import default_registry
from flowfoundry.workspace.cli import launcher, tui
from flowfoundry.workspace.providers import (
    GEMINI_PERMISSION_LEVELS,
    gemini_authority_policy,
)


UNSUPPORTED = (
    "Error authenticating: IneligibleTierError: This client is no longer supported "
    "for Gemini Code Assist for individuals. "
    'reasonCode: "UNSUPPORTED_CLIENT", tier: "free-tier"'
)


def gemini_status(**overrides: object) -> ProviderStatus:
    values: dict[str, object] = {
        "agent_id": "gemini-worker",
        "provider": "gemini",
        "model": "configured-by-gemini-cli",
        "executable": "gemini",
        "installed": True,
        "availability": "unavailable",
        "readiness": "UNSUPPORTED_ACCOUNT_TIER",
        "authentication_state": "verified",
        "runtime_profile": "gemini_cli",
        "provider_identity_state": "verified",
        "credential_sources": ("GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"),
        "setup_action": "choose another provider",
        "health": "UNSUPPORTED_ACCOUNT_TIER",
        "auth_method": "personal_oauth",
        "request_capability": "unavailable",
        "availability_reason": "unsupported_account_tier",
        "error_message": (
            "Gemini CLI rejected personal OAuth: UNSUPPORTED_CLIENT "
            "(Gemini Code Assist for individuals)."
        ),
        "quota_status": "UNKNOWN",
        "quota_quality": "UNKNOWN",
        "retryable": False,
        "checked_at": "2026-09-30T00:00:00+00:00",
        "executable_path": "/opt/google/bin/gemini",
        "cli_version": "0.62.0",
    }
    values.update(overrides)
    return ProviderStatus(**values)  # type: ignore[arg-type]


class FakeTerm:
    def __init__(self, keys: tuple[str, ...] = ()) -> None:
        self.keys = iter(keys)
        self.frames: list[str] = []
        self.entered = 0
        self.exited = 0

    def enter(self) -> None:
        self.entered += 1

    def exit(self) -> None:
        self.exited += 1

    def redraw(self, frame: str) -> None:
        self.frames.append(frame)

    def read_key(self) -> str:
        return next(self.keys)


class GeminiProviderTests(unittest.TestCase):
    def discovery(
        self,
        root: Path,
        *,
        installed: bool = True,
        output: str = UNSUPPORTED,
        secret: str | None = None,
    ) -> ProviderDiscovery:
        settings = root / "settings.json"
        settings.write_text(
            json.dumps({"security": {"auth": {"selectedType": "oauth-personal"}}}),
            encoding="utf-8",
        )

        def runner(
            command: tuple[str, ...],
            timeout: float,
            environment: dict[str, str] | None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout, environment
            if command[-1] == "--version":
                return subprocess.CompletedProcess(command, 0, "0.62.0\n", "")
            return subprocess.CompletedProcess(command, 0, "", output)

        return ProviderDiscovery(
            default_registry().select(("gemini-worker",)),
            executable_lookup=(lambda _: "/opt/google/bin/gemini" if installed else None),
            environ={"GEMINI_API_KEY": secret} if secret else {},
            command_runner=runner,
            gemini_settings_path=settings,
        )

    def test_cli_not_installed_is_not_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            status = self.discovery(Path(directory), installed=False).inspect()[0]
        self.assertFalse(status.installed)
        self.assertEqual(status.health, "UNAVAILABLE")
        self.assertEqual(status.request_capability, "unavailable")

    def test_installed_oauth_unsupported_tier_is_classified_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            status = self.discovery(Path(directory)).inspect()[0]
        self.assertTrue(status.installed)
        self.assertEqual(status.executable_path, "/opt/google/bin/gemini")
        self.assertEqual(status.cli_version, "0.62.0")
        self.assertEqual(status.authentication_state, "verified")
        self.assertEqual(status.auth_method, "personal_oauth")
        self.assertEqual(status.health, "UNSUPPORTED_ACCOUNT_TIER")
        self.assertNotEqual(status.health, "AUTH_REQUIRED")
        self.assertNotEqual(status.health, "QUOTA_EXHAUSTED")
        self.assertFalse(status.retryable)

    def test_unsupported_tier_cannot_be_selected_as_worker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            registry = self.discovery(Path(directory)).registry()
        task = TaskSpec(
            id="implementation",
            title="Implement",
            role="builder",
            required_capabilities=("gemini_execution",),
        )
        self.assertFalse(registry.get("gemini-worker").availability)
        with self.assertRaises(LookupError):
            registry.match(task)

    def test_exit_zero_network_error_is_not_treated_as_available(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            status = self.discovery(
                Path(directory),
                output=(
                    "Error authenticating: request failed, reason: Client network "
                    "socket disconnected before secure TLS connection was established"
                ),
            ).inspect()[0]
        self.assertEqual(status.health, "NETWORK_ERROR")
        self.assertEqual(status.readiness, "NETWORK_ERROR")
        self.assertNotEqual(status.request_capability, "available")
        self.assertTrue(status.retryable)

    def test_specialist_fails_once_without_transferring_ownership(self) -> None:
        with patch(
            "flowfoundry.executors.gemini.gemini_provider_status",
            return_value=gemini_status(),
        ) as probe:
            result = request_gemini_specialist(
                subproblem="review parser",
                relevant_context="one bounded file",
                root=Path("."),
                founder_ceiling=4,
                responsible_worker="codex",
            )
        self.assertEqual(probe.call_count, 1)
        self.assertEqual(result["status"], "provider_unavailable")
        self.assertEqual(result["retry_count"], 0)
        self.assertEqual(result["responsible_worker"], "codex")
        self.assertFalse(result["ownership_transferred"])
        self.assertEqual(result["effective_permission"], 1)

    def test_no_secret_api_key_fallback_or_persistence(self) -> None:
        marker = "gemini-secret-must-not-persist"
        with tempfile.TemporaryDirectory() as directory:
            status = self.discovery(Path(directory), secret=marker).inspect()[0]
        serialized = json.dumps(status.to_dict())
        self.assertNotIn(marker, serialized)
        self.assertEqual(status.auth_method, "personal_oauth")
        self.assertEqual(status.health, "UNSUPPORTED_ACCOUNT_TIER")

    def test_quota_unknown_remains_unknown_in_control_center(self) -> None:
        observation = collect_gemini(
            now=datetime(2026, 9, 30, tzinfo=timezone.utc),
            home=Path("."),
            status=gemini_status(),
        )
        self.assertEqual(observation.quality, Quality.UNKNOWN.value)
        self.assertEqual(observation.failure_state, FailureState.UNSUPPORTED_ACCOUNT_TIER.value)
        self.assertEqual(observation.payload["quota"], "UNKNOWN")
        self.assertIsNone(observation.payload["windows"][0]["remaining_percent"])

    def test_permission_mapping_is_bounded_and_unverified(self) -> None:
        self.assertEqual(GEMINI_PERMISSION_LEVELS[1]["approval_mode"], "plan")
        self.assertEqual(GEMINI_PERMISSION_LEVELS[4]["approval_mode"], "yolo")
        self.assertTrue(
            all(
                item["runtime_verification"] == "UNVERIFIED_RUNTIME"
                for item in GEMINI_PERMISSION_LEVELS.values()
            )
        )
        with patch(
            "flowfoundry.executors.gemini.gemini_provider_status",
            return_value=gemini_status(),
        ):
            specialist = request_gemini_specialist(
                subproblem="inspect",
                relevant_context="bounded",
                root=Path("."),
                founder_ceiling=1,
                responsible_worker="codex",
            )
        self.assertLessEqual(specialist["effective_permission"], 1)
        policy = gemini_authority_policy().read_text(encoding="utf-8")
        self.assertIn("git push", policy)
        self.assertIn("gcloud services enable", policy)
        self.assertIn('"sudo "', policy)
        self.assertIn("core/workspace-manager/scripts/deploy.sh", policy)
        self.assertIn('mcpName = "*"', policy)

    def test_direct_provider_exec_uses_exact_cwd_and_official_argv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (
                patch.object(launcher, "_find_executable", return_value="/opt/google/bin/gemini"),
                patch.object(launcher.os, "chdir") as chdir,
                patch.object(launcher.os, "execv") as execv,
            ):
                self.assertEqual(launcher._launch_gemini(root, 3), 0)
        chdir.assert_called_once_with(root)
        argv = execv.call_args.args[1]
        self.assertEqual(execv.call_args.args[0], "/opt/google/bin/gemini")
        self.assertEqual(argv[0], "/opt/google/bin/gemini")
        self.assertIn("--approval-mode", argv)
        self.assertIn("default", argv)
        self.assertIn("--admin-policy", argv)

    def test_tui_restores_terminal_and_shows_boundary(self) -> None:
        project = Path("/project")
        term = FakeTerm(("q",))
        config = {
            "provider": tui.PROVIDER_GEMINI,
            "permission_level": 1,
            "is_full": False,
        }
        with (
            patch.object(tui, "RawTerm", return_value=term),
            patch.object(tui.launcher, "_fast_determine_project", return_value=project),
            patch.object(tui.launcher, "add_to_recent"),
            patch.object(tui.launcher, "has_git", return_value=True),
            patch.object(tui, "detail_screen", return_value=config),
            patch.object(tui.launcher, "_gemini_preflight", return_value=False),
            patch.object(tui.launcher, "_launch_gemini") as launch,
        ):
            self.assertEqual(tui.tui_main(), 0)
        self.assertGreaterEqual(term.exited, 1)
        self.assertGreaterEqual(term.entered, 2)
        self.assertIn("execution unavailable", term.frames[-1])
        launch.assert_not_called()

    def test_stream_json_parser_and_malformed_event(self) -> None:
        stream = "\n".join(
            (
                '{"type":"init","session_id":"s-1","model":"gemini-x"}',
                '{"type":"message","role":"assistant","content":"done"}',
                '{"type":"tool_use","tool_name":"run_shell_command","tool_id":"t-1",'
                '"parameters":{"command":"git status","content":"do-not-persist"}}',
                '{"type":"tool_result","tool_id":"t-1","status":"success",'
                '"output":"clean"}',
                "not-json",
                '{"type":"result","status":"success","stats":{"input_tokens":2}}',
            )
        )
        events, parsed = parse_gemini_stream(stream, cwd=Path("/project"))
        self.assertEqual(len(events), 5)
        self.assertEqual(parsed["session_id"], "s-1")
        self.assertEqual(parsed["final_message"], "done")
        self.assertEqual(parsed["commands"][0]["command"], "git status")
        self.assertIsNone(parsed["commands"][0]["exit_code"])
        self.assertEqual(parsed["malformed_events"], 1)
        self.assertNotIn("do-not-persist", json.dumps(parsed["tool_events"]))

    def test_resume_reuses_persisted_nonretryable_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runs = root / ".flowfoundry" / "do"
            previous = runs / "goal-old"
            previous.mkdir(parents=True)
            (previous / "result.json").write_text(
                json.dumps(
                    {
                        "project_root": str(root),
                        "executor": "gemini",
                        "provider_session_id": None,
                        "provider_health": gemini_status().to_dict(),
                        "selection": {"task_kind": "implementation"},
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(GeminiExecutor, "execute") as execute:
                code, result = run_goal(
                    "continue the bounded task",
                    root=root,
                    runs_root=runs,
                    resume="goal-old",
                    responsible_worker="gemini",
                )
        execute.assert_not_called()
        self.assertEqual(code, 2)
        self.assertEqual(result["execution_status"], "blocked_external")
        self.assertEqual(result["resume_of"], "goal-old")
        self.assertEqual(result["provider_health"]["retryable"], False)

    def test_existing_provider_order_remains_unchanged(self) -> None:
        self.assertEqual(
            tui._PROVIDER_ORDER[:-1],
            [
                tui.PROVIDER_CLAUDE,
                tui.PROVIDER_DEEPSEEK,
                tui.PROVIDER_CODEX,
                tui.PROVIDER_GROK,
            ],
        )
        self.assertEqual(tui._PROVIDER_ORDER[-1], tui.PROVIDER_GEMINI)


if __name__ == "__main__":
    unittest.main()
