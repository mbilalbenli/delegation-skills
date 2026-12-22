# Claude Code headless invocation

Official reference: https://code.claude.com/docs/en/headless and https://code.claude.com/docs/en/cli-reference. Check flags there before changing the adapter.

Each turn runs, in the job's workspace, with the prompt on stdin:

```text
claude -p --output-format stream-json --verbose --model <model> --effort <effort>
       --permission-mode bypassPermissions                      # only if explicitly authorized: --yolo
       --permission-mode acceptEdits --permission-prompts none  # --safe (default)
       [--max-budget-usd N] [--name "dlg <name>" | --resume <session_id>]
```

Variables a parent Claude Code session exports (`CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, `CLAUDE_CODE_MESSAGING_*` and similar) are removed so the worker is not treated as that session's child. `-p` skips the workspace trust dialog, so headless workers also run in folders never opened in Claude Code.

## Events used

| Event | Use |
|---|---|
| `system/init` | `session_id` (resumed by `continue`), model |
| `assistant` content `text` | progress message; last top-level text is the fallback result |
| `assistant` content `tool_use` | `Bash` → command line; `Edit`/`Write`/`MultiEdit`/`NotebookEdit` → file path; `TodoWrite` → todo progress; others → tool line |
| `system/api_retry` | warning (`rate_limit`, `overloaded`, …) |
| `rate_limit_event` | subscription windows: `unifiedWindows.<five_hour|seven_day|…>.utilization` (0–1) and `resetsAt` (epoch seconds); a status other than `allowed` marks the turn's quota as exhausted |
| `result` | `subtype: success` → completed with `result` as the final text; `is_error` or another subtype → failed; `total_cost_usd` is recorded as `cost_usd` |

`rate_limit_event` is observed in practice but not listed in the headless docs; treat its fields as best effort. A usage-limit failure is also recognized from result text such as "You've hit your session limit".
