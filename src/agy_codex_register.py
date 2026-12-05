"""Register the installed Codex bridge in an Antigravity or Claude project."""
import argparse
import json
from pathlib import Path
import sys
import tempfile


def write_config(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    Path(stream.name).replace(path)


def configure(root: Path, host="antigravity") -> Path:
    root = root.resolve(strict=True)
    if host == "antigravity":
        plugin = root / ".agents/plugins/codex-reviewer"
        plugin.mkdir(parents=True, exist_ok=True)
        manifest = plugin / "plugin.json"
        if not manifest.exists():
            write_config(manifest, {"name": "codex-reviewer", "version": "1.0.0"})
        path = plugin / "mcp_config.json"
        flags = ["--receipt-only"]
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
    args = parser.parse_args()
    print(configure(args.project, args.host))
