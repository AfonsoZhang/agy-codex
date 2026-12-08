---
name: codex-debug
description: Use Codex for independent root-cause analysis when a bug resists diagnosis, a test fails intermittently, or a concurrency or state defect is suspected.
---

# Root-cause debugging

1. Write the reproduction command, failure trace, expected behavior, and relevant paths in a UTF-8 brief at `.codex-tasks/<task-id>-spec.md`. Include any known seed or timing condition. Ask for competing hypotheses and a test that distinguishes them.
2. Run `agy-codex run --mode debug --cwd <abs-path> --task-id <task-id> --spec <abs-spec-path>` via Antigravity's `run_command` with `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600`. Diagnosis runs read-only by default. Continue other work until the completion notification.
3. On success, use `read_file` on the diagnosis in `summary_file`. Trace its predictions through the local code and run the reproduction or a focused test. Record which predictions hold.
4. If evidence conflicts, run `agy-codex resume --thread-id <UUID> --prompt "<observations and follow-up>"` on the exact returned `thread_id` with the same background settings. Once the cause is confirmed, delegate an in-scope fix via the `codex-worktree` skill.
