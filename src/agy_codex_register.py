"""Register the installed Codex bridge for an Antigravity or Claude project or user."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def write_config(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    Path(stream.name).replace(path)


def _ensure_git_exclude(root: Path, entry: str) -> None:
    try:
        location = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "--git-common-dir", "--show-prefix"],
            stderr=subprocess.DEVNULL,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return
    common_dir, prefix = location.splitlines()
    # Patterns with an internal slash are relative to the worktree root.
    if prefix and "/" in entry.rstrip("/"):
        literal_prefix = os.fsdecode(prefix)
        for char in ("\\", "*", "?", "[", "#", "!"):
            literal_prefix = literal_prefix.replace(char, "\\" + char)
        entry = literal_prefix + entry
    exclude = root / os.fsdecode(common_dir) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    pattern = os.fsencode(entry)
    with exclude.open("a+b") as stream:
        stream.seek(0)
        existing = stream.read()
        lines = existing.splitlines()
        if pattern in lines or pattern.rstrip(b"/") in lines:
            return
        if existing and not existing.endswith(b"\n"):
            stream.write(b"\n")
        stream.write(pattern + b"\n")


def configure(root: Path, host="antigravity", global_scope: bool = False) -> Path:
    root = root.resolve(strict=True)
    if host == "antigravity":
        if global_scope:
            config_dir = Path(os.environ.get("GEMINI_CONFIG_DIR") or Path.home() / ".gemini/config")
            plugin = config_dir / "plugins/codex-reviewer"
        else:
            entry = ".agents/plugins/codex-reviewer/"
            _ensure_git_exclude(root, entry)
            plugin = root / entry
        plugin.mkdir(parents=True, exist_ok=True)
        manifest = plugin / "plugin.json"
        if not manifest.exists():
            write_config(manifest, {"name": "codex-reviewer", "version": "1.0.0"})
        path = plugin / "mcp_config.json"
        flags = ["--receipt-only"]
    else:
        if global_scope:
            config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home())
            path = Path(os.environ.get("CLAUDE_CONFIG_PATH") or config_dir / ".claude.json")
            path.parent.mkdir(parents=True, exist_ok=True)
        else:
            path = root / ".mcp.json"
        flags = []

    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    servers = data.setdefault("mcpServers", {})
    if "codex" in servers:
        entry = servers["codex"]
        legacy = str(root / ".agents/mcp-servers/codex-exec/server.py")
        if not (isinstance(entry, dict) and entry.get("command") == "python3"
                and entry.get("args") in ([legacy], [legacy, *flags])):
            return path
    else:
        entry = servers["codex"] = {"type": "stdio"} if host == "claude" else {}
    script = Path(__file__).resolve().with_name("agy_codex_mcp.py")
    entry.update(command=sys.executable, args=[str(script), *flags])
    write_config(path, data)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=["antigravity", "claude"], default="antigravity")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--global", dest="global_scope", action="store_true", help="Register in the user's host configuration")
    args = parser.parse_args()
    print(configure(args.project, args.host, global_scope=args.global_scope))
