---
name: claude-bg
description: Delegate bounded work to a Claude Code background session (`claude --bg`) that the user can watch, attach to and answer, follow it to completion and continue the same session. Use from Codex, Antigravity or Muse when the workspace is a folder the user trusts in Claude Code and they want to see or step into the Claude worker; not for use inside Claude Code. This yolo variant runs workers without approval prompts by default.
---

# dlg:claude-bg

Run Claude Code as a real interactive session in the background while you remain the lead agent. The user sees it in `claude agents` and can open it with `claude attach <id>` (or in the desktop app with `claude --desktop --resume <session_id>`) to watch, approve or answer questions; you follow it, verify its outcome and send follow-ups to the same session. The user's explicit instructions take precedence over this skill.

This skill is for third-party lead agents; the script refuses to run inside a Claude Code session (`CLAUDECODE=1`). Claude Code only starts background sessions in folders the user has trusted. Check with `doctor` (`workspace_trusted`, `agents_json`); when the folder is not trusted, or the work must run unattended end to end, use `dlg:claude-headless` instead. Never accept the trust dialog for the user.

`<skill-dir>` below is the directory containing this file.

## Choose the model

The shared `models` command reports whether a noninteractive catalog is available; for Claude it points to the authenticated picker instead of making a paid request.

For a fresh job, ask which Claude Code model the user wants unless they already specified one. Use the authenticated Claude Code `/model` picker to discover current options (in agent view, type `/model` without a value). If the picker is unavailable, ask for the exact account-supported model ID or alias; do not invent a catalog or run a probe. Pass the choice as `--model`. Never use an implicit model or a fallback.

Use `medium` effort unless the user chooses a different supported level. If the installed CLI or chosen model rejects the setting, report the rejection and ask what to use instead; never silently change the model or effort.

## Delegate and follow

```bash
python3 <skill-dir>/scripts/dlg_claude_bg.py start --workspace "$PWD" --name api-fix --model "<chosen-model>" \
  --task "Fix the failing upload test in api/upload. Run that test before finishing."
python3 <skill-dir>/scripts/dlg_claude_bg.py wait <job_id>     # blocks up to 9m; exit 3 = still working
python3 <skill-dir>/scripts/dlg_claude_bg.py status <job_id>   # state, Claude's own progress line, attach hint
python3 <skill-dir>/scripts/dlg_claude_bg.py result <job_id>
```

The model and effort are set at launch and carried by Claude Code on resume. This background adapter does not accept model or effort changes on `continue`; use an explicitly selected new job for a different launch configuration. The launcher prepends the worker contract. Task text over ~120 KB does not fit; use headless for it. `follow`, `tail`, `list`, `stop` and `prune` work as in every dlg skill; `stop` also stops the Claude session, whose conversation is kept.

## When the session needs input

A turn ends with `NEEDS INPUT: …` (state `completed`, `needs_input` on the turn) when the session waits for a permission or an answer. Tell the user what it asks and how to open it (`claude attach <id>`). Only the user approves permissions. You may answer a plain question yourself with `continue --task "<answer>"`. After the user answers in the session, follow it again without sending anything:

```bash
python3 <skill-dir>/scripts/dlg_claude_bg.py track <job_id>
```

`start/continue --wait-input` keeps following through such waits instead. The watcher's polling counts as activity, so the idle timeout does not end a background turn; pass `--max-runtime` to cap a turn, for example while waiting for the user.

## Judge and continue

`completed` means the session's turn ended, not that the work is correct: inspect the diff and run the checks that matter. `continue <job_id> --task "..."` sends the follow-up to the same session; if the session is still open, it is stopped first and resumed with the same ID and conversation. If Claude reports a copy, the worker stops the copy and reports failure; inspect before retrying. Start a new job only for independent work, and never send two writers into one checkout.

## Sessions in the workspace

```bash
python3 <skill-dir>/scripts/dlg_claude_bg.py sessions [--workspace PATH] [--all]
python3 <skill-dir>/scripts/dlg_claude_bg.py sessions --logs <id> [--lines 40]
```

Lists Claude Code sessions in the folder (interactive and background, from `claude agents --json`) with trust status and attach hints, or a background session's recent output. It is read-only: ask the user before stopping, resuming or removing a session your job did not start.

## Details

`references/claude-bg.md` describes how a turn is dispatched and followed, the state mapping, result sources and limits. `references/runtime.md` covers the shared dlg runtime. Quota: Claude Code has no non-interactive read; use `/usage` in an attached session. This is the yolo package: new jobs run with `--permission-mode bypassPermissions`. With `--safe` (`acceptEdits`), other approvals wait for the user. The posture is fixed at the first start.
