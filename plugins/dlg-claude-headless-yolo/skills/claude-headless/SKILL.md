---
name: claude-headless
description: Delegate bounded coding, research or review work to Claude Code in headless mode (`claude -p`) as monitored background workers, follow their progress and continue the same Claude session. Use from Codex, Antigravity or Muse when a Claude worker can run independently or in parallel; not for use inside Claude Code. This yolo variant runs workers without approval prompts by default.
---

# dlg:claude-headless

Use Claude Code as an external subagent while you remain the lead agent: hand off a bounded task, keep working while it runs, follow its progress, verify the outcome and resume the same Claude session when more work is needed. The user's explicit instructions take precedence over this skill.

This skill is for third-party lead agents. The script refuses to run inside a Claude Code session (`CLAUDECODE=1`), which also stops Claude → other agent → Claude loops. When the user wants to watch or step into the Claude worker, and the workspace is a folder they already trust in Claude Code, prefer `dlg:claude-bg`.

`<skill-dir>` below is the directory containing this file.

## Choose the model

The shared `models` command reports whether a noninteractive catalog is available; for Claude it points to the authenticated picker instead of making a paid request.

For a fresh job, ask which Claude Code model the user wants unless they already specified one. Use the authenticated Claude Code `/model` picker to discover current options (in agent view, type `/model` without a value). If the picker is unavailable, ask for the exact account-supported model ID or alias; do not invent a catalog or run a probe. Pass the choice as `--model`. Never use an implicit model or a fallback.

Use `medium` effort unless the user chooses a different supported level. If the installed CLI or chosen model rejects the setting, report the rejection and ask what to use instead; never silently change the model or effort.

## Delegate

```bash
python3 <skill-dir>/scripts/dlg_claude_headless.py start --workspace "$PWD" --name api-fix --model "<chosen-model>" \
  --task "Fix the failing upload test in api/upload. Run that test before finishing."
```

`start` returns a `job_id` immediately. Use `--task-file PATH` for long prompts (sent on stdin). The launcher prepends a worker contract (finish the work, follow repo instructions, no recursive delegation, concise outcome/changes/checks/blockers report), so the task text can stay on domain content: the single responsibility, where to work, constraints, read-only or not, deliverable and acceptance check.

`--max-budget-usd` caps a turn's estimated spend.

## Follow progress

```bash
python3 <skill-dir>/scripts/dlg_claude_headless.py wait <job_id>      # blocks up to 9m; exit 3 = still working
python3 <skill-dir>/scripts/dlg_claude_headless.py follow <job_id>    # live commands, file edits, messages
python3 <skill-dir>/scripts/dlg_claude_headless.py status <job_id>    # snapshot without blocking
python3 <skill-dir>/scripts/dlg_claude_headless.py result <job_id>
```

Prefer independent work plus `status`, or `follow` in the background, over tight polling. Only `--idle-timeout` (default 30m without output or CPU activity) stops a worker. See `references/runtime.md` for states, files and cleanup, and `references/claude-headless.md` for the exact CLI invocation and event mapping.

## Judge and continue

`completed` means the Claude turn finished, not that the work is correct. Inspect the diff and run the checks that matter, then resume the same session with precise failure context:

```bash
python3 <skill-dir>/scripts/dlg_claude_headless.py continue <job_id> --task "The API test still fails with <error>. Fix that and rerun it."
```

`continue --model/--effort` switches for the follow-up. Start a new job only for independent work. Stop obsolete workers with `stop <job_id>`; clear old history with `prune`. Never send two writers into the same checkout: use a Git worktree per writer.

## Usage limits

`usage` prints the subscription windows (5h, weekly) seen in the last worker turn; Claude Code has no free live quota read. `usage --probe --model "<chosen-model>"` sends one live request; use it only with explicit approval for that request and model. A turn that hits a limit is recorded as a quota failure with its reset time; then wait, switch worker or tell the user instead of retrying.

## Posture

This is the yolo package: new workers run with `--permission-mode bypassPermissions`. `--safe` switches to `acceptEdits` with `--permission-prompts none`. Edits are allowed and anything that would need approval is denied. The user's Claude Code settings, CLAUDE.md, hooks and plugins still load. Put real limits in the task text. `doctor` shows the CLI version and sign-in state; a worker cannot renew an expiring login.
