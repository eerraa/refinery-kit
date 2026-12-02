#!/usr/bin/env python3
"""Refinery worktree pool, isolated gate runner, and atomic promotion CLI.

  slots.py [--repo PATH] [--primary PATH] init [--recover-anchor]
  slots.py [--repo PATH] [--primary PATH] prepare SLOT --base REF --ticket ID [--branch NAME]
           [--reserve] [--discard-dirty] [--force-reset-unpromoted]
  slots.py [--repo PATH] [--primary PATH] release SLOT --reason TEXT
  slots.py [--repo PATH] [--primary PATH] receipt SLOT --task-id ID --worker-sha SHA
  slots.py [--repo PATH] [--primary PATH] gate --candidate REF --base REF (--ticket ID | --tickets MAP)
  slots.py [--repo PATH] [--primary PATH] promote --candidate REF --expected-head REF
           (--ticket ID | --tickets MAP) [--target BRANCH] [--wave-ticket ID]
           [--allow-governance-change] [--dry-run]
"""
import argparse
import json
import os
import re
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _fs import fail, file_lock, now, write_json  # noqa: E402
from _gate import run_gate  # noqa: E402
from _git import (  # noqa: E402
    MIN_GIT_VERSION,
    any_glob_match,
    find_checked_out_worktree_for_branch,
    git_diff_names_no_renames,
    list_worktrees,
    parse_git_version,
    resolve_repo_context,
    run_git,
)
from _proc import build_script_argv, run_managed_process  # noqa: E402
from _promote import record_promotion_state_unlocked, run_promote  # noqa: E402, F401
from _review import is_full_sha, role_kind, sha_eq  # noqa: E402
from _state import append_event_unlocked, find_lease, init_queue_unlocked, iter_ledger_unlocked, load_queue_unlocked, locked  # noqa: E402
from _trust import (  # noqa: E402
    HOST_META_FILENAME,
    JOURNAL_FILENAME,
    configured_slots,
    load_trusted_governance,
    load_trusted_hooks,
    resolve_worktrees_dir,
    state_dir_of,
    validate_protected_branches,
    verify_anchor_recovery,
    verify_private_trust_anchor,
    write_host_anchor,
)


_RELEASE_KEYS = ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch')


def _promoted_shas_from_ledger(sdir):
    path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
    if not os.path.isfile(path):
        return ()
    rows = []
    try:
        with locked(sdir):
            with open(path, encoding='utf-8') as f:
                for line in f:
                    s = line.strip()
                    if not s:
                        continue
                    obj = json.loads(s)
                    if not isinstance(obj, dict):
                        return ()
                    rows.append(obj)
    except (OSError, UnicodeError, ValueError, SystemExit):
        return ()
    shas = []
    for r in reversed(rows):
        if r.get('event') != 'PROMOTE':
            continue
        cand = r.get('candidate_sha')
        if not is_full_sha(cand):
            continue
        if 'expected_head' in r and not is_full_sha(r['expected_head']):
            continue
        if 'target_branch' in r and (not isinstance(r['target_branch'], str) or not r['target_branch'].strip()):
            continue
        if 'family_independent' in r and not isinstance(r['family_independent'], bool):
            continue
        if 'tickets' in r:
            tickets = r['tickets']
            if not isinstance(tickets, dict) or not all(isinstance(k, str) and is_full_sha(v) for k, v in tickets.items()):
                continue
            ticket_vals = [v.strip().lower() for v in tickets.values()]
        else:
            ticket_vals = []
        shas.append(cand.strip().lower())
        shas.extend(ticket_vals)
    return tuple(dict.fromkeys(shas))


def _commit_kept_by_promoted(primary, sha, promoted_shas):
    sha_low = sha.strip().lower()
    if sha_low in promoted_shas:
        return True
    return any(
        run_git(primary, 'merge-base', '--is-ancestor', sha_low, psha, check=False).returncode == 0
        for psha in promoted_shas
    )


def _run_trusted_hook(hook_path, slot_path, env=None):
    if not hook_path:
        return
    argv = build_script_argv(hook_path, env=env)
    rc, out, err, timed_out = run_managed_process(argv, cwd=slot_path, timeout=300, capture=True, env=env)
    if timed_out or rc != 0:
        fail(f'post_prepare hook failed (exit {rc}) in {slot_path}: {(err or out).strip()[:400]}')


def _validate_slot_branch(slot, branch, cfg):
    br = str(branch or '').strip()
    if (
        not br or br.startswith('-') or '..' in br or '//' in br
        or br.endswith('/') or br.endswith('.lock')
        or not re.match(r'^[A-Za-z0-9._/-]+$', br)
    ):
        fail(f'invalid slot branch name: {branch!r}')
    protected = {
        str(cfg.get('default_branch') or 'main').lower(),
        str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main').lower(),
        *(b.lower() for b in validate_protected_branches(cfg)),
    }
    if br.lower() in protected:
        fail(f'refused: slot branch {br!r} cannot target default/integration/protected branch')
    allowed = (br == f'slot/{slot}') or br.startswith('ticket/') or br.startswith('probe/')
    if not allowed or br in ('ticket/', 'probe/'):
        fail(f'refused: slot branch {br!r} must be slot/{slot}, ticket/<id>, or probe/<id>')
    return br


def cmd_init(args):
    ver, ver_str = parse_git_version(args.repo)
    if ver is None or ver < MIN_GIT_VERSION:
        fail(f'Git >= 2.38 required (found: {ver_str})')
    ctx = resolve_repo_context(args.repo, args.primary)
    primary = ctx['primary']
    cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)
    sdir = state_dir_of(primary)
    os.makedirs(sdir, exist_ok=True)
    wt_root = resolve_worktrees_dir(primary, cfg)
    os.makedirs(wt_root, exist_ok=True)

    integ_branch = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
    p_integ = run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{integ_branch}', check=False)
    if p_integ.returncode != 0:
        integ_head = run_git(primary, 'rev-parse', '--verify', 'HEAD^{commit}').stdout.strip()
        run_git(primary, 'branch', integ_branch, integ_head)
    else:
        integ_head = p_integ.stdout.strip()

    pp_path, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
    slot_names = configured_slots(cfg)

    with locked(sdir):
        q_path = os.path.join(sdir, 'QUEUE.json')
        h_path = os.path.join(sdir, HOST_META_FILENAME)
        q_existed = os.path.exists(q_path)
        if gov_ref == 'private-primary':
            if os.path.isfile(h_path):
                verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)
            elif q_existed:
                verify_anchor_recovery(sdir, cfg_sha, pp_sha, gs_sha, args.recover_anchor)

        init_queue_unlocked(sdir, allow_existing=True)
        q_path, q, seen = load_queue_unlocked(sdir)
        q['integration_head'] = integ_head
        existing_wt = {os.path.realpath(e['path']): e for e in list_worktrees(primary) if not e.get('bare')}
        created, pinned_existing = [], []
        for sname in slot_names:
            spath = os.path.realpath(os.path.join(wt_root, sname))
            branch_name = f'slot/{sname}'
            if spath not in existing_wt:
                if os.path.exists(spath) and os.listdir(spath):
                    fail(f'slot directory {spath} exists and is not a registered Git worktree')
                p_br = run_git(primary, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch_name}', check=False)
                if p_br.returncode == 0:
                    run_git(primary, 'worktree', 'add', spath, branch_name)
                else:
                    run_git(primary, 'worktree', 'add', '-b', branch_name, spath, integ_head)
                _run_trusted_hook(pp_path, spath)
                created.append(sname)
            _, lease, _ = find_lease(q, sname)
            cur_br = run_git(spath, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
            cur_dirty = len([l for l in run_git(spath, 'status', '--porcelain').stdout.splitlines() if l.strip()])
            is_repurposed = (spath in existing_wt) and (cur_br != branch_name or cur_dirty > 0)
            if lease is None:
                if is_repurposed:
                    q['slots'][sname] = {
                        'status': 'PINNED', 'ticket_id': None, 'pinned_at': now(),
                        'reason': f'pre-existing checkout ({cur_br}, dirty={cur_dirty}); release with slots.py release {sname} --reason ...',
                    }
                    pinned_existing.append(sname)
                else:
                    q['slots'][sname] = {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'}
        write_json(q_path, q, backup=True, expect=seen)
        if gov_ref == 'private-primary':
            write_host_anchor(sdir, cfg_sha, pp_sha, gs_sha)

    pin_note = f" pinned_preexisting={','.join(pinned_existing)}" if pinned_existing else ''
    print(f"[init] OK primary={primary} state={sdir} integration={integ_branch}@{integ_head[:12]} slots={','.join(slot_names)} created={','.join(created) or 'none'}{pin_note}")
    return 0


def cmd_prepare(args):
    ctx = resolve_repo_context(args.repo, args.primary)
    primary = ctx['primary']
    cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)
    sdir = state_dir_of(primary)
    if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
        fail(f'pending promotion journal found in {sdir}; run check.py --reconcile first')
    slot_names = configured_slots(cfg)
    slot = args.slot
    if slot not in slot_names:
        fail(f'slot {slot!r} is not in configured slots {slot_names}')
    if args.reserve and not args.ticket:
        fail('--reserve requires --ticket <ID>')

    pp_path, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
    verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)

    wt_root = resolve_worktrees_dir(primary, cfg)
    spath = os.path.realpath(os.path.join(wt_root, slot))
    if not os.path.isdir(spath):
        fail(f'slot worktree {spath} does not exist; run slots.py init first')
    target_sha = run_git(primary, 'rev-parse', '--verify', f'{args.base}^{{commit}}').stdout.strip()
    target_branch = _validate_slot_branch(slot, args.branch or f'slot/{slot}', cfg)
    integ_br = str(cfg.get('integration_branch') or cfg.get('default_branch') or 'main')
    integ_head = run_git(primary, 'rev-parse', '--verify', f'refs/heads/{integ_br}^{{commit}}').stdout.strip()

    holder = find_checked_out_worktree_for_branch(primary, target_branch)
    if holder and holder != spath:
        fail(f'refused prepare: branch {target_branch!r} is checked out in another worktree ({holder})')

    rid = uuid.uuid4().hex
    with locked(sdir):
        q_path, q, seen = load_queue_unlocked(sdir)
        _, lease, exact = find_lease(q, slot)
        if lease is not None and not exact:
            fail(f'case-colliding slot {slot!r}')
        if lease is None:
            lease = q['slots'].setdefault(slot, {'status': 'IDLE'})
        if lease.get('status') != 'IDLE':
            fail(f"refused prepare: slot {slot!r} lease is {lease.get('status')!r} (ticket={lease.get('ticket_id')!r}); release with slots.py release {slot} --reason ...")
        lease.update({
            'status': 'IN_PROGRESS', 'ticket_id': args.ticket or '__PREPARE__',
            'dispatch_state': 'PREPARING', 'reservation_id': rid,
            'reason': f'preparing {target_branch}@{target_sha[:12]}',
        })
        for k in ('base_sha', 'branch'):
            lease.pop(k, None)
        write_json(q_path, q, backup=True, expect=seen)

    try:
        cur_head = run_git(spath, 'rev-parse', '--verify', 'HEAD^{commit}').stdout.strip()
        if not args.force_reset_unpromoted:
            p_old = run_git(spath, 'rev-parse', '--verify', '--quiet', f'refs/heads/{target_branch}', check=False)
            seen_shas = list(dict.fromkeys(s for s in (cur_head, p_old.stdout.strip() if p_old.returncode == 0 else '') if s))
            promoted_shas = None
            for sha in seen_shas:
                kept = (
                    run_git(primary, 'merge-base', '--is-ancestor', sha, integ_head, check=False).returncode == 0
                    or run_git(primary, 'merge-base', '--is-ancestor', sha, target_sha, check=False).returncode == 0
                )
                if not kept:
                    brs = run_git(primary, 'branch', '--contains', sha, '--format=%(refname:short)').stdout.splitlines()
                    kept = any(b.strip() and b.strip() != target_branch and not b.strip().startswith('(') for b in brs)
                if not kept:
                    if promoted_shas is None:
                        promoted_shas = _promoted_shas_from_ledger(sdir)
                    kept = _commit_kept_by_promoted(primary, sha, promoted_shas)
                if not kept:
                    raise RuntimeError(
                        f'refusing prepare: resetting {slot!r} onto {target_branch!r} would strand unpromoted commit {sha[:12]}; '
                        f'keep on a branch or pass --force-reset-unpromoted'
                    )

        dirty = [l for l in run_git(spath, 'status', '--porcelain').stdout.splitlines() if l.strip()]
        if dirty:
            if not args.discard_dirty:
                raise RuntimeError(f'slot {slot!r} has {len(dirty)} uncommitted entries; inspect or pass --discard-dirty')
            run_git(spath, 'reset', '--hard')
            run_git(spath, 'clean', '-fd')

        run_git(spath, 'checkout', '-B', target_branch, target_sha)
        _run_trusted_hook(pp_path, spath)

        if run_git(spath, 'rev-parse', 'HEAD').stdout.strip() != target_sha:
            raise RuntimeError(f'post-reset HEAD mismatch in {slot}')
        post_dirty = [l for l in run_git(spath, 'status', '--porcelain').stdout.splitlines() if l.strip()]
        if post_dirty:
            raise RuntimeError(f'post-reset worktree {slot} is dirty ({len(post_dirty)} entries)')
    except BaseException as exc:
        with locked(sdir):
            q_path, q, seen = load_queue_unlocked(sdir)
            _, lease, _ = find_lease(q, slot)
            if lease is not None and lease.get('reservation_id') == rid:
                lease.update({'status': 'IDLE', 'reason': f'prepare failed: {str(exc)[:120]}'})
                for k in ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch'):
                    lease.pop(k, None)
                write_json(q_path, q, backup=True, expect=seen)
        if isinstance(exc, SystemExit):
            raise
        fail(str(exc))

    with locked(sdir):
        q_path, q, seen = load_queue_unlocked(sdir)
        _, lease, _ = find_lease(q, slot)
        if lease is None or lease.get('reservation_id') != rid:
            fail(f'prepare aborted: slot {slot!r} reservation_id changed concurrently')
        if args.reserve:
            lease.update({
                'status': 'IN_PROGRESS', 'ticket_id': args.ticket,
                'dispatch_state': 'PREPARED', 'base_sha': target_sha, 'branch': target_branch,
                'reason': f'prepared {target_branch}@{target_sha[:12]}',
            })
        else:
            lease.update({'status': 'IDLE', 'reason': f'prepared {target_branch}@{target_sha[:12]}'})
            for k in ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'base_sha', 'branch'):
                lease.pop(k, None)
        write_json(q_path, q, backup=True, expect=seen)

    mode = f'RESERVED(PREPARED) ticket={args.ticket}' if args.reserve else 'IDLE'
    print(f'[prepare] OK slot={slot} branch={target_branch} head={target_sha[:12]} state={mode}')
    return 0


def cmd_release(args):
    reason = str(args.reason or '').strip()
    if not reason:
        fail('--reason must be non-empty text')
    ctx = resolve_repo_context(args.repo, args.primary)
    primary = ctx['primary']
    cfg, _, _ = load_trusted_governance(primary, allow_uncommitted_team=False)
    sdir = state_dir_of(primary)
    slot_names = configured_slots(cfg)
    slot = args.slot
    if slot not in slot_names:
        fail(f'slot {slot!r} is not in configured slots {slot_names}')

    with locked(sdir):
        q_path, q, seen = load_queue_unlocked(sdir)
        _, lease, exact = find_lease(q, slot)
        if lease is not None and not exact:
            fail(f'case-colliding slot {slot!r}')
        if lease is None or not isinstance(lease, dict):
            fail(f'no lease record for slot {slot!r}; run slots.py init first')
        st = lease.get('status')
        if st == 'IDLE':
            print(f'[release] slot={slot} already IDLE (unchanged)')
            return 0
        if st not in ('PINNED', 'IN_PROGRESS'):
            fail(f'refused release: slot {slot!r} has unexpected lease status {st!r}')
        lease.update({'status': 'IDLE', 'reason': reason})
        for k in _RELEASE_KEYS:
            lease.pop(k, None)
        write_json(q_path, q, backup=True, expect=seen)
    print(f'[release] OK slot={slot} {st} -> IDLE reason={reason}')
    return 0


def cmd_receipt(args, record=None, tracked_only=False):
    # flow.py: `record` replaces the RECEIPT append inside the same lock hold; `tracked_only` ignores untracked slot files.
    primary = resolve_repo_context(args.repo, args.primary)['primary']
    cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)
    sdir = state_dir_of(primary)
    if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
        fail(f'pending promotion journal found in {sdir}; run check.py --reconcile first')
    slot, slot_names = args.slot, configured_slots(cfg)
    if slot not in slot_names:
        fail(f'slot {slot!r} is not in configured slots {slot_names}')
    _, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
    verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)
    spath = os.path.realpath(os.path.join(resolve_worktrees_dir(primary, cfg), slot))
    if not os.path.isdir(spath):
        fail(f'slot worktree {spath} does not exist; run slots.py init first')

    failed = False
    def chk(name, ok, detail=''):
        nonlocal failed
        print(f'ok {name}' if ok else f'FAIL {name}: {detail}')
        failed = failed or not ok
        return ok
    def refuse():
        print('Refused; receipts this command does not accept (BLOCKED/FAILED, evidence, reviews, or after inspecting a failure) still use cp.py event RECEIPT.')
        return 1

    with locked(sdir):
        _, q, _ = load_queue_unlocked(sdir)
        rows = iter_ledger_unlocked(sdir)
        _, lease, exact = find_lease(q, slot)
        d = lease if isinstance(lease, dict) else {}
        st, tid, base_sha, branch = d.get('status'), d.get('ticket_id'), d.get('base_sha'), d.get('branch')
        l_ok = bool(isinstance(lease, dict) and exact and st in ('IN_PROGRESS', 'PINNED') and args.task_id and d.get('task_id') == args.task_id and isinstance(tid, str) and tid.strip() and is_full_sha(base_sha) and isinstance(branch, str) and branch.strip())
        if not chk('lease', l_ok, f'status={st!r} task_id={d.get("task_id")!r} ticket={tid!r} base_sha={base_sha!r} branch={branch!r}'):
            return refuse()
        disp = next((r for r in reversed(rows) if r.get('event') == 'DISPATCH' and r.get('task_id') == args.task_id), None)
        d_ok = bool(disp and disp.get('slot') == slot and disp.get('ticket') == tid and isinstance(disp.get('role'), str) and role_kind(disp.get('role')) == 'writer' and not disp.get('read_only'))
        if not chk('dispatch', d_ok, 'no matching DISPATCH' if disp is None else f'slot={disp.get("slot")!r} ticket={disp.get("ticket")!r} role={disp.get("role")!r} read_only={disp.get("read_only")!r}'):
            return refuse()
        head_sha = p.stdout.strip() if (p := run_git(spath, 'rev-parse', '--verify', 'HEAD^{commit}', check=False)).returncode == 0 else ''
        wsha = args.worker_sha.strip().lower()
        head_ok = chk('head', is_full_sha(args.worker_sha) and sha_eq(args.worker_sha, head_sha), f'worker_sha={args.worker_sha!r} slot HEAD={head_sha or "none"}')
        cur_ref = p.stdout.strip() if (p := run_git(spath, 'symbolic-ref', '--quiet', 'HEAD', check=False)).returncode == 0 else ''
        chk('branch', cur_ref == f'refs/heads/{branch}', f'detached HEAD (expected {branch!r})' if not cur_ref else f'on {cur_ref.removeprefix("refs/heads/")!r}, expected {branch!r}')
        for label, path in (('slot clean', spath), ('primary clean', primary)):
            only = ('--untracked-files=no',) if tracked_only and path == spath else ()
            dirty = [l for l in run_git(path, 'status', '--porcelain', *only).stdout.splitlines() if l.strip()]
            chk(label, not dirty, f'{len(dirty)} dirty entries')
        changed = []
        if head_ok:
            base_norm = base_sha.strip().lower()
            has_base = run_git(primary, 'rev-parse', '--verify', '--quiet', f'{base_norm}^{{commit}}', check=False).returncode == 0
            anc_ok = has_base and base_norm != wsha and run_git(primary, 'merge-base', '--is-ancestor', base_norm, wsha, check=False).returncode == 0
            chk('base', anc_ok, f'base {base_norm[:12]} missing' if not has_base else (f'no new commit (HEAD == {base_norm[:12]})' if base_norm == wsha else f'base {base_norm[:12]} is not an ancestor of {wsha[:12]}'))
            changed = git_diff_names_no_renames(primary, base_norm, wsha) if has_base else []
            hits = [] if not has_base or slot == str(cfg.get('staging_slot') or 'staging') else any_glob_match(changed, cfg.get('generated_globs'))
            chk('generated', has_base and not hits, f'base {base_norm[:12]} missing' if not has_base else f'matches generated_globs: {", ".join(hits[:5])}')
        if failed:
            return refuse()
        if record is not None:
            return record(rows, tid, base_norm, wsha)
        append_event_unlocked(sdir, 'RECEIPT', [('ticket', tid), ('task_id', args.task_id), ('status', 'READY'), ('worker_sha', wsha), ('base_sha', base_norm)])

    commits = int(run_git(primary, 'rev-list', '--count', f'{base_norm}..{wsha}').stdout.strip())
    print(f'[receipt] OK slot={slot} ticket={tid} {base_norm[:12]}..{wsha[:12]} commits={commits} files={len(changed)}')
    for p in changed[:30]:
        print(f'  {p}')
    if len(changed) > 30:
        print(f'  ... ({len(changed) - 30} more)')
    return 0


def cmd_lock(args):
    ctx = resolve_repo_context(args.repo, args.primary)
    primary = ctx['primary']
    sdir = state_dir_of(primary)
    if not re.match(r'^[A-Za-z0-9_.-]+$', args.name):
        fail(f'invalid lock name {args.name!r}')
    cmd = list(args.command or [])
    if cmd and cmd[0] == '--':
        cmd = cmd[1:]
    if not cmd:
        fail('lock requires a command after --')
    lock_path = os.path.join(sdir, f'.lock.{args.name}')
    with file_lock(lock_path, timeout=float(args.timeout)):
        rc, _, _, timed_out = run_managed_process(cmd, cwd=primary, timeout=args.cmd_timeout, capture=False)
        return 124 if timed_out else rc


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='slots.py', description='Refinery worktree pool, isolated gate, and promotion engine.')
    p.add_argument('--repo', default='.')
    p.add_argument('--primary', default=None)
    sub = p.add_subparsers(dest='cmd', required=True)

    p_init = sub.add_parser('init')
    p_init.add_argument('--recover-anchor', action='store_true')
    p_init.set_defaults(func=cmd_init)

    p_prep = sub.add_parser('prepare')
    p_prep.add_argument('slot')
    p_prep.add_argument('--base', required=True)
    p_prep.add_argument('--ticket', default=None)
    p_prep.add_argument('--branch', default=None)
    p_prep.add_argument('--reserve', action='store_true')
    p_prep.add_argument('--discard-dirty', action='store_true')
    p_prep.add_argument('--force-reset-unpromoted', action='store_true')
    p_prep.set_defaults(func=cmd_prepare)

    p_rel = sub.add_parser('release')
    p_rel.add_argument('slot')
    p_rel.add_argument('--reason', required=True)
    p_rel.set_defaults(func=cmd_release)

    p_rcpt = sub.add_parser('receipt')
    p_rcpt.add_argument('slot')
    p_rcpt.add_argument('--task-id', required=True)
    p_rcpt.add_argument('--worker-sha', required=True)
    p_rcpt.set_defaults(func=cmd_receipt)

    p_gate = sub.add_parser('gate')
    p_gate.add_argument('--candidate', required=True)
    p_gate.add_argument('--base', required=True)
    p_gate.add_argument('--ticket', default=None)
    p_gate.add_argument('--tickets', default=None)
    p_gate.set_defaults(func=run_gate)

    p_prom = sub.add_parser('promote')
    p_prom.add_argument('--candidate', required=True)
    p_prom.add_argument('--expected-head', required=True)
    p_prom.add_argument('--ticket', default=None)
    p_prom.add_argument('--tickets', default=None)
    p_prom.add_argument('--target', default=None)
    p_prom.add_argument('--wave-ticket', default=None)
    p_prom.add_argument('--allow-governance-change', action='store_true')
    p_prom.add_argument('--dry-run', action='store_true')
    p_prom.set_defaults(func=run_promote)

    p_lock = sub.add_parser('lock')
    p_lock.add_argument('--name', required=True)
    p_lock.add_argument('--timeout', type=float, default=60.0)
    p_lock.add_argument('--cmd-timeout', type=float, default=None)
    p_lock.add_argument('command', nargs=argparse.REMAINDER)
    p_lock.set_defaults(func=cmd_lock)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
