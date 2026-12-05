"""Look up Codex rollouts and the bridge's persisted project sessions."""
import json
import re
from pathlib import Path
from typing import Optional


THREAD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def session_cwd(codex_home: Path, thread_id: str) -> Optional[str]:
    if not THREAD_ID_RE.fullmatch(thread_id):
        return None
    for path in (codex_home / "sessions").rglob(f"*{thread_id}*.jsonl"):
        try:
            with path.open(encoding="utf-8") as stream:
                header = json.loads(stream.readline())
        except (OSError, ValueError):
            continue
        if isinstance(header, dict) and header.get("type") == "session_meta":
            meta = header.get("payload")
            if isinstance(meta, dict) and meta.get("id") == thread_id and isinstance(meta.get("cwd"), str):
                return meta["cwd"]
    return None


def project_sessions(threads_dir: Path, project: Path, limit: int) -> list:
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    project = project.expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"project directory does not exist: {project}")
    sessions = []
    for path in threads_dir.glob("*.json"):
        if not THREAD_ID_RE.fullmatch(path.stem):
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                continue
            directories = (state.get("origin_cwd"), state.get("cwd"))
            paths = (Path(d) for d in directories if isinstance(d, str) and d)
            if not any(p.is_absolute() and p.resolve() == project for p in paths):
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        sessions.append({
            "threadId": path.stem,
            "taskId": state.get("task_id"),
            "updatedAt": state.get("updated_at") if isinstance(state.get("updated_at"), str) else "",
        })
    sessions.sort(key=lambda row: (row["updatedAt"], row["threadId"]), reverse=True)
    return sessions[:limit]
