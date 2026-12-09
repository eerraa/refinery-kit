#!/usr/bin/env python3
"""Enforced Refinery control-plane state: QUEUE.json, MERGE_LEDGER.jsonl."""
import json
import os

from _fs import fail, file_lock, now, sync_directory, warn, write_json
from _review import (
    FULL_HARNESSES,
    READ_ONLY_ROLES,
    REVIEW_RECEIPT_STATUSES,
    VALID_HARNESSES,
    _json_id_eq,
    find_malformed_field,
    is_full_sha,
    resolve_review,
    role_kind,
    sha_eq,
)
from _roster import model_family, run_roster

CONTROL_PLANE_ID = 'refinery'
SCHEMA_VERSION = 1
EVENTS = frozenset((
    'RUN_START', 'DISPATCH', 'RECEIPT', 'REVIEW', 'PROMOTE',
    'DECISION', 'USER_DECISION', 'BLOCKED',
))
NEEDS = {
    'RUN_START': ('harness', 'lead_model'),
    'DISPATCH': ('ticket', 'task_id', 'role', 'model', 'slot'),
    'RECEIPT': ('ticket', 'task_id', 'status'),
    'REVIEW': ('ticket', 'candidate_sha', 'verdict'),
    'PROMOTE': ('candidate_sha', 'expected_head', 'target_branch'),
    'DECISION': ('what',),
    'USER_DECISION': ('what',),
    'BLOCKED': ('ticket', 'reason'),
}
RESERVED_EVENT_KEYS = frozenset(('event', 'ts'))


def locked(state_dir, timeout=30.0):
    return file_lock(os.path.join(state_dir, '.cp.lock'), timeout=timeout)


def validate_queue_obj(q, path='QUEUE.json'):
    """Enforce single canonical Refinery v1 queue schema on every read/write."""
    if not isinstance(q, dict):
        fail(f'{path} must be a JSON object')
    if q.get('control_plane') != CONTROL_PLANE_ID:
        fail(f"{path} is not a Refinery queue (control_plane={q.get('control_plane')!r}; expected 'refinery')")
    sv = q.get('schema_version')
    if type(sv) is not int or sv != SCHEMA_VERSION:
        fail(f'{path} unsupported schema_version={sv!r} (expected integer 1)')
    if not isinstance(q.get('slots'), dict):
        fail(f'{path} missing required slots map')
    seen_low = {}
    for k in q['slots']:
        low = str(k).lower()
        if low in seen_low:
            fail(f'{path} has case-colliding slot keys {seen_low[low]!r} and {k!r}')
        seen_low[low] = k
    return q


def load_queue_unlocked(state_dir):
    path = os.path.join(state_dir, 'QUEUE.json')
    if not os.path.isfile(path):
        fail(f'missing {path}; run slots.py init first')
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except ValueError as e:
        fail(f'corrupt {path}: {e}')
    validate_queue_obj(data, path=path)
    return path, data


def load_queue(state_dir):
    with locked(state_dir):
        return load_queue_unlocked(state_dir)


def init_queue_unlocked(state_dir, allow_existing=False, *, sync_ledger=False):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, 'QUEUE.json')
    if os.path.exists(path):
        if not allow_existing:
            fail(f'{path} already exists; refusing to overwrite')
        _, existing = load_queue_unlocked(state_dir)
        return path, existing
    q = {
        'control_plane': CONTROL_PLANE_ID,
        'schema_version': SCHEMA_VERSION,
        'slots': {},
    }
    write_json(path, q)
    ledger = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if not os.path.exists(ledger):
        with open(ledger, 'a', encoding='utf-8'):
            pass
        if sync_ledger:
            sync_directory(state_dir)
    return path, q


def _torn_ledger_tail(path):
    """Return the byte offset, bytes and error for an invalid unterminated last line."""
    if not os.path.isfile(path):
        return None
    with open(path, 'rb') as f:
        end = f.seek(0, os.SEEK_END)
        offset = end
        while offset:
            start = max(0, offset - 4096)
            f.seek(start)
            block = f.read(offset - start)
            boundary = max(block.rfind(b'\r'), block.rfind(b'\n'))
            if boundary >= 0:
                offset = start + boundary + 1
                break
            offset = start
        if offset == end:
            return None
        f.seek(offset)
        tail = f.read()
    try:
        json.loads(tail.decode('utf-8'))
    except ValueError as e:
        return offset, tail, e
    return None


def _torn_ledger_message(path):
    return f'torn last line in {path}; run check.py --reconcile'


def torn_ledger_error(state_dir):
    path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if _torn_ledger_tail(path) is not None:
        return _torn_ledger_message(path)
    return None


def reconcile_torn_ledger_unlocked(state_dir):
    path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    torn = _torn_ledger_tail(path)
    if torn is None:
        return None
    offset, tail, _ = torn
    archive = os.path.join(state_dir, 'MERGE_LEDGER.torn')
    with open(archive, 'ab') as f:
        f.write(tail + b'\n')
        f.flush()
        os.fsync(f.fileno())
    with open(path, 'r+b') as f:
        f.truncate(offset)
        os.fsync(f.fileno())
    return path, archive


def iter_ledger_unlocked(state_dir):
    path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if not os.path.isfile(path):
        return []
    rows = []
    try:
        with open(path, encoding='utf-8') as f:
            for i, line in enumerate(f, 1):
                complete = line.endswith('\n')
                s = line.strip() if complete else line
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except ValueError as e:
                    if not complete:
                        fail(_torn_ledger_message(path))
                    fail(f'corrupt JSONL in {path}:{i}: {e}')
                if not isinstance(obj, dict):
                    fail(f'non-object JSONL row in {path}:{i}')
                rows.append(obj)
    except UnicodeDecodeError:
        # TextIO may decode the last line before yielding any of the preceding lines.
        torn = _torn_ledger_tail(path)
        if torn is not None and isinstance(torn[2], UnicodeDecodeError):
            fail(_torn_ledger_message(path))
        raise
    return rows


def find_lease(q, slot_name):
    """Return (canonical_name, lease_dict, exact_match) from q['slots']."""
    slots = q.get('slots') or {}
    if slot_name in slots:
        return slot_name, slots[slot_name], True
    low = slot_name.lower()
    for k, v in slots.items():
        if k.lower() == low:
            return k, v, False
    return slot_name, None, True


def parse_fields(items):
    fields = []
    for item in items:
        if ':=' in item:
            k, v = item.split(':=', 1)
            try:
                val = json.loads(v)
            except ValueError as e:
                fail(f'invalid JSON for {k}:= {e}')
        elif '=' in item:
            k, val = item.split('=', 1)
        else:
            fail(f'expected key=val or key:=json, got {item!r}')
        k = k.strip()
        if not k:
            fail(f'empty field key in {item!r}')
        fields.append((k, val))
    return fields


def put(obj, key, val):
    parts = key.split('.')
    cur = obj
    for p in parts[:-1]:
        if p not in cur or not isinstance(cur[p], dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = val


def is_readonly_slot(slot_val):
    s = str(slot_val or '').strip().lower()
    return (not s) or s == 'none' or s.endswith('-readonly')


def append_event_locked(state_dir, event, fields):
    """Append a ledger event under the state lock (.cp.lock)."""
    with locked(state_dir):
        return append_event_unlocked(state_dir, event, fields, _internal=False)


def append_event_unlocked(state_dir, event, fields, _internal=False, *, dispatch_family=None):
    ev = str(event or '').strip().upper()
    if ev not in EVENTS:
        fail(f"unknown event {event!r}; valid events: {', '.join(sorted(EVENTS))}")
    for k, _ in fields:
        if k.split('.')[0] in RESERVED_EVENT_KEYS:
            fail(f"field {k!r} is reserved; 'event' and 'ts' are set automatically")

    rec = {'ts': now(), 'event': ev}
    for k, v in fields:
        put(rec, k, v)
    bad_field, bad_kind = find_malformed_field(rec)
    if bad_field is not None:
        if bad_kind == 'text':
            fail(f'{ev} field {bad_field!r} must be text (use {bad_field}=value)')
        fail(f'{ev} field {bad_field!r} must be a JSON boolean (use {bad_field}:=true or {bad_field}:=false)')
    missing = [k for k in NEEDS.get(ev, ()) if not rec.get(k)]
    if missing:
        fail(f"{ev} requires {', '.join(missing)}")

    # Always require valid enforced QUEUE.json before appending any event.
    q_path, q = load_queue_unlocked(state_dir)
    if ev == 'PROMOTE' and not _internal:
        fail('PROMOTE event is reserved; use slots.py promote')

    rows = iter_ledger_unlocked(state_dir)
    freed = []
    q_dirty = False

    if ev == 'RUN_START':
        harness = str(rec['harness']).strip()
        lead_model = str(rec['lead_model']).strip()
        if harness not in VALID_HARNESSES:
            fail(f"RUN_START harness must be one of {sorted(VALID_HARNESSES)} (got {harness!r})")
        rec['harness'] = harness
        rec['lead_model'] = lead_model
        if harness in FULL_HARNESSES:
            rec['lead_family'], single_family = run_roster(lead_model)
            rec['review_mode'] = 'one-family' if single_family else 'cross-family'
        else:
            rec['lead_family'] = model_family(lead_model)
            rec['review_mode'] = 'one-family'

    elif ev == 'DISPATCH':
        eff_role = rec['role']
        eff_slot = str(rec['slot']).strip()
        if role_kind(eff_role) == 'review' and not is_full_sha(rec.get('review_sha')):
            fail('review DISPATCH requires full 40-hex review_sha')
        is_ro = role_kind(eff_role) in READ_ONLY_ROLES or is_readonly_slot(eff_slot) or bool(rec.get('read_only'))
        if not is_ro:
            cname, lease, exact = find_lease(q, eff_slot)
            if lease is None or not exact:
                warn(f"DISPATCH targets unknown/case-mismatched writer slot {eff_slot!r}")
            elif lease.get('status') not in ('IN_PROGRESS', 'PINNED') or lease.get('ticket_id') != rec['ticket']:
                warn(f"DISPATCH targets writer slot {cname!r} without an active lease held for ticket {rec['ticket']!r}")
            elif lease.get('status') == 'IN_PROGRESS':
                # Auto-bind task_id on PREPARED lease during writer DISPATCH.
                prev_tid = lease.get('task_id')
                # A handover names the task it replaces and takes over that task's lease.
                if prev_tid and prev_tid != rec['task_id'] and rec.get('replaces') != prev_tid:
                    fail(f"slot {cname!r} already bound to task_id {prev_tid!r}; release before re-dispatch")
                lease['task_id'] = rec['task_id']
                lease['dispatch_state'] = 'DISPATCHED'
                if role_kind(eff_role) == 'writer' and is_full_sha(lease.get('base_sha')):
                    rec['base_sha'] = lease['base_sha']
                q_dirty = True

    elif ev == 'RECEIPT':
        disp = None
        for r in reversed(rows):
            if r.get('event') == 'DISPATCH' and r.get('task_id') == rec['task_id']:
                disp = r
                break
        if disp is None:
            warn(f"RECEIPT task_id {rec['task_id']!r} has no prior DISPATCH")
        elif disp.get('ticket') != rec['ticket']:
            warn(f"RECEIPT ticket {rec['ticket']!r} differs from DISPATCH ticket {disp.get('ticket')!r}")
        d1_disp = None
        for r in reversed(rows):
            if (
                r.get('event') == 'DISPATCH'
                and _json_id_eq(r.get('task_id'), rec['task_id'])
                and _json_id_eq(r.get('ticket'), rec['ticket'])
            ):
                d1_disp = r
                break
        if d1_disp is not None and role_kind(d1_disp.get('role')) == 'review':
            st_tok = (str(rec.get('status') or '').strip().split() or [''])[0].upper()
            if st_tok not in REVIEW_RECEIPT_STATUSES:
                allowed = ', '.join(REVIEW_RECEIPT_STATUSES)
                fail(f"review RECEIPT status must start with one of {allowed} (got {rec.get('status')!r})")
            if 'review_sha' in rec:
                if not sha_eq(rec.get('review_sha'), d1_disp.get('review_sha')):
                    fail(
                        f"review RECEIPT review_sha {rec.get('review_sha')!r} does not match "
                        f"DISPATCH review_sha {d1_disp.get('review_sha')!r}"
                    )
        # Auto-release matching writer IN_PROGRESS lease (never releases PINNED or read-only dispatches).
        is_ro_disp = disp is not None and (
            role_kind(disp.get('role')) in READ_ONLY_ROLES
            or is_readonly_slot(disp.get('slot'))
            or bool(disp.get('read_only'))
        )
        if not is_ro_disp:
            for sname, lease in q['slots'].items():
                if (
                    isinstance(lease, dict)
                    and lease.get('status') == 'IN_PROGRESS'
                    and lease.get('task_id') == rec['task_id']
                    and lease.get('ticket_id') == rec['ticket']
                ):
                    lease.update({'status': 'IDLE', 'reason': f"receipt {rec['ticket']} {rec['status']}"})
                    for k in ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch'):
                        lease.pop(k, None)
                    freed.append(sname)
                    q_dirty = True

    elif ev == 'REVIEW':
        info, err = resolve_review(rows, rec['ticket'], rec['candidate_sha'], pending_review=rec, require_full_independence=True)
        if err:
            fail(f'REVIEW refused: {err}')
        rec['candidate_sha'] = info['candidate_sha']
        rec['verdict'] = info['verdict']
        rec['author_family'] = info['author_family']
        if len(info['author_families']) > 1:
            rec['author_families'] = info['author_families']
        else:
            rec.pop('author_families', None)
        rec['reviewer_family'] = info['reviewer_family']
        rec['family_independent'] = info['family_independent']

    if ev in ('DISPATCH', 'RECEIPT'):
        model = rec.get('model')
        if isinstance(model, str) and model.strip():
            # Cross-family review already read the roster for its admission check.
            if ev == 'DISPATCH' and dispatch_family is not None:
                rec['family'] = dispatch_family
            else:
                rec['family'] = model_family(model)
        else:
            rec.pop('family', None)

    if q_dirty and ev == 'DISPATCH':
        write_json(q_path, q)

    ledger_path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    prefix = ''
    ledger_exists = os.path.exists(ledger_path)
    if ledger_exists and os.path.getsize(ledger_path) > 0:
        with open(ledger_path, 'rb') as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b'\n':
                prefix = '\n'
    with open(ledger_path, 'a', encoding='utf-8', newline='\n') as f:
        f.write(prefix + json.dumps(rec, ensure_ascii=False) + '\n')
        f.flush()
        os.fsync(f.fileno())
    if not ledger_exists:
        sync_directory(state_dir)
    if freed:
        # Keep the lease available for retry until the receipt is durable.
        write_json(q_path, q)
    return rec, freed
