#!/usr/bin/env python3
"""Refinery control-plane CLI (enforced v1 schema).

  cp.py DIR init
  cp.py DIR show [all | TICKET | slot:NAME]
  cp.py DIR add TICKET [k=v | k:=json ...]
  cp.py DIR set (TICKET | slot:NAME | queue) k=v [k:=json ...]
  cp.py DIR detail TICKET k=v [k:=json ...]
  cp.py DIR event EVENT [k=v | k:=json ...]
  cp.py DIR archive [--status S ...] [--id T ...] [--dry-run]
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _fs import fail  # noqa: E402
from _state import (  # noqa: E402
    DEFAULT_ARCHIVE_STATUSES,
    append_event_locked,
    archive_tickets,
    find_lease,
    find_ticket,
    init_queue_unlocked,
    load_queue,
    locked,
    parse_fields,
    update_detail,
    update_queue_unlocked,
)


def _show(q, rest):
    if rest and rest[0] != 'all':
        target = rest[0]
        if target.startswith('slot:'):
            cname, lease, exact = find_lease(q, target[5:])
            if lease is None or not exact:
                fail(f'no slot {target[5:]!r}')
            print(json.dumps({cname: lease}, indent=2, ensure_ascii=False))
            return
        t = find_ticket(q, target)
        if t is None:
            fail(f'no ticket {target!r}')
        print(json.dumps(t, indent=2, ensure_ascii=False))
        return

    show_all = bool(rest and rest[0] == 'all')
    print(f"control_plane {q['control_plane']} schema_version {q['schema_version']}")
    if q.get('integration_head'):
        print(f"integration_head {str(q['integration_head'])[:12]}")
    for name, lease in q['slots'].items():
        st = lease.get('status', '?')
        tid = lease.get('ticket_id') or ''
        reason = lease.get('reason') or ''
        print(f'slot {name}: {st} {tid} {reason}'.rstrip())
    for t in q['tickets']:
        st = str(t.get('status') or '')
        first = (st.split() or [''])[0]
        if not show_all and first in DEFAULT_ARCHIVE_STATUSES:
            continue
        sha = str(t.get('approved_sha') or t.get('worker_sha') or '')[:12]
        print(f"  {t.get('id')}: {st} {sha} {t.get('title') or ''}".rstrip())


def _parse_archive_args(rest):
    statuses, ids, dry_run = [], [], False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == '--dry-run':
            dry_run = True
            i += 1
        elif arg in ('--status', '--id'):
            bucket = statuses if arg == '--status' else ids
            i += 1
            if i >= len(rest) or rest[i].startswith('--'):
                fail(f'{arg} needs at least one value')
            while i < len(rest) and not rest[i].startswith('--'):
                bucket.append(rest[i])
                i += 1
        else:
            fail(f'unknown archive option {arg!r}')
    return statuses, ids, dry_run


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2:
        fail('usage: cp.py DIR (init|show|add|set|detail|event|archive) ...')
    d, cmd, rest = argv[0], argv[1], argv[2:]

    if cmd == 'init':
        if rest:
            fail(f'unexpected init arguments: {" ".join(rest)}')
        with locked(d):
            path, _ = init_queue_unlocked(d)
        print(f'initialized {path}')
    elif cmd == 'show':
        _, q, _ = load_queue(d)
        _show(q, rest)
    elif cmd in ('add', 'set'):
        if not rest:
            fail(f'{cmd} needs a target')
        fields = parse_fields(rest[1:])
        with locked(d):
            update_queue_unlocked(d, cmd, rest[0], fields, _internal=False)
        print(f"{rest[0]}: {', '.join(k for k, _ in fields) or 'created'}")
    elif cmd == 'detail':
        if not rest:
            fail('detail needs TICKET')
        fields = parse_fields(rest[1:])
        rel = update_detail(d, rest[0], fields)
        print(f"{rel}: {', '.join(k for k, _ in fields)}")
    elif cmd == 'event':
        if not rest:
            fail('event needs EVENT name')
        fields = parse_fields(rest[1:])
        rec, freed = append_event_locked(d, rest[0], fields)
        out = json.dumps(rec, ensure_ascii=False)
        print(out if len(out) <= 1024 else out[:1024])
        for s in freed:
            print(f'slot {s}: IDLE')
    elif cmd == 'archive':
        statuses, ids, dry_run = _parse_archive_args(rest)
        chosen, skipped, deduped = archive_tickets(d, statuses=statuses, ids=ids, dry_run=dry_run)
        c_ids = [str(t.get('id')) for t in chosen]
        extra = f" (skipped active leases: {', '.join(skipped)})" if skipped else ''
        if dry_run:
            print(f"dry-run: would archive {len(chosen)} ticket(s): {', '.join(c_ids) or '-'}{extra}")
        else:
            dup = f" (deduped {len(deduped)})" if deduped else ''
            print(f"archived {len(chosen)} ticket(s) -> QUEUE.archive.json: {', '.join(c_ids) or '-'}{dup}{extra}")
    else:
        fail(f'unknown command {cmd!r}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
