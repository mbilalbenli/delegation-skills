# Worker runtime

The driver starts one background turn per `start` or `continue`. It records the provider session so follow-ups can reuse it. `doctor` describes the local installation; `models` queries the provider catalog without generating a model turn.

The default idle timeout is 30 minutes, based on output or process activity, not total duration. `--max-runtime` is opt-in. For `orphaned`, verify process and event files before relaunching; do not duplicate an active job.

The state directory defaults to `$DLG_STATE_HOME`, `$XDG_STATE_HOME/dlg`, or `~/.local/state/dlg` with one provider subdirectory. `--state-dir PATH` before the command overrides it. State includes the briefing, raw logs, result, and local workspace path. Do not export logs without review. Provider quota is independent of the host model's quota.
