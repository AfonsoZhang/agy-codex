---
name: codex-debug
description: Use Codex for independent root-cause analysis when a bug resists diagnosis, a test fails intermittently, or a concurrency or state defect is suspected.
---

# Root-cause debugging

1. Capture the exact reproduction command, failure trace, relevant file paths, and expected behavior in a UTF-8 brief at `.codex-tasks/<task-id>-spec.md`. Include known seeds or timing conditions for intermittent failures.
2. Ask for competing hypotheses and one observation or test that distinguishes them. Call `codex` with the absolute project `cwd`, matching `taskId`, absolute `promptFile`, `sandbox: "read-only"`, `config: {"model_reasoning_effort": "xhigh"}`, and `async: true`.
3. Use bounded `codex-wait` calls on the returned `jobId`. Once complete, read the diagnosis from `summaryFile` and trace its predictions through the local code. Run the reproduction or a focused test and record which predictions hold.
4. If results conflict, send the observations via `codex-reply` on the same `threadId`. Once the cause is confirmed, report the evidence. If a fix is in scope, use the codex-worktree skill to implement and test it in isolation.
