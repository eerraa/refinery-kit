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
    return isinstance(val, str) and bool(FULL_HEX_SHA_RE.match(val.strip()))


def sha_eq(a, b):
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    sa = a.strip().lower()
    sb = b.strip().lower()
    return bool(FULL_HEX_SHA_RE.match(sa) and sa == sb)


_MIN_40_DIGIT_INT = 10 ** 39
_MAX_40_DIGIT_INT = 10 ** 40


def _sha_matches_stored(val, target_sha):
    if sha_eq(val, target_sha):
        return True
    if isinstance(val, int) and not isinstance(val, bool) and _MIN_40_DIGIT_INT <= val < _MAX_40_DIGIT_INT:
        return sha_eq(str(val), target_sha)
    return False


def _model_field(row):
    """Return (present, is_nonempty_str, family) for row['model'].

    Absent, None, or blank string -> (False, False, None).
    Non-empty string -> (True, True, infer_family(s)).
    Any other non-null value -> (True, False, 'unknown').
    """
    val = row.get('model')
    if val is None:
        return False, False, None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return False, False, None
        return True, True, infer_family(s)
    return True, False, 'unknown'


def infer_family(model):
    """Infer model family from the final model component first, then its immediate single-vendor namespace."""
    if not isinstance(model, str):
        return 'unknown'
    s = model.strip().lower()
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
    if not isinstance(role, str):
        return 'writer'
    s = role.strip().lower()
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
        r = rows[i]
        if isinstance(r, dict) and r.get('event') == 'RUN_START':
            return r, rows[i:]
    return None, []


def _run_is_full(rs):
    return isinstance(rs, dict) and isinstance(rs.get('harness'), str) and rs.get('harness').strip() in FULL_HARNESSES


def _safe_repr(val):
    try:
        return repr(val)
    except Exception:
        return f'<{type(val).__name__}>'


def _is_nonempty_str(val):
    return isinstance(val, str) and bool(val.strip())


def _json_id_eq(a, b):
    """Compare two JSON scalar identifiers (str, number, bool) with strict JSON type equality.

    Null, lists, and objects are not identifiers: they equal nothing and never recurse.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return False


def _resolve_review_impl(rows, ticket, candidate_sha, *, pending_review=None, require_full_independence=True):
    if not _is_nonempty_str(ticket):
        return None, f'ticket must be a non-empty string (got {_safe_repr(ticket)})'
    if not is_full_sha(candidate_sha):
        return None, f'candidate_sha {_safe_repr(candidate_sha)} must be a full 40-hex commit SHA'
    if isinstance(rows, (str, bytes, dict)):
        return None, f'ledger rows must be a sequence of objects (got {type(rows).__name__})'
    try:
        row_list = rows if isinstance(rows, list) else list(rows)
    except TypeError:
        return None, f'ledger rows must be a sequence of objects (got {type(rows).__name__})'
    if pending_review is not None and not isinstance(pending_review, dict):
        return None, f'pending_review must be a JSON object (got {type(pending_review).__name__})'

    cand_norm = candidate_sha.strip()
    latest_rs, _ = active_run_slice(row_list)
    if latest_rs is None:
        return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
    latest_harness = latest_rs.get('harness').strip() if isinstance(latest_rs.get('harness'), str) else ''
    latest_lead_model = latest_rs.get('lead_model').strip() if isinstance(latest_rs.get('lead_model'), str) else ''
    if latest_harness not in VALID_HARNESSES or not latest_lead_model:
        return None, f'RUN_START has invalid harness={latest_harness!r} or missing lead_model'

    gov_run = [None] * len(row_list)
    cur_rs = None
    for i, r in enumerate(row_list):
        if isinstance(r, dict) and r.get('event') == 'RUN_START':
            cur_rs = r
        gov_run[i] = cur_rs

    if pending_review is not None:
        rev = pending_review
        if 'ticket' in rev and not _json_id_eq(rev.get('ticket'), ticket):
            return None, f'REVIEW ticket {_safe_repr(rev.get("ticket"))} does not match ticket {ticket!r}'
        review_rs = latest_rs
        prefix_len = len(row_list)
    else:
        rev_idx = None
        for i in range(len(row_list) - 1, -1, -1):
            r = row_list[i]
            if (
                isinstance(r, dict)
                and r.get('event') == 'REVIEW'
                and _json_id_eq(r.get('ticket'), ticket)
                and _sha_matches_stored(r.get('candidate_sha'), cand_norm)
            ):
                rev_idx = i
                break
        if rev_idx is None:
            return None, f'no REVIEW event for ticket {ticket!r} at {cand_norm[:12]}'
        rev = row_list[rev_idx]
        review_rs = gov_run[rev_idx]
        if review_rs is None:
            return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
        prefix_len = rev_idx

    harness = review_rs.get('harness').strip() if isinstance(review_rs.get('harness'), str) else ''
    lead_model = review_rs.get('lead_model').strip() if isinstance(review_rs.get('lead_model'), str) else ''
    if harness not in VALID_HARNESSES or not lead_model:
        return None, f'RUN_START has invalid harness={harness!r} or missing lead_model'
    lead_family = infer_family(lead_model)

    raw_verdict = rev.get('verdict')
    verdict = raw_verdict.strip().upper() if isinstance(raw_verdict, str) else ''
    if verdict not in ('APPROVED', 'REWORK'):
        return None, f'REVIEW verdict must be APPROVED or REWORK (got {_safe_repr(raw_verdict)})'
    if pending_review is not None and 'lead_fast_path' in rev and not isinstance(rev['lead_fast_path'], bool):
        return None, (
            f'REVIEW lead_fast_path must be a JSON boolean (use lead_fast_path:=true; '
            f'got {_safe_repr(rev["lead_fast_path"])})'
        )
    if pending_review is None and verdict != 'APPROVED':
        return None, f'latest REVIEW for ticket {ticket!r} at {cand_norm[:12]} is {verdict!r}, not APPROVED'
    if pending_review is None and not is_full_sha(rev.get('candidate_sha')):
        return None, f'REVIEW candidate_sha {_safe_repr(rev.get("candidate_sha"))} must be a full 40-hex commit SHA'

    # Locate all same-ticket writer RECEIPT rows matching candidate_sha with a strictly preceding same-ticket DISPATCH.
    writer_pairs = []
    for ri in range(prefix_len):
        if gov_run[ri] is None:
            continue
        r = row_list[ri]
        if not isinstance(r, dict) or r.get('event') != 'RECEIPT':
            continue
        if not _json_id_eq(r.get('ticket'), ticket) or not _sha_matches_stored(r.get('worker_sha'), cand_norm):
            continue
        wtid = r.get('task_id')
        disp = None
        disp_idx = None
        for di in range(ri - 1, -1, -1):
            if gov_run[di] is None:
                break
            d = row_list[di]
            if (
                isinstance(d, dict)
                and d.get('event') == 'DISPATCH'
                and _json_id_eq(d.get('task_id'), wtid)
                and _json_id_eq(d.get('ticket'), ticket)
            ):
                disp = d
                disp_idx = di
                break
        if disp is not None and role_kind(disp.get('role')) not in NON_AUTHOR_ROLES:
            writer_pairs.append((disp_idx, disp, ri, r))
    if not writer_pairs:
        return None, f'no matching same-ticket writer DISPATCH+RECEIPT for ticket {ticket!r} at {cand_norm[:12]}'

    writer_fams = set()
    chain_runs = [review_rs]
    for di, w_disp, ri, w_rcpt in writer_pairs:
        dm_present, dm_str, dm_fam = _model_field(w_disp)
        rm_present, rm_str, rm_fam = _model_field(w_rcpt)
        if not (rm_str or dm_str):
            return None, f'writer DISPATCH {_safe_repr(w_disp.get("task_id"))} missing model'
        if dm_present:
            writer_fams.add(dm_fam)
        if rm_present:
            writer_fams.add(rm_fam)
        chain_runs.append(gov_run[di])
        chain_runs.append(gov_run[ri])

    writer_disp, writer_rcpt = writer_pairs[0][1], writer_pairs[0][3]
    _, _, earliest_dm_fam = _model_field(writer_disp)
    earliest_rm_present, _, earliest_rm_fam = _model_field(writer_rcpt)
    author_family = earliest_rm_fam if earliest_rm_present else earliest_dm_fam
    author_families = sorted(writer_fams)
    writer_known = bool(writer_fams) and 'unknown' not in writer_fams

    full_prefix_rows = row_list[:prefix_len]
    is_fast_path = bool(rev.get('lead_fast_path'))
    if is_fast_path:
        if harness not in FULL_HARNESSES:
            return None, f'lead_fast_path is forbidden on degraded harness {harness!r}; dispatch an independent review subagent'
        if verdict != 'APPROVED':
            return None, 'lead_fast_path only applies to APPROVED reviews'
        if any(
            isinstance(r, dict)
            and r.get('event') == 'REVIEW'
            and _json_id_eq(r.get('ticket'), ticket)
            and isinstance(r.get('verdict'), str)
            and r.get('verdict').strip().upper() == 'REWORK'
            for r in full_prefix_rows
        ):
            return None, f'lead_fast_path is forbidden for ticket {ticket!r} after a prior REWORK'
        if any(
            isinstance(r, dict)
            and r.get('event') == 'REVIEW'
            and _json_id_eq(r.get('ticket'), ticket)
            and _sha_matches_stored(r.get('candidate_sha'), cand_norm)
            and r.get('lead_fast_path')
            for r in full_prefix_rows
        ):
            return None, f'duplicate lead_fast_path REVIEW already recorded on {ticket}@{cand_norm[:12]}'
        chain_all_full = all(_run_is_full(rs) for rs in chain_runs)
        reviewer_model = lead_model
        reviewer_family = lead_family
        computed_indep = (chain_all_full and writer_known and lead_family != 'unknown' and lead_family not in writer_fams)
        if not computed_indep:
            if not chain_all_full:
                extra = f' (author_families={author_families!r})' if len(author_families) > 1 else ''
                return None, f'lead_fast_path refused: degraded run in review chain for {ticket}@{cand_norm[:12]}{extra}'
            if len(author_families) > 1:
                return None, f'lead_fast_path requires distinct known author_families ({", ".join(author_families)}) and lead_family ({lead_family})'
            return None, f'lead_fast_path requires distinct known author_family ({author_family}) and lead_family ({lead_family})'
    else:
        raw_rtid = rev.get('task_id')
        if not _is_nonempty_str(raw_rtid):
            return None, 'REVIEW requires non-empty string task_id pointing to a read-only review DISPATCH'
        rtid = raw_rtid
        if any(
            isinstance(r, dict)
            and r.get('event') == 'REVIEW'
            and _json_id_eq(r.get('task_id'), rtid)
            for r in full_prefix_rows
        ):
            return None, f'duplicate REVIEW verdict: reviewer task_id {rtid!r} was already consumed'
        rev_disp = None
        rev_disp_idx = None
        for di in range(prefix_len - 1, -1, -1):
            if gov_run[di] is None:
                break
            d = row_list[di]
            if isinstance(d, dict) and d.get('event') == 'DISPATCH' and _json_id_eq(d.get('task_id'), rtid):
                rev_disp = d
                rev_disp_idx = di
                break
        if rev_disp is None or role_kind(rev_disp.get('role')) != 'review':
            return None, f'REVIEW task_id {rtid!r} has no valid read-only review DISPATCH'
        if not _json_id_eq(rev_disp.get('ticket'), ticket) or not sha_eq(rev_disp.get('review_sha'), cand_norm):
            return None, f'REVIEW DISPATCH mismatch for task_id {rtid!r} (ticket or review_sha)'
        rev_rcpt = None
        rev_rcpt_idx = None
        for ri in range(prefix_len - 1, rev_disp_idx, -1):
            r = row_list[ri]
            if isinstance(r, dict) and r.get('event') == 'RECEIPT' and _json_id_eq(r.get('task_id'), rtid):
                rev_rcpt = r
                rev_rcpt_idx = ri
                break
        if rev_rcpt is None or not _json_id_eq(rev_rcpt.get('ticket'), ticket):
            return None, f'REVIEW task_id {rtid!r} missing matching post-DISPATCH same-ticket RECEIPT'
        raw_status = rev_rcpt.get('status')
        st_tok = (raw_status.strip().split() or [''])[0].upper() if isinstance(raw_status, str) else ''
        if pending_review is not None:
            if st_tok != verdict:
                return None, f'REVIEW {verdict} requires reviewer RECEIPT status={verdict} (got {_safe_repr(raw_status)})'
        elif verdict == 'APPROVED' and st_tok != 'APPROVED':
            return None, f'REVIEW APPROVED requires reviewer RECEIPT status=APPROVED (got {_safe_repr(raw_status)})'
        chain_runs.append(gov_run[rev_disp_idx])
        chain_runs.append(gov_run[rev_rcpt_idx])
        chain_all_full = all(_run_is_full(rs) for rs in chain_runs)
        rd_present, _, rd_fam = _model_field(rev_disp)
        rr_present, _, rr_fam = _model_field(rev_rcpt)
        reviewer_family = rr_fam if rr_present else (rd_fam if rd_present else 'unknown')
        rev_fams = set()
        if rd_present:
            rev_fams.add(rd_fam)
        if rr_present:
            rev_fams.add(rr_fam)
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
            return None, f'malformed REVIEW family_independent field ({_safe_repr(claimed)})'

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
        'candidate_sha': cand_norm.lower(),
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


def resolve_review(rows, ticket, candidate_sha, *, pending_review=None, require_full_independence=True):
    """Validate the complete review provenance chain for (ticket, candidate_sha).

    When `pending_review` is supplied (during REVIEW event append), validates `pending_review`
    under the latest RUN_START against chain rows in `rows` (which strictly precede it).
    When `pending_review` is None (during promote), locates the latest REVIEW event for
    (ticket, candidate_sha) across the whole ledger and validates it under the RUN_START
    that most recently precedes it against chain rows that preceded that REVIEW event.
    """
    try:
        return _resolve_review_impl(
            rows,
            ticket,
            candidate_sha,
            pending_review=pending_review,
            require_full_independence=require_full_independence,
        )
    except Exception as exc:
        try:
            detail = str(exc)
        except Exception:
            detail = ''
        msg = f'internal review validation error ({type(exc).__name__})'
        return None, f'{msg}: {detail}' if detail else msg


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
