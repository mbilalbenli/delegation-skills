---
name: ds
description: Delegate a bounded task to a monitored OpenCode (for example, a DeepSeek model) worker, choose a current model, verify results, and resume the same session when needed. This yolo variant runs workers without approval prompts by default.
---

# dlg:ds

Use this workflow to delegate bounded, authorized work to OpenCode (for example, a DeepSeek model). The calling agent remains responsible for the task, boundaries, and verified outcome.

## Select a model and effort

1. Run `python3 "<skill-dir>/scripts/dlg_ds.py" models --workspace "$PWD"` to read the current catalog. This doesn't run a prompt.
2. If the user didn't specify the model, show appropriate available model IDs and ask which to use. Do not infer a model, silently substitute one, or launch a worker before selection. Explicit user model IDs must match the catalog.
3. Use medium effort when the user did not specify effort. If the selected model doesn't support the requested or default effort, show its advertised efforts and ask the user to choose. Do not choose a different effort or model silently.
Use the exact `provider/model` (no variant suffix); the script selects `provider/model#effort` using the catalog. Requires OpenCode 2.x with `/api/model` metadata. If a model has no variants, only an explicit `--effort provider-default` accepts that provider's native settings. Subscription usage is not available through this adapter.

## Start, monitor, verify

```bash
python3 "<skill-dir>/scripts/dlg_ds.py" start --model '<model-id>' --workspace "$PWD" --task-file ./bounded-task.md
python3 "<skill-dir>/scripts/dlg_ds.py" status <job-id>
python3 "<skill-dir>/scripts/dlg_ds.py" wait <job-id>
python3 "<skill-dir>/scripts/dlg_ds.py" result <job-id>
```

Give the worker a clearly scoped objective, relevant context, authorized write boundary, deliverable, and acceptance check. Use separate workspaces or non-overlapping files for concurrent write tasks. Keep working on independent steps rather than polling tightly. `wait` exit code 3 means it is still working; use `status` or `follow`. Verify changed files, tests, or evidence rather than trusting a worker's summary. The provider's confirmation and quota rules still apply. This is the yolo package: workers run without approval prompts by default. Pass `--safe` when the user wants a restricted worker; `continue` keeps the posture of the job. Put real limits in the task text.

Use `continue <job-id> --task-file ./followup.md` to resume the same session. Model and effort are inherited unless altered explicitly. Use `doctor` for binary/state readiness; `stop` only when authorized; `prune --dry-run` before removing completed job data. Avoid copying prompts or raw logs to shared destinations.

`dlg:ds` is the workflow label. Hosts that namespace skills by plugin name expose the invocation as `dlg-ds-yolo:ds`; other hosts may expose the bare skill name or a different invocation prefix. Use the label provided by the host.
