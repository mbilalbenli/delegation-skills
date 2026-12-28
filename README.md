# Delegation Skills · v2.1.1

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

### Safe or yolo

Every worker comes in two packages. Install the one that matches how you want workers to run:

| Package | Default posture |
| --- | --- |
| `dlg-agy`, `dlg-muse`, `dlg-codex`, `dlg-ds`, `dlg-claude-headless`, `dlg-claude-bg` | **Safe:** the provider's approval prompts and sandbox stay on. `--yolo` lifts them for a turn. |
| The same name with `-yolo`, for example `dlg-agy-yolo` | **Yolo:** workers run without approval prompts, and without a sandbox where the provider has one. `--safe` restricts a job. |

A yolo worker can run any command and change any file your account can. Use it only in workspaces you trust, and put real limits in the task text. Install one variant per worker: both contain the same skill name, so having both makes the choice ambiguous. In the examples below, add `-yolo` to a package name to get that variant. Job history is shared between the variants, and `continue` in a yolo package keeps the posture the job already had.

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

The Claude marketplace includes the four external-provider plugins in both variants, not its own two worker variants.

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
# yolo variant
python3 scripts/install_skill.py agy --yolo --destination /path/to/client/skills
```

The installer refuses to replace an existing directory. Check the [Codex plugin format](https://developers.openai.com/plugins/build/plugins) and [Claude plugin documentation](https://code.claude.com/docs/en/plugins) if your client version differs.

### Platform and CLI checks

Use the provider's native binary for your platform; on Windows the wrappers
require a direct executable (e.g. `codex.exe`, `claude.exe`, `agy.exe`,
`opencode.exe`), not arbitrary npm `.cmd`/`.bat` shims. Official npm Codex installs may resolve to the package’s validated Node entrypoint without invoking its shell shim. Otherwise,
install the official native package or set the documented `DLG_*_BIN` to its
absolute executable path. Muse availability depends on the native binaries
provided for your account/platform. Run the skill's `doctor` after installation.
On native Windows use `py -3` or `python` instead of `python3`; WSL is a
separate Linux environment with separate CLI authentication.

| Provider contract reviewed | Upstream reference |
| --- | --- |
| Claude Code 2.1.355 | [Install](https://code.claude.com/docs/en/setup) · [CLI](https://code.claude.com/docs/en/cli-reference) · [Background](https://code.claude.com/docs/en/agent-view#from-your-shell) |
| Codex CLI 0.179.0 | [Release](https://github.com/openai/codex/releases/tag/rust-v0.179.0) · [CLI](https://developers.openai.com/codex/cli/reference) |
| Antigravity 1.5.31 | [Install](https://antigravity.google/docs/getting-started/?tab=cli) · [Effort](https://antigravity.google/docs/cli/commands/effort/) |
| OpenCode 2.6.7 | [Release](https://github.com/anomalyco/opencode/releases/tag/v2.6.7) · [CLI](https://opencode.ai/docs/cli/) |
| Muse 1.5.0 | [Changelog](https://dev.meta.ai/docs/muse-code/changelog) |

These are inspected upstream contracts, not a claim that every version and
account was exercised with a live model. On Windows prompts passed as a
single argument (e.g. some interactive-style resume paths) must fit the
native command-line limit; put large context in a workspace file, then
reference it with a short task. Job state uses `%LOCALAPPDATA%/dlg-v2` on native
Windows unless explicitly configured. An exit without a recognized terminal
result is `unverified`; inspect the session and log before continuing or retrying.

## Consistent workflow

1. Discover currently available models from the provider. If the user has not specified one, **ask** and show the available options. Never select a hard-coded model or automatically fall back to another model. Claude Code's installed CLI doesn't expose a supported noninteractive model catalog; use the authenticated `/model` picker and obtain an explicit choice.
2. Apply `medium` reasoning effort when unspecified. If the selected provider/model does not advertise or accept medium, show the supported options and ask the user which to use. Explicit user choices take priority. Some OpenCode models offer only provider-specific variants. No silent downgrade or provider substitution.
3. Give the worker an authorized, bounded objective, relevant context, exclusions and an acceptance check. The safe packages start with the provider's own sandbox/approval facilities; use a more permissive posture there only if the user explicitly authorizes it. Installing a yolo package is that choice for its workers. Never use delegation to bypass a host restriction or quota.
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

The provider tools can access the specified workspace and may consume your subscription. Do not provide secrets in task prompts or share raw logs. Choose a yolo package only when unrestricted workers are acceptable. Worker logs and state are local, normally under `~/.local/state/dlg-v2/<provider>` or `$DLG_STATE_HOME`; keep them private. A supervisor timeout is not proof that a provider session ended: check results and the process before retrying. Only stop or prune jobs you are authorized to manage. Use `prune --dry-run` first. Do not run a worker against its own lead host recursively.

## Development and tests

```sh
python3 scripts/build_manifests.py   # also regenerates plugins/*-yolo from the safe plugins; do not edit those by hand
python3 -m unittest discover -s tests -v
```

Tests use local files and simulated provider commands; no paid generation is required. See the [changelog](CHANGELOG.md). Provider capabilities and model IDs are live account-specific, so a successful packaging test does not guarantee access to every model. See each plugin's `SKILL.md` and references for limitations and troubleshooting.

## Version 2.0 changes

- Six separately installable plugins; no board.
- Explicit model selection with current catalog/interactive picker; no fixed model defaults.
- Medium effort default; specific user choice honored and unsupported effort rejected instead of silently substituted.
- Safe default permission posture, monitored worker lifecycle, same-session continuation and isolated v2 state.

## License

[MIT](LICENSE).

### Worker lifecycle safety

On Linux, detached workers require kernel/Python pidfd support (Linux kernel 5.3+ and Python with pidfd APIs) and a dedicated supervisor
registered as a child subreaper. The supervisor signals only positively identified owned
descendants, including detached helpers adopted after their original parent exits.
If its supervisor disappears or cleanup cannot be verified, do not resume or prune that
job automatically: inspect the original provider/session manually. State and session metadata
are published together only after final progress is recorded. This does not constitute
evidence of cancellation in a remote provider.

OpenCode jobs use a private `run --standalone` server. On Unix, a graceful exit code 143
following the stop request is required to confirm provider-level cancellation (OpenCode
2.2.6+); forced termination or Windows local containment without such a receipt is reported
as unverified. Session inspection remains read-only before a resume. See the
[OpenCode CLI manual](https://opencode.ai/docs/cli/commands/).
