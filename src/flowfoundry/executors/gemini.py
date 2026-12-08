"""Official Gemini CLI adapter for bounded Worker and Specialist execution."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, TextIO

from ..orchestration.discovery import ProviderDiscovery, ProviderStatus
from ..orchestration.registry import default_registry
from ..workspace.providers import GEMINI_PERMISSION_LEVELS, gemini_authority_policy
from .base import ExecutorRequest, ExecutorResult

ProgressCallback = Callable[[str], None]


def gemini_provider_status(*, timeout_seconds: float = 12.0) -> ProviderStatus:
    """Probe one installed Gemini CLI without reading or returning credentials."""

    registry = default_registry().select(("gemini-worker",))
    return ProviderDiscovery(
        registry, auth_timeout_seconds=timeout_seconds
    ).inspect()[0]


def gemini_worker_eligible(status: ProviderStatus) -> bool:
    return (
        status.installed
        and status.authentication_state == "verified"
        and status.request_capability == "available"
        and status.readiness == "READY"
        and status.health == "AVAILABLE"
    )


def _bounded(value: object, limit: int) -> tuple[str, bool]:
    text = str(value or "")
    return text[-limit:], len(text) > limit


def _evidence_parameters(value: object) -> dict[str, object]:
    """Retain only bounded locator/command fields, never edit bodies."""

    if not isinstance(value, dict):
        return {}
    result: dict[str, object] = {}
    for key in ("command", "path", "file_path", "dir_path", "pattern", "query"):
        if key not in value:
            continue
        limit = 8000 if key == "command" else 1000
        bounded, truncated = _bounded(value[key], limit)
        result[key] = bounded
        if truncated:
            result[f"{key}_truncated"] = True
    return result


def parse_gemini_stream(
    text: str, *, cwd: Path | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Parse the NDJSON schema shipped by official Gemini CLI 0.62.0."""

    events: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "session_id": None,
        "model": None,
        "final_message": "",
        "usage": None,
        "commands": [],
        "tool_events": [],
        "errors": [],
        "result_status": None,
        "malformed_events": 0,
    }
    pending_tools: dict[str, dict[str, Any]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            summary["malformed_events"] += 1
            continue
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            summary["malformed_events"] += 1
            continue
        events.append(event)
        event_type = event["type"]
        if event_type == "init":
            summary["session_id"] = event.get("session_id")
            summary["model"] = event.get("model")
        elif event_type == "message" and event.get("role") == "assistant":
            summary["final_message"] += str(event.get("content", ""))
        elif event_type == "tool_use":
            tool_id = str(event.get("tool_id", ""))
            record = {
                "type": "tool_use",
                "tool_name": str(event.get("tool_name", "")),
                "tool_id": tool_id,
                "parameters": _evidence_parameters(event.get("parameters")),
                "timestamp": event.get("timestamp"),
            }
            pending_tools[tool_id] = record
            summary["tool_events"].append(record)
        elif event_type == "tool_result":
            tool_id = str(event.get("tool_id", ""))
            request = pending_tools.get(tool_id, {})
            output_tail, output_truncated = _bounded(event.get("output"), 4000)
            record = {
                "type": "tool_result",
                "tool_name": request.get("tool_name"),
                "tool_id": tool_id,
                "status": event.get("status"),
                "output_tail": output_tail,
                "output_truncated": output_truncated,
                "timestamp": event.get("timestamp"),
            }
            if isinstance(event.get("error"), dict):
                record["error"] = {
                    "type": event["error"].get("type"),
                    "message": _bounded(event["error"].get("message"), 1000)[0],
                }
            summary["tool_events"].append(record)
            if request.get("tool_name") == "run_shell_command":
                parameters = request.get("parameters")
                command = parameters.get("command") if isinstance(parameters, dict) else ""
                command_text, command_truncated = _bounded(command, 8000)
                summary["commands"].append(
                    {
                        "command": command_text,
                        "command_truncated": command_truncated,
                        "status": (
                            "completed" if event.get("status") == "success" else "failed"
                        ),
                        # Gemini stream-json does not expose a numeric command
                        # exit status in this event schema.  Do not invent one.
                        "exit_code": None,
                        "cwd": str(cwd) if cwd is not None else None,
                        "source": "gemini-worker-execution",
                        "order": len(summary["commands"]) + 1,
                        "output_tail": output_tail,
                        "output_stream": "combined",
                        "output_truncated": output_truncated,
                    }
                )
        elif event_type == "error":
            summary["errors"].append(
                {
                    "severity": event.get("severity"),
                    "message": _bounded(event.get("message"), 1000)[0],
                    "timestamp": event.get("timestamp"),
                }
            )
        elif event_type == "result":
            summary["result_status"] = event.get("status")
            stats = event.get("stats")
            summary["usage"] = stats if isinstance(stats, dict) else None
            error = event.get("error")
            if isinstance(error, dict):
                summary["errors"].append(
                    {
                        "severity": "error",
                        "type": error.get("type"),
                        "message": _bounded(error.get("message"), 1000)[0],
                        "timestamp": event.get("timestamp"),
                    }
                )
    return events, summary


def _event_progress(event: dict[str, Any]) -> str | None:
    event_type = event.get("type")
    if event_type == "init":
        return "Gemini session ready"
    if event_type == "tool_use":
        name = str(event.get("tool_name") or "tool")
        return f"Gemini tool: {name}"
    if event_type == "tool_result":
        return f"Gemini tool {event.get('status', 'completed')}"
    if event_type == "result":
        return f"Gemini {event.get('status', 'completed')}"
    if event_type == "error":
        return f"Gemini provider event: {event.get('severity', 'warning')}"
    return None


def _drain(kind: str, stream: TextIO, output: queue.Queue[tuple[str, str | None]]) -> None:
    try:
        for line in stream:
            output.put((kind, line))
    finally:
        stream.close()
        output.put((kind, None))


class GeminiExecutor:
    """Map official Gemini CLI into FlowFoundry's existing Executor contract."""

    id = "gemini"
    capabilities = frozenset(
        {"implementation", "review", "planning", "independent_analysis"}
    )

    def __init__(
        self,
        *,
        root: Path,
        permission_level: int,
        timeout_seconds: int = 1800,
        resume_session_id: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.root = root.resolve()
        self.permission_level = permission_level
        self.timeout_seconds = timeout_seconds
        self.resume_session_id = resume_session_id
        self.progress = progress

    def command(self, session_id: str) -> list[str]:
        # Keeping a symbolic executable makes dry-run diagnostics useful even
        # on hosts where Gemini is absent.  execute() still probes and fails
        # closed before attempting a process launch.
        gemini = shutil.which("gemini") or "gemini"
        profile = GEMINI_PERMISSION_LEVELS[self.permission_level]
        command = [
            gemini,
            "--prompt",
            "",
            "--output-format",
            "stream-json",
            *profile["args"],
            "--admin-policy",
            str(gemini_authority_policy()),
        ]
        if self.resume_session_id:
            command.extend(("--resume", self.resume_session_id))
        else:
            command.extend(("--session-id", session_id))
        return command

    def execute(self, request: ExecutorRequest) -> ExecutorResult:
        status = gemini_provider_status()
        health = status.to_dict()
        if not gemini_worker_eligible(status):
            return ExecutorResult(
                status="provider_unavailable",
                output="",
                agent_response="",
                errors=(
                    f"{status.health}: {status.availability_reason or 'unknown reason'}",
                ),
                metadata={
                    "provider_health": health,
                    "retry_count": 0,
                    "provider_session_id": self.resume_session_id,
                },
            )

        session_id = self.resume_session_id or str(uuid.uuid4())
        command = self.command(session_id)
        prompt = "\n\n".join(
            part
            for part in (
                request.goal,
                request.context,
                "\n".join(request.constraints),
            )
            if part
        )
        process = subprocess.Popen(
            command,
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=os.environ.copy(),
        )
        if process.stdin is None or process.stdout is None or process.stderr is None:
            process.kill()
            raise OSError("could not open Gemini process streams")
        process.stdin.write(prompt)
        process.stdin.close()
        output: queue.Queue[tuple[str, str | None]] = queue.Queue()
        readers = (
            threading.Thread(target=_drain, args=("stdout", process.stdout, output), daemon=True),
            threading.Thread(target=_drain, args=("stderr", process.stderr, output), daemon=True),
        )
        for reader in readers:
            reader.start()
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        open_streams = {"stdout", "stderr"}
        deadline = time.monotonic() + self.timeout_seconds
        timed_out = False
        while open_streams:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                kind, line = output.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                open_streams.discard(kind)
                continue
            if kind == "stderr":
                stderr_parts.append(line)
                continue
            stdout_parts.append(line)
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and self.progress:
                message = _event_progress(event)
                if message:
                    self.progress(message)
        if timed_out:
            process.kill()
            process.wait(timeout=5)
            return_code = 124
            stderr_parts.append(f"Gemini timed out after {self.timeout_seconds}s")
        else:
            return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        for reader in readers:
            reader.join(timeout=1)
        _, parsed = parse_gemini_stream("".join(stdout_parts), cwd=self.root)
        succeeded = (
            return_code == 0
            and parsed["result_status"] == "success"
            and bool(parsed["final_message"])
        )
        errors = [str(item.get("message", "")) for item in parsed["errors"]]
        if stderr_parts:
            errors.append(_bounded("".join(stderr_parts), 4000)[0])
        return ExecutorResult(
            status="completed" if succeeded else "failed",
            output=parsed["final_message"],
            agent_response=parsed["final_message"],
            usage=parsed["usage"],
            evidence=tuple(parsed["commands"]),
            errors=tuple(item for item in errors if item),
            metadata={
                "provider_health": health,
                "provider_session_id": parsed["session_id"] or session_id,
                "model": parsed["model"],
                "tool_events": parsed["tool_events"],
                "malformed_events": parsed["malformed_events"],
                "return_code": return_code,
                "retry_count": 0,
            },
        )


def request_gemini_specialist(
    *,
    subproblem: str,
    relevant_context: str,
    root: Path,
    founder_ceiling: int,
    responsible_worker: str,
    progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Run one bounded specialist attempt without changing task ownership."""

    effective_permission = min(max(1, int(founder_ceiling)), 1)
    executor = GeminiExecutor(
        root=root,
        permission_level=effective_permission,
        progress=progress,
    )
    result = executor.execute(
        ExecutorRequest(
            goal=subproblem,
            context=relevant_context[:12_000],
            constraints=(
                "Act only as a bounded specialist; do not take ownership of the task.",
                "Read-only analysis. Return conclusions, not hidden chain-of-thought.",
            ),
        )
    )
    return {
        "provider": "gemini",
        "role": "specialist",
        "status": result.status,
        "responsible_worker": responsible_worker,
        "ownership_transferred": False,
        "effective_permission": effective_permission,
        "response": result.agent_response,
        "errors": list(result.errors),
        "provider_health": result.metadata.get("provider_health"),
        "retry_count": result.metadata.get("retry_count", 0),
    }
