---
name: codex-review
description: Get an independent Codex second opinion when reviewing a code change, pull request, or architecture decision, and verify its findings against the source.
---

# Independent review

1. Identify the files, diff, or architecture decision under review. Write the scope and intended behavior in a UTF-8 brief at `.codex-tasks/<task-id>-spec.md`. Ask for findings ordered by impact, with file and line references and the conditions that trigger each issue.
2. Run `agy-codex run --mode review --cwd <abs-path> --task-id <task-id> --spec <abs-spec-path>` via Antigravity's `run_command` with `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600`. Review runs read-only by default. Continue other work until the completion notification.
3. Check the receipt's `status`. On success, use `read_file` on the findings in `summary_file`. Verify each cited line and trace the claimed behavior in the reviewed revision before reporting its impact.
4. For missing evidence, run `agy-codex resume --thread-id <UUID> --prompt "<focused question>"` using the receipt's exact `thread_id` and the same background command settings.
