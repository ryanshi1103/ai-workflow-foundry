from __future__ import annotations

import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from flowfoundry.control_center.collectors.muse import collect_muse
from flowfoundry.executors.muse import execute_muse, inspect_muse, request_muse_specialist

NOW = datetime(2026, 10, 2, tzinfo=timezone.utc)


def completed(command: tuple[str, ...], code: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(command, code, stdout=stdout, stderr=stderr)


class MuseProviderTests(unittest.TestCase):
    def test_missing_cli_stays_visible_as_unavailable(self) -> None:
        probe = inspect_muse(which=lambda _name: None, now=NOW, home=Path("/tmp"))
        self.assertFalse(probe["installed"])
        self.assertEqual(probe["health"], "UNAVAILABLE")
        self.assertIsNone(probe["remaining_percent"])
        self.assertEqual(probe["quota_quality"], "UNKNOWN")
        card = collect_muse(now=NOW, home=Path("/tmp"), status=probe)
        self.assertEqual(card.provider, "muse")
        self.assertEqual(card.payload["display_name"], "Muse Code")
        self.assertIsNone(card.payload["windows"][0]["remaining_percent"])

    def test_installed_without_session_waits_for_human_auth(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            return completed(command, 0, stdout="muse 1.2.0\n")

        probe = inspect_muse(
            which=lambda _name: "/tmp/muse",
            runner=runner,
            environ={},
            home=Path("/tmp/muse-empty-home"),
            now=NOW,
        )
        self.assertEqual(probe["health"], "WAITING_HUMAN_AUTH")
        self.assertEqual(probe["human_boundary"], "OTHER")
        self.assertEqual(probe["cli_version"], "muse 1.2.0")

    def test_region_block_stays_visible_and_is_not_retried(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            observed = home / ".config" / "muse"
            observed.mkdir(parents=True)
            (observed / "flowfoundry-observation.json").write_text(
                '{"reason":"REGION_NOT_SUPPORTED"}',
                encoding="utf-8",
            )

            def runner(command, timeout, environment=None):
                del timeout, environment
                return completed(command, 0, stdout="Muse Code 1.4.2\n")

            probe = inspect_muse(
                which=lambda _name: "/tmp/muse",
                runner=runner,
                environ={},
                home=home,
                now=NOW,
            )
        self.assertEqual(probe["health"], "BLOCKED_EXTERNAL")
        self.assertEqual(probe["reason"], "REGION_NOT_SUPPORTED")
        self.assertEqual(probe["request_capability"], "unavailable")
        self.assertEqual(probe["quota_quality"], "UNKNOWN")
        self.assertIsNone(probe["remaining_percent"])
        self.assertFalse(probe["retryable"])
        self.assertIsNone(probe["remaining_percent"])
        self.assertNotEqual(probe["remaining_percent"], 0)

    def test_plan_marker_is_plan_required(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            return completed(command, 1, stderr="subscription required for Muse Code")

        probe = inspect_muse(
            which=lambda _name: "/tmp/muse",
            runner=runner,
            environ={},
            home=Path("/tmp/muse-empty-home"),
            now=NOW,
        )
        self.assertEqual(probe["health"], "PLAN_REQUIRED")
        self.assertEqual(probe["request_capability"], "unavailable")

    def test_headless_execution_parses_session_without_inventing_resume(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            self.assertEqual(command[1], "exec")
            return completed(
                command,
                0,
                stdout='{"response":"ok","session_id":"muse-session-9","usage":{"output_tokens":3}}',
            )

        result = execute_muse("say hi", which=lambda _name: "/tmp/muse", runner=runner)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_response"], "ok")
        self.assertEqual(result["session_id"], "muse-session-9")
        self.assertFalse(result["ownership_transferred"])
        self.assertIn("--json", result["command"])
        self.assertNotIn("--session-id", result["command"])
        blocked = execute_muse(
            "resume",
            which=lambda _name: "/tmp/muse",
            runner=runner,
            resume_session="muse-session-9",
            help_text="no-session",
        )
        self.assertEqual(blocked["status"], "unsupported")
        self.assertNotIn("--session-id", blocked["command"])

    def test_resume_uses_only_a_confirmed_flag(self) -> None:
        seen: list[tuple[str, ...]] = []

        def runner(command, timeout, environment=None):
            del timeout, environment
            seen.append(tuple(command))
            return completed(command, 0, stdout='{"response":"continued","session_id":"muse-session-9"}')

        result = execute_muse(
            "continue",
            which=lambda _name: "/tmp/muse",
            runner=runner,
            resume_session="muse-session-9",
            help_text="muse resume <id>",
        )
        self.assertEqual(result["status"], "completed")
        self.assertIn("--session-id", seen[0])
        self.assertIn("muse-session-9", seen[0])
        self.assertNotIn("--resume", seen[0])

    def test_specialist_does_not_take_ownership(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            return completed(command, 0, stdout="done")

        result = request_muse_specialist(
            "bounded",
            responsible_worker="codex",
            which=lambda _name: "/tmp/muse",
            runner=runner,
        )
        self.assertEqual(result["role"], "specialist")
        self.assertEqual(result["responsible_worker"], "codex")
        self.assertFalse(result["ownership_transferred"])
