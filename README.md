# ![agy-codex · Antigravity + Codex](assets/bridge.svg)

在 Antigravity 里讨论需求，把代码审查、故障诊断和独立改动交给 Codex。原生插件提供规则和三项技能，底层都调用 `agy-codex`。终端和其他能执行命令的 Agent 也可以直接使用同一套 CLI。

## 快速开始

准备 Python 3.9 或以上版本，确认 `codex` 在 PATH 中且已登录。在本仓库目录安装 CLI，再把插件注册到目标项目。

```sh
uv tool install .
agy-codex-register --project /path/to/project
```

也可以在 Python 虚拟环境中用 `pip install .` 安装。确保 Antigravity 能从 PATH 找到 `agy-codex`。注册命令会打印插件目录，重复执行可更新规则和技能。

- 项目安装写入 `.agents/plugins/codex-reviewer/`，并在 Git 仓库中将它加入本地排除列表。
- 用户级安装用 `agy-codex-register --global`，默认写入 `~/.gemini/config/plugins/codex-reviewer/`。设置了 `GEMINI_CONFIG_DIR` 时使用该配置目录。

在目标项目中重启 Antigravity，试着发起一次审查。

> 请让 Codex 在后台审查当前 Git diff，优先检查数据库迁移对现有调用方的影响。

## 在 Antigravity 中执行

插件通过 `run_command` 启动前台 `agy-codex run` 或 `agy-codex resume`，设置 `WaitMsBeforeAsync: 500` 和 `NotificationTimeoutSeconds: 600`。耗时命令转入后台后，主对话可以继续。完成时 Antigravity 自动唤醒，无需轮询。

回执包含状态 `status`、会话 UUID `thread_id` 和报告路径 `summary_file`。成功后，用 `read_file` 只读报告中与问题相关的段落。报告通常位于 `.codex-tasks/<task-id>-summary.md`，以回执中的实际路径为准。任务失败时，该路径指向任务记录。

## 终端用法

在目标项目目录执行以下命令。短问题用 `--prompt`，长任务用 `--spec` 传入 UTF-8 文件。审查和诊断默认只读。

```sh
agy-codex run --mode review --cwd . --task-id migration-review \
  --prompt '审查当前 diff 中的数据库迁移，指出受影响的调用方。'
agy-codex run --mode debug --cwd . --task-id migration-debug \
  --spec ./migration-debug.md
```

### 并行执行与取消

需要并行发起或单独取消任务时，加上 `--async`。把启动回执中的 `job_id` 赋给 `JOB_ID`，即可查看进度或等待完成。

```sh
agy-codex run --mode review --async --cwd . --task-id batch-review --spec ./review.md
agy-codex poll --list
agy-codex poll --job-id "$JOB_ID"
agy-codex wait --job-id "$JOB_ID" --timeout 600
```

批量等待可在同一条 `wait` 命令中重复传入 `--job-id`。在 Antigravity 中用 `WaitMsBeforeAsync: 500` 后台执行这条命令即可。超时返回退出码 2，任务继续运行。需要中止时，执行 `agy-codex cancel --job-id "$JOB_ID"`。

### 找回会话并追问

用 `sessions` 按项目列出会话，将目标会话的完整 UUID 赋给 `THREAD_ID`。续聊会沿用原来的工作目录和沙箱。

```sh
agy-codex sessions --cwd .
agy-codex resume --thread-id "$THREAD_ID" --prompt '哪些调用方要一起改？'
```

### 在独立工作树中改代码

每个并行改动使用单独的工作树。用本次回执的 `thread_id` 设置 `THREAD_ID`，查看差异和新增文件，并在输出所示的工作树目录里运行验收测试。

```sh
agy-codex run --mode code --worktree --cwd . --task-id refactor --spec ./refactor.md
agy-codex diff-worktree --thread-id "$THREAD_ID"
```

需要返工时，用 `resume` 在同一工作树继续。验收通过后，运行 `agy-codex apply-worktree --thread-id "$THREAD_ID" --cleanup` 将改动应用到原项目并清理工作树。决定放弃改动时，用 `agy-codex clean-worktree --thread-id "$THREAD_ID"` 丢弃该工作树。

## 配置与排查

审查模式优先使用命令行的 `--model` 和 `--effort`，其次是对应的 `AGY_CODEX_MODEL`、`AGY_CODEX_EFFORT_DEEP`、`AGY_CODEX_EFFORT_REGULAR` 环境变量，再其次是同名后缀的 `REVIEWER_*` 环境变量。其余值从下列路径中第一个可解析的 JSON 对象读取。

1. 项目目录的 `.agy-codex.json`
2. 项目目录的 `.agents/agy-codex.json`
3. `$XDG_CONFIG_HOME/agy-codex/config.json`，默认在 `~/.config/agy-codex/config.json`
4. 项目目录的 `.tools/reviewer.json`

配置字段为 `model`、`effort_deep` 和 `effort_regular`。`--tier` 默认选 `deep`，可用 `--tier regular` 切换。未指定审查推理强度时使用 `xhigh`。

`agy-codex doctor` 检查 Codex 安装、登录状态和本地存储。`CODEX_BIN` 可指定 Codex 可执行文件。任务与会话记录默认在 `~/.codex/state/codex-exec/`，可用 `CODEX_EXEC_STATE_DIR` 更改位置。

用 `agy-codex gc --include-tasks --dry-run` 预览旧记录和项目任务文件的清理范围。确认后去掉 `--dry-run` 执行清理。开发测试在本仓库目录运行 `python3 -m unittest discover -s tests -v`。
