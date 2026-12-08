import json
import os
import subprocess
import sys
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
        self.assertEqual(manifest["version"], "2.0.0")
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

    def test_standalone_cli_help(self):
        self.assertFalse((ROOT / "mcp_config.json").exists())
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        with tempfile.TemporaryDirectory() as project:
            result = subprocess.run(
                [sys.executable, str(ROOT / "src/agy_codex_worker.py"), "--help"],
                capture_output=True, encoding="utf-8", cwd=project, env=env, timeout=10,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("diff-worktree", result.stdout)

    def test_cli_instructions(self):
        for path in [ROOT / "rules/AGENTS.md", *(ROOT / "skills").glob("*/SKILL.md")]:
            with self.subTest(path=path):
                instructions = path.read_text(encoding="utf-8")
                self.assertIn("agy-codex run", instructions)
                self.assertIn("run_command", instructions)
                for obsolete in ("codex-wait", "codex-status", "codex-reply", "codex-cancel", "codex-sessions"):
                    self.assertNotIn(obsolete, instructions)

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
