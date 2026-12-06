#!/usr/bin/env python3
"""Refinery preflight doctor and crash recovery.

  check.py [--repo PATH] [--primary PATH] --bootstrap [--json]
  check.py [--repo PATH] [--primary PATH] [--strict] [--json]
  check.py [--repo PATH] [--primary PATH] --reconcile
"""
import argparse
import io
import json
import os
import re
import sys
from contextlib import ExitStack, nullcontext, redirect_stderr

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _fs import write_bytes  # noqa: E402
from _gate import cleanup_leftover_gate_worktrees, find_gate_receipt, gate_lock, gate_worktree_entries  # noqa: E402
from _git import (  # noqa: E402
    MIN_GIT_VERSION,
    find_checked_out_worktree_for_branch,
    list_worktrees,
    parse_git_version,
    resolve_repo_context,
    run_git,
)
from _proc import shell_operator_error  # noqa: E402
from _promote import reconcile_journal_unlocked  # noqa: E402
from _state import iter_ledger_unlocked, load_queue_unlocked, locked, reconcile_torn_ledger_unlocked, torn_ledger_error  # noqa: E402
from _trust import (  # noqa: E402
    JOURNAL_FILENAME,
    check_regex_value,
    check_trusted_hooks,
    compile_check_regex,
    configured_slots,
    gate_at_submit_enabled,
    load_trusted_governance,
    read_gate_cmd_sha,
    resolve_worktrees_dir,
    state_dir_of,
    validate_protected_branches,
)
from flow import contract_path, derive, matching_bytes, recorded_changes, revision_path  # noqa: E402

PLACEHOLDER_RE = re.compile(r'\b(TODO|TBD|FIXME)\b|<fill-in>', re.I)
HOME_PATH_RE = re.compile(r'(?:(?i:\b[A-Za-z]:[\\/]Users[\\/][^\\/\s]+)|/Users/(?!\*)[^/\s]+|/home/(?!\*)[^/\s]+)')
MAX_PROFILE_LINES = 100
MAX_ENVELOPE_LINES = 40


def _read_text(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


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


def read_ledger_for_diagnostics(sdir):
    # A partial ledger cannot establish a missing DISPATCH or the latest plan.
    with redirect_stderr(io.StringIO()):
        try:
            return iter_ledger_unlocked(sdir)
        except (SystemExit, OSError, UnicodeDecodeError):
            return None


def contract_records(sdir, rows):
    for change in sorted(recorded_changes(rows)):
        digest = derive(rows, change)['plan'].get('contract_sha256')
        yield change, contract_path(sdir, change), revision_path(sdir, digest), digest


def check_runtime_records(sdir, rows, q, errors, warnings):
    if q is not None:
        tasks = [r.get('task_id') for r in rows if r.get('event') == 'DISPATCH']
        for slot, lease in q['slots'].items():
            if not isinstance(lease, dict) or lease.get('status') != 'IN_PROGRESS' or lease.get('dispatch_state') != 'DISPATCHED':
                continue
            task = lease.get('task_id')
            if task and task not in tasks:
                errors.append(f'slot {slot!r} is bound to task {task!r} with no DISPATCH row. After flow.py start or fix, '
                              f'run slots.py release {slot} --reason TEXT and retry that verb. After cp.py event DISPATCH, '
                              'retry the same event.')

    for change, path, revision, digest in contract_records(sdir, rows):
        if matching_bytes(path, digest) is not None:
            continue
        message = f'contract for {change} is missing or differs from the plan recorded in the ledger'
        if matching_bytes(revision, digest) is not None:
            errors.append(f'{message}. To restore it, run check.py --reconcile.')
        else:
            warnings.append(f'{message}. No matching revision is available.')


def reconcile_contracts(sdir):
    """Restore plans from revisions matching the ledger and backfill missing revisions from intact plans."""
    rows = read_ledger_for_diagnostics(sdir)
    if rows is None:
        return
    for change, path, revision, digest in contract_records(sdir, rows):
        raw = matching_bytes(path, digest)
        if raw is not None:
            if not os.path.exists(revision):
                write_bytes(revision, raw)
            continue
        raw = matching_bytes(revision, digest)
        if raw is not None:
            write_bytes(path, raw)
            print(f'[reconcile] restored contract {path} from {revision}')
        else:
            print(f'[reconcile] contract for {change} is missing or differs from the recorded plan and has no matching revision',
                  file=sys.stderr)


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
    raw_checks = cfg.get('checks')
    if raw_checks is not None and not isinstance(raw_checks, dict):
        errors.append('config.json checks must be a JSON object')
        checks_cfg = {}
    else:
        checks_cfg = raw_checks or {}
        try:
            gate_at_submit_enabled(cfg)
        except SystemExit:
            errors.append('config.json checks.gate_at_submit must be a JSON boolean')
    try:
        compile_check_regex(checks_cfg, 'gate_count_regex')
    except ValueError as e:
        errors.append(str(e))
    missing_checks = []
    if not checks_cfg.get('gate_cmd') and not checks_cfg.get('gate_script'):
        missing_checks.append('checks.gate_cmd (or checks.gate_script)')
    if checks_cfg.get('gate_at_submit') is False and not checks_cfg.get('fast_cmd'):
        missing_checks.append('checks.fast_cmd when checks.gate_at_submit is false')
    if missing_checks:
        errors.append(f"config.json requires {' and '.join(missing_checks)}")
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
        queue_path = os.path.join(sdir, 'QUEUE.json')
        has_runtime = os.path.isfile(queue_path) or os.path.isfile(os.path.join(sdir, 'MERGE_LEDGER.jsonl'))
        state_errors = []
        with locked(sdir) if has_runtime else nullcontext():
            q = None
            if not has_runtime or not os.path.isfile(queue_path):
                errors.append(f'missing runtime {queue_path}; run slots.py init')
            else:
                try:
                    _, q = load_queue_unlocked(sdir)
                except SystemExit:
                    errors.append('QUEUE.json failed enforced Refinery v1 schema validation')
            if has_runtime:
                try:
                    torn = torn_ledger_error(sdir)
                    if torn:
                        state_errors.append(torn)
                except OSError as e:
                    state_errors.append(f'cannot check ledger for a torn last line: {e}')
                rows = read_ledger_for_diagnostics(sdir)
                if rows is not None:
                    check_runtime_records(sdir, rows, q, state_errors, warnings)

        if gov_ref == 'private-primary' and not errors:
            try:
                check_trusted_hooks(primary, cfg, gov_ref)
            except SystemExit:
                errors.append('private-mode hooks failed trusted hook validation (see the message above)')

        if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
            errors.append('unresolved .promote.journal.json present; run check.py --reconcile')

        errors.extend(state_errors)

        try:
            gate_entries = gate_worktree_entries(wt_root)
        except OSError as e:
            gate_entries = []
            errors.append(f'cannot list gate worktrees in {wt_root}: {e}')
        for entry in gate_entries:
            warnings.append(f'gate worktree {entry} is left over unless a gate is running; run check.py --reconcile')
        gate_paths = {os.path.normcase(entry) for entry in gate_entries}

        reg = [e for e in list_worktrees(primary) if not e.get('bare')]
        reg_paths = {os.path.realpath(e['path']) for e in reg}
        managed = {os.path.realpath(primary)}
        integ_br = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
        if check_regex_value(checks_cfg, 'gate_count_regex') is None:
            cmd_sha = read_gate_cmd_sha(primary, cfg, gov_ref)
            receipt = find_gate_receipt(primary, sdir, f'refs/heads/{integ_br}', cfg_sha, cmd_sha, require_pass=False)
            if receipt is not None and receipt.get('test_count', receipt.get('unittest_zero_tests', False)) is None:
                warnings.append('stored gate result for the integration head has no test count; configure checks.gate_count_regex')
        integ_wt = find_checked_out_worktree_for_branch(primary, integ_br)
        if integ_wt:
            managed.add(integ_wt)
        for sname in slot_names:
            spath = os.path.realpath(os.path.join(wt_root, sname))
            managed.add(spath)
            if spath not in reg_paths or not os.path.isdir(spath):
                errors.append(f'configured slot {sname!r} missing or unregistered at {spath}; run slots.py init')
        for e in reg:
            parent, name = os.path.split(e['path'])
            if os.path.normcase(os.path.join(os.path.realpath(parent), name)) in gate_paths:
                continue
            ep = os.path.realpath(e['path'])
            if ep not in managed:
                br = (e.get('branch') or 'detached').replace('refs/heads/', '')
                warnings.append(f'unmanaged/external worktree detected (hands-off): {ep} ({br})')

    # Keep the existing diagnostics, including the private trusted-hook check, independent of these errors.
    for key in ('gate_cmd', 'fast_cmd'):
        error = shell_operator_error(key, checks_cfg.get(key))
        if error:
            errors.append(error)
    try:
        compile_check_regex(checks_cfg, 'skip_regex')
    except ValueError as e:
        errors.append(str(e))

    return {
        'ok': len(errors) == 0, 'mode': 'bootstrap' if bootstrap else 'strict',
        'primary': primary, 'governance': gov_ref, 'config_sha': cfg_sha[:12],
        'errors': errors, 'warnings': warnings,
    }


def reconcile(primary):
    sdir = state_dir_of(primary)
    with ExitStack() as locks:
        try:
            locks.enter_context(gate_lock(sdir))
            locks.enter_context(locked(sdir))
            repaired = reconcile_torn_ledger_unlocked(sdir)
            if repaired is not None:
                ledger, archive = repaired
                print(f'[reconcile] saved torn last line from {ledger} to {archive}')
            reconcile_contracts(sdir)

            # Before initialization there is no trusted gate root to clean.
            local_cfg = os.path.join(primary, '.refinery', 'config.json')
            if os.path.isfile(local_cfg) or run_git(primary, 'ls-files', '--', '.refinery/config.json').stdout.strip():
                cfg, _, _ = load_trusted_governance(primary, allow_uncommitted_team=False)
                removed, errors = cleanup_leftover_gate_worktrees(primary, resolve_worktrees_dir(primary, cfg))
                for path in removed:
                    print(f'[reconcile] removed gate worktree {path}')
                if errors:
                    for error in errors:
                        sys.stderr.write(f'check.py: reconcile STOPPED: {error}\n')
                    return 2
        except OSError as e:
            sys.stderr.write(f'check.py: reconcile STOPPED: {e}\n')
            return 2
        return reconcile_journal_unlocked(primary)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='check.py', description='Refinery preflight doctor & journal reconciler.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    p.add_argument('--bootstrap', action='store_true')
    p.add_argument('--strict', action='store_true')
    p.add_argument('--reconcile', action='store_true')
    p.add_argument('--json', action='store_true')
    args = p.parse_args(argv)

    if args.reconcile:
        return reconcile(resolve_repo_context(args.repo, args.primary)['primary'])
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
