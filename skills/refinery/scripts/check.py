#!/usr/bin/env python3
"""Refinery preflight doctor and interrupted-promotion reconciler.

  check.py [--repo PATH] [--primary PATH] --bootstrap [--json]
  check.py [--repo PATH] [--primary PATH] [--strict] [--json]
  check.py [--repo PATH] [--primary PATH] --probe-git-write [--dir PATH]
  check.py [--repo PATH] [--primary PATH] --reconcile
"""
import argparse
import json
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _git import (  # noqa: E402
    MIN_GIT_VERSION,
    find_checked_out_worktree_for_branch,
    list_worktrees,
    parse_git_version,
    resolve_repo_context,
    run_git,
)
from _gate import gate_lock  # noqa: E402
from _review import is_full_sha, resolve_review  # noqa: E402
from _state import load_queue_unlocked, locked  # noqa: E402
from _trust import (  # noqa: E402
    JOURNAL_FILENAME,
    configured_slots,
    load_trusted_governance,
    load_trusted_hooks,
    resolve_worktrees_dir,
    state_dir_of,
    validate_protected_branches,
    verify_private_trust_anchor,
)
import slots  # noqa: E402

PLACEHOLDER_RE = re.compile(r'\b(TODO|TBD|FIXME)\b|<fill-in>', re.I)
HOME_PATH_RE = re.compile(r'(?:(?i:\b[A-Za-z]:[\\/]Users[\\/][^\\/\s]+)|/Users/(?!\*)[^/\s]+|/home/(?!\*)[^/\s]+)')
MAX_PROFILE_LINES = 100
MAX_ENVELOPE_LINES = 40


def _read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def _read_ledger_unlocked_safe(state_dir):
    path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if not os.path.isfile(path):
        return None, f'missing {path}'
    rows = []
    try:
        with open(path, encoding='utf-8') as f:
            for i, line in enumerate(f, 1):
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if not isinstance(obj, dict):
                    return None, f'non-object JSONL row in {path}:{i}'
                rows.append(obj)
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as e:
        return None, f'unreadable {path}: {e}'
    return rows, None


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _iter_strings(k)
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_strings(item)


def _is_inside(parent, child):
    try:
        return os.path.commonpath([os.path.realpath(parent), os.path.realpath(child)]) == os.path.realpath(parent)
    except ValueError:
        return False


def detect_scanner_collisions(primary, wt_root):
    if not _is_inside(primary, wt_root):
        return []
    findings = []
    if os.path.isdir(os.path.join(primary, 'node_modules')):
        findings.append(('node_modules', 'error', 'nested worktrees inherit <primary>/node_modules upward; use sibling worktrees_dir'))
    pkg_text = _read_text(os.path.join(primary, 'package.json')) if os.path.isfile(os.path.join(primary, 'package.json')) else ''

    specs = (
        ('jest', ('jest.config.js', 'jest.config.cjs', 'jest.config.mjs', 'jest.config.ts', 'jest.config.json'), '"jest"', 'error', 'Jest detected without .refinery in testPathIgnorePatterns'),
        ('vitest', ('vitest.config.ts', 'vitest.config.js', 'vitest.config.mts', 'vitest.config.mjs', 'vite.config.ts'), '"vitest"', 'error', 'Vitest detected without explicit .refinery exclude'),
        ('eslint-flat', ('eslint.config.js', 'eslint.config.mjs', 'eslint.config.cjs', 'eslint.config.ts'), None, 'error', 'Flat ESLint config lacks global .refinery/** ignore'),
        ('tsconfig', ('tsconfig.json',), None, 'warn', 'tsconfig.json does not explicitly exclude .refinery'),
    )
    for tool, files, pkg_marker, sev, detail in specs:
        found = [fn for fn in files if os.path.isfile(os.path.join(primary, fn))]
        if found or (pkg_marker and pkg_marker in pkg_text):
            texts = [_read_text(os.path.join(primary, fn)) for fn in found] + ([pkg_text] if pkg_marker else [])
            if not any('.refinery' in t for t in texts):
                findings.append((tool, sev, detail))

    for py_cfg in ('pyproject.toml', 'pytest.ini', 'setup.cfg'):
        p = os.path.join(primary, py_cfg)
        if os.path.isfile(p):
            t = _read_text(p)
            if 'norecursedirs' in t and '.refinery' not in t and '.*' not in t:
                findings.append(('pytest', 'error', f'{py_cfg} sets custom norecursedirs without .* or .refinery'))

    if os.path.isfile(os.path.join(primary, 'Dockerfile')):
        dign = os.path.join(primary, '.dockerignore')
        if not os.path.isfile(dign) or '.refinery' not in _read_text(dign):
            findings.append(('docker', 'error', 'Dockerfile present without .refinery in .dockerignore'))

    return [{'tool': t, 'severity': s, 'detail': d} for t, s, d in findings]


def probe_git_write(target_dir):
    real_dir = os.path.realpath(target_dir)
    p = run_git(real_dir, 'rev-parse', '--absolute-git-dir', check=False)
    if p.returncode != 0:
        return False, f'not a git directory: {real_dir}'
    git_dir = p.stdout.strip()
    probe = os.path.join(git_dir, f'.refinery-write-probe-{uuid.uuid4().hex[:8]}')
    try:
        with open(probe, 'w', encoding='utf-8') as f:
            f.write('ok\n')
        os.remove(probe)
        return True, f'writable git dir: {git_dir}'
    except OSError as e:
        return False, f'git dir is NOT writable ({git_dir}): {e}'


def reconcile_journal(primary):
    sdir = state_dir_of(primary)
    jpath = os.path.join(sdir, JOURNAL_FILENAME)
    if not os.path.exists(jpath):
        print('[reconcile] OK no pending promotion journal')
        return 0
    with gate_lock(sdir), locked(sdir):
        if not os.path.exists(jpath):
            print('[reconcile] OK no pending promotion journal')
            return 0
        load_queue_unlocked(sdir)
        with open(jpath, encoding='utf-8') as f:
            journal = json.load(f)
        target_ref, expected, candidate = journal['target_ref'], journal['expected_head'], journal['candidate_sha']
        actual = run_git(primary, 'rev-parse', '--verify', f'{target_ref}^{{commit}}').stdout.strip()
        if actual == expected:
            os.remove(jpath)
            print(f'[reconcile] OK pre-CAS journal cleared (ref stayed at {expected[:12]})')
            return 0
        if actual != candidate:
            sys.stderr.write(f'check.py: reconcile STOPPED: {target_ref} drifted to third OID {actual[:12]}\n')
            return 2
        target_wt = journal.get('target_worktree')
        if target_wt and os.path.isdir(target_wt):
            wt_status = [l for l in run_git(target_wt, 'status', '--porcelain', '--untracked-files=no').stdout.splitlines() if l.strip()]
            if wt_status:
                rt = run_git(target_wt, 'read-tree', '-u', '-m', expected, candidate, check=False)
                if rt.returncode != 0:
                    sys.stderr.write(f'check.py: reconcile STOPPED: read-tree -u -m failed in {target_wt}\n')
                    return 2
        slots.record_promotion_state_unlocked(sdir, journal)
        os.remove(jpath)
        print(f'[reconcile] OK finalized promotion {expected[:12]} -> {candidate[:12]} and cleared journal')
        return 0


def run_checks(repo, explicit_primary, bootstrap=False):
    errors, warnings = [], []
    ver, ver_str = parse_git_version(repo)
    if ver is None or ver < MIN_GIT_VERSION:
        errors.append(f'Git >= 2.38 required (found: {ver_str})')
    try:
        ctx = resolve_repo_context(repo, explicit_primary)
    except SystemExit:
        return {'ok': False, 'mode': 'bootstrap' if bootstrap else 'strict', 'errors': errors + ['failed to resolve primary repository context'], 'warnings': warnings}
    primary = ctx['primary']
    try:
        cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=bootstrap)
    except SystemExit:
        return {'ok': False, 'mode': 'bootstrap' if bootstrap else 'strict', 'primary': primary, 'errors': errors + ['failed to load trusted .refinery/config.json'], 'warnings': warnings}

    if cfg.get('schema_version') != 1:
        errors.append(f"config.json schema_version must be 1 (got {cfg.get('schema_version')!r})")
    mode = cfg.get('mode')
    if mode not in ('team', 'private'):
        errors.append(f'invalid mode {mode!r}')
    try:
        validate_protected_branches(cfg)
    except SystemExit:
        errors.append('config.json protected_branches must be a list of non-empty branch names')
    checks_cfg = cfg.get('checks') or {}
    if not checks_cfg.get('fast_cmd') or (not checks_cfg.get('gate_cmd') and not checks_cfg.get('gate_script')):
        errors.append('config.json requires checks.fast_cmd and checks.gate_cmd (or checks.gate_script)')
    try:
        slot_names = configured_slots(cfg)
    except SystemExit:
        slot_names = []
        errors.append('case-colliding slot names in config.json')

    ref_dir = os.path.join(primary, '.refinery')
    for fname, max_lines in (('profile.md', MAX_PROFILE_LINES), ('worker-envelope.md', MAX_ENVELOPE_LINES), ('review-checklist.md', None)):
        fpath = os.path.join(ref_dir, fname)
        if not os.path.isfile(fpath):
            errors.append(f'missing .refinery/{fname}')
            continue
        text = _read_text(fpath)
        if max_lines is not None and len(text.splitlines()) > max_lines:
            errors.append(f'.refinery/{fname} has {len(text.splitlines())} lines (cap <= {max_lines})')
        if PLACEHOLDER_RE.search(text):
            errors.append(f'.refinery/{fname} contains forbidden placeholder')
        if mode == 'team' and HOME_PATH_RE.search(text):
            errors.append(f'.refinery/{fname} contains personal home path')
    if mode == 'team' and any(HOME_PATH_RE.search(s) for s in _iter_strings(cfg)):
        errors.append('team mode config.json contains personal home path')

    sdir = state_dir_of(primary)
    wt_root = resolve_worktrees_dir(primary, cfg)
    if run_git(primary, 'check-ignore', '-q', '.refinery/state/QUEUE.json', check=False).returncode != 0:
        errors.append('.refinery/state/ is NOT ignored by Git')
    if _is_inside(primary, wt_root):
        rel_wt = os.path.relpath(wt_root, primary).replace('\\', '/')
        if run_git(primary, 'check-ignore', '-q', f'{rel_wt}/w1', check=False).returncode != 0:
            errors.append(f'nested worktrees_dir ({rel_wt}) is NOT ignored by Git')
    if mode == 'private':
        tracked = [l for l in run_git(primary, 'ls-files', '--', '.refinery').stdout.splitlines() if l.strip()]
        if tracked:
            errors.append(f'private mode has tracked .refinery file(s): {", ".join(tracked)}')
        if run_git(primary, 'check-ignore', '-q', '.refinery/config.json', check=False).returncode != 0:
            errors.append('private mode .refinery/config.json is NOT excluded via info/exclude')

    for col in detect_scanner_collisions(primary, wt_root):
        if col['severity'] == 'error' and not bool(cfg.get('scanner_excludes_verified')):
            errors.append(f"scanner collision ({col['tool']}): {col['detail']}")
        else:
            warnings.append(f"scanner notice ({col['tool']}): {col['detail']}")

    for label, rel_val in (('post_prepare hook', (cfg.get('hooks') or {}).get('post_prepare')), ('gate_script', checks_cfg.get('gate_script'))):
        if rel_val:
            norm = str(rel_val).replace('\\', '/')
            while norm.startswith('./'):
                norm = norm[2:]
            if not norm.startswith('.refinery/hooks/') or '..' in norm.split('/'):
                errors.append(f'{label} {rel_val!r} must reside inside .refinery/hooks/')
            elif not os.path.isfile(os.path.join(primary, *norm.split('/'))):
                errors.append(f'{label} missing: {rel_val}')

    if not bootstrap:
        q = None
        if not os.path.isfile(os.path.join(sdir, 'QUEUE.json')):
            errors.append(f'missing runtime {os.path.join(sdir, "QUEUE.json")}; run slots.py init')
        else:
            try:
                _, q, _ = load_queue_unlocked(sdir)
            except SystemExit:
                errors.append('QUEUE.json failed enforced Refinery v1 schema validation')

        if gov_ref == 'private-primary' and not errors:
            try:
                _, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
                verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)
            except SystemExit:
                errors.append('private-mode governance/hook drifted from state/host.json without USER_DECISION')

        if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
            errors.append('unresolved .promote.journal.json present; run check.py --reconcile')

        reg = [e for e in list_worktrees(primary) if not e.get('bare')]
        reg_paths = {os.path.realpath(e['path']) for e in reg}
        managed = {os.path.realpath(primary)}
        integ_br = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
        p_live = run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{integ_br}', check=False)
        integ_head_live = p_live.stdout.strip() if p_live.returncode == 0 else None
        if q is not None and q.get('integration_head'):
            if integ_head_live and integ_head_live != str(q['integration_head']).strip():
                warnings.append(f'integration_head drift: QUEUE.json has {str(q["integration_head"])[:12]} vs refs/heads/{integ_br} at {integ_head_live[:12]}')
        if q is not None:
            ledger_rows, ledger_err = _read_ledger_unlocked_safe(sdir)
            if ledger_err:
                warnings.append(f'review check skipped: {ledger_err}')
            else:
                for t in q.get('tickets') or []:
                    if not isinstance(t, dict):
                        continue
                    app_sha = str(t.get('approved_sha') or '').strip()
                    if not is_full_sha(app_sha):
                        continue
                    if integ_head_live and run_git(primary, 'merge-base', '--is-ancestor', app_sha, integ_head_live, check=False).returncode == 0:
                        continue
                    raw_tid = t.get('id')
                    _, rev_err = resolve_review(ledger_rows, raw_tid, app_sha, require_full_independence=True)
                    if rev_err:
                        try:
                            tid_label = raw_tid if isinstance(raw_tid, str) and raw_tid.strip() else repr(raw_tid)
                        except Exception:
                            tid_label = f'<{type(raw_tid).__name__}>'
                        warnings.append(f'unpromotable approved ticket {tid_label}@{app_sha[:12]}: {rev_err}')
        integ_wt = find_checked_out_worktree_for_branch(primary, integ_br)
        if integ_wt:
            managed.add(integ_wt)
        for sname in slot_names:
            spath = os.path.realpath(os.path.join(wt_root, sname))
            managed.add(spath)
            if spath not in reg_paths or not os.path.isdir(spath):
                errors.append(f'configured slot {sname!r} missing or unregistered at {spath}; run slots.py init')
        for e in reg:
            ep = os.path.realpath(e['path'])
            if ep not in managed:
                br = (e.get('branch') or 'detached').replace('refs/heads/', '')
                warnings.append(f'unmanaged/external worktree detected (hands-off): {ep} ({br})')

    return {
        'ok': len(errors) == 0, 'mode': 'bootstrap' if bootstrap else 'strict',
        'primary': primary, 'governance': gov_ref, 'config_sha': cfg_sha[:12],
        'errors': errors, 'warnings': warnings,
    }


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='check.py', description='Refinery preflight doctor & journal reconciler.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    p.add_argument('--bootstrap', action='store_true')
    p.add_argument('--strict', action='store_true')
    p.add_argument('--probe-git-write', action='store_true')
    p.add_argument('--dir', default=None)
    p.add_argument('--reconcile', action='store_true')
    p.add_argument('--json', action='store_true')
    args = p.parse_args(argv)

    if args.probe_git_write:
        ok, msg = probe_git_write(args.dir or args.repo)
        print(json.dumps({'ok': ok, 'detail': msg}) if args.json else f"[probe-git-write] {'PASS' if ok else 'FAIL'} {msg}")
        return 0 if ok else 2
    if args.reconcile:
        return reconcile_journal(resolve_repo_context(args.repo, args.primary)['primary'])
    res = run_checks(args.repo, args.primary, bootstrap=args.bootstrap)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"[check:{res['mode']}] {'PASS' if res['ok'] else 'FAIL'} primary={res.get('primary')} errors={len(res['errors'])} warnings={len(res['warnings'])}")
        for w in res['warnings']:
            print(f'  WARN: {w}')
        for e in res['errors']:
            print(f'  ERR:  {e}')
    return 0 if res['ok'] else 2


if __name__ == '__main__':
    sys.exit(main())
