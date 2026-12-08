#!/usr/bin/env python3
"""Read-only repository discovery, worktree inventory, and scanner-collision detector.

  discover.py [--repo PATH] [--primary PATH] [--json]
"""
import argparse
import json
import os
import re
import shlex
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _repo import (  # noqa: E402
    MIN_GIT_VERSION,
    detect_collisions,
    list_worktrees,
    parse_git_version,
    read_text,
    resolve_repo_identity,
    run_git,
)

SKIP_DIRS = frozenset(('.git', '.refinery', 'node_modules', 'build', 'dist', 'target', '__pycache__', '.venv', 'venv', '.workspace'))
STACK_MARKERS = (
    ('node', ('package.json',)),
    ('typescript', ('tsconfig.json',)),
    ('python', ('pyproject.toml', 'pytest.ini', 'setup.py', 'requirements.txt')),
    ('rust', ('Cargo.toml',)),
    ('go', ('go.mod',)),
    ('cmake', ('CMakeLists.txt',)),
    ('zephyr-west', ('west.yml', 'west.lock.json')),
)
RUNNER_PATTERN = re.compile(r'(check|test|gate|verify|lint|build|ctl|setup|run)', re.I)
MAKEFILES = ('GNUmakefile', 'makefile', 'Makefile')
MAKE_RULE = re.compile(r'^([^\t#:=\n][^#:=\n]*):(?!:*=)', re.M)


def _command_arg(value):
    if os.name != 'nt':
        return shlex.quote(value)
    if not value or re.search(r'[\s\'"&|;<>]', value):
        quote = "'" if '"' in value else '"'
        return f'{quote}{value}{quote}'
    return value


def _cmake_presets(base_dir, prefix):
    try:
        data = json.loads(read_text(os.path.join(base_dir, 'CMakePresets.json'), max_bytes=-1))
    except (ValueError, RecursionError):
        return [], None
    if not isinstance(data, dict):
        return [], None

    chdir = f'cmake -E chdir {_command_arg(prefix)} ' if prefix else ''
    steps, workflow = [], None
    for kind, command, options in (
        ('configure', 'cmake', ''),
        ('build', 'cmake --build', ''),
        ('test', 'ctest', ' --no-tests=error --output-on-failure'),
        ('workflow', 'cmake --workflow', ''),
    ):
        entries = data.get(f'{kind}Presets')
        if not isinstance(entries, list):
            continue
        for preset in entries:
            if not isinstance(preset, dict) or preset.get('hidden') is True:
                continue
            name = preset.get('name')
            if isinstance(name, str) and name:
                step = f'{chdir}{command} --preset {_command_arg(name)}{options}'
                if kind == 'workflow':
                    workflow = step
                else:
                    steps.append(step)
                break
    return steps, workflow


def _dirty_count(repo):
    status = run_git(repo, '--no-optional-locks', 'status', '--porcelain', check=False)
    return sum(bool(line.strip()) for line in status.stdout.splitlines())


def _detect_branches(primary):
    cur = run_git(primary, 'rev-parse', '--abbrev-ref', 'HEAD', check=False).stdout.strip() or 'HEAD'
    default_br = None
    p_sym = run_git(primary, 'symbolic-ref', '--short', 'refs/remotes/origin/HEAD', check=False)
    if p_sym.returncode == 0 and '/' in p_sym.stdout:
        default_br = p_sym.stdout.strip().split('/', 1)[1]
    if not default_br:
        for cand in ('main', 'master', 'develop', 'dev'):
            if run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{cand}', check=False).returncode == 0:
                default_br = cand
                break
    return default_br or (cur if cur != 'HEAD' else 'main'), cur, _dirty_count(primary)


def _inspect_worktrees(primary):
    primary_real = os.path.realpath(primary)
    wts = []
    for e in list_worktrees(primary):
        if e.get('bare') or not e.get('path'):
            continue
        ep = os.path.realpath(e['path'])
        is_p = (ep == primary_real)
        try:
            rel = os.path.relpath(ep, primary_real).replace('\\', '/')
        except ValueError:
            rel = ep
        dirty = _dirty_count(ep) if os.path.isdir(ep) else -1
        wts.append({
            'path': ep, 'relpath': '.' if is_p else rel,
            'branch': (e.get('branch') or 'detached').replace('refs/heads/', ''),
            'head': str(e.get('head') or '')[:12], 'dirty': dirty, 'is_primary': is_p,
        })
    return wts


def _scan_dir(base_dir, rel_prefix=''):
    stacks, fast, gate, runners, gate_defs = [], [], [], [], []

    def _p(fn):
        return f'{rel_prefix}/{fn}' if rel_prefix else fn

    for sname, markers in STACK_MARKERS:
        if any(os.path.isfile(os.path.join(base_dir, m)) for m in markers):
            stacks.append(sname)
    if any(fn.endswith(('.csproj', '.sln')) for fn in os.listdir(base_dir)):
        stacks.append('dotnet')

    if 'node' in stacks:
        gate_defs.append(_p('package.json'))
        try:
            scripts = json.loads(read_text(os.path.join(base_dir, 'package.json'))).get('scripts') or {}
        except ValueError:
            scripts = {}
        is_pnpm = os.path.isfile(os.path.join(base_dir, 'pnpm-lock.yaml'))
        is_yarn = os.path.isfile(os.path.join(base_dir, 'yarn.lock'))

        def _q(arg):
            return '"' + arg.replace('"', '\\"') + '"' if re.search(r'[\s&|<>^%!"\'();]', arg) else arg

        def _node_cmd(script_name):
            qs = _q(script_name)
            if not rel_prefix:
                return f'pnpm run {qs}' if is_pnpm else (f'yarn run {qs}' if is_yarn else f'npm run {qs}')
            qp = _q(rel_prefix)
            if is_pnpm:
                return f'pnpm --dir {qp} run {qs}'
            if is_yarn:
                return f'yarn --cwd {qp} run {qs}'
            return f'npm --prefix {qp} run {qs}'

        for k in ('test:unit', 'test:fast', 'test', 'lint', 'typecheck'):
            if k in scripts:
                fast.append(_node_cmd(k))
        for k in ('check', 'verify', 'ci', 'test', 'build'):
            if k in scripts:
                gate.append(_node_cmd(k))

    if 'python' in stacks:
        for fn in ('pyproject.toml', 'pytest.ini', 'setup.cfg'):
            if os.path.isfile(os.path.join(base_dir, fn)):
                gate_defs.append(_p(fn))
        tests_dir = os.path.join(base_dir, 'tests')
        has_tests = os.path.isdir(tests_dir) and any(fn.endswith('.py') for fn in os.listdir(tests_dir))
        if has_tests:
            py_txt = read_text(os.path.join(base_dir, 'pyproject.toml'))
            tpath = f'{rel_prefix}/tests' if rel_prefix else 'tests'
            qtpath = '"' + tpath.replace('"', '\\"') + '"' if re.search(r'[\s&|<>^%!"\'();]', tpath) else tpath
            if 'pytest' in py_txt or os.path.isfile(os.path.join(base_dir, 'pytest.ini')):
                fast.append(f'pytest -q {qtpath}')
                gate.append(f'pytest {qtpath}')
            else:
                cmd = f'python3 -m unittest discover -s {qtpath}'
                fast.append(cmd)
                gate.append(cmd)

    if 'rust' in stacks:
        gate_defs.append(_p('Cargo.toml'))
        fast.append('cargo test --lib')
        gate.append('cargo test')
    if 'go' in stacks:
        gate_defs.append(_p('go.mod'))
        fast.append('go test ./...')
        gate.append('go test -race ./...')
    if 'dotnet' in stacks:
        fast.append('dotnet test --no-restore')
        gate.append('dotnet test')
    if 'zephyr-west' in stacks and os.path.isfile(os.path.join(base_dir, 'west.lock.json')):
        gate_defs.append(_p('west.lock.json'))

    for sub in ('tools', 'scripts', '.local'):
        sdir = os.path.join(base_dir, sub)
        if os.path.isdir(sdir):
            for fn in sorted(os.listdir(sdir)):
                fp = os.path.join(sdir, fn)
                if os.path.isfile(fp) and fn.endswith(('.py', '.ps1', '.sh')) and RUNNER_PATTERN.search(fn):
                    runners.append(_p(f'{sub}/{fn}'))

    return stacks, fast, gate, runners, gate_defs


def _discover_stacks(primary):
    build_steps, build_fast, build_gate = [], [], []

    def scan(directory, prefix='', root_tools=()):
        stacks, fast, gate, runners, gate_defs = _scan_dir(directory, prefix)
        names = set(os.listdir(directory))

        def file_exists(name):
            return name in names and os.path.isfile(os.path.join(directory, name))

        def relative(path):
            return f'{prefix}/{path}' if prefix else path

        def add_steps(tool, steps):
            build_steps.append({'dir': prefix or '.', 'tool': tool, 'steps': steps})

        if 'make' not in root_tools:
            makefile = next((name for name in MAKEFILES if file_exists(name)), None)
            if makefile:
                stacks.append('make')
                gate_defs.extend([relative(makefile), relative('**/*.mk')])
                command = f'make -C {_command_arg(prefix)}' if prefix else 'make'
                build_fast.append(command)
                source = read_text(os.path.join(directory, makefile), max_bytes=-1)
                targets = {name for rule in MAKE_RULE.findall(source.replace('\\\n', ' ')) for name in rule.split()}
                for target in ('check', 'test'):
                    if target in targets:
                        candidate = f'{command} {target}'
                        build_gate.append(candidate)
                        add_steps('make', [candidate])

        src, build = _command_arg(prefix or '.'), _command_arg(relative('build'))
        if 'cmake' in stacks:
            if 'cmake' in root_tools:
                stacks.remove('cmake')
            else:
                gate_defs.extend([relative('**/CMakeLists.txt'), relative('**/*.cmake')])
                steps, workflow = [], None
                if file_exists('CMakePresets.json'):
                    gate_defs.append(relative('CMakePresets.json'))
                    steps, workflow = _cmake_presets(directory, prefix)
                if workflow:
                    build_gate.append(workflow)
                if not steps and not workflow:
                    steps = [f'cmake -S {src} -B {build}', f'cmake --build {build}',
                             f'ctest --test-dir {build} --no-tests=error --output-on-failure']
                if steps:
                    add_steps('cmake', steps)

        if 'meson' not in root_tools and file_exists('meson.build'):
            stacks.append('meson')
            gate_defs.append(relative('**/meson.build'))
            gate_defs.extend(relative(name) for name in ('meson.options', 'meson_options.txt') if file_exists(name))
            add_steps('meson', [f'meson setup {build} {src}', f'meson compile -C {build}', f'meson test -C {build}'])

        return stacks, fast, gate, runners, gate_defs

    stacks, fast, gate, runners, gate_defs = scan(primary)
    root_tools = set(stacks)
    subcomponents = []
    for entry in sorted(os.listdir(primary)):
        full = os.path.join(primary, entry)
        if entry in SKIP_DIRS or entry.startswith('.') or not os.path.isdir(full):
            continue
        if os.path.isfile(os.path.join(full, '.git')):
            continue
        s, f, g, r, gd = scan(full, entry, root_tools)
        if s or r:
            subcomponents.append({'dir': entry, 'stacks': s, 'runners': r})
        stacks.extend(s); fast.extend(f); gate.extend(g); runners.extend(r)
        gate_defs.extend(gd)

    ci_hints = []
    wf_dir = os.path.join(primary, '.github', 'workflows')
    if os.path.isdir(wf_dir):
        for fn in sorted(os.listdir(wf_dir)):
            if fn.endswith(('.yml', '.yaml')):
                for line in read_text(os.path.join(wf_dir, fn)).splitlines():
                    m = re.match(r'^\s*(?:run|working-directory):\s*(.+)$', line)
                    if m and not m.group(1).strip().startswith('|'):
                        ci_hints.append(m.group(1).strip())

    def _uniq(seq):
        return list(dict.fromkeys(seq))

    return {
        'stacks': _uniq(stacks) or ['generic'],
        'subcomponents': subcomponents,
        'fast_candidates': _uniq(_uniq(fast)[:6] + build_fast),
        'gate_candidates': _uniq(_uniq(gate)[:6] + build_gate),
        'runner_hints': _uniq(runners)[:20],
        'ci_run_hints': _uniq(ci_hints)[:10],
        'gate_definition_globs': _uniq(gate_defs),
        'build_steps': build_steps,
        'submodules': os.path.isfile(os.path.join(primary, '.gitmodules')),
    }


def _missing_required_keys(config):
    checks = config.get('checks') if isinstance(config, dict) else None
    if not isinstance(checks, dict):
        checks = {}
    missing = []
    count_regex = checks.get('gate_count_regex')
    if count_regex is None or (isinstance(count_regex, str) and not count_regex.strip()):
        missing.append('checks.gate_count_regex')
    if not str(checks.get('gate_cmd') or '').strip() and not checks.get('gate_script'):
        missing.append('checks.gate_cmd')
    policy = config.get('policy') if isinstance(config, dict) else None
    light = isinstance(policy, dict) and policy.get('default_lane', 'light') == 'light'
    if (checks.get('gate_at_submit') is False or light) and not str(checks.get('fast_cmd') or '').strip():
        missing.append('checks.fast_cmd')
    return missing


def _queue_info(ref_dir):
    try:
        with open(os.path.join(ref_dir, 'state', 'QUEUE.json'), encoding='utf-8') as f:
            queue = json.load(f)
    except FileNotFoundError:
        return {'active_leases': []}
    except OSError:
        return {'queue_error': 'cannot read QUEUE.json'}
    except (ValueError, RecursionError):
        return {'queue_error': 'QUEUE.json is not readable UTF-8 JSON'}
    if not isinstance(queue, dict) or not isinstance(queue.get('slots'), dict):
        return {'queue_error': 'QUEUE.json has no slots map'}

    active = []
    for slot, lease in queue['slots'].items():
        if not isinstance(lease, dict) or 'status' not in lease:
            return {'queue_error': f'invalid lease for {slot!r} in QUEUE.json'}
        if lease['status'] != 'IDLE':
            active.append({'slot': slot, 'status': lease['status'],
                           'ticket_id': lease.get('ticket_id'), 'task_id': lease.get('task_id')})
    return {'active_leases': active}


def discover(repo_path='.', explicit_primary=None):
    ver, ver_str = parse_git_version(repo_path)
    ident = resolve_repo_identity(repo_path, explicit_primary)
    if ident.get('bare_requires_primary'):
        return {'git_version': ver_str, 'git_ok': bool(ver and ver >= MIN_GIT_VERSION), **ident, 'error': 'bare repository requires --primary <checkout-path>'}

    primary = ident['primary_checkout']
    repo_name = os.path.basename(primary.rstrip('/\\')) or 'repo'
    default_br, cur_br, dirty = _detect_branches(primary)
    wts = _inspect_worktrees(primary)
    stack_info = _discover_stacks(primary)
    has_nm, collisions = detect_collisions(primary)
    tracked_refinery = [l.strip() for l in run_git(primary, 'ls-files', '--', '.refinery', check=False).stdout.splitlines() if l.strip()]

    ref_dir = os.path.join(primary, '.refinery')
    existing_refinery = {
        'exists': os.path.isdir(ref_dir),
        'has_manifest': os.path.isfile(os.path.join(ref_dir, '.manifest.json')),
        'has_state': os.path.isdir(os.path.join(ref_dir, 'state')),
        'config': None,
    }
    existing_worktree_dir = {}
    if os.path.isfile(os.path.join(ref_dir, 'config.json')):
        try:
            existing_cfg = json.loads(read_text(os.path.join(ref_dir, 'config.json')))
        except ValueError:
            existing_refinery['config'] = {'error': 'invalid JSON'}
        else:
            existing_refinery['config'] = existing_cfg
            existing_refinery['missing_required_keys'] = _missing_required_keys(existing_cfg)
            existing_refinery.update(_queue_info(ref_dir))
            if isinstance(existing_cfg, dict) and 'worktrees_dir' in existing_cfg:
                existing_worktree_dir['existing_worktrees_dir'] = existing_cfg['worktrees_dir']

    guidance = [fn for fn in ('AGENTS.md', 'CLAUDE.md', 'GEMINI.md') if os.path.isfile(os.path.join(primary, fn))]
    has_err_col = any(c['severity'] == 'error' for c in collisions)
    if has_nm or has_err_col:
        rec_wt = f'../{repo_name}-refinery-worktrees'
        rec_reason = 'sibling worktrees recommended to isolate from <primary>/node_modules and/or colliding scanners; configure harness extra-dir permissions.'
        extra_dir = True
    else:
        rec_wt = '.refinery/worktrees'
        rec_reason = 'nested .refinery/worktrees inherits workspace trust with no scanner collisions.'
        extra_dir = False
    if existing_worktree_dir:
        value = existing_worktree_dir['existing_worktrees_dir']
        rec_reason = f'The existing worktrees_dir {value!r} is in use. Changing it is a topology change. {rec_reason}'

    return {
        'git_version': ver_str, 'git_ok': bool(ver and ver >= MIN_GIT_VERSION),
        'repo_name': repo_name, **ident,
        'default_branch': default_br, 'current_branch': cur_br, 'dirty_count': dirty,
        'existing_worktrees': wts, 'tracked_refinery_files': tracked_refinery,
        'existing_refinery': existing_refinery,
        'guidance_files': guidance, 'has_primary_node_modules': has_nm,
        'scanner_collisions': collisions,
        **existing_worktree_dir,
        'recommended_worktrees_dir': rec_wt, 'worktree_recommendation_reason': rec_reason,
        'extra_dir_required': extra_dir, **stack_info,
    }


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='discover.py', description='Read-only repository discovery for refinery-init.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    p.add_argument('--json', action='store_true')
    args = p.parse_args(argv)
    info = discover(args.repo, args.primary)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 2 if info.get('error') else 0


if __name__ == '__main__':
    sys.exit(main())
