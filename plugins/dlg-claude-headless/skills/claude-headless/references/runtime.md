# dlg runtime: monitoring, timeouts, storage

All dlg skills share this runtime (`scripts/dlg_core.py`); only the CLI adapter differs.

## Lifecycle

One job is one delegated conversation. Each `start` or `continue` runs one turn: a detached supervisor launches the headless CLI in the job's workspace and records everything under the job directory. `continue` resumes the captured session (agy conversation, Muse session, Codex thread) instead of rebuilding context.

Turn states:

| State | Meaning |
|---|---|
| `starting` / `running` | Supervisor is alive; the turn is in progress. |
| `completed` | CLI reported a successful turn. Correctness is still unverified. |
| `failed` | CLI reported failure or exited non-zero. Read `reason`, then `tail`. |
| `timed_out` | Idle timeout (or an opt-in `--max-runtime`) stopped the turn. |
| `stopped` | Stopped through `stop`. |
| `orphaned` | Supervisor died without recording an outcome; inspect `supervisor.log`. |

Any non-running job can be continued when a session id was captured.

## Timeouts

A turn is never stopped for being long. The supervisor polls every 2 s and treats any of these as activity: new events on stdout, new stderr output, CPU use of at least 5% of a core anywhere in the CLI process tree (including commands it spawned, such as long test runs), or a change in the number of processes. Only when none of these happen for `--idle-timeout` (default `30m`) is the whole process tree stopped and the turn marked `timed_out`.

- Raise `--idle-timeout` when the worker may legitimately wait silently, for example on a long remote call or a model reasoning for a long time without emitting events. `0` disables it.
- `--max-runtime` is an optional hard wall-clock cap, off by default. Use it only when the user wants a deadline.
- Both values are recorded per turn and inherited by `continue` unless overridden.
- When a turn ends for any reason, leftover helpers in its process group (MCP servers etc.) are reaped.

## Monitoring

| Command | Use |
|---|---|
| `status JOB [--tail N]` | Snapshot: state, elapsed, last activity and its kind (events/stderr/cpu), time until idle timeout, CPU seconds, counters (events, tools, files, messages), current step, todo progress, recent progress lines, file paths, next action. |
| `wait JOB [--timeout 9m]` | Blocks until the turn leaves the running state; prints the status snapshot. Exit `3` means the budget elapsed while the worker is still active: call it again or do other work. The default fits inside a 10-minute tool call. |
| `follow JOB [--heartbeat 60s] [--from-start]` | Streams normalized progress lines until the turn ends, with a liveness line after each silent heartbeat period. Run it as a background command or under a monitor tool to get notified line by line. |
| `tail JOB [--lines N] [--turn N]` | Raw CLI events, stderr, and supervisor log for debugging. |
| `result JOB [--json]` | Final response of the latest turn, prefixed with its state. `--json` adds status and turn history. Exit `0` only for `completed`. |
| `list [--running] [--workspace PATH]` | Recent jobs. |

Progress lines look like `14:02:11 t1 tool: write_file`, `t2 command: $ pytest -q`, `t1 todo: 2/5 done; now: …`, `t1 state: turn 1 completed`.

## Usage and quota

`usage` reads the delegate's subscription quota and prints one normalized shape for every CLI:

```json
{"cli": "codex", "source": "...", "read_at": "...", "limits": [
  {"scope": "codex", "window": "weekly", "used_percent": 59, "remaining_percent": 41, "resets_at": "2026-10-18T03:58:32+00:00"}],
 "lowest_remaining_percent": 41, "exhausted": []}
```

`window` is `5h`, `weekly` or another duration; `resets_at` is always ISO 8601 UTC (sources mix Unix seconds and milliseconds). Values are "as of `read_at`/`observed_at`", not live. CLI-specific fields (plan, credits, model groups, tier) are added beside `limits`. Each read with limits is cached in `<state-root>/<cli>/usage.json`; `usage --cached` prints the last read and the last quota error without contacting the CLI. When a live read returns no limits, the previous read is attached as `last_known`.

A worker turn that fails on an exhausted quota (`429`, "quota exhausted … resets at …") records `quota` (`exhausted`, `resets_at`, `message`) on the turn, shows it in `status`, adds a progress warning and stores it as `last_quota_error` in the cache. `next` then says to wait for the reset, switch model/worker or tell the user instead of blindly retrying.

## Storage

Default root: `$DLG_STATE_HOME`, else `$XDG_STATE_HOME/dlg`, else `~/.local/state/dlg`, then `/<cli>/<job_id>/`. If that is not writable, a `$TMPDIR/dlg-state-<uid>/<cli>` fallback is used with a warning. `--state-dir PATH` (before the subcommand) overrides it. Nothing is written into the workspace.

```text
<job_id>/
  job.json                 job + per-turn metadata (state, reason, session, mode, timeouts, counters)
  progress.jsonl           normalized progress across turns
  supervisor.log           supervisor diagnostics
  turn-NNN.prompt.md       exact prompt sent (worker contract + task)
  turn-NNN.events.jsonl    raw CLI event stream
  turn-NNN.stderr.log      CLI stderr
  turn-NNN.result.md       final response
  turn-NNN.export.json     Muse only: session export
../usage.json              per-CLI last usage read and last quota error
```

Job ids are `YYYYMMDD-HHMMSS-<name>-<hex>`, so directories sort by time.

`job.json` records `workspace` and `launched_from` (where the worker runs and where it was started).

## Cleanup

`prune` deletes finished jobs whose last turn ended more than `--older-than` ago (default `14d`); `--job ID` (repeatable) prunes specific finished jobs regardless of age; `--dry-run` reports what would go. Running jobs are never touched. Nothing is deleted automatically. Stop workers you no longer need with `stop JOB`.

## Posture

New jobs use the approval-gated `--safe` posture by default. An explicitly authorized `--yolo` disables Claude permission prompts. Headless follow-ups inherit posture unless explicitly changed; background sessions keep their launch posture. Use a dedicated workspace and specify task boundaries.
