"""Standalone MCP bridge tests."""
import importlib.util
import os
from pathlib import Path
import queue
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(0, str(ROOT / "src"))

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, time
prompt = sys.stdin.read()
with open(os.environ["FAKE_ARGV_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "prompt": prompt}) + "\n")
tid = os.environ.get("FAKE_THREAD_ID", "thread-1")
print(json.dumps({"type": "thread.started", "thread_id": tid}), flush=True)
delay = float(os.environ.get("FAKE_CODEX_DELAY", "0"))
if delay > 0:
    time.sleep(delay)
reply_text = os.environ.get("FAKE_REPLY_TEXT", "Independent review")
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": reply_text}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12, "cached_input_tokens": 4, "output_tokens": 8}}), flush=True)
'''


def load_bridge(tmp):
    os.environ['CODEX_EXEC_STATE_DIR'] = str(Path(tmp) / 'state')
    spec = importlib.util.spec_from_file_location(
        'codex_exec', ROOT / 'src/agy_codex_mcp.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CodexExecBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / 'codex'
        fake.write_text(FAKE_CODEX)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log = Path(self.tmp.name) / 'argv.log'
        env = patch.dict(os.environ, {'FAKE_ARGV_LOG': str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        self.bridge = load_bridge(self.tmp.name)
        self.bridge.CODEX_BIN = str(fake)
        quiet = patch.object(self.bridge, 'send_message')
        quiet.start()
        self.addCleanup(quiet.stop)

    def call(self, name, **args):
        request = {'id': 1, 'params': {'name': name, 'arguments': args}}
        return self.bridge.handle_call(request, queue.Queue(), [])

    def argv_calls(self):
        import json
        return [json.loads(x)['argv'] for x in self.log.read_text(encoding='utf-8').splitlines()]

    def logged_records(self):
        import json
        return [json.loads(x) for x in self.log.read_text(encoding='utf-8').splitlines()]

    def test_reply_keeps_model_config_and_sandbox(self):
        first = self.call('codex', prompt='Review', model='gpt-test', sandbox='read-only',
                          config={'model_reasoning_effort': 'high'}, cwd=self.tmp.name)
        self.assertEqual(first['result']['structuredContent'],
                         {'threadId': 'thread-1', 'content': 'Independent review'})
        self.call('codex-reply', prompt='Follow up', threadId='thread-1')
        resumed = self.argv_calls()[1]
        self.assertEqual(resumed[:3], ['exec', 'resume', 'thread-1'])
        for flag in ('gpt-test', 'sandbox_mode="read-only"', 'model_reasoning_effort="high"'):
            self.assertIn(flag, resumed)

    def test_receipt_only_keeps_answers_and_events_out_of_host_context(self):
        answer = 'private review findings ' * 1000
        with patch.object(self.bridge, 'RECEIPT_ONLY', True), patch.dict(os.environ, {'FAKE_REPLY_TEXT': answer}):
            first = self.call('codex', prompt='Review', cwd=self.tmp.name, taskId='audit')
            reply = self.call('codex-reply', prompt='Revise', threadId='thread-1', taskId='audit')
            start = self.call('codex', prompt='Inspect', cwd=self.tmp.name, **{'async': True})
            job = start['result']['structuredContent']['jobId']
            done = self.call('codex-wait', jobId=job, timeoutSeconds=5)
            status = self.call('codex-status', jobId=job)
            for response in (first, reply, done, status):
                self.assertNotIn('private review findings', str(response))
                fields = response['result']['structuredContent']
                self.assertEqual(set(fields), {'status', 'threadId', 'summaryFile'})
                self.assertEqual(Path(fields['summaryFile']).read_text().rstrip(), answer.rstrip())
            self.assertNotEqual(first['result']['structuredContent']['summaryFile'],
                                reply['result']['structuredContent']['summaryFile'])
            self.assertNotIn('private review findings', str(self.bridge.send_message.call_args_list))

    def test_find_saved_threads_after_bridge_restart(self):
        project = Path(self.tmp.name)
        other = project / 'other'
        other.mkdir()
        self.call('codex', prompt='First', cwd=str(project), taskId='round-one')
        with patch.dict(os.environ, {'FAKE_THREAD_ID': 'thread-2'}):
            self.call('codex', prompt='Second', cwd=str(project), taskId='round-two')
        with patch.dict(os.environ, {'FAKE_THREAD_ID': 'thread-3'}):
            self.call('codex', prompt='Elsewhere', cwd=str(other))
        self.bridge = load_bridge(self.tmp.name)
        threads = self.call('codex-sessions', cwd=str(project))['result']['structuredContent']['sessions']
        self.assertEqual([(s['threadId'], s['taskId']) for s in threads],
                         [('thread-2', 'round-two'), ('thread-1', 'round-one')])
        self.assertEqual(self.call('codex-sessions', cwd=str(project), limit=1)['result']['structuredContent'],
                         {'sessions': threads[:1]})
        self.bridge.CODEX_BIN = str(project / 'codex')
        with patch.object(self.bridge, 'send_message'):
            self.call('codex-reply', threadId=threads[1]['threadId'], prompt='Continue first', taskId='round-three')
        latest = self.call('codex-sessions', cwd=str(project), limit=1)['result']['structuredContent']['sessions'][0]
        self.assertEqual((latest['threadId'], latest['taskId']), ('thread-1', 'round-three'))

    def test_default_sandbox_is_read_only_and_prompt_file_supported(self):
        spec_file = Path(self.tmp.name) / 'brief.md'
        spec_file.write_text('Audit section 4 tables.', encoding='utf-8')
        res = self.call('codex', promptFile=str(spec_file), cwd=self.tmp.name)
        self.assertNotIn('isError', res['result'])
        argv = self.argv_calls()[0]
        self.assertIn('--sandbox', argv)
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
        self.assertEqual(self.logged_records()[0]['prompt'], 'Audit section 4 tables.')

        bad_wt = self.call('codex', prompt='Write', sandbox='read-only', worktree=True, cwd=self.tmp.name)
        self.assertIn('error', bad_wt)

    def test_async_job_lifecycle_and_async_reply(self):
        with patch.dict(os.environ, {'FAKE_CODEX_DELAY': '0.35'}):
            started = self.call(
                'codex',
                prompt='Deep async review',
                model='gpt-async',
                config={'model_reasoning_effort': 'xhigh'},
                cwd=self.tmp.name,
                taskId='deep-r1',
                **{'async': True},
            )
            sc = started['result']['structuredContent']
            job_id = sc['jobId']
            self.assertIn(sc['status'], ('running', 'completed'))

            # Bounded short wait while still running returns timedOut cleanly without isError.
            short_wait = self.call('codex-wait', jobId=job_id, timeoutSeconds=0.02)
            if short_wait['result']['structuredContent']['status'] == 'running':
                self.assertTrue(short_wait['result']['structuredContent'].get('timedOut'))
                self.assertNotIn('isError', short_wait['result'])

            # Full wait resolves final content and threadId.
            done = self.call('codex-wait', jobId=job_id, timeoutSeconds=5.0)
            done_sc = done['result']['structuredContent']
            self.assertEqual(done_sc['status'], 'completed')
            self.assertEqual(done_sc['threadId'], 'thread-1')
            self.assertEqual(done_sc['content'], 'Independent review')
            self.assertTrue(Path(done_sc['summaryFile']).is_file())

            status_list = self.call('codex-status')
            self.assertGreaterEqual(len(status_list['result']['structuredContent']['jobs']), 1)

        # Async follow-up reply preserves thread model, effort, and read-only sandbox.
        rep_start = self.call('codex-reply', prompt='Check revised eq 3', threadId='thread-1', **{'async': True})
        rep_job = rep_start['result']['structuredContent']['jobId']
        rep_done = self.call('codex-wait', jobId=rep_job, timeoutSeconds=5.0)
        self.assertEqual(rep_done['result']['structuredContent']['status'], 'completed')
        resumed = self.argv_calls()[1]
        self.assertEqual(resumed[:3], ['exec', 'resume', 'thread-1'])
        for flag in ('gpt-async', 'sandbox_mode="read-only"', 'model_reasoning_effort="xhigh"'):
            self.assertIn(flag, resumed)

    def test_async_parallel_batch_wait_and_cancel(self):
        with patch.dict(os.environ, {'FAKE_CODEX_DELAY': '0.25'}):
            j1 = self.call('codex', prompt='Split A', cwd=self.tmp.name, **{'async': True})['result']['structuredContent']['jobId']
            j2 = self.call('codex', prompt='Split B', cwd=self.tmp.name, **{'async': True})['result']['structuredContent']['jobId']
            batch = self.call('codex-wait', jobIds=[j1, j2], timeoutSeconds=5.0)['result']['structuredContent']
            self.assertTrue(batch['allDone'])
            self.assertFalse(batch['timedOut'])
            self.assertEqual([item['status'] for item in batch['jobs']], ['completed', 'completed'])

        with patch.dict(os.environ, {'FAKE_CODEX_DELAY': '5.0'}):
            slow = self.call('codex', prompt='Long job', cwd=self.tmp.name, **{'async': True})['result']['structuredContent']['jobId']
            cancelled = self.call('codex-cancel', jobId=slow)['result']['structuredContent']
            self.assertEqual(cancelled['status'], 'cancelled')
            waited = self.call('codex-wait', jobId=slow, timeoutSeconds=1.0)
            self.assertTrue(waited['result'].get('isError'))
            self.assertEqual(waited['result']['structuredContent']['status'], 'cancelled')

    def test_invalid_thread_id_rejected(self):
        reply = self.call('codex-reply', prompt='x', threadId='../../etc/passwd')
        self.assertEqual(reply['error']['message'], 'invalid threadId')

    def test_stdio_concurrent_calls_and_ping_do_not_block(self):
        import json, subprocess, sys, time
        env = dict(
            os.environ,
            CODEX_BIN=self.bridge.CODEX_BIN,
            CODEX_EXEC_STATE_DIR=str(Path(self.tmp.name) / 'stdio-state'),
            FAKE_ARGV_LOG=str(self.log),
            FAKE_CODEX_DELAY='0.35',
        )
        server_py = str(ROOT / 'src/agy_codex_mcp.py')
        proc = subprocess.Popen(
            [sys.executable, server_py],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            def send(obj):
                proc.stdin.write((json.dumps(obj) + '\n').encode('utf-8'))
                proc.stdin.flush()

            t0 = time.monotonic()
            # Dispatch two slow tools/call requests + an immediate ping concurrently!
            send({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                  'params': {'name': 'codex', 'arguments': {'prompt': 'P1', 'cwd': self.tmp.name}}})
            send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                  'params': {'name': 'codex', 'arguments': {'prompt': 'P2', 'cwd': self.tmp.name}}})
            send({'jsonrpc': '2.0', 'id': 3, 'method': 'ping', 'params': {}})
            proc.stdin.close()

            responses = {}
            for raw in iter(proc.stdout.readline, b''):
                msg = json.loads(raw.decode('utf-8'))
                if 'id' in msg:
                    responses[msg['id']] = (time.monotonic() - t0, msg)
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        self.assertEqual(set(responses.keys()), {1, 2, 3})
        # Ping answered immediately while both 0.35s calls were still running!
        self.assertLess(responses[3][0], 0.25)
        # Two 0.35s calls ran concurrently rather than serially (< 0.65s total).
        self.assertLess(max(responses[1][0], responses[2][0]), 0.68)
