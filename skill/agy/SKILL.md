---
name: dsh-handoff
description: Delegate an agreed plan from Antigravity (AGY) to background DSH DeepSeek via the local DSH Web Host. Select a new or relevant existing session, then wake this AGY conversation automatically when DSH finishes. Use when the user asks AGY to hand off or delegate work to DSH / DeepSeek. Do not use for ordinary direct coding tasks.
---

# DSH handoff (AGY)

Use `dsh-handoff` to delegate an agreed implementation plan from AGY to the local DSH Web Host.
The default installation places `dsh-handoff` in `~/.local/bin`.
The default backend submits to the handoff plugin in the existing DSH Web Host through its local Unix socket, so the task appears as a normal conversation named `Handoff JOB_PREFIX` in that Web UI.
AGY does not require a Codex daemon or `CODEX_THREAD_ID`.

## Submit a plan

1. Clarify material ambiguities with the user.
2. Read the relevant project instructions and source files.
3. Save an independent implementation plan in a local file (for example in the conversation scratch directory or a temporary plan file).
4. Include required behavior, scope, constraints, references, and acceptance tests.
5. Distinguish requirements from implementation suggestions.
6. Select a new or existing DSH session with the procedure below.
7. Run `dsh-handoff submit` via `run_command` with **`WaitMsBeforeAsync=500`**, **`IsDaemon=false`**, and **without `NotificationTimeoutSeconds`**:

```bash
dsh-handoff submit \
  --client agy \
  --wake \
  --plan /absolute/path/to/plan.md \
  --cwd /absolute/path/to/workspace \
  --new-session
```

The command validates the DSH Web Host, starts a detached background worker (which survives if the AGY command is interrupted), prints a one-line JSON submission receipt containing `job_id`, and then waits silently until the detached worker exits.
When the background command exits, AGY's native background-task notification automatically wakes this conversation with `[DSH_HANDOFF_RESULT UUID]`.

Defaults and options:
- Default model is `magpie auto/deepseek-v4.1-flash` with effort `low`.
- Preserve an explicit user model or effort with `--model` and `--effort`.
- Default task time limit is two hours (`7200` seconds). Use `--timeout SECONDS` when needed.
- Do not add shell `&`, `nohup`, timers, or polling loops around the command.
- If the Web Host plugin is unavailable, report the connection failure. Do not silently switch to headless mode. Use `--backend headless` only when the user explicitly requests it.

## Select a session

Choose the session yourself unless the user specifies one.
Do not ask the user to approve routine session selection.
List candidates in the exact task workspace:

```bash
dsh-handoff sessions --cwd /absolute/path/to/workspace
```

Prefer an existing session for a repair, review follow-up, or the next part of the same task when its history remains relevant.
If necessary, read a bounded excerpt:

```bash
dsh-handoff session-info SESSION_ID --cwd /absolute/path/to/workspace
```

Continue a suitable idle session with `--continue-session SESSION_ID` instead of `--new-session`.
The continuation interface requires the same provider, model, and reasoning effort.
Choose `--new-session` for an independent task, an incompatible model selection, or excessive/unrelated history.
State the session choice and a short reason together with the `job_id` receipt.
Do not queue work into a busy session, change its title, or repeat completed work merely to reconstruct context.
If the user specified an unavailable session, report that failure instead of silently choosing another session.

After `run_command` backgrounds the task (returning the task ID and the `job_id` receipt line), report the `job_id`, session choice, and background task ID to the user and **end the turn immediately**.
Do not poll `manage_task`, sleep, inspect progress logs, or make parallel edits to the same workspace while DSH is running.

## Receive a result

When DSH finishes, the background command exits and wakes AGY with output starting with `[DSH_HANDOFF_RESULT UUID]`.
1. Read the saved `plan.md` and `result.json` (and `answer.txt` if needed).
2. Review the relevant `git diff` and test evidence. Treat DSH claims as evidence to verify, not proof.
3. Run additional checks only when the evidence requires them; avoid redoing the whole implementation or unrelated audits.
4. Deliver the result in the user's language.

If a repair is necessary, write a focused follow-up plan, submit it (typically with `--continue-session SESSION_ID` and `--client agy --wake`), and end the turn again.
After two unsuccessful repair jobs for the same fault, stop and report the blocker to the user.
Preserve the user's authorization for commits, pushes, publication, and deployment.

## Inspect, wait, or recover a job

Use these commands when checking connectivity, checking status, or recovering after an AGY restart or cancelled command:

```bash
dsh-handoff probe --client agy
dsh-handoff list
dsh-handoff status JOB_UUID
dsh-handoff wait JOB_UUID
dsh-handoff recover JOB_UUID --wake
```

- `probe --client agy` verifies the DSH Web Host socket without touching Codex.
- `wait JOB_UUID` attaches to an already-running worker and emits `[DSH_HANDOFF_RESULT UUID]` when it ends (run with `WaitMsBeforeAsync=500`, `IsDaemon=false` to re-arm native wake).
- `recover JOB_UUID --wake` reconnects to the same Web Host job without repeating file changes (or collects an already-finished or interrupted job's outcome) and emits the completion result.
- Native AGY wake requires this AGY conversation to stay alive until the background command exits. If AGY closes or restarts, the DSH task still finishes on the Web Host and persists under `~/.local/state/dsh-handoff/jobs/JOB_UUID/`; collect it with `status`, `wait`, or `recover`.
