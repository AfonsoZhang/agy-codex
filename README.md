# ![agy-codex · Antigravity + Codex](assets/bridge.svg)

用 **Antigravity + Codex** 替代 Claude Code。在 Antigravity 里讨论需求、定方案，再通过 `agy-codex` 把实现和代码审查交给 Codex。整套流程无需 Claude 账号。

[快速开始](#快速开始) · [终端用法](#终端用法) · [MCP 工具](#mcp-工具) · [配置与排查](#配置与排查)

中文开发者社区曾集中反馈 Claude 账号被封，中国大陆也不在 Anthropic 的支持地区之列。对于因此想换掉 Claude Code 的开发者，Antigravity 可以从项目开始就作为对话入口，之后每次改代码、看审查结果，也都在这里继续。[社区反馈汇总](https://dev.agent.space/zh-hans/blog/claude-code-account-suspended-china) · [Anthropic 支持地区政策](https://www.anthropic.com/legal/supported-regions)

## 快速开始

准备 Python 3.9 或以上版本，确认 `codex` 在 PATH 中且已登录。在本仓库目录执行以下命令，把 `/path/to/project` 换成要使用插件的项目路径。

```sh
uv tool install .
agy-codex-register --project /path/to/project
```

在目标项目中重启 Antigravity，加载 `codex-reviewer` 插件。打开项目对话，试着发起一次审查。

> 请让 Codex 在后台审查当前 Git diff，优先检查数据库迁移对现有调用方的影响。

**查看进度**时用任务 ID（`jobId`）。审查完成后，Antigravity 默认收到状态、会话 ID（`threadId`）和报告路径（`summaryFile`）。**继续追问**“哪些调用方要一起改？”时，沿用会话 ID 即可。也可以让 Antigravity 只读报告中的相关段落，节省对话上下文。

<details>
<summary>其他安装方式与宿主</summary>

- 在 Python 虚拟环境中也可以用 `pip install .` 安装，再运行同一条注册命令。
- 要在 Claude Code 中注册，给注册命令加上 `--host claude`。安装器会保留自定义的服务命令。
- Antigravity 注册时使用 `--receipt-only` 返回回执，Claude Code 注册时默认直接返回回复内容。两个宿主的 MCP 调用均默认只读。
- 单独启动 stdio 服务用 `agy-codex-mcp`，查看命令行帮助用 `agy-codex --help`。

</details>

## 终端用法

CLI 和 MCP 共享任务与会话记录。在 Antigravity 发起的审查，也可以从终端查看。以下命令从目标 Git 仓库运行。

### 发起后台审查

```sh
agy-codex run --mode review --async --cwd . \
  --task-id migration-review \
  --prompt '审查当前 diff 中的数据库迁移，指出受影响的调用方。'
```

较长的审查说明可以写入 UTF-8 Markdown 文件，用 `--spec 文件路径` 传入。查看进度时，把 `JOB_ID` 设为启动命令返回的 `job_id`。

```sh
agy-codex poll --list
agy-codex poll --job-id "$JOB_ID"
```

批量等待用 `agy-codex wait --job-id "$JOB_A" --job-id "$JOB_B" --timeout 300`，取消单个任务用 `agy-codex cancel --job-id "$JOB_ID"`。

### 找回会话并追问

重启 Antigravity 后，在项目会话列表中找到目标会话，把它的完整 UUID 赋给 `THREAD_ID`。

```sh
agy-codex sessions --cwd .
agy-codex resume --thread-id "$THREAD_ID" --prompt '哪些调用方要一起改？'
```

`reply` 是 `resume` 的别名。本机保留了原生 Codex 会话记录时，也可以用该会话的完整 ID 续聊。

### 在独立工作树中改代码

并行处理多个改动时，每个任务都可以用 `--worktree` 创建独立的 Git 工作树。先在终端查看改动，再决定是否应用到原项目。

```sh
agy-codex run --mode code --worktree --cwd . --spec ./refactor.md
```

用这次代码任务返回的会话 ID 设置 `THREAD_ID`，然后查看差异。

```sh
agy-codex diff-worktree --thread-id "$THREAD_ID"
```

确认改动后运行 `agy-codex apply-worktree --thread-id "$THREAD_ID" --cleanup`，将改动应用到原项目并清理工作树。

<details>
<summary>在 Antigravity 中接收任务完成通知</summary>

通过 Antigravity 的 `run_command` 运行前台审查，将 `WaitMsBeforeAsync` 设为 `500`、`NotificationTimeoutSeconds` 设为 `600`。主对话可以继续，任务结束时会收到通知。

```sh
agy-codex run --mode review --cwd /path/to/project \
  --task-id round1-audit --spec /path/to/project/.codex-tasks/round1-audit-spec.md
```

</details>

## MCP 工具

服务可以并发处理 `tools/call`。深度或并行审查可能持续数十分钟，传入 `async: true` 可立即拿到 `jobId`，之后再查进度或等待结果。

| 工具 | 用途 |
| --- | --- |
| `codex` | 发起任务。用 `prompt` 或 `promptFile` 给出说明，可指定 `cwd`、`taskId`、`model`、`config`、`sandbox` 和 `worktree`。 |
| `codex-status` | 用 `jobId` 查进度，同时核对工作进程是否已退出。省略 ID 即可列出最近任务。 |
| `codex-wait` | 等待单个 `jobId` 或一组 `jobIds`。默认等 60 秒，最多 600 秒。超时仍在运行时返回 `timedOut: true`。 |
| `codex-cancel` | 用 `jobId` 终止后台任务，状态记为 `cancelled`。 |
| `codex-sessions` | 按 `cwd` 查找项目或工作树的会话。默认列出最近 20 条，含 `threadId`、`taskId` 和 `updatedAt`。 |
| `codex-reply` | 用完整 `threadId` 续聊，沿用模型、配置、沙箱和工作目录。支持 `promptFile` 与 `async: true`。 |

同步调用在回执模式下返回 `{status, threadId, summaryFile}`，普通模式下返回 `{threadId, content}`。异步回执还包含 `jobId`，可用于管理任务。

## 配置与排查

`agy-codex doctor` 检查 Codex 安装、登录状态和本地存储。任务及会话记录默认在 `~/.codex/state/codex-exec/`，可用 `CODEX_EXEC_STATE_DIR` 更改位置。

<details>
<summary>审查模型与推理强度</summary>

CLI 在 `review` 模式下按以下顺序读取第一个可解析的 JSON 对象。

1. 项目目录的 `.agy-codex.json`
2. 项目目录的 `.agents/agy-codex.json`
3. `$XDG_CONFIG_HOME/agy-codex/config.json`，默认在 `~/.config/agy-codex/config.json`
4. 项目目录的 `.tools/reviewer.json`

`AGY_CODEX_MODEL`、`AGY_CODEX_EFFORT_DEEP` 和 `AGY_CODEX_EFFORT_REGULAR` 可逐项覆盖配置。也支持对应的 `REVIEWER_*` 环境变量。

</details>

<details>
<summary>参数如何传给 codex exec</summary>

| 插件参数 | Codex CLI 行为 |
| --- | --- |
| `prompt` / `promptFile` / `--spec` | 通过标准输入传递 UTF-8 文本，支持多行和长任务说明。 |
| `sandbox` | 新会话用 `--sandbox MODE`，续聊用 `-c sandbox_mode="MODE"`。 |
| `model` | 使用 `-m MODEL`。 |
| `config` | 逐项传给 `-c`，例如 `-c model_reasoning_effort="xhigh"`。 |
| `cwd` | 新会话使用 `--cd DIR`，续聊使用已保存的实际工作目录。 |
| `worktree: true` / `--worktree` | 新会话使用 `--worktree`，并从本地 Codex 会话记录中找到工作树路径。 |

</details>

<details>
<summary>诊断日志、清理与开发测试</summary>

- 用 `CODEX_EXEC_DEBUG_LOG=/path/to/log` 记录 MCP 请求及实际执行的 Codex 命令。`CODEX_BIN` 可指定 Codex 可执行文件。
- 用 `agy-codex gc --include-tasks --dry-run` 预览项目任务文件的清理范围。清理会保留活跃任务的文件，以及尚未确认结束的任务预留的空报告。
- 在本仓库目录运行 `python3 -m unittest discover -s tests` 执行测试。

</details>
