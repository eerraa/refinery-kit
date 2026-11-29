#!/usr/bin/env python3
"""Refinery session metrics from MERGE_LEDGER.jsonl, QUEUE.json, and optional heavy-run CSV.

  run_metrics.py STATE_DIR [--since ISO|last] [--until ISO] [--runs CSV] [--append] [--json]
"""
import argparse
import collections
import csv
import datetime
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _fs import fail, now  # noqa: E402
from _review import READ_ONLY_ROLES, role_kind  # noqa: E402
from _state import DEFAULT_ARCHIVE_STATUSES, iter_ledger_unlocked, load_queue_unlocked, locked  # noqa: E402


def _parse_ts(val):
    if not val:
        return None
    s = str(val).strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.datetime.now().astimezone().tzinfo)
    except ValueError:
        return None


def _last_metrics_until(state_dir):
    path = os.path.join(state_dir, 'RUN_METRICS.jsonl')
    if not os.path.isfile(path):
        return None
    last = None
    with open(path, encoding='utf-8') as f:
        for line in f:
            s = line.strip()
            if s:
                try:
                    last = json.loads(s)
                except ValueError:
                    pass
    return _parse_ts(last.get('until')) if isinstance(last, dict) else None


def _read_heavy_csv(csv_path, since_dt, until_dt):
    kills, peaks = 0, []
    if not csv_path or not os.path.isfile(csv_path):
        return kills, peaks
    with open(csv_path, encoding='utf-8-sig', newline='') as f:
        for row in csv.DictReader(f):
            ts = _parse_ts(row.get('end') or row.get('ts'))
            if ts is not None and ((since_dt and ts < since_dt) or (until_dt and ts > until_dt)):
                continue
            if str(row.get('killed') or '').strip() or str(row.get('exit') or '').strip().upper() == 'KILLED':
                kills += 1
            if str(row.get('heavy') or '').strip() in ('1', 'true', 'True'):
                try:
                    peaks.append(int(float(row.get('peak') or 0)))
                except ValueError:
                    pass
    return kills, peaks


def compute_metrics(state_dir, since=None, until=None, runs_csv=None):
    with locked(state_dir):
        q_path, q, _ = load_queue_unlocked(state_dir)
        rows = iter_ledger_unlocked(state_dir)

    since_dt = _last_metrics_until(state_dir) if since == 'last' else _parse_ts(since)
    until_dt = _parse_ts(until) or datetime.datetime.now().astimezone()

    window = []
    for r in rows:
        ts = _parse_ts(r.get('ts'))
        if ts is None:
            continue
        if since_dt and ts < since_dt:
            continue
        if ts > until_dt:
            continue
        window.append((ts, r))

    start_dt = since_dt or (window[0][0] if window else until_dt)
    span_h = round(max(0.0, (until_dt - start_dt).total_seconds() / 3600.0), 2)

    dispatches = {}
    role_counts = collections.Counter()
    role_mins = collections.Counter()
    models = collections.Counter()
    rework_counts = collections.Counter()
    failed_receipts = 0
    resets = 0
    decisions = user_decisions = corrections = escalations = blocked = 0
    indep_true = indep_false = 0

    for ts, r in window:
        ev = r.get('event')
        if ev == 'DISPATCH':
            tid = r.get('task_id')
            rk = role_kind(r.get('role'))
            dispatches[tid] = (ts, rk, r.get('model') or '')
            role_counts[rk] += 1
            if r.get('model'):
                models[str(r['model'])] += 1
        elif ev == 'RECEIPT':
            tid = r.get('task_id')
            st = (str(r.get('status') or '').strip().split() or [''])[0].upper()
            if st in ('FAILED', 'FAIL', 'ERROR', 'BLOCKED'):
                failed_receipts += 1
            if tid in dispatches:
                d_ts, rk, _ = dispatches.pop(tid)
                role_mins[rk] += max(0.0, (ts - d_ts).total_seconds() / 60.0)
        elif ev == 'REVIEW':
            if str(r.get('verdict') or '').upper() == 'REWORK':
                rework_counts[str(r.get('ticket') or '?')] += 1
            if r.get('family_independent') is True:
                indep_true += 1
            elif r.get('family_independent') is False:
                indep_false += 1
        elif ev == 'SLOT_RESET':
            resets += 1
        elif ev == 'DECISION':
            decisions += 1
        elif ev == 'USER_DECISION':
            user_decisions += 1
        elif ev == 'CORRECTION':
            corrections += 1
        elif ev == 'ESCALATION':
            escalations += 1
        elif ev == 'BLOCKED':
            blocked += 1

    kills, peaks = _read_heavy_csv(runs_csv, since_dt, until_dt)
    archivable = sum(
        1 for t in q['tickets']
        if (str(t.get('status') or '').split() or [''])[0] in DEFAULT_ARCHIVE_STATUSES
    )
    q_bytes = os.path.getsize(q_path) if os.path.isfile(q_path) else 0
    at_cap = sorted(tid for tid, c in rework_counts.items() if c >= 2)

    return {
        'schema_version': 1,
        'recorded_at': now(),
        'since': start_dt.isoformat(timespec='seconds'),
        'until': until_dt.isoformat(timespec='seconds'),
        'span_hours': span_h,
        'delegates': {k: {'count': role_counts[k], 'minutes': round(role_mins[k], 1)} for k in sorted(role_counts)},
        'open_dispatches': len(dispatches),
        'models': dict(models),
        'rework_at_cap': at_cap,
        'failed_receipts': failed_receipts,
        'reviews': {'family_independent_true': indep_true, 'family_independent_false': indep_false},
        'heavy_runs': {'kills': kills, 'peaks': peaks},
        'counts': {
            'resets': resets, 'decisions': decisions, 'user_decisions': user_decisions,
            'corrections': corrections, 'escalations': escalations, 'blocked': blocked,
        },
        'queue_bytes': q_bytes,
        'archivable_tickets': archivable,
    }


def _format_summary(m):
    del_str = ', '.join(f"{k} {v['count']}/{v['minutes']}m" for k, v in m['delegates'].items()) or '-'
    mod_str = ', '.join(f'{k}x{v}' for k, v in sorted(m['models'].items())) or '-'
    c = m['counts']
    return '\n'.join([
        f"RUN_METRICS {m['since']} .. {m['until']} ({m['span_hours']} h)",
        f"delegates: {del_str}; open {m['open_dispatches']}",
        f"models: {mod_str}",
        f"reviews: indep={m['reviews']['family_independent_true']} degraded={m['reviews']['family_independent_false']}; rework_at_cap={','.join(m['rework_at_cap']) or '-'}; failed_receipts={m['failed_receipts']}",
        f"heavy runs: kills {m['heavy_runs']['kills']}, peaks {m['heavy_runs']['peaks']}",
        f"events: resets={c['resets']} decisions={c['decisions']} user_decisions={c['user_decisions']} corrections={c['corrections']} escalations={c['escalations']} blocked={c['blocked']} | queue {m['queue_bytes']} B (archivable {m['archivable_tickets']})",
    ])


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='replace')
    p = argparse.ArgumentParser(prog='run_metrics.py', description='Refinery session metrics.')
    p.add_argument('state_dir')
    p.add_argument('--since', default=None)
    p.add_argument('--until', default=None)
    p.add_argument('--runs', default=None)
    p.add_argument('--append', action='store_true')
    p.add_argument('--json', action='store_true')
    args = p.parse_args(argv)

    m = compute_metrics(args.state_dir, since=args.since, until=args.until, runs_csv=args.runs)
    if args.append:
        with locked(args.state_dir):
            out_path = os.path.join(args.state_dir, 'RUN_METRICS.jsonl')
            with open(out_path, 'a', encoding='utf-8', newline='\n') as f:
                f.write(json.dumps(m, ensure_ascii=False) + '\n')
    print(json.dumps(m, indent=2, ensure_ascii=False) if args.json else _format_summary(m))
    if args.append and not args.json:
        print('appended RUN_METRICS -> RUN_METRICS.jsonl')
    return 0


if __name__ == '__main__':
    sys.exit(main())
