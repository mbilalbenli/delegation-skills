"""Generate dlg-<provider>-yolo from the safe plugin so both variants share one source.

Every replacement must match exactly once; a changed source fails the build instead of
silently producing a yolo package that still runs safe (or the reverse).
"""
import shutil

SUFFIX = '-yolo'
SAFE_FIRST = ('agy', 'muse')
CATALOG = ('codex', 'ds')

RESOLVE = '''def resolve_yolo(args: argparse.Namespace, previous: bool | None = None) -> bool:
    # Yolo package: unrestricted unless this turn or the job being continued chose --safe.
    if getattr(args, "yolo", None) is not None:
        return bool(args.yolo)
    return True if previous is None else previous
'''


def _swap(text, old, new, where):
    if text.count(old) != 1:
        raise ValueError(f'{where}: expected exactly one match, found {text.count(old)}: {old[:70]!r}')
    return text.replace(old, new)


def _core(skill, text, where):
    if skill in SAFE_FIRST:
        text = _swap(text, '''def resolve_yolo(args: argparse.Namespace, previous: bool | None = None) -> bool:
    # Unsafe execution must be consciously requested for each turn, never inherited.
    return getattr(args, "yolo", None) is True
''', RESOLVE, where)
    elif skill in CATALOG:
        text = _swap(text, 'os.environ.get("DLG_DEFAULT_MODE", "safe")', 'os.environ.get("DLG_DEFAULT_MODE", "yolo")', where)
        text = _swap(text, 'DLG_DEFAULT_MODE={raw!r}; using safe"', 'DLG_DEFAULT_MODE={raw!r}; using yolo"', where)
        text = _swap(text, 'return raw == "yolo"', 'return raw != "safe"', where)
    else:
        text = _swap(text, 'return False if previous is None else previous', 'return True if previous is None else previous', where)
    safe_help = 'safe posture (default for new jobs): ' if skill.startswith('claude-') else 'safe posture (default): '
    text = _swap(text, safe_help, 'safe posture: ', where)
    yolo_help = {'agy': 'explicit unrestricted posture: ', 'muse': 'explicit unrestricted posture: ',
                 'codex': 'explicit unattended approval override: ', 'ds': 'explicit unattended approval override: '
                 }.get(skill, 'explicitly disable permission prompts: ')
    return _swap(text, yolo_help, 'unrestricted posture (package default): ', where)


def _between(text, start, end, new, where):
    if text.count(start) != 1:
        raise ValueError(f'{where}: expected exactly one {start!r}')
    i = text.index(start)
    return text[:i] + new + text[text.index(end, i):]


def _skill(skill, text, where):
    i = text.index('\ndescription: ')
    j = text.index('\n', i + 1)
    text = text[:j] + ' This yolo variant runs workers without approval prompts by default.' + text[j:]
    if skill in SAFE_FIRST:
        text = _swap(text, f'**dlg-{skill}** plugin', f'**dlg-{skill}{SUFFIX}** plugin', where)
        return _between(text, "5. The default is the provider's safe posture;", ' Local state contains',
                        '5. This is the yolo package: every turn runs without approval prompts or a sandbox, so no `--yolo` flag is needed. '
                        'Pass `--safe` when the user wants a restricted worker; `continue` keeps the posture of the job. '
                        'Put real limits (read-only, allowed paths, no destructive commands) in the task text.', where)
    if skill in CATALOG:
        text = _swap(text, ' --workspace "$PWD" --safe --task-file', ' --workspace "$PWD" --task-file', where)
        text = _swap(text, f'`dlg-{skill}:{skill}`', f'`dlg-{skill}{SUFFIX}:{skill}`', where)
        return _swap(text, 'Keep `--safe` unless the user explicitly authorizes a different posture and the host permits it.',
                     'This is the yolo package: workers run without approval prompts by default. Pass `--safe` when the user wants a '
                     'restricted worker; `continue` keeps the posture of the job. Put real limits in the task text.', where)
    if skill == 'claude-headless':
        text = _swap(text, 'New workers use `--safe` by default: `acceptEdits`',
                     'This is the yolo package: new workers run with `--permission-mode bypassPermissions`. `--safe` switches to `acceptEdits`', where)
        return _swap(text, ' Only pass `--yolo` when the user explicitly authorizes that worker’s bypass of permission prompts.', '', where)
    text = _swap(text, 'New jobs default to `--safe` (`acceptEdits`), so other approvals wait for the user.',
                 'This is the yolo package: new jobs run with `--permission-mode bypassPermissions`. With `--safe` (`acceptEdits`), other approvals wait for the user.', where)
    return _swap(text, ' Only pass `--yolo` if the user explicitly authorizes bypassing approval prompts for this worker.', '', where)


def _transform(skill, rel, text):
    where = f'dlg-{skill}/{rel}'
    name = rel.rsplit('/', 1)[-1]
    if name == 'dlg_core.py':
        return _core(skill, text, where)
    if name == 'SKILL.md':
        return _skill(skill, text, where)
    if name == 'dlg_agy.py':
        # The agy terminal sandbox follows the posture: off for yolo, on for an explicit --safe.
        return _swap(text, 'args.sandbox if args.sandbox is not None else previous.get("sandbox", True)',
                     'args.sandbox if args.sandbox is not None else\n'
                     '                (not args.yolo if getattr(args, "yolo", None) is not None else previous.get("sandbox", False))', where)
    if name == 'runtime.md' and skill.startswith('claude-'):
        return _swap(text, 'New jobs use the approval-gated `--safe` posture by default. An explicitly authorized `--yolo` disables Claude permission prompts.',
                     'New jobs run with Claude permission prompts disabled (yolo package default). `--safe` selects the approval-gated posture.', where)
    if name == 'claude-headless.md':
        text = _swap(text, '# only if explicitly authorized: --yolo', '# yolo (package default)', where)
        return _swap(text, '# --safe (default)', '# --safe', where)
    if name == 'README.md':
        text = _swap(text, f'`dlg-{skill}:{skill}`', f'`dlg-{skill}{SUFFIX}:{skill}`', where)
        return _swap(text, 'safe-mode behavior', 'yolo and safe behavior', where)
    return text


def generate(root, skill):
    source = root / 'plugins' / f'dlg-{skill}'
    target = root / 'plugins' / f'dlg-{skill}{SUFFIX}'
    files = [p for p in sorted(source.rglob('*')) if p.is_file()
             and '__pycache__' not in p.parts and p.name != 'plugin.json']
    output = {}
    for path in files:
        rel = path.relative_to(source).as_posix()
        text = path.read_bytes().decode('utf-8').replace('\r\n', '\n')
        output[rel] = (_transform(skill, rel, text), path)
    if target.exists():
        shutil.rmtree(target)
    for rel, (text, path) in output.items():
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(text.encode('utf-8'))
        shutil.copymode(path, destination)
