"""Resolve executable ExecutionRoutes onto the existing Executor contract."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ..providers.descriptors import descriptor_for_runtime
from ..providers.routes import ExecutionRoute
from ..runtime import resolve_project_execution_environment
from ..workspace.providers.config import (
    GROK_PERMISSION_LEVELS,
    prepare_claude_environment,
)
from .base import Executor, ExecutorRequest, ExecutorResult
from .codebuddy import execute_codebuddy
from .doubao import execute_doubao
from .gemini import GeminiExecutor
from .muse import execute_muse

ProgressCallback = Callable[[str], None]


@dataclass(frozen=True)
class ResolvedRouteExecutor:
    route: ExecutionRoute
    executor_id: str
    executor: Executor | None

    @property
    def builtin_codex(self) -> bool:
        return self.executor_id == "codex" and self.executor is None


def _public_text(value: object, limit: int = 4000) -> str:
    return str(value or "")[-limit:]


def _message_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            str(item.get("text") or "")
            for item in value
            if isinstance(item, dict) and item.get("type") in {"text", "output_text"}
        )
    if not isinstance(value, dict):
        return ""
    if value.get("type") == "text" and isinstance(value.get("data"), str):
        return str(value["data"])
    for key in ("result", "response", "final_message", "output_text", "text"):
        if isinstance(value.get(key), str):
            return str(value[key])
    message = value.get("message")
    if isinstance(message, dict):
        return _message_text(message.get("content"))
    return _message_text(value.get("content"))


def parse_agent_stream(text: str, *, cwd: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    final_candidates: list[str] = []
    deltas: list[str] = []
    commands: list[dict[str, Any]] = []
    session_id = None
    usage = None
    errors: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        params = event.get("params") if isinstance(event.get("params"), dict) else {}
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        payload = update or event
        session_id = (
            session_id
            or event.get("session_id")
            or event.get("sessionId")
            or params.get("sessionId")
        )
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        elif isinstance(payload.get("usage"), dict):
            usage = payload["usage"]
        event_type = str(
            event.get("type")
            or payload.get("sessionUpdate")
            or event.get("sessionUpdate")
            or ""
        )
        delta = event.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("text"), str):
            deltas.append(delta["text"])
        elif isinstance(delta, str):
            deltas.append(delta)
        candidate = (
            _message_text(payload.get("content"))
            if event_type in {"agent_message", "agent_message_chunk"}
            else _message_text(event)
        )
        if candidate and event_type not in {
            "agent_thought_chunk",
            "content_block_delta",
            "text_delta",
        }:
            final_candidates.append(candidate)
        tool = (
            event.get("tool")
            or event.get("tool_call")
            or event.get("toolCall")
            or payload.get("tool")
        )
        if isinstance(tool, dict):
            command = tool.get("command") or (tool.get("input") or {}).get("command")
            if command:
                commands.append(
                    {
                        "command": _public_text(command, 8000),
                        "status": event.get("status") or "observed",
                        "exit_code": event.get("exit_code"),
                        "cwd": str(cwd),
                        "source": "worker-execution",
                        "order": len(commands) + 1,
                        "output_tail": "",
                        "output_stream": "provider-event",
                        "output_truncated": False,
                        "command_truncated": len(str(command)) > 8000,
                    }
                )
        elif event_type in {"tool_call", "tool_call_update"}:
            raw_input = payload.get("rawInput")
            command = raw_input.get("command") if isinstance(raw_input, dict) else None
            title = payload.get("title")
            if command or title:
                commands.append(
                    {
                        "command": _public_text(command or title, 8000),
                        "status": payload.get("status") or "observed",
                        "exit_code": None,
                        "cwd": str(cwd),
                        "source": "worker-execution",
                        "order": len(commands) + 1,
                        "output_tail": _public_text(payload.get("rawOutput"), 4000),
                        "output_stream": "provider-event",
                        "output_truncated": len(str(payload.get("rawOutput") or "")) > 4000,
                        "command_truncated": len(str(command or title)) > 8000,
                    }
                )
        if event_type == "error" or event.get("error"):
            errors.append(_public_text(event.get("error") or event.get("message"), 500))
    final_message = final_candidates[-1] if final_candidates else "".join(deltas)
    return events, {
        "final_message": final_message,
        "session_id": str(session_id)[:128] if session_id else None,
        "usage": usage,
        "commands": commands,
        "errors": errors,
    }


class JsonCliExecutor:
    capabilities = frozenset({"implementation", "review", "planning"})

    def __init__(
        self,
        *,
        provider: str,
        root: Path,
        permission_level: int,
        timeout_seconds: int,
        resume_session_id: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.id = provider
        self.provider = provider
        self.root = root.resolve()
        self.permission_level = permission_level
        self.timeout_seconds = timeout_seconds
        self.resume_session_id = resume_session_id
        self.progress = progress

    def _command(self, session_id: str) -> tuple[list[str], bool, dict[str, str]]:
        environment = dict(resolve_project_execution_environment(self.root)["env"])
        if self.provider in {"claude", "deepseek"}:
            prepare_claude_environment(self.provider, environment)
            mode = {1: "plan", 2: "acceptEdits", 3: "default", 4: "bypassPermissions"}[
                self.permission_level
            ]
            command = [
                shutil.which("claude", path=environment.get("PATH")) or "claude",
                "--print",
                "--output-format",
                "stream-json",
                "--verbose",
                "--permission-prompts",
                "none",
                "--permission-mode",
                mode,
            ]
            if mode == "bypassPermissions":
                command.append("--dangerously-skip-permissions")
            if self.resume_session_id:
                command.extend(("--resume", self.resume_session_id))
            else:
                command.extend(("--session-id", session_id))
            return command, True, environment
        if self.provider == "grok":
            command = [
                shutil.which("grok", path=environment.get("PATH")) or "grok",
                *GROK_PERMISSION_LEVELS[self.permission_level]["args"],
                "--no-subagents",
                "--disable-web-search",
                "--output-format",
                "streaming-json",
            ]
            if self.resume_session_id:
                command.extend(("--resume", self.resume_session_id))
            else:
                command.extend(("--session-id", session_id))
            command.append("--single")
            return command, False, environment
        if self.provider == "qwen":
            approval = {1: "plan", 2: "auto-edit", 3: "default", 4: "yolo"}[
                self.permission_level
            ]
            command = [
                shutil.which("qwen", path=environment.get("PATH")) or "qwen",
                "--output-format",
                "stream-json",
                "--approval-mode",
                approval,
                "--advisor",
                "off",
                "--max-session-turns",
                "1",
            ]
            if self.permission_level <= 3:
                command.append("--sandbox")
            if self.resume_session_id:
                command.extend(("--resume", self.resume_session_id))
            else:
                command.extend(("--session-id", session_id))
            return command, False, environment
        raise ValueError(f"unsupported JSON CLI provider: {self.provider}")

    def command(self, prompt: str = "<prompt>") -> list[str]:
        command, stdin_prompt, _ = self._command("<generated-session-id>")
        if not stdin_prompt:
            command.append(prompt)
        return command

    def execute(self, request: ExecutorRequest) -> ExecutorResult:
        prompt = "\n\n".join(
            part for part in (request.goal, request.context, "\n".join(request.constraints)) if part
        )
        session_id = self.resume_session_id or str(uuid.uuid4())
        command, stdin_prompt, environment = self._command(session_id)
        if not stdin_prompt:
            command.append(prompt)
        if self.progress:
            self.progress(f"{self.provider} worker starting")
        try:
            completed = subprocess.run(
                command,
                cwd=self.root,
                input=prompt if stdin_prompt else None,
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
                env=environment,
            )
        except FileNotFoundError as exc:
            return ExecutorResult(
                status="provider_unavailable",
                output="",
                errors=(str(exc),),
                metadata={"failure_class": "PROVIDER_UNAVAILABLE", "return_code": 127},
            )
        except subprocess.TimeoutExpired as exc:
            return ExecutorResult(
                status="failed",
                output="",
                errors=(f"{self.provider} timed out after {self.timeout_seconds}s",),
                metadata={"failure_class": "NETWORK_ERROR", "return_code": 124},
            )
        events, parsed = parse_agent_stream(completed.stdout or "", cwd=self.root)
        errors = list(parsed["errors"])
        if completed.stderr:
            errors.append(_public_text(completed.stderr))
        success = completed.returncode == 0 and bool(parsed["final_message"])
        if self.progress:
            self.progress(f"{self.provider} worker {'completed' if success else 'failed'}")
        return ExecutorResult(
            status="completed" if success else "failed",
            output=parsed["final_message"],
            agent_response=parsed["final_message"],
            usage=parsed["usage"],
            evidence=tuple(parsed["commands"]),
            errors=tuple(item for item in errors if item),
            metadata={
                "provider_session_id": parsed["session_id"] or session_id,
                "return_code": completed.returncode,
                "raw_event_count": len(events),
                "event_types": sorted(
                    {
                        str(item.get("type") or item.get("method") or "unknown")
                        for item in events
                    }
                ),
                "tool_events": list(parsed["commands"]),
            },
        )


class MappingAdapterExecutor:
    capabilities = frozenset({"implementation", "review"})

    def __init__(self, provider: str, root: Path, permission_level: int) -> None:
        self.id = provider
        self.provider = provider
        self.root = root
        self.permission_level = permission_level

    def execute(self, request: ExecutorRequest) -> ExecutorResult:
        functions = {
            "muse": execute_muse,
            "codebuddy": execute_codebuddy,
            "doubao": execute_doubao,
        }
        if self.provider == "doubao":
            value = functions[self.provider](request.goal)
        else:
            value = functions[self.provider](
                request.goal,
                cwd=self.root,
                permission_ceiling=self.permission_level,
                allow_tools=self.permission_level >= 2,
            )
        return ExecutorResult(
            status=str(value.get("status") or "failed"),
            output=str(value.get("agent_response") or ""),
            agent_response=str(value.get("agent_response") or ""),
            usage=value.get("usage"),
            evidence=tuple(value.get("events") or ()),
            errors=tuple(str(item) for item in value.get("errors") or ()),
            metadata={
                "provider_session_id": value.get("session_id"),
                "health": value.get("health"),
            },
        )


def resolve_route_executor(
    route: ExecutionRoute,
    *,
    root: Path,
    permission_level: int,
    timeout_seconds: int,
    resume_session_id: str | None = None,
    progress: ProgressCallback | None = None,
) -> ResolvedRouteExecutor:
    if route.runtime_id is None:
        raise ValueError(f"route is API-only and cannot own work: {route.route_id}")
    descriptor = descriptor_for_runtime(route.runtime_id)
    executor_id = descriptor.executor_id if descriptor else "qwen" if route.runtime_id == "qwen-code" else ""
    if executor_id == "codex":
        return ResolvedRouteExecutor(route, executor_id, None)
    if executor_id == "gemini":
        executor: Executor = GeminiExecutor(
            root=root,
            permission_level=permission_level,
            timeout_seconds=timeout_seconds,
            resume_session_id=resume_session_id,
            progress=progress,
        )
    elif executor_id in {"claude", "deepseek", "grok", "qwen"}:
        executor = JsonCliExecutor(
            provider=executor_id,
            root=root,
            permission_level=permission_level,
            timeout_seconds=timeout_seconds,
            resume_session_id=resume_session_id,
            progress=progress,
        )
    elif executor_id in {"muse", "codebuddy", "doubao"}:
        executor = MappingAdapterExecutor(executor_id, root, permission_level)
    else:
        raise ValueError(f"route has no executor binding: {route.route_id}")
    return ResolvedRouteExecutor(route, executor_id, executor)
