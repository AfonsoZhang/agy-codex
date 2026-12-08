"""Install the agy-codex skills and rules for an Antigravity project or user."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import sysconfig
import tempfile


BUNDLE_FILES = (
    "plugin.json",
    "assets/logo.svg",
    "rules/AGENTS.md",
    "skills/codex-review/SKILL.md",
    "skills/codex-debug/SKILL.md",
    "skills/codex-worktree/SKILL.md",
)


def _bundle_source() -> Path:
    candidates = (
        Path(__file__).resolve().parents[1],
        Path(sysconfig.get_path("data")) / "share/agy-codex/plugin",
        Path(sys.prefix) / "share/agy-codex/plugin",
    )
    for directory in candidates:
        if (directory / "plugin.json").is_file():
            return directory
    raise FileNotFoundError(f"Antigravity plugin bundle missing. Searched: {', '.join(map(str, candidates))}")


def _write_atomic(path: Path, content: bytes) -> None:
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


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


def _clean_legacy_config(path: Path) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return

    servers = data.get("mcpServers") if isinstance(data, dict) else None
    codex = servers.get("codex") if isinstance(servers, dict) else None
    args = codex.get("args") if isinstance(codex, dict) else None
    if not isinstance(args, list):
        return
    scripts = (PurePosixPath(arg.replace("\\", "/")) for arg in args if isinstance(arg, str) and not arg.startswith("-"))
    if not any(p.name == "agy_codex_mcp.py" or p.match(".agents/mcp-servers/codex-exec/server.py") for p in scripts):
        return

    del servers["codex"]
    if not servers and len(data) == 1:
        path.unlink(missing_ok=True)
    else:
        _write_atomic(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def configure(root: Path, global_scope: bool = False) -> Path:
    root = root.resolve(strict=True)
    source = _bundle_source()
    if global_scope:
        config_dir = Path(os.environ.get("GEMINI_CONFIG_DIR") or Path.home() / ".gemini/config")
        plugin_dir = config_dir / "plugins/codex-reviewer"
    else:
        entry = ".agents/plugins/codex-reviewer/"
        _ensure_git_exclude(root, entry)
        plugin_dir = root / entry

    for relative in BUNDLE_FILES:
        content = (source / relative).read_bytes()
        target = plugin_dir / relative
        if target.is_file() and target.read_bytes() == content:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(target, content)
    _clean_legacy_config(plugin_dir / "mcp_config.json")
    return plugin_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--global", dest="global_scope", action="store_true", help="Install for the current user")
    args = parser.parse_args()
    print(configure(args.project, global_scope=args.global_scope))
