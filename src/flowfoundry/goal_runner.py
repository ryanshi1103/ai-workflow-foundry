"""Small value-first path: hand one goal to an existing coding harness."""

from __future__ import annotations

import json
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from difflib import unified_diff
from pathlib import Path
from secrets import token_hex
from typing import Any, Callable, Sequence, TextIO

from .broker import broker_goal
from .core import assess_authority, build_goal_context, evaluate_result, select_path
from .instructions import CORE_INSTRUCTION
from .executors import (
    FAILOVER_FAILURES,
    ExecutorRequest,
    ExecutorResult,
    classify_executor_failure,
    resolve_route_executor,
)
from .orchestration.commander import (
    load_team_state,
    select_execution_route,
    transfer_commander,
)
from .providers.descriptors import (
    PROVIDER_DESCRIPTORS,
    descriptor_for_provider,
    descriptor_for_route,
)
from .providers.live import build_live_route_catalog
from .providers.routes import ExecutionRoute, RouteCatalog, default_route_catalog, route_to_runtime_state
from .runtime import resolve_project_execution_environment
from .permissions import normalize_level, worker_level


SAFETY_BOUNDARY = CORE_INSTRUCTION

ProgressCallback = Callable[[str], None]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def project_root(value: Path | None = None) -> Path:
    candidate = value or Path(os.environ.get("CC_ACTIVE_PROJECT", Path.cwd()))
    resolved = candidate.expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"project root does not exist: {resolved}")
    return resolved


def environment_status(root: Path) -> dict[str, Any]:
    codex = shutil.which("codex")
    git = shutil.which("git")
    version = None
    authenticated = False
    if codex:
        completed = subprocess.run(
            [codex, "--version"], text=True, capture_output=True, timeout=10
        )
        if completed.returncode == 0:
            version = completed.stdout.strip()
        completed = subprocess.run(
            [codex, "login", "status"], text=True, capture_output=True, timeout=10
        )
        authenticated = completed.returncode == 0
    is_git = False
    if git:
        completed = subprocess.run(
            [git, "rev-parse", "--is-inside-work-tree"],
            cwd=root,
            text=True,
            capture_output=True,
            timeout=10,
        )
        is_git = completed.returncode == 0 and completed.stdout.strip() == "true"
    return {
        "ready": bool(codex and authenticated and is_git),
        "project_root": str(root),
        "executor": "codex",
        "executor_path": codex,
        "executor_version": version,
        "executor_authenticated": authenticated,
        "git_workspace": is_git,
        "path": "goal -> codex -> deterministic evidence",
    }


def _git_status(root: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        timeout=20,
    )
    if completed.returncode:
        return []
    return sorted(
        item.decode("utf-8", "replace")
        for item in completed.stdout.split(b"\0")
        if item
    )


def _status_paths(status: Sequence[str]) -> dict[str, str]:
    """Map porcelain entries to paths without exposing Git's status prefix."""
    paths: dict[str, str] = {}
    for entry in status:
        if len(entry) < 4:
            continue
        code = entry[:2]
        if any(character not in " MADRCU?!T" for character in code):
            # Rename/copy source records in porcelain v1 -z have no prefix.
            continue
        path = entry[3:]
        if path:
            paths[path] = code
    return paths


def _git_head(root: Path) -> str | None:
    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=20,
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def _git_changed_between(root: Path, before: str | None, after: str | None) -> set[str]:
    if not before or not after or before == after:
        return set()
    completed = subprocess.run(
        ["git", "diff", "--name-only", "-z", before, after],
        cwd=root,
        capture_output=True,
        timeout=30,
    )
    if completed.returncode:
        return set()
    return {
        item.decode("utf-8", "replace")
        for item in completed.stdout.split(b"\0")
        if item
    }


def _working_file(root: Path, relative: str) -> bytes | None:
    path = (root / relative).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        return None
    try:
        return path.read_bytes()
    except OSError:
        return None


def _git_file(root: Path, revision: str | None, relative: str) -> bytes | None:
    if not revision:
        return None
    completed = subprocess.run(
        ["git", "show", f"{revision}:{relative}"],
        cwd=root,
        capture_output=True,
        timeout=30,
    )
    return completed.stdout if completed.returncode == 0 else None


def _workspace_baseline(root: Path, status: Sequence[str]) -> dict[str, bytes | None]:
    """Keep only pre-existing dirty files so Founder work can be subtracted."""
    return {path: _working_file(root, path) for path in _status_paths(status)}


def _decode_diff_lines(value: bytes | None) -> list[str] | None:
    if value is None:
        return []
    if b"\0" in value:
        return None
    return value.decode("utf-8", "replace").splitlines(keepends=True)


def _generated_change(path: str) -> bool:
    parts = Path(path).parts
    return (
        "__pycache__" in parts
        or path.endswith((".pyc", ".pyo"))
        or any(part in {"node_modules", ".pytest_cache"} for part in parts)
    )


def _repository_changes(
    root: Path,
    *,
    before_status: Sequence[str],
    before_head: str | None,
    before_dirty: dict[str, bytes | None],
    after_status: Sequence[str],
    after_head: str | None,
    max_diff_chars: int = 12_000,
) -> tuple[list[str], str, bool]:
    """Return Worker-owned paths and a bounded diff against the exact pre-run state."""
    before_paths = _status_paths(before_status)
    after_paths = _status_paths(after_status)
    candidates = set(before_paths) | set(after_paths)
    candidates.update(_git_changed_between(root, before_head, after_head))

    changed: list[tuple[str, bytes | None, bytes | None]] = []
    for path in sorted(candidates):
        if path.startswith(".flowfoundry/do/") or path == ".flowfoundry/team/runtime-state.json":
            # Runtime evidence is observable state, not Worker-authored goal output.
            continue
        before = (
            before_dirty[path]
            if path in before_dirty
            else _git_file(root, before_head, path)
        )
        after = _working_file(root, path)
        if before != after:
            changed.append((path, before, after))

    changed.sort(key=lambda item: (_generated_change(item[0]), item[0]))
    parts: list[str] = []
    truncated = False
    for path, before, after in changed:
        before_lines = _decode_diff_lines(before)
        after_lines = _decode_diff_lines(after)
        if before_lines is None or after_lines is None:
            # Binary/build artifacts stay in the honest changed-file list but
            # do not displace useful source hunks in the compact code section.
            continue
        addition = "".join(
            unified_diff(
                before_lines,
                after_lines,
                fromfile=(f"a/{path}" if before is not None else "/dev/null"),
                tofile=(f"b/{path}" if after is not None else "/dev/null"),
                n=3,
            )
        )
        remaining = max_diff_chars - sum(len(part) for part in parts)
        if remaining <= 0:
            truncated = True
            break
        if len(addition) > remaining:
            parts.append(addition[:remaining].rstrip() + "\n… diff truncated …\n")
            truncated = True
            break
        parts.append(addition)
    return [path for path, _, _ in changed], "".join(parts).strip(), truncated


def _read_previous(runs_root: Path, run_id: str) -> dict[str, Any]:
    result_path = (runs_root / run_id / "result.json").resolve()
    if runs_root.resolve() not in result_path.parents:
        raise ValueError("resume run id escapes the runs root")
    try:
        value = json.loads(result_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"unknown run id: {run_id}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"invalid run evidence: {run_id}")
    executor = str(value.get("executor") or "codex")
    session_references = value.get("session_references")
    session_references = session_references if isinstance(session_references, dict) else {}
    resumable = value.get("thread_id") if executor == "codex" else value.get("provider_session_id")
    resumable = resumable or session_references.get(executor)
    blocked = (
        isinstance(value.get("provider_health"), dict)
        and value["provider_health"].get("retryable") is False
    )
    if not resumable and not blocked:
        raise ValueError(f"run has no resumable {executor} session: {run_id}")
    return value


def _command(root: Path, *, read_only: bool, thread_id: str | None) -> list[str]:
    runtime = resolve_project_execution_environment(root)
    codex = shutil.which("codex", path=runtime["env"].get("PATH"))
    if not codex:
        raise ValueError("Codex CLI is not installed")
    if thread_id:
        return [
            codex,
            "exec",
            "resume",
            "--json",
            "-c",
            'approval_policy="never"',
            "-c",
            f'sandbox_mode="{"read-only" if read_only else "workspace-write"}"',
            thread_id,
            "-",
        ]
    return [
        codex,
        "exec",
        "--json",
        "--color",
        "never",
        "--sandbox",
        "read-only" if read_only else "workspace-write",
        "-c",
        'approval_policy="never"',
        "-C",
        str(root),
        "-",
    ]


def _bounded_event_text(value: object, limit: int = 4000) -> tuple[str, bool]:
    text = str(value or "")
    return text[-limit:], len(text) > limit


def _parse_events(
    text: str, *, cwd: Path | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    summary: dict[str, Any] = {
        "thread_id": None,
        "final_message": "",
        "usage": None,
        "commands": [],
    }
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        event_type = event.get("type")
        if event_type == "thread.started":
            summary["thread_id"] = event.get("thread_id")
        elif event_type == "turn.completed":
            summary["usage"] = event.get("usage")
        elif event_type == "item.completed" and isinstance(event.get("item"), dict):
            item = event["item"]
            if item.get("type") == "agent_message":
                summary["final_message"] = str(item.get("text", ""))
            elif item.get("type") == "command_execution":
                command, command_truncated = _bounded_event_text(
                    item.get("command"), 8000
                )
                output_tail, output_truncated = _bounded_event_text(
                    item.get("aggregated_output"), 4000
                )
                record = {
                    "command": command,
                    "status": item.get("status"),
                    "exit_code": item.get("exit_code"),
                    "cwd": str(cwd) if cwd is not None else None,
                    "source": "worker-execution",
                    "order": len(summary["commands"]) + 1,
                    "output_tail": output_tail,
                    "output_stream": "combined",
                    "output_truncated": output_truncated,
                    "command_truncated": command_truncated,
                }
                summary["commands"].append(record)
    return events, summary


def _compact_text(value: object, limit: int = 120) -> str:
    printable = "".join(character if character.isprintable() else " " for character in str(value))
    compact = " ".join(printable.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _event_progress(event: dict[str, Any]) -> str | None:
    event_type = event.get("type")
    if event_type == "thread.started":
        return "executor session ready"
    if event_type == "turn.completed":
        usage = event.get("usage")
        if isinstance(usage, dict):
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            if input_tokens is not None and output_tokens is not None:
                return (
                    "executor turn complete "
                    f"(input={input_tokens}, output={output_tokens} tokens)"
                )
        return "executor turn complete"
    if event_type not in {"item.started", "item.completed"}:
        return None
    item = event.get("item")
    if not isinstance(item, dict) or item.get("type") != "command_execution":
        return None
    command = _compact_text(item.get("command", ""))
    if event_type == "item.started":
        return f"running: {command}" if command else "running executor command"
    exit_code = item.get("exit_code")
    outcome = "passed" if exit_code == 0 else f"failed (exit {exit_code})"
    return f"command {outcome}: {command}" if command else f"command {outcome}"


def _emit_progress(progress: ProgressCallback | None, message: str) -> None:
    if progress is not None:
        try:
            progress(message)
        except Exception:
            # Progress is advisory and must not interrupt the executor or evidence capture.
            pass


def _drain_stream(
    kind: str,
    stream: TextIO,
    output: queue.Queue[tuple[str, str | None]],
) -> None:
    try:
        for line in stream:
            output.put((kind, line))
    finally:
        stream.close()
        output.put((kind, None))


def _stream_executor(
    command: Sequence[str],
    *,
    root: Path,
    prompt: str,
    timeout_seconds: int,
    events_path: Path | None,
    stderr_path: Path | None,
    progress: ProgressCallback | None,
    environment: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    process = subprocess.Popen(
        list(command),
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        env=environment,
    )
    if process.stdin is None or process.stdout is None or process.stderr is None:
        process.kill()
        raise OSError("could not open Codex process streams")
    process.stdin.write(prompt)
    process.stdin.close()

    output: queue.Queue[tuple[str, str | None]] = queue.Queue()
    readers = (
        threading.Thread(
            target=_drain_stream,
            args=("stdout", process.stdout, output),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_stream,
            args=("stderr", process.stderr, output),
            daemon=True,
        ),
    )
    for reader in readers:
        reader.start()

    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    open_streams = {"stdout", "stderr"}
    deadline = time.monotonic() + timeout_seconds
    timed_out = False
    events_context = (
        events_path.open("w", encoding="utf-8") if events_path else nullcontext(None)
    )
    stderr_context = (
        stderr_path.open("w", encoding="utf-8") if stderr_path else nullcontext(None)
    )
    with events_context as events_file, stderr_context as stderr_file:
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
            if kind == "stdout":
                stdout_parts.append(line)
                if events_file:
                    events_file.write(line)
                    events_file.flush()
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    message = _event_progress(event)
                    if message:
                        _emit_progress(progress, message)
            else:
                stderr_parts.append(line)
                if stderr_file:
                    stderr_file.write(line)
                    stderr_file.flush()

        if not timed_out:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                return_code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True

        if timed_out:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            timeout_message = f"FlowFoundry timed out after {timeout_seconds}s\n"
            stderr_parts.append(timeout_message)
            if stderr_file:
                stderr_file.write(timeout_message)
                stderr_file.flush()
            return_code = 124

        for reader in readers:
            reader.join(timeout=1)
        while True:
            try:
                kind, line = output.get_nowait()
            except queue.Empty:
                break
            if line is None:
                continue
            if kind == "stdout":
                stdout_parts.append(line)
                if events_file:
                    events_file.write(line)
            else:
                stderr_parts.append(line)
                if stderr_file:
                    stderr_file.write(line)

    return return_code, "".join(stdout_parts), "".join(stderr_parts)


def _run_checks(
    root: Path,
    checks: Sequence[str],
    progress: ProgressCallback | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    environment = resolve_project_execution_environment(root)["env"]
    for check in checks:
        argv = shlex.split(check)
        if not argv:
            continue
        _emit_progress(progress, f"checking: {_compact_text(check)}")
        started = time.perf_counter()
        try:
            completed = subprocess.run(
                argv,
                cwd=root,
                text=True,
                capture_output=True,
                timeout=300,
                env=environment,
            )
            result = {
                "command": check,
                "exit_code": completed.returncode,
                "elapsed_seconds": round(time.perf_counter() - started, 3),
                "stdout_tail": completed.stdout[-4000:],
                "stderr_tail": completed.stderr[-4000:],
                "cwd": str(root),
                "source": "flowfoundry-check",
                "order": len(results) + 1,
                "status": "completed",
            }
            results.append(result)
            outcome = "passed" if completed.returncode == 0 else "failed"
            _emit_progress(
                progress,
                f"check {outcome} ({result['elapsed_seconds']}s): {_compact_text(check)}",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            result = {
                "command": check,
                "exit_code": None,
                "elapsed_seconds": round(time.perf_counter() - started, 3),
                "error": str(exc),
                "cwd": str(root),
                "source": "flowfoundry-check",
                "order": len(results) + 1,
                "status": "failed",
            }
            results.append(result)
            _emit_progress(
                progress,
                f"check error ({result['elapsed_seconds']}s): {_compact_text(check)}",
            )
    return results


_DEFAULT_WORKER_ROUTES = frozenset(
    item.route_id
    for item in PROVIDER_DESCRIPTORS
    if item.global_default or item.provider_id == "deepseek"
)


def _git_branch(root: Path) -> str | None:
    completed = subprocess.run(
        ["git", "branch", "--show-current"],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=20,
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def _requested_route_id(worker: str | None, execution_route: str | None) -> str | None:
    if execution_route:
        return execution_route
    if not worker:
        return None
    descriptor = descriptor_for_provider(worker) or descriptor_for_route(worker)
    return descriptor.route_id if descriptor else worker


def _route_command(
    route: ExecutionRoute,
    *,
    root: Path,
    permission_level: int,
    timeout_seconds: int,
    session_id: str | None,
) -> list[str]:
    resolved = resolve_route_executor(
        route,
        root=root,
        permission_level=permission_level,
        timeout_seconds=timeout_seconds,
        resume_session_id=session_id,
    )
    if resolved.builtin_codex:
        return _command(root, read_only=permission_level <= 1, thread_id=session_id)
    command = getattr(resolved.executor, "command", None)
    if callable(command):
        return list(command("<goal-prompt>"))
    return [resolved.executor_id, "<executor-adapter>"]


def _execute_route(
    route: ExecutionRoute,
    *,
    root: Path,
    prompt: str,
    permission_level: int,
    timeout_seconds: int,
    session_id: str | None,
    run_dir: Path,
    attempt: int,
    verbose: bool,
    progress: ProgressCallback | None,
    environment: dict[str, str],
) -> tuple[ExecutorResult, dict[str, Any], str, list[str]]:
    resolved = resolve_route_executor(
        route,
        root=root,
        permission_level=permission_level,
        timeout_seconds=timeout_seconds,
        resume_session_id=session_id,
        progress=progress,
    )
    if resolved.builtin_codex:
        command = _command(
            root,
            read_only=permission_level <= 1,
            thread_id=session_id,
        )
        suffix = "" if attempt == 1 else f"-{attempt}"
        return_code, stdout, stderr = _stream_executor(
            command,
            root=root,
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            events_path=run_dir / f"events{suffix}.jsonl" if verbose else None,
            stderr_path=run_dir / f"stderr{suffix}.log" if verbose else None,
            progress=progress,
            environment=environment,
        )
        _, parsed = _parse_events(stdout, cwd=root)
        result = ExecutorResult(
            status="completed" if return_code == 0 and parsed["final_message"] else "failed",
            output=parsed["final_message"],
            agent_response=parsed["final_message"],
            usage=parsed["usage"],
            evidence=tuple(parsed["commands"]),
            errors=((stderr[-4000:],) if stderr.strip() else ()),
            metadata={
                "return_code": return_code,
                "provider_session_id": parsed["thread_id"] or session_id,
            },
        )
        return result, parsed, stderr, command
    assert resolved.executor is not None
    result = resolved.executor.execute(
        ExecutorRequest(
            goal=prompt,
            context="",
            constraints=(
                "The Founder session permission ceiling is authoritative.",
                "Do not perform human-authorized external actions.",
            ),
        )
    )
    parsed = {
        "thread_id": None,
        "commands": list(result.evidence),
        "usage": result.usage,
        "final_message": result.agent_response,
    }
    return (
        result,
        parsed,
        "\n".join(result.errors),
        _route_command(
            route,
            root=root,
            permission_level=permission_level,
            timeout_seconds=timeout_seconds,
            session_id=session_id,
        ),
    )


def _route_public(route: ExecutionRoute) -> dict[str, Any]:
    descriptor = descriptor_for_route(route.route_id)
    return {
        "route_id": route.route_id,
        "provider": descriptor.provider_id if descriptor else route.legacy_provider,
        "runtime": route.runtime_id,
        "health": route.health,
        "execution_state": route.execution_state,
        "permission_ceiling": route.permission_ceiling,
        "quota": {
            "remaining_percent": route.quota.remaining,
            "quality": route.quota.quality,
            "reset_at": route.quota.reset_at,
            "observed_at": route.quota.observed_at,
        },
    }


def _handoff_prompt(base_prompt: str, handoff: dict[str, Any], acknowledgment: dict[str, Any]) -> str:
    return (
        base_prompt
        + "\n\nRUNTIME HANDOFF:\n"
        + json.dumps(
            {"envelope": handoff, "acknowledgment": acknowledgment},
            ensure_ascii=False,
            indent=2,
        )
        + "\nContinue the SAME goal from the current repository state. Use completed work, "
        "the current diff, and test state. Do not restart or re-read the entire project "
        "unless the handoff evidence is incomplete. Finish the task and run its tests.\n"
    )


def run_goal(
    goal: str,
    *,
    root: Path,
    runs_root: Path,
    read_only: bool = False,
    permission_level: int | str | None = None,
    resume: str | None = None,
    checks: Sequence[str] = (),
    timeout_seconds: int = 1800,
    dry_run: bool = False,
    verbose: bool = False,
    progress: ProgressCallback | None = None,
    responsible_worker: str | None = None,
    execution_route: str | None = None,
    inject_failure_after_worker: str | None = None,
    route_catalog: RouteCatalog | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run one goal through a verified ExecutionRoute and fail over in-place.

    ``route_catalog`` is an isolation seam for deterministic tests. Production
    callers leave it unset and always receive freshly collected provider state.
    The controlled failure hook is rejected unless the dogfood environment gate
    is explicit; it cannot consume or falsify provider quota.
    """

    clean_goal = goal.strip()
    if not clean_goal:
        raise ValueError("goal must not be empty")
    if inject_failure_after_worker:
        if os.environ.get("FLOWFOUNDRY_ENABLE_FAILURE_INJECTION") != "1":
            raise ValueError(
                "controlled failure injection requires "
                "FLOWFOUNDRY_ENABLE_FAILURE_INJECTION=1"
            )
        if inject_failure_after_worker not in FAILOVER_FAILURES:
            raise ValueError(
                "controlled failure must be one of: "
                + ", ".join(sorted(FAILOVER_FAILURES))
            )

    root = project_root(root)
    runs_root = runs_root.resolve()
    environment = resolve_project_execution_environment(root)
    previous = _read_previous(runs_root, resume) if resume else None
    if previous and Path(str(previous["project_root"])).resolve() != root:
        raise ValueError("a resumed run must use its original project root")

    context = build_goal_context(root, clean_goal)
    recorded_kind = (
        previous.get("selection", {}).get("task_kind")
        if isinstance(previous, dict) and isinstance(previous.get("selection"), dict)
        else None
    )
    selection = select_path(
        clean_goal,
        requested_capability=recorded_kind if isinstance(recorded_kind, str) else None,
    )
    ceiling = normalize_level(1 if read_only else permission_level)
    effective_permission = worker_level(ceiling, selection.task_kind.value)
    worker_read_only = effective_permission <= 1
    if worker_read_only and checks:
        raise ValueError("custom --check commands require workspace-write mode")

    authority = assess_authority(clean_goal)
    broker = broker_goal(
        goal=clean_goal,
        relevant_context=context.prompt_section(),
        capabilities=selection.required_capabilities,
        expected_result=selection.expected_result,
        verification_hint=selection.verification_hint,
        requested=selection.broker_requested,
    )
    authority_text = (
        "Prepare but do not perform these human-authorized actions: "
        + ", ".join(authority.human_actions)
        if authority.human_required
        else "No high-impact external action was requested."
    )
    prompt = (
        f"GOAL:\n{clean_goal}\n\n"
        f"CONTEXT:\n{context.prompt_section()}\n\n"
        f"CONSTRAINTS:\n{SAFETY_BOUNDARY}\n"
        f"DONE:\n{broker.decision.verification_hint or selection.verification_hint}\n"
        f"AUTHORITY:\n{authority_text}\n"
        f"CAPABILITY NOTE: {', '.join(broker.decision.selected_capabilities)}; "
        f"{broker.decision.reason}\n"
        "\nFINAL RESPONSE CONTRACT:\n"
        "Your final response is shown directly to the Founder as the responsible "
        "Agent's report. Give the substantive answer and do not reduce it to a "
        "generic completion sentence. Report conclusions and useful rationale, not "
        "hidden chain-of-thought. For coding work, when relevant, explain what you "
        "inspected, the root cause, what changed, important files and implementation "
        "choices, compact code or diff excerpts, exact commands/tests and outcomes, "
        "remaining limitations, and what the Founder should know next. Omit headings "
        "that do not fit the task. Run each outcome-specific acceptance command as a "
        "standalone executor command so FlowFoundry can capture its exit status.\n"
    )

    previous_route = None
    if previous:
        previous_route = previous.get("execution_route")
        if isinstance(previous_route, dict):
            previous_route = previous_route.get("route_id")
        if not previous_route:
            descriptor = descriptor_for_provider(str(previous.get("executor") or ""))
            previous_route = descriptor.route_id if descriptor else None
    requested_route_id = _requested_route_id(responsible_worker, execution_route)
    if previous_route:
        if requested_route_id and requested_route_id != previous_route:
            raise ValueError("a resumed run must use its current responsible route")
        requested_route_id = str(previous_route)

    if dry_run:
        catalog = route_catalog or default_route_catalog()
        route_id = requested_route_id or "codex-compat"
        route = catalog.routes.get(route_id)
        if route is None:
            raise ValueError(f"unknown execution route: {route_id}")
        previous_sessions = previous.get("session_references") if previous else {}
        previous_sessions = previous_sessions if isinstance(previous_sessions, dict) else {}
        descriptor = descriptor_for_route(route.route_id)
        session_id = previous_sessions.get(descriptor.provider_id) if descriptor else None
        if not session_id and previous:
            session_id = previous.get("thread_id") or previous.get("provider_session_id")
        command = _route_command(
            route,
            root=root,
            permission_level=effective_permission,
            timeout_seconds=timeout_seconds,
            session_id=str(session_id) if session_id else None,
        )
        return 0, {
            "status": "dry_run",
            "goal": clean_goal,
            "project_root": str(root),
            "executor": descriptor.executor_id if descriptor else route.legacy_provider,
            "responsible_agent": descriptor.display_name if descriptor else route.route_id,
            "execution_route": _route_public(route),
            "sandbox": "read-only" if worker_read_only else "workspace-write",
            "resume_of": resume,
            "command": command,
            "selection": {
                "task_kind": selection.task_kind.value,
                "capabilities": list(broker.decision.selected_capabilities),
                "reason": "explicit dry-run route" if requested_route_id else "default dry-run route",
                "broker": broker.status,
                "session_permission_ceiling": ceiling,
                "effective_permission": effective_permission,
            },
            "relevant_decisions": [decision.id for decision in context.decisions],
            "human_actions": list(authority.human_actions),
        }

    run_id = f"goal-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{token_hex(3)}"
    run_dir = runs_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    started_at = utc_now()
    started = time.perf_counter()
    before_status = _git_status(root)
    before_head = _git_head(root)
    before_dirty = _workspace_baseline(root, before_status)

    def refresh_routes() -> tuple[RouteCatalog, list[dict[str, Any]]]:
        if route_catalog is not None:
            return route_catalog, []
        return build_live_route_catalog(root)

    catalog, provider_cards = refresh_routes()
    team_state = load_team_state(root) or {}
    cooldowns = team_state.get("cooldowns")
    cooldowns = cooldowns if isinstance(cooldowns, dict) else {}
    needed_tools = (
        ("read_project",)
        if worker_read_only
        else ("read_project", "edit_files", "shell", "tests")
    )
    selection_reason = ""
    if requested_route_id:
        route = catalog.routes.get(requested_route_id)
        if route is None:
            raise ValueError(f"unknown execution route: {requested_route_id}")
        if not route.worker_verified:
            selected_route = None
            selection_reason = (
                f"explicit route {route.route_id} is not Worker eligible: "
                f"health={route.health}, execution_state={route.execution_state}"
            )
        elif route.permission_ceiling < effective_permission:
            selected_route = None
            selection_reason = "explicit route permission ceiling is too low"
        else:
            runtime = catalog.runtimes.get(route.runtime_id or "")
            missing = set(needed_tools) - set(runtime.capabilities if runtime else ())
            selected_route = route if not missing else None
            selection_reason = (
                "explicit verified execution route"
                if not missing
                else "explicit route lacks required tools: " + ", ".join(sorted(missing))
            )
    else:
        selected_route, selection_reason = select_execution_route(
            catalog,
            now=datetime.now(timezone.utc),
            allowed_route_ids=_DEFAULT_WORKER_ROUTES,
            needed_capabilities=tuple(broker.decision.selected_capabilities),
            required_tools=needed_tools,
            required_permission=effective_permission,
            cooldowns=cooldowns,
        )

    if selected_route is None:
        route = catalog.routes.get(requested_route_id or "")
        blocked_provider = descriptor_for_route(route.route_id) if route else None
        health = route.health if route else "PROVIDER_UNAVAILABLE"
        result = {
            "schema_version": 5,
            "run_id": run_id,
            "goal": clean_goal,
            "project_root": str(root),
            "executor": blocked_provider.executor_id if blocked_provider else None,
            "responsible_agent": blocked_provider.display_name if blocked_provider else "Unassigned",
            "execution_route": _route_public(route) if route else None,
            "sandbox": "read-only" if worker_read_only else "workspace-write",
            "status": "UNKNOWN",
            "execution_status": "blocked_external",
            "verification": {
                "status": "UNKNOWN",
                "evidence": [{
                    "kind": "route_selection",
                    "error_class": health,
                    "message": selection_reason,
                    "timestamp": utc_now(),
                }],
                "needs_user": "No verified Worker route currently satisfies this goal.",
            },
            "return_code": 69,
            "thread_id": None,
            "provider_session_id": None,
            "session_references": {},
            "resume_of": resume,
            "started_at": started_at,
            "finished_at": utc_now(),
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "agent_response": "",
            "result": "",
            "final_message": "",
            "provider_health": {"health": health, "retryable": False},
            "quota": _route_public(route)["quota"] if route else {"quality": "UNKNOWN"},
            "selection": {
                "task_kind": selection.task_kind.value,
                "capabilities": list(broker.decision.selected_capabilities),
                "reason": selection_reason,
                "broker_status": broker.status,
                "broker_used": broker.used,
                "broker_reason": broker.reason,
                "needs_second_opinion": broker.decision.needs_second_opinion,
                "session_permission_ceiling": ceiling,
                "effective_permission": effective_permission,
                "provider_eligible": False,
            },
            "context": {"instruction_files": list(context.instruction_files), "decisions": []},
            "changes": {"paths": [], "diff": "", "diff_truncated": False, "candidate_not_truth": False},
            "human": {
                "decision_required": authority.human_required,
                "actions": list(authority.human_actions),
                "needs_you": "Choose or authenticate a verified Worker route.",
            },
            "worker_history": [],
            "active_specialists": [],
            "evidence": {"result": "result.json", "worker_commands": [], "flowfoundry_checks": []},
        }
        (run_dir / "result.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return 2, result

    previous_sessions = previous.get("session_references") if previous else {}
    session_references = dict(previous_sessions) if isinstance(previous_sessions, dict) else {}
    initial_descriptor = descriptor_for_route(selected_route.route_id)
    initial_provider = initial_descriptor.provider_id if initial_descriptor else selected_route.legacy_provider
    resume_session = session_references.get(str(initial_provider))
    if not resume_session and previous:
        resume_session = previous.get("thread_id") or previous.get("provider_session_id")

    first_prompt = prompt
    if inject_failure_after_worker:
        first_prompt += (
            "\n\nCONTROLLED DOGFOOD PHASE A:\n"
            "Complete one real, bounded partial step that advances the goal, persist the "
            "edit in the repository, and report exactly what is left. Do not finish the "
            "whole goal and do not run the final acceptance test; the runtime will exercise "
            "a controlled provider handoff after this response.\n"
        )

    current_route = selected_route
    executor_result, parsed, stderr, command = _execute_route(
        current_route,
        root=root,
        prompt=first_prompt,
        permission_level=effective_permission,
        timeout_seconds=timeout_seconds,
        session_id=str(resume_session) if resume_session else None,
        run_dir=run_dir,
        attempt=1,
        verbose=verbose,
        progress=progress,
        environment=environment["env"],
    )
    current_descriptor = descriptor_for_route(current_route.route_id)
    current_provider = current_descriptor.provider_id if current_descriptor else current_route.legacy_provider
    current_session = executor_result.metadata.get("provider_session_id")
    if current_session and current_provider:
        session_references[str(current_provider)] = str(current_session)
    runtime_failure = (
        inject_failure_after_worker
        if inject_failure_after_worker
        else classify_executor_failure(executor_result)
    )
    worker_history: list[dict[str, Any]] = [{
        "attempt": 1,
        **_route_public(current_route),
        "status": "failed" if runtime_failure else executor_result.status,
        "failure_class": runtime_failure,
        "session_reference": current_session,
        "command": command,
        "evidence_count": len(executor_result.evidence),
        "event_count": executor_result.metadata.get("raw_event_count"),
        "controlled_failure": bool(inject_failure_after_worker),
        "session_permission_ceiling": ceiling,
    }]
    all_worker_evidence = list(executor_result.evidence)
    all_tool_events = list(executor_result.metadata.get("tool_events") or [])
    handoff_result = None
    previous_worker = None

    if runtime_failure in FAILOVER_FAILURES:
        _emit_progress(progress, f"{runtime_failure}: refreshing routes for automatic handoff")
        partial_status = _git_status(root)
        partial_head = _git_head(root)
        partial_paths, _, _ = _repository_changes(
            root,
            before_status=before_status,
            before_head=before_head,
            before_dirty=before_dirty,
            after_status=partial_status,
            after_head=partial_head,
        )
        refreshed_catalog, provider_cards = refresh_routes()
        refreshed_outgoing = refreshed_catalog.routes.get(current_route.route_id, current_route)
        failed_route = replace(
            refreshed_outgoing,
            health=runtime_failure,
            last_verified=utc_now(),
        )
        outgoing_state = replace(
            route_to_runtime_state(failed_route, refreshed_catalog),
            session_id=str(current_session) if current_session else None,
        )
        candidate_routes = [
            item
            for item in refreshed_catalog.routes.values()
            if item.route_id in _DEFAULT_WORKER_ROUTES
            and item.route_id != current_route.route_id
            and item.worker_verified
            and item.permission_ceiling >= effective_permission
            and needed_tools
            and set(needed_tools).issubset(
                set(refreshed_catalog.runtimes[item.runtime_id].capabilities)
            )
        ]
        candidate_states = [route_to_runtime_state(item, refreshed_catalog) for item in candidate_routes]
        handoff_result = transfer_commander(
            outgoing=outgoing_state,
            candidates=candidate_states,
            goal=clean_goal,
            current_phase="implementation",
            completed=[
                {
                    "worker": current_route.route_id,
                    "response": executor_result.agent_response[-2000:],
                    "files": partial_paths,
                }
            ],
            next_action="Continue from the existing diff, finish the goal, and run acceptance tests.",
            repo_state={
                "branch": _git_branch(root),
                "head": partial_head,
                "dirty_files": [item[3:] for item in partial_status if len(item) >= 4],
                "relevant_commits": [],
            },
            active_files=partial_paths,
            test_state={"PASS": [], "FAIL": [], "NOT_RUN": list(checks) or ["final acceptance"]},
            decisions=[decision.id for decision in context.decisions],
            do_not_reopen=["Founder session permission ceiling", "completed partial work"],
            blockers=[runtime_failure],
            specialists=[],
            evidence={
                "outgoing_commands": list(executor_result.evidence),
                "partial_files": partial_paths,
                "controlled_failure": bool(inject_failure_after_worker),
            },
            permission_ceiling=ceiling,
            external_boundaries=list(authority.human_actions),
            now=datetime.now(timezone.utc),
            cooldowns=cooldowns,
            needed_capabilities=tuple(broker.decision.selected_capabilities),
            root=root,
            run_id=run_id,
        )
        if handoff_result.envelope and handoff_result.acknowledgment:
            incoming_info = handoff_result.envelope.get("incoming_worker") or {}
            incoming_route_id = str(incoming_info.get("route") or "")
            incoming_route = refreshed_catalog.routes.get(incoming_route_id)
            if incoming_route is not None:
                previous_worker = _route_public(current_route) | {
                    "failure_class": runtime_failure,
                    "session_reference": current_session,
                }
                incoming_descriptor = descriptor_for_route(incoming_route.route_id)
                incoming_provider = (
                    incoming_descriptor.provider_id
                    if incoming_descriptor
                    else incoming_route.legacy_provider
                )
                incoming_session = session_references.get(str(incoming_provider))
                handoff_prompt = _handoff_prompt(
                    prompt,
                    handoff_result.envelope,
                    handoff_result.acknowledgment,
                )
                _emit_progress(
                    progress,
                    f"handoff {current_route.route_id} -> {incoming_route.route_id}",
                )
                current_route = incoming_route
                executor_result, parsed, stderr, command = _execute_route(
                    current_route,
                    root=root,
                    prompt=handoff_prompt,
                    permission_level=effective_permission,
                    timeout_seconds=timeout_seconds,
                    session_id=str(incoming_session) if incoming_session else None,
                    run_dir=run_dir,
                    attempt=2,
                    verbose=verbose,
                    progress=progress,
                    environment=environment["env"],
                )
                current_descriptor = descriptor_for_route(current_route.route_id)
                current_provider = (
                    current_descriptor.provider_id
                    if current_descriptor
                    else current_route.legacy_provider
                )
                current_session = executor_result.metadata.get("provider_session_id")
                if current_session and current_provider:
                    session_references[str(current_provider)] = str(current_session)
                runtime_failure = classify_executor_failure(executor_result)
                all_worker_evidence.extend(executor_result.evidence)
                all_tool_events.extend(executor_result.metadata.get("tool_events") or [])
                worker_history.append({
                    "attempt": 2,
                    **_route_public(current_route),
                    "status": "failed" if runtime_failure else executor_result.status,
                    "failure_class": runtime_failure,
                    "session_reference": current_session,
                    "command": command,
                    "evidence_count": len(executor_result.evidence),
                    "event_count": executor_result.metadata.get("raw_event_count"),
                    "continued_same_goal": True,
                    "session_permission_ceiling": ceiling,
                })

    elapsed = round(time.perf_counter() - started, 3)
    after_status = _git_status(root)
    after_head = _git_head(root)
    changed_paths, change_diff, diff_truncated = _repository_changes(
        root,
        before_status=before_status,
        before_head=before_head,
        before_dirty=before_dirty,
        after_status=after_status,
        after_head=after_head,
    )
    flowfoundry_checks = _run_checks(root, ("git diff --check", *checks), progress=progress)
    return_code = int(executor_result.metadata.get("return_code", 0 if executor_result.status == "completed" else 1))
    executor_succeeded = bool(
        runtime_failure is None
        and return_code == 0
        and executor_result.agent_response
    )
    combined_result = ExecutorResult(
        status=executor_result.status,
        output=executor_result.output,
        agent_response=executor_result.agent_response,
        usage=executor_result.usage,
        evidence=tuple(all_worker_evidence),
        errors=executor_result.errors,
        metadata=executor_result.metadata,
    )
    evaluation = evaluate_result(
        task_kind=selection.task_kind,
        executor_succeeded=executor_succeeded,
        output=combined_result.agent_response,
        commands=combined_result.evidence,
        checks=flowfoundry_checks,
        changed_paths=changed_paths,
        goal=clean_goal,
    )
    human_need = (
        "Human approval is required for: " + ", ".join(authority.human_actions)
        if authority.human_required
        else evaluation.needs_user
    )
    final_descriptor = descriptor_for_route(current_route.route_id)
    final_executor = final_descriptor.executor_id if final_descriptor else current_route.legacy_provider
    result = {
        "schema_version": 5,
        "run_id": run_id,
        "goal": clean_goal,
        "project_root": str(root),
        "executor": final_executor,
        "responsible_agent": final_descriptor.display_name if final_descriptor else current_route.route_id,
        "execution_route": _route_public(current_route),
        "previous_worker": previous_worker,
        "transfer_reason": handoff_result.reason if handoff_result else None,
        "handoff": handoff_result.to_dict() if handoff_result else None,
        "sandbox": "read-only" if worker_read_only else "workspace-write",
        "status": evaluation.status.value,
        "execution_status": "completed" if executor_succeeded else "failed",
        "failure_class": runtime_failure,
        "verification": evaluation.to_dict(),
        "return_code": return_code,
        "thread_id": session_references.get("codex"),
        "provider_session_id": current_session,
        "session_references": session_references,
        "resume_of": resume,
        "started_at": started_at,
        "finished_at": utc_now(),
        "elapsed_seconds": elapsed,
        "agent_response": combined_result.agent_response,
        "result": combined_result.agent_response,
        "final_message": combined_result.agent_response,
        "usage": combined_result.usage,
        "provider_health": combined_result.metadata.get("provider_health"),
        "quota": _route_public(current_route)["quota"],
        "selection": {
            "task_kind": selection.task_kind.value,
            "capabilities": list(broker.decision.selected_capabilities),
            "reason": selection_reason,
            "broker_status": broker.status,
            "broker_used": broker.used,
            "broker_reason": broker.reason,
            "needs_second_opinion": broker.decision.needs_second_opinion,
            "session_permission_ceiling": ceiling,
            "effective_permission": effective_permission,
            "provider_eligible": True,
        },
        "context": {
            "instruction_files": list(context.instruction_files),
            "decisions": [
                {"id": decision.id, "status": decision.status, "provenance": decision.provenance}
                for decision in context.decisions
            ],
        },
        "changes": {
            "paths": changed_paths,
            "diff": change_diff,
            "diff_truncated": diff_truncated,
            "candidate_not_truth": bool(changed_paths and not worker_read_only),
        },
        "human": {
            "decision_required": authority.human_required,
            "actions": list(authority.human_actions),
            "needs_you": human_need,
        },
        "worker_history": worker_history,
        "active_specialists": [],
        "provider_cards_observed": len(provider_cards),
        "evidence": {
            "result": "result.json",
            "worker_commands": list(combined_result.evidence),
            "flowfoundry_checks": flowfoundry_checks,
            "provider_tool_events": all_tool_events,
            "handoff": handoff_result.path if handoff_result else None,
        },
    }
    if verbose:
        result["debug"] = {
            "events": "events.jsonl",
            "stderr": "stderr.log",
            "commands": list(combined_result.evidence),
            "working_tree_before": before_status,
            "working_tree_after": after_status,
            "stderr_tail": stderr[-4000:],
        }
    (run_dir / "result.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return (1 if evaluation.status.value == "FAIL" else 0), result
