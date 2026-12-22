# Changelog

## 2.0.1

- Add native Windows process liveness, CPU accounting and descendant cleanup, with cross-platform stop/continue serialization and robust UTF-8 output.
- Run the offline lifecycle contract on Windows, Linux and macOS with Python 3.10 and 3.12. No provider credentials, active accounts or paid calls are needed by this matrix.
- Verify the exact OpenCode workspace/session before continuing. Preserve streamed reply fragments and require protocol-level completion evidence.
- Support Antigravity's documented adjustable effort tiers as well as advertised model variants; fixed budgets require explicit opt-in. Tighten Muse effort handling and Claude background-session identity checks.
- Preserve six independent MIT packages, explicit model selection, medium effort where available and the existing safe defaults.
