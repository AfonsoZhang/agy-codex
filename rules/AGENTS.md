# Delegating to Codex

Use the bundled `codex` MCP tool for independent reviews, difficult diagnoses,
or coding tasks that can run in an isolated Git worktree.
Set `cwd` to the absolute project path and give each task a distinct `taskId`.

## Receipts

The server starts with `--receipt-only` and returns `{status, threadId, summaryFile}`.
Async launches also return a `jobId`. Keep it for job control.
Use `read_file` on just the relevant sections of the final `summaryFile`.

## Background execution

For high or xhigh reasoning effort or parallel tasks, pass `async: true`.
Write long UTF-8 briefs under `.codex-tasks/<taskId>-spec.md` and pass the
absolute path as `promptFile`. Continue independent work while Codex runs.
Use bounded `codex-wait` calls with `jobId` (or `jobIds`) and `timeoutSeconds`.
If still running, wait again. Use `codex-status` to inspect or `codex-cancel` to stop a job.
When `agy-codex` is on PATH, `run_command` can launch `agy-codex run` with
`WaitMsBeforeAsync: 500` for a completion notification without polling.

## Threads and writes

Default to `sandbox: "read-only"` for reviews, audits, and diagnosis.
Continue a conversation with `codex-reply` using its exact `threadId`.
Recover a forgotten ID with `codex-sessions` and the project's `cwd`, matching the task.
For parallel writes, give each task its own `sandbox: "workspace-write"` session
with `worktree: true`. Inspect its diff and test it inside that worktree
before applying verified changes to the main working tree.
