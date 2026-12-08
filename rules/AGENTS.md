# Delegating to Codex

Use Antigravity's `run_command` to invoke `agy-codex`. Give each task a distinct
`--task-id`, pass the absolute project path with `--cwd`, and put longer briefs
in `.codex-tasks/<task-id>-spec.md`. Pass the absolute brief path with `--spec`.

## Background execution

- **Reactive background task (default).** Launch foreground `agy-codex run` or
  `agy-codex resume` via `run_command` with `WaitMsBeforeAsync: 500` and
  `NotificationTimeoutSeconds: 600`. Continue independent work once the command
  goes into the background. Antigravity wakes on completion without polling.
- **Detached daemon.** For parallel batches or cancellable jobs, add `--async`
  to the launch command and save each returned `job_id`. Await the batch once
  with `agy-codex wait --job-id <job-id> --timeout 600`, repeating `--job-id`
  for additional jobs in the same command. Run the wait via `run_command` with
  `WaitMsBeforeAsync: 500`. Exit code 2 means jobs are still active at timeout.
  Inspect a job on demand with `agy-codex poll --job-id <job-id>` or stop it
  with `agy-codex cancel --job-id <job-id>`. Never poll in a shell sleep loop.

## Receipts and follow-ups

The completion receipt contains `status`, `thread_id`, and `summary_file`.
On success, use `read_file` to read only the relevant sections of the reported
file, normally `.codex-tasks/<task-id>-summary.md`. On failure, the path points
to the job record. Resume with the exact UUID using
`agy-codex resume --thread-id <UUID> --prompt "<follow-up>"`. To recover an ID,
run `agy-codex sessions --cwd <abs-path>` and match the task.

## Sandboxes and worktrees

`--mode review` and `--mode debug` default to `read-only`. For parallel edits,
launch each task with `--mode code --worktree` in its own writable Git worktree.
Inspect `agy-codex diff-worktree --thread-id <UUID>` and run the acceptance
tests inside that worktree. Land verified changes with
`agy-codex apply-worktree --thread-id <UUID> --cleanup`. To discard an
unwanted worktree and its edits, use `agy-codex clean-worktree --thread-id <UUID>`.
