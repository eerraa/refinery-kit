#!/usr/bin/env python3
"""Atomic compare-and-swap promotion, wave merge-tree verification, and state recording."""
import json
import os
import sys

from _fs import fail, write_json
from _gate import check_gate_receipt, gate_lock, parse_ticket_map
from _git import (
    MIN_GIT_VERSION,
    find_checked_out_worktree_for_branch,
    git_diff_names_no_renames,
    git_untracked_files,
    parse_git_version,
    require_exact_branch_ref,
    resolve_repo_context,
    run_git,
)
from _review import has_user_decision, is_full_sha, latest_review_index, resolve_review, role_kind
from _state import (
    append_event_unlocked,
    is_readonly_slot,
    iter_ledger_unlocked,
    load_queue_unlocked,
    locked,
)
from _trust import (
    JOURNAL_FILENAME,
    compute_gate_cmd_sha,
    lane_of,
    load_trusted_governance,
    load_trusted_hooks,
    policy_of,
    state_dir_of,
    strict_path_of,
    validate_protected_branches,
)


def record_promotion_state_unlocked(state_dir, journal):
    """Idempotently record PROMOTE event."""
    cand_sha = journal['candidate_sha']
    expected = journal['expected_head']
    target_branch = journal['target_branch']
    ticket_shas = journal.get('ticket_shas') or {}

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
        if journal.get('unreviewed'):
            # Light-lane changes that reached the integration branch before their review.
            fields.append(('unreviewed', list(journal['unreviewed'])))
        append_event_unlocked(state_dir, 'PROMOTE', fields, _internal=True)


def reconcile_journal_unlocked(primary):
    """Finish, clear or stop on a promotion journal with both locks already held."""
    sdir = state_dir_of(primary)
    jpath = os.path.join(sdir, JOURNAL_FILENAME)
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
    record_promotion_state_unlocked(sdir, journal)
    os.remove(jpath)
    print(f'[reconcile] OK finalized promotion {expected[:12]} -> {candidate[:12]} and cleared journal')
    return 0


def _recorded_start_base(rows, ticket, approved_sha):
    review = latest_review_index(rows, ticket, approved_sha)
    if review is None:
        return None
    rows = rows[:review]
    writers = [
        (i, row) for i, row in enumerate(rows)
        if row.get('ticket') == ticket and row.get('event') == 'DISPATCH'
        and role_kind(row.get('role')) == 'writer' and not row.get('read_only')
        and (row.get('flow') == 'start' or not is_readonly_slot(row.get('slot')))
    ]
    start = next((row for _, row in writers if row.get('flow') == 'start'), None)
    if start is not None:
        return start.get('base_sha')
    if not writers:
        return None

    # Older manual dispatches can have the prepared base in their slots.py receipt.
    index, first = writers[0]
    if 'base_sha' in first:
        return first['base_sha']
    task = first.get('task_id')
    for row in rows[index + 1:]:
        if row.get('ticket') == ticket and row.get('task_id') == task:
            if row.get('event') == 'DISPATCH':
                break
            if row.get('event') == 'RECEIPT' and is_full_sha(row.get('worker_sha')):
                return row.get('base_sha')
    return None


def submitted_start(rows, ticket, sha):
    """Return (start base, submit RECEIPT) for a change submitted at sha by flow.py, or (None, None)."""
    start = next((r for r in rows if r.get('ticket') == ticket and r.get('event') == 'DISPATCH' and r.get('flow') == 'start'
                  and role_kind(r.get('role')) == 'writer' and not r.get('read_only')), None)
    receipt = next((r for r in reversed(rows) if r.get('ticket') == ticket and r.get('event') == 'RECEIPT'
                    and r.get('flow') == 'submit' and isinstance(r.get('worker_sha'), str)
                    and r['worker_sha'].strip().lower() == sha.strip().lower()), None)
    if start is None or receipt is None or not is_full_sha(start.get('base_sha')):
        return None, None
    return start['base_sha'], receipt


def audit_promotion_commits(primary, cand_sha, expected_head, ticket_shas, rows, unreviewed=frozenset()):
    """Require reviewed history, a named light-lane change or a verified merge for each commit new to the target."""
    reviewed = set()
    for tid, sha in ticket_shas.items():
        base = submitted_start(rows, tid, sha)[0] if tid in unreviewed else _recorded_start_base(rows, tid, sha)
        if not is_full_sha(base):
            fail(f'refused promote: {tid} has no recorded start base')
        # Subtract each base only from its own ticket's range. A base can be reviewed by another ticket.
        reviewed.update(run_git(primary, 'rev-list', sha, f'^{base.strip().lower()}^{{commit}}',
                                f'^{expected_head}').stdout.splitlines())

    # With ancestor tickets, the old wave audit found no extra commits if the candidate itself
    # was a ticket tip or the expected head. Keep refusing that shape for multiple tickets.
    if len(ticket_shas) > 1 and (cand_sha == expected_head or cand_sha in ticket_shas.values()):
        fail('refused promote: unverified wave commit (linear-multi-ticket). Multiple tickets require a wave candidate.')

    incoming = run_git(primary, 'rev-list', cand_sha, f'^{expected_head}').stdout.splitlines()
    extras = [c for c in incoming if c not in reviewed]
    unverified = []
    for c in extras:
        parents = run_git(primary, 'rev-list', '--parents', '-n', '1', c).stdout.strip().split()[1:]
        if len(parents) == 2:
            mt = run_git(primary, 'merge-tree', '--write-tree', parents[0], parents[1], check=False)
            if mt.returncode == 0:
                mt_tree = mt.stdout.splitlines()[0].strip() if mt.stdout.splitlines() else ''
                if mt_tree and mt_tree == run_git(primary, 'rev-parse', f'{c}^{{tree}}').stdout.strip():
                    continue
        unverified.append(c[:12])
    if unverified:
        outside_label = 'commit' if len(extras) == 1 else 'commits'
        unverified_label = 'commit' if len(unverified) == 1 else 'commits'
        sample = ', '.join(unverified[:5])
        fail(f'refused promote: {len(extras)} {outside_label} outside every named reviewed range, '
             f'including {len(unverified)} unverified wave {unverified_label} ({sample}). '
             'Name the changes they belong to in the same land, or land those first.')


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
        unreviewed = {t for t in str(getattr(args, 'unreviewed', None) or '').split(',') if t}
        if unreviewed - set(ticket_shas):
            fail(f"refused promote: unreviewed names no ticket of this promotion: {', '.join(sorted(unreviewed - set(ticket_shas)))}")
        if unreviewed:
            if policy_of(cfg) is None:
                fail('refused promote: a change lands before its review only under a policy in the trusted config')
            if target_branch != integ_br or target_branch.lower() in protected_lower:
                fail(f'refused promote: a change lands before its review only on the unprotected integration branch '
                     f'(target {target_branch!r})')
            if run_git(primary, 'symbolic-ref', '-q', target_ref, check=False).returncode == 0:
                fail(f'refused promote: {target_ref} is a symbolic ref; a change lands before its review only on a direct branch')

        _, pp_sha, _, gs_sha = load_trusted_hooks(primary, cfg, gov_ref, sdir)
        expected_cmd_sha = compute_gate_cmd_sha(cfg, pp_sha, gs_sha)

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

        all_indep = not unreviewed
        for tid, tsha in ticket_shas.items():
            if run_git(primary, 'merge-base', '--is-ancestor', tsha, cand_sha, check=False).returncode != 0:
                fail(f'refused promote: ticket {tid} commit {tsha[:12]} is not an ancestor of {cand_sha[:12]}')
            if tid in unreviewed:
                # The route is recomputed from the diff under the trusted policy. A lane the Lead raised stays raised.
                base, receipt = submitted_start(rows, tid, tsha)
                if base is None:
                    fail(f'refused promote: {tid}@{tsha[:12]} has no flow.py start and submit records')
                if run_git(primary, 'merge-base', '--is-ancestor', base, tsha, check=False).returncode != 0:
                    fail(f'refused promote: {tid}@{tsha[:12]} does not descend from its recorded start base')
                # Once a review has started before landing, the change keeps the reviewed path and its fix round.
                if any(r.get('event') == 'DISPATCH' and r.get('ticket') == tid and role_kind(r.get('role')) == 'review' for r in rows):
                    fail(f'refused promote: a review of {tid} has started; it lands after approval')
                lane, why = lane_of(primary, cfg, base, tsha, forced=receipt.get('lane_reason') == 'raised by the Lead')
                if lane == 'light' and receipt.get('lane') != 'light':
                    lane, why = 'strict', 'submit recorded the strict lane'
                if lane != 'light':
                    fail(f'refused promote: {tid} is on the strict lane ({why}); it needs an approved review first')
                continue
            chain, err = resolve_review(rows, tid, tsha, require_full_independence=True)
            if err:
                fail(f'refused promote: review validation failed for {tid}@{tsha[:12]}: {err}')
            all_indep = all_indep and bool(chain['family_independent'])

        if unreviewed and unreviewed == set(ticket_shas):
            # A clean merge can carry an edit into a strict path that the change's own diff never named.
            hit = strict_path_of(primary, cfg, policy_of(cfg), expected_sha, cand_sha)
            if hit is not None:
                fail(f'refused promote: the merged result reaches the strict lane ({hit}); review these changes first')

        audit_promotion_commits(primary, cand_sha, expected_sha, ticket_shas, rows, unreviewed)

        # Light-lane changes passed the fast check at submit. The full gate runs on the integration head at release.
        if set(ticket_shas) - unreviewed:
            _, gate_err = check_gate_receipt(sdir, cand_tree, cfg_sha, expected_cmd_sha)
            if gate_err:
                fail(f'refused promote: {gate_err}')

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
            'target_branch': target_branch, 'target_ref': target_ref,
            'target_worktree': target_wt, 'expected_head': expected_sha, 'candidate_sha': cand_sha,
            'ticket_shas': ticket_shas, 'family_independent': all_indep,
        }
        if unreviewed:
            journal['unreviewed'] = sorted(unreviewed)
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
