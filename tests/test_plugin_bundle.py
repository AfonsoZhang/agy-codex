import json
import os
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PluginBundleTests(unittest.TestCase):
    def test_manifest_and_logo(self):
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {
            "$schema", "name", "displayName", "version", "description", "logo",
            "suggestedPrompts", "author", "homepage", "repository", "license", "keywords",
        })
        self.assertEqual(manifest["$schema"], "https://antigravity.google/schemas/v1/plugin.json")
        self.assertRegex(manifest["name"], r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        self.assertEqual(manifest["name"], "codex-reviewer")
        self.assertEqual(manifest["displayName"], "Codex Bridge")
        self.assertEqual(manifest["version"], "1.1.0")
        self.assertEqual(manifest["license"], "CC-BY-NC-SA-4.0")
        prompts = manifest["suggestedPrompts"]
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        for prompt in prompts:
            self.assertTrue(prompt.strip())
        self.assertEqual(manifest["logo"], "assets/logo.svg")
        svg = ET.parse(ROOT / manifest["logo"]).getroot()
        self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(svg.get("viewBox"), "0 0 256 256")
        self.assertIsNotNone(svg.find("{http://www.w3.org/2000/svg}rect"))

    def test_configured_server_initializes_over_stdio(self):
        config = json.loads((ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        server = config["mcpServers"]["codex"]
        self.assertEqual(server, {
            "command": "python3",
            "args": ["${PLUGIN_ROOT}/src/agy_codex_mcp.py", "--receipt-only"],
        })
        args = [arg.replace("${PLUGIN_ROOT}", str(ROOT)) for arg in server["args"]]
        self.assertTrue(Path(args[0]).is_file())
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "clientInfo": {"name": "bundle-test", "version": "1"},
                "capabilities": {},
            },
        }
        # A global install starts from a separate project without a source-tree PYTHONPATH.
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as project:
            result = subprocess.run(
                [server["command"], *args], input=json.dumps(request) + "\n",
                capture_output=True, encoding="utf-8", cwd=project, env=env, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        response = json.loads(result.stdout)
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], request["id"])
        handshake = response["result"]
        self.assertEqual(handshake["protocolVersion"], request["params"]["protocolVersion"])
        self.assertIn("tools", handshake["capabilities"])
        self.assertEqual(handshake["serverInfo"]["name"], "codex-exec")

    def test_rules(self):
        self.assertTrue((ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8").strip())

    def test_skill_frontmatter(self):
        skills = sorted((ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual([path.parent.name for path in skills], [
            "codex-debug", "codex-review", "codex-worktree",
        ])
        for path in skills:
            with self.subTest(skill=path.parent.name):
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines[0], "---")
                end = lines.index("---", 1)
                # The bundled skills use plain, single-line YAML scalars.
                fields = dict(line.split(": ", 1) for line in lines[1:end])
                self.assertEqual(fields["name"], path.parent.name)
                self.assertTrue(fields["description"].strip())
