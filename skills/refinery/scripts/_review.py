#!/usr/bin/env python3
"""Single-source-of-truth review chain validator, family inference, and consent engine."""
import re

FULL_HEX_SHA_RE = re.compile(r'^[0-9a-f]{40}$', re.I)
VALID_HARNESSES = frozenset(('t3-code', 'paseo', 'claude-code', 'codex-cli', 'antigravity'))
FULL_HARNESSES = frozenset(('t3-code', 'paseo'))
READ_ONLY_ROLES = frozenset(('review', 'research', 'advisor', 'audit'))
POS_DECISIONS = frozenset(('APPROVE', 'APPROVED', 'ALLOW', 'ALLOWED'))
CONSENT_SHA_KEYS = ('candidate_sha', 'governance_sha', 'config_sha', 'post_prepare_sha', 'gate_script_sha')

_VENDOR_SEGMENTS = {
    'anthropic': 'claude',
    'claude': 'claude',
    'claudeagent': 'claude',
    'openai': 'openai',
    'codex': 'openai',
    'google': 'google',
    'gemini': 'google',
    'deepseek': 'deepseek',
    'xai': 'xai',
    'meta': 'meta',
    'mistral': 'mistral',
    'mistralai': 'mistral',
    'qwen': 'qwen',
}
_MODEL_TOKEN_FAMILIES = (
    (re.compile(r'(^|[^a-z])(claude|opus|sonnet|haiku)([^a-z]|$)'), 'claude'),
    (re.compile(r'(^|[^a-z])((gpt|codex)([^a-z]|$)|o[134]([^a-z0-9]|$))'), 'openai'),
    (re.compile(r'(^|[^a-z])(gemini|gemma|palm)([^a-z]|$)'), 'google'),
    (re.compile(r'(^|[^a-z])deepseek([^a-z]|$)'), 'deepseek'),
    (re.compile(r'(^|[^a-z])grok([^a-z]|$)'), 'xai'),
    (re.compile(r'(^|[^a-z])llama([^a-z]|$)'), 'meta'),
    (re.compile(r'(^|[^a-z])(mistral|mixtral|devstral|codestral)([^a-z]|$)'), 'mistral'),
    (re.compile(r'(^|[^a-z])qwen([^a-z]|$)'), 'qwen'),
)


def is_full_sha(val):
    return bool(FULL_HEX_SHA_RE.match(str(val or '').strip()))


def sha_eq(a, b):
    sa = str(a or '').strip().lower()
    sb = str(b or '').strip().lower()
    return bool(is_full_sha(sa) and sa == sb)


def infer_family(model):
    """Infer model family from the final model component first, then its immediate single-vendor namespace."""
    s = str(model or '').strip().lower()
    if not s:
        return 'unknown'
    parts = s.split('/')
    leaf = parts[-1].strip()
    if not leaf:
        return 'unknown'
    for pat, fam in _MODEL_TOKEN_FAMILIES:
        if pat.search(leaf):
            return fam
    if len(parts) >= 2:
        vendor = parts[-2].strip()
        if vendor in _VENDOR_SEGMENTS:
            return _VENDOR_SEGMENTS[vendor]
    return 'unknown'


def role_kind(role):
    s = str(role or '').strip().lower()
    if s in ('review', 'reviewer'):
        return 'review'
    if s in ('research', 'researcher'):
        return 'research'
    if s in ('advisor', 'committee'):
        return 'advisor'
    if s in ('audit', 'auditor'):
        return 'audit'
    return 'writer'


def active_run_slice(rows):
    """Return (run_start_row, rows_from_run_start) for the latest RUN_START, or (None, [])."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get('event') == 'RUN_START':
            return rows[i], rows[i:]
    return None, []


def resolve_review(rows, ticket, candidate_sha, *, pending_review=None, require_full_independence=True):
    """Validate the complete review provenance chain for (ticket, candidate_sha).

    When `pending_review` is supplied (during REVIEW event append), validates `pending_review`
    against `rows` (which strictly precede it). When `pending_review` is None (during promote),
    locates the latest REVIEW event for (ticket, candidate_sha) in the active run and validates
    it strictly against the rows that preceded that REVIEW event.
    """
    if not is_full_sha(candidate_sha):
        return None, f'candidate_sha {candidate_sha!r} must be a full 40-hex commit SHA'

    run_start, run_rows = active_run_slice(rows)
    if run_start is None:
        return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
    harness = str(run_start.get('harness') or '').strip()
    lead_model = str(run_start.get('lead_model') or '').strip()
    if harness not in VALID_HARNESSES or not lead_model:
        return None, f'RUN_START has invalid harness={harness!r} or missing lead_model'
    lead_family = infer_family(lead_model)

    run_start_offset = len(rows) - len(run_rows)
    if pending_review is not None:
        rev = pending_review
        prefix_rows = run_rows
        full_prefix_rows = rows
    else:
        rev_idx = None
        for i in range(len(run_rows) - 1, -1, -1):
            r = run_rows[i]
            if r.get('event') == 'REVIEW' and r.get('ticket') == ticket and sha_eq(r.get('candidate_sha'), candidate_sha):
                rev_idx = i
                break
        if rev_idx is None:
            return None, f'no REVIEW event for ticket {ticket!r} at {candidate_sha[:12]}'
        rev = run_rows[rev_idx]
        prefix_rows = run_rows[:rev_idx]
        full_prefix_rows = rows[:run_start_offset + rev_idx]

    verdict = str(rev.get('verdict') or '').strip().upper()
    if verdict not in ('APPROVED', 'REWORK'):
        return None, f'REVIEW verdict must be APPROVED or REWORK (got {rev.get("verdict")!r})'

    # Locate same-ticket writer RECEIPT matching exact candidate_sha and a strictly preceding same-ticket DISPATCH.
    writer_rcpt = None
    writer_disp = None
    for ri in range(len(prefix_rows) - 1, -1, -1):
        r = prefix_rows[ri]
        if r.get('event') != 'RECEIPT':
            continue
        if r.get('ticket') != ticket or not sha_eq(r.get('worker_sha'), candidate_sha):
            continue
        wtid = r.get('task_id')
        disp = None
        for d in reversed(prefix_rows[:ri]):
            if d.get('event') == 'DISPATCH' and d.get('task_id') == wtid:
                disp = d
                break
        if disp is not None and disp.get('ticket') == ticket and role_kind(disp.get('role')) not in READ_ONLY_ROLES:
            writer_rcpt = r
            writer_disp = disp
            break
    if writer_rcpt is None or writer_disp is None:
        return None, f'no matching same-ticket writer DISPATCH+RECEIPT for ticket {ticket!r} at {candidate_sha[:12]}'

    disp_model = str(writer_disp.get('model') or '').strip()
    rcpt_model = str(writer_rcpt.get('model') or '').strip()
    author_model = rcpt_model or disp_model
    if not author_model:
        return None, f'writer DISPATCH {writer_disp.get("task_id")!r} missing model'
    author_family = infer_family(author_model)
    writer_fams = {infer_family(m) for m in (disp_model, rcpt_model) if m}
    writer_known = bool(writer_fams) and 'unknown' not in writer_fams

    is_fast_path = bool(rev.get('lead_fast_path'))
    if is_fast_path:
        if harness not in FULL_HARNESSES:
            return None, f'lead_fast_path is forbidden on degraded harness {harness!r}; dispatch an independent review subagent'
        if verdict != 'APPROVED':
            return None, 'lead_fast_path only applies to APPROVED reviews'
        if any(r.get('event') == 'REVIEW' and r.get('ticket') == ticket and str(r.get('verdict') or '').upper() == 'REWORK' for r in full_prefix_rows):
            return None, f'lead_fast_path is forbidden for ticket {ticket!r} after a prior REWORK'
        if any(r.get('event') == 'REVIEW' and r.get('ticket') == ticket and sha_eq(r.get('candidate_sha'), candidate_sha) and r.get('lead_fast_path') for r in full_prefix_rows):
            return None, f'duplicate lead_fast_path REVIEW already recorded on {ticket}@{candidate_sha[:12]}'
        reviewer_model = lead_model
        reviewer_family = lead_family
        computed_indep = (writer_known and lead_family != 'unknown' and lead_family not in writer_fams)
        if not computed_indep:
            return None, f'lead_fast_path requires distinct known author_family ({author_family}) and lead_family ({lead_family})'
    else:
        rtid = str(rev.get('task_id') or '').strip()
        if not rtid:
            return None, 'REVIEW requires task_id pointing to a read-only review DISPATCH'
        if any(r.get('event') == 'REVIEW' and str(r.get('task_id') or '').strip() == rtid for r in full_prefix_rows):
            return None, f'duplicate REVIEW verdict: reviewer task_id {rtid!r} was already consumed'
        rev_disp = None
        rev_disp_idx = None
        for di in range(len(prefix_rows) - 1, -1, -1):
            d = prefix_rows[di]
            if d.get('event') == 'DISPATCH' and d.get('task_id') == rtid:
                rev_disp = d
                rev_disp_idx = di
                break
        if rev_disp is None or role_kind(rev_disp.get('role')) != 'review':
            return None, f'REVIEW task_id {rtid!r} has no valid read-only review DISPATCH'
        if rev_disp.get('ticket') != ticket or not sha_eq(rev_disp.get('review_sha'), candidate_sha):
            return None, f'REVIEW DISPATCH mismatch for task_id {rtid!r} (ticket or review_sha)'
        rev_rcpt = None
        for r in reversed(prefix_rows[rev_disp_idx + 1:]):
            if r.get('event') == 'RECEIPT' and r.get('task_id') == rtid:
                rev_rcpt = r
                break
        if rev_rcpt is None or rev_rcpt.get('ticket') != ticket:
            return None, f'REVIEW task_id {rtid!r} missing matching post-DISPATCH same-ticket RECEIPT'
        st_tok = (str(rev_rcpt.get('status') or '').strip().split() or [''])[0].upper()
        if verdict == 'APPROVED' and st_tok != 'APPROVED':
            return None, f'REVIEW APPROVED requires reviewer RECEIPT status=APPROVED (got {rev_rcpt.get("status")!r})'
        if verdict == 'REWORK' and st_tok == 'APPROVED':
            return None, f'REVIEW REWORK conflicts with reviewer RECEIPT status=APPROVED'
        rdisp_model = str(rev_disp.get('model') or '').strip()
        rrcpt_model = str(rev_rcpt.get('model') or '').strip()
        reviewer_model = rrcpt_model or rdisp_model
        reviewer_family = infer_family(reviewer_model)
        rev_fams = {infer_family(m) for m in (rdisp_model, rrcpt_model) if m}
        rev_known = bool(rev_fams) and 'unknown' not in rev_fams
        computed_indep = (
            harness in FULL_HARNESSES
            and writer_known
            and rev_known
            and writer_fams.isdisjoint(rev_fams)
        )

    claimed = rev.get('family_independent')
    if claimed is True and not computed_indep:
        return None, (
            f'refused forged family_independent=true on harness={harness!r} '
            f'(author_family={author_family!r}, reviewer_family={reviewer_family!r})'
        )
    if pending_review is None:
        if verdict != 'APPROVED':
            return None, f'latest REVIEW for ticket {ticket!r} at {candidate_sha[:12]} is {verdict!r}, not APPROVED'
        if claimed is not None and not isinstance(claimed, bool):
            return None, f'malformed REVIEW family_independent field ({claimed!r})'

    if require_full_independence and verdict == 'APPROVED' and harness in FULL_HARNESSES and not computed_indep:
        return None, (
            f'Full harness {harness!r} requires family_independent=true '
            f'(author={author_family!r}, reviewer={reviewer_family!r})'
        )

    return {
        'ticket': ticket,
        'candidate_sha': candidate_sha.lower(),
        'verdict': verdict,
        'harness': harness,
        'author_family': author_family,
        'reviewer_family': reviewer_family,
        'family_independent': computed_indep,
        'lead_fast_path': is_fast_path,
        'review_event': rev,
        'writer_dispatch': writer_disp,
        'writer_receipt': writer_rcpt,
    }, None


def has_user_decision(rows, token, action):
    """Latest-wins, explicit-allowlist, operation-specific USER_DECISION check.

    Matches ONLY explicit SHA fields (never free-text prose). The newest applicable
    row decides immediately; unscoped non-affirmative decisions revoke across actions.
    """
    if not token or not action:
        return False
    tok = str(token).strip().lower()
    want_action = str(action).strip().lower()
    for r in reversed(rows):
        if r.get('event') != 'USER_DECISION':
            continue
        explicit_vals = [
            str(r.get(k) or '').strip().lower()
            for k in CONSENT_SHA_KEYS
            if str(r.get(k) or '').strip()
        ]
        if tok not in explicit_vals:
            continue
        dec = str(r.get('decision') or '').strip().upper()
        row_action = str(r.get('action') or '').strip().lower()
        is_pos = dec in POS_DECISIONS
        if row_action:
            if row_action != want_action:
                continue
            return is_pos
        if not is_pos:
            return False
    return False
