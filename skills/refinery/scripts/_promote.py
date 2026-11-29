#!/usr/bin/env python3
"""Atomic compare-and-swap promotion, wave merge-tree verification, and state recording."""
import json
import os

from _fs import fail, now, write_json
from _gate import gate_lock, parse_ticket_map
from _git import (
    MIN_GIT_VERSION,
    any_glob_match,
    find_checked_out_worktree_for_branch,
    git_diff_names_no_renames,
    git_untracked_files,
    parse_git_version,
    require_exact_branch_ref,
    resolve_repo_context,
    run_git,
)
from _review import has_user_decision, resolve_review
from _state import (
    append_event_unlocked,
    find_ticket,
    iter_ledger_unlocked,
    load_queue_unlocked,
    locked,
)
from _trust import (
    JOURNAL_FILENAME,
    compute_gate_cmd_sha,
    load_trusted_governance,
    load_trusted_hooks,
    state_dir_of,
    validate_protected_branches,
    verify_private_trust_anchor,
)


def record_promotion_state_unlocked(state_dir, journal):
    """Idempotently record PROMOTE event & update QUEUE.json integration_head/ticket statuses."""
    cand_sha = journal['candidate_sha']
    expected = journal['expected_head']
    target_branch = journal['target_branch']
    is_integ = bool(journal.get('is_integration_branch'))
    ticket_shas = journal.get('ticket_shas') or {}

    q_path, q, seen = load_queue_unlocked(state_dir)
    if is_integ:
        q['integration_head'] = cand_sha
    for tid, tsha in ticket_shas.items():
        t = find_ticket(q, tid)
        if t is not None:
            t['status'] = 'PROMOTED'
            t['approved_sha'] = tsha
    write_json(q_path, q, backup=True, expect=seen)

    rows = iter_ledger_unlocked(state_dir)
    already = any(
        r.get('event') == 'PROMOTE'
        and r.get('candidate_sha') == cand_sha
        and r.get('target_branch') == target_branch
        for r in rows
    )
    if not already:
        fields = [
            ('candidate_sha', cand_sha),
            ('expected_head', expected),
            ('target_branch', target_branch),
            ('tickets', ticket_shas),
            ('family_independent', bool(journal.get('family_independent'))),
        ]
        append_event_unlocked(state_dir, 'PROMOTE', fields, _internal=True)


def _audit_wave_extra_commits(primary, cand_sha, expected_head, ticket_shas, rows, wave_ticket):
    rev_args = ['rev-list', cand_sha, f'^{expected_head}'] + [f'^{sha}' for sha in ticket_shas.values()]
    extras = [l.strip() for l in run_git(primary, *rev_args).stdout.splitlines() if l.strip()]
    unverified = []
    if len(ticket_shas) > 1 and not extras:
        unverified.append('linear-multi-ticket')
    for c in extras:
        parents = run_git(primary, 'rev-list', '--parents', '-n', '1', c).stdout.strip().split()[1:]
        if len(parents) == 2:
            mt = run_git(primary, 'merge-tree', '--write-tree', parents[0], parents[1], check=False)
            if mt.returncode == 0:
                mt_tree = mt.stdout.splitlines()[0].strip() if mt.stdout.splitlines() else ''
                if mt_tree and mt_tree == run_git(primary, 'rev-parse', f'{c}^{{tree}}').stdout.strip():
                    continue
        unverified.append(c[:12])
    if not unverified:
        return
    chain, err = resolve_review(rows, wave_ticket, cand_sha, require_full_independence=True)
    if err:
        fail(f"wave commit {cand_sha[:12]} has unverified wave commit(s) {','.join(unverified)} requiring APPROVED REVIEW for {wave_ticket!r}: {err}")
    if chain['lead_fast_path']:
        fail(f'wave commit {cand_sha[:12]} with extra edits requires a delegated reviewer (Lead fast-path refused)')


def run_promote(args):
    ver, ver_str = parse_git_version(args.repo)
    if ver is None or ver < MIN_GIT_VERSION:
        fail(f'Git >= 2.38 required (found: {ver_str})')
    ctx = resolve_repo_context(args.repo, args.primary)
    primary = ctx['primary']
    sdir = state_dir_of(primary)

    with gate_lock(sdir), locked(sdir):
        if os.path.exists(os.path.join(sdir, JOURNAL_FILENAME)):
            fail(f'pending promotion journal found in {sdir}; run check.py --reconcile first')
        load_queue_unlocked(sdir)
        cfg, cfg_sha, gov_ref = load_trusted_governance(primary, allow_uncommitted_team=False)

        default_br = str(cfg.get('default_branch') or 'main')
        integ_br = str(cfg.get('integration_branch') or default_br)
        protected_list = validate_protected_branches(cfg)
        protected_lower = {b.lower() for b in protected_list}
        allowed_targets = {integ_br, default_br, *protected_list}
        target_branch = args.target or integ_br
        if target_branch not in allowed_targets:
            if target_branch.lower() in {b.lower() for b in allowed_targets}:
                canon = next(b for b in sorted(allowed_targets) if b.lower() == target_branch.lower())
                fail(f'refused promote: target branch {target_branch!r} must match canonical spelling {canon!r}')
            fail(f'refused promote: target branch {target_branch!r} is outside allowed promotion targets ({", ".join(sorted(allowed_targets))})')
        target_ref = require_exact_branch_ref(primary, target_branch)

        cand_sha = run_git(primary, 'rev-parse', '--verify', f'{args.candidate}^{{commit}}').stdout.strip()
        expected_sha = run_git(primary, 'rev-parse', '--verify', f'{args.expected_head}^{{commit}}').stdout.strip()
        cand_tree = run_git(primary, 'rev-parse', '--verify', f'{cand_sha}^{{tree}}').stdout.strip()
        ticket_shas = parse_ticket_map(args.ticket, args.tickets, primary, cand_sha)

        _, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
        verify_private_trust_anchor(sdir, gov_ref, cfg_sha, pp_sha, gs_sha)
        expected_cmd_sha = compute_gate_cmd_sha(cfg, pp_sha, gs_sha)
        no_fp_globs = list(cfg.get('no_fast_path_globs') or []) + list(cfg.get('gate_definition_globs') or []) + ['.refinery/**']

        rows = iter_ledger_unlocked(sdir)

        if target_branch.lower() in protected_lower and not has_user_decision(rows, cand_sha, action='promote-protected'):
            fail(f'refused promote: target branch {target_branch!r} is protected; record USER_DECISION decision=APPROVE action=promote-protected candidate_sha={cand_sha}')

        actual_head = run_git(primary, 'rev-parse', '--verify', f'{target_ref}^{{commit}}').stdout.strip()
        if actual_head != expected_sha:
            fail(f'refused promote: {target_ref} moved ({actual_head[:12]} != expected {expected_sha[:12]})')
        if expected_sha not in run_git(primary, 'rev-list', '--first-parent', cand_sha).stdout.splitlines():
            fail(f'refused promote: expected head {expected_sha[:12]} is not in first-parent history of {cand_sha[:12]}')

        changed_all = git_diff_names_no_renames(primary, expected_sha, cand_sha)
        gov_changes = [p for p in changed_all if p.replace('\\', '/').lower().startswith('.refinery/')]
        if gov_changes:
            if not args.allow_governance_change:
                fail(f'refused promote: diff modifies governance file(s) ({", ".join(gov_changes)}); requires --allow-governance-change')
            if not has_user_decision(rows, cand_sha, action='governance-change'):
                fail(f'refused promote: --allow-governance-change requires USER_DECISION decision=APPROVE action=governance-change candidate_sha={cand_sha}')

        gate_path = os.path.join(sdir, 'gates', f'{cand_sha}.json')
        if not os.path.isfile(gate_path):
            fail(f'refused promote: missing Lead-owned gate result {gate_path}; run slots.py gate first')
        with open(gate_path, encoding='utf-8') as f:
            gate = json.load(f)
        if (
            gate.get('candidate_sha') != cand_sha or gate.get('base_sha') != expected_sha
            or gate.get('tree_sha') != cand_tree or gate.get('config_sha') != cfg_sha
            or gate.get('cmd_sha') != expected_cmd_sha or gate.get('exit_code') != 0
            or gate.get('timed_out') or gate.get('state_tampered')
            or gate.get('setup_error') is not None
            or not gate.get('regex_matched', True) or not gate.get('clean_before')
            or not gate.get('tracked_clean_after') or gate.get('cleanup_error') is not None
            or gate.get('ticket_shas') != ticket_shas
        ):
            fail(f'refused promote: gate result {gate_path} does not match candidate/base/tree/config/cmd/tickets or did not pass cleanly')

        all_indep = True
        for tid, tsha in ticket_shas.items():
            if run_git(primary, 'merge-base', '--is-ancestor', tsha, cand_sha, check=False).returncode != 0:
                fail(f'refused promote: ticket {tid} commit {tsha[:12]} is not an ancestor of {cand_sha[:12]}')
            chain, err = resolve_review(rows, tid, tsha, require_full_independence=True)
            if err:
                fail(f'refused promote: review validation failed for {tid}@{tsha[:12]}: {err}')
            if chain['lead_fast_path']:
                tdiff = git_diff_names_no_renames(primary, expected_sha, tsha)
                hit = any_glob_match(tdiff, no_fp_globs)
                if hit:
                    fail(f"refused promote: Lead fast-path forbidden for {tid} touching protected path(s): {', '.join(hit)}")
            all_indep = all_indep and bool(chain['family_independent'])

        if len(ticket_shas) > 1 or list(ticket_shas.values()) != [cand_sha]:
            _audit_wave_extra_commits(primary, cand_sha, expected_sha, ticket_shas, rows, args.wave_ticket or 'WAVE')

        target_wt = find_checked_out_worktree_for_branch(primary, target_branch)
        if target_wt:
            tracked_dirty = [l for l in run_git(target_wt, 'status', '--porcelain', '--untracked-files=no').stdout.splitlines() if l.strip()]
            if tracked_dirty:
                fail(f'refused promote: checked-out target worktree {target_wt} has {len(tracked_dirty)} uncommitted tracked entries')
            untracked = git_untracked_files(target_wt)
            if untracked:
                norm_chg = {p.replace('\\', '/').lower() if os.name == 'nt' else p.replace('\\', '/') for p in changed_all}
                collisions = [u for u in untracked if (u.replace('\\', '/').lower() if os.name == 'nt' else u.replace('\\', '/')) in norm_chg]
                if collisions:
                    fail(f'refused promote: checked-out target worktree {target_wt} has untracked file(s) colliding with candidate: {", ".join(collisions[:5])}')

        if args.dry_run:
            print(f'[promote:dry-run] PASS target={target_branch} {expected_sha[:12]} -> {cand_sha[:12]} tickets={len(ticket_shas)} family_independent={all_indep}')
            return 0

        jpath = os.path.join(sdir, JOURNAL_FILENAME)
        journal = {
            'phase': 'PRE_CAS', 'target_branch': target_branch, 'target_ref': target_ref,
            'target_worktree': target_wt, 'expected_head': expected_sha, 'candidate_sha': cand_sha,
            'ticket_shas': ticket_shas, 'is_integration_branch': (target_branch == integ_br),
            'family_independent': all_indep, 'started_at': now(),
        }
        write_json(jpath, journal)

        # CAS update-ref FIRST: if interrupted before CAS, target_wt was untouched;
        # if interrupted after CAS, check.py --reconcile finishes read-tree -u -m cleanly!
        cas = run_git(primary, 'update-ref', target_ref, cand_sha, expected_sha, check=False)
        if cas.returncode != 0:
            os.remove(jpath)
            fail(f'refused promote: CAS update-ref failed on {target_ref}: {(cas.stderr or cas.stdout).strip()}')

        if target_wt:
            rt = run_git(target_wt, 'read-tree', '-u', '-m', expected_sha, cand_sha, check=False)
            if rt.returncode != 0:
                rb = run_git(primary, 'update-ref', target_ref, expected_sha, cand_sha, check=False)
                if rb.returncode == 0:
                    os.remove(jpath)
                    fail(f'refused promote: read-tree -u -m failed in {target_wt} (ref rolled back): {(rt.stderr or rt.stdout).strip()}')
                fail(
                    f'refused promote: read-tree -u -m failed AND rollback update-ref failed on {target_ref}; '
                    f'journal preserved at {jpath} — run check.py --reconcile'
                )

        record_promotion_state_unlocked(sdir, journal)
        os.remove(jpath)

    print(f'[promote] OK target={target_branch} {expected_sha[:12]} -> {cand_sha[:12]} tickets={len(ticket_shas)} family_independent={all_indep}')
    return 0
