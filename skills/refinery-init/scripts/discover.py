#!/usr/bin/env python3
"""Read-only repository discovery, worktree inventory, and scanner-collision detector.

  discover.py [--repo PATH] [--primary PATH] [--json]
"""
import argparse
import json
import os
import re
import sys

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
    dirty = len([l for l in run_git(primary, 'status', '--porcelain', check=False).stdout.splitlines() if l.strip()])
    return default_br or (cur if cur != 'HEAD' else 'main'), cur, dirty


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
        dirty = len([l for l in run_git(ep, 'status', '--porcelain', check=False).stdout.splitlines() if l.strip()]) if os.path.isdir(ep) else -1
        wts.append({
            'path': ep, 'relpath': '.' if is_p else rel,
            'branch': (e.get('branch') or 'detached').replace('refs/heads/', ''),
            'head': str(e.get('head') or '')[:12], 'dirty': dirty, 'is_primary': is_p,
        })
    return wts


def _scan_dir(base_dir, rel_prefix=''):
    stacks, fast, gate, runners, gen_globs, no_fp, gate_defs = [], [], [], [], [], [], []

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
        for lf in ('package-lock.json', 'pnpm-lock.yaml', 'yarn.lock'):
            if os.path.isfile(os.path.join(base_dir, lf)):
                gen_globs.append(_p(lf))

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
        if os.path.isfile(os.path.join(base_dir, 'Cargo.lock')):
            gen_globs.append(_p('Cargo.lock'))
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

    if not rel_prefix:
        for pat in ('.github/workflows', 'bootloader', 'auth', 'migrations', 'security'):
            if os.path.isdir(os.path.join(base_dir, pat)):
                no_fp.append(f'{pat}/**')

    return stacks, fast, gate, runners, gen_globs, no_fp, gate_defs


def _discover_stacks(primary):
    stacks, fast, gate, runners, gen_globs, no_fp, gate_defs = _scan_dir(primary, '')
    subcomponents = []
    for entry in sorted(os.listdir(primary)):
        full = os.path.join(primary, entry)
        if entry in SKIP_DIRS or entry.startswith('.') or not os.path.isdir(full):
            continue
        if os.path.isfile(os.path.join(full, '.git')):
            continue
        s, f, g, r, gen, nfp, gd = _scan_dir(full, entry)
        if s or r:
            subcomponents.append({'dir': entry, 'stacks': s, 'runners': r})
        stacks.extend(s); fast.extend(f); gate.extend(g); runners.extend(r)
        gen_globs.extend(gen); no_fp.extend(nfp); gate_defs.extend(gd)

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
        'fast_candidates': _uniq(fast)[:6],
        'gate_candidates': _uniq(gate)[:6],
        'runner_hints': _uniq(runners)[:20],
        'ci_run_hints': _uniq(ci_hints)[:10],
        'generated_globs': _uniq(gen_globs),
        'no_fast_path_globs': _uniq(no_fp),
        'gate_definition_globs': _uniq(gate_defs),
    }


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
    existing_cfg = None
    if os.path.isfile(os.path.join(ref_dir, 'config.json')):
        try:
            existing_cfg = json.loads(read_text(os.path.join(ref_dir, 'config.json')))
        except ValueError:
            existing_cfg = {'error': 'invalid JSON'}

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

    return {
        'git_version': ver_str, 'git_ok': bool(ver and ver >= MIN_GIT_VERSION),
        'repo_name': repo_name, **ident,
        'default_branch': default_br, 'current_branch': cur_br, 'dirty_count': dirty,
        'existing_worktrees': wts, 'tracked_refinery_files': tracked_refinery,
        'existing_refinery': {
            'exists': os.path.isdir(ref_dir),
            'has_manifest': os.path.isfile(os.path.join(ref_dir, '.manifest.json')),
            'has_state': os.path.isdir(os.path.join(ref_dir, 'state')),
            'config': existing_cfg,
        },
        'guidance_files': guidance, 'has_primary_node_modules': has_nm,
        'scanner_collisions': collisions,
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
