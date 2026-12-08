# agy-codex

用 **Antigravity + Codex** 替代 Claude Code：在 Antigravity 里讨论需求、定方案，再通过 `agy-codex` 把实现和代码审查交给 Codex。整套流程无需 Claude 账号。

中文开发者社区曾集中反馈 Claude 账号被封，中国大陆也不在 Anthropic 的支持地区之列。对于因此想换掉 Claude Code 的开发者，Antigravity 可以从项目开始就作为对话入口，之后每次改代码、看审查结果，也都在这里继续。[社区反馈汇总](https://dev.agent.space/zh-hans/blog/claude-code-account-suspended-china) · [Anthropic 支持地区政策](https://www.anthropic.com/legal/supported-regions)

比如，你让 Codex 审查一次数据库迁移，插件会在后台启动 `codex exec` 并返回任务 ID。你可以用它查看进度。审查完成后，Antigravity 默认只收到状态、Codex 会话 ID 和报告路径。想知道“这次迁移会影响哪些调用方？”时，可以沿用会话 ID 追问，也可以让 Antigravity 只读取报告中的相关段落，节省对话上下文。

命令行用 `--async`，MCP 用 `async: true`。两种入口共享任务和会话记录，所以在对话里发起的审查也能从终端查看。并行处理多个改动时，`--worktree` 会为每个任务创建独立的 Git 工作树，方便逐项检查。会话记录默认保存在 `~/.codex/state/codex-exec/`。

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
