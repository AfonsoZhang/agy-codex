"""Exercise MCP parity through tool calls, isolated Codex state, and real Git worktrees."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_mcp import FAKE_CODEX

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import agy_codex_mcp as mcp


class McpParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.origin = self.root / "project"
        self.origin.mkdir()
        self.wt = self.root / "worktree"
        self.fake = self.root / "codex"
        self.log = self.root / "argv.jsonl"
        self.fake.write_text(FAKE_CODEX, encoding="utf-8")
        self.fake.chmod(0o700)
        for change in (
            patch.multiple(mcp, STATE_DIR=self.root / "state", CODEX_HOME=self.root / "codex-home",
                           CODEX_BIN=str(self.fake), RECEIPT_ONLY=False),
            patch.dict(os.environ, {"FAKE_ARGV_LOG": str(self.log), "HOME": str(self.root),
                                    "FAKE_THREAD_ID": "test-thread"}),
            patch.object(mcp, "send_message"),
        ):
            change.start()
            self.addCleanup(change.stop)

    def call(self, name, **args):
        return mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                   "params": {"name": name, "arguments": args}})

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.origin), *args], text=True).strip()

    def make_worktree(self):
        self.git("init", "-q")
        (self.origin / "tracked.txt").write_text("initial\n")
        (self.origin / "binary").write_bytes(b"\x00\xff\x01")
        self.git("add", "tracked.txt", "binary")
        tree = self.git("write-tree")
        head = self.git("-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit-tree", tree, "-m", "fixture")
        self.git("update-ref", "HEAD", head)
        self.git("worktree", "add", "-q", "--detach", str(self.wt), "HEAD")
        mcp.remember_thread("test-thread", {"cwd": str(self.wt), "origin_cwd": str(self.origin)})

    def worktree(self, action, *, error=False, **kwargs):
        response = self.call("codex-worktree", action=action, threadId="test-thread", **kwargs)["result"]
        self.assertEqual(response.get("isError", False), error, response)
        data = response["structuredContent"]
        self.assertEqual(json.loads(response["content"][0]["text"]), data)
        return data

    def test_images_pass_absolute_paths_per_turn(self):
        first = self.root / "image one.png"
        second = self.root / "two.png"
        first.touch()
        second.touch()
        started = self.call("codex", cwd=str(self.origin), prompt="inspect", images=["~/image one.png", str(second)])
        tid = started["result"]["structuredContent"]["threadId"]
        for args in ({"images": [os.path.relpath(second)]}, {}):
            self.assertNotIn("isError", self.call("codex-reply", threadId=tid, prompt="again", **args)["result"])
        run, reply, plain = [json.loads(line)["argv"] for line in self.log.read_text().splitlines()]
        self.assertEqual(run[0], "exec")
        self.assertNotIn("resume", run)
        self.assertEqual(reply[:3], ["exec", "resume", tid])
        for argv, expected in ((run, [str(first), str(second)]), (reply, [str(second)]), (plain, [])):
            self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "-i"], expected)
            self.assertEqual(argv[-1], "-")

    def test_invalid_images_do_not_start_a_turn(self):
        mcp.remember_thread("test-thread", {"cwd": str(self.origin)})
        for name, extra in (("codex", {"cwd": str(self.origin)}), ("codex-reply", {"threadId": "test-thread"})):
            for images in (["~/missing.png"], [str(self.origin)], "file", None, [1]):
                with self.subTest(name=name, images=images):
                    response = self.call(name, prompt="inspect", images=images, **extra)
                    self.assertEqual(response["error"]["code"], -32602)
                    self.assertIn("image", response["error"]["message"].lower())
        self.assertFalse(self.log.exists())

    def test_diff_stat_binary_apply_and_force_cleanup(self):
        self.make_worktree()
        (self.wt / "tracked.txt").write_text("edited\n")
        binary = b"\x00\xfe\x02" * 128
        (self.wt / "binary").write_bytes(binary)
        (self.wt / "new files").mkdir()
        new = Path("new files/notes")
        (self.wt / new).write_text("new\n")
        (self.wt / ".codex-tasks").mkdir()
        (self.wt / ".codex-tasks/summary.md").touch()

        diff = self.worktree("diff")
        self.assertEqual((diff["origin"], diff["worktree"]), (str(self.origin), str(self.wt)))
        self.assertEqual(diff["untracked"], [str(new)])
        self.assertIn("+edited", diff["diff"])
        stat = self.worktree("diff", stat=True)
        self.assertIn("2 files changed", stat["diff"])
        self.assertNotIn("+edited", stat["diff"])

        (self.origin / new.parent).mkdir()
        (self.origin / new).write_text("keep")
        err = self.worktree("apply", cleanup=True, error=True)
        self.assertIn(str(new), err["error"])
        self.assertTrue(self.wt.exists())
        self.assertEqual((self.origin / new).read_text(), "keep")
        self.assertEqual((self.origin / "tracked.txt").read_text(), "initial\n")
        self.assertEqual((self.origin / "binary").read_bytes(), b"\x00\xff\x01")

        self.worktree("apply", force=True, cleanup=True)
        self.assertEqual((self.origin / "binary").read_bytes(), binary)
        self.assertEqual((self.origin / "tracked.txt").read_text(), "edited\n")
        self.assertEqual((self.origin / new).read_text(), "new\n")
        self.assertFalse((self.origin / ".codex-tasks").exists())
        self.assertFalse(self.wt.exists())
        self.assertNotIn(str(self.wt), self.git("worktree", "list", "--porcelain"))

    def test_apply_conflict_keeps_worktree_and_untracked_file(self):
        self.make_worktree()
        (self.wt / "tracked.txt").write_text("worktree\n")
        (self.wt / "new").touch()
        (self.origin / "tracked.txt").write_text("origin\n")
        err = self.worktree("apply", cleanup=True, error=True)
        self.assertIn("patch", err["error"].lower())
        self.assertEqual((self.origin / "tracked.txt").read_text(), "origin\n")
        self.assertFalse((self.origin / "new").exists())
        self.assertTrue(self.wt.is_dir())

    def test_three_way_conflict_preserves_index_and_origin(self):
        self.make_worktree()
        (self.wt / "tracked.txt").write_text("worktree\n")
        (self.origin / "tracked.txt").write_text("origin\n")
        self.git("add", "tracked.txt")
        err = self.worktree("apply", threeWay=True, cleanup=True, error=True)
        self.assertIn("patch", err["error"].lower())
        self.assertEqual(self.git("show", ":tracked.txt"), "origin")
        self.assertEqual((self.origin / "tracked.txt").read_text(), "origin\n")
        self.assertTrue(self.wt.is_dir())

    def test_apply_from_subdirectories_includes_whole_worktree(self):
        self.make_worktree()
        for root in (self.origin, self.wt):
            (root / "project-subdir").mkdir()
        mcp.remember_thread("test-thread", {"cwd": str(self.wt / "project-subdir"),
                                           "origin_cwd": str(self.origin / "project-subdir")})
        (self.wt / "tracked.txt").write_text("edit at repository root\n")
        (self.wt / "new.txt").touch()
        self.worktree("apply", cleanup=True)
        self.assertEqual((self.origin / "tracked.txt").read_text(), "edit at repository root\n")
        self.assertTrue((self.origin / "new.txt").is_file())
        self.assertFalse(self.wt.exists())

    def test_three_way_apply_updates_origin_index(self):
        self.make_worktree()
        (self.wt / "tracked.txt").write_text("staged via three-way\n")
        self.worktree("apply", threeWay=True)
        self.assertEqual(self.git("show", ":tracked.txt"), "staged via three-way")
        self.assertTrue(self.wt.is_dir())

    def test_clean_discards_changes_and_refuses_origin(self):
        self.make_worktree()
        (self.wt / "tracked.txt").write_text("discard me\n")
        self.worktree("clean")
        self.assertFalse(self.wt.exists())
        self.assertEqual((self.origin / "tracked.txt").read_text(), "initial\n")
        mcp.remember_thread("test-thread", {"cwd": str(self.origin), "origin_cwd": str(self.origin)})
        for action in ("diff", "apply", "clean"):
            self.assertIn("separate worktree", self.worktree(action, error=True)["error"])
        self.assertTrue((self.origin / ".git").is_dir())

    def test_clean_prunes_stale_metadata(self):
        self.make_worktree()
        shutil.rmtree(self.wt)
        self.assertIn(str(self.wt), self.git("worktree", "list", "--porcelain"))
        self.assertTrue(self.worktree("clean")["pruned"])
        self.assertNotIn(str(self.wt), self.git("worktree", "list", "--porcelain"))

    def test_worktree_requires_valid_known_thread(self):
        self.assertIn("not found", self.worktree("clean", error=True)["error"])
        invalid = self.call("codex-worktree", action="clean", threadId="../invalid")
        self.assertEqual(invalid["error"]["code"], -32602)

    def test_doctor_reports_health_and_failures(self):
        self.fake.write_text('#!/bin/sh\n[ "$1" != "--version" ] || echo "codex test"\n')
        self.git("init", "-q")
        result = self.call("codex-doctor", cwd=str(self.origin))["result"]
        self.assertFalse(result.get("isError", False))
        report = result["structuredContent"]
        self.assertEqual(json.loads(result["content"][0]["text"]), report)
        self.assertTrue(report["ok"])
        checks = report["checks"]
        self.assertEqual(set(checks), {"codex_bin", "resume_support", "auth", "state_dir", "git_repo"})
        self.assertEqual(checks["codex_bin"]["detail"], "codex test")
        self.assertIn("Inside", checks["git_repo"]["detail"])
        self.assertTrue((mcp.STATE_DIR / "threads").is_dir())
        self.fake.unlink()
        result = self.call("codex-doctor")["result"]
        self.assertTrue(result["isError"])
        self.assertFalse(result["structuredContent"]["ok"])
        self.assertFalse(result["structuredContent"]["checks"]["codex_bin"]["ok"])

    def test_direct_script_bootstraps_and_lists_tools(self):
        env = dict(os.environ, CODEX_BIN=str(self.fake))
        env.pop("PYTHONPATH", None)
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        proc = subprocess.run([sys.executable, "-I", str(SRC / "agy_codex_mcp.py"), "--receipt-only"],
                              cwd=self.root, env=env, input=json.dumps(request) + "\n",
                              capture_output=True, text=True, check=True, timeout=5)
        tools = {t["name"]: t["inputSchema"] for t in json.loads(proc.stdout)["result"]["tools"]}
        for name in ("codex", "codex-reply"):
            self.assertEqual(tools[name]["properties"]["images"]["items"], {"type": "string"})
        self.assertEqual(set(tools["codex-worktree"]["required"]), {"threadId", "action"})
        self.assertIn("cwd", tools["codex-doctor"]["properties"])
