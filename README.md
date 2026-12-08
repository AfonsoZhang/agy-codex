<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/bridge.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/bridge-light.svg">
  <img alt="agy-codex · Antigravity + OpenAI Codex Bridge" src="assets/bridge.svg" width="100%">
</picture>

<br>

**在 Antigravity 中专注需求与决策，把代码审查、故障诊断与独立改动异步交给 OpenAI Codex。**

<p>
  <img alt="Version 2.0.0" src="https://img.shields.io/badge/version-2.0.0-1d6f74?style=flat-square&labelColor=123240">
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-%3E%3D3.9-286f99?style=flat-square&labelColor=123240">
  <img alt="Antigravity Plugin" src="https://img.shields.io/badge/antigravity-native%20plugin-1b7c7a?style=flat-square&labelColor=123240">
  <a href="LICENSE"><img alt="License CC-BY-NC-SA-4.0" src="https://img.shields.io/badge/license-CC--BY--NC--SA--4.0-2c5d70?style=flat-square&labelColor=123240"></a>
</p>

<p>
  <a href="#快速开始">快速开始</a> &nbsp;·&nbsp;
  <a href="#工作原理">工作原理</a> &nbsp;·&nbsp;
  <a href="#内置技能">内置技能</a> &nbsp;·&nbsp;
  <a href="#终端用法">终端用法</a> &nbsp;·&nbsp;
  <a href="#配置与排查">配置与排查</a>
</p>

</div>

---

原生插件提供协同规则与三项开箱即用的技能，底层统一通过 `agy-codex` 驱动。终端及其他可执行命令的 Agent 也可以直接使用同一套 CLI。

<table>
  <tr>
    <td width="50%" valign="top">
      <strong>⚡ 后台非阻塞执行</strong><br>
      通过 Antigravity 的 <code>run_command</code> 自动转入后台，主对话保持流畅；任务完成即自动唤醒，无需轮询。
    </td>
    <td width="50%" valign="top">
      <strong>🧾 紧凑回执省上下文</strong><br>
      仅回传 <code>status</code>、<code>thread_id</code> 与 <code>summary_file</code>，按需用 <code>read_file</code> 读取相关段落，避免撑爆主对话窗口。
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <strong>🔗 精确 UUID 会话续聊</strong><br>
      持久化记录每次任务的完整 UUID、工作目录与沙箱配置，随时通过 <code>sessions</code> 找回并无缝追问。
    </td>
    <td width="50%" valign="top">
      <strong>🌿 独立 Git Worktree 隔离</strong><br>
      并行代码改动各自运行在隔离工作树中，先 <code>diff-worktree</code> 验收测试，再一键 <code>apply-worktree</code> 合入。
    </td>
  </tr>
</table>

## 工作原理

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/workflow.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/workflow-light.svg">
    <img alt="agy-codex 异步协作架构图" src="assets/workflow.svg" width="100%">
  </picture>
</p>

插件通过 `run_command` 启动前台 `agy-codex run` 或 `agy-codex resume`，设置 `WaitMsBeforeAsync: 500` 与 `NotificationTimeoutSeconds: 600`。耗时任务转入后台后，主对话可以继续推进其他工作，任务结束时 Antigravity 会自动唤醒。

> [!TIP]
> **紧凑回执与上下文控制**：任务完成后，回执包含 `status`、`thread_id` 和 `summary_file`（通常位于 `.codex-tasks/<task-id>-summary.md`，以回执实际路径为准）。成功时只需用 `read_file` 读取与问题相关的段落；任务失败时，该路径指向对应的任务记录便于排查。

## 快速开始

> **环境要求**：Python 3.9 或以上版本，且 `codex` 已加入 `PATH` 并完成登录。

### 1. 安装 CLI

在本仓库目录安装 `agy-codex`（也可在 Python 虚拟环境中使用 `pip install .`，确保 Antigravity 能从 `PATH` 找到 `agy-codex`）：

```sh
uv tool install .
```

### 2. 注册 Antigravity 插件

按需选择**项目级**或**用户级**注册。命令会输出插件安装目录，重复执行即可无损更新规则与技能：

```sh
# 项目级注册（推荐）
agy-codex-register --project /path/to/project

# 或用户级全局注册
agy-codex-register --global
```

| 安装范围 | 注册命令 | 写入路径 | 附加行为 |
| :--- | :--- | :--- | :--- |
| **项目级** | `agy-codex-register --project <dir>` | `<dir>/.agents/plugins/codex-reviewer/` | 自动将该目录写入 Git 本地排除列表（`.git/info/exclude`） |
| **用户级** | `agy-codex-register --global` | `~/.gemini/config/plugins/codex-reviewer/` | 若设置了 `GEMINI_CONFIG_DIR`，则写入该配置目录 |

### 3. 在目标项目中试运行

重启 Antigravity 加载插件后，直接发起一次独立审查：

> 请让 Codex 在后台审查当前 Git diff，优先检查数据库迁移对现有调用方的影响。

## 内置技能

注册完成后，Antigravity 会自动载入协同规则与三项专用技能：

| 技能 | 默认沙箱 | 典型场景 | 常用后续动作 |
| :--- | :--- | :--- | :--- |
| `codex-review` | `read-only` | 独立审查当前 diff、PR、架构决策与数据库迁移风险 | 按 `thread_id` 追问证据细节 |
| `codex-debug` | `read-only` | 疑难故障、间歇性失败、并发或状态缺陷的根因分析 | 验证假设后转交 `codex-worktree` 修复 |
| `codex-worktree` | `workspace-write` (`--worktree`) | 需要并行推进或先验收再合入的独立编码改动 | `diff-worktree` → `apply-worktree --cleanup` |

## 终端用法

在目标项目目录可直接调用 `agy-codex`。短问题用 `--prompt`，长说明写入 UTF-8 文件后用 `--spec` 传入。

| 子命令 | 作用 |
| :--- | :--- |
| `agy-codex run` | 发起审查（`review`）、诊断（`debug`）或独立改动（`code`）任务 |
| `agy-codex poll` / `wait` / `cancel` | 管理 `--async` 后台任务的进度查询、批量等待与中止 |
| `agy-codex sessions` / `resume` | 按项目列出会话，并通过完整 UUID 沿用原目录与沙箱继续追问 |
| `agy-codex diff-worktree` / `apply-worktree` / `clean-worktree` | 检视、合入或丢弃隔离工作树中的改动 |
| `agy-codex doctor` / `gc` | 检查运行环境状态，或预览并清理过期的任务与会话文件 |

### 发起审查与诊断

审查（`review`）和诊断（`debug`）默认均在 `read-only` 沙箱下运行：

```sh
agy-codex run --mode review --cwd . --task-id migration-review \
  --prompt '审查当前 diff 中的数据库迁移，指出受影响的调用方。'

agy-codex run --mode debug --cwd . --task-id migration-debug \
  --spec ./migration-debug.md
```

### 并行执行与取消

需要并行发起多个任务或单独中止时，加上 `--async`。把启动回执中的 `job_id` 赋给 `JOB_ID`：

```sh
agy-codex run --mode review --async --cwd . --task-id batch-review --spec ./review.md
agy-codex poll --list
agy-codex poll --job-id "$JOB_ID"
agy-codex wait --job-id "$JOB_ID" --timeout 600
```

- **批量等待**：可在同一条 `wait` 命令中重复传入多个 `--job-id`；在 Antigravity 中同样配合 `WaitMsBeforeAsync: 500` 后台运行。
- **超时与取消**：`wait` 超时返回退出码 `2`（任务继续在后台运行）；需要中止时执行 `agy-codex cancel --job-id "$JOB_ID"`。

### 找回会话并追问

用 `sessions` 按项目列出会话，将目标会话的完整 UUID 赋给 `THREAD_ID`，续聊会自动沿用原工作目录与沙箱：

```sh
agy-codex sessions --cwd .
agy-codex resume --thread-id "$THREAD_ID" --prompt '哪些调用方要一起改？'
```

### 在独立工作树中改代码

每个并行改动使用独立的 Git 工作树。用回执中的 `thread_id` 设置 `THREAD_ID`，查看差异并在输出所示的工作树目录内运行验收测试：

```sh
agy-codex run --mode code --worktree --cwd . --task-id refactor --spec ./refactor.md
agy-codex diff-worktree --thread-id "$THREAD_ID"
```

- **需要返工**：使用 `agy-codex resume --thread-id "$THREAD_ID"` 在同一工作树继续修改。
- **验收合入**：运行 `agy-codex apply-worktree --thread-id "$THREAD_ID" --cleanup` 将改动应用回原项目并清理工作树。
- **放弃改动**：运行 `agy-codex clean-worktree --thread-id "$THREAD_ID"` 直接丢弃该工作树。

## 配置与排查

日常环境自检与状态清理：

```sh
# 检查 Codex 安装、登录状态与本地状态目录
agy-codex doctor

# 预览过期记录与项目任务文件的清理范围（确认后去掉 --dry-run 执行）
agy-codex gc --include-tasks --dry-run
```

<details>
<summary><strong>审查模型与推理强度配置优先级</strong></summary>

<br>

审查模式（`--mode review`）按以下顺序解析模型与推理强度：

| 优先级 | 来源 | 配置项 |
| :---: | :--- | :--- |
| **1** | 命令行参数 | `--model`、`--effort` |
| **2** | `AGY_CODEX_*` 环境变量 | `AGY_CODEX_MODEL`、`AGY_CODEX_EFFORT_DEEP`、`AGY_CODEX_EFFORT_REGULAR` |
| **3** | `REVIEWER_*` 环境变量 | `REVIEWER_MODEL`、`REVIEWER_EFFORT_DEEP`、`REVIEWER_EFFORT_REGULAR` |
| **4** | JSON 配置文件（按序取首个可解析对象） | 1. `<project>/.agy-codex.json`<br>2. `<project>/.agents/agy-codex.json`<br>3. `$XDG_CONFIG_HOME/agy-codex/config.json`（默认 `~/.config/agy-codex/config.json`）<br>4. `<project>/.tools/reviewer.json` |

配置文件支持的字段为 `model`、`effort_deep` 和 `effort_regular`。`--tier` 默认选择 `deep`，可用 `--tier regular` 切换；未指定审查推理强度时默认使用 `xhigh`。

```json
{
  "model": "gpt-5.4",
  "effort_deep": "xhigh",
  "effort_regular": "high"
}
```

</details>

<details>
<summary><strong>环境变量与本地存储路径</strong></summary>

<br>

| 变量 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `CODEX_BIN` | 指定 Codex 可执行文件路径 | `PATH` 中的 `codex` |
| `CODEX_EXEC_STATE_DIR` | 指定任务与会话记录的本地状态目录 | `~/.codex/state/codex-exec/` |
| `GEMINI_CONFIG_DIR` | 影响 `agy-codex-register --global` 的插件写入根目录 | `~/.gemini/config` |

</details>

<details>
<summary><strong>开发与本地测试</strong></summary>

<br>

在本仓库根目录运行完整单元测试：

```sh
python3 -m unittest discover -s tests -v
```

</details>

---

<div align="center">
  <sub>基于 <a href="LICENSE">CC-BY-NC-SA-4.0</a> 协议发布 · 第三方声明见 <a href="THIRD_PARTY_NOTICES.md">THIRD_PARTY_NOTICES.md</a></sub>
</div>
