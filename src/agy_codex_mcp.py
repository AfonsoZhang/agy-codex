#!/usr/bin/env python3
"""codex-exec — concurrent & async `codex` MCP server over `codex exec`.

Provides backward-compatible synchronous tools (`codex`, `codex-reply`) returning
`{threadId, content}`, plus non-blocking async job orchestration (`async: true`,
`codex-status`, `codex-wait`, `codex-cancel`), explicit `read-only` sandbox defaults,
UTF-8 `promptFile` input, and optional Git `--worktree` isolation.

Thread and async job states are persisted under `~/.codex/state/codex-exec/{threads,jobs}/`
(`CODEX_EXEC_STATE_DIR`), shared with `agy-codex`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import queue
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

_SRC_DIR = str(Path(__file__).resolve().parent)
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

import agy_codex_core as core
from agy_codex_core import (
    TASK_ID_RE, atomic_write_json as _atomic_write_json, config_flags, ensure_git_exclude,
    parse_iso as _parse_iso, pid_alive as _pid_alive, reserve_summary, toml_value, utc_now as _utc_now,
)
from agy_codex_sessions import THREAD_ID_RE, project_sessions, session_cwd


SERVER_NAME = "codex-exec"
SERVER_VERSION = "1.1.0"
CODEX_BIN = os.environ.get("CODEX_BIN", "codex")
CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
STATE_DIR = Path(os.environ.get("CODEX_EXEC_STATE_DIR", str(CODEX_HOME / "state" / SERVER_NAME)))
THREADS_DIR = STATE_DIR / "threads"
JOBS_DIR = STATE_DIR / "jobs"
PROGRESS_INTERVAL_SEC = float(os.environ.get("CODEX_EXEC_PROGRESS_INTERVAL_SEC", "15"))
ASYNC_START_WAIT_SEC = float(os.environ.get("CODEX_EXEC_ASYNC_START_WAIT_SEC", "0.15"))
DEBUG_LOG = os.environ.get("CODEX_EXEC_DEBUG_LOG", "")

# IDs become state file names: reject anything that could escape state directories
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

SANDBOX_MODES = ["read-only", "workspace-write", "danger-full-access"]
DEFAULT_SANDBOX = "read-only"
RECEIPT_ONLY = "--receipt-only" in sys.argv

_stdout_lock = threading.Lock()
_state_lock = threading.Lock()
_active_sync_cancels: Dict[Any, Callable[[], None]] = {}


def _threads_dir() -> Path:
    return STATE_DIR / "threads"


def _jobs_dir() -> Path:
    return STATE_DIR / "jobs"


# ─── stdio framing ───────────────────────────────────────────────────────────

def _configure_stdio_for_mcp() -> None:
    sys.stdout = os.fdopen(sys.stdout.fileno(), "wb", buffering=0)
    sys.stdin = os.fdopen(sys.stdin.fileno(), "rb", buffering=0)


def debug_log(message: str) -> None:
    if not DEBUG_LOG:
        return
    try:
        with open(DEBUG_LOG, "a", encoding="utf-8") as fh:
            fh.write(message + "\n")
    except OSError:
        pass


def send_message(message: Dict[str, Any]) -> None:
    payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="backslashreplace")
    debug_log("SEND " + payload.decode("utf-8", errors="replace")[:2000])
    with _stdout_lock:
        sys.stdout.write(payload + b"\n")
        sys.stdout.flush()


def read_message() -> Optional[Dict[str, Any]]:
    """One JSON-RPC message per line (MCP stdio transport). None on EOF, {} on a blank/garbled line."""
    line = sys.stdin.readline()
    if not line:
        return None
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


# ─── atomic JSON helpers, thread memory & worktree session CWD ───────────────

def thread_file(thread_id: str) -> Path:
    return _threads_dir() / (thread_id + ".json")


def resolve_session_cwd(thread_id: str) -> Optional[str]:
    return session_cwd(CODEX_HOME, thread_id)


def recall_thread(thread_id: str) -> Dict[str, Any]:
    try:
        with thread_file(thread_id).open(encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    meta_cwd = resolve_session_cwd(thread_id)
    if meta_cwd:
        return {"cwd": meta_cwd, "origin_cwd": meta_cwd, "sandbox": DEFAULT_SANDBOX, "config": {}}
    return {}


def remember_thread(thread_id: str, opts: Dict[str, Any]) -> None:
    if not THREAD_ID_RE.match(thread_id):
        return
    try:
        payload = dict(opts)
        payload.setdefault("updated_at", _utc_now())
        _atomic_write_json(thread_file(thread_id), payload)
    except OSError:
        pass


def sanitize_task_id(raw: Optional[str], prefix: str = "mcp") -> str:
    return core.sanitize_task_id(raw, prefix)


# ─── argv & prompt construction ──────────────────────────────────────────────

def effective_sandbox(args: Dict[str, Any]) -> str:
    sandbox = str(args.get("sandbox") or DEFAULT_SANDBOX)
    if sandbox not in SANDBOX_MODES:
        raise ValueError(f"unsupported sandbox mode: {sandbox!r}")
    return sandbox


def resolve_prompt(args: Dict[str, Any]) -> str:
    prompt = args.get("prompt")
    prompt_file = args.get("promptFile")
    if prompt is not None and not isinstance(prompt, str):
        raise ValueError("prompt must be a string")
    if prompt_file is not None and not isinstance(prompt_file, str):
        raise ValueError("promptFile must be a string path")
    file_text: Optional[str] = None
    if prompt_file:
        p = Path(prompt_file).expanduser()
        if not p.is_file():
            raise ValueError(f"promptFile does not exist: {p}")
        file_text = p.read_text(encoding="utf-8")
    if prompt is not None and file_text is not None:
        return (prompt.rstrip() + "\n\n" + file_text) if prompt.strip() else file_text
    if file_text is not None:
        if not file_text.strip():
            raise ValueError("promptFile content is empty")
        return file_text
    if isinstance(prompt, str):
        return prompt
    raise ValueError("prompt is required (pass prompt or promptFile)")


def build_argv(
    args: Dict[str, Any],
    resume_thread: Optional[str] = None,
    output_file: Optional[Path] = None,
) -> List[str]:
    sandbox = effective_sandbox(args)
    worktree = bool(args.get("worktree", False))
    if worktree and sandbox == "read-only":
        raise ValueError("worktree requires workspace-write or danger-full-access sandbox")

    argv = [CODEX_BIN, "exec"]
    if resume_thread:
        argv += ["resume", resume_thread]
    argv += ["--skip-git-repo-check", "--json"]
    if resume_thread:
        # `resume` has no --sandbox/--cd/--worktree; sandbox comes via -c and cwd via subprocess cwd
        argv += ["-c", f"sandbox_mode={toml_value(sandbox)}"]
    else:
        if args.get("cwd"):
            argv += ["--cd", str(args["cwd"])]
        argv += ["--sandbox", sandbox]
        if worktree:
            argv.append("--worktree")
    if output_file is not None:
        argv += ["-o", str(output_file)]
    if args.get("model"):
        argv += ["-m", str(args["model"])]
    images = args.get("images", [])
    if not isinstance(images, list) or not all(isinstance(img, str) for img in images):
        raise ValueError("images must be an array of local image file paths")
    for img in images:
        try:
            path = Path(img).expanduser().resolve()
            if not path.is_file():
                raise ValueError(f"Image file does not exist or is not a file: {path}")
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Invalid image path {img!r}: {exc}") from exc
        argv += ["-i", str(path)]
    argv += config_flags(args.get("config"))
    argv.append("-")  # prompt comes on stdin: no argv length limit, no shell quoting
    return argv


# ─── process lifecycle helpers ───────────────────────────────────────────────

def _terminate_process(proc: Optional[subprocess.Popen], pid: Optional[int] = None) -> None:
    core.terminate_process_tree(proc=proc, pid=pid)


# ─── running one call (synchronous & shared event parser) ────────────────────

class CallOutcome:
    def __init__(self) -> None:
        self.thread_id: Optional[str] = None
        self.last_message: Optional[str] = None
        self.usage: Dict[str, Any] = {}
        self.error: Optional[str] = None
        self.completed = False   # turn.completed seen
        self.failed = False      # turn.failed seen — terminal, never cleared
        self.cancelled = False


def run_codex(
    argv: List[str],
    prompt: str,
    request_id: Any,
    progress_token: Any,
    inbox: Optional["queue.Queue[Dict[str, Any]]"] = None,
    deferred: Optional[List[Dict[str, Any]]] = None,
    cwd: Optional[str] = None,
    output_file: Optional[Path] = None,
    on_event: Optional[Callable[[Dict[str, Any], "CallOutcome"], None]] = None,
    on_proc_start: Optional[Callable[[subprocess.Popen], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> CallOutcome:
    """Run codex exec, streaming events as notifications and honoring cancellations."""
    outcome = CallOutcome()
    debug_log("EXEC " + " ".join(argv))
    if output_file is not None:
        output_file.parent.mkdir(parents=True, exist_ok=True)

    popen_kwargs: Dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": cwd or None,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except OSError as exc:
        outcome.error = f"could not start {argv[0]}: {exc}"
        return outcome

    if on_proc_start is not None:
        on_proc_start(proc)

    def _cancel_proc() -> None:
        outcome.cancelled = True
        if cancel_event is not None:
            cancel_event.set()
        _terminate_process(proc)

    if request_id is not None:
        with _state_lock:
            _active_sync_cancels[request_id] = _cancel_proc

    stderr_chunks: List[bytes] = []

    def drain_stderr() -> None:
        assert proc.stderr is not None
        for chunk in iter(proc.stderr.readline, b""):
            stderr_chunks.append(chunk)

    def feed_stdin() -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt.encode("utf-8"))
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stdin_thread = threading.Thread(target=feed_stdin, daemon=True)
    stderr_thread.start()
    stdin_thread.start()

    started = time.monotonic()
    progress_count = 0

    def progress(kind: str) -> None:
        nonlocal progress_count
        if progress_token is None:
            return
        progress_count += 1
        send_message({
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": progress_token,
                "progress": progress_count,
                "message": f"{kind} ({int(time.monotonic() - started)}s)",
            },
        })

    def service_inbox() -> None:
        """Honor direct-queue pings/cancellations when handle_call is invoked directly."""
        if cancel_event is not None and cancel_event.is_set() and not outcome.cancelled:
            _cancel_proc()
        if inbox is None:
            return
        while True:
            try:
                msg = inbox.get_nowait()
            except queue.Empty:
                return
            method = msg.get("method", "")
            if method == "ping" and msg.get("id") is not None:
                send_message({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
            elif method == "notifications/cancelled" and msg.get("params", {}).get("requestId") == request_id:
                _cancel_proc()
            elif deferred is not None:
                deferred.append(msg)

    stop_ticker = threading.Event()

    def ticker() -> None:
        last_progress = time.monotonic()
        while not stop_ticker.wait(min(0.5, PROGRESS_INTERVAL_SEC)):
            service_inbox()
            if time.monotonic() - last_progress >= PROGRESS_INTERVAL_SEC:
                progress("working")
                last_progress = time.monotonic()

    ticker_thread = threading.Thread(target=ticker, daemon=True)
    ticker_thread.start()

    assert proc.stdout is not None
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = event.get("type", "")
            if etype == "thread.started":
                outcome.thread_id = event.get("thread_id") or outcome.thread_id
            elif etype == "item.completed":
                item = event.get("item") or {}
                if item.get("type") == "agent_message":
                    outcome.last_message = item.get("text", "")
            elif etype == "turn.completed":
                outcome.completed = True
                outcome.usage = event.get("usage") or outcome.usage
            elif etype == "turn.failed":
                outcome.failed = True
                outcome.error = (event.get("error") or {}).get("message") or outcome.error or "turn failed"
            elif etype == "error" and not outcome.failed:
                outcome.error = event.get("message") or outcome.error
            if on_event is not None:
                on_event(event, outcome)
            if not RECEIPT_ONLY:
                send_message({
                    "jsonrpc": "2.0",
                    "method": "codex/event",
                    "params": {"_meta": {"requestId": request_id, "threadId": outcome.thread_id}, "msg": event},
                })
            progress(etype)
            service_inbox()
    finally:
        if request_id is not None:
            with _state_lock:
                _active_sync_cancels.pop(request_id, None)
        stop_ticker.set()
        proc.wait()
        ticker_thread.join()
        stderr_thread.join()
        stdin_thread.join()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    if output_file is not None and output_file.exists() and output_file.stat().st_size:
        try:
            disk_msg = output_file.read_text(encoding="utf-8", errors="replace").strip()
            if disk_msg:
                outcome.last_message = disk_msg
        except OSError:
            pass
    elif output_file is not None and outcome.last_message:
        try:
            output_file.write_text(outcome.last_message + "\n", encoding="utf-8")
        except OSError:
            pass

    if cancel_event is not None and cancel_event.is_set():
        outcome.cancelled = True
    if outcome.cancelled:
        outcome.error = "cancelled by client"
    elif outcome.failed:
        pass
    elif outcome.completed:
        outcome.error = None
    elif not outcome.error:
        stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
        tail = stderr_text[-2000:] if stderr_text else ""
        outcome.error = f"codex exec exited with status {proc.returncode} before completing the turn" + (
            f"\n{tail}" if tail else ""
        )
    return outcome


# ─── async job registry & persistence ────────────────────────────────────────

class _ActiveJob:
    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.proc: Optional[subprocess.Popen] = None
        self.cancel_event = threading.Event()
        self.started_event = threading.Event()
        self.done_event = threading.Event()

    def cancel(self) -> None:
        self.cancel_event.set()
        _terminate_process(self.proc)


_jobs_runtime: Dict[str, _ActiveJob] = {}


def job_file(job_id: str) -> Path:
    return _jobs_dir() / (job_id + ".json")


def save_job(job_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    data = dict(data)
    data["updated_at"] = _utc_now()
    with _state_lock:
        _atomic_write_json(job_file(job_id), data)
    return data


def _reconcile_job_dict(job_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
    status = data.get("status")
    if status not in ("queued", "running"):
        return data
    with _state_lock:
        in_mem = job_id in _jobs_runtime
    if in_mem:
        return data
    child_pid = data.get("child_pid")
    owner_pid = data.get("pid")
    if _pid_alive(child_pid) or _pid_alive(owner_pid):
        return data
    data = dict(data)
    data["status"] = "failed"
    data["error"] = data.get("error") or "worker process terminated before completing the turn"
    data["completed_at"] = _utc_now()
    return save_job(job_id, data)


def load_job(job_id: str) -> Optional[Dict[str, Any]]:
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
    return _reconcile_job_dict(job_id, data)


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
        jid = p.stem
        rec = load_job(jid)
        if rec is not None:
            out.append(rec)
    return out


def _job_elapsed_seconds(rec: Dict[str, Any]) -> float:
    start_ts = _parse_iso(rec.get("created_at"))
    if start_ts is None:
        return 0.0
    end_ts = _parse_iso(rec.get("completed_at")) or time.time()
    return round(max(0.0, end_ts - start_ts), 2)


def _format_job_payload(rec: Dict[str, Any], timed_out: bool = False, *, include_job_id: bool = False) -> Dict[str, Any]:
    if RECEIPT_ONLY:
        status = rec["status"]
        result = {"status": status, "threadId": rec.get("thread_id"), "summaryFile": rec.get("summary_file")}
        if status in ("failed", "cancelled"):
            result["summaryFile"] = str(job_file(rec["job_id"]))
        if include_job_id or status in ("queued", "running"):
            result["jobId"] = rec["job_id"]
        if timed_out:
            result["timedOut"] = True
        return result
    payload: Dict[str, Any] = {
        "jobId": rec["job_id"],
        "status": rec["status"],
        "threadId": rec.get("thread_id"),
        "taskId": rec.get("task_id"),
        "kind": rec.get("kind"),
        "sandbox": rec.get("sandbox"),
        "model": rec.get("model"),
        "worktree": bool(rec.get("worktree", False)),
        "originCwd": rec.get("origin_cwd"),
        "actualCwd": rec.get("actual_cwd"),
        "summaryFile": rec.get("summary_file"),
        "elapsedSeconds": _job_elapsed_seconds(rec),
        "lastEvent": rec.get("last_event"),
        "eventCount": rec.get("event_count", 0),
        "usage": rec.get("usage") or {},
        "content": rec.get("last_message") or "",
        "error": rec.get("error"),
    }
    if timed_out:
        payload["timedOut"] = True
    return payload


def start_async_job(
    *,
    kind: str,
    argv: List[str],
    prompt: str,
    origin_cwd: str,
    run_cwd: str,
    sandbox: str,
    model: Optional[str],
    config: Optional[Dict[str, Any]],
    worktree: bool,
    task_id: str,
    summary_file: Path,
    resume_thread: Optional[str] = None,
) -> Dict[str, Any]:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    job_id = f"job-{stamp}-{uuid.uuid4().hex[:8]}"
    active = _ActiveJob(job_id)
    with _state_lock:
        _jobs_runtime[job_id] = active

    events_file = _jobs_dir() / f"{job_id}.events.jsonl"
    record: Dict[str, Any] = {
        "job_id": job_id,
        "task_id": task_id,
        "source": "mcp",
        "kind": kind,
        "mode": "review" if sandbox == "read-only" else "code",
        "status": "running",
        "pid": os.getpid(),
        "child_pid": None,
        "thread_id": resume_thread,
        "model": model,
        "config": config or {},
        "sandbox": sandbox,
        "worktree": worktree,
        "origin_cwd": origin_cwd,
        "actual_cwd": run_cwd,
        "summary_file": str(summary_file),
        "events_file": str(events_file),
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "completed_at": None,
        "last_event": "starting",
        "event_count": 0,
        "usage": {},
        "last_message": "",
        "error": None,
    }
    save_job(job_id, record)

    def _on_proc_start(proc: subprocess.Popen) -> None:
        active.proc = proc
        record["child_pid"] = proc.pid
        save_job(job_id, record)

    def _on_event(event: Dict[str, Any], outcome: CallOutcome) -> None:
        etype = event.get("type", "")
        record["event_count"] = int(record.get("event_count", 0)) + 1
        record["last_event"] = etype or record.get("last_event")
        try:
            events_file.parent.mkdir(parents=True, exist_ok=True)
            with events_file.open("a", encoding="utf-8") as efh:
                efh.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass
        if outcome.thread_id and outcome.thread_id != record.get("thread_id"):
            record["thread_id"] = outcome.thread_id
            if worktree:
                resolved = resolve_session_cwd(outcome.thread_id)
                if resolved:
                    record["actual_cwd"] = resolved
            remember_thread(outcome.thread_id, {
                "model": model,
                "config": config,
                "sandbox": sandbox,
                "cwd": record["actual_cwd"],
                "origin_cwd": origin_cwd,
                "worktree": worktree,
                "task_id": task_id,
                "summary_file": str(summary_file),
            })
        if outcome.last_message:
            record["last_message"] = outcome.last_message
        if outcome.usage:
            record["usage"] = outcome.usage
        save_job(job_id, record)
        if etype == "thread.started":
            active.started_event.set()

    def _worker() -> None:
        try:
            outcome = run_codex(
                argv,
                prompt,
                request_id=None,
                progress_token=None,
                cwd=run_cwd,
                output_file=summary_file,
                on_event=_on_event,
                on_proc_start=_on_proc_start,
                cancel_event=active.cancel_event,
            )
            final_tid = outcome.thread_id or resume_thread
            actual_cwd = record["actual_cwd"]
            if final_tid and worktree:
                resolved = resolve_session_cwd(final_tid)
                if resolved:
                    actual_cwd = resolved
            if final_tid and THREAD_ID_RE.match(final_tid):
                remember_thread(final_tid, {
                    "model": model,
                    "config": config,
                    "sandbox": sandbox,
                    "cwd": actual_cwd,
                    "origin_cwd": origin_cwd,
                    "worktree": worktree,
                    "task_id": task_id,
                    "summary_file": str(summary_file),
                })
            record["thread_id"] = final_tid
            record["actual_cwd"] = actual_cwd
            record["last_message"] = outcome.last_message or record.get("last_message") or ""
            record["usage"] = outcome.usage or record.get("usage") or {}
            record["completed_at"] = _utc_now()
            if outcome.cancelled or active.cancel_event.is_set():
                record["status"] = "cancelled"
                record["error"] = outcome.error or "cancelled by client"
            elif outcome.error:
                record["status"] = "failed"
                record["error"] = outcome.error
            else:
                record["status"] = "completed"
                record["error"] = None
            save_job(job_id, record)
        except Exception as exc:
            debug_log(traceback.format_exc())
            record["status"] = "failed"
            record["error"] = f"internal async worker error: {exc}"
            record["completed_at"] = _utc_now()
            save_job(job_id, record)
        finally:
            active.started_event.set()
            active.done_event.set()
            with _state_lock:
                _jobs_runtime.pop(job_id, None)

    threading.Thread(target=_worker, name=f"codex-job-{job_id}", daemon=True).start()
    if ASYNC_START_WAIT_SEC > 0:
        active.started_event.wait(timeout=ASYNC_START_WAIT_SEC)
    return load_job(job_id) or record


def wait_for_jobs(job_ids: List[str], timeout_sec: float) -> List[Dict[str, Any]]:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        snapshots: List[Dict[str, Any]] = []
        pending_ids: List[str] = []
        for jid in job_ids:
            rec = load_job(jid)
            if rec is None:
                raise KeyError(jid)
            snapshots.append(rec)
            if rec["status"] in ("queued", "running"):
                pending_ids.append(jid)
        if not pending_ids:
            return snapshots
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return snapshots
        with _state_lock:
            first_active = _jobs_runtime.get(pending_ids[0])
        if first_active is not None:
            first_active.done_event.wait(timeout=min(remaining, 0.25))
        else:
            time.sleep(min(remaining, 0.2))


def cancel_async_job(job_id: str) -> Optional[Dict[str, Any]]:
    rec = load_job(job_id)
    if rec is None:
        return None
    if rec["status"] not in ("queued", "running"):
        return rec
    with _state_lock:
        active = _jobs_runtime.get(job_id)
    if active is not None:
        active.cancel()
        active.done_event.wait(timeout=2.5)
        return load_job(job_id) or rec
    # External CLI async job: terminate recorded child_pid / pid
    for key in ("child_pid", "pid"):
        pid = rec.get(key)
        if isinstance(pid, int) and pid > 0 and pid != os.getpid() and _pid_alive(pid):
            _terminate_process(None, pid=pid)
    rec = dict(rec)
    rec["status"] = "cancelled"
    rec["error"] = "cancelled by client"
    rec["completed_at"] = _utc_now()
    return save_job(job_id, rec)


# ─── MCP response formatting & tool surface ──────────────────────────────────

def tool_result(request_id: Any, outcome: CallOutcome, summary_file: Optional[Path] = None) -> Dict[str, Any]:
    if RECEIPT_ONLY:
        assert summary_file is not None
        if outcome.error:
            summary_file = summary_file.with_suffix(".error.md")
            summary_file.write_text(outcome.error + "\n", encoding="utf-8")
        elif not summary_file.is_file():
            summary_file.write_text(outcome.last_message or "", encoding="utf-8")
        return structured_response(request_id, {
            "status": "error" if outcome.error else "ok",
            "threadId": outcome.thread_id, "summaryFile": str(summary_file),
        }, is_error=bool(outcome.error))
    if outcome.error:
        text = outcome.error
        result: Dict[str, Any] = {
            "isError": True,
            "content": [{"type": "text", "text": text}],
            "structuredContent": {"threadId": outcome.thread_id, "content": text},
        }
    else:
        text = outcome.last_message or ""
        result = {
            "structuredContent": {"threadId": outcome.thread_id, "content": text},
            "content": [{"type": "text", "text": text}],
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def structured_response(request_id: Any, data: Dict[str, Any], text: Optional[str] = None,
                        is_error: bool = False) -> Dict[str, Any]:
    rendered = text if text is not None else json.dumps(data, ensure_ascii=False, indent=2)
    result: Dict[str, Any] = {
        "structuredContent": data,
        "content": [{"type": "text", "text": rendered}],
    }
    if is_error:
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


TOOLS = [
    {
        "name": "codex",
        "description": (
            "Run a Codex session (`read-only` sandbox by default). "
            "Pass `async: true` to launch in the background and return `{jobId, status}` immediately "
            "without blocking on long reviews; then inspect or await with `codex-status` / `codex-wait`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The initial user prompt to start the Codex conversation."},
                "images": {"type": "array", "items": {"type": "string"},
                           "description": "Optional local image file paths (-i) to attach to the Codex turn."},
                "promptFile": {"type": "string", "description": "Optional UTF-8 file path containing the prompt/spec."},
                "model": {"type": "string", "description": "Optional override for the model name."},
                "config": {
                    "type": "object",
                    "additionalProperties": True,
                    "description": "Config overrides for CODEX_HOME/config.toml (e.g. {\"model_reasoning_effort\": \"xhigh\"}).",
                },
                "sandbox": {
                    "type": "string",
                    "enum": SANDBOX_MODES,
                    "description": "Sandbox mode (`read-only` default, `workspace-write`, or `danger-full-access`).",
                },
                "cwd": {"type": "string", "description": "Working directory for the session."},
                "worktree": {"type": "boolean", "description": "Isolate a write session in a managed Git worktree."},
                "taskId": {"type": "string", "description": "Optional short slug for `.codex-tasks/<taskId>-summary.md`."},
                "async": {"type": "boolean", "description": "Run asynchronously in the background and return `jobId` immediately."},
            },
        },
    },
    {
        "name": "codex-sessions",
        "description": "Find saved worker and MCP threads for a project, newest first. Pass the selected threadId to codex-reply.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Original project or worktree directory. Defaults to the server cwd."},
                "limit": {"type": "integer", "minimum": 1, "default": 20},
            },
        },
    },
    {
        "name": "codex-reply",
        "description": (
            "Continue a Codex conversation by exact `threadId` (`resume --last` is never used). "
            "Preserves the thread's saved model, config, sandbox, and worktree cwd. Supports `async: true`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The follow-up prompt to continue the Codex conversation."},
                "images": {"type": "array", "items": {"type": "string"},
                           "description": "Optional local image file paths (-i) to attach to the Codex turn."},
                "promptFile": {"type": "string", "description": "Optional UTF-8 file path containing the follow-up prompt."},
                "threadId": {"type": "string", "description": "Exact thread UUID returned by `codex`."},
                "conversationId": {"type": "string", "description": "DEPRECATED: use threadId instead."},
                "taskId": {"type": "string", "description": "Optional short slug for `.codex-tasks/<taskId>-summary.md`."},
                "async": {"type": "boolean", "description": "Run follow-up asynchronously and return `jobId` immediately."},
            },
        },
    },
    {
        "name": "codex-worktree",
        "description": "Inspect, apply, or clean up an isolated Git worktree created by a Codex thread (`worktree: true`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["diff", "apply", "clean"],
                           "description": "Worktree operation to perform."},
                "threadId": {"type": "string", "description": "Exact threadId of the worktree session."},
                "stat": {"type": "boolean", "description": "Return `git diff --stat` summary instead of full patch (for action='diff')."},
                "threeWay": {"type": "boolean", "description": "Use `git apply --3way` when applying changes (for action='apply')."},
                "force": {"type": "boolean", "description": "Overwrite colliding untracked files in origin workspace (for action='apply')."},
                "cleanup": {"type": "boolean", "description": "Remove the temporary worktree after a clean apply (for action='apply')."},
            },
            "required": ["action", "threadId"],
        },
    },
    {
        "name": "codex-doctor",
        "description": "Check Codex CLI installation, `exec resume` support, authentication status, and state directory health.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Optional working directory to inspect."},
            },
        },
    },
    {
        "name": "codex-status",
        "description": "Non-blocking inspection of an async Codex job (`jobId`), or list recent async jobs when `jobId` is omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "jobId": {"type": "string", "description": "Async job ID returned by `codex` / `codex-reply` with `async: true`."},
                "limit": {"type": "integer", "description": "Max jobs to return when listing (default 20)."},
            },
        },
    },
    {
        "name": "codex-wait",
        "description": (
            "Wait up to `timeoutSeconds` (default 60) for one `jobId` or multiple parallel `jobIds` to finish. "
            "Returns final `{threadId, content}` when completed, or `{status: \"running\", timedOut: true}` cleanly if still running."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "jobId": {"type": "string", "description": "Single async job ID to await."},
                "jobIds": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Multiple parallel async job IDs to await together.",
                },
                "timeoutSeconds": {
                    "type": "number",
                    "description": "Bounded wait window in seconds (default 60, max 600).",
                },
            },
        },
    },
    {
        "name": "codex-cancel",
        "description": "Terminate a running async Codex job (`jobId`) cleanly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "jobId": {"type": "string", "description": "Async job ID to cancel."},
            },
            "required": ["jobId"],
        },
    },
]


def error_response(request_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _prepare_summary_file(origin_cwd: Path, task_id: Optional[str], is_async: bool) -> Tuple_Path:
    tid = sanitize_task_id(task_id, "mcp")
    if is_async or task_id or RECEIPT_ONLY:
        ensure_git_exclude(origin_cwd)
        tasks_dir = origin_cwd / ".codex-tasks"
        tasks_dir.mkdir(parents=True, exist_ok=True)
        return tid, reserve_summary(tasks_dir, tid) if RECEIPT_ONLY else tasks_dir / f"{tid}-summary.md"
    return tid, None


Tuple_Path = Any  # keep typing compatible with Python 3.9+


def handle_call(
    request: Dict[str, Any],
    inbox: Optional["queue.Queue[Dict[str, Any]]"] = None,
    deferred: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    request_id = request.get("id")
    params = request.get("params") or {}
    name = params.get("name")
    args = params.get("arguments") or {}
    progress_token = (params.get("_meta") or {}).get("progressToken")

    if name == "codex-doctor":
        cwd = args.get("cwd", ".")
        if not isinstance(cwd, str):
            return error_response(request_id, -32602, "cwd must be a directory path")
        report = core.run_doctor_checks(CODEX_BIN, CODEX_HOME, STATE_DIR, Path(cwd))
        return structured_response(request_id, report, is_error=not report["ok"])

    if name == "codex-worktree":
        thread_id = args.get("threadId")
        if not isinstance(thread_id, str) or not THREAD_ID_RE.fullmatch(thread_id):
            return error_response(request_id, -32602, "invalid threadId")
        action = args.get("action")
        if action not in ("diff", "apply", "clean"):
            return error_response(request_id, -32602, "action must be diff, apply, or clean")
        for flag in ("stat", "threeWay", "force", "cleanup"):
            if flag in args and not isinstance(args[flag], bool):
                return error_response(request_id, -32602, f"{flag} must be a boolean")
        state = recall_thread(thread_id)
        try:
            if not state:
                raise ValueError(f"Thread state not found: {thread_id}")
            if not all(isinstance(state.get(key), str) and state[key] for key in ("cwd", "origin_cwd")):
                raise ValueError("Thread is missing worktree or origin directory")
            wt, origin = Path(state["cwd"]), Path(state["origin_cwd"])
            if action == "diff":
                result = core.diff_worktree(wt, origin, stat_only=args.get("stat", False))
            elif action == "apply":
                result = core.apply_worktree(wt, origin, three_way=args.get("threeWay", False),
                                             force=args.get("force", False), cleanup=args.get("cleanup", False))
            else:
                result = core.clean_worktree(wt, origin)
        except (OSError, RuntimeError, ValueError) as exc:
            return structured_response(request_id, {"error": str(exc)}, is_error=True)
        return structured_response(request_id, result)

    if name == "codex-sessions":
        try:
            sessions = project_sessions(_threads_dir(), Path(args.get("cwd", ".")), args.get("limit", 20))
        except (TypeError, ValueError) as exc:
            return error_response(request_id, -32602, str(exc))
        return structured_response(request_id, {"sessions": sessions})

    if name == "codex-status":
        job_id = args.get("jobId")
        if job_id is not None:
            if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
                return error_response(request_id, -32602, "invalid jobId")
            rec = load_job(job_id)
            if rec is None:
                return error_response(request_id, -32602, f"job not found: {job_id}")
            payload = _format_job_payload(rec)
            return structured_response(request_id, payload)
        limit = int(args.get("limit") or 20)
        jobs = [_format_job_payload(r, include_job_id=True) for r in list_jobs(limit=limit)]
        return structured_response(request_id, {"jobs": jobs})

    if name == "codex-wait":
        raw_timeout = args.get("timeoutSeconds")
        timeout_sec = 60.0 if raw_timeout is None else max(0.0, min(float(raw_timeout), 600.0))
        batch_ids = args.get("jobIds")
        single_id = args.get("jobId")
        if batch_ids is not None:
            if not isinstance(batch_ids, list) or not batch_ids or not all(
                isinstance(x, str) and JOB_ID_RE.match(x) for x in batch_ids
            ):
                return error_response(request_id, -32602, "jobIds must be a non-empty list of valid job IDs")
            try:
                recs = wait_for_jobs(batch_ids, timeout_sec)
            except KeyError as missing:
                return error_response(request_id, -32602, f"job not found: {missing.args[0]}")
            all_done = all(r["status"] not in ("queued", "running") for r in recs)
            has_error = any(r["status"] in ("failed", "cancelled") for r in recs)
            items = [_format_job_payload(r, timed_out=(r["status"] in ("queued", "running")), include_job_id=True) for r in recs]
            return structured_response(
                request_id,
                {"allDone": all_done, "timedOut": not all_done, "jobs": items},
                is_error=(all_done and has_error),
            )
        if not isinstance(single_id, str) or not JOB_ID_RE.match(single_id):
            return error_response(request_id, -32602, "jobId (or jobIds) is required")
        try:
            rec = wait_for_jobs([single_id], timeout_sec)[0]
        except KeyError:
            return error_response(request_id, -32602, f"job not found: {single_id}")
        still_running = rec["status"] in ("queued", "running")
        payload = _format_job_payload(rec, timed_out=still_running)
        if RECEIPT_ONLY:
            return structured_response(request_id, payload, is_error=rec["status"] in ("failed", "cancelled"))
        if still_running:
            return structured_response(
                request_id,
                payload,
                text=f"Job {single_id} still {rec['status']} ({payload['elapsedSeconds']}s)",
                is_error=False,
            )
        if rec["status"] in ("failed", "cancelled"):
            err_text = rec.get("error") or f"job {rec['status']}"
            return structured_response(request_id, payload, text=err_text, is_error=True)
        return structured_response(request_id, payload, text=payload["content"], is_error=False)

    if name == "codex-cancel":
        job_id = args.get("jobId")
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            return error_response(request_id, -32602, "invalid jobId")
        rec = cancel_async_job(job_id)
        if rec is None:
            return error_response(request_id, -32602, f"job not found: {job_id}")
        return structured_response(request_id, _format_job_payload(rec))

    if name not in ("codex", "codex-reply"):
        return error_response(request_id, -32601, f"unknown tool: {name}")

    try:
        prompt = resolve_prompt(args)
    except ValueError as exc:
        return error_response(request_id, -32602, str(exc))

    is_async = bool(args.get("async", False))

    if name == "codex":
        origin_cwd = os.path.abspath(str(args["cwd"])) if args.get("cwd") else os.getcwd()
        if not os.path.isdir(origin_cwd):
            return error_response(request_id, -32602, f"cwd directory does not exist: {origin_cwd}")
        task_id, summary_file = _prepare_summary_file(Path(origin_cwd), args.get("taskId"), is_async)
        try:
            sandbox = effective_sandbox(args)
            argv = build_argv(args, output_file=summary_file)
        except ValueError as exc:
            return error_response(request_id, -32602, str(exc))

        worktree = bool(args.get("worktree", False))
        if is_async:
            assert summary_file is not None
            rec = start_async_job(
                kind="run",
                argv=argv,
                prompt=prompt,
                origin_cwd=origin_cwd,
                run_cwd=origin_cwd,
                sandbox=sandbox,
                model=args.get("model"),
                config=args.get("config"),
                worktree=worktree,
                task_id=task_id,
                summary_file=summary_file,
            )
            payload = _format_job_payload(rec, include_job_id=True)
            is_err = rec["status"] in ("failed", "cancelled")
            summary_txt = (
                rec.get("error")
                if is_err
                else f"Started async Codex job {rec['job_id']} (status={rec['status']}, threadId={rec.get('thread_id')})"
            )
            return structured_response(request_id, payload, text=None if RECEIPT_ONLY else summary_txt, is_error=is_err)

        outcome = run_codex(
            argv,
            prompt,
            request_id,
            progress_token,
            inbox,
            deferred,
            cwd=origin_cwd if args.get("cwd") else None,
            output_file=summary_file,
        )
        actual_cwd = origin_cwd
        if outcome.thread_id and worktree:
            resolved = resolve_session_cwd(outcome.thread_id)
            if resolved:
                actual_cwd = resolved
        if outcome.thread_id and THREAD_ID_RE.match(outcome.thread_id):
            remember_thread(outcome.thread_id, {
                "model": args.get("model"),
                "config": args.get("config"),
                "sandbox": sandbox,
                "cwd": actual_cwd,
                "origin_cwd": origin_cwd,
                "worktree": worktree,
                "task_id": task_id,
            })
        return tool_result(request_id, outcome, summary_file)

    # codex-reply
    thread_id = args.get("threadId") or args.get("conversationId")
    if not thread_id:
        return error_response(request_id, -32602, "threadId is required")
    if not THREAD_ID_RE.match(str(thread_id)):
        return error_response(request_id, -32602, "invalid threadId")
    remembered = recall_thread(str(thread_id))
    if not remembered:
        return error_response(request_id, -32602, f"thread state not found: {thread_id}")
    run_cwd = str(remembered.get("cwd") or os.getcwd())
    origin_cwd = str(remembered.get("origin_cwd") or run_cwd)
    sandbox = str(remembered.get("sandbox") or DEFAULT_SANDBOX)
    remembered_with_defaults = dict(remembered, sandbox=sandbox, images=args.get("images", []))
    task_id, summary_file = _prepare_summary_file(Path(origin_cwd), args.get("taskId"), is_async)
    try:
        argv = build_argv(remembered_with_defaults, resume_thread=str(thread_id), output_file=summary_file)
    except ValueError as exc:
        return error_response(request_id, -32602, str(exc))

    if is_async:
        assert summary_file is not None
        rec = start_async_job(
            kind="reply",
            argv=argv,
            prompt=prompt,
            origin_cwd=origin_cwd,
            run_cwd=run_cwd,
            sandbox=sandbox,
            model=remembered.get("model"),
            config=remembered.get("config"),
            worktree=bool(remembered.get("worktree", False)),
            task_id=task_id,
            summary_file=summary_file,
            resume_thread=str(thread_id),
        )
        payload = _format_job_payload(rec, include_job_id=True)
        is_err = rec["status"] in ("failed", "cancelled")
        summary_txt = (
            rec.get("error")
            if is_err
            else f"Started async Codex reply job {rec['job_id']} on thread {thread_id} (status={rec['status']})"
        )
        return structured_response(request_id, payload, text=None if RECEIPT_ONLY else summary_txt, is_error=is_err)

    outcome = run_codex(
        argv,
        prompt,
        request_id,
        progress_token,
        inbox,
        deferred,
        cwd=remembered.get("cwd"),
        output_file=summary_file,
    )
    outcome.thread_id = outcome.thread_id or str(thread_id)
    if not outcome.error and not outcome.cancelled:
        remember_thread(str(thread_id), dict(remembered, task_id=task_id, updated_at=_utc_now()))
    return tool_result(request_id, outcome, summary_file)


def handle_request(
    request: Dict[str, Any],
    inbox: Optional["queue.Queue[Dict[str, Any]]"] = None,
    deferred: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    request_id = request.get("id")
    method = request.get("method", "")
    params = request.get("params") or {}
    debug_log(f"REQUEST id={request_id!r} method={method}")

    if method == "notifications/cancelled":
        target_id = params.get("requestId")
        with _state_lock:
            cancel_fn = _active_sync_cancels.get(target_id)
        if cancel_fn is not None:
            cancel_fn()
        return None

    if request_id is None:
        return None  # notifications need no reply

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        return handle_call(request, inbox, deferred)
    return error_response(request_id, -32601, f"method not found: {method}")


def main() -> None:
    _configure_stdio_for_mcp()
    if shutil.which(CODEX_BIN) is None:
        debug_log(f"{CODEX_BIN} not on PATH")
    inbox: "queue.Queue[Dict[str, Any]]" = queue.Queue()
    inflight_threads: List[threading.Thread] = []

    def reader() -> None:
        while True:
            msg = read_message()
            if msg is None:
                inbox.put({"__eof__": True})
                return
            if msg:
                inbox.put(msg)

    def run_tool_request(req: Dict[str, Any]) -> None:
        try:
            resp = handle_request(req)
        except Exception:
            debug_log(traceback.format_exc())
            resp = error_response(req.get("id"), -32603, "internal error; see CODEX_EXEC_DEBUG_LOG")
        if resp is not None:
            send_message(resp)

    threading.Thread(target=reader, daemon=True).start()
    debug_log(f"=== {SERVER_NAME} v{SERVER_VERSION} starting ===")
    while True:
        request = inbox.get()
        if request.get("__eof__"):
            break
        method = request.get("method", "")
        if method == "tools/call":
            inflight_threads = [t for t in inflight_threads if t.is_alive()]
            worker = threading.Thread(target=run_tool_request, args=(request,), daemon=True)
            worker.start()
            inflight_threads.append(worker)
        else:
            try:
                response = handle_request(request)
            except Exception:
                debug_log(traceback.format_exc())
                response = error_response(request.get("id"), -32603, "internal error; see CODEX_EXEC_DEBUG_LOG")
            if response is not None:
                send_message(response)

    for worker in inflight_threads:
        worker.join(timeout=2.0)


if __name__ == "__main__":
    main()
