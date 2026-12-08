---
name: codex-worktree
description: Delegate a coding task to Codex in an isolated Git worktree when changes need to run in parallel or be reviewed and tested before integration.
---

# Isolated coding task

1. Write a UTF-8 brief to `.codex-tasks/<task-id>-spec.md` for each independent task. Specify allowed files, constraints, acceptance commands, and the requirement to leave edits uncommitted.
2. Run `agy-codex run --mode code --worktree --cwd <abs-path> --task-id <task-id> --spec <abs-spec-path>` via Antigravity's `run_command` with `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds: 600`. For parallel slices, add `--async` to each launch. Collect the job IDs and issue one background `agy-codex wait --job-id <job-id> --timeout 600` with `WaitMsBeforeAsync: 500`, repeating `--job-id` for each additional slice.
3. On completion, read the relevant sections of `summary_file`. Run `agy-codex diff-worktree --thread-id <UUID>` with the receipt's exact `thread_id`. Use the worktree path printed in the status heading to inspect untracked files and run the acceptance commands inside that worktree.
4. If changes need rework, run `agy-codex resume --thread-id <UUID> --prompt "<required changes and test output>"` with the same reactive background settings. Inspect the revised diff and rerun the tests.
5. When integration is in scope, land the verified changes with `agy-codex apply-worktree --thread-id <UUID> --cleanup`. If the edits should be discarded, remove the worktree with `agy-codex clean-worktree --thread-id <UUID>`.
