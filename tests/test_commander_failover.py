from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from flowfoundry.orchestration.commander import (
    HandoffRejected,
    ProviderStateStale,
    acknowledge,
    fallback_worker,
    load_team_state,
    needs_refresh,
    overlapping_files,
    select_commander,
    transfer_commander,
    transfer_reason,
)
from flowfoundry.providers.runtime import ProviderRuntimeState, QuotaWindow

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)
OBSERVED = NOW.isoformat()


def window(remaining: float | None, quality: str, window_id: str = "5h") -> QuotaWindow:
    return QuotaWindow(
        id=window_id,
        remaining_percent=remaining,
        resets_at=(NOW + timedelta(hours=2)).isoformat(),
        quality=quality,
        observed_at=OBSERVED,
    )


def provider(
    name: str,
    *,
    health: str = "AVAILABLE",
    remaining: float | None = None,
    quality: str = "UNKNOWN",
    capability: str = "available",
    cost_mode: str = "INCLUDED",
    coding_ability: int = 4,
    authenticated: bool = True,
    installed: bool = True,
    session_id: str | None = None,
    capabilities: tuple[str, ...] = ("implementation",),
    observed_at: str = OBSERVED,
    stale: bool = False,
) -> ProviderRuntimeState:
    return ProviderRuntimeState(
        provider=name,
        display_name=name,
        account_label="primary",
        installed=installed,
        authenticated=authenticated,
        authentication_state="verified" if authenticated else "not_authenticated",
        request_capability=capability,
        health=health,
        windows=(window(remaining, quality),),
        quota_quality=quality,
        observed_at=observed_at,
        stale=stale,
        cost_mode=cost_mode,
        capabilities=capabilities,
        session_id=session_id,
        coding_ability=coding_ability,
    )


def context(**overrides: object) -> dict:
    payload = {
        "goal": "Add provider failover",
        "current_phase": "integration",
        "completed": ["muse adapter"],
        "next_action": "continue the specialist merge",
        "repo_state": {
            "branch": "feat/value-first-reboot",
            "head": "7f8e994",
            "dirty_files": ["src/flowfoundry/executors/muse.py"],
            "relevant_commits": ["7f8e994"],
        },
        "active_files": ["src/flowfoundry/executors/muse.py"],
        "test_state": {"PASS": ["test_muse"], "FAIL": [], "NOT_RUN": ["acceptance"]},
        "decisions": ["reuse the existing provider probe"],
        "do_not_reopen": ["do not build a second orchestrator"],
        "blockers": [],
        "specialists": [
            {
                "provider": "deepseek",
                "task": "Doubao integration",
                "state": "running",
                "latest_result": "route identified",
                "files": ["src/flowfoundry/executors/doubao.py"],
                "session": None,
            }
        ],
        "evidence": {"paths": [".ai/LATEST.md"], "results": ["probe"], "acceptance_state": "PENDING"},
        "permission_ceiling": 2,
        "external_boundaries": ["billing", "2FA"],
        "now": NOW,
    }
    payload.update(overrides)
    return payload


class FailoverPolicyTests(unittest.TestCase):
    def test_exact_quota_exhaustion_transfers(self) -> None:
        codex = provider("codex", health="QUOTA_EXHAUSTED", remaining=0, quality="EXACT_OFFICIAL")
        grok = provider("grok", quality="UNKNOWN")
        reason = transfer_reason(codex)
        self.assertEqual(reason, "QUOTA_EXHAUSTED")
        result = transfer_commander(outgoing=codex, candidates=[codex, grok], **context())
        self.assertTrue(result.ownership_transferred)
        assert result.envelope is not None
        self.assertEqual(result.envelope["transfer"]["to"], "grok")
        self.assertEqual(result.envelope["transfer"]["from"], "codex")

    def test_low_exact_quota_is_proactive_and_estimated_is_not(self) -> None:
        low = provider("codex", remaining=3, quality="EXACT_OFFICIAL")
        estimated = provider("codex", remaining=3, quality="ESTIMATED")
        healthy = provider("codex", remaining=34, quality="EXACT_OFFICIAL")
        self.assertEqual(transfer_reason(low), "LOW_ACTIVE_WINDOW_QUOTA")
        self.assertIsNone(transfer_reason(estimated))
        self.assertIsNone(transfer_reason(healthy))

    def test_unknown_quota_is_not_zero_and_does_not_transfer(self) -> None:
        unknown = provider("codex", remaining=None, quality="UNKNOWN")
        self.assertIsNone(unknown.windows[0].remaining_percent)
        self.assertIsNone(transfer_reason(unknown))
        self.assertNotEqual(unknown.windows[0].remaining_percent, 0)

    def test_rate_limit_transfers_even_when_quota_is_unknown(self) -> None:
        codex = provider("codex", health="RATE_LIMITED", quality="UNKNOWN")
        deepseek = provider("deepseek")
        result = transfer_commander(
            outgoing=codex, candidates=[deepseek], **context()
        )
        self.assertTrue(result.ownership_transferred)
        assert result.envelope is not None
        self.assertEqual(result.envelope["transfer"]["reason"], "RATE_LIMITED")
        self.assertEqual(result.envelope["transfer"]["to"], "deepseek")

    def test_unsupported_tier_cannot_become_commander(self) -> None:
        outgoing = provider("codex", health="QUOTA_EXHAUSTED", remaining=0, quality="EXACT_OFFICIAL")
        gemini = provider("gemini", health="UNSUPPORTED_ACCOUNT_TIER", capability="unavailable")
        result = transfer_commander(outgoing=outgoing, candidates=[gemini], **context())
        self.assertFalse(result.ownership_transferred)
        self.assertEqual(result.blocked, "NO_ELIGIBLE_COMMANDER")

    def test_cooldown_prevents_ping_pong_until_state_changes(self) -> None:
        codex = provider("codex", health="QUOTA_EXHAUSTED", remaining=0, quality="EXACT_OFFICIAL")
        grok = provider("grok", health="RATE_LIMITED")
        deepseek = provider("deepseek")
        first = transfer_commander(outgoing=codex, candidates=[grok, deepseek], **context())
        self.assertEqual(first.envelope["transfer"]["to"], "deepseek")
        from flowfoundry.orchestration.commander import record_cooldown, state_signature

        cooldowns = record_cooldown({}, codex, reason="QUOTA_EXHAUSTED", now=NOW)
        chosen, _why = select_commander(
            [codex, grok],
            now=NOW + timedelta(minutes=1),
            outgoing="deepseek",
            cooldowns=cooldowns,
        )
        self.assertEqual(chosen.provider if chosen else None, "grok" if grok.health == "AVAILABLE" else None)
        self.assertIsNone(
            select_commander(
                [codex],
                now=NOW + timedelta(minutes=1),
                outgoing="deepseek",
                cooldowns=cooldowns,
            )[0]
        )
        recovered = provider("codex", remaining=80, quality="EXACT_OFFICIAL")
        self.assertNotEqual(list(state_signature(codex)), list(state_signature(recovered)))
        chosen, _why = select_commander(
            [recovered],
            now=NOW + timedelta(minutes=1),
            outgoing="deepseek",
            cooldowns=cooldowns,
        )
        self.assertEqual(chosen.provider, "codex")

    def test_quality_beats_cheaper_metered_bias(self) -> None:
        strong = provider("grok", cost_mode="METERED", coding_ability=5)
        cheap = provider("deepseek", cost_mode="INCLUDED", coding_ability=3)
        chosen, _why = select_commander([strong, cheap], now=NOW, outgoing="codex")
        self.assertEqual(chosen.provider, "grok")
        equal_strong = provider("grok", cost_mode="METERED", coding_ability=4)
        equal_included = provider("deepseek", cost_mode="INCLUDED", coding_ability=4)
        chosen, _why = select_commander(
            [equal_strong, equal_included], now=NOW, outgoing="codex"
        )
        self.assertEqual(chosen.provider, "deepseek")

    def test_handoff_preserves_work_quota_specialists_and_ceiling(self) -> None:
        codex = provider(
            "codex",
            health="QUOTA_EXHAUSTED",
            remaining=4,
            quality="EXACT_OFFICIAL",
            session_id="codex-session-1",
        )
        grok = provider("grok", quality="UNKNOWN", session_id=None, coding_ability=5)
        deepseek = provider(
            "deepseek", remaining=70, quality="EXACT_LOCAL", coding_ability=3
        )
        result = transfer_commander(
            outgoing=codex,
            candidates=[grok, deepseek],
            **context(),
        )
        assert result.envelope is not None and result.acknowledgment is not None
        ack = result.acknowledgment
        self.assertEqual(ack["goal"], "Add provider failover")
        self.assertEqual(ack["head"], "7f8e994")
        self.assertEqual(ack["dirty_files"], ["src/flowfoundry/executors/muse.py"])
        self.assertEqual(ack["next_action"], "continue the specialist merge")
        self.assertEqual(ack["permission_ceiling"], 2)
        self.assertEqual(ack["active_specialists"][0]["provider"], "deepseek")
        self.assertEqual(ack["outgoing_quota"]["remaining_percent"], 4)
        self.assertEqual(ack["outgoing_quota"]["quality"], "EXACT_OFFICIAL")
        self.assertIsNone(ack["quota_state"]["grok"]["remaining_percent"])
        self.assertEqual(ack["quota_state"]["grok"]["label"], "UNKNOWN")
        self.assertEqual(ack["incoming_quota"]["label"], "UNKNOWN")
        self.assertTrue(ack["incoming_quota"]["observed_at"])
        self.assertIn("deepseek", ack["available_providers"])
        self.assertIn("grok", ack["available_providers"])

    def test_stale_outgoing_quota_is_rejected(self) -> None:
        stale = provider(
            "codex",
            health="QUOTA_EXHAUSTED",
            remaining=0,
            quality="EXACT_OFFICIAL",
            observed_at=(NOW - timedelta(hours=1)).isoformat(),
        )
        with self.assertRaises(ProviderStateStale):
            transfer_commander(
                outgoing=stale,
                candidates=[provider("grok")],
                **context(),
            )

    def test_ack_rejects_missing_facts(self) -> None:
        with self.assertRaises(HandoffRejected):
            acknowledge({"goal": "only"}, provider("grok"))

    def test_no_hidden_reasoning_or_secrets(self) -> None:
        outgoing = provider("codex", health="RATE_LIMITED")
        result = transfer_commander(
            outgoing=outgoing,
            candidates=[provider("grok")],
            **context(
                evidence={
                    "api_key": "sk-super-secret-value",
                    "chain_of_thought": "private reasoning",
                    "paths": ["result.json"],
                },
                goal="use sk-super-secret-value carefully",
            ),
        )
        encoded = json.dumps(result.envelope)
        self.assertNotIn("sk-super-secret-value", encoded)
        self.assertNotIn("chain_of_thought", encoded)
        self.assertNotIn("api_key", encoded)
        self.assertNotIn("private reasoning", encoded)
        self.assertIn("[redacted]", encoded)

    def test_worker_fallback_does_not_steal_commander_ownership(self) -> None:
        commander = provider("codex")
        failed = provider("grok", health="PROVIDER_UNAVAILABLE", capability="unavailable")
        deepseek = provider("deepseek")
        result = fallback_worker(
            failed=failed,
            commander=commander,
            candidates=[commander, deepseek],
            task_state={"step": "adapter", "files": ["src/flowfoundry/executors/codebuddy.py"]},
            **context(),
        )
        self.assertFalse(result.ownership_transferred)
        assert result.envelope is not None
        self.assertEqual(result.envelope["kind"], "worker_handoff")
        self.assertEqual(result.envelope["responsible_commander"], "codex")
        self.assertEqual(result.envelope["transfer"]["to"], "deepseek")
        self.assertEqual(result.envelope["bounded_task_state"]["step"], "adapter")

    def test_commander_failure_is_formal_transfer(self) -> None:
        commander = provider("codex", health="QUOTA_EXHAUSTED", remaining=0, quality="EXACT_OFFICIAL")
        grok = provider("grok")
        result = fallback_worker(
            failed=commander,
            commander=commander,
            candidates=[grok],
            task_state={"step": "integrate"},
            **context(),
        )
        self.assertTrue(result.ownership_transferred)
        assert result.acknowledgment is not None
        self.assertEqual(result.acknowledgment["commander"], "grok")

    def test_parallel_file_overlap_is_recorded(self) -> None:
        conflicts = overlapping_files(
            [
                {"provider": "grok", "files": ["src/flowfoundry/orchestration/registry.py"]},
                {"provider": "deepseek", "files": ["src/flowfoundry/orchestration/registry.py"]},
            ]
        )
        self.assertEqual(conflicts, ["src/flowfoundry/orchestration/registry.py"])

    def test_persistence_roundtrip_keeps_team_state(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            result = transfer_commander(
                outgoing=provider(
                    "codex", health="QUOTA_EXHAUSTED", remaining=0, quality="EXACT_OFFICIAL"
                ),
                candidates=[provider("grok")],
                root=root,
                run_id="goal-test",
                **context(),
            )
            self.assertTrue(result.path)
            stored = json.loads(Path(result.path).read_text(encoding="utf-8"))
            self.assertEqual(stored["acknowledgment"]["commander"], "grok")
            team = load_team_state(root)
            assert team is not None
            self.assertEqual(team["commander"]["provider"], "grok")
            self.assertEqual(team["previous"]["provider"], "codex")
            self.assertEqual(team["handoff_summary"]["goal"], "Add provider failover")
            self.assertTrue(team["ownership_transferred"])

    def test_refresh_policy_is_mandatory_around_transfer(self) -> None:
        fresh = provider("grok")
        self.assertTrue(needs_refresh(fresh, now=NOW, reason="commander_transfer"))
        self.assertTrue(needs_refresh(fresh, now=NOW, reason="after_activation"))
        self.assertTrue(needs_refresh(fresh, now=NOW, reason="after_rate_limit"))
        self.assertFalse(needs_refresh(fresh, now=NOW + timedelta(seconds=30), reason="normal"))
        self.assertTrue(
            needs_refresh(fresh, now=NOW + timedelta(minutes=5), reason="normal")
        )


class ControlCenterTeamTests(unittest.TestCase):
    def test_page_keeps_one_surface_and_names_the_commander(self) -> None:
        page = Path("src/flowfoundry/control_center/static/index.html").read_text(encoding="utf-8")
        self.assertIn("团队", page)
        self.assertIn("总指挥", page)
        self.assertIn("Current Responsible Worker", page)
        self.assertIn("Execution Route", page)
        self.assertIn("Provider / Runtime", page)
        self.assertIn("Transfer Reason", page)
        self.assertIn("Next Eligible", page)
        self.assertIn("Active Specialists", page)
        self.assertIn("handoff summary", page)
        self.assertIn("PLAN_REQUIRED", page)
        self.assertIn("WAITING_HUMAN_AUTH", page)
        self.assertNotIn('href="/overview"', page)
        self.assertEqual(page.count("<main"), 1)

    def test_snapshot_team_labels_unknown_quota(self) -> None:
        from flowfoundry.control_center.model import Observation
        from flowfoundry.control_center.snapshot import collect_snapshot

        def unknown(provider: str, name: str):
            def collect(**_kwargs: object) -> Observation:
                return Observation.unknown(
                    kind="health",
                    provider=provider,
                    source="test",
                    now=NOW,
                    payload={"display_name": name, "windows": []},
                )

            return collect

        snapshot = collect_snapshot(
            root=Path("."),
            home=Path("."),
            now=NOW,
            collectors={
                "codex": unknown("openai", "Codex"),
                "claude": unknown("anthropic", "Claude"),
                "deepseek": unknown("deepseek", "DeepSeek"),
                "grok": unknown("xai", "Grok"),
                "gemini": unknown("google", "Gemini"),
                "muse": unknown("muse", "Muse Code"),
                "codebuddy": unknown("codebuddy", "CodeBuddy"),
                "doubao": unknown("doubao", "Doubao"),
                "live_work": unknown("flowfoundry", "Live"),
                "radar": lambda **_kwargs: [],
            },
            persist_history=False,
        )
        labels = {item["provider"]: item["quota_label"] for item in snapshot["team"]["providers"]}
        self.assertEqual(labels["codex"], "UNKNOWN")
        self.assertNotIn("0%", json.dumps(labels))
        self.assertIn("muse", labels)
        self.assertIn("codebuddy", labels)
        self.assertIn("doubao", labels)
