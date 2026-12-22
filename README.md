# Delegation Skills · v2.0

One workflow for delegating bounded tasks to other coding agents. Install only the workers you need. Your primary agent remains responsible for permissions, verifying results, and continuing the same worker session.

## Choose your plugin

| Workflow label | Installable plugin | Worker |
| --- | --- | --- |
| `dlg:agy` | `dlg-agy` | Antigravity CLI |
| `dlg:muse` | `dlg-muse` | Muse Code |
| `dlg:codex` | `dlg-codex` | Codex CLI |
| `dlg:ds` | `dlg-ds` | OpenCode (including DeepSeek) |
| `dlg:claude-headless` | `dlg-claude-headless` | Claude Code headless |
| `dlg:claude-bg` | `dlg-claude-bg` | Claude Code background session |

All are independent packages; no board plugin or shared installation is required. `dlg:xxx` is the common natural-language workflow label. Clients that namespace by package name use the actual `dlg-xxx:xxx` skill identifier (for example `/dlg-agy:agy` in Claude Code), not a fabricated alias. Claude-to-Claude delegation is deliberately not exposed to prevent recursion.

## Install

Install Python 3.10+ and authenticate the provider's own CLI. This project does not supply subscriptions or credentials.

**Codex:** register the marketplace, then install the package you want.

```sh
codex plugin marketplace add mbilalbenli/delegation-skills
codex plugin add dlg-agy@delegation-skills
```

Other provider names in the table can replace `dlg-agy`.

**Claude Code:**

```text
/plugin marketplace add mbilalbenli/delegation-skills
/plugin install dlg-agy@delegation-skills
```

The Claude marketplace includes the four external-provider plugins, not its own two worker variants.

**Muse Code:**

```sh
muse plugins marketplace add delegation-skills mbilalbenli/delegation-skills
muse plugins install dlg-agy@delegation-skills
```

For a Claude worker in Muse, use the local plugin path after cloning (the Claude host marketplace excludes those workers).

**Antigravity:**

```sh
git clone https://github.com/mbilalbenli/delegation-skills.git
cd delegation-skills
agy plugin install ./plugins/dlg-codex
```

Other supported clients can install only the skill folder to their explicit skills directory:

```sh
python3 scripts/install_skill.py agy --destination /path/to/client/skills
```

The installer refuses to replace an existing directory. Check the [Codex plugin format](https://developers.openai.com/plugins/build/plugins) and [Claude plugin documentation](https://code.claude.com/docs/en/plugins) if your client version differs.

## Consistent workflow

1. Discover currently available models from the provider. If the user has not specified one, **ask** and show the available options. Never select a hard-coded model or automatically fall back to another model. Claude Code's installed CLI doesn't expose a supported noninteractive model catalog; use the authenticated `/model` picker and obtain an explicit choice.
2. Apply `medium` reasoning effort when unspecified. If the selected provider/model does not advertise or accept medium, show the supported options and ask the user which to use. Explicit user choices take priority. Some OpenCode models offer only provider-specific variants. No silent downgrade or provider substitution.
3. Give the worker an authorized, bounded objective, relevant context, exclusions and an acceptance check. Start safe (the provider's own sandbox/approval facilities still apply); only use a more permissive posture if the user explicitly authorizes it. Never use delegation to bypass a host restriction or quota.
4. Monitor status and results; verify the artifact/diff/test independently. Continue the same job for follow-ups; do not create a second worker by accident. Keep separate write workspaces when tasks overlap.

Each skill documents its local commands. The shared lifecycle is `doctor`, `models`, `start`, `status`, `follow`, `wait`, `tail`, `result`, `continue`, `list`, `stop`, `usage`, `prune`. `models` is read-only; where noninteractive discovery is unavailable it reports the supported manual discovery route. `usage` may be unavailable depending on provider; read the skill and never assume quota. Some providers expose additional commands. Claude background launch settings are fixed for the session; choose a new explicitly authorized job if a change is necessary.

Example from the repository (pick an actual model from `models`):

```sh
python3 plugins/dlg-agy/skills/agy/scripts/dlg_agy.py models
python3 plugins/dlg-agy/skills/agy/scripts/dlg_agy.py start \
    --workspace "$PWD" --model '<chosen-model-id>' --effort medium \
    --task 'Review this module and report testable findings. Do not change code.'
python3 plugins/dlg-agy/skills/agy/scripts/dlg_agy.py status '<job-id>'
python3 plugins/dlg-agy/skills/agy/scripts/dlg_agy.py result '<job-id>'
```

## Safety and lifecycle

The provider tools can access the specified workspace and may consume your subscription. Do not provide secrets in task prompts, share raw logs, or use `--yolo` by default. Worker logs and state are local, normally under `~/.local/state/dlg-v2/<provider>` or `$DLG_STATE_HOME`; keep them private. A supervisor timeout is not proof that a provider session ended: check results and the process before retrying. Only stop or prune jobs you are authorized to manage. Use `prune --dry-run` first. Do not run a worker against its own lead host recursively.

## Development and tests

```sh
python3 scripts/build_manifests.py
python3 -m unittest discover -s tests -v
```

Tests use local files and simulated provider commands; no paid generation is required. Provider capabilities and model IDs are live account-specific, so a successful packaging test does not guarantee access to every model. See each plugin's `SKILL.md` and references for limitations and troubleshooting.

## Version 2.0 changes

- Six separately installable plugins; no board.
- Explicit model selection with current catalog/interactive picker; no fixed model defaults.
- Medium effort default; specific user choice honored and unsupported effort rejected instead of silently substituted.
- Safe default permission posture, monitored worker lifecycle, same-session continuation and isolated v2 state.

## License

[MIT](LICENSE).
