# Changelog

## 2.1.1

- Fix invalid YAML in the `SKILL.md` header of every yolo package. A strict parser rejected the description, so some clients could skip the skill. The safe packages were not affected.

## 2.1.0

- Add a yolo package for every worker (`dlg-agy-yolo`, `dlg-muse-yolo`, `dlg-codex-yolo`, `dlg-ds-yolo`, `dlg-claude-headless-yolo`, `dlg-claude-bg-yolo`). Workers run without approval prompts by default; `--safe` restricts a job. The existing packages are the safe variant and behave as before.
- Generate the yolo packages from the safe ones in `scripts/build_manifests.py`. `scripts/install_skill.py` accepts `--yolo`.

## 2.0.1

- Add native Windows process liveness, CPU accounting and descendant cleanup, with cross-platform stop/continue serialization and robust UTF-8 output.
- Run the offline lifecycle contract on Windows, Linux and macOS with Python 3.10 and 3.12. No provider credentials, active accounts or paid calls are needed by this matrix.
- Verify the exact OpenCode workspace/session before continuing. Preserve streamed reply fragments and require protocol-level completion evidence.
- Support Antigravity's documented adjustable effort tiers as well as advertised model variants; fixed budgets require explicit opt-in. Tighten Muse effort handling and Claude background-session identity checks.
- Preserve six independent MIT packages, explicit model selection, medium effort where available and the existing safe defaults.
