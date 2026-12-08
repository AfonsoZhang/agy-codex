"""Runtime helpers shared by the Codex worker and MCP server."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agy_codex_register import _ensure_git_exclude


TASK_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def parse_iso(ts: Optional[str]) -> Optional[float]:
    if not ts:
        return None
    try:
        return dt.datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


def atomic_write_json(target: Path, data: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name + ".tmp.",
                                         mode="w", encoding="utf-8", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)


def toml_value(value: Any) -> str:
    """Render a JSON value as the TOML literal `codex -c key=value` expects."""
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
    """Flatten a config object into `-c dotted.key=value` pairs."""
    flags: List[str] = []
    for key, value in (config or {}).items():
        dotted = f"{prefix}{key}"
        if isinstance(value, dict):
            flags.extend(config_flags(value, dotted + "."))
        else:
            flags.extend(["-c", f"{dotted}={toml_value(value)}"])
    return flags


def ensure_git_exclude(cwd: Path, entry: str = ".codex-tasks/") -> None:
    try:
        _ensure_git_exclude(cwd, entry)
    except OSError:
        pass


def reserve_summary(tasks_dir: Path, task_id: str) -> Path:
    path = tasks_dir / f"{task_id}-summary.md"
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        path = tasks_dir / f"{task_id}-{uuid.uuid4().hex}-summary.md"
        path.touch(mode=0o600, exist_ok=False)
    return path


def sanitize_task_id(raw: Optional[str], prefix: str, *, suffix: Optional[str] = None) -> str:
    if raw:
        cleaned = TASK_ID_RE.sub("-", str(raw).strip()).strip("-")
        if cleaned:
            return cleaned[:80]
    if suffix is None:
        suffix = uuid.uuid4().hex[:6]
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{prefix}-{suffix}"


def pid_alive(pid: Optional[int]) -> bool:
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


def terminate_process_tree(proc: Optional[subprocess.Popen] = None, pid: Optional[int] = None,
                           grace_sec: float = 2.0) -> None:
    target = proc.pid if proc is not None else pid
    if not isinstance(target, int) or target <= 0 or target == os.getpid():
        return
    if proc is not None and proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            # Windows terminates immediately for SIGTERM.
            os.kill(target, signal.SIGTERM)
            return
        # Signal a group only when the worker leads it. A child in the
        # caller's group must be signalled individually.
        send = os.killpg if os.getpgid(target) == target else os.kill
        send(target, signal.SIGTERM)
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if proc is not None:
                proc.poll()  # Reap the leader even if descendants are still running.
            send(target, 0)
            time.sleep(0.05)
        send(target, signal.SIGKILL)
    except OSError:
        pass


def _git(cwd: Path, *args: str, data: Optional[bytes] = None,
         env: Optional[Dict[str, str]] = None) -> bytes:
    result = subprocess.run(["git", "-C", str(cwd), *args], input=data, capture_output=True, env=env)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip()
                           or f"git {args[0]} exited with status {result.returncode}")
    return result.stdout


def list_untracked(wt: Path) -> List[str]:
    output = _git(wt, "ls-files", "-z", "--others", "--exclude-standard")
    paths = (os.fsdecode(name) for name in output.split(b"\0") if name)
    return [p for p in paths if p != ".codex-tasks" and not p.startswith(".codex-tasks/")]


def _git_path(cwd: Path, *options: str) -> Path:
    value = _git(cwd, "rev-parse", *options).removesuffix(b"\n")
    return (cwd / os.fsdecode(value)).resolve()


def _worktree_roots(wt: Path, origin: Path) -> Tuple[Path, Path]:
    if wt.resolve() == origin.resolve():
        raise ValueError("Thread did not run in a separate worktree (cwd equals origin_cwd)")
    if not wt.is_dir():
        raise ValueError(f"Worktree directory missing: {wt}")
    # git apply can silently skip files when run below the top level. Both
    # tracked and untracked paths must be relative to the same repository root.
    source = _git_path(wt, "--show-toplevel")
    destination = _git_path(origin, "--show-toplevel")
    if source == destination:
        raise ValueError("Thread did not run in a separate worktree (same workspace as origin_cwd)")
    if _git_path(source, "--git-common-dir") != _git_path(destination, "--git-common-dir"):
        raise ValueError(f"Worktree and origin belong to different Git repositories: {wt}, {origin}")
    return source, destination


def diff_worktree(wt: Path, origin: Path, *, stat_only: bool = False) -> Dict[str, Any]:
    source, _ = _worktree_roots(wt, origin)
    options = ["--stat"] if stat_only else []
    patch = _git(source, "diff", *options, "HEAD", "--")
    return {"worktree": str(wt), "origin": str(origin), "diff": patch.decode("utf-8", errors="replace"),
            "untracked": list_untracked(source)}


def _apply_patch(origin: Path, patch: bytes, three_way: bool) -> None:
    options = ["--3way"] if three_way else []
    try:
        _git(origin, "apply", "--check", *options, data=patch)
        if three_way:
            # --3way --check can exit successfully for a conflicted merge.
            # Exercise the actual merge on a disposable copy of the index.
            with tempfile.TemporaryDirectory() as tmp:
                index = Path(tmp) / "index"
                shutil.copyfile(_git_path(origin, "--git-path", "index"), index)
                _git(origin, "apply", "--cached", "--3way", data=patch,
                     env=dict(os.environ, GIT_INDEX_FILE=str(index)))
    except RuntimeError as exc:
        raise RuntimeError(f"Patch does not apply cleanly to {origin}: {exc}") from exc
    _git(origin, "apply", *options, data=patch)


def apply_worktree(wt: Path, origin: Path, *, three_way: bool = False, force: bool = False,
                   cleanup: bool = False) -> Dict[str, Any]:
    source, destination = _worktree_roots(wt, origin)
    patch = _git(source, "diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--")
    untracked = list_untracked(source)
    for rel in untracked:
        src, dst = source / rel, destination / rel
        if not src.is_symlink() and not src.is_file():
            raise ValueError(f"Cannot copy untracked path: {src}")
        for parent in dst.parents:
            if parent == destination:
                break
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise ValueError(f"Untracked file {rel} collides with origin path: {parent}")
        if os.path.lexists(dst):
            if not force:
                raise ValueError(f"Untracked file already exists: {dst}. Use force to overwrite.")
            if dst.is_dir() and not dst.is_symlink():
                raise ValueError(f"Cannot overwrite a directory with an untracked file: {dst}")

    if patch:
        _apply_patch(destination, patch, three_way)

    for rel in untracked:
        dst = destination / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Replace the entry itself, including a colliding symlink or hardlink.
        with tempfile.TemporaryDirectory(dir=dst.parent) as staging:
            staged = Path(staging) / "file"
            shutil.copy2(source / rel, staged, follow_symlinks=False)
            staged.replace(dst)

    if cleanup:
        clean_worktree(source, destination)
    return {"worktree": str(wt), "origin": str(origin), "applied": bool(patch or untracked),
            "untracked": untracked, "cleaned": cleanup}


def clean_worktree(wt: Path, origin: Path) -> Dict[str, Any]:
    if wt.resolve() == origin.resolve():
        raise ValueError("Thread did not run in a separate worktree (cwd equals origin_cwd)")
    present = wt.exists()
    if present:
        source, destination = _worktree_roots(wt, origin)
        _git(destination, "worktree", "remove", "--force", str(source))
    else:
        _git(origin, "worktree", "prune")
    return {"worktree": str(wt), "origin": str(origin), "removed": present, "pruned": not present}


def inside_worktree(cwd: Path) -> bool:
    try:
        return subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            stderr=subprocess.DEVNULL,
        ).strip() == b"true"
    except (OSError, subprocess.SubprocessError):
        return False


def run_doctor_checks(codex_bin: str, codex_home: Path, state_dir: Path, cwd: Path) -> Dict[str, Any]:
    binary = shutil.which(codex_bin)

    def probe(*arguments: str, version: bool = False) -> Dict[str, Any]:
        if not binary:
            return {"ok": False, "detail": "Codex executable unavailable"}
        try:
            result = subprocess.run(
                [binary, *arguments], stdin=subprocess.DEVNULL, timeout=5,
                stdout=subprocess.PIPE if version else subprocess.DEVNULL,
                stderr=subprocess.STDOUT if version else subprocess.DEVNULL,
                text=True, errors="replace", env=dict(os.environ, CODEX_HOME=str(codex_home)),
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
    elif os.environ.get("OPENAI_API_KEY", "").strip():
        auth = {"ok": True, "detail": "OPENAI_API_KEY is set"}
    else:
        try:
            if (codex_home / "auth.json").is_file():
                auth = {"ok": True, "detail": "Codex auth.json is present"}
        except OSError as exc:
            auth = {"ok": False, "detail": str(exc)}
    checks["auth"] = auth

    try:
        for directory in (state_dir / "jobs", state_dir / "threads"):
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=directory) as handle:
                handle.write(b"ok")
        checks["state_dir"] = {"ok": True, "detail": f"Jobs and threads writable in {state_dir}"}
    except OSError as exc:
        checks["state_dir"] = {"ok": False, "detail": str(exc)}

    inside = inside_worktree(cwd.expanduser())
    detail = "Inside a Git worktree" if inside else "Outside a Git worktree (using --skip-git-repo-check)"
    checks["git_repo"] = {"ok": True, "detail": detail}
    ok = all(check["ok"] for check in checks.values())
    return {"ok": ok, "checks": checks}
