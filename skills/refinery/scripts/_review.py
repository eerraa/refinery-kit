#!/usr/bin/env python3
"""Single-source-of-truth review chain validator, family inference, and consent engine."""
import re

FULL_HEX_SHA_RE = re.compile(r'^[0-9a-f]{40}$', re.I)
VALID_HARNESSES = frozenset(('t3-code', 'paseo', 'claude-code', 'codex-cli', 'antigravity'))
FULL_HARNESSES = frozenset(('t3-code', 'paseo'))
READ_ONLY_ROLES = frozenset(('review', 'research', 'advisor', 'audit'))
NON_AUTHOR_ROLES = READ_ONLY_ROLES | frozenset(('evidence',))
REVIEW_RECEIPT_STATUSES = ('APPROVED', 'REWORK', 'BLOCKED', 'CANCELLED', 'FAILED')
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
    if s == 'evidence':
        return 'evidence'
    return 'writer'


def active_run_slice(rows):
    """Return (run_start_row, rows_from_run_start) for the latest RUN_START, or (None, [])."""
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].get('event') == 'RUN_START':
            return rows[i], rows[i:]
    return None, []


def _run_is_full(rs):
    return rs is not None and str(rs.get('harness') or '').strip() in FULL_HARNESSES


def _json_id_eq(a, b):
    """Compare two JSON values requiring both the same JSON type and an equal value."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_id_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_id_eq(a[k], b[k]) for k in a)
    return a == b


def resolve_review(rows, ticket, candidate_sha, *, pending_review=None, require_full_independence=True):
    """Validate the complete review provenance chain for (ticket, candidate_sha).

    When `pending_review` is supplied (during REVIEW event append), validates `pending_review`
    under the latest RUN_START against chain rows in `rows` (which strictly precede it).
    When `pending_review` is None (during promote), locates the latest REVIEW event for
    (ticket, candidate_sha) across the whole ledger and validates it under the RUN_START
    that most recently precedes it against chain rows that preceded that REVIEW event.
    """
    if not is_full_sha(candidate_sha):
        return None, f'candidate_sha {candidate_sha!r} must be a full 40-hex commit SHA'

    latest_rs, _ = active_run_slice(rows)
    if latest_rs is None:
        return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
    latest_harness = str(latest_rs.get('harness') or '').strip()
    latest_lead_model = str(latest_rs.get('lead_model') or '').strip()
    if latest_harness not in VALID_HARNESSES or not latest_lead_model:
        return None, f'RUN_START has invalid harness={latest_harness!r} or missing lead_model'

    gov_run = [None] * len(rows)
    cur_rs = None
    for i, r in enumerate(rows):
        if r.get('event') == 'RUN_START':
            cur_rs = r
        gov_run[i] = cur_rs

    if pending_review is not None:
        rev = pending_review
        review_rs = latest_rs
        prefix_len = len(rows)
    else:
        rev_idx = None
        for i in range(len(rows) - 1, -1, -1):
            r = rows[i]
            if r.get('event') == 'REVIEW' and r.get('ticket') == ticket and sha_eq(r.get('candidate_sha'), candidate_sha):
                rev_idx = i
                break
        if rev_idx is None:
            return None, f'no REVIEW event for ticket {ticket!r} at {candidate_sha[:12]}'
        rev = rows[rev_idx]
        review_rs = gov_run[rev_idx]
        if review_rs is None:
            return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
        prefix_len = rev_idx

    harness = str(review_rs.get('harness') or '').strip()
    lead_model = str(review_rs.get('lead_model') or '').strip()
    if harness not in VALID_HARNESSES or not lead_model:
        return None, f'RUN_START has invalid harness={harness!r} or missing lead_model'
    lead_family = infer_family(lead_model)

    verdict = str(rev.get('verdict') or '').strip().upper()
    if verdict not in ('APPROVED', 'REWORK'):
        return None, f'REVIEW verdict must be APPROVED or REWORK (got {rev.get("verdict")!r})'
    if pending_review is not None and 'lead_fast_path' in rev and not isinstance(rev['lead_fast_path'], bool):
        return None, (
            f'REVIEW lead_fast_path must be a JSON boolean (use lead_fast_path:=true; '
            f'got {rev["lead_fast_path"]!r})'
        )
    if pending_review is None and verdict != 'APPROVED':
        return None, f'latest REVIEW for ticket {ticket!r} at {candidate_sha[:12]} is {verdict!r}, not APPROVED'

    # Locate all same-ticket writer RECEIPT rows matching candidate_sha with a strictly preceding same-ticket DISPATCH.
    writer_pairs = []
    for ri in range(prefix_len):
        if gov_run[ri] is None:
            continue
        r = rows[ri]
        if r.get('event') != 'RECEIPT':
            continue
        if not _json_id_eq(r.get('ticket'), ticket) or not sha_eq(r.get('worker_sha'), candidate_sha):
            continue
        wtid = r.get('task_id')
        disp = None
        disp_idx = None
        for di in range(ri - 1, -1, -1):
            if gov_run[di] is None:
                break
            d = rows[di]
            if d.get('event') == 'DISPATCH' and _json_id_eq(d.get('task_id'), wtid) and _json_id_eq(d.get('ticket'), ticket):
                disp = d
                disp_idx = di
                break
        if disp is not None and role_kind(disp.get('role')) not in NON_AUTHOR_ROLES:
            writer_pairs.append((disp_idx, disp, ri, r))
    if not writer_pairs:
        return None, f'no matching same-ticket writer DISPATCH+RECEIPT for ticket {ticket!r} at {candidate_sha[:12]}'

    writer_fams = set()
    chain_runs = [review_rs]
    for di, w_disp, ri, w_rcpt in writer_pairs:
        dm = str(w_disp.get('model') or '').strip()
        rm = str(w_rcpt.get('model') or '').strip()
        if not (rm or dm):
            return None, f'writer DISPATCH {w_disp.get("task_id")!r} missing model'
        for m in (dm, rm):
            if m:
                writer_fams.add(infer_family(m))
        chain_runs.append(gov_run[di])
        chain_runs.append(gov_run[ri])

    writer_disp, writer_rcpt = writer_pairs[0][1], writer_pairs[0][3]
    earliest_dm = str(writer_disp.get('model') or '').strip()
    earliest_rm = str(writer_rcpt.get('model') or '').strip()
    author_family = infer_family(earliest_rm or earliest_dm)
    author_families = sorted(writer_fams)
    writer_known = bool(writer_fams) and 'unknown' not in writer_fams

    full_prefix_rows = rows[:prefix_len]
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
        chain_all_full = all(_run_is_full(rs) for rs in chain_runs)
        reviewer_model = lead_model
        reviewer_family = lead_family
        computed_indep = (chain_all_full and writer_known and lead_family != 'unknown' and lead_family not in writer_fams)
        if not computed_indep:
            if not chain_all_full:
                extra = f' (author_families={author_families!r})' if len(author_families) > 1 else ''
                return None, f'lead_fast_path refused: degraded run in review chain for {ticket}@{candidate_sha[:12]}{extra}'
            if len(author_families) > 1:
                return None, f'lead_fast_path requires distinct known author_families ({", ".join(author_families)}) and lead_family ({lead_family})'
            return None, f'lead_fast_path requires distinct known author_family ({author_family}) and lead_family ({lead_family})'
    else:
        rtid = str(rev.get('task_id') or '').strip()
        if not rtid:
            return None, 'REVIEW requires task_id pointing to a read-only review DISPATCH'
        if any(r.get('event') == 'REVIEW' and str(r.get('task_id') or '').strip() == rtid for r in full_prefix_rows):
            return None, f'duplicate REVIEW verdict: reviewer task_id {rtid!r} was already consumed'
        rev_disp = None
        rev_disp_idx = None
        for di in range(prefix_len - 1, -1, -1):
            if gov_run[di] is None:
                break
            d = rows[di]
            if d.get('event') == 'DISPATCH' and d.get('task_id') == rtid:
                rev_disp = d
                rev_disp_idx = di
                break
        if rev_disp is None or role_kind(rev_disp.get('role')) != 'review':
            return None, f'REVIEW task_id {rtid!r} has no valid read-only review DISPATCH'
        if rev_disp.get('ticket') != ticket or not sha_eq(rev_disp.get('review_sha'), candidate_sha):
            return None, f'REVIEW DISPATCH mismatch for task_id {rtid!r} (ticket or review_sha)'
        rev_rcpt = None
        rev_rcpt_idx = None
        for ri in range(prefix_len - 1, rev_disp_idx, -1):
            r = rows[ri]
            if r.get('event') == 'RECEIPT' and r.get('task_id') == rtid:
                rev_rcpt = r
                rev_rcpt_idx = ri
                break
        if rev_rcpt is None or rev_rcpt.get('ticket') != ticket:
            return None, f'REVIEW task_id {rtid!r} missing matching post-DISPATCH same-ticket RECEIPT'
        st_tok = (str(rev_rcpt.get('status') or '').strip().split() or [''])[0].upper()
        if pending_review is not None:
            if st_tok != verdict:
                return None, f'REVIEW {verdict} requires reviewer RECEIPT status={verdict} (got {rev_rcpt.get("status")!r})'
        elif verdict == 'APPROVED' and st_tok != 'APPROVED':
            return None, f'REVIEW APPROVED requires reviewer RECEIPT status=APPROVED (got {rev_rcpt.get("status")!r})'
        chain_runs.append(gov_run[rev_disp_idx])
        chain_runs.append(gov_run[rev_rcpt_idx])
        chain_all_full = all(_run_is_full(rs) for rs in chain_runs)
        rdisp_model = str(rev_disp.get('model') or '').strip()
        rrcpt_model = str(rev_rcpt.get('model') or '').strip()
        reviewer_model = rrcpt_model or rdisp_model
        reviewer_family = infer_family(reviewer_model)
        rev_fams = {infer_family(m) for m in (rdisp_model, rrcpt_model) if m}
        rev_known = bool(rev_fams) and 'unknown' not in rev_fams
        computed_indep = (
            chain_all_full
            and writer_known
            and rev_known
            and writer_fams.isdisjoint(rev_fams)
        )

    claimed = rev.get('family_independent')
    if claimed is True and not computed_indep:
        author_part = (
            f'author_family={author_family!r}'
            if len(author_families) == 1
            else f'author_families={author_families!r}'
        )
        return None, (
            f'refused forged family_independent=true on harness={harness!r} '
            f'({author_part}, reviewer_family={reviewer_family!r})'
        )
    if pending_review is None:
        if claimed is not None and not isinstance(claimed, bool):
            return None, f'malformed REVIEW family_independent field ({claimed!r})'

    if (
        require_full_independence
        and verdict == 'APPROVED'
        and (harness in FULL_HARNESSES or latest_harness in FULL_HARNESSES)
        and not computed_indep
    ):
        req_harness = latest_harness if latest_harness in FULL_HARNESSES else harness
        author_part = (
            f'author={author_family!r}'
            if len(author_families) == 1
            else f'author_families={author_families!r}'
        )
        extra = '; degraded run in chain' if not chain_all_full else ''
        return None, (
            f'Full harness {req_harness!r} requires family_independent=true '
            f'({author_part}, reviewer={reviewer_family!r}{extra})'
        )

    return {
        'ticket': ticket,
        'candidate_sha': candidate_sha.lower(),
        'verdict': verdict,
        'harness': harness,
        'author_family': author_family,
        'author_families': author_families,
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
