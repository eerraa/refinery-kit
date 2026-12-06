#!/usr/bin/env python3
"""Isolated detached gate execution for Refinery."""
import contextlib
import json
import os
import re
import sys
import time
import uuid

from _fs import (
    fail,
    file_lock,
    now,
    safe_cleanup_temp_worktree,
    sha256_bytes,
    write_bytes,
    write_json,
)
from _git import resolve_repo_context, run_git
from _proc import build_command_argv, build_script_argv, run_managed_process, sanitize_gate_env
from _state import load_queue_unlocked, locked
from _trust import (
    JOURNAL_FILENAME,
    compile_check_regex,
    compute_gate_cmd_sha,
    gate_timeout_seconds,
    load_trusted_governance,
    load_trusted_hooks,
    resolve_worktrees_dir,
    state_dir_of,
)


def gate_lock(state_dir, timeout=10800):
    return file_lock(os.path.join(state_dir, '.gate.lock'), timeout=timeout)


def gate_worktree_entries(wt_root):
    """List gate entries by name without resolving links at those paths."""
    try:
        names = os.listdir(wt_root)
    except FileNotFoundError:
        return []
    return [os.path.join(wt_root, name) for name in sorted(names) if re.fullmatch(r'\.g-[0-9a-f]{8}', name)]


def cleanup_leftover_gate_worktrees(primary, wt_root, env=None):
    """Remove leftovers and prune registrations while the caller holds .gate.lock."""
    removed, errors = [], []
    try:
        entries = gate_worktree_entries(wt_root)
    except OSError as e:
        entries = []
        errors.append(f'cannot list gate worktrees in {wt_root}: {e}')
    for path in entries:
        try:
            safe_cleanup_temp_worktree(wt_root, path)
        except (OSError, RuntimeError) as e:
            errors.append(f'cannot remove gate worktree {path}: {e}')
        else:
            removed.append(path)
    try:
        prune = run_git(primary, 'worktree', 'prune', check=False, env=env)
        if prune.returncode:
            errors.append(f'git worktree prune failed in {primary}: {(prune.stderr or prune.stdout).strip()}')
    except OSError as e:
        errors.append(f'git worktree prune failed in {primary}: {e}')
    return removed, errors


def gate_receipt_key(tree_sha, config_sha, cmd_sha):
    payload = json.dumps({
        'tree_sha': tree_sha,
        'config_sha': config_sha,
        'cmd_sha': cmd_sha,
    }, sort_keys=True).encode('utf-8')
    return sha256_bytes(payload)


def gate_receipt_path(state_dir, tree_sha, config_sha, cmd_sha):
    return os.path.join(state_dir, 'gates', f'{gate_receipt_key(tree_sha, config_sha, cmd_sha)}.json')


def read_gate_receipt(state_dir, tree_sha, config_sha, cmd_sha, *, require_pass=True):
    gate_path = gate_receipt_path(state_dir, tree_sha, config_sha, cmd_sha)
    if not os.path.isfile(gate_path):
        return gate_path, None, f'missing Lead-owned gate result {gate_path}; run slots.py gate first'
    try:
        with open(gate_path, encoding='utf-8') as f:
            gate = json.load(f)
    except (OSError, ValueError):
        return gate_path, None, f'unreadable gate result {gate_path}'
    if not isinstance(gate, dict):
        return gate_path, None, f'invalid gate result {gate_path}'
    rejected = f'gate result {gate_path} does not match tree/config/cmd or did not pass cleanly'
    if (
        type(gate.get('schema_version')) is not int
        or gate.get('schema_version') != 1
        or gate.get('tree_sha') != tree_sha
        or gate.get('config_sha') != config_sha
        or gate.get('cmd_sha') != cmd_sha
    ):
        return gate_path, None, rejected
    if require_pass and (
        type(gate.get('exit_code')) is not int
        or gate.get('exit_code') != 0
        or gate.get('timed_out') is not False
        or gate.get('setup_error') is not None
        or gate.get('regex_matched') is not True
        or gate.get('unittest_zero_tests') is True
        or gate.get('test_count') == 0
        or gate.get('test_count_error') is not None
        or gate.get('clean_before') is not True
        or gate.get('tracked_clean_after') is not True
        or gate.get('cleanup_error') is not None
    ):
        return gate_path, None, rejected
    return gate_path, gate, None


def check_gate_receipt(state_dir, tree_sha, config_sha, cmd_sha):
    """Return (gate_path, None) for a matching passing Lead-owned receipt, or (gate_path, err)."""
    path, _, err = read_gate_receipt(state_dir, tree_sha, config_sha, cmd_sha)
    return path, err


def find_gate_receipt(primary, state_dir, commit, config_sha, cmd_sha, *, require_pass=True):
    if cmd_sha is None:
        return None
    try:
        tree = run_git(primary, 'rev-parse', '--verify', f'{commit}^{{tree}}', check=False)
    except OSError:
        return None
    if tree.returncode:
        return None
    _, receipt, _ = read_gate_receipt(state_dir, tree.stdout.strip(), config_sha, cmd_sha, require_pass=require_pass)
    return receipt


def gate_test_count(checks, output):
    """Return the count and any count error that the number alone cannot represent."""
    try:
        pattern = compile_check_regex(checks, 'gate_count_regex')
    except ValueError as e:
        return None, str(e)
    if pattern is None:
        summaries = re.findall(r'^Ran ([0-9]+) tests? in ', output, re.M)
        if not summaries:
            return None, None
        try:
            return int(summaries[-1].lstrip('0') or '0'), None
        except ValueError:
            # A positive summary beyond Python's decimal conversion limit still passes the default count check.
            return None, None
    if not pattern.groups:
        return sum(1 for _ in pattern.finditer(output)), None

    captures = pattern.findall(output)
    if not captures:
        return None, 'no test count was found (checks.gate_count_regex)'
    try:
        count = int(captures[-1])
        if count >= 0:
            return count, None
    except ValueError:
        pass
    return None, 'checks.gate_count_regex did not capture a non-negative integer'


def parse_ticket_map(single_ticket, tickets_arg, primary, candidate_sha):
    if single_ticket and tickets_arg:
        fail('pass either --ticket or --tickets, not both')
    if single_ticket:
        return {single_ticket.strip(): candidate_sha}
    if not tickets_arg:
        fail('requires --ticket <ID> or --tickets <T1=SHA1,T2=SHA2>')
    out = {}
    for raw in tickets_arg.split(','):
        item = raw.strip()
        if not item:
            continue
        if '=' in item:
            tid, ref = item.split('=', 1)
            tid = tid.strip()
            sha = run_git(primary, 'rev-parse', '--verify', f'{ref.strip()}^{{commit}}').stdout.strip()
        else:
            tid, sha = item, candidate_sha
        if not tid or tid in out:
            fail(f'invalid or duplicate ticket specification: {raw!r}')
        out[tid] = sha
    if not out:
        fail('empty --tickets mapping')
    return out


def execute_gate(repo, primary_arg, candidate, base, ticket=None, tickets=None):
    ctx = resolve_repo_context(repo, primary_arg)
    primary = ctx['primary']
    sdir = state_dir_of(primary)

    # Hold .gate.lock BEFORE loading governance, checking journal, or verifying hooks (strict .gate.lock -> .cp.lock).
    with gate_lock(sdir):
        cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)
        with locked(sdir):
            load_queue_unlocked(sdir)
            if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
                fail(f'pending promotion journal found in {sdir}; run check.py --reconcile first')

        cand_sha = run_git(primary, 'rev-parse', '--verify', f'{candidate}^{{commit}}').stdout.strip()
        tree_sha = run_git(primary, 'rev-parse', '--verify', f'{cand_sha}^{{tree}}').stdout.strip()

        checks = cfg.get('checks') or {}
        gate_cmd = checks.get('gate_cmd')
        pp_path, pp_sha, gs_path, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
        if not gate_cmd and not gs_path:
            fail('trusted .refinery/config.json requires checks.gate_cmd or checks.gate_script')
        cmd_sha = compute_gate_cmd_sha(cfg, pp_sha, gs_sha)

        # Write a provisional failing receipt IMMEDIATELY after resolving (tree_sha, cfg_sha, cmd_sha)
        # (BEFORE base/ticket parsing, worktree setup, or command execution) so NO earlier PASS for
        # the same tree, config and command survives any rerun failure.
        gates_dir = os.path.join(sdir, 'gates')
        os.makedirs(gates_dir, exist_ok=True)
        result_path = gate_receipt_path(sdir, tree_sha, cfg_sha, cmd_sha)
        write_json(result_path, {
            'schema_version': 1, 'candidate_sha': cand_sha, 'base_sha': None,
            'tree_sha': tree_sha, 'config_sha': cfg_sha, 'cmd_sha': cmd_sha,
            'governance_ref': gov_ref, 'ticket_shas': {},
            'exit_code': 1, 'timed_out': False, 'regex_matched': False,
            'test_count': None,
            'clean_before': False, 'tracked_clean_after': False,
            'setup_error': 'gate in progress or aborted',
            'cleanup_error': None, 'duration_s': 0.0,
            'recorded_at': now(), 'output_tail': [],
        })

        base_sha = run_git(primary, 'rev-parse', '--verify', f'{base}^{{commit}}').stdout.strip()
        ticket_shas = parse_ticket_map(ticket, tickets, primary, cand_sha)

        gate_regex = checks.get('gate_success_regex')
        gate_timeout = gate_timeout_seconds(checks)
        heavy_lock_name = cfg.get('heavy_lock')

        wt_root = resolve_worktrees_dir(primary, cfg)
        gate_env = sanitize_gate_env(os.environ)
        cleanup_leftover_gate_worktrees(primary, wt_root, env=gate_env)
        while True:
            tmp_wt = os.path.join(wt_root, f'.g-{uuid.uuid4().hex[:8]}')
            if not os.path.lexists(tmp_wt):
                break

        gate_env.update({
            'REFINERY_CANDIDATE_SHA': cand_sha, 'REFINERY_BASE_SHA': base_sha,
            'REFINERY_WORKTREE': tmp_wt, 'REFINERY_PRIMARY': primary,
        })
        if gs_path:
            gate_env['REFINERY_GATE_SCRIPT'] = gs_path

        t0 = time.monotonic()
        rc, output, timed_out = 1, None, False
        clean_before = tracked_clean_after = False
        regex_matched = True
        setup_err = None
        cleanup_err = None
        log_err = log_path = None
        created_stat = None

        try:
            os.makedirs(wt_root, exist_ok=True)
            existed_before = os.path.lexists(tmp_wt)
            p_add = run_git(primary, 'worktree', 'add', '--detach', tmp_wt, cand_sha, check=False, env=gate_env)
            if not existed_before and os.path.lexists(tmp_wt):
                st_c = os.lstat(tmp_wt)
                created_stat = (st_c.st_dev, st_c.st_ino)
            if p_add.returncode != 0:
                setup_err = f'git worktree add failed: {(p_add.stderr or p_add.stdout).strip()[:400]}'
            else:
                if pp_path:
                    h_rc, h_out, h_err, h_to = run_managed_process(build_script_argv(pp_path, env=gate_env), cwd=tmp_wt, timeout=gate_timeout, capture=True, env=gate_env)
                    if h_to or h_rc != 0:
                        setup_err = f'post_prepare hook failed (exit {h_rc}): {(h_err or h_out).strip()[:400]}'
                if setup_err is None:
                    pre_dirty = [l for l in run_git(tmp_wt, 'status', '--porcelain', env=gate_env).stdout.splitlines() if l.strip()]
                    if pre_dirty or run_git(tmp_wt, 'rev-parse', 'HEAD', env=gate_env).stdout.strip() != cand_sha:
                        sample = f': {", ".join(l.strip() for l in pre_dirty[:3])[:400]}' if pre_dirty else ''
                        setup_err = f'isolated gate worktree not clean at {cand_sha[:12]} before run (dirty={len(pre_dirty)}{sample})'
                    else:
                        clean_before = True
                        argv = build_script_argv(gs_path, env=gate_env) if gs_path else build_command_argv(gate_cmd, env=gate_env)
                        lock_ctx = (
                            file_lock(os.path.join(sdir, f'.lock.{heavy_lock_name}'), timeout=max(gate_timeout, 1800))
                            if heavy_lock_name else contextlib.nullcontext()
                        )
                        with lock_ctx:
                            rc, out, err, timed_out = run_managed_process(argv, cwd=tmp_wt, timeout=gate_timeout, capture=True, env=gate_env)
                        output = out + '\n' + err
                        key = os.path.splitext(os.path.basename(result_path))[0]
                        path = os.path.join(sdir, 'logs', f'gate-{key}.log')
                        try:
                            write_bytes(path, output.encode('utf-8'))
                        except OSError as e:
                            log_err = f'cannot write gate log {path}: {e}'
                        else:
                            log_path = path

                        post_tracked = [l for l in run_git(tmp_wt, 'status', '--porcelain', '--untracked-files=no', env=gate_env).stdout.splitlines() if l.strip()]
                        tracked_clean_after = (len(post_tracked) == 0 and run_git(tmp_wt, 'rev-parse', 'HEAD', env=gate_env).stdout.strip() == cand_sha)
                        if gate_regex:
                            regex_matched = bool(re.search(gate_regex, output, re.M))
        except SystemExit as e:
            setup_err = setup_err or f'gate setup aborted (exit {e.code})'
        except OSError as e:
            setup_err = setup_err or f'gate process launch failed: {e}'
        finally:
            if created_stat is not None:
                try:
                    safe_cleanup_temp_worktree(wt_root, tmp_wt, lambda: run_git(primary, 'worktree', 'prune', env=gate_env), expected_stat=created_stat)
                except (Exception, SystemExit) as e:
                    cleanup_err = str(e)

        duration_s = round(time.monotonic() - t0, 2)
        test_count, test_count_error = gate_test_count(checks, output) if output is not None else (None, None)
        record = {
            'schema_version': 1, 'candidate_sha': cand_sha, 'base_sha': base_sha,
            'tree_sha': tree_sha, 'config_sha': cfg_sha, 'cmd_sha': cmd_sha,
            'governance_ref': gov_ref, 'ticket_shas': ticket_shas,
            'exit_code': rc, 'timed_out': timed_out, 'regex_matched': regex_matched,
            'test_count': test_count,
            'clean_before': clean_before, 'tracked_clean_after': tracked_clean_after,
            'setup_error': setup_err or log_err,
            'cleanup_error': cleanup_err, 'duration_s': duration_s,
            'recorded_at': now(), 'output_tail': (output or '').strip().splitlines()[-20:],
        }
        if test_count_error is not None:
            record['test_count_error'] = test_count_error
        write_json(result_path, record)

    passed = (
        setup_err is None and rc == 0 and not timed_out and regex_matched
        and clean_before and tracked_clean_after and cleanup_err is None and test_count != 0 and test_count_error is None
        and log_err is None
    )
    reasons = []
    if not passed:
        if setup_err:
            reasons.append(setup_err)
        if timed_out:
            reasons.append('timed_out')
        if setup_err is None and rc != 0:
            reasons.append(f'exit_code={rc}')
        if setup_err is None and not regex_matched:
            reasons.append(f'gate_success_regex {gate_regex!r} not matched')
        if setup_err is None and not tracked_clean_after:
            reasons.append('worktree tracked files modified during gate')
        if cleanup_err:
            reasons.append(f'cleanup_error={cleanup_err}')
        if test_count == 0:
            reasons.append('no tests ran')
        if test_count_error is not None:
            reasons.append(test_count_error)
        if log_err:
            reasons.append(log_err)
    return {
        'passed': passed,
        'reasons': reasons,
        'record': record,
        'result_path': result_path,
        'log_path': log_path,
        'cand_sha': cand_sha,
        'base_sha': base_sha,
        'ticket_shas': ticket_shas,
        'duration_s': duration_s,
    }


def run_gate(args):
    res = execute_gate(args.repo, args.primary, args.candidate, args.base, ticket=args.ticket, tickets=args.tickets)
    if not res['passed']:
        if res['log_path']:
            print(f"log: {res['log_path']}", file=sys.stderr)
        fail(f"gate FAILED for {res['cand_sha'][:12]} ({'; '.join(res['reasons'])}); recorded at {res['result_path']}")

    print(
        f"[gate] PASS candidate={res['cand_sha'][:12]} base={res['base_sha'][:12]} "
        f"tickets={len(res['ticket_shas'])} duration={res['duration_s']}s result={res['result_path']}"
    )
    return 0
