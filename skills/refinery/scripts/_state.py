#!/usr/bin/env python3
"""Enforced Refinery control-plane state: QUEUE.json, QUEUE.archive.json, details/, MERGE_LEDGER.jsonl."""
import json
import os
import re

from _fs import assert_no_reparse_walk, fail, file_lock, file_stat_sig, now, warn, write_json
from _review import (
    FULL_HARNESSES,
    READ_ONLY_ROLES,
    REVIEW_RECEIPT_STATUSES,
    REWORK_BUDGET,
    VALID_HARNESSES,
    _json_id_eq,
    find_malformed_field,
    infer_family,
    is_full_sha,
    resolve_review,
    rework_units,
    role_kind,
    sha_eq,
)

CONTROL_PLANE_ID = 'refinery'
SCHEMA_VERSION = 1
LEASES = ('IDLE', 'IN_PROGRESS', 'PINNED')
DEFAULT_ARCHIVE_STATUSES = (
    'DONE', 'PROMOTED', 'CANCELLED', 'CLOSED', 'SUPERSEDED',
    'MERGED', 'ARCHIVED', 'COMPLETED', 'DROPPED', 'OBSOLETE', 'FINISHED',
)
EVENTS = frozenset((
    'RUN_START', 'DISPATCH', 'RECEIPT', 'REVIEW', 'PROMOTE',
    'DECISION', 'USER_DECISION', 'BLOCKED', 'ESCALATION', 'SLOT_RESET', 'CORRECTION',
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
    'ESCALATION': ('ticket', 'reason'),
    'SLOT_RESET': ('slot', 'reason'),
    'CORRECTION': ('what',),
}
RESERVED_QUEUE_KEYS = frozenset(('control_plane', 'schema_version', 'integration_head', 'slots', 'tickets'))
RESERVED_EVENT_KEYS = frozenset(('event', 'ts'))
TICKET_FIELDS = (
    'id', 'title', 'status', 'base_sha', 'worker_sha', 'approved_sha',
    'slot', 'branch', 'depends_on', 'blocked_by', 'detail', 'next',
)
_RELEASE_ON_HINT = re.compile(r'\b(verdict|approval|approved|decision|merge|promote|done|pass|complete|owner)\b', re.I)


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
    if not isinstance(q.get('tickets'), list):
        fail(f'{path} missing required tickets list')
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
    return path, data, file_stat_sig(path)


def load_queue(state_dir):
    with locked(state_dir):
        return load_queue_unlocked(state_dir)


def init_queue_unlocked(state_dir, allow_existing=False):
    os.makedirs(state_dir, exist_ok=True)
    path = os.path.join(state_dir, 'QUEUE.json')
    if os.path.exists(path):
        if not allow_existing:
            fail(f'{path} already exists; refusing to overwrite')
        _, existing, _ = load_queue_unlocked(state_dir)
        return path, existing
    q = {
        'control_plane': CONTROL_PLANE_ID,
        'schema_version': SCHEMA_VERSION,
        'integration_head': None,
        'slots': {},
        'tickets': [],
    }
    write_json(path, q)
    ledger = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if not os.path.exists(ledger):
        with open(ledger, 'a', encoding='utf-8'):
            pass
    return path, q


def load_archive_unlocked(state_dir):
    path = os.path.join(state_dir, 'QUEUE.archive.json')
    if not os.path.exists(path):
        return path, {'schema_version': SCHEMA_VERSION, 'tickets': []}, None
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except ValueError as e:
        fail(f'corrupt {path}: {e}')
    if not isinstance(data, dict) or not isinstance(data.get('tickets'), list):
        fail(f'{path} must be a JSON object with a tickets list')
    return path, data, file_stat_sig(path)


def iter_ledger_unlocked(state_dir):
    path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    if not os.path.isfile(path):
        return []
    rows = []
    with open(path, encoding='utf-8') as f:
        for i, line in enumerate(f, 1):
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except ValueError as e:
                fail(f'corrupt JSONL in {path}:{i}: {e}')
            if not isinstance(obj, dict):
                fail(f'non-object JSONL row in {path}:{i}')
            rows.append(obj)
    return rows


def find_ticket(q, tid):
    for t in q.get('tickets', []):
        if isinstance(t, dict) and t.get('id') == tid:
            return t
    return None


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


def active_lease_tickets(q):
    held = set()
    for lease in (q.get('slots') or {}).values():
        if isinstance(lease, dict) and lease.get('status') in ('IN_PROGRESS', 'PINNED') and lease.get('ticket_id'):
            held.add(lease['ticket_id'])
    return held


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
    """Acquire locks in strict hierarchy (.gate.lock -> .cp.lock) and append a ledger event."""
    ev = str(event or '').strip().upper()
    if ev in ('REVIEW', 'USER_DECISION', 'RUN_START'):
        glock = file_lock(os.path.join(state_dir, '.gate.lock'), timeout=0.5)
        try:
            glock.__enter__()
        except SystemExit:
            fail(f'refused: cannot record {ev} while slots.py gate is running; retry after the gate completes')
        try:
            with locked(state_dir):
                return append_event_unlocked(state_dir, event, fields, _internal=False)
        finally:
            glock.__exit__(None, None, None)
    with locked(state_dir):
        return append_event_unlocked(state_dir, event, fields, _internal=False)


def append_event_unlocked(state_dir, event, fields, _internal=False):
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
    q_path, q, q_seen = load_queue_unlocked(state_dir)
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
        rec['lead_family'] = infer_family(lead_model)

    elif ev == 'DISPATCH':
        eff_role = rec['role']
        eff_slot = str(rec['slot']).strip()
        if role_kind(eff_role) == 'review' and not is_full_sha(rec.get('review_sha')):
            fail('review DISPATCH requires full 40-hex review_sha')
        units, spare = rework_units(rows, rec['ticket'])
        if units >= REWORK_BUDGET and not spare and rework_units(rows + [rec], rec['ticket'])[0] > units:
            t = rec['ticket']
            fail(f"DISPATCH refused: ticket {t!r} has {units} rework units recorded (budget {REWORK_BUDGET}) with no unused owner decision; cancel any run already launched for the refused DISPATCH, then split the open part off into a new ticket or record the owner's decision (one decision allows one more unit): event USER_DECISION ticket={t} decision=APPROVE action=rework-past-cap what=\"<the owner's words>\"")
        is_ro = role_kind(eff_role) in READ_ONLY_ROLES or is_readonly_slot(eff_slot) or bool(rec.get('read_only'))
        if not is_ro:
            cname, lease, exact = find_lease(q, eff_slot)
            if lease is None or not exact:
                warn(f"DISPATCH targets unknown/case-mismatched writer slot {eff_slot!r}")
            elif lease.get('status') not in ('IN_PROGRESS', 'PINNED') or lease.get('ticket_id') != rec['ticket']:
                warn(f"DISPATCH targets writer slot {cname!r} without an active lease held for ticket {rec['ticket']!r}")
            elif lease.get('status') == 'IN_PROGRESS':
                # Auto-bind task_id on PREPARED lease so Lead needs no separate cp.py set slot:... call.
                prev_tid = lease.get('task_id')
                if prev_tid and prev_tid != rec['task_id']:
                    fail(f"slot {cname!r} already bound to task_id {prev_tid!r}; release before re-dispatch")
                lease['task_id'] = rec['task_id']
                lease['dispatch_state'] = 'DISPATCHED'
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

    if q_dirty:
        write_json(q_path, q, backup=True, expect=q_seen)

    ledger_path = os.path.join(state_dir, 'MERGE_LEDGER.jsonl')
    prefix = ''
    if os.path.exists(ledger_path) and os.path.getsize(ledger_path) > 0:
        with open(ledger_path, 'rb') as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b'\n':
                prefix = '\n'
    with open(ledger_path, 'a', encoding='utf-8', newline='\n') as f:
        f.write(prefix + json.dumps(rec, ensure_ascii=False) + '\n')
    return rec, freed


def update_queue_unlocked(state_dir, cmd, target, fields, _internal=False):
    q_path, q, seen = load_queue_unlocked(state_dir)
    is_slot = target.startswith('slot:')

    if target == 'queue':
        if cmd != 'set':
            fail('use set queue ...')
        for k, _ in fields:
            if k.split('.')[0] in RESERVED_QUEUE_KEYS:
                fail(f"field {k!r} is reserved on queue; use slots.py or slot:/ticket commands")
        obj = q
    elif cmd == 'add':
        if is_slot:
            fail('slots are managed via slots.py init / set slot:<name>')
        if find_ticket(q, target):
            fail(f'ticket {target} already exists; use set')
        _, arch, _ = load_archive_unlocked(state_dir)
        if find_ticket(arch, target):
            fail(f'ticket {target} already exists in QUEUE.archive.json; choose a new ticket id')
        for k, _ in fields:
            if k.split('.')[0] == 'id':
                fail('ticket id cannot be overwritten')
        obj = {k: ([] if k in ('depends_on', 'blocked_by') else None) for k in TICKET_FIELDS}
        obj['id'] = target
        q['tickets'].append(obj)
    elif is_slot:
        sname = target[5:]
        if not sname:
            fail('slot name cannot be empty')
        cname, obj, exact = find_lease(q, sname)
        if obj is not None and not exact:
            fail(f"slot {sname!r} collides in case with {cname!r}; use {cname!r}")
        if obj is None:
            obj = q['slots'].setdefault(sname, {})
        prev_status = obj.get('status')
        prev_ticket = obj.get('ticket_id')
        prev_task = obj.get('task_id')
    else:
        for k, _ in fields:
            if k.split('.')[0] == 'id':
                fail('ticket id cannot be overwritten')
        obj = find_ticket(q, target)
        if obj is None:
            fail(f'no ticket {target}; use add')

    if is_slot:
        for k, _ in fields:
            if k.split('.')[0] in ('base_sha', 'branch'):
                fail(f"slot field {k!r} is owned by slots.py prepare")
        preview = dict(obj)
        for k, v in fields:
            put(preview, k, v)
        new_st = preview.get('status')
        if new_st not in LEASES:
            fail(f"lease status must be one of {', '.join(LEASES)}")
        if not _internal and new_st == 'IN_PROGRESS' and prev_status in (None, 'IDLE', 'PINNED'):
            fail(f"refused direct {prev_status or 'NEW'} -> IN_PROGRESS via cp.py set; use slots.py prepare --reserve")
        if prev_status in ('IN_PROGRESS', 'PINNED') and new_st in ('IN_PROGRESS', 'PINNED'):
            if prev_ticket and preview.get('ticket_id') and preview['ticket_id'] != prev_ticket:
                fail(f"slot {target[5:]!r} is {prev_status} for {prev_ticket!r}; set status=IDLE first")
            if prev_task and preview.get('task_id') and preview['task_id'] != prev_task:
                fail(f"slot {target[5:]!r} is {prev_status} with task_id {prev_task!r}; set status=IDLE first")

    for k, v in fields:
        put(obj, k, v)

    if is_slot:
        st = obj.get('status')
        set_keys = {k.split('.')[0] for k, _ in fields}
        if 'release_on' in set_keys and obj.get('release_on') and not _RELEASE_ON_HINT.search(str(obj['release_on'])):
            warn(f"release_on {obj['release_on']!r} should name a concrete release trigger")
        if st == 'PINNED':
            if prev_status != 'PINNED' and 'pinned_at' not in set_keys:
                obj['pinned_at'] = now()
        else:
            if 'pinned_at' not in set_keys:
                obj.pop('pinned_at', None)
            if st == 'IDLE':
                for k in ('release_on', 'task_id', 'dispatch_state', 'reservation_id', 'base_sha', 'branch'):
                    if k not in set_keys:
                        obj.pop(k, None)
    write_json(q_path, q, backup=True, expect=seen)
    return q


def update_detail(state_dir, ticket_id, fields):
    with locked(state_dir):
        _, q, _ = load_queue_unlocked(state_dir)
        t = find_ticket(q, ticket_id)
        if t is None or not t.get('detail'):
            fail(f'ticket {ticket_id} has no detail file')
        rel_detail = str(t['detail']).split('#')[0]
        if os.path.isabs(rel_detail):
            fail(f"detail path {t['detail']!r} must be relative under details/")
        parts = [p for p in rel_detail.replace('\\', '/').split('/') if p not in ('', '.')]
        if '..' in parts:
            fail(f"detail path {t['detail']!r} escapes control-plane directory")
        if len(parts) < 2 or parts[0].lower() != 'details':
            fail(f"detail path {t['detail']!r} must reside under details/")
        real_d = os.path.realpath(state_dir)
        path = assert_no_reparse_walk(real_d, parts, label=f"detail path {t['detail']!r}")
        details_root = os.path.realpath(os.path.join(real_d, 'details'))
        real_p = os.path.realpath(path)
        try:
            in_details = os.path.commonpath([details_root, real_p]) == details_root and real_p != details_root
        except ValueError:
            in_details = False
        if not in_details:
            fail(f"detail path {t['detail']!r} must reside under details/")
        if not path.endswith('.json'):
            fail(f"{t['detail']} is not a JSON detail file")
        data = {}
        if os.path.exists(path):
            with open(path, encoding='utf-8') as f:
                data = json.load(f)
        for k, v in fields:
            put(data, k, v)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        write_json(path, data)
        return os.path.relpath(path, state_dir)


def _status_matches(ticket_status, wanted):
    st = str(ticket_status or '').strip()
    if not st:
        return False
    first = st.split()[0]
    return any(st == w or first == w or st.startswith(w + ' ') for w in wanted)


def archive_tickets(state_dir, statuses=None, ids=None, dry_run=False):
    statuses = list(statuses or ([] if ids else DEFAULT_ARCHIVE_STATUSES))
    ids = list(ids or [])
    id_set = set(ids)
    with locked(state_dir):
        q_path, q, q_seen = load_queue_unlocked(state_dir)
        tickets = q['tickets']
        present = {t.get('id') for t in tickets}
        missing = [tid for tid in ids if tid not in present]
        if missing:
            fail(f"ticket(s) not found in QUEUE.json: {', '.join(missing)}")
        held = active_lease_tickets(q)
        held_explicit = [tid for tid in ids if tid in held]
        if held_explicit:
            fail(f"cannot archive ticket(s) held by active slot lease: {', '.join(held_explicit)}")
        chosen, kept, skipped_held = [], [], []
        for t in tickets:
            tid = t.get('id')
            matched = (tid in id_set) or (bool(statuses) and _status_matches(t.get('status'), statuses))
            if matched and tid in held:
                skipped_held.append(str(tid))
                kept.append(t)
            elif matched:
                chosen.append(t)
            else:
                kept.append(t)
        if dry_run or not chosen:
            return chosen, skipped_held, []
        a_path, arch, a_seen = load_archive_unlocked(state_dir)
        arch_by_id = {t.get('id'): t for t in arch['tickets'] if isinstance(t, dict)}
        to_append, deduped = [], []
        for t in chosen:
            tid = t.get('id')
            if tid in arch_by_id:
                if arch_by_id[tid] == t:
                    deduped.append(str(tid))
                else:
                    fail(f'archive conflict: ticket {tid!r} already in QUEUE.archive.json with different payload')
            else:
                to_append.append(t)
                arch_by_id[tid] = t
        if to_append:
            arch['tickets'].extend(to_append)
            write_json(a_path, arch, backup=True, expect=a_seen)
        q['tickets'] = kept
        write_json(q_path, q, backup=True, expect=q_seen)
        return chosen, skipped_held, deduped
