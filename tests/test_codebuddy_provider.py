from __future__ import annotations

import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path

from flowfoundry.control_center.collectors.codebuddy import collect_codebuddy
from flowfoundry.executors.codebuddy import (
    execute_codebuddy,
    inspect_codebuddy,
    parse_codebuddy_stream,
    request_codebuddy_specialist,
)

NOW = datetime(2026, 10, 2, tzinfo=timezone.utc)


def completed(command: tuple[str, ...], code: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(command, code, stdout=stdout, stderr=stderr)


class CodeBuddyProviderTests(unittest.TestCase):
    def test_missing_cli_is_unavailable_and_still_collected(self) -> None:
        probe = inspect_codebuddy(which=lambda _name: None, now=NOW, home=Path("/tmp"))
        card = collect_codebuddy(now=NOW, home=Path("/tmp"), status=probe)
        self.assertEqual(probe["health"], "UNAVAILABLE")
        self.assertEqual(card.payload["display_name"], "Tencent WorkBuddy / CodeBuddy")
        self.assertIsNone(card.payload["windows"][0]["remaining_percent"])
        self.assertEqual(card.payload["quota"], "UNKNOWN")

    def test_unauthenticated_waits_for_human_and_quota_stays_unknown(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            return completed(command, 0, stdout="2.161.1\n")

        probe = inspect_codebuddy(
            which=lambda _name: "/tmp/codebuddy",
            runner=runner,
            environ={},
            home=Path("/tmp/codebuddy-empty"),
            now=NOW,
        )
        self.assertEqual(probe["health"], "WAITING_HUMAN_AUTH")
        self.assertEqual(probe["human_boundary"], "OTHER")
        self.assertIsNone(probe["remaining_percent"])
        self.assertNotEqual(probe["remaining_percent"], 0)

    def test_json_execute_resume_and_fallback_argv(self) -> None:
        seen: list[tuple[str, ...]] = []

        def runner(command, timeout, environment=None):
            del timeout, environment
            seen.append(tuple(command))
            return completed(
                command,
                0,
                stdout='{"response":"reviewed","metadata":{"session_id":"cb-session-1"},"usage":{"output_tokens":4}}',
            )

        result = execute_codebuddy(
            "review",
            which=lambda _name: "/tmp/codebuddy",
            runner=runner,
            resume_session="cb-session-1",
            fallback_model="fallback-model",
            output_format="json",
            permission_ceiling=1,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["session_id"], "cb-session-1")
        self.assertIn("--output-format", seen[0])
        self.assertIn("json", seen[0])
        self.assertIn("--resume", seen[0])
        self.assertIn("--fallback-model", seen[0])
        self.assertNotIn("--dangerously-skip-permissions", seen[0])
        self.assertFalse(result["ownership_transferred"])

    def test_stream_json_parser_and_secret_redaction(self) -> None:
        events, summary = parse_codebuddy_stream(
            '\n'.join(
                [
                    '{"type":"delta","delta":"hello "}',
                    '{"type":"result","response":"sk-secret-token-value","session_id":"cb-2"}',
                ]
            )
        )
        self.assertEqual(len(events), 2)
        self.assertEqual(summary["session_id"], "cb-2")
        self.assertNotIn("sk-secret-token-value", summary["final_message"])
        self.assertIn("[redacted]", summary["final_message"])

    def test_tools_flag_requires_ceiling(self) -> None:
        seen: list[tuple[str, ...]] = []

        def runner(command, timeout, environment=None):
            del timeout, environment
            seen.append(tuple(command))
            return completed(command, 0, stdout='{"response":"edited"}')

        execute_codebuddy(
            "edit",
            which=lambda _name: "/tmp/codebuddy",
            runner=runner,
            allow_tools=True,
            permission_ceiling=3,
            output_format="stream-json",
        )
        self.assertIn("--dangerously-skip-permissions", seen[0])
        self.assertIn("stream-json", seen[0])

    def test_specialist_keeps_the_responsible_worker(self) -> None:
        def runner(command, timeout, environment=None):
            del timeout, environment
            return completed(command, 0, stdout='{"response":"notes"}')

        result = request_codebuddy_specialist(
            "notes",
            responsible_worker="grok",
            which=lambda _name: "/tmp/codebuddy",
            runner=runner,
        )
        self.assertEqual(result["responsible_worker"], "grok")
        self.assertFalse(result["ownership_transferred"])
