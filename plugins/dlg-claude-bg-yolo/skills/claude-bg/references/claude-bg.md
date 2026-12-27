# Claude Code background sessions in dlg

Official references: https://code.claude.com/docs/en/agent-view (`claude --bg`, `claude agents --json`), https://code.claude.com/docs/en/sessions (resume a background session), https://code.claude.com/docs/en/cli-reference. Check them before changing the watcher.

## One turn

dlg's supervisor follows one child process per turn. For this skill that child is `scripts/claude_bg_watch.py`, run in the job's workspace with the parent Claude Code variables removed:

1. **Dispatch.**
   - Fresh job: `claude --bg --name "dlg <name>" --model M --effort E --permission-mode <bypassPermissions|acceptEdits> "<prompt>"`.
   - `continue`: if the job's session is still open (any state other than `stopped`, or a process still listed), `claude stop <id>`, wait until it is `stopped` with no process plus a short settle (`DLG_CLAUDE_BG_SETTLE`, default 2 s), then `claude --resume <session_id> --bg "<prompt>"`. A prompt is not delivered to an open session, and resuming one starts a copy; after `stop` the resume continues the same id and conversation. If Claude reports a copy instead, the watcher requests a stop for the copy, reports the failure, and does not retry automatically. Inspect that copy before any retry, because it may already have started. Launch flags are kept by Claude from the first start.
   - `track`: nothing is sent; the job's live session is followed again.
   - "Workspace not trusted" fails the turn with a pointer to `claude-headless`. A copy is not accepted as the job’s session.
2. **Follow.** Every `DLG_CLAUDE_BG_POLL` seconds (default 3) the watcher reads `claude agents --json --all`, the supported read-out (`state`, `status`, `waitingFor`, `sessionId`), and prints JSON lines: `session`, `state` on change, `tick` while the session is busy, then one of `result`, `needs_input` or `error`. The watcher's own polling (CPU and short-lived `claude` processes) counts as activity for dlg's idle clock, so `--idle-timeout` effectively never ends a background turn; `--max-runtime` is the cap.
3. **End of turn.**
   - Claude's `state` label can stay `working` after a turn ends, so the turn counts as finished when the session is `idle` again (two polls) after this turn did something (busy seen, or a timeline entry since dispatch), or when `state` is `done`.
   - `blocked` or a `waitingFor` value → `NEEDS INPUT` (unless `--wait-input`).
   - `failed`/`stopped` or the session disappearing → failed turn.
4. **Stop.** The watcher handles SIGTERM from `dlg stop` or `--max-runtime` by running `claude stop <id>`.

## Result and progress sources

- Final text: the last top-level assistant message in the session transcript (`~/.claude/projects/<cwd-slug>/<session>.jsonl`, or the path Claude records), else `output.result` from `~/.claude/jobs/<id>/state.json` (Claude's own summary), else the newest timeline text.
- Progress detail and `needs`: `~/.claude/jobs/<id>/state.json` and `timeline.jsonl`.
- Claude documents the jobs files as not a stable interface. They only add detail; turn state comes from `claude agents --json`.

## Limits

- Requires a folder trusted in Claude Code and agent view enabled (`doctor` checks both).
- Prompts travel as one argument, so about 120 KB is the limit.
- This adapter does not override model, effort or permission mode on resume; it keeps Claude Code’s session settings. See the agent-view documentation for settings that a user can change in an attached Claude Code session.
- No quota read; usage-limit errors are recognized from the session's error text only.
- The session stays listed after the job ends; the user can remove it with `claude rm <id>` (the conversation is kept).
