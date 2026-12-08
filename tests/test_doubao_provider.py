from __future__ import annotations

import io
import json
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from flowfoundry.control_center.collectors.doubao import collect_doubao
from flowfoundry.executors.doubao import (
    ANTHROPIC_CODING_BASE,
    CODING_PLAN_BASE,
    METERED_BASE,
    execute_doubao,
    inspect_doubao,
)

NOW = datetime(2026, 10, 2, tzinfo=timezone.utc)


class _Body:
    def __init__(self, payload: str, status: int = 200) -> None:
        self._payload = payload.encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> "_Body":
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


class DoubaoProviderTests(unittest.TestCase):
    def test_missing_key_waits_for_human_and_keeps_quota_unknown(self) -> None:
        probe = inspect_doubao(environ={}, home=Path("/tmp/doubao-empty"), now=NOW)
        card = collect_doubao(now=NOW, home=Path("/tmp/doubao-empty"), status=probe)
        self.assertIn(probe["health"], {"WAITING_HUMAN_AUTH", "AUTH_REQUIRED"})
        self.assertEqual(probe["human_boundary"], "NO_EXISTING_ACCOUNT")
        self.assertFalse(probe["installed"])
        self.assertIsNone(probe["remaining_percent"])
        self.assertEqual(probe["quota_quality"], "UNKNOWN")
        self.assertEqual(probe["base_url"], CODING_PLAN_BASE)
        self.assertEqual(probe["anthropic_base_url"], ANTHROPIC_CODING_BASE)
        self.assertFalse(probe["alternate_routes_selected"])
        self.assertNotEqual(probe["base_url"], METERED_BASE)
        self.assertNotEqual(probe["base_url"], ANTHROPIC_CODING_BASE)
        self.assertTrue(probe["kde_ark_ignored"])
        self.assertEqual(card.provider, "doubao")
        self.assertIsNone(card.payload["windows"][0]["remaining_percent"])

    def test_kde_ark_binary_is_not_the_provider(self) -> None:
        probe = inspect_doubao(environ={}, home=Path("/tmp/doubao-empty"), now=NOW)
        self.assertNotIn("/usr/bin/ark", json.dumps(probe))
        self.assertNotEqual(probe["route"], "kde-ark")

    def test_completion_parses_usage_and_leaves_quota_unknown(self) -> None:
        def opener(request: urllib.request.Request, timeout: float = 30):
            del timeout
            self.assertTrue(request.full_url.startswith(CODING_PLAN_BASE))
            self.assertNotIn(b"sk-test-secret-value", request.data or b"")
            return _Body(
                json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "choices": [{"message": {"content": "doubao ok"}}],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 3},
                    }
                )
            )

        result = execute_doubao(
            "hello",
            environ={"ARK_API_KEY": "sk-test-secret-value"},
            opener=opener,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_response"], "doubao ok")
        self.assertEqual(result["usage"]["completion_tokens"], 3)
        self.assertIsNone(result["remaining_percent"])
        self.assertEqual(result["quota_quality"], "UNKNOWN")
        self.assertNotIn("sk-test-secret-value", json.dumps(result))
        self.assertFalse(result["ownership_transferred"])
        self.assertEqual(result["cost_mode"], "INCLUDED")

    def test_rate_limit_and_plan_errors(self) -> None:
        def limited(request: urllib.request.Request, timeout: float = 30):
            del request, timeout
            raise urllib.error.HTTPError(
                CODING_PLAN_BASE,
                429,
                "rate",
                hdrs=None,
                fp=io.BytesIO(b"rate limit"),
            )

        result = execute_doubao("hello", environ={"ARK_API_KEY": "present"}, opener=limited)
        self.assertEqual(result["status"], "rate_limited")

        def plan(request: urllib.request.Request, timeout: float = 30):
            del request, timeout
            raise urllib.error.HTTPError(
                CODING_PLAN_BASE,
                402,
                "plan",
                hdrs=None,
                fp=io.BytesIO(b"entitlement required"),
            )

        planned = execute_doubao("hello", environ={"ARK_API_KEY": "present"}, opener=plan)
        self.assertEqual(planned["status"], "plan_required")

    def test_stream_parser(self) -> None:
        def opener(request: urllib.request.Request, timeout: float = 30):
            del timeout
            self.assertIn(b'"stream": true', request.data or b"")
            body = "\n".join(
                [
                    'data: {"choices":[{"delta":{"content":"aa"}}]}',
                    'data: {"choices":[{"delta":{"content":"bb"}}],"id":"stream-1"}',
                    "data: [DONE]",
                ]
            )
            return _Body(body)

        result = execute_doubao(
            "stream",
            environ={"VOLCENGINE_API_KEY": "present"},
            opener=opener,
            stream=True,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["agent_response"], "aabb")
        self.assertEqual(result["session_id"], "stream-1")

    def test_explicit_metered_base_is_labeled(self) -> None:
        def opener(request: urllib.request.Request, timeout: float = 30):
            del timeout
            self.assertTrue(request.full_url.startswith(METERED_BASE))
            return _Body(json.dumps({"choices": [{"message": {"content": "metered"}}]}))

        result = execute_doubao(
            "hello",
            environ={"ARK_API_KEY": "present"},
            opener=opener,
            base_url=METERED_BASE,
        )
        self.assertEqual(result["cost_mode"], "METERED")
        self.assertEqual(result["route"], "volcano-ark-metered")

    def test_anthropic_coding_base_is_included_and_not_metered(self) -> None:
        def opener(request: urllib.request.Request, timeout: float = 30):
            del timeout
            self.assertTrue(request.full_url.startswith(ANTHROPIC_CODING_BASE))
            self.assertFalse(request.full_url.startswith(CODING_PLAN_BASE))
            self.assertFalse(request.full_url.startswith(METERED_BASE))
            return _Body(json.dumps({"choices": [{"message": {"content": "anthropic"}}]}))

        result = execute_doubao(
            "hello",
            environ={"ARK_API_KEY": "present"},
            opener=opener,
            base_url=ANTHROPIC_CODING_BASE,
        )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["cost_mode"], "INCLUDED")
        self.assertEqual(result["route"], "volcano-ark-coding-plan-anthropic")

    def test_chinese_quota_text_is_exhaustion(self) -> None:
        def opener(request: urllib.request.Request, timeout: float = 30):
            del request, timeout
            raise urllib.error.HTTPError(
                CODING_PLAN_BASE,
                400,
                "quota",
                hdrs=None,
                fp=io.BytesIO("额度不足".encode()),
            )

        result = execute_doubao("hello", environ={"ARK_API_KEY": "present"}, opener=opener)
        self.assertEqual(result["status"], "quota_exhausted")
        self.assertEqual(result["cost_mode"], "INCLUDED")
        self.assertEqual(result["route"], "volcano-ark-coding-plan")
