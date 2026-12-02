#!/usr/bin/env python3
"""Isolated detached gate execution and control-plane tamper verification for Refinery."""
import contextlib
import json
import os
import re
import time
import uuid

from _fs import (
    fail,
    file_lock,
    is_reparse_or_link,
    now,
    safe_cleanup_temp_worktree,
    sha256_bytes,
    sha256_file,
    write_json,
)
from _git import resolve_repo_context, run_git, run_git_bytes
from _proc import build_command_argv, build_script_argv, run_managed_process, sanitize_gate_env
from _state import load_queue_unlocked, locked, validate_queue_obj
from _trust import (
    HOST_META_FILENAME,
    JOURNAL_FILENAME,
    compute_gate_cmd_sha,
    load_trusted_governance,
    load_trusted_hooks,
    resolve_worktrees_dir,
    state_dir_of,
    validate_protected_branches,
    verify_private_trust_anchor,
)

SENSITIVE_LEDGER_EVENTS = frozenset(('REVIEW', 'USER_DECISION', 'RUN_START', 'PROMOTE'))


def gate_lock(state_dir, timeout=60.0):
    return file_lock(os.path.join(state_dir, '.gate.lock'), timeout=timeout)


def gate_receipt_key(tree_sha, config_sha, cmd_sha):
    payload = json.dumps({
        'tree_sha': tree_sha,
        'config_sha': config_sha,
        'cmd_sha': cmd_sha,
    }, sort_keys=True).encode('utf-8')
    return sha256_bytes(payload)


def gate_receipt_path(state_dir, tree_sha, config_sha, cmd_sha):
    return os.path.join(state_dir, 'gates', f'{gate_receipt_key(tree_sha, config_sha, cmd_sha)}.json')


def check_gate_receipt(state_dir, tree_sha, config_sha, cmd_sha):
    """Return (gate_path, None) if a passing Lead-owned gate receipt matches (tree_sha, config_sha, cmd_sha), else (gate_path, err)."""
    gate_path = gate_receipt_path(state_dir, tree_sha, config_sha, cmd_sha)
    if not os.path.isfile(gate_path):
        return gate_path, f'missing Lead-owned gate result {gate_path}; run slots.py gate first'
    try:
        with open(gate_path, encoding='utf-8') as f:
            gate = json.load(f)
    except (OSError, ValueError):
        return gate_path, f'unreadable gate result {gate_path}'
    if not isinstance(gate, dict):
        return gate_path, f'invalid gate result {gate_path}'
    if (
        type(gate.get('schema_version')) is not int
        or gate.get('schema_version') != 1
        or gate.get('tree_sha') != tree_sha
        or gate.get('config_sha') != config_sha
        or gate.get('cmd_sha') != cmd_sha
        or type(gate.get('exit_code')) is not int
        or gate.get('exit_code') != 0
        or gate.get('timed_out') is not False
        or gate.get('state_tampered') is not False
        or gate.get('setup_error') is not None
        or gate.get('regex_matched') is not True
        or gate.get('clean_before') is not True
        or gate.get('tracked_clean_after') is not True
        or gate.get('cleanup_error') is not None
    ):
        return gate_path, f'gate result {gate_path} does not match tree/config/cmd or did not pass cleanly'
    return gate_path, None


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


def _hash_dir_tree(root_dir):
    entries = {}
    if not os.path.isdir(root_dir):
        return entries
    for rdir, dirs, files in os.walk(root_dir, followlinks=False):
        dirs.sort()
        for fn in sorted(files):
            fp = os.path.join(rdir, fn)
            rel = os.path.relpath(fp, root_dir).replace('\\', '/')
            entries[rel] = 'LINK' if is_reparse_or_link(fp) else sha256_file(fp)
    return entries


def _snapshot_integrity(primary, common_dir, state_dir, target_branches):
    snap = {}
    for br in sorted(set(target_branches)):
        p = run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{br}', check=False)
        snap[f'ref:{br}'] = p.stdout.strip() if p.returncode == 0 else None
    snap['refs/replace'] = sha256_bytes(run_git_bytes(primary, 'for-each-ref', 'refs/replace').stdout)

    git_cfg = os.path.join(common_dir, 'config')
    snap['git/config'] = sha256_file(git_cfg) if os.path.isfile(git_cfg) else None
    snap['git/hooks'] = _hash_dir_tree(os.path.join(common_dir, 'hooks'))

    for fn in (HOST_META_FILENAME, JOURNAL_FILENAME):
        fp = os.path.join(state_dir, fn)
        snap[f'state/{fn}'] = sha256_file(fp) if os.path.isfile(fp) else None

    q_path = os.path.join(state_dir, 'QUEUE.json')
    if os.path.isfile(q_path):
        try:
            with open(q_path, encoding='utf-8') as f:
                q = json.load(f)
            validate_queue_obj(q, path=q_path)
            snap['queue/core'] = (q.get('control_plane'), q.get('schema_version'), q.get('integration_head'))
        except (ValueError, SystemExit):
            snap['queue/core'] = 'INVALID'
    else:
        snap['queue/core'] = None

    snap['dir:trusted-hooks'] = _hash_dir_tree(os.path.join(state_dir, 'trusted-hooks'))
    snap['dir:gates'] = _hash_dir_tree(os.path.join(state_dir, 'gates'))

    ledger_path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if os.path.isfile(ledger_path):
        with open(ledger_path, 'rb') as f:
            raw = f.read()
        snap['ledger/prefix'] = (len(raw), sha256_bytes(raw))
    else:
        snap['ledger/prefix'] = (0, sha256_bytes(b''))
    return snap


def _diff_integrity(pre, post, state_dir):
    changed = [k for k in pre if k != 'ledger/prefix' and pre[k] != post.get(k)]
    if pre.get('queue/core') == 'INVALID' or post.get('queue/core') == 'INVALID':
        if 'queue/core' not in changed:
            changed.append('queue/core(INVALID)')
    pre_len, pre_hash = pre['ledger/prefix']
    ledger_path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    raw = b''
    if os.path.isfile(ledger_path):
        with open(ledger_path, 'rb') as f:
            raw = f.read()
    if len(raw) < pre_len or sha256_bytes(raw[:pre_len]) != pre_hash:
        changed.append('MERGE_LEDGER.jsonl(prefix-mutated)')
    elif len(raw) > pre_len:
        for line in raw[pre_len:].decode('utf-8', errors='replace').splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                ev = json.loads(s).get('event')
            except ValueError:
                changed.append('MERGE_LEDGER.jsonl(corrupt-append)')
                break
            if ev in SENSITIVE_LEDGER_EVENTS:
                changed.append(f'MERGE_LEDGER.jsonl(appended-{ev})')
                break
    return changed


def execute_gate(repo, primary_arg, candidate, base, ticket=None, tickets=None):
    ctx = resolve_repo_context(repo, primary_arg)
    primary, common_dir = ctx['primary'], ctx['common_dir']
    sdir = state_dir_of(primary)

    # Hold .gate.lock BEFORE loading governance, checking journal, or verifying hooks (strict .gate.lock -> .cp.lock).
    with gate_lock(sdir, timeout=10800):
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
        verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)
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
            'clean_before': False, 'tracked_clean_after': False,
            'setup_error': 'gate in progress or aborted', 'state_tampered': False,
            'tampered_reasons': [], 'cleanup_error': None, 'duration_s': 0.0,
            'recorded_at': now(), 'output_tail': [],
        })

        base_sha = run_git(primary, 'rev-parse', '--verify', f'{base}^{{commit}}').stdout.strip()
        ticket_shas = parse_ticket_map(ticket, tickets, primary, cand_sha)

        gate_regex = checks.get('gate_success_regex')
        gate_timeout = int(checks.get('gate_timeout_seconds') or 900)
        heavy_lock_name = cfg.get('heavy_lock')

        default_br = str(cfg.get('default_branch') or 'main')
        integ_br = str(cfg.get('integration_branch') or default_br)
        watched = [integ_br, default_br, *validate_protected_branches(cfg)]

        wt_root = resolve_worktrees_dir(primary, cfg)
        tmp_wt = os.path.abspath(os.path.join(wt_root, f'.g-{uuid.uuid4().hex[:8]}'))

        extra_env = {
            'REFINERY_CANDIDATE_SHA': cand_sha, 'REFINERY_BASE_SHA': base_sha,
            'REFINERY_WORKTREE': tmp_wt, 'REFINERY_PRIMARY': primary,
        }
        if gs_path:
            extra_env['REFINERY_GATE_SCRIPT'] = gs_path
        gate_env = sanitize_gate_env(os.environ, extra_env)

        t0 = time.monotonic()
        rc, out, err, timed_out = 1, '', '', False
        clean_before = tracked_clean_after = False
        regex_matched = True
        setup_err = None
        cleanup_err = None
        created_stat = None

        with locked(sdir):
            pre_snap = _snapshot_integrity(primary, common_dir, sdir, watched)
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
                    h_rc, h_out, h_err, h_to = run_managed_process(build_script_argv(pp_path, env=gate_env), cwd=tmp_wt, timeout=300, capture=True, env=gate_env)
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

                        post_tracked = [l for l in run_git(tmp_wt, 'status', '--porcelain', '--untracked-files=no', env=gate_env).stdout.splitlines() if l.strip()]
                        tracked_clean_after = (len(post_tracked) == 0 and run_git(tmp_wt, 'rev-parse', 'HEAD', env=gate_env).stdout.strip() == cand_sha)
                        if gate_regex:
                            regex_matched = bool(re.search(gate_regex, out + '\n' + err, re.M))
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
        try:
            with locked(sdir):
                post_snap = _snapshot_integrity(primary, common_dir, sdir, watched)
                tampered = _diff_integrity(pre_snap, post_snap, sdir)
        except (Exception, SystemExit) as e:
            tampered = [f'post_snapshot_failed({e})']
        state_tampered = bool(tampered)
        record = {
            'schema_version': 1, 'candidate_sha': cand_sha, 'base_sha': base_sha,
            'tree_sha': tree_sha, 'config_sha': cfg_sha, 'cmd_sha': cmd_sha,
            'governance_ref': gov_ref, 'ticket_shas': ticket_shas,
            'exit_code': rc, 'timed_out': timed_out, 'regex_matched': regex_matched,
            'clean_before': clean_before, 'tracked_clean_after': tracked_clean_after,
            'setup_error': setup_err, 'state_tampered': state_tampered, 'tampered_reasons': tampered,
            'cleanup_error': cleanup_err, 'duration_s': duration_s,
            'recorded_at': now(), 'output_tail': (out + '\n' + err).strip().splitlines()[-20:],
        }
        write_json(result_path, record)

    passed = (
        setup_err is None and rc == 0 and not timed_out and regex_matched
        and clean_before and tracked_clean_after and not state_tampered and cleanup_err is None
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
        if state_tampered:
            reasons.append(f'mutated control-plane state ({", ".join(tampered)})')
        if cleanup_err:
            reasons.append(f'cleanup_error={cleanup_err}')
    return {
        'passed': passed,
        'reasons': reasons,
        'record': record,
        'result_path': result_path,
        'cand_sha': cand_sha,
        'base_sha': base_sha,
        'ticket_shas': ticket_shas,
        'duration_s': duration_s,
    }


def run_gate(args):
    res = execute_gate(args.repo, args.primary, args.candidate, args.base, ticket=args.ticket, tickets=args.tickets)
    if not res['passed']:
        fail(f"gate FAILED for {res['cand_sha'][:12]} ({'; '.join(res['reasons'])}); recorded at {res['result_path']}")

    print(
        f"[gate] PASS candidate={res['cand_sha'][:12]} base={res['base_sha'][:12]} "
        f"tickets={len(res['ticket_shas'])} duration={res['duration_s']}s result={res['result_path']}"
    )
    return 0
