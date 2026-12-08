"""Standalone CLI and registration tests."""
from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import agy_codex_register as register

FAKE_WORKER_CODEX = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time
from pathlib import Path

argv = sys.argv[1:]
prompt = sys.stdin.read()
with open(os.environ["FAKE_WORKER_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "prompt": prompt}) + "\n")

tid = os.environ.get("FAKE_THREAD_ID", "019ab000-1111-2222-3333-444455556666")
out_file = None
if "-o" in argv:
    out_file = Path(argv[argv.index("-o") + 1])

actual_cwd = os.getcwd()
if "--worktree" in argv:
    wt_dir = Path(os.environ["FAKE_WORKTREE_ROOT"]) / f"wt-{tid[:8]}"
    subprocess.run(["git", "-C", actual_cwd, "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    actual_cwd = str(wt_dir)
    sess_dir = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "11" / "29"
    sess_dir.mkdir(parents=True, exist_ok=True)
    (sess_dir / f"rollout-{tid}.jsonl").write_text(
        json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": actual_cwd}}) + "\n",
        encoding="utf-8",
    )
    (wt_dir / "README.md").write_text("updated in worktree\n", encoding="utf-8")
    (wt_dir / "new_slice.py").write_text("VALUE = 42\n", encoding="utf-8")

print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
delay = float(os.environ.get("FAKE_WORKER_DELAY", "0"))
if delay > 0:
    time.sleep(delay)
msg = os.environ.get("FAKE_WORKER_MSG", "Structured audit findings")
if out_file is not None:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(msg + "\n", encoding="utf-8")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 25}}), flush=True)
'''


class AntigravityConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='agy codex ')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.plugin = self.root / '.agents/plugins/codex-reviewer'
        self.legacy = self.plugin / 'mcp_config.json'

    def test_plugin_sync_is_idempotent_and_refreshes_managed_files(self):
        self.assertEqual(register.configure(self.root), self.plugin)
        files = ['plugin.json', 'assets/logo.svg', 'rules/AGENTS.md',
                 'skills/codex-review/SKILL.md', 'skills/codex-debug/SKILL.md',
                 'skills/codex-worktree/SKILL.md']
        for name in files:
            self.assertEqual((self.plugin / name).read_bytes(), (ROOT / name).read_bytes())
        mtimes = [(self.plugin / name).stat().st_mtime_ns for name in files]
        register.configure(self.root)
        self.assertEqual([(self.plugin / name).stat().st_mtime_ns for name in files], mtimes)

        manifest = self.plugin / 'plugin.json'
        manifest.write_text('{"name": "codex-reviewer", "version": "1.0.0"}')
        custom = self.plugin / 'custom.txt'
        custom.write_bytes(b'keep')
        register.configure(self.root)
        self.assertEqual(manifest.read_bytes(), (ROOT / 'plugin.json').read_bytes())
        self.assertEqual(custom.read_bytes(), b'keep')
        self.assertFalse(self.legacy.exists())

    def test_removes_only_the_legacy_server(self):
        self.plugin.mkdir(parents=True)
        other = {'other': {'command': 'another-tool', 'args': ['--mine']}}
        for script in ('src/agy_codex_mcp.py', '.agents/mcp-servers/codex-exec/server.py'):
            for servers, settings in (({}, {}), (other, {}), ({}, {'enabled': True})):
                with self.subTest(script=script, servers=servers, settings=settings):
                    old = {'command': sys.executable, 'args': [str(self.root / script), '--receipt-only']}
                    self.legacy.write_text(json.dumps({'mcpServers': {'codex': old, **servers}, **settings}))
                    register.configure(self.root)
                    if servers or settings:
                        self.assertEqual(json.loads(self.legacy.read_bytes()), {'mcpServers': servers, **settings})
                    else:
                        self.assertFalse(self.legacy.exists())

    def test_preserves_unrelated_or_unreadable_config_verbatim(self):
        self.plugin.mkdir(parents=True)
        for content in (b'{ "mcpServers": { "codex": { "command": "custom", "args": ["/my/server.py"] } } }',
                        b'not JSON', b'\xff', b'[]', b'{"mcpServers": null}'):
            with self.subTest(content=content):
                self.legacy.write_bytes(content)
                register.configure(self.root)
                self.assertEqual(self.legacy.read_bytes(), content)

    def test_finds_installed_bundle(self):
        data = self.root / 'data'
        prefix = self.root / 'venv'
        module = prefix / 'site-packages/agy_codex_register.py'
        with patch.object(register, '__file__', str(module)), \
             patch.object(register.sysconfig, 'get_path', return_value=str(data)), \
             patch.object(sys, 'prefix', str(prefix)):
            with self.assertRaisesRegex(FileNotFoundError, 'plugin bundle'):
                register.configure(self.root)
            # The data scheme takes priority when both locations have a bundle.
            for base in (prefix, data):
                with self.subTest(base=base):
                    source = base / 'share/agy-codex/plugin'
                    for name in register.BUNDLE_FILES:
                        path = source / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes((ROOT / name).read_bytes())
                    (source / 'rules/AGENTS.md').write_text(base.name)
                    plugin = register.configure(self.root)
                    self.assertEqual((plugin / 'rules/AGENTS.md').read_text(), base.name)


class CodexWorkerCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', 'init', str(self.repo)], check=True, capture_output=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.email', 'test@example.com'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.name', 'Test'], check=True)
        (self.repo / 'README.md').write_text('initial\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(self.repo), 'add', 'README.md'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'commit', '-m', 'init'], check=True, capture_output=True)

        self.fake_codex = self.base / 'fake-codex'
        self.fake_codex.write_text(FAKE_WORKER_CODEX, encoding='utf-8')
        self.fake_codex.chmod(self.fake_codex.stat().st_mode | stat.S_IEXEC)
        self.log_file = self.base / 'worker_calls.jsonl'
        self.codex_home = self.base / 'codex_home'
        self.state_dir = self.codex_home / 'state' / 'codex-exec'
        self.wt_root = self.base / 'worktrees'
        self.wt_root.mkdir()
        self.env = dict(
            os.environ,
            CODEX_BIN=str(self.fake_codex),
            CODEX_HOME=str(self.codex_home),
            CODEX_EXEC_STATE_DIR=str(self.state_dir),
            FAKE_WORKER_LOG=str(self.log_file),
            FAKE_WORKTREE_ROOT=str(self.wt_root),
        )
        self.worker_script = str(ROOT / 'src' / 'agy_codex_worker.py')

    def run_worker(self, *args, extra_env=None, cwd=None, check=True):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, self.worker_script, *args],
            cwd=str(cwd or self.repo),
            env=env,
            text=True,
            capture_output=True,
            check=check,
        )

    def logged_calls(self):
        return [json.loads(line) for line in self.log_file.read_text(encoding='utf-8').splitlines()]

    def test_review_ignores_another_projects_research_root(self):
        settings = self.base / 'other' / '.tools' / 'reviewer.json'
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({'model': 'unrelated-model', 'effort_deep': 'low'}))
        self.run_worker('run', '--mode', 'review', '--cwd', str(self.repo), '--prompt', 'Review',
                        extra_env={'RESEARCH_ROOT': str(settings.parents[1]),
                                   'REVIEWER_MODEL': '', 'REVIEWER_EFFORT_DEEP': ''})
        argv = self.logged_calls()[0]['argv']
        self.assertNotIn('unrelated-model', argv)
        self.assertIn('model_reasoning_effort="xhigh"', argv)

    def test_review_picks_up_reviewer_json_and_exact_uuid_reply(self):
        tools_dir = self.repo / '.tools'
        tools_dir.mkdir()
        (tools_dir / 'reviewer.json').write_text(
            json.dumps({'backend': 'codex', 'model': 'gpt-review-pro', 'effort_deep': 'high', 'effort_regular': 'medium'}),
            encoding='utf-8',
        )
        spec_path = self.repo / '.codex-tasks' / 'audit-spec.md'
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        spec_path.write_text('Audit Table 2 against raw logs.\n', encoding='utf-8')

        res = self.run_worker('run', '--mode', 'review', '--cwd', str(self.repo), '--task-id', 't1', '--spec', str(spec_path))
        self.assertIn('=== CODEX_WORKER_RECEIPT ===', res.stdout)
        self.assertIn('thread_id: 019ab000-1111-2222-3333-444455556666', res.stdout)
        exclude = (self.repo / '.git' / 'info' / 'exclude').read_text(encoding='utf-8')
        self.assertIn('.codex-tasks/', exclude)

        first_argv = self.logged_calls()[0]['argv']
        self.assertIn('-s', first_argv)
        self.assertEqual(first_argv[first_argv.index('-s') + 1], 'read-only')
        self.assertIn('gpt-review-pro', first_argv)
        self.assertIn('model_reasoning_effort="high"', first_argv)

        rep = self.run_worker(
            'reply',
            '--thread-id', '019ab000-1111-2222-3333-444455556666',
            '--task-id', 't1-r2',
            '--prompt', 'Verify updated caption.',
        )
        for response, task in ((res, 't1'), (rep, 't1-r2')):
            fields = dict(line.split(': ', 1) for line in response.stdout.splitlines()[1:])
            self.assertEqual(set(fields), {'status', 'thread_id', 'summary_file'})
            self.assertEqual(fields['status'], 'ok')
            self.assertEqual(Path(fields['summary_file']), self.repo / '.codex-tasks' / f'{task}-summary.md')
            self.assertEqual(Path(fields['summary_file']).read_text().strip(), 'Structured audit findings')
        self.assertEqual(rep.returncode, 0)
        second_argv = self.logged_calls()[1]['argv']
        self.assertEqual(second_argv[:3], ['exec', 'resume', '019ab000-1111-2222-3333-444455556666'])
        self.assertIn('sandbox_mode="read-only"', second_argv)
        self.assertIn('gpt-review-pro', second_argv)

    def test_detached_async_cli_poll_wait_cancel(self):
        launched = self.run_worker(
            'run', '--mode', 'review', '--async',
            '--cwd', str(self.repo), '--task-id', 'async-audit',
            '--prompt', 'Async manuscript audit',
            extra_env={'FAKE_WORKER_DELAY': '0.35'},
        )
        self.assertIn('=== CODEX_ASYNC_RECEIPT ===', launched.stdout)
        job_meta = json.loads((self.repo / '.codex-tasks' / 'async-audit-job.json').read_text(encoding='utf-8'))
        job_id = job_meta['job_id']

        polled = json.loads(self.run_worker('poll', '--job-id', job_id, '--json').stdout)
        self.assertEqual(Path(polled['summary_file']), self.repo / '.codex-tasks/async-audit-summary.md')
        listed = json.loads(self.run_worker('poll', '--list', '--json').stdout)
        self.assertEqual([job['job_id'] for job in listed['jobs']], [job_id])

        waited = self.run_worker('wait', '--job-id', job_id, '--timeout', '5', '--json')
        waited_data = json.loads(waited.stdout)
        self.assertEqual(waited_data['status'], 'completed')
        self.assertEqual(set(waited_data), {'status', 'thread_id', 'summary_file'})
        self.assertEqual(Path(waited_data['summary_file']).read_text().strip(), 'Structured audit findings')

        # Test cancelling a slow detached job.
        slow = self.run_worker(
            'run', '--mode', 'review', '--async',
            '--cwd', str(self.repo), '--task-id', 'slow-audit',
            '--prompt', 'Long audit',
            extra_env={'FAKE_WORKER_DELAY': '5.0'},
        )
        self.assertEqual(slow.returncode, 0)
        slow_id = json.loads((self.repo / '.codex-tasks' / 'slow-audit-job.json').read_text(encoding='utf-8'))['job_id']
        cancelled = self.run_worker('cancel', '--job-id', slow_id, '--json')
        self.assertEqual(json.loads(cancelled.stdout)['status'], 'cancelled')

    def test_fast_detached_worker_keeps_completed_state(self):
        spec = importlib.util.spec_from_file_location('worker_under_test', self.worker_script)
        worker = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, self.env):
            spec.loader.exec_module(worker)
            args = worker.build_parser().parse_args([
                'run', '--mode', 'review', '--async', '--startup-wait', '0',
                '--cwd', str(self.repo), '--task-id', 'handoff', '--prompt', 'Review',
            ])
            popen = subprocess.Popen

            def spawn(argv, **kwargs):
                proc = popen(argv, **kwargs)
                if '_worker' not in argv:
                    return proc
                self.addCleanup(proc.wait, timeout=5)
                # If startup needs no input, let the worker finish before the
                # launcher resumes, as can happen when the launcher is preempted.
                if proc.stdin is None:
                    self.assertEqual(proc.wait(timeout=5), 0)
                return proc

            with patch.object(worker.subprocess, 'Popen', spawn), redirect_stdout(StringIO()):
                self.assertEqual(worker.cmd_run(args), 0)

        meta = json.loads((self.repo / '.codex-tasks/handoff-job.json').read_text())
        waited = self.run_worker('wait', '--job-id', meta['job_id'], '--timeout', '5', '--json')
        self.assertEqual(json.loads(waited.stdout)['status'], 'completed')
        finished = json.loads(Path(meta['job_file']).read_text())
        self.assertNotEqual(finished['pid'], os.getpid())
        self.assertEqual(finished['last_event'], 'turn.completed')

    def test_detached_run_and_reply_with_relative_state_dir(self):
        self.env['CODEX_EXEC_STATE_DIR'] = 'relative state'
        tasks = self.repo / '.codex-tasks'
        command = ['run', '--mode', 'review', '--cwd', str(self.repo)]
        for task_id in ('first', 'followup'):
            self.run_worker(*command, '--async', '--task-id', task_id, '--prompt', 'Review', cwd=self.base)
            meta = json.loads((tasks / f'{task_id}-job.json').read_text())
            job_id = meta['job_id']
            waited = self.run_worker('wait', '--job-id', job_id, '--timeout', '5', '--json', cwd=self.base)
            result = json.loads(waited.stdout)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(set(result), {'status', 'thread_id', 'summary_file'})
            self.assertEqual(Path(result['summary_file']).read_text().strip(), 'Structured audit findings')
            self.assertEqual(Path(meta['job_file']), self.base / 'relative state' / 'jobs' / f'{job_id}.json')
            command = ['reply', '--thread-id', result['thread_id']]
        self.assertFalse((self.repo / 'relative state').exists())

    def test_worktree_diff_apply_and_cleanup(self):
        tid = '019ab999-aaaa-bbbb-cccc-ddddeeeeffff'
        res = self.run_worker(
            'run', '--mode', 'code', '--worktree',
            '--cwd', str(self.repo), '--task-id', 'slice-a',
            '--prompt', 'Implement isolated slice',
            extra_env={'FAKE_THREAD_ID': tid},
        )
        self.assertEqual(res.returncode, 0)
        # Main repo is untouched before apply-worktree.
        self.assertEqual((self.repo / 'README.md').read_text(encoding='utf-8'), 'initial\n')
        self.assertFalse((self.repo / 'new_slice.py').exists())

        sessions = json.loads(self.run_worker('sessions', '--cwd', str(self.repo), cwd=self.base).stdout)
        self.assertEqual([(s['threadId'], s['taskId']) for s in sessions], [(tid, 'slice-a')])
        worktree = self.wt_root / f'wt-{tid[:8]}'
        self.assertEqual(json.loads(self.run_worker('sessions', cwd=worktree).stdout), sessions)
        self.assertEqual(json.loads(self.run_worker('sessions', cwd=self.base).stdout), [])
        self.run_worker('resume', '--thread-id', tid, '--prompt', 'Check the changes.',
                        cwd=self.base, extra_env={'FAKE_THREAD_ID': tid})
        resumed = self.logged_calls()[-1]
        self.assertEqual(resumed['argv'][:3], ['exec', 'resume', tid])
        self.assertEqual(Path(resumed['cwd']), worktree)
        self.assertIn('sandbox_mode="workspace-write"', resumed['argv'])

        diff_out = self.run_worker('diff-worktree', '--thread-id', tid)
        self.assertIn('new_slice.py', diff_out.stdout)

        applied = self.run_worker('apply-worktree', '--thread-id', tid, '--cleanup')
        self.assertEqual(applied.returncode, 0)
        self.assertEqual((self.repo / 'README.md').read_text(encoding='utf-8'), 'updated in worktree\n')
        self.assertEqual((self.repo / 'new_slice.py').read_text(encoding='utf-8'), 'VALUE = 42\n')

    def test_resume_native_session_checks_rollout_identity(self):
        tid = '019ab999-aaaa-bbbb-cccc-ddddeeeeffff'
        sessions = self.codex_home / 'sessions'
        sessions.mkdir(parents=True)
        path = sessions / f'rollout-{tid}_segment.jsonl'
        meta = {'type': 'session_meta', 'payload': {'id': 'another-id', 'cwd': str(self.repo)}}
        path.write_text(json.dumps(meta) + '\n')
        command = ['resume', '--thread-id', tid, '--prompt', 'Continue']
        self.assertNotEqual(self.run_worker(*command, check=False).returncode, 0)
        self.assertFalse(self.log_file.exists())
        meta['payload']['id'] = tid
        path.write_text(json.dumps(meta) + '\n')
        self.run_worker(*command, cwd=self.base, extra_env={'FAKE_THREAD_ID': tid})
        resumed = self.logged_calls()[0]
        self.assertEqual(resumed['argv'][:3], ['exec', 'resume', tid])
        self.assertEqual(Path(resumed['cwd']), self.repo)
        self.assertIn('sandbox_mode="read-only"', resumed['argv'])


if __name__ == '__main__':
    unittest.main()
