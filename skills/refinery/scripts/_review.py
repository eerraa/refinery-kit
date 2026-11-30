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
REWORK_BUDGET = 2
CONSENT_SHA_KEYS = ('candidate_sha', 'governance_sha', 'config_sha', 'post_prepare_sha', 'gate_script_sha')
TEXT_FIELDS = (
    'ticket', 'task_id', 'role', 'model', 'slot', 'status',
    'verdict', 'harness', 'lead_model',
    'candidate_sha', 'worker_sha', 'review_sha',
)
FLAG_FIELDS = ('lead_fast_path', 'family_independent')
_CHAIN_EVENTS = ('RUN_START', 'DISPATCH', 'RECEIPT', 'REVIEW')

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


def find_malformed_field(rec):
    """Return (field_name, 'text'|'flag') for the first malformed typed field in rec, or (None, None)."""
    for k in TEXT_FIELDS:
        if k in rec and not isinstance(rec[k], str):
            return k, 'text'
    for k in FLAG_FIELDS:
        if k in rec and not isinstance(rec[k], bool):
            return k, 'flag'
    return None, None


def _model_field(row):
    """Return inferred model family for row['model'], or None when absent or blank."""
    s = (row.get('model') or '').strip()
    return infer_family(s) if s else None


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
    return (rs.get('harness') or '').strip() in FULL_HARNESSES


def _safe_repr(val):
    try:
        return repr(val)
    except Exception:
        return f'<{type(val).__name__}>'


def _json_id_eq(a, b):
    """Return True when both identifiers are present and equal (absent equals nothing)."""
    return a is not None and b is not None and a == b


def _resolve_review_impl(rows, ticket, candidate_sha, *, pending_review=None, require_full_independence=True):
    if not isinstance(ticket, str) or not ticket.strip():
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

    for idx, r in enumerate(row_list, 1):
        if not isinstance(r, dict):
            return None, f'malformed ledger row {idx}: not an object'
        if r.get('event') in _CHAIN_EVENTS:
            bad_field, bad_kind = find_malformed_field(r)
            if bad_field is not None:
                want = 'a string' if bad_kind == 'text' else 'a JSON boolean'
                return None, f'malformed ledger row {idx}: field {bad_field!r} must be {want}'
    if pending_review is not None:
        bad_field, bad_kind = find_malformed_field(pending_review)
        if bad_field is not None:
            want = 'a string' if bad_kind == 'text' else 'a JSON boolean'
            return None, f'malformed field {bad_field!r} in the REVIEW being recorded: must be {want}'

    cand_norm = candidate_sha.strip()
    latest_rs, _ = active_run_slice(row_list)
    if latest_rs is None:
        return None, 'missing RUN_START event (record harness and lead_model before review/promote)'
    latest_harness = (latest_rs.get('harness') or '').strip()
    latest_lead_model = (latest_rs.get('lead_model') or '').strip()
    if latest_harness not in VALID_HARNESSES or not latest_lead_model:
        return None, f'RUN_START has invalid harness={latest_harness!r} or missing lead_model'

    gov_run = [None] * len(row_list)
    cur_rs = None
    for i, r in enumerate(row_list):
        if r.get('event') == 'RUN_START':
            cur_rs = r
        gov_run[i] = cur_rs

    if pending_review is not None:
        rev = pending_review
        if 'ticket' in rev and not _json_id_eq(rev.get('ticket'), ticket):
            return None, f'REVIEW ticket {rev.get("ticket")!r} does not match ticket {ticket!r}'
        review_rs = latest_rs
        prefix_len = len(row_list)
    else:
        rev_idx = None
        for i in range(len(row_list) - 1, -1, -1):
            r = row_list[i]
            if (
                r.get('event') == 'REVIEW'
                and _json_id_eq(r.get('ticket'), ticket)
                and sha_eq(r.get('candidate_sha'), cand_norm)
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

    harness = (review_rs.get('harness') or '').strip()
    lead_model = (review_rs.get('lead_model') or '').strip()
    if harness not in VALID_HARNESSES or not lead_model:
        return None, f'RUN_START has invalid harness={harness!r} or missing lead_model'
    lead_family = infer_family(lead_model)

    raw_verdict = rev.get('verdict')
    verdict = (raw_verdict or '').strip().upper()
    if verdict not in ('APPROVED', 'REWORK'):
        return None, f'REVIEW verdict must be APPROVED or REWORK (got {raw_verdict!r})'
    if pending_review is None and verdict != 'APPROVED':
        return None, f'latest REVIEW for ticket {ticket!r} at {cand_norm[:12]} is {verdict!r}, not APPROVED'

    # Locate all same-ticket writer RECEIPT rows matching candidate_sha with a strictly preceding same-ticket DISPATCH.
    writer_pairs = []
    for ri in range(prefix_len):
        if gov_run[ri] is None:
            continue
        r = row_list[ri]
        if r.get('event') != 'RECEIPT':
            continue
        if not _json_id_eq(r.get('ticket'), ticket) or not sha_eq(r.get('worker_sha'), cand_norm):
            continue
        wtid = r.get('task_id')
        disp = None
        disp_idx = None
        for di in range(ri - 1, -1, -1):
            if gov_run[di] is None:
                break
            d = row_list[di]
            if (
                d.get('event') == 'DISPATCH'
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
        dm_fam = _model_field(w_disp)
        rm_fam = _model_field(w_rcpt)
        if dm_fam is None and rm_fam is None:
            return None, f'writer DISPATCH {w_disp.get("task_id")!r} missing model'
        if dm_fam is not None:
            writer_fams.add(dm_fam)
        if rm_fam is not None:
            writer_fams.add(rm_fam)
        chain_runs.append(gov_run[di])
        chain_runs.append(gov_run[ri])

    writer_disp, writer_rcpt = writer_pairs[0][1], writer_pairs[0][3]
    earliest_dm_fam = _model_field(writer_disp)
    earliest_rm_fam = _model_field(writer_rcpt)
    author_family = earliest_rm_fam if earliest_rm_fam is not None else earliest_dm_fam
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
            r.get('event') == 'REVIEW'
            and _json_id_eq(r.get('ticket'), ticket)
            and (r.get('verdict') or '').strip().upper() == 'REWORK'
            for r in full_prefix_rows
        ):
            return None, f'lead_fast_path is forbidden for ticket {ticket!r} after a prior REWORK'
        if any(
            r.get('event') == 'REVIEW'
            and _json_id_eq(r.get('ticket'), ticket)
            and sha_eq(r.get('candidate_sha'), cand_norm)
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
        if not raw_rtid or not raw_rtid.strip():
            return None, 'REVIEW requires non-empty string task_id pointing to a read-only review DISPATCH'
        rtid = raw_rtid
        if any(
            r.get('event') == 'REVIEW'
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
            if d.get('event') == 'DISPATCH' and _json_id_eq(d.get('task_id'), rtid):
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
            if r.get('event') == 'RECEIPT' and _json_id_eq(r.get('task_id'), rtid):
                rev_rcpt = r
                rev_rcpt_idx = ri
                break
        if rev_rcpt is None or not _json_id_eq(rev_rcpt.get('ticket'), ticket):
            return None, f'REVIEW task_id {rtid!r} missing matching post-DISPATCH same-ticket RECEIPT'
        raw_status = rev_rcpt.get('status')
        st_tok = ((raw_status or '').strip().split() or [''])[0].upper()
        if pending_review is not None:
            if st_tok != verdict:
                return None, f'REVIEW {verdict} requires reviewer RECEIPT status={verdict} (got {raw_status!r})'
        elif verdict == 'APPROVED' and st_tok != 'APPROVED':
            return None, f'REVIEW APPROVED requires reviewer RECEIPT status=APPROVED (got {raw_status!r})'
        chain_runs.append(gov_run[rev_disp_idx])
        chain_runs.append(gov_run[rev_rcpt_idx])
        chain_all_full = all(_run_is_full(rs) for rs in chain_runs)
        rd_fam = _model_field(rev_disp)
        rr_fam = _model_field(rev_rcpt)
        reviewer_family = rr_fam if rr_fam is not None else (rd_fam if rd_fam is not None else 'unknown')
        rev_fams = set()
        if rd_fam is not None:
            rev_fams.add(rd_fam)
        if rr_fam is not None:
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


def rework_units(rows, ticket):
    """Return (units, spare_grants) for ticket in its current post-PROMOTE window."""
    if not isinstance(ticket, str):
        return 0, 0
    writer_tasks, candidates, latest_verdict = set(), set(), {}
    has_receipt = False
    units = spare = 0
    for r in rows:
        ev = r.get('event') if isinstance(r, dict) else None
        if not isinstance(ev, str) or (ev in _CHAIN_EVENTS and find_malformed_field(r)[0] is not None):
            continue
        if ev == 'PROMOTE':
            shas = [r.get('candidate_sha')] + (list(r['tickets'].values()) if isinstance(r.get('tickets'), dict) else [])
            if candidates and any(isinstance(v, str) and v.strip().lower() in candidates for v in shas):
                writer_tasks, candidates, latest_verdict = set(), set(), {}
                has_receipt = False
                units = spare = 0
        elif r.get('ticket') == ticket:
            if ev == 'DISPATCH':
                rk = role_kind(r.get('role'))
                if rk == 'writer' and r.get('task_id'):
                    writer_tasks.add(r['task_id'])
                if (rk == 'writer' and has_receipt) or (rk == 'review' and latest_verdict.get((r.get('review_sha') or '').strip().lower()) == 'REWORK'):
                    if units >= REWORK_BUDGET and spare:
                        spare -= 1
                    units += 1
            elif ev == 'RECEIPT' and r.get('task_id') in writer_tasks:
                has_receipt = True
                wsha = (r.get('worker_sha') or '').strip().lower()
                if wsha:
                    candidates.add(wsha)
            elif ev == 'REVIEW':
                csha = (r.get('candidate_sha') or '').strip().lower()
                if csha:
                    latest_verdict[csha] = (r.get('verdict') or '').strip().upper()
            elif ev == 'USER_DECISION':
                act, dec = r.get('action'), r.get('decision')
                if isinstance(act, str) and act.strip().lower() == 'rework-past-cap' and isinstance(dec, str) and dec.strip().upper() in POS_DECISIONS:
                    spare += 1
    return units, spare
