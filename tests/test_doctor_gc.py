"""CLI and registration tests isolated from the user's Codex and host configuration."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import agy_codex_register as register
import agy_codex_worker as worker


THREAD = "019ab000-1111-2222-3333-444455556666"
FAKE_CODEX = """#!/bin/sh
case "$*" in
    "--version") echo "codex-cli 1.2.3" ;;
    "exec resume --help") exit "${RESUME_EXIT:-0}" ;;
    "login status")
        echo "secret login output"
        echo "secret login error" >&2
        exit "${LOGIN_EXIT:-0}" ;;
    exec*)
        cat > "$PROMPT_LOG"
        echo '{"type":"thread.started","thread_id":"%s"}'
        echo '{"type":"turn.completed"}' ;;
    *) exit 2 ;;
esac
""" % THREAD


class WorkerMaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.codex_home = self.home / ".codex"
        self.state = self.codex_home / "state"
        self.prompt_log = self.root / "prompt"
        self.binary = self.root / "fake-codex"
        self.binary.write_text(FAKE_CODEX)
        self.binary.chmod(0o700)
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.root), os.defpath]),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "RESEARCH_ROOT": str(self.root / "research"),
            "PROMPT_LOG": str(self.prompt_log),
        }
        for change in (patch.dict(os.environ, env, clear=True),
                       patch.multiple(worker, CODEX_HOME=self.codex_home,
                                      STATE_DIR=self.state, CODEX_BIN=self.binary.name)):
            change.start()
            self.addCleanup(change.stop)

    def cli(self, *args, status=0):
        output, errors = StringIO(), StringIO()
        with patch.object(sys, "argv", ["agy-codex", *args]), redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(worker.main(), status, errors.getvalue())
        self.assertEqual(errors.getvalue(), "")
        return output.getvalue()

    def write(self, path, content, old=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if old:
            stamp = time.time() - 8 * 86400
            os.utime(path, (stamp, stamp))
        return path

    def test_config_priority_and_environment_overrides(self):
        files = [
            self.project / ".tools/reviewer.json",
            Path(os.environ["XDG_CONFIG_HOME"]) / "agy-codex/config.json",
            self.project / ".agents/agy-codex.json",
            self.project / ".agy-codex.json",
        ]
        for index, path in enumerate(files):
            model = "model-" + str(index)
            self.write(path, json.dumps({"model": model, "effort_deep": "high", "effort_regular": "low"}))
            self.assertEqual(worker.load_reviewer_defaults(self.project), (model, "high"))
            self.assertEqual(worker.load_reviewer_defaults(self.project, "regular"), (model, "low"))
        os.environ.update(REVIEWER_MODEL="old", REVIEWER_EFFORT_DEEP="medium", REVIEWER_EFFORT_REGULAR="high")
        self.assertEqual(worker.load_reviewer_defaults(self.project), ("old", "medium"))
        self.assertEqual(worker.load_reviewer_defaults(self.project, "regular"), ("old", "high"))
        os.environ.update(AGY_CODEX_MODEL="new", AGY_CODEX_EFFORT_DEEP="max", AGY_CODEX_EFFORT_REGULAR="low")
        self.assertEqual(worker.load_reviewer_defaults(self.project), ("new", "max"))
        self.assertEqual(worker.load_reviewer_defaults(self.project, "regular"), ("new", "low"))

    def test_review_profile_is_sent_saved_and_overridable(self):
        run = ["run", "--mode", "review", "--cwd", str(self.project), "--prompt", "Audit"]
        resume = ["resume", "--thread-id", THREAD, "--prompt", "Audit"]
        saved = self.state / "threads" / (THREAD + ".json")
        for argv, profile in [(run, "code"), (run + ["--profile", "paper"], "paper"),
                              (resume, "paper"), (resume + ["--profile", "code"], "code"),
                              (["reply", *resume[1:]], "code")]:
            with self.subTest(argv=argv):
                self.cli(*argv)
                guardrail = worker.PAPER_REVIEW_GUARDRAIL if profile == "paper" else worker.REVIEW_GUARDRAIL
                self.assertEqual(self.prompt_log.read_text(), "Audit" + guardrail)
                self.assertEqual(json.loads(saved.read_text())["profile"], profile)
        self.assertIn("symbol identifiers", worker.REVIEW_GUARDRAIL)
        self.assertIn("missing experimental numbers", worker.PAPER_REVIEW_GUARDRAIL)
        data = json.loads(saved.read_text())
        del data["profile"]
        saved.write_text(json.dumps(data))
        self.cli(*resume)
        self.assertEqual(self.prompt_log.read_text(), "Audit" + worker.REVIEW_GUARDRAIL)
        self.cli(*resume, "--profile", "paper", "--sandbox", "workspace-write")
        self.assertEqual(self.prompt_log.read_text(), "Audit" + worker.WRITE_GUARDRAIL)
        self.cli(*resume, "--no-guardrail")
        self.assertEqual(self.prompt_log.read_text(), "Audit")

    def doctor(self, status=0):
        output = self.cli("doctor", "--cwd", str(self.project), "--json", status=status)
        self.assertNotIn("secret", output)
        report = json.loads(output)
        self.assertEqual(report["ok"], status == 0)
        return report["checks"]

    def test_doctor_healthy_and_missing_binary(self):
        checks = self.doctor()
        self.assertEqual(set(checks), {"codex_bin", "resume_support", "auth", "state_dir", "git_repo"})
        self.assertTrue(all(check["ok"] for check in checks.values()))
        self.assertIn("1.2.3", checks["codex_bin"]["detail"])
        self.assertIn("--skip-git-repo-check", checks["git_repo"]["detail"])
        for name in ("jobs", "threads"):
            self.assertEqual(list((self.state / name).iterdir()), [])
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        with patch.object(worker, "CODEX_BIN", str(self.binary)):
            self.assertIn("Inside", self.doctor()["git_repo"]["detail"])
        self.binary.unlink()
        checks = self.doctor(status=1)
        for name in ("codex_bin", "resume_support", "auth"):
            self.assertFalse(checks[name]["ok"])

    def test_doctor_preserves_login_failure_with_local_credentials(self):
        os.environ["LOGIN_EXIT"] = "1"
        self.assertFalse(self.doctor(status=1)["auth"]["ok"])
        os.environ["OPENAI_API_KEY"] = "secret environment token"
        self.assertFalse(self.doctor(status=1)["auth"]["ok"])
        self.write(self.codex_home / "auth.json", "secret credentials")
        del os.environ["OPENAI_API_KEY"]
        self.assertFalse(self.doctor(status=1)["auth"]["ok"])
        os.environ["LOGIN_EXIT"] = "0"
        os.environ["RESUME_EXIT"] = "1"
        self.assertFalse(self.doctor(status=1)["resume_support"]["ok"])
        del os.environ["RESUME_EXIT"]
        (self.state / "threads").rmdir()
        self.write(self.state / "threads", "")
        self.assertFalse(self.doctor(status=1)["state_dir"]["ok"])

    def gc(self, *args):
        return json.loads(self.cli("gc", "--cwd", str(self.project), "--json", *args))

    def test_gc_terminal_active_orphan_and_project_files(self):
        jobs = self.state / "jobs"
        removable, kept = [], []
        for status in ("completed", "failed", "cancelled", "queued", "running", "unknown"):
            paths = removable if status in ("completed", "failed", "cancelled") else kept
            paths.append(self.write(jobs / (status + ".json"), json.dumps({"status": status, "pid": os.getpid()}), True))
            for suffix in (".events.jsonl", ".worker.log", ".prompt.txt"):
                paths.append(self.write(jobs / (status + suffix), "data", True))
        removable.append(self.write(jobs / "orphan.events.jsonl", "orphan", True))
        kept.extend([self.write(jobs / "orphan.worker.log", "new"), self.write(jobs / "scratch.txt", "old", True),
                     self.write(jobs / "broken.json", "{", True), self.write(jobs / "broken.prompt.txt", "old", True)])
        task_dir = self.project / ".codex-tasks"
        task = self.write(task_dir / "nested/report.md", "report", True)
        kept.append(self.write(task_dir / "fresh.md", "fresh"))
        outside = self.write(self.root / "outside/private", "private", True)
        (task_dir / "linked-dir").symlink_to(outside.parent, target_is_directory=True)
        kept.append(outside)
        expected = {"removed_files": len(removable), "reclaimed_bytes": sum(p.stat().st_size for p in removable)}
        self.assertEqual(self.gc("--dry-run"), dict(dry_run=True, **expected))
        self.assertTrue(all(p.is_file() for p in removable + kept))
        self.assertEqual(self.gc(), dict(dry_run=False, **expected))
        self.assertTrue(all(not p.exists() for p in removable))
        self.assertTrue(task.exists())
        for dry_run in (True, False):
            result = self.gc("--include-tasks", *(["--dry-run"] if dry_run else []))
            self.assertEqual(result, {"dry_run": dry_run, "removed_files": 1, "reclaimed_bytes": 6})
            self.assertEqual(task.exists(), dry_run)
        self.assertTrue(all(p.is_file() for p in kept))

    def test_gc_preserves_task_files_and_distinct_summary_reservations(self):
        tasks = self.project / ".codex-tasks"
        tasks.mkdir()
        records = self.state / "jobs"
        summaries = []
        for status in ("queued", "running", "completed"):
            path = worker.reserve_summary(tasks, "audit")
            summaries.append(path)
            if status == "running":
                path.write_text("output in progress")
            self.write(records / (status + ".json"), json.dumps({
                "status": status, "task_id": "audit", "summary_file": str(path),
            }))
        receipt = self.write(tasks / "audit-job.json", '{"job_id":"running"}')
        unpublished = worker.reserve_summary(tasks, "starting")
        for dry_run in (True, False):
            result = self.gc("--include-tasks", "--older-than", "0", *(["--dry-run"] if dry_run else []))
            self.assertEqual(result["removed_files"], 2)  # completed job and its empty summary
            self.assertEqual(summaries[2].exists(), dry_run)
            self.assertTrue(all(p.exists() for p in [*summaries[:2], receipt, unpublished]))
        self.assertNotIn(worker.reserve_summary(tasks, "audit"), summaries[:2])

    def test_gc_threads_require_opt_in_and_preserve_live_worktrees(self):
        threads = self.state / "threads"
        wt = self.root / "worktree"
        wt.mkdir()
        paths = {}
        for name, cwd in [("origin", self.project), ("missing", self.root / "gone"), ("live", wt), ("fresh", self.project)]:
            paths[name] = self.write(threads / (name + ".json"), json.dumps({
                "cwd": str(cwd), "origin_cwd": str(self.project)}), old=name != "fresh")
        self.assertEqual(self.gc()["removed_files"], 0)
        self.assertEqual(self.gc("--prune-threads", "--older-than", "8.5")["removed_files"], 0)
        self.assertEqual(self.gc("--prune-threads")["removed_files"], 2)
        self.assertEqual({k for k, p in paths.items() if p.exists()}, {"live", "fresh"})

    def test_task_cleanup_cannot_bypass_state_retention(self):
        state = self.project / ".codex-tasks/state"
        with patch.object(worker, "STATE_DIR", state):
            record = self.write(state / "jobs/active.json", '{"status":"queued","pid":null}', True)
            log = self.write(state / "jobs/active.worker.log", "", True)
            thread = self.write(state / "threads/saved.json", json.dumps({"cwd": str(self.root / "gone")}), True)
            for dry_run in (True, False):
                result = self.gc("--include-tasks", *(["--dry-run"] if dry_run else []))
                self.assertEqual(result["removed_files"], 0)
            self.assertTrue(all(path.exists() for path in (record, log, thread)))

    def test_gc_validates_age_and_prunes_git_only_on_real_run(self):
        for value in ("-1", "nan"):
            with self.subTest(value=value), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as raised:
                worker.build_parser().parse_args(["gc", "--older-than", value])
            self.assertEqual(raised.exception.code, 2)
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        command = ["git", "-C", str(self.project), "worktree", "prune"]
        with patch.object(worker.subprocess, "run", wraps=subprocess.run) as run:
            self.gc("--dry-run")
            self.assertFalse(any(c.args[0] == command for c in run.call_args_list))
            self.gc("--older-than", "0")
            self.assertTrue(any(c.args[0] == command for c in run.call_args_list))

    def test_registration_excludes_plugin_in_common_git_directory(self):
        git_dir = self.root / "git metadata"
        subprocess.run(["git", "init", "-q", "--separate-git-dir", str(git_dir), str(self.project)], check=True)
        exclude = self.write(git_dir / "info/exclude", "prior-entry")
        for project in (self.project, self.project / "nested"):
            project.mkdir(exist_ok=True)
            path = register.configure(project)
            register.configure(project)
            subprocess.run(["git", "-C", str(project), "check-ignore", "-q", str(path)], check=True)
        self.assertEqual(exclude.read_text().splitlines(), [
            "prior-entry", ".agents/plugins/codex-reviewer/", "nested/.agents/plugins/codex-reviewer/"])

    def test_global_claude_registration_uses_profile_directory(self):
        profile = self.root / "claude-profile"
        os.environ["CLAUDE_CONFIG_DIR"] = str(profile)
        path = register.configure(self.project, host="claude", global_scope=True)
        self.assertEqual(path, profile / ".claude.json")
        self.assertIn("codex", json.loads(path.read_text())["mcpServers"])
        self.assertFalse((self.home / ".claude.json").exists())
        override = self.root / "custom.json"
        os.environ["CLAUDE_CONFIG_PATH"] = str(override)
        self.assertEqual(register.configure(self.project, host="claude", global_scope=True), override)

    def test_global_registration_paths_and_settings(self):
        for overrides in (False, True):
            if overrides:
                os.environ.update(GEMINI_CONFIG_DIR=str(self.root / "gemini"), CLAUDE_CONFIG_PATH=str(self.root / "claude/user.json"))
            gemini = Path(os.environ.get("GEMINI_CONFIG_DIR", self.home / ".gemini/config"))
            plugin = gemini / "plugins/codex-reviewer"
            self.assertEqual(register.configure(self.project, global_scope=True), plugin / "mcp_config.json")
            self.assertIn("--receipt-only", json.loads((plugin / "mcp_config.json").read_text())["mcpServers"]["codex"]["args"])
            self.assertTrue((plugin / "plugin.json").is_file())
            claude = Path(os.environ.get("CLAUDE_CONFIG_PATH", self.home / ".claude.json"))
            existing = {"theme": "dark", "mcpServers": {"other": {"command": "custom"}}}
            self.write(claude, json.dumps(existing))
            with patch.object(sys, "argv", ["agy-codex-register", "--global", "--host", "claude", "--project", str(self.project)]), redirect_stdout(StringIO()):
                register.main()
            data = json.loads(claude.read_text())
            self.assertEqual(data["mcpServers"].pop("codex")["command"], sys.executable)
            self.assertEqual(data, existing)
        self.assertEqual(list(self.project.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
