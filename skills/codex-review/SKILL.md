---
name: codex-review
description: Get an independent Codex second opinion when reviewing a code change, pull request, or architecture decision, and verify its findings against the source.
---

# Independent review

1. Identify the files, working-tree diff, or PR base and head under review. For architecture questions, identify the decision and its constraints.
2. Write a neutral UTF-8 brief to `.codex-tasks/<task-id>-spec.md` with the scope, intended behavior, and questions. Omit your own verdict. Request findings ordered by impact with file and line references and the conditions that trigger each issue.
3. Call `codex` with the absolute project `cwd`, matching `taskId`, and absolute `promptFile` path. Set `sandbox: "read-only"`, `config: {"model_reasoning_effort": "high"}`, and `async: true`.
4. Save the launch receipt's `jobId`. Call `codex-wait` with that ID and `timeoutSeconds: 60`. Repeat if still running.
5. On completion, use `read_file` on the findings in `summaryFile`. Check each cited line and trace the claimed behavior in the reviewed revision. Report verified issues with their impact and label any open questions.
6. If evidence is missing, send a focused question via `codex-reply` on the exact returned `threadId`.
