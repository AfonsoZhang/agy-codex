#!/usr/bin/env python3
"""Headless & asynchronous CLI runner for orchestrating OpenAI Codex CLI from Antigravity.

Key capabilities:
  1. Explicit sandbox enforcement (`read-only` or `workspace-write`), never inheriting
     `danger-full-access` implicitly from `~/.codex/config.toml`.
  2. File/stdin UTF-8 prompt delivery (`--spec`) + `.codex-tasks/<task-id>-summary.md` output,
     automatically excluding `.codex-tasks/` in `.git/info/exclude`.
  3. Exact UUID thread persistence in `~/.codex/state/codex-exec/threads/<id>.json`
     (shared with `agy-codex-mcp`; `resume --last` is forbidden).
  4. Two non-blocking async execution patterns:
     - Antigravity reactive background task: launch `run` / `reply` via `run_command` with
       `WaitMsBeforeAsync: 500` so Antigravity wakes automatically on completion.
     - Detached async daemon (`--async`): spawns an independent background worker immediately,
       returning `job_id` for `poll`, `wait`, or `cancel` (also inspectable via MCP `codex-status`).
  5. Native `codex exec --worktree` isolation (`diff-worktree`, `apply-worktree`, `clean-worktree`)
     for parallel `workspace-write` slices.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from agy_codex_register import _ensure_git_exclude
from agy_codex_sessions import THREAD_ID_RE, project_sessions, session_cwd


CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).resolve()
STATE_DIR = Path(
    os.environ.get("CODEX_EXEC_STATE_DIR", str(CODEX_HOME / "state" / "codex-exec"))
).resolve()

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
TASK_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
VALID_SANDBOXES = ("read-only", "workspace-write")

WRITE_GUARDRAIL = """

---
[Execution & Boundary Guardrails]
- Stay strictly within the files/modules and requirements specified above.
- NEVER run `git commit`, `git push`, `git tag`, `git reset --hard`, or `git checkout --`. Leave all edits uncommitted in the working tree for independent host review.
- Do not dump entire source files or multi-hundred-line command logs into your final reply. Report concisely: (1) changed/created files, (2) root cause or key design choices, (3) verification commands executed and exit statuses, (4) remaining risks or edge cases.
"""

REVIEW_GUARDRAIL = """

---
[Independent Audit & Review Guardrails]
- Operate strictly read-only. Do not modify workspace files.
- Anchor every finding in exact file paths, line numbers or symbol identifiers, and verifiable evidence from the codebase or artifacts.
- Separate confirmed bugs, regressions, security issues, or edge-case gaps from unverified hypotheses. Never fabricate test outputs or assume unverified runtime behavior.
- Group findings by severity (`Critical`, `Major`, `Minor`) and state the minimal justified fix for each.
"""

PAPER_REVIEW_GUARDRAIL = """

---
[Independent Audit & Review Guardrails]
- Operate strictly read-only. Do not modify workspace files.
- Anchor every finding in exact file paths, line numbers or section/table/equation identifiers, and verifiable evidence from the artifacts.
- Separate confirmed defects/gaps from unverified hypotheses. Do not invent missing experimental numbers or assume unstated claims.
- Group findings by severity (`Critical`, `Major`, `Minor`) and state the minimal justified fix for each.
"""


def _threads_dir() -> Path:
    return STATE_DIR / "threads"


def _jobs_dir() -> Path:
    return STATE_DIR / "jobs"


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def _atomic_write_json(target: Path, data: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    tmp.replace(target)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    raise ValueError(f"unsupported config value: {value!r}")


def config_flags(config: Optional[Dict[str, Any]], prefix: str = "") -> List[str]:
    flags: List[str] = []
    for key, value in (config or {}).items():
        dotted = f"{prefix}{key}"
        if isinstance(value, dict):
            flags.extend(config_flags(value, dotted + "."))
        else:
            flags.extend(["-c", f"{dotted}={toml_value(value)}"])
    return flags


def thread_file(thread_id: str) -> Path:
    return _threads_dir() / f"{thread_id}.json"


def job_file(job_id: str) -> Path:
    return _jobs_dir() / f"{job_id}.json"


def remember_thread(thread_id: str, data: Dict[str, Any]) -> None:
    if not THREAD_ID_RE.match(thread_id):
        return
    payload = dict(data)
    payload.setdefault("updated_at", _utc_now())
    _atomic_write_json(thread_file(thread_id), payload)


def resolve_session_cwd(thread_id: str) -> Optional[str]:
    return session_cwd(CODEX_HOME, thread_id)


def recall_thread(thread_id: str) -> Dict[str, Any]:
    if not THREAD_ID_RE.match(thread_id):
        raise SystemExit(f"ERROR: invalid thread_id {thread_id!r}")
    p = thread_file(thread_id)
    if p.exists():
        with p.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    meta_cwd = resolve_session_cwd(thread_id)
    if meta_cwd:
        return {"cwd": meta_cwd, "origin_cwd": meta_cwd, "sandbox": "read-only", "config": {}}
    raise SystemExit(f"ERROR: thread state not found for {thread_id} in {_threads_dir()}")


def _pid_alive(pid: Optional[int]) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pid(pid: Optional[int]) -> None:
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.05)
    if os.name != "nt":
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def save_job(job_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(data)
    payload["updated_at"] = _utc_now()
    _atomic_write_json(job_file(job_id), payload)
    return payload


def load_job(job_id: str, *, reconcile: bool = True) -> Optional[Dict[str, Any]]:
    if not JOB_ID_RE.match(job_id):
        return None
    p = job_file(job_id)
    if not p.exists():
        return None
    try:
        with p.open(encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
    except (OSError, ValueError):
        return None
    if reconcile and data.get("status") in ("queued", "running"):
        child_pid = data.get("child_pid")
        owner_pid = data.get("pid")
        # Give freshly queued jobs a brief window before declaring owner dead
        age = max(0.0, time.time() - (_parse_iso(data.get("created_at")) or time.time()))
        if age > 1.0 and not _pid_alive(child_pid) and not _pid_alive(owner_pid):
            data = dict(data)
            data["status"] = "failed"
            data["error"] = data.get("error") or "worker process terminated before completing turn"
            data["completed_at"] = _utc_now()
            data = save_job(job_id, data)
    return data


def list_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    jdir = _jobs_dir()
    if not jdir.is_dir():
        return []
    files = sorted(
        (p for p in jdir.glob("*.json") if not p.name.endswith(".tmp")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    out: List[Dict[str, Any]] = []
    for p in files[: max(1, min(limit, 200))]:
        rec = load_job(p.stem)
        if rec is not None:
            out.append(rec)
    return out


def ensure_git_exclude(cwd: Path, entry: str = ".codex-tasks/") -> None:
    try:
        _ensure_git_exclude(cwd, entry)
    except OSError:
        pass


def load_reviewer_defaults(cwd: Path, tier: str = "deep") -> Tuple[Optional[str], Optional[str]]:
    """Use environment overrides and the first readable reviewer config object."""
    def env_default(key: str) -> Optional[str]:
        return os.getenv("AGY_CODEX_" + key, "").strip() or os.getenv("REVIEWER_" + key, "").strip() or None

    effort_key = "effort_regular" if tier == "regular" else "effort_deep"

    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    candidates = (
        cwd / ".agy-codex.json",
        cwd / ".agents" / "agy-codex.json",
        config_home / "agy-codex" / "config.json",
        cwd / ".tools" / "reviewer.json",
    )
    model = env_default("MODEL")
    effort = env_default(effort_key.upper())
    for path in candidates:
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(config, dict):
            cfg_model = config.get("model")
            cfg_effort = config.get(effort_key)
            if isinstance(cfg_model, str):
                model = model or cfg_model.strip() or None
            if isinstance(cfg_effort, str) and cfg_effort.strip() in VALID_EFFORTS:
                effort = effort or cfg_effort.strip()
            break
    return model, effort


def read_prompt_source(spec: Optional[str], prompt: Optional[str]) -> str:
    if spec:
        p = Path(spec).expanduser()
        if not p.exists():
            raise SystemExit(f"ERROR: spec file does not exist: {p}")
        text = p.read_text(encoding="utf-8")
        if prompt:
            text = prompt.rstrip() + "\n\n" + text
    elif prompt is not None:
        text = prompt
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise SystemExit("ERROR: provide --spec <file>, --prompt <text>, or pipe prompt via stdin")
    if not text.strip():
        raise SystemExit("ERROR: prompt content is empty")
    return text


def job_prompt(args: argparse.Namespace, sandbox: str, profile: str) -> str:
    prompt = read_prompt_source(args.spec, args.prompt)
    if args.no_guardrail:
        return prompt
    guardrail = PAPER_REVIEW_GUARDRAIL if profile == "paper" else REVIEW_GUARDRAIL
    if sandbox == "workspace-write":
        guardrail = WRITE_GUARDRAIL
    return prompt.rstrip() + guardrail


def reserve_summary(tasks_dir: Path, task_id: str) -> Path:
    path = tasks_dir / f"{task_id}-summary.md"
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        path = tasks_dir / f"{task_id}-{uuid.uuid4().hex}-summary.md"
        path.touch(mode=0o600, exist_ok=False)
    return path


def sanitize_task_id(raw: Optional[str], prefix: str) -> str:
    if raw:
        cleaned = TASK_ID_RE.sub("-", raw.strip()).strip("-")
        if cleaned:
            return cleaned[:80]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{prefix}-{os.getpid()}"


def format_tokens(usage: Optional[Dict[str, Any]]) -> str:
    if not usage:
        return "n/a"
    return (
        f"in={usage.get('input_tokens', 0)} (cached={usage.get('cached_input_tokens', 0)}), "
        f"out={usage.get('output_tokens', 0)}"
    )


def execute_codex(
    argv: List[str],
    full_prompt: str,
    run_cwd: Path,
    summary_path: Path,
    on_proc_start: Optional[Callable[[subprocess.Popen], None]] = None,
    on_event: Optional[Callable[[Dict[str, Any], Optional[str], str, Dict[str, Any]], None]] = None,
) -> Tuple[Optional[str], str, Dict[str, Any], Optional[str]]:
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": str(run_cwd),
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except OSError as exc:
        return None, "", {}, f"Failed to start {argv[0]}: {exc}"

    if on_proc_start is not None:
        on_proc_start(proc)

    stderr_chunks: List[bytes] = []

    def drain_stderr() -> None:
        assert proc.stderr is not None
        for chunk in iter(proc.stderr.readline, b""):
            stderr_chunks.append(chunk)

    def feed_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(full_prompt.encode("utf-8"))
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    t_err = threading.Thread(target=drain_stderr, daemon=True)
    t_in = threading.Thread(target=feed_stdin, daemon=True)
    t_err.start()
    t_in.start()

    thread_id: Optional[str] = None
    last_message = ""
    usage: Dict[str, Any] = {}
    completed = False
    failed = False
    err_msg: Optional[str] = None

    assert proc.stdout is not None
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = ev.get("type", "")
            if etype == "thread.started":
                thread_id = ev.get("thread_id") or thread_id
            elif etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message":
                    last_message = item.get("text", "") or last_message
            elif etype == "turn.completed":
                completed = True
                usage = ev.get("usage") or usage
            elif etype == "turn.failed":
                failed = True
                err_msg = (ev.get("error") or {}).get("message") or err_msg or "turn failed"
            elif etype == "error" and not failed:
                err_msg = ev.get("message") or err_msg
            if on_event is not None:
                on_event(ev, thread_id, last_message, usage)
    finally:
        proc.wait()
        t_err.join()
        t_in.join()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if summary_path.exists() and summary_path.stat().st_size:
        file_msg = summary_path.read_text(encoding="utf-8", errors="replace").strip()
        if file_msg:
            last_message = file_msg
    elif last_message:
        summary_path.write_text(last_message + "\n", encoding="utf-8")

    if failed:
        return thread_id, last_message, usage, err_msg or "Codex turn failed"
    if completed:
        return thread_id, last_message, usage, None
    stderr_tail = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()[-2000:]
    return (
        thread_id,
        last_message,
        usage,
        err_msg or f"codex exec exited with code {proc.returncode}" + (f"\n{stderr_tail}" if stderr_tail else ""),
    )


def receipt_fields(rec: Dict[str, Any], *, include_job_id: bool = False) -> Dict[str, Any]:
    status = rec["status"]
    path = rec.get("summary_file")
    if status in ("error", "failed", "cancelled"):
        # The job record also exists when Codex failed before producing an answer.
        path = str(job_file(rec["job_id"]))
    fields = {"status": status, "thread_id": rec.get("thread_id"), "summary_file": path}
    if include_job_id or status in ("queued", "running"):
        fields["job_id"] = rec["job_id"]
    return fields


def print_receipt(rec: Dict[str, Any], *, detached: bool = False) -> None:
    print("=== CODEX_ASYNC_RECEIPT ===" if detached else "=== CODEX_WORKER_RECEIPT ===")
    for key, value in receipt_fields(rec, include_job_id=detached).items():
        print(f"{key}: {value if value is not None else '-'}")


def _run_job_record(job_id: str, record: Dict[str, Any], full_prompt: str) -> Tuple[Dict[str, Any], int]:
    """Execute a prepared job record in the current process and persist live state."""
    argv: List[str] = list(record["argv"])
    origin_cwd = Path(record["origin_cwd"])
    run_cwd = Path(record["actual_cwd"])
    summary_file = Path(record["summary_file"])
    events_file = Path(record["events_file"])
    worktree = bool(record.get("worktree", False))
    resume_thread: Optional[str] = record.get("resume_thread")

    record["pid"] = os.getpid()
    record["status"] = "running"
    record = save_job(job_id, record)

    def _on_proc_start(proc: subprocess.Popen) -> None:
        record["child_pid"] = proc.pid
        save_job(job_id, record)

    def _on_event(ev: Dict[str, Any], tid: Optional[str], msg: str, usage: Dict[str, Any]) -> None:
        etype = ev.get("type", "")
        record["event_count"] = int(record.get("event_count", 0)) + 1
        record["last_event"] = etype or record.get("last_event")
        try:
            events_file.parent.mkdir(parents=True, exist_ok=True)
            with events_file.open("a", encoding="utf-8") as efh:
                efh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError:
            pass
        if tid and tid != record.get("thread_id"):
            record["thread_id"] = tid
            if worktree:
                resolved = resolve_session_cwd(tid)
                if resolved:
                    record["actual_cwd"] = resolved
            remember_thread(tid, {
                "model": record.get("model"),
                "config": record.get("config") or {},
                "sandbox": record["sandbox"],
                "cwd": record["actual_cwd"],
                "origin_cwd": str(origin_cwd),
                "worktree": worktree,
                "mode": record.get("mode"),
                "profile": record.get("profile", "code"),
                "task_id": record["task_id"],
                "summary_file": str(summary_file),
            })
        if msg:
            record["last_message"] = msg
        if usage:
            record["usage"] = usage
        save_job(job_id, record)

    thread_id, last_msg, usage, error = execute_codex(
        argv, full_prompt, run_cwd, summary_file, on_proc_start=_on_proc_start, on_event=_on_event
    )
    final_tid = thread_id or resume_thread
    actual_cwd = record["actual_cwd"]
    if final_tid and worktree:
        resolved = resolve_session_cwd(final_tid)
        if resolved:
            actual_cwd = resolved

    if final_tid and THREAD_ID_RE.match(final_tid):
        remember_thread(final_tid, {
            "model": record.get("model"),
            "config": record.get("config") or {},
            "sandbox": record["sandbox"],
            "cwd": actual_cwd,
            "origin_cwd": str(origin_cwd),
            "worktree": worktree,
            "mode": record.get("mode"),
            "profile": record.get("profile", "code"),
            "task_id": record["task_id"],
            "summary_file": str(summary_file),
        })

    # Reload in case an external `cancel` command marked this job cancelled
    latest = load_job(job_id) or {}
    was_cancelled = latest.get("status") == "cancelled"

    record["thread_id"] = final_tid
    record["actual_cwd"] = actual_cwd
    record["last_message"] = last_msg
    record["usage"] = usage
    record["completed_at"] = _utc_now()
    if was_cancelled:
        record["status"] = "cancelled"
        record["error"] = latest.get("error") or "cancelled by client"
    elif error:
        record["status"] = "failed"
        record["error"] = error
    else:
        record["status"] = "completed"
        record["error"] = None
    record = save_job(job_id, record)

    tasks_dir = origin_cwd / ".codex-tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    receipt = {
        "status": "error" if record["status"] in ("failed", "cancelled") else "ok",
        "job_id": job_id,
        "thread_id": final_tid,
        "task_id": record["task_id"],
        "mode": record.get("mode"),
        "sandbox": record["sandbox"],
        "model": record.get("model") or "(config.toml default)",
        "effort": (record.get("config") or {}).get("model_reasoning_effort") or "(config.toml default)",
        "worktree": worktree,
        "origin_cwd": str(origin_cwd),
        "actual_cwd": actual_cwd,
        "summary_file": str(summary_file),
        "tokens": format_tokens(usage),
    }
    (tasks_dir / f"{record['task_id']}-meta.json").write_text(
        json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return record, (1 if record["status"] in ("failed", "cancelled") else 0)


def _spawn_detached_job(job_id: str, record: Dict[str, Any], full_prompt: str, startup_wait: float) -> int:
    jdir = _jobs_dir()
    jdir.mkdir(parents=True, exist_ok=True)
    prompt_path = jdir / f"{job_id}.prompt.txt"
    log_path = jdir / f"{job_id}.worker.log"
    # Publish ownership before creating files that GC could see as orphans.
    save_job(job_id, record)
    fd = os.open(str(prompt_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as pfh:
        pfh.write(full_prompt)

    record["prompt_file"] = str(prompt_path)
    record["worker_log"] = str(log_path)
    record["status"] = "queued"

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "close_fds": True,
        "cwd": record["origin_cwd"],
        "env": dict(
            os.environ, CODEX_BIN=CODEX_BIN, CODEX_HOME=str(CODEX_HOME),
            CODEX_EXEC_STATE_DIR=str(STATE_DIR),
        ),
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    with log_path.open("a", encoding="utf-8") as lfh:
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "_worker"],
            stdout=lfh,
            stderr=lfh,
            **popen_kwargs,
        )

    # Publish the worker PID before handing off the job. The launcher never
    # writes the job record again once the worker can start updating it.
    assert proc.stdin is not None
    with proc.stdin:
        record["pid"] = proc.pid
        save_job(job_id, record)
        proc.stdin.write((job_id + "\n").encode("ascii"))

    origin_tasks = Path(record["origin_cwd"]) / ".codex-tasks"
    origin_tasks.mkdir(parents=True, exist_ok=True)
    (origin_tasks / f"{record['task_id']}-job.json").write_text(
        json.dumps({"job_id": job_id, "task_id": record["task_id"], "job_file": str(job_file(job_id))}, indent=2) + "\n",
        encoding="utf-8",
    )

    deadline = time.monotonic() + max(0.0, startup_wait)
    snap = load_job(job_id) or record
    while time.monotonic() < deadline:
        snap = load_job(job_id) or snap
        if snap.get("thread_id") or snap.get("status") in ("completed", "failed", "cancelled"):
            break
        time.sleep(0.03)

    print_receipt(snap, detached=True)
    return 1 if snap.get("status") in ("failed", "cancelled") else 0


def _new_job_id() -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"job-{stamp}-{uuid.uuid4().hex[:8]}"


def cmd_worker(args: argparse.Namespace) -> int:
    job_id = (args.job_id or sys.stdin.readline()).strip()
    rec = load_job(job_id)
    if rec is None:
        raise SystemExit(f"ERROR: async job record not found: {job_id}")
    prompt_path = Path(rec.get("prompt_file") or "")
    if not prompt_path.is_file():
        rec["status"] = "failed"
        rec["error"] = f"missing prompt file for async job: {prompt_path}"
        rec["completed_at"] = _utc_now()
        save_job(job_id, rec)
        return 1
    full_prompt = prompt_path.read_text(encoding="utf-8")
    try:
        prompt_path.unlink(missing_ok=True)
    except OSError:
        pass
    _, code = _run_job_record(job_id, rec, full_prompt)
    return code


def cmd_run(args: argparse.Namespace) -> int:
    origin_cwd = Path(args.cwd).expanduser().resolve()
    if not origin_cwd.is_dir():
        raise SystemExit(f"ERROR: --cwd directory does not exist: {origin_cwd}")

    mode = args.mode
    if args.sandbox:
        sandbox = args.sandbox
    elif mode == "code":
        sandbox = "workspace-write"
    elif mode == "review":
        sandbox = "read-only"
    else:  # debug
        sandbox = "workspace-write" if args.write else "read-only"

    default_model, default_effort = (None, None)
    if mode == "review":
        default_model, default_effort = load_reviewer_defaults(origin_cwd, tier=args.tier)

    model = args.model or default_model
    if args.effort:
        effort: Optional[str] = args.effort
    elif mode == "review":
        effort = default_effort or "xhigh"
    elif mode == "debug":
        effort = "xhigh"
    else:
        effort = None

    if args.worktree and sandbox == "read-only":
        raise SystemExit("ERROR: --worktree is only meaningful for workspace-write tasks")

    full_prompt = job_prompt(args, sandbox, args.profile)

    ensure_git_exclude(origin_cwd)
    task_id = sanitize_task_id(args.task_id, mode)
    tasks_dir = origin_cwd / ".codex-tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    summary_file = reserve_summary(tasks_dir, task_id)

    config_obj: Dict[str, Any] = {}
    if effort:
        config_obj["model_reasoning_effort"] = effort

    argv = [
        CODEX_BIN,
        "exec",
        "--skip-git-repo-check",
        "--json",
        "-s",
        sandbox,
        "-C",
        str(origin_cwd),
        "-o",
        str(summary_file),
    ]
    if args.worktree:
        argv.append("--worktree")
    if model:
        argv.extend(["-m", model])
    for img in args.image or []:
        argv.extend(["-i", str(Path(img).expanduser().resolve())])
    argv.extend(config_flags(config_obj))
    argv.append("-")

    job_id = _new_job_id()
    record: Dict[str, Any] = {
        "job_id": job_id,
        "task_id": task_id,
        "source": "cli",
        "kind": "run",
        "mode": mode,
        "profile": args.profile,
        "status": "queued",
        "pid": os.getpid(),
        "child_pid": None,
        "thread_id": None,
        "resume_thread": None,
        "model": model,
        "config": config_obj,
        "sandbox": sandbox,
        "worktree": bool(args.worktree),
        "origin_cwd": str(origin_cwd),
        "actual_cwd": str(origin_cwd),
        "summary_file": str(summary_file),
        "events_file": str(_jobs_dir() / f"{job_id}.events.jsonl"),
        "argv": argv,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "completed_at": None,
        "last_event": "starting",
        "event_count": 0,
        "usage": {},
        "last_message": "",
        "error": None,
    }

    if args.async_mode:
        return _spawn_detached_job(job_id, record, full_prompt, args.startup_wait)

    finished, code = _run_job_record(job_id, record, full_prompt)
    print_receipt(dict(finished, status="error" if code else "ok"))
    return code


def cmd_reply(args: argparse.Namespace) -> int:
    thread_id = args.thread_id.strip()
    remembered = recall_thread(thread_id)
    actual_cwd = Path(remembered.get("cwd") or os.getcwd()).resolve()
    origin_cwd = Path(remembered.get("origin_cwd") or actual_cwd).resolve()
    if not actual_cwd.is_dir():
        raise SystemExit(f"ERROR: thread working directory no longer exists: {actual_cwd}")

    sandbox = args.sandbox or remembered.get("sandbox") or "read-only"
    model = args.model or remembered.get("model")
    saved_cfg = dict(remembered.get("config") or {})
    if args.effort:
        saved_cfg["model_reasoning_effort"] = args.effort

    profile = args.profile or remembered.get("profile") or "code"
    full_prompt = job_prompt(args, sandbox, profile)

    ensure_git_exclude(origin_cwd)
    task_id = sanitize_task_id(args.task_id, f"reply-{thread_id[:8]}")
    tasks_dir = origin_cwd / ".codex-tasks"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    summary_file = reserve_summary(tasks_dir, task_id)

    # Never pass --worktree on resume: running with cwd=actual_cwd stays inside the existing worktree!
    argv = [
        CODEX_BIN,
        "exec",
        "resume",
        thread_id,
        "--skip-git-repo-check",
        "--json",
        "-c",
        f"sandbox_mode={toml_value(sandbox)}",
        "-o",
        str(summary_file),
    ]
    if model:
        argv.extend(["-m", str(model)])
    for img in args.image or []:
        argv.extend(["-i", str(Path(img).expanduser().resolve())])
    argv.extend(config_flags(saved_cfg))
    argv.append("-")

    job_id = _new_job_id()
    record: Dict[str, Any] = {
        "job_id": job_id,
        "task_id": task_id,
        "source": "cli",
        "kind": "reply",
        "mode": remembered.get("mode", "reply"),
        "profile": profile,
        "status": "queued",
        "pid": os.getpid(),
        "child_pid": None,
        "thread_id": thread_id,
        "resume_thread": thread_id,
        "model": model,
        "config": saved_cfg,
        "sandbox": sandbox,
        "worktree": bool(remembered.get("worktree", False)),
        "origin_cwd": str(origin_cwd),
        "actual_cwd": str(actual_cwd),
        "summary_file": str(summary_file),
        "events_file": str(_jobs_dir() / f"{job_id}.events.jsonl"),
        "argv": argv,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "completed_at": None,
        "last_event": "starting",
        "event_count": 0,
        "usage": {},
        "last_message": "",
        "error": None,
    }

    if args.async_mode:
        return _spawn_detached_job(job_id, record, full_prompt, args.startup_wait)

    finished, code = _run_job_record(job_id, record, full_prompt)
    print_receipt(dict(finished, status="error" if code else "ok"))
    return code


def cmd_poll(args: argparse.Namespace) -> int:
    if args.list or not args.job_id:
        jobs = [receipt_fields(r, include_job_id=True) for r in list_jobs(limit=args.limit)]
        if args.json:
            print(json.dumps({"jobs": jobs}, indent=2, ensure_ascii=False))
        elif not jobs:
            print("No Codex jobs recorded.")
        else:
            for j in jobs:
                print(f"{j['job_id']}  {j['status']}  {j['thread_id'] or '-'}  {j['summary_file']}")
        return 0

    rec = load_job(args.job_id.strip())
    if rec is None:
        raise SystemExit(f"ERROR: job not found: {args.job_id}")
    if args.json:
        print(json.dumps(receipt_fields(rec), indent=2, ensure_ascii=False))
    else:
        print_receipt(rec)
    return 0


def cmd_wait(args: argparse.Namespace) -> int:
    job_ids = [j.strip() for j in args.job_id if j.strip()]
    if not job_ids:
        raise SystemExit("ERROR: at least one --job-id is required")
    deadline = time.monotonic() + max(0.0, float(args.timeout))
    while True:
        records: List[Dict[str, Any]] = []
        still_running = False
        for jid in job_ids:
            rec = load_job(jid)
            if rec is None:
                raise SystemExit(f"ERROR: job not found: {jid}")
            records.append(rec)
            if rec["status"] in ("queued", "running"):
                still_running = True
        if not still_running or time.monotonic() >= deadline:
            break
        time.sleep(min(0.25, max(0.02, deadline - time.monotonic())))

    summaries = [receipt_fields(r, include_job_id=len(records) > 1) for r in records]
    timed_out = any(s["status"] in ("queued", "running") for s in summaries)
    has_failed = any(s["status"] in ("failed", "cancelled") for s in summaries)

    if args.json:
        payload = summaries[0] if len(summaries) == 1 else {"timed_out": timed_out, "jobs": summaries}
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        for rec in records:
            print_receipt(rec, detached=len(records) > 1)

    if timed_out:
        return 2
    return 1 if has_failed else 0


def cmd_cancel(args: argparse.Namespace) -> int:
    jid = args.job_id.strip()
    rec = load_job(jid)
    if rec is None:
        raise SystemExit(f"ERROR: job not found: {jid}")
    if rec["status"] in ("queued", "running"):
        for key in ("child_pid", "pid"):
            _terminate_pid(rec.get(key))
        rec["status"] = "cancelled"
        rec["error"] = "cancelled by client"
        rec["completed_at"] = _utc_now()
        rec = save_job(jid, rec)
    if args.json:
        print(json.dumps(receipt_fields(rec), indent=2, ensure_ascii=False))
    else:
        print_receipt(rec)
    return 0


def list_untracked(repo: Path) -> List[str]:
    out = subprocess.check_output(
        ["git", "-C", str(repo), "ls-files", "-z", "--others", "--exclude-standard"],
        stderr=subprocess.DEVNULL,
    )
    rels = [p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p]
    return [r for r in rels if not r.startswith(".codex-tasks/") and r != ".codex-tasks"]


def cmd_diff_worktree(args: argparse.Namespace) -> int:
    remembered = recall_thread(args.thread_id.strip())
    wt = Path(remembered.get("cwd") or "")
    if not wt.is_dir():
        raise SystemExit(f"ERROR: worktree directory missing: {wt}")
    print(f"=== WORKTREE STATUS ({wt}) ===")
    subprocess.run(["git", "-C", str(wt), "status", "--short"], check=False)
    untracked = list_untracked(wt)
    if untracked:
        print("=== UNTRACKED NEW FILES ===")
        for u in untracked:
            print(f"  + {u}")
    print("=== TRACKED GIT DIFF ===")
    diff_cmd = ["git", "-C", str(wt), "diff", "HEAD"]
    if args.stat:
        diff_cmd.append("--stat")
    subprocess.run(diff_cmd, check=False)
    return 0


def cmd_apply_worktree(args: argparse.Namespace) -> int:
    tid = args.thread_id.strip()
    remembered = recall_thread(tid)
    wt = Path(remembered.get("cwd") or "").resolve()
    origin = Path(remembered.get("origin_cwd") or "").resolve()
    if not wt.is_dir() or not origin.is_dir():
        raise SystemExit(f"ERROR: invalid paths wt={wt} origin={origin}")
    if wt == origin:
        raise SystemExit("ERROR: thread did not run in a separate worktree; edits are already in origin_cwd")

    patch = subprocess.check_output(["git", "-C", str(wt), "diff", "--binary", "HEAD"])
    untracked = list_untracked(wt)

    if not patch and not untracked:
        print("No tracked changes or untracked files found in worktree.")
        if args.cleanup:
            subprocess.run(["git", "-C", str(origin), "worktree", "remove", "--force", str(wt)], check=True)
            print(f"Removed empty worktree: {wt}")
        return 0

    if not args.force:
        collisions = [u for u in untracked if (origin / u).exists()]
        if collisions:
            raise SystemExit(
                f"ERROR: untracked worktree files already exist in {origin}: {collisions}. "
                "Resolve manually or pass --force to overwrite."
            )

    if patch:
        apply_check = ["git", "-C", str(origin), "apply", "--check"]
        if args.three_way:
            apply_check.append("--3way")
        res = subprocess.run(apply_check, input=patch, capture_output=True)
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip()
            raise SystemExit(
                f"ERROR: patch does not apply cleanly to {origin} (try --three-way or inspect conflicts):\n{err}"
            )

        apply_cmd = ["git", "-C", str(origin), "apply"]
        if args.three_way:
            apply_cmd.append("--3way")
        subprocess.run(apply_cmd, input=patch, check=True)

    for rel in untracked:
        src = wt / rel
        dst = origin / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    print(f"Applied worktree changes from {wt} -> {origin} (untracked copied: {len(untracked)})")
    if args.cleanup:
        subprocess.run(["git", "-C", str(origin), "worktree", "remove", "--force", str(wt)], check=True)
        print(f"Cleaned up worktree: {wt}")
    return 0


def cmd_clean_worktree(args: argparse.Namespace) -> int:
    remembered = recall_thread(args.thread_id.strip())
    wt = Path(remembered.get("cwd") or "").resolve()
    origin = Path(remembered.get("origin_cwd") or "").resolve()
    if wt == origin:
        raise SystemExit("ERROR: thread cwd equals origin_cwd; refusing to remove main workspace")
    if wt.exists():
        subprocess.run(["git", "-C", str(origin), "worktree", "remove", "--force", str(wt)], check=True)
        print(f"Removed worktree: {wt}")
    else:
        subprocess.run(["git", "-C", str(origin), "worktree", "prune"], check=False)
        print(f"Worktree already absent; pruned stale metadata: {wt}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    remembered = recall_thread(args.thread_id.strip())
    print(json.dumps(remembered, indent=2, ensure_ascii=False))
    return 0


def cmd_sessions(args: argparse.Namespace) -> int:
    try:
        sessions = project_sessions(_threads_dir(), Path(args.cwd), args.limit)
    except ValueError as exc:
        raise SystemExit(f"ERROR: {exc}") from exc
    print(json.dumps(sessions, ensure_ascii=False, indent=2))
    return 0


def _inside_worktree(cwd: Path) -> bool:
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            stderr=subprocess.DEVNULL,
        ).strip() == b"true"
    except (OSError, subprocess.SubprocessError):
        return False


def cmd_doctor(args: argparse.Namespace) -> int:
    binary = shutil.which(CODEX_BIN)

    def probe(*arguments: str, version: bool = False) -> Dict[str, Any]:
        if not binary:
            return {"ok": False, "detail": "Codex executable unavailable"}
        try:
            result = subprocess.run(
                [binary, *arguments], stdin=subprocess.DEVNULL, timeout=5,
                stdout=subprocess.PIPE if version else subprocess.DEVNULL,
                stderr=subprocess.STDOUT if version else subprocess.DEVNULL,
                text=True, errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "detail": "Timed out after 5 seconds"}
        except OSError as exc:
            return {"ok": False, "detail": str(exc)}
        if result.returncode:
            return {"ok": False, "detail": f"Exited with status {result.returncode}"}
        return {"ok": True, "detail": result.stdout.strip() if version else "Supported"}

    checks = {
        "codex_bin": probe("--version", version=True),
        "resume_support": probe("exec", "resume", "--help"),
    }
    auth = probe("login", "status")
    if auth["ok"]:
        auth["detail"] = "Codex reports a logged-in session"
    checks["auth"] = auth

    try:
        for directory in (_jobs_dir(), _threads_dir()):
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=directory) as handle:
                handle.write(b"ok")
        checks["state_dir"] = {"ok": True, "detail": f"Jobs and threads writable in {STATE_DIR}"}
    except OSError as exc:
        checks["state_dir"] = {"ok": False, "detail": str(exc)}

    inside = _inside_worktree(args.cwd.expanduser())
    detail = "Inside a Git worktree" if inside else "Outside a Git worktree (using --skip-git-repo-check)"
    checks["git_repo"] = {"ok": True, "detail": detail}
    ok = all(check["ok"] for check in checks.values())
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}))
    else:
        for name, check in checks.items():
            print(f"{name}: {'OK' if check['ok'] else 'FAIL'} - {check['detail']}")
    return 0 if ok else 1


def _nonnegative_days(value: str) -> float:
    days = float(value)
    if not math.isfinite(days) or days < 0:
        raise argparse.ArgumentTypeError("expected a finite, nonnegative number of days")
    return days


def _prunable_thread(path: Path) -> bool:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or not isinstance(state.get("cwd"), str):
            return False
        cwd = Path(state["cwd"])
        if not cwd.is_absolute():
            return False
        if isinstance(state.get("origin_cwd"), str) and cwd == Path(state["origin_cwd"]):
            return True
        try:
            return not stat.S_ISDIR(cwd.stat().st_mode)
        except (FileNotFoundError, NotADirectoryError):
            return True
    except (OSError, ValueError):
        return False


def _gc_job_eligible(path: Path) -> bool:
    for suffix in (".json", ".events.jsonl", ".worker.log", ".prompt.txt"):
        if path.name.endswith(suffix):
            job_id = path.name[:-len(suffix)]
            if not JOB_ID_RE.fullmatch(job_id):
                return False
            try:
                if not stat.S_ISREG(job_file(job_id).lstat().st_mode):
                    return False
            except FileNotFoundError:
                return suffix != ".json"
            # Inspecting a job, including in a dry run, must not change its state.
            job = load_job(job_id, reconcile=False)
            return job is not None and job.get("status") in ("completed", "failed", "cancelled")
    return False


def _job_task_files() -> Tuple[set, set]:
    """Collect live files and known finished summaries before pruning job records."""
    active = set()
    finished_summaries = set()
    for record in _jobs_dir().glob("*.json"):
        job = load_job(record.stem, reconcile=False)
        if not job:
            continue
        status = job.get("status")
        for field in ("summary_file", "prompt_file", "events_file", "worker_log"):
            value = job.get(field)
            if not isinstance(value, str) or not os.path.isabs(value):
                continue
            try:
                path = Path(value).resolve()
            except (OSError, RuntimeError, ValueError):
                continue
            if status in ("queued", "running"):
                active.add(path)
                if field == "summary_file" and isinstance(job.get("task_id"), str):
                    active.add(path.parent / f"{job['task_id']}-job.json")
            elif field == "summary_file" and status in ("completed", "failed", "cancelled"):
                finished_summaries.add(path)
    return active, finished_summaries


def _gc_candidates(args: argparse.Namespace) -> Iterator[Path]:
    yield from _jobs_dir().glob("*")
    if args.prune_threads:
        for path in _threads_dir().glob("*.json"):
            if THREAD_ID_RE.fullmatch(path.stem):
                yield path
    if args.include_tasks:
        tasks = args.cwd.expanduser().resolve() / ".codex-tasks"
        if not tasks.is_symlink():
            for parent, directories, files in os.walk(tasks):
                directory = Path(parent)
                # State storage can itself be configured inside .codex-tasks.
                directories[:] = [d for d in directories if directory / d not in (_jobs_dir(), _threads_dir())]
                for name in files:
                    yield directory / name


def cmd_gc(args: argparse.Namespace) -> int:
    cutoff = time.time() - args.older_than * 86400
    active_files, finished_summaries = _job_task_files() if args.include_tasks else (set(), set())
    removed = reclaimed = 0
    for path in _gc_candidates(args):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                continue
            if path in active_files:
                continue
            # Launchers reserve an empty summary before publishing their job.
            # Synchronous MCP calls can also hold a reservation without a job record.
            if path.name.endswith("-summary.md") and info.st_size == 0 and path not in finished_summaries:
                continue
            if path.parent == _jobs_dir() and not _gc_job_eligible(path):
                continue
            if path.parent == _threads_dir() and not _prunable_thread(path):
                continue
            if not args.dry_run:
                # A worker may have atomically replaced this file during inspection.
                current = path.lstat()
                if current.st_ino != info.st_ino or current.st_ctime_ns != info.st_ctime_ns:
                    continue
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            print(f"Skipping {path}: {exc}", file=sys.stderr)
            continue
        removed += 1
        reclaimed += info.st_size

    cwd = args.cwd.expanduser()
    if not args.dry_run and _inside_worktree(cwd):
        try:
            subprocess.run(["git", "-C", str(cwd), "worktree", "prune"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    if args.json:
        print(json.dumps({"removed_files": removed, "reclaimed_bytes": reclaimed, "dry_run": args.dry_run}))
    else:
        action = "Would remove" if args.dry_run else "Removed"
        print(f"{action} {removed} files ({reclaimed} bytes)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Orchestrate OpenAI Codex CLI tasks synchronously or asynchronously.")
    sub = p.add_subparsers(dest="subcmd", required=True)

    doctor = sub.add_parser("doctor", help="Check Codex installation, authentication, and state storage")
    doctor.add_argument("--cwd", type=Path, default=Path("."), help="Directory to check for a Git worktree")
    doctor.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    doctor.set_defaults(func=cmd_doctor)

    gc = sub.add_parser("gc", help="Clean up old job files in shared state storage")
    gc.add_argument("--older-than", type=_nonnegative_days, default=7.0, metavar="DAYS", help="Minimum age in days (default: 7)")
    gc.add_argument("--cwd", type=Path, default=Path("."), help="Project for Git worktree pruning and optional task cleanup")
    gc.add_argument("--include-tasks", action="store_true", help="Also clean old files under the project's .codex-tasks/")
    gc.add_argument("--prune-threads", action="store_true", help="Also clean old saved threads whose cwd is missing or equals their origin (default: keep all threads)")
    gc.add_argument("--dry-run", action="store_true", help="Report eligible files and bytes without changing anything")
    gc.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    gc.set_defaults(func=cmd_gc)

    p_run = sub.add_parser("run", help="Start a new Codex session (foreground or detached --async)")
    p_run.add_argument("--mode", choices=("code", "review", "debug"), required=True)
    p_run.add_argument("--cwd", default=".", help="Target repository / working directory")
    p_run.add_argument("--task-id", help="Short slug for .codex-tasks/<task-id>-summary.md")
    p_run.add_argument("--spec", help="UTF-8 markdown spec file path (recommended)")
    p_run.add_argument("--prompt", help="Inline prompt string (for short prompts)")
    p_run.add_argument("--model", help="Override the configured model")
    p_run.add_argument("--effort", choices=VALID_EFFORTS, help="Reasoning effort override")
    p_run.add_argument("--tier", choices=("deep", "regular"), default="deep", help="Configured reviewer effort tier")
    p_run.add_argument("--profile", choices=("code", "paper"), default="code", help="Read-only review guardrails (default: code)")
    p_run.add_argument("--sandbox", choices=VALID_SANDBOXES, help="Explicit sandbox override")
    p_run.add_argument("--write", action="store_true", help="Allow workspace-write in --mode debug")
    p_run.add_argument("--worktree", action="store_true", help="Isolate write session in a managed Git worktree")
    p_run.add_argument("--no-guardrail", action="store_true", help="Send prompt verbatim without appending guardrail block")
    p_run.add_argument("--image", action="append", help="Attach image file(s)")
    p_run.add_argument("--async", "--detach", dest="async_mode", action="store_true", help="Spawn detached background job and return job_id immediately")
    p_run.add_argument("--startup-wait", type=float, default=0.15, help="Seconds to wait for initial thread.started in --async mode")
    p_run.set_defaults(func=cmd_run)

    p_sessions = sub.add_parser("sessions", help="List this project's saved Codex worker and MCP threads as JSON")
    p_sessions.add_argument("--cwd", default=".", help="Original project or worktree directory")
    p_sessions.add_argument("--limit", type=int, default=20, help="Maximum number of threads, newest first")
    p_sessions.set_defaults(func=cmd_sessions)

    p_rep = sub.add_parser("resume", aliases=["reply"], help="Continue an existing Codex session by exact thread UUID")
    p_rep.add_argument("--thread-id", required=True, help="Exact thread UUID returned by `run`")
    p_rep.add_argument("--task-id", help="Optional slug for follow-up summary file")
    p_rep.add_argument("--spec", help="UTF-8 markdown follow-up file path")
    p_rep.add_argument("--prompt", help="Inline follow-up prompt string")
    p_rep.add_argument("--model", help="Optional model override")
    p_rep.add_argument("--profile", choices=("code", "paper"), help="Override the saved review profile (default for older threads: code)")
    p_rep.add_argument("--effort", choices=VALID_EFFORTS, help="Optional effort override")
    p_rep.add_argument("--sandbox", choices=VALID_SANDBOXES, help="Optional sandbox override")
    p_rep.add_argument("--no-guardrail", action="store_true", help="Send follow-up verbatim without appending guardrail block")
    p_rep.add_argument("--image", action="append", help="Attach image file(s)")
    p_rep.add_argument("--async", "--detach", dest="async_mode", action="store_true", help="Spawn detached background reply job and return job_id immediately")
    p_rep.add_argument("--startup-wait", type=float, default=0.15, help="Seconds to wait for initial event in --async mode")
    p_rep.set_defaults(func=cmd_reply)

    p_poll = sub.add_parser("poll", help="Non-blocking status check for an async job (or --list recent jobs)")
    p_poll.add_argument("--job-id", help="Async job ID to inspect")
    p_poll.add_argument("--list", action="store_true", help="List recent jobs")
    p_poll.add_argument("--limit", type=int, default=20, help="Max jobs when listing")
    p_poll.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_poll.set_defaults(func=cmd_poll)

    p_wait = sub.add_parser("wait", help="Wait for one or more async jobs to finish")
    p_wait.add_argument("--job-id", action="append", required=True, help="Async job ID(s) to wait on (repeatable)")
    p_wait.add_argument("--timeout", type=float, default=600.0, help="Max wait seconds before exiting with code 2")
    p_wait.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_wait.set_defaults(func=cmd_wait)

    p_can = sub.add_parser("cancel", help="Terminate a running async Codex job")
    p_can.add_argument("--job-id", required=True, help="Async job ID to cancel")
    p_can.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_can.set_defaults(func=cmd_cancel)

    p_diff = sub.add_parser("diff-worktree", help="Inspect status and git diff of a --worktree session")
    p_diff.add_argument("--thread-id", required=True)
    p_diff.add_argument("--stat", action="store_true", help="Show --stat summary only")
    p_diff.set_defaults(func=cmd_diff_worktree)

    p_app = sub.add_parser("apply-worktree", help="Apply tracked diff + untracked files from worktree to origin_cwd")
    p_app.add_argument("--thread-id", required=True)
    p_app.add_argument("--three-way", action="store_true", help="Use git apply --3way")
    p_app.add_argument("--force", action="store_true", help="Allow overwriting existing untracked file collisions")
    p_app.add_argument("--cleanup", action="store_true", help="Remove managed worktree after clean apply")
    p_app.set_defaults(func=cmd_apply_worktree)

    p_cln = sub.add_parser("clean-worktree", help="Discard and remove a managed worktree")
    p_cln.add_argument("--thread-id", required=True)
    p_cln.set_defaults(func=cmd_clean_worktree)

    p_st = sub.add_parser("status", help="Inspect saved metadata for a thread UUID")
    p_st.add_argument("--thread-id", required=True)
    p_st.set_defaults(func=cmd_status)

    p_wrk = sub.add_parser("_worker", help=argparse.SUPPRESS)
    p_wrk.add_argument("--job-id")
    p_wrk.set_defaults(func=cmd_worker)

    return p


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
