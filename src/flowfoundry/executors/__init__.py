"""Replaceable execution contracts.  FlowFoundry owns coordination, not engines."""

from .base import Executor, ExecutorRequest, ExecutorResult
from .failures import FAILOVER_FAILURES, classify_executor_failure
from .gemini import (
    GeminiExecutor,
    gemini_provider_status,
    gemini_worker_eligible,
    parse_gemini_stream,
    request_gemini_specialist,
)
from .route_runtime import ResolvedRouteExecutor, resolve_route_executor

__all__ = [
    "Executor",
    "ExecutorRequest",
    "ExecutorResult",
    "FAILOVER_FAILURES",
    "classify_executor_failure",
    "ResolvedRouteExecutor",
    "resolve_route_executor",
    "GeminiExecutor",
    "gemini_provider_status",
    "gemini_worker_eligible",
    "parse_gemini_stream",
    "request_gemini_specialist",
]
