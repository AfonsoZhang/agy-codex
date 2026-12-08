# agy-codex

Codex is excellent at writing code. Over time, we've found it harder to talk
through a change with Codex or pick up a conversation where we left off.
It increasingly feels like a tool we reach for once we know what we want to build.

That's why we built `agy-codex`. Antigravity or Claude Code can submit a task
to Codex for asynchronous execution. For example, when you ask for a migration
review, the plugin starts `codex exec` in the background and returns a job ID.
Codex reviews the patch and writes its findings to a file. Use the job ID to
check progress, then use the Codex thread ID to ask “Which callers would this
break?” with the review still in context.

To save input tokens in the host conversation, the plugin sends Antigravity
a short completion receipt by default. It contains the status, Codex thread ID,
and path to the full review. If you only need the finding about one caller,
Antigravity can read that passage. The rest of the review stays on disk.

Use `--async` on the CLI or `async: true` via MCP. Both share job and thread
records, so you can start a review in chat and check it from your terminal.
For parallel coding tasks, `--worktree` gives each task its own Git worktree
so you can inspect the changes separately. Saved sessions are available in
`~/.codex/state/codex-exec/`.

## Install

Use Python 3.9 or newer and a signed-in Codex CLI on PATH. From this checkout:

```sh
uv tool install .
agy-codex-register --project /path/to/project
```

Restart Antigravity in the target project to load its project-local
`codex-reviewer` plugin. For Claude Code, pass `--host claude` to the same
registration command. The installer preserves custom server commands. You can
also run `pip install .` in a virtual environment and use the CLI from there.

Use `agy-codex --help` for the CLI or `agy-codex-mcp` for standalone stdio.
Antigravity registration uses `--receipt-only` and returns a result-file path.
Claude registration returns the response inline. Both default to read-only
execution. Set `CODEX_EXEC_STATE_DIR` to override the shared state directory.
In review mode, the CLI looks for the first readable JSON object among
`.agy-codex.json` and `.agents/agy-codex.json` in the target project,
`$XDG_CONFIG_HOME/agy-codex/config.json` (default `~/.config/agy-codex/config.json`),
then the project's `.tools/reviewer.json`. Override individual values with
`AGY_CODEX_MODEL`, `AGY_CODEX_EFFORT_DEEP`, or `AGY_CODEX_EFFORT_REGULAR`.
The corresponding `REVIEWER_*` variables also work.

`agy-codex doctor` checks authentication with `codex login status`.
Use `agy-codex gc --include-tasks --dry-run` to preview cleanup of project task
files. GC preserves active job files and empty summary reservations whose jobs
have not been confirmed finished.

## MCP Tools & Asynchronous Execution

Deep reviews at `high` / `xhigh` effort or parallel split reviews can run 10–30+ minutes. The MCP server handles `tools/call` requests concurrently on worker threads and supports both synchronous calls and non-blocking async jobs:

| Tool | Purpose |
|---|---|
| `codex` | Start a new Codex session (`sandbox: "read-only"` default; accepts `prompt`, `promptFile`, `model`, `config`, `sandbox`, `cwd`, `worktree`, `taskId`, `async`). Synchronous calls return `{status, threadId, summaryFile}` with `--receipt-only` and `{threadId, content}` otherwise; `async: true` returns `{jobId, status, threadId, summaryFile}` immediately. |
| `codex-sessions` | List saved worker and MCP threads for the specified project or worktree (`cwd`, default current directory). Returns `threadId`, last recorded `taskId` and `updatedAt`, newest first (`limit` defaults to 20). |
| `codex-reply` | Continue an existing thread by exact `threadId`, preserving saved `model`, `config`, `sandbox`, and worktree `cwd`. Supports `promptFile` and `async: true`. |
| `codex-status` | Non-blocking check for one `jobId` (with dead-worker reconciliation) or list of recent async jobs when `jobId` is omitted. |
| `codex-wait` | Wait up to `timeoutSeconds` (default `60`, max `600`) for one `jobId` or parallel `jobIds: [...]`. Returns `{status: "running", timedOut: true}` cleanly if still running so bounded waits never trigger hard MCP timeouts. |
| `codex-cancel` | Terminate a running async `jobId` cleanly (`SIGTERM` → `SIGKILL`) and record `status: "cancelled"`. |

## Antigravity CLI Orchestration (`agy-codex`)

On Antigravity, dispatching `agy-codex` via `run_command` (`WaitMsBeforeAsync: 500`, `NotificationTimeoutSeconds: 600`) keeps the main turn non-blocking and wakes the agent reactively when Codex finishes—with zero polling:

```bash
# 1. Reactive background review on Antigravity (recommended with WaitMsBeforeAsync: 500)
agy-codex run \
  --mode review --cwd /abs/path/to/project --task-id round1-audit \
  --spec /abs/path/to/project/.codex-tasks/round1-audit-spec.md

# 2. Detached daemon mode (--async) + non-blocking poll / batch wait / cancel
agy-codex run \
  --mode review --async --cwd /abs/path/to/project --task-id split-b \
  --spec /abs/path/to/project/.codex-tasks/split-b-spec.md
agy-codex poll --job-id <JOB_ID>
agy-codex wait --job-id <JOB_A> --job-id <JOB_B> --timeout 300
agy-codex cancel --job-id <JOB_ID>

# 3. Exact-UUID follow-up & isolated parallel worktrees (--mode code --worktree)
agy-codex sessions --cwd /abs/path/to/project
agy-codex resume --thread-id <THREAD_ID> --spec <followup.md>
agy-codex diff-worktree --thread-id <THREAD_ID>
agy-codex apply-worktree --thread-id <THREAD_ID> --cleanup
```

After restarting Antigravity, select the intended thread from the project list. The `resume` command also accepts an exact native Codex session ID when its local rollout is available. The existing `reply` command remains an alias.

## Argument Mapping

| Argument | `codex exec` invocation |
|---|---|
| `prompt` / `promptFile` / `--spec` | Piped as UTF-8 on `stdin` (no shell quoting or argv length limits) |
| `sandbox` (default `"read-only"`) | `--sandbox MODE` on `run`, `-c sandbox_mode="MODE"` on `resume` |
| `model` | `-m MODEL` (defaults to `REVIEWER_MODEL` / `.tools/reviewer.json` in `review` mode) |
| `config` `{"model_reasoning_effort": "xhigh"}` | `-c model_reasoning_effort="xhigh"` |
| `cwd` | `--cd DIR` on `run`; subprocess `cwd` (`actual_cwd`) on `resume` |
| `worktree: true` / `--worktree` | `--worktree` on `run`; resolves isolated worktree path from `~/.codex/sessions/` |

Debugging: `CODEX_EXEC_DEBUG_LOG=/path/to/log` records MCP requests and exact `codex exec` invocations; `CODEX_BIN` overrides the `codex` binary path.

## Development

Run `python3 -m unittest discover -s tests` from the checkout.
