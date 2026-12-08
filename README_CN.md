# agy-codex

[English](README.md)

**在 Google Antigravity 和 Claude Code 中异步调用 OpenAI Codex。用简短回执节省上下文，凭线程 ID 接着聊，在独立的 Git 工作树里并行改代码。**

我们喜欢用 Codex 写代码，也想让一次审查结束后的追问更自然。比如，让 Codex 审查一项接口迁移，自己继续手头的工作。等审查完成，再问一句「哪些调用方会受影响？」任务 ID 用来查进度，线程 ID 则能把问题交回读过补丁的那个 Codex 会话。

- **桥接工具不额外收取 API 费用，Python 运行时零第三方依赖。** 工具只用 Python 3.9+ 标准库，直接调用已登录的 `codex`。Codex 用量沿用现有 ChatGPT 套餐（如 Plus、Pro、Team/Business）或 API 密钥的计费方式。
- **长篇审查进入主会话的内容可减少 90% 以上。** 启用 `--receipt-only` 后，宿主只收到 `{status, threadId, summaryFile}`。一份 2,000 行的报告，如果只读相关的 50 行，余下 97.5% 的行就留在磁盘上。实际节省的 token 取决于读取的段落。
- **耗时 10–30 分钟甚至更久的深度审查也能异步完成。** 使用 `high` 或 `xhigh` 推理强度时，可用 MCP 的 `async: true` 立即取回任务 ID，每次在宿主超时前结束等待。也可以让 Antigravity 在 500 毫秒后把 CLI 命令转入后台，完成时再唤醒主会话。
- **默认只读审查，并行写入各用一棵工作树。** MCP、CLI 审查和 CLI 调试默认显式传入 `read-only`，即使本机 Codex 配置了 `danger-full-access`。编码任务可各自使用 Git 工作树，后续操作按完整线程 UUID 定位。

## 快速开始

先准备好 Python 3.9+，并确认能从 PATH 调用已登录的 `codex`。原生插件通过 `python3` 启动。使用工作树还需要 Git 仓库，以及支持 `codex exec --worktree` 的 Codex CLI。

### 1. 全局安装 Antigravity 原生插件

```bash
agy plugin install https://github.com/AfonsoZhang/agy-codex
```

重启 Antigravity 后，试试 `/codex-review 审查当前 diff，找出受这次迁移影响的调用方。` 一条命令即可装好 MCP 服务、任务委派规则和下列三项技能。

### 2. 安装独立 CLI，注册到项目或宿主

```bash
uv tool install git+https://github.com/AfonsoZhang/agy-codex
# 如果使用已激活的虚拟环境，也可以用 pip：
# python -m pip install git+https://github.com/AfonsoZhang/agy-codex

agy-codex-register --project /path/to/project
# 注册到 Claude Code 项目：
agy-codex-register --project /path/to/project --host claude
```

在目标项目中重启宿主。Antigravity 的项目注册默认返回简短回执，Claude Code 的项目注册默认直接返回答复正文。要让 Claude Code 在当前用户的所有项目中都能调用它，先确认安装后的命令在 PATH 中，再运行 `claude mcp add --scope user codex -- agy-codex-mcp`。Antigravity 的全局安装请使用上面的原生插件命令。

### 3. 从本地源码安装

```bash
uv tool install .
# 或在已激活的虚拟环境中运行：
# python -m pip install .
agy-codex --help
```

安装后即可直接使用 CLI，也可以按上一节注册到项目。注册程序会更新旧版 Novum 的默认配置，并保留已有的自定义服务命令。

## 一次审查如何完成

```mermaid
flowchart TD
    H["Antigravity / Claude Code"] --> B["agy-codex · MCP 或 CLI"]
    B --> C["codex exec · 只读审查或独立 Git 工作树"]
    C --> F["写入 .codex-tasks/{task}-summary.md"]
    F --> R["MCP 简短回执 {status, threadId, summaryFile}"]
    R --> P["宿主按需读取相关段落"]
    P -->|"用完整 threadId 定向追问"| B
```

## Antigravity 内置技能

| 技能 | 适用场景 |
| --- | --- |
| `/codex-review` | 对 diff 或设计做独立审查，再按文件和行号核实每条发现。 |
| `/codex-worktree` | 把并行编码任务分到各自的工作树，分别检查差异、运行测试，再决定是否应用。 |
| `/codex-debug` | 提交失败命令和报错堆栈，让 Codex 提出可能的原因。用测试区分这些假设，再回到同一线程追问。 |

## MCP 工具

原生插件以 `--receipt-only` 启动 stdio 服务。自行配置 MCP 宿主时，用 `agy-codex-mcp --receipt-only` 获取指向文件的回执，或用 `agy-codex-mcp` 直接接收正文。异步任务运行期间请保持 MCP 服务在线。

| 工具 | 参数与返回值 |
| --- | --- |
| `codex` | 传入 `prompt` 或 UTF-8 编码的 `promptFile`，并用绝对路径指定项目 `cwd`。可选的 `taskId` 用于命名结果文件。设置 `async: true` 可立即取得含 `jobId` 的启动回执。 |
| `codex-status` | 按 `jobId` 查询进度，立即返回。省略 ID 可列出最近的任务。 |
| `codex-wait` | 用 `jobId` 等待一个任务，或用 `jobIds` 数组等待多个。将 `timeoutSeconds` 设为小于宿主调用时限的值（默认 60 秒，上限 600 秒）。返回 `timedOut: true` 时，尚未完成的任务可以继续运行。 |
| `codex-cancel` | 按 `jobId` 终止一个正在运行的任务。 |
| `codex-sessions` | 按项目或工作树的 `cwd` 列出已保存的线程，最近更新的排在前面。`limit` 默认为 20。 |
| `codex-reply` | 传入完整的 `threadId` 和新的 `prompt` 或 `promptFile`，沿用原有的模型、配置、沙箱和工作目录。支持 `async: true`。 |

## CLI 任务编排

在项目根目录发起后台审查，用启动回执里的 `job_id` 查进度，用 `thread_id` 追问。CLI 回执的字段名使用下划线。CLI 与 MCP 共享已保存的任务和线程记录。

```bash
agy-codex run --mode review --cwd . --task-id migration --effort high --async \
  --prompt "审查当前 diff，找出受这次迁移影响的调用方。"
agy-codex poll --job-id JOB_ID
agy-codex wait --job-id JOB_ID --timeout 60
agy-codex sessions --cwd .
agy-codex resume --thread-id THREAD_UUID --prompt "哪些调用方会受影响？"
```

重复传入 `--job-id` 可同时等待多个任务。要终止某个任务，运行 `agy-codex cancel --job-id JOB_ID`。如果希望由 Antigravity 在任务完成时通知主会话，通过 `run_command` 启动上面的 `run` 命令，去掉 `--async`，并设置 `WaitMsBeforeAsync: 500` 和 `NotificationTimeoutSeconds: 600`。这样由宿主负责转入后台，命令退出时即可收到通知。

需要改代码时，可以给任务一份说明文件，在独立工作树里完成修改。检查差异并在该工作树中验证通过后，再应用选定任务的改动。

```bash
agy-codex run --mode code --worktree --cwd . --task-id fix-callers --spec fix.md
agy-codex diff-worktree --thread-id THREAD_UUID
agy-codex apply-worktree --thread-id THREAD_UUID --cleanup
```

### 参数映射与环境变量

| MCP / CLI 参数 | 传给 Codex 的内容 |
| --- | --- |
| `prompt`、`promptFile` / `--prompt`、`--spec` | 通过标准输入传入 UTF-8 文本，较长的说明可写入文件。 |
| `sandbox` / `--sandbox` | 新任务使用 `--sandbox MODE`，恢复线程使用 `-c sandbox_mode="MODE"`。CLI 的 `--mode code` 默认选择 `workspace-write`，调试模式可用 `--write` 开启写权限。 |
| `model` / `--model` | 对应 `-m MODEL`。CLI 审查也会读取 `REVIEWER_MODEL` 和项目内的 `.tools/reviewer.json`，并可回退到 `RESEARCH_ROOT` 下的配置。 |
| `config: {"model_reasoning_effort": "xhigh"}` / `--effort xhigh` | 对应 `-c model_reasoning_effort="xhigh"`。 |
| `cwd` / `--cwd` | 新任务传入 `--cd DIR`，恢复线程时使用已保存的工作目录。 |
| `worktree: true` / `--worktree` | 写任务首次启动时传入 `codex exec --worktree`。MCP 调用还需设置 `sandbox: "workspace-write"`，后续追问沿用原工作树。 |

`CODEX_BIN` 指定 Codex 可执行文件，默认使用 `codex`。`CODEX_EXEC_STATE_DIR` 指定任务与线程的共享存储目录；使用默认 `CODEX_HOME` 时，记录位于 `~/.codex/state/codex-exec/`，旧版 Novum 的会话也能在这里找到。需要调试时，将 `CODEX_EXEC_DEBUG_LOG` 设为日志路径，即可记录 MCP 请求和 Codex 调用命令。

## 开发与许可

在仓库根目录运行 `python -m unittest discover -s tests -v`，使用本地模拟的 Codex 测试桥接功能。运行 `agy plugin validate --strict .` 可校验原生插件。

发布到 Marketplace 时，可在审查通过的版本上使用支持 `git archive --mtime` 的 Git 版本 生成目录所指向的 ZIP。固定时间戳并关闭压缩，便于复核 SHA-256 校验值。

```bash
TZ=UTC git archive --format=zip -0 --mtime=2026-01-01T00:00:00Z \
  -o codex-reviewer-1.1.0.zip 'HEAD^{tree}' -- plugin.json mcp_config.json \
  assets rules skills src pyproject.toml LICENSE licenses THIRD_PARTY_NOTICES.md README.md README_CN.md
```

本项目采用 [MIT 许可证](LICENSE)。上游项目及其许可见[第三方声明](THIRD_PARTY_NOTICES.md)。
