# agy-codex

[简体中文](README_CN.md)

**Asynchronous OpenAI Codex bridge for Google Antigravity & Claude Code — compact context-saving receipts, exact thread resumption, and isolated Git worktrees.**

Codex is excellent at writing code. The part we wanted to make easier was picking up a conversation where we left off. Ask for a migration review, keep working, then come back with “Which callers would this break?” The job ID tells you when the review is ready. The thread ID takes that question back to the Codex session that read the patch.

- **Zero extra API cost from the bridge, zero Python dependencies.** It drives your signed-in `codex` CLI using the Python 3.9+ standard library. Your existing ChatGPT plan (such as Plus, Pro, or Team/Business) or API-key billing covers Codex usage.
- **90%+ less review output in host context on long reviews.** With `--receipt-only`, a multi-thousand-line review comes back as `{status, threadId, summaryFile}`. Reading 50 lines of a 2,000-line review leaves 97.5% of its lines on disk. Token savings depend on which passages you open.
- **10–30+ minute reviews at `high` or `xhigh` effort.** MCP `async: true` returns a job ID immediately. Use bounded waits within the host timeout, or let Antigravity background a CLI call after 500 ms and notify you on completion.
- **Read-only reviews and isolated parallel writes.** MCP, CLI review, and CLI debug explicitly select `read-only` by default, even if your Codex profile uses `danger-full-access`. Give each coding task its own Git worktree and resume it by exact thread UUID.

## Quick start

Have a signed-in `codex` on PATH and Python 3.9 or newer. The native plugin invokes `python3`. Worktree tasks also need a Git checkout and a Codex CLI with `codex exec --worktree` support.

### 1. Install the native Antigravity plugin globally

```bash
agy plugin install https://github.com/AfonsoZhang/agy-codex
```

Restart Antigravity, then try `/codex-review Review the current diff for callers affected by the migration.` This single install bundles the MCP server, delegation rules, and all three skills.

### 2. Install the standalone CLI and register your host

```bash
uv tool install git+https://github.com/AfonsoZhang/agy-codex
# Or, in an active virtual environment:
# python -m pip install git+https://github.com/AfonsoZhang/agy-codex

agy-codex-register --project /path/to/project
# For a Claude Code project:
agy-codex-register --project /path/to/project --host claude
```

Restart the host in the target project. Antigravity registration enables compact receipts. Claude Code registration returns the response inline. For user-wide Claude Code registration, run `claude mcp add --scope user codex -- agy-codex-mcp` with the installed commands on PATH. For global Antigravity use, choose the native install above.

### 3. Install from a local checkout

```bash
uv tool install .
# Or, in an active virtual environment:
# python -m pip install .
agy-codex --help
```

Run the CLI directly, or use the same project registration commands as above. Registration preserves custom server commands and updates the earlier Novum default entry.

## How a review travels

```mermaid
flowchart TD
    H["Antigravity / Claude Code"] --> B["agy-codex · MCP or CLI"]
    B --> C["codex exec · read-only review or isolated Git worktree"]
    C --> F["Write .codex-tasks/{task}-summary.md"]
    F --> R["Compact MCP receipt {status, threadId, summaryFile}"]
    R --> P["Host reads the passage it needs"]
    P -->|"Targeted follow-up via exact threadId"| B
```

## Bundled Antigravity skills

| Skill | When to use it |
| --- | --- |
| `/codex-review` | Get an independent review of a diff or design, then check each finding against the cited lines. |
| `/codex-worktree` | Give each parallel coding task its own checkout. Inspect and test the changes before applying them. |
| `/codex-debug` | Give Codex the failing command and trace. Run the test that distinguishes its hypotheses, then follow up on the same thread. |

## MCP tools

The native plugin starts the stdio server with `--receipt-only`. For a custom MCP host, use `agy-codex-mcp --receipt-only` for file receipts or `agy-codex-mcp` for inline answers. Keep the server running while its asynchronous jobs finish.

| Tool | Arguments and result |
| --- | --- |
| `codex` | Send `prompt` or a UTF-8 `promptFile` and the project's absolute `cwd`. Optional `taskId` names the summary. Set `async: true` to receive a launch receipt with a `jobId`. |
| `codex-status` | Pass `jobId` for a non-blocking status check. Omit it to list recent jobs. |
| `codex-wait` | Pass one `jobId` or an array of `jobIds`. Set `timeoutSeconds` below the host's call deadline (default 60, maximum 600). If `timedOut` is true, the job can keep running. |
| `codex-cancel` | Stop one running job by `jobId`. |
| `codex-sessions` | List saved threads for a project or worktree by `cwd`, newest first. The default `limit` is 20. |
| `codex-reply` | Pass the exact `threadId` and a new `prompt` or `promptFile`. Resumes the saved model, config, sandbox, and working directory. Accepts `async: true`. |

## CLI orchestration

From the project root, start a detached review. Use the returned `job_id` to track it and the `thread_id` for follow-ups. CLI receipts use snake_case. The CLI and MCP share their saved records.

```bash
agy-codex run --mode review --cwd . --task-id migration --effort high --async \
  --prompt "Review the current diff for callers affected by the migration."
agy-codex poll --job-id JOB_ID
agy-codex wait --job-id JOB_ID --timeout 60
agy-codex sessions --cwd .
agy-codex resume --thread-id THREAD_UUID --prompt "Which callers would this break?"
```

Repeat `--job-id` to wait for several jobs, or run `agy-codex cancel --job-id JOB_ID` to stop one. For a completion notification in Antigravity, launch the same `run` command **without** `--async` through `run_command`. Set `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600` so the host can background the command and wake on exit.

For a write task, give Codex a spec file and a separate worktree. After inspecting the diff and testing the worktree, apply the changes you want to keep.

```bash
agy-codex run --mode code --worktree --cwd . --task-id fix-callers --spec fix.md
agy-codex diff-worktree --thread-id THREAD_UUID
agy-codex apply-worktree --thread-id THREAD_UUID --cleanup
```

### Arguments and environment

| MCP / CLI input | What Codex receives |
| --- | --- |
| `prompt`, `promptFile` / `--prompt`, `--spec` | UTF-8 input on stdin. Use a file for a long brief. |
| `sandbox` / `--sandbox` | `--sandbox MODE` on a new run and `-c sandbox_mode="MODE"` on resume. CLI `--mode code` selects `workspace-write`. CLI debug enables writes with `--write`. |
| `model` / `--model` | `-m MODEL`. CLI review also reads `REVIEWER_MODEL` and project `.tools/reviewer.json`, with a fallback under `RESEARCH_ROOT`. |
| `config: {"model_reasoning_effort": "xhigh"}` / `--effort xhigh` | `-c model_reasoning_effort="xhigh"`. |
| `cwd` / `--cwd` | `--cd DIR` on a new run. Resume launches in the saved working directory. |
| `worktree: true` / `--worktree` | `codex exec --worktree` for a new write task. In MCP, also set `sandbox: "workspace-write"`. Resume reuses that checkout. |

`CODEX_BIN` selects the Codex executable (default `codex`). `CODEX_EXEC_STATE_DIR` overrides shared job and thread storage (default `~/.codex/state/codex-exec/` under the usual `CODEX_HOME`). Earlier Novum sessions remain discoverable there. Set `CODEX_EXEC_DEBUG_LOG` to a file path to log MCP requests and Codex invocations.

## Development and license

Run `python -m unittest discover -s tests -v` from the checkout to test the bridge with a local Codex stand-in. Run `agy plugin validate --strict .` to check the native bundle.

For the Marketplace release, build the catalog ZIP from the reviewed revision with a Git version that supports `git archive --mtime`. The fixed timestamp and uncompressed entries let reviewers reproduce its SHA-256.

```bash
TZ=UTC git archive --format=zip -0 --mtime=2026-01-01T00:00:00Z \
  -o codex-reviewer-1.1.0.zip 'HEAD^{tree}' -- plugin.json mcp_config.json \
  assets rules skills src pyproject.toml LICENSE licenses THIRD_PARTY_NOTICES.md README.md README_CN.md
```

Distributed under the [MIT License](LICENSE). Upstream credits are in [Third-party notices](THIRD_PARTY_NOTICES.md).
