---
name: agy
description: Delegate a bounded task to Antigravity CLI as a monitored background worker, then inspect, resume, stop or validate it. This yolo variant runs workers without approval prompts by default.
---

# dlg:agy

This is the workflow label, not a promise of a universal slash command. Select the installed **dlg-agy-yolo** plugin's **agy** skill using the host's plugin picker.

Use the bundled driver, `python3 <skill-dir>/scripts/dlg_agy.py`; examples below abbreviate this to `driver`. It requires Python 3.10+ and an installed, authenticated Antigravity CLI. No credential setup is handled here.

1. If the user has not supplied the model for a new worker, run `driver models` and ask the user to choose from available model IDs and supported efforts. Do not choose a model on their behalf or silently switch. If the catalog is unavailable, explain and stop before launching.
2. Use `medium` effort unless the user explicitly picks another supported effort. If the catalog does not support the requested effort, explain the available choices and ask. For continuation, retain the previous model/effort unless changed; changing the model without an effort selects `medium`.
3. Bound the workspace, deliverable, permission scope, and acceptance evidence. Use a separate workspace or worktree for overlapping writers. Keep credentials, private records, and unrelated data out of the briefing. Don't delegate to this plugin from its own worker.
4. Launch and monitor:

   ```text
   driver start --workspace <path> --model <model-id> --task-file <brief.md>
   driver status <job-id>
   driver wait <job-id> --timeout 5m
   driver result <job-id>
   driver continue <job-id> --task-file <follow-up.md>
   ```

   `wait` exit 3 means still running, not failed. Use `follow` for progress, `tail` for troubleshooting, `usage` or `usage --cached` for available quota, and `stop` to stop only the selected active job. Verify the result independently; a successful CLI exit is not acceptance. Never retry a quota block automatically.
5. This is the yolo package: every turn runs without approval prompts or a sandbox, so no `--yolo` flag is needed. Pass `--safe` when the user wants a restricted worker; `continue` keeps the posture of the job. Put real limits (read-only, allowed paths, no destructive commands) in the task text. Local state contains the prompt and raw events; don't share it or commit it. To clean up completed records use `prune --dry-run` first, then get approval if deletion is required.

Antigravity publishes effort-specific IDs. Choose the listed medium variant by default, or pass a documented base family with `--effort`. A suffixed non-medium ID is an explicit effort selection; `--effort` can choose another advertised variant of that same family. Unknown effort support is rejected.

See [runtime details](references/runtime.md) for monitoring and state storage.
