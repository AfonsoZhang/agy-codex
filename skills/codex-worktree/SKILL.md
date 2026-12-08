---
name: codex-worktree
description: Delegate a coding task to Codex in an isolated Git worktree when changes need to run in parallel or be reviewed and tested before integration.
---

# Isolated coding task

1. Write a UTF-8 brief to `.codex-tasks/<task-id>-spec.md` for each task. Specify allowed files, constraints, the exact acceptance test command, and the requirement to leave changes uncommitted (no `git commit` or `git push`). Ask for the absolute worktree path in the final summary.
2. Launch a separate `codex` call per brief. Pass the absolute project `cwd`, matching `taskId`, absolute `promptFile`, `sandbox: "workspace-write"`, `worktree: true`, and `async: true`.
3. Wait on each `jobId` via bounded `codex-wait` calls. Read the worktree path from the completed job's `summaryFile` and confirm it with `git worktree list`.
4. Inside that worktree, run `git status --short` and `git diff HEAD`, inspect untracked files, and run the acceptance test command. If it fails, send the command and failure to `codex-reply` on the exact `threadId`. Recheck the revised diff and tests.
5. Show the verified changes and test result before applying them. Integrate only the reviewed files and hunks when the requested task includes applying changes to the main workspace.
