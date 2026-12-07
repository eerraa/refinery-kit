#!/usr/bin/env python3
"""Unit tests for Refinery v1 enforced control-plane (cp.py, _review.py, shared locks)."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

from _roster_fixture import MODEL_FAMILIES, load_roster_module, use_roster

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
FLOW_PY = os.path.join(REF_SCRIPTS, 'flow.py')
CHECK_PY = os.path.join(REF_SCRIPTS, 'check.py')


def _rmtree_force(path):
    def _onerr(fn, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            fn(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_onerr)
    else:
        shutil.rmtree(path, onerror=_onerr)


def run_tool(script, *args):
    return subprocess.run(
        [sys.executable, '-B', '-W', 'error', script, *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )


class TestEnforcedControlPlane(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-cp-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))
        self.roster = use_roster(self, self.tmp)
        self.q_path = os.path.join(self.tmp, 'QUEUE.json')
        self.l_path = os.path.join(self.tmp, 'MERGE_LEDGER.jsonl')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'init').returncode, 0)
        # Seed standard IDLE slots for unit tests
        with open(self.q_path, encoding='utf-8') as f:
            q = json.load(f)
        q['slots'] = {
            'staging': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
            'w1': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
            'w2': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
        }
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

    def load_q(self):
        with open(self.q_path, encoding='utf-8') as f:
            return json.load(f)

    def _reserve_slot(self, slot, ticket):
        q = self.load_q()
        q['slots'][slot] = {'status': 'IN_PROGRESS', 'ticket_id': ticket, 'dispatch_state': 'PREPARED'}
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

    def test_1_init_schema_reinit_and_reserved_fields_refused(self):
        fresh = tempfile.mkdtemp(prefix='refinery-fresh-')
        self.addCleanup(lambda: _rmtree_force(fresh))
        self.assertEqual(run_tool(CP_PY, fresh, 'init').returncode, 0)
        with open(os.path.join(fresh, 'QUEUE.json'), encoding='utf-8') as f:
            q = json.load(f)
        self.assertEqual(q, {'control_plane': 'refinery', 'schema_version': 1, 'slots': {}})
        # Re-init refused
        self.assertNotEqual(run_tool(CP_PY, fresh, 'init').returncode, 0)

        # Reserved event fields refused
        for args in (
            ('event', 'DECISION', 'what=x', 'event=REVIEW'),
            ('event', 'DECISION', 'what=x', 'ts.nested=1'),
            ('event', 'PROMOTE', 'candidate_sha=abc', 'expected_head=def', 'target_branch=main'),
        ):
            r = run_tool(CP_PY, self.tmp, *args)
            self.assertNotEqual(r.returncode, 0, f'should refuse {args}')

    def test_3_dispatch_auto_binds_task_id_and_takeover_refused(self):
        self._reserve_slot('w1', 'T1')
        r = run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=task-1', 'role=implementation', 'model=m21', 'slot=w1')
        self.assertEqual(r.returncode, 0, r.stderr)
        slot = self.load_q()['slots']['w1']
        self.assertEqual(slot['task_id'], 'task-1')
        self.assertEqual(slot['dispatch_state'], 'DISPATCHED')

        # Active takeover by another task_id refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=task-2', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)

    def test_queue_write_keeps_no_backup(self):
        # Events that write QUEUE.json replace it atomically and write no QUEUE.json.bak; a backup left by an older release
        # stays as it was.
        bak = self.q_path + '.bak'
        self._reserve_slot('w1', 'T1')
        r = run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=task-1', 'role=implementation', 'model=m21', 'slot=w1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.load_q()['slots']['w1']['dispatch_state'], 'DISPATCHED')
        self.assertFalse(os.path.exists(bak))

        old = b'{"left": "by an older release"}\n'
        with open(bak, 'wb') as f:
            f.write(old)
        r = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=task-1', 'status=READY', f"worker_sha={'1' * 40}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IDLE')
        with open(bak, 'rb') as f:
            self.assertEqual(f.read(), old)
        self.assertEqual(sorted(n for n in os.listdir(self.tmp) if n.startswith('QUEUE.json')), ['QUEUE.json', 'QUEUE.json.bak'])

    def test_4_readonly_dispatch_cannot_release_writer_lease(self):
        sha1 = '1' * 40
        self._reserve_slot('w1', 'T1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tr', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        r = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tr', 'status=APPROVED')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IN_PROGRESS')

        # Orphan receipt warns without releasing
        r2 = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=orphan-1', 'status=OK')
        self.assertEqual(r2.returncode, 0)
        self.assertIn('no prior DISPATCH', r2.stderr)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IN_PROGRESS')

        # Matching writer receipt releases lease to IDLE
        r3 = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw', 'status=READY', f'worker_sha={sha1}')
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IDLE')

    def test_5_pinned_never_auto_released(self):
        q = self.load_q()
        q['slots']['w1'] = {'status': 'PINNED', 'ticket_id': 'T1', 'task_id': 't-pin', 'release_on': 'owner verdict'}
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=t-pin', 'status=APPROVED').returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'PINNED')

    def test_ticket_commands_are_gone(self):
        # A queue an older release left may hold tickets: no command reads or writes them.
        tickets = [{'id': 'T1', 'title': 'old work', 'status': 'IN_PROGRESS', 'worker_sha': None, 'approved_sha': None}]
        q = self.load_q()
        q.update(tickets=tickets)
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

        def snap():
            out = []
            for p in (self.q_path, self.l_path):
                with open(p, 'rb') as f:
                    out.append(f.read())
            return out
        before = snap()
        for args, needle in ((('add', 'T2'), "unknown command 'add'"), (('add', 'T2', 'title=x'), "unknown command 'add'"),
                             (('set', 'T1', 'status=DONE'), "unknown command 'set'"),
                             (('set', 'T2', 'title=x'), "unknown command 'set'"),
                             (('show', 'all'), 'QUEUE.json keeps no tickets'), (('show', 'T1'), 'QUEUE.json keeps no tickets')):
            r = run_tool(CP_PY, self.tmp, *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(needle, r.stderr, args)
        self.assertEqual(snap(), before)
        self.assertIn('usage: cp.py DIR (init|show|event) ...', run_tool(CP_PY, self.tmp).stderr)

        # show prints the slots; show slot:, event and init stay.
        r = run_tool(CP_PY, self.tmp, 'show')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ['control_plane refinery schema_version 1',
                                                 'slot staging: IDLE  init', 'slot w1: IDLE  init', 'slot w2: IDLE  init'])
        q = self.load_q()
        q['slots']['w1'] = {'status': 'PINNED', 'ticket_id': 'T1', 'release_on': 'owner verdict'}
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        r = run_tool(CP_PY, self.tmp, 'show', 'slot:w1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)['w1']['status'], 'PINNED')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DECISION', 'what=x').returncode, 0)
        self.assertEqual(self.load_q()['tickets'], tickets)

        # Promotion records the PROMOTE row and writes no ticket status, approved_sha, or integration_head.
        sys.path.insert(0, REF_SCRIPTS)
        import _promote as ref_promote  # noqa: E402
        import _state as ref_state  # noqa: E402
        cand = 'b' * 40
        ref_promote.record_promotion_state_unlocked(self.tmp, {
            'candidate_sha': cand, 'expected_head': 'a' * 40, 'target_branch': 'main', 'is_integration_branch': True,
            'ticket_shas': {'T1': cand}, 'family_independent': True})
        self.assertEqual(self.load_q()['tickets'], tickets)
        self.assertNotIn('integration_head', self.load_q())
        with open(self.l_path, encoding='utf-8') as f:
            promote = [json.loads(ln) for ln in f if ln.strip()][-1]
        self.assertEqual((promote['event'], promote['candidate_sha'], promote['tickets']), ('PROMOTE', cand, {'T1': cand}))
        for name in ('find_ticket', 'load_archive_unlocked', 'TICKET_FIELDS', 'DEFAULT_ARCHIVE_STATUSES'):
            self.assertFalse(hasattr(ref_state, name), name)
            self.assertFalse(hasattr(ref_promote, name), name)

        # flow.py plan writes the contract and its ledger row and leaves QUEUE.json alone.
        repo = os.path.realpath(tempfile.mkdtemp(prefix='refinery-plan-'))
        self.addCleanup(lambda: _rmtree_force(repo))
        subprocess.run(['git', 'init', '-q', repo], check=True, capture_output=True)
        sdir = os.path.join(repo, '.refinery', 'state')
        self.assertEqual(run_tool(CP_PY, sdir, 'init').returncode, 0)
        with open(os.path.join(sdir, 'QUEUE.json'), 'rb') as f:
            queue = f.read()
        contract = os.path.join(repo, 'C1.json')
        with open(contract, 'w', encoding='utf-8') as f:
            json.dump({'change': 'C1', 'goal': 'Add a helper.', 'scope': ['app.py'], 'tests': [],
                       'criteria': [{'id': 'R1', 'by': 'review', 'text': 'The helper works.'}]}, f)
        r = run_tool(FLOW_PY, '--repo', repo, 'plan', contract)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(os.path.join(sdir, 'QUEUE.json'), 'rb') as f:
            self.assertEqual(f.read(), queue)
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), encoding='utf-8') as f:
            plan = [json.loads(ln) for ln in f if ln.strip()][-1]
        self.assertEqual((plan['event'], plan['ticket'], plan['flow']), ('DECISION', 'C1', 'plan'))

    def test_removed_commands_are_unknown(self):
        q = self.load_q()
        q['tickets'] = [{'id': 'T1', 'status': 'DONE', 'detail': 'details/T1.json'}]
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        state = [os.path.join(self.tmp, n) for n in ('QUEUE.json', 'MERGE_LEDGER.jsonl')]

        def snap():
            out = []
            for p in state:
                with open(p, 'rb') as f:
                    out.append(f.read())
            return out
        before = snap()
        for args in (('detail', 'T1', 'note=x'), ('archive',), ('archive', '--dry-run'), ('archive', '--id', 'T1')):
            r = run_tool(CP_PY, self.tmp, *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(f'unknown command {args[0]!r}', r.stderr, args)
        self.assertEqual(snap(), before)
        for name in ('QUEUE.archive.json', 'details'):
            self.assertFalse(os.path.exists(os.path.join(self.tmp, name)), name)

        usage = run_tool(CP_PY, self.tmp)
        self.assertEqual(usage.returncode, 2)
        self.assertIn('usage: cp.py DIR', usage.stderr)
        self.assertNotIn('detail', usage.stderr)
        self.assertNotIn('archive', usage.stderr)

        self.assertFalse(os.path.exists(os.path.join(REF_SCRIPTS, 'run_metrics.py')))
        sys.path.insert(0, REF_SCRIPTS)
        import _fs as ref_fs  # noqa: E402
        import _state as ref_state  # noqa: E402
        for mod, names in ((ref_state, ('update_detail', 'archive_tickets', 'active_lease_tickets', '_status_matches')),
                           (ref_fs, ('assert_no_reparse_walk',))):
            for name in names:
                self.assertFalse(hasattr(mod, name), name)

    def test_removed_event_types_are_unknown(self):
        # ESCALATION, SLOT_RESET and CORRECTION are refused like any unknown event, and a ledger that already holds such
        # rows is still read when another event is recorded after them.
        def snap():
            out = []
            for p in (self.q_path, self.l_path):
                with open(p, 'rb') as f:
                    out.append(f.read())
            return out
        before = snap()
        valid = 'valid events: BLOCKED, DECISION, DISPATCH, PROMOTE, RECEIPT, REVIEW, RUN_START, USER_DECISION'
        for args in (('ESCALATION', 'ticket=T1', 'reason=stuck'), ('SLOT_RESET', 'slot=w1', 'reason=reset'),
                     ('CORRECTION', 'what=fix the record')):
            r = run_tool(CP_PY, self.tmp, 'event', *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(f'unknown event {args[0]!r}; {valid}', r.stderr, args)
        self.assertEqual(snap(), before)

        old = [{'ts': '2026-12-01T10:00:00+09:00', 'event': 'ESCALATION', 'ticket': 'T1', 'reason': 'stuck'},
               {'ts': '2026-12-01T10:01:00+09:00', 'event': 'SLOT_RESET', 'slot': 'w1', 'reason': 'reset'},
               {'ts': '2026-12-01T10:02:00+09:00', 'event': 'CORRECTION', 'what': 'fix the record'}]
        with open(self.l_path, 'w', encoding='utf-8', newline='\n') as f:
            f.writelines(json.dumps(row) + '\n' for row in old)
        r = run_tool(CP_PY, self.tmp, 'event', 'DECISION', 'what=after the old rows')
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.l_path, encoding='utf-8') as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        self.assertEqual(rows[:3], old)
        self.assertEqual([(row['event'], row['what']) for row in rows[3:]], [('DECISION', 'after the old rows')])

    def test_previous_state_directory_still_loads(self):
        # A state directory left by a release that had cp.py detail/archive and run_metrics.py: tickets in QUEUE.json,
        # archived tickets, a details directory and metrics rows. cp.py show and flow.py next read it and leave those files alone.
        repo = os.path.realpath(tempfile.mkdtemp(prefix='refinery-prev-'))
        self.addCleanup(lambda: _rmtree_force(repo))
        subprocess.run(['git', 'init', '-q', repo], check=True, capture_output=True)
        sdir = os.path.join(repo, '.refinery', 'state')
        os.makedirs(os.path.join(sdir, 'details'))
        sha = '5' * 40
        ts = '2026-11-29T10:00:00+09:00'
        blank = {'title': None, 'status': None, 'base_sha': None, 'worker_sha': None, 'approved_sha': None, 'slot': None,
                 'branch': None, 'depends_on': [], 'blocked_by': [], 'detail': None, 'next': None}
        queue = {
            'control_plane': 'refinery', 'schema_version': 1, 'integration_head': sha,
            'slots': {
                'staging': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
                'w1': {'status': 'PINNED', 'ticket_id': 'OPEN1', 'reason': 'waiting', 'release_on': 'owner verdict', 'pinned_at': ts},
            },
            'tickets': [
                dict(blank, id='OPEN1', title='open work', status='IN_PROGRESS', slot='w1', detail='details/OPEN1.json'),
                dict(blank, id='DONE1', title='finished work', status='PROMOTED', worker_sha=sha, approved_sha=sha),
            ],
        }
        archive = {'schema_version': 1, 'tickets': [dict(blank, id='ARCH1', title='archived work', status='DONE', approved_sha=sha)]}
        rows = [
            {'ts': ts, 'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01', 'goal': 'old run', 'lead_family': 'azurel'},
            {'ts': ts, 'event': 'DISPATCH', 'ticket': 'DONE1', 'task_id': 'w-1', 'role': 'implementation', 'model': 'm51',
             'slot': 'w1'},
            {'ts': ts, 'event': 'RECEIPT', 'ticket': 'DONE1', 'task_id': 'w-1', 'status': 'READY', 'worker_sha': sha},
            {'ts': ts, 'event': 'DECISION', 'what': 'archive finished tickets'},
        ]
        metrics = {'schema_version': 1, 'recorded_at': ts, 'since': ts, 'until': ts, 'span_hours': 0.0, 'delegates': {},
                   'open_dispatches': 0, 'models': {}, 'rework_at_cap': [], 'failed_receipts': 0, 'archivable_tickets': 1}
        files = {
            'QUEUE.json': json.dumps(queue, indent=2) + '\n',
            'QUEUE.archive.json': json.dumps(archive, indent=2) + '\n',
            os.path.join('details', 'OPEN1.json'): json.dumps({'note': 'written by cp.py detail'}, indent=2) + '\n',
            'MERGE_LEDGER.jsonl': ''.join(json.dumps(r) + '\n' for r in rows),
            'RUN_METRICS.jsonl': json.dumps(metrics) + '\n',
        }
        for rel, body in files.items():
            with open(os.path.join(sdir, rel), 'w', encoding='utf-8', newline='\n') as f:
                f.write(body)

        def snap():
            out = {}
            for root, _, names in os.walk(sdir):
                for n in names:
                    if not n.endswith('.lock'):
                        with open(os.path.join(root, n), 'rb') as f:
                            out[os.path.relpath(os.path.join(root, n), sdir)] = f.read()
            return out
        before = snap()
        self.assertEqual(sorted(before), sorted(files))

        r = run_tool(CP_PY, sdir, 'show')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('slot w1: PINNED OPEN1 waiting', r.stdout)

        for args in (('next',), ('next', '--all')):
            r_n = run_tool(FLOW_PY, '--repo', repo, *args)
            self.assertEqual(r_n.returncode, 0, r_n.stderr)
            self.assertEqual(r_n.stdout, '')
            self.assertEqual(r_n.stderr, '')
        self.assertEqual(snap(), before)

    def test_report_uses_lead_and_writer_families_before_verdict(self):
        repo = os.path.join(self.tmp, 'report')
        subprocess.run(['git', 'init', '-b', 'main', repo], check=True, capture_output=True)
        sdir = os.path.join(repo, '.refinery', 'state')
        for directory in ('findings', 'rulings'):
            os.makedirs(os.path.join(sdir, directory))

        rows = []
        details = []
        mark = ' (Lead family = writer family)'
        for ticket, writer, lead_model, lead_info, suffix in (
            ('A-same', 'm51', 'm21', {'lead_family': 'fernal'}, mark),
            ('B-different', 'm51', 'm21', {'lead_family': 'cirrel'}, ''),
            ('C-unknown', 'm91', 'm92', {'lead_family': 'unknown'}, ''),
            ('D-legacy', 'm51', 'm51', {}, ''),
            ('E-non-text', 'm51', 'm51', {'lead_family': ['fernal']}, ''),
        ):
            task = f'{ticket}-r1'
            sha = '1' * 40
            rows.extend([
                dict(event='DECISION', flow='plan', ticket=ticket),
                dict(event='DISPATCH', flow='start', ticket=ticket, task_id=f'{ticket}-w1', role='implementation', model=writer,
                     family=MODEL_FAMILIES.get(writer, 'unknown')),
                dict(event='RECEIPT', flow='submit', ticket=ticket, task_id=f'{ticket}-w1', worker_sha=sha),
                dict(event='DISPATCH', flow='review', ticket=ticket, task_id=task, role='review', model='m01'),
                dict(event='RUN_START', harness='t3-code', lead_model=lead_model, **lead_info),
                dict(event='REVIEW', flow='verdict', ticket=ticket, task_id=task, verdict='APPROVED', candidate_sha=sha),
            ])
            for directory, content in (
                ('findings', {'F1': {'dismissed': f'{ticket} follow-up'}}),
                ('rulings', {'R1': {'outcome': 'pass', 'reason': f'{ticket} answer'}}),
            ):
                with open(os.path.join(sdir, directory, f'{task}.json'), 'w', encoding='utf-8') as f:
                    json.dump(content, f)
            details.extend([f'  dismissed F1: {ticket} follow-up{suffix}', f'  ruling R1=pass: {ticket} answer{suffix}'])

        rows.extend([
            dict(event='RUN_START', harness='t3-code', lead_model='m21', lead_family='cirrel'),
            dict(event='DISPATCH', ticket='B-different', task_id='B-later', role='implementation', model='m21', family='cirrel'),
        ])
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), 'w', encoding='utf-8') as f:
            for row in rows:
                f.write(json.dumps(row) + '\n')
        r = run_tool(FLOW_PY, '--repo', repo, 'report')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([line for line in r.stdout.splitlines() if line.startswith('  ')], details)

    def test_report_selects_last_one_family_verdict_and_writer_models_at_that_point(self):
        repo = Path(self.tmp, 'report')
        subprocess.run(['git', 'init', '-b', 'main', str(repo)], check=True, capture_output=True)
        sdir = repo / '.refinery' / 'state'
        sdir.mkdir(parents=True)
        ledger = sdir / 'MERGE_LEDGER.jsonl'
        sha = '1' * 40
        cross = dict(event='RUN_START', harness='t3-code', review_mode='cross-family')
        one = dict(cross, harness='test-host')
        rows = [
            cross,
            dict(event='DECISION', flow='plan', ticket='C1'),
            dict(event='DISPATCH', ticket='C1', task_id='w1', model=' m01 ', role='implementation', read_only=True),
            dict(event='DISPATCH', ticket='C1', task_id='w2', model='m02', role='implementation'),
            dict(event='DISPATCH', ticket='C1', task_id='e1', model='m03', role='evidence'),
            dict(event='DISPATCH', ticket='C1', task_id='x1', model='m04', role='implementation', read_only=True),
            dict(event='RECEIPT', ticket='C1', task_id='w1', model='m03'),
            dict(event='RECEIPT', ticket='C1', task_id='e1', model='m04', worker_sha=sha),
            dict(event='RECEIPT', ticket='C1', task_id='w1', model='m02', worker_sha=sha),
            dict(event='RECEIPT', ticket='C1', task_id='w2', model='m01'),
            dict(event='RECEIPT', ticket='C2', task_id='w2', model='m05'),
            dict(event='DISPATCH', ticket='C1', task_id='r1', role='review', model='m51', review_sha=sha),
            one,
            dict(event='REVIEW', ticket='C1', task_id='r1', verdict='REWORK', candidate_sha=sha),
            cross,
            dict(event='DISPATCH', ticket='C1', task_id='w3', model='m05', role='implementation'),
            dict(event='DISPATCH', ticket='C1', task_id='r2', role='review', model='m52', review_sha=sha),
            dict(event='REVIEW', ticket='C1', task_id='r2', verdict='APPROVED', candidate_sha=sha),
        ]

        def report(events):
            ledger.write_text(''.join(json.dumps(row) + '\n' for row in events), encoding='utf-8')
            result = run_tool(FLOW_PY, '--repo', str(repo), 'report')
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()

        self.assertEqual(report([]), ['total (whole ledger) changes=0 model_runs=0 median_to_ready=- approved_at_first_review=0'])
        both = report(rows)
        self.assertEqual(len(both), 3)
        self.assertTrue(both[0].startswith('C1 to_ready='))
        self.assertEqual(both[1], '  one-family review: writer_models=["m01", "m02", "m03"] reviewer_model="m51"')
        self.assertEqual(both[2], 'total (whole ledger) changes=1 model_runs=0 median_to_ready=- approved_at_first_review=0')
        self.assertEqual(report([*rows, one]), [*both[:2], both[2] + ' latest_review_mode=one-family'])

    def test_cp_records_roster_families(self):
        def event(name, *fields):
            result = run_tool(CP_PY, self.tmp, 'event', name, *fields)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        run = event('RUN_START', 'harness=t3-code', 'lead_model=  m21  ', 'lead_family:={"a":1}')
        self.assertEqual((run['lead_model'], run['lead_family']), ('m21', 'cirrel'))
        self.assertEqual(run.get('review_mode'), 'cross-family')
        dispatch = ('ticket=T', 'role=implementation', 'slot=w1-readonly')
        for i, supplied in enumerate(('family=spoofed', 'family:={"a":1}')):
            t = f'task_id=t{i}'
            with self.subTest(supplied=supplied):
                row = event('DISPATCH', *dispatch, t, 'model=  m51  ', supplied)
                self.assertEqual((row['model'], row['family']), ('  m51  ', 'fernal'))
                row = event('RECEIPT', 'ticket=T', t, 'status=READY', 'model=m01', supplied)
                self.assertEqual(row['family'], 'azurel')
                row = event('DISPATCH', *dispatch, f'task_id=b{i}', 'model=  ', supplied)
                self.assertNotIn('family', row)
                row = event('RECEIPT', 'ticket=T', f'task_id=b{i}', 'status=READY', supplied)
                self.assertNotIn('family', row)
        self.assertNotIn('family', event('RECEIPT', 'ticket=T', 'task_id=b0', 'status=READY',
                                         'model= ', 'family=spoofed'))
        self.assertEqual(event('RECEIPT', 'ticket=T', 'task_id=b0', 'status=READY',
                               'model=m90', 'family=spoofed')['family'], 'unknown')

        ledger = Path(self.l_path).read_bytes()
        for args, message in (
            (('RUN_START', 'harness=t3-code', 'lead_model:=1'), "RUN_START field 'lead_model' must be text"),
            (('DISPATCH', *dispatch, 'task_id=bad'), 'DISPATCH requires model'),
            (('DISPATCH', *dispatch, 'task_id=bad', 'model:=false'), "DISPATCH field 'model' must be text"),
            (('RECEIPT', 'ticket=T', 'task_id=b0', 'status=READY', 'model:=null'), "RECEIPT field 'model' must be text"),
        ):
            with self.subTest(args=args):
                refused = run_tool(CP_PY, self.tmp, 'event', *args)
                self.assertEqual(refused.returncode, 2)
                self.assertIn(message, refused.stderr)
                self.assertEqual(Path(self.l_path).read_bytes(), ledger)

    def test_run_start_records_review_mode_from_host_and_roster(self):
        one_label = {'azurel': ['m01', 'm01']}
        shapes = (
            (None, False),
            (b'{', False),
            ({'schema_version': 1, 'families': one_label}, False),
            ({'schema_version': 2}, False),
            *(({'schema_version': 2, 'families': table}, single) for table, single in (
                ([], False), ({}, False), ({'azurel': []}, True), (one_label, True),
                ({'unknown': []}, False), ({'azurel': [None]}, False),
                ({'azurel': '', 'brinel': []}, False), ({'azurel': [], 'brinel': []}, False),
            )),
        )
        for roster, single in shapes:
            if roster is None:
                self.roster.unlink()
            else:
                self.roster.write_bytes(roster if isinstance(roster, bytes) else json.dumps(roster).encode('utf-8'))
            for host in ('t3-code', 'paseo', 'claude-code', 'codex-cli', 'antigravity'):
                expected = 'cross-family' if host in ('t3-code', 'paseo') and not single else 'one-family'
                with self.subTest(roster=roster, host=host):
                    r = run_tool(CP_PY, self.tmp, 'event', 'RUN_START', f'harness={host}', 'lead_model=m01')
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(json.loads(r.stdout)['review_mode'], expected)
        for supplied in ('review_mode=one-family', 'review_mode:=null', 'review_mode:=false', 'review_mode:=7',
                         'review_mode:=[]', 'review_mode:={}', 'review_mode.nested=spoofed'):
            with self.subTest(supplied=supplied):
                r = run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', supplied)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(json.loads(r.stdout)['review_mode'], 'cross-family')

        with unittest.mock.patch.object(sys, 'path', [REF_SCRIPTS, *sys.path]):
            from _state import append_event_locked
        fields = [('harness', 'claude-code'), ('lead_model', ' ')]
        with unittest.mock.patch('builtins.open', wraps=open) as opened:
            run, _ = append_event_locked(self.tmp, 'RUN_START', fields)
        self.assertNotIn(str(self.roster), [args[0] for args, _ in opened.call_args_list])
        self.assertEqual((run['lead_family'], run['review_mode']), ('unknown', 'one-family'))

    def test_8_review_chain_roster_cross_ticket_and_degraded(self):
        sha1 = '1' * 40
        sha2 = '2' * 40
        # Missing harness / lead_model refused on RUN_START
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'goal=g').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m24', 'goal=g').returncode, 0)

        # Writer T1 uses the opaque model mapped to cirrel by the roster.
        self._reserve_slot('w1', 'T1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=m25', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Review DISPATCH missing review_sha refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r-bad', 'role=review', 'model=m53', 'slot=w1-readonly').returncode, 0)

        # Cross-ticket writer evidence refused: review for T2 referencing sha1 (written by T1) must fail!
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T2', 'task_id=r-t2', 'role=review', 'model=m53', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T2', 'task_id=r-t2', 'status=APPROVED').returncode, 0)
        r_xt = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T2', 'task_id=r-t2', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_xt.returncode, 0)
        self.assertIn('same-ticket', r_xt.stderr)

        # Valid cross-family review of m25 by m53.
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=m53', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        # Mismatched verdict REWORK vs APPROVED receipt refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha1}', 'verdict=REWORK').returncode, 0)
        r_ok = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        rec = json.loads(r_ok.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'cirrel')
        self.assertEqual(rec['reviewer_family'], 'fernal')

        # Degraded host blocks forged family_independent=true
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=claude-code', 'lead_model=m01', 'goal=deg').returncode, 0)
        self._reserve_slot('w2', 'T3')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=w-3', 'role=implementation', 'model=m01', 'slot=w2').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T3', 'task_id=w-3', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=r-3', 'role=review', 'model=m01', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T3', 'task_id=r-3', 'status=APPROVED').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T3', 'task_id=r-3', f'candidate_sha={sha2}', 'verdict=APPROVED', 'family_independent:=true').returncode, 0)
        r_deg = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T3', 'task_id=r-3', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertEqual(r_deg.returncode, 0, r_deg.stderr)
        self.assertFalse(json.loads(r_deg.stdout.strip())['family_independent'])

    def test_9_foreign_or_missing_queue_refused_everywhere_and_lock_contract(self):
        foreign = tempfile.mkdtemp(prefix='refinery-foreign-')
        self.addCleanup(lambda: _rmtree_force(foreign))
        # Missing QUEUE.json refuses events
        self.assertNotEqual(run_tool(CP_PY, foreign, 'event', 'DECISION', 'what=x').returncode, 0)

        # Foreign schema_version=2 queue without control_plane="refinery" refused on ALL commands
        with open(os.path.join(foreign, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump({'schema_version': 2, 'workflow_id': 'legacy', 'tickets': []}, f)
        for cmd in (('show',), ('event', 'DECISION', 'what=x')):
            r = run_tool(CP_PY, foreign, *cmd)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('not a Refinery queue', r.stderr)

        # Shared lock contract: refinery/_fs.py:file_lock and refinery-init/_repo.py:file_lock mutually exclude!
        lock_file = os.path.join(self.tmp, '.shared-test.lock')
        sys.path.insert(0, REF_SCRIPTS)
        import _fs as ref_fs  # noqa: E402
        with ref_fs.file_lock(lock_file, timeout=2.0):
            probe = subprocess.run(
                [sys.executable, '-B', '-c',
                 f'import sys\nsys.path.insert(0, {INIT_SCRIPTS!r})\nimport _repo\n'
                 f'with _repo.file_lock({lock_file!r}, timeout=0.25):\n    pass\n'],
                capture_output=True, text=True, encoding='utf-8',
            )
            self.assertNotEqual(probe.returncode, 0)
            self.assertIn('timed out waiting for lock', probe.stderr)

    def test_10_review_executed_model_duplicate_rework_wrong_ticket_and_gate_lock(self):
        sha1 = '3' * 40
        sha2 = '4' * 40
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=r1').returncode, 0)

        # 1. Wrong-ticket RECEIPT must NOT release active writer slot lease!
        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        r_wrong = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR_OTHER', 'task_id=tw-r1', 'status=READY', f'worker_sha={sha1}')
        self.assertEqual(r_wrong.returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IN_PROGRESS')
        self.assertEqual(self.load_q()['slots']['w1']['ticket_id'], 'TR1')

        # 2. Writer RECEIPT executed model (m51) must block same-family reviewer even when DISPATCH said m21!
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r1', 'status=READY', 'model=m51', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IDLE')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-same', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-same', 'status=APPROVED').returncode, 0)
        r_same = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-same', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_same.returncode, 0)
        self.assertIn('family_independent=true', r_same.stderr)

        # 3. REWORK by distinct family (azurel) succeeds, duplicate REVIEW for same task_id refused.
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-rw', 'role=review', 'model=m01', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-rw', 'status=REWORK').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK').returncode, 0)
        r_dup = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK')
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn('duplicate REVIEW', r_dup.stderr)

        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r2', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # 3b. After a new RUN_START: single-use reviewer task_id + post-DISPATCH causality:
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=new-session').returncode, 0)
        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r3', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r3', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # Reusing reviewer task_id rr-rw on a DIFFERENT sha2 MUST be refused (single-use reviewer task_id)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-rw', 'role=review', 'model=m01', 'slot=w1-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-rw', 'status=APPROVED').returncode, 0)
        r_reuse = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_reuse.returncode, 0)
        self.assertIn('already consumed', r_reuse.stderr)

        # RECEIPT predating its latest DISPATCH MUST be refused (causality check)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-causal', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-causal', 'role=review', 'model=m01', 'slot=w1-readonly', f'review_sha={sha2}').returncode, 0)
        r_caus = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-causal', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_caus.returncode, 0)
        self.assertIn('post-DISPATCH', r_caus.stderr)

        # 4. Holding .gate.lock does not stop ledger events: USER_DECISION, like DECISION, is recorded.
        sys.path.insert(0, REF_SCRIPTS)
        import _fs as ref_fs  # noqa: E402
        with ref_fs.file_lock(os.path.join(self.tmp, '.gate.lock'), timeout=2.0):
            r_ud = run_tool(CP_PY, self.tmp, 'event', 'USER_DECISION', 'what=recorded during gate')
            self.assertEqual(r_ud.returncode, 0, r_ud.stderr)
            r_dec = run_tool(CP_PY, self.tmp, 'event', 'DECISION', 'what=allowed during gate')
            self.assertEqual(r_dec.returncode, 0, r_dec.stderr)
            with open(self.l_path, encoding='utf-8') as f:
                last = [json.loads(ln) for ln in f if ln.strip()][-2:]
            self.assertEqual([(r['event'], r['what']) for r in last],
                             [('USER_DECISION', 'recorded during gate'), ('DECISION', 'allowed during gate')])

    def test_11_wrapper_qualified_same_family_review_rejected_as_not_independent(self):
        sha1 = 'a' * 40
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m23', 'goal=g').returncode, 0)
        self._reserve_slot('w1', 'TW1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TW1', 'task_id=ww-1', 'role=implementation', 'model=m04', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TW1', 'task_id=ww-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TW1', 'task_id=wr-1', 'role=review', 'model=m05', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TW1', 'task_id=wr-1', 'status=APPROVED').returncode, 0)
        r = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TW1', 'task_id=wr-1', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("author='azurel'", r.stderr)
        self.assertIn("reviewer='azurel'", r.stderr)


class TestRosterFamily(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = use_roster(self, tmp.name)
        self.reader = load_roster_module()

    def set_roster(self, roster):
        self.path.write_text(json.dumps(roster), encoding='utf-8')

    def test_roster_path_selection(self):
        root = self.path.parent
        default = root / '.config' / 'refinery' / 'roster.json'
        default.parent.mkdir(parents=True)
        default.write_text(self.path.read_text(encoding='utf-8'), encoding='utf-8')
        self.assertEqual(self.reader.roster_path(), str(self.path))
        cwd = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, cwd)
        working_dir = Path(os.getcwd())
        for setting, target in (
            ('', default),
            ('roster.json', working_dir / 'roster.json'),
            ('~/roster.json', self.path),
            ('missing.json', working_dir / 'missing.json'),
        ):
            with self.subTest(setting=setting), unittest.mock.patch.dict(os.environ, {
                'REFINERY_USER_CONFIG': setting, 'HOME': str(root), 'USERPROFILE': str(root),
            }):
                self.assertEqual(self.reader.roster_path(), str(target))
                self.assertEqual(self.reader.model_family('m01'), 'azurel' if target.exists() else 'unknown')

    def test_roster_family_lookup(self):
        self.set_roster({'schema_version': 2, 'families': {
            'azurel': ['m01', 'm01', 'm04', ' m05 '],
            'brinel': ['M01', 'm04'],
        }})
        for model, expected in (
            ('m01', 'azurel'), ('  m01 ', 'azurel'), ('M01', 'brinel'),
            ('m04', 'unknown'), ('m05', 'unknown'), (' m05 ', 'unknown'),
            ('m06', 'unknown'), (' ', 'unknown'),
        ):
            with self.subTest(model=model):
                self.assertEqual(self.reader.model_family(model), expected)
        self.set_roster({'schema_version': 2, 'families': {'azurel': ['m01']}})
        self.assertEqual(self.reader.model_family('m01'), 'azurel')

    def test_unusable_roster_family_tables(self):
        good = {'azurel': ['m01']}
        for invalid in (
            [], {'families': good}, {'schema_version': 1, 'families': good},
            {'schema_version': '2', 'families': good}, {'schema_version': 2.0, 'families': good},
            {'schema_version': 2},
            *({'schema_version': 2, 'families': t} for t in (
                None, [], {}, dict(good, unknown=['m02']), dict(good, **{' ': ['m02']}),
                dict(good, brinel='m02'), dict(good, brinel=['']), dict(good, brinel=[' ']),
                dict(good, brinel=[None]), dict(good, brinel=[['m02']]), dict(good, **{'\ud800': ['m02']}),
            )),
        ):
            with self.subTest(roster=invalid):
                self.set_roster(invalid)
                self.assertEqual(self.reader.model_family('m01'), 'unknown')
        prefix = b'{"schema_version": 2, "families": {"azurel": ["m01"]}, "ignored": '
        invalid_constants = [prefix + token + b'}' for token in (b'NaN', b'Infinity', b'-Infinity')]
        for invalid in (b'{', bytes([255]), *invalid_constants):
            with self.subTest(data=invalid):
                self.path.write_bytes(invalid)
                self.assertEqual(self.reader.model_family('m01'), 'unknown')
        with unittest.mock.patch('builtins.open', side_effect=PermissionError):
            self.assertEqual(self.reader.model_family('m01'), 'unknown')

    def test_reviewer_models_skip_missing_lists_and_unusable_entries(self):
        entry = {'model': 'm01'}
        for version, harnesses in (
            (1, {'t3-code': {'roles': {'reviewers': [entry]}}}),
            (2, None), (2, {'paseo': {'roles': {'reviewers': [entry]}}}),
            (2, {'t3-code': []}), (2, {'t3-code': {'roles': []}}),
            (2, {'t3-code': {'roles': {'workers': [entry]}}}),
            (2, {'t3-code': {'roles': {'reviewers': entry}}}),
            (2, {'t3-code': {'roles': {'reviewers': [None, {}, {'model': 7}, {'model': ' '}, {'provider': 'p01/m01'}]}}}),
        ):
            with self.subTest(version=version, harnesses=harnesses):
                self.set_roster({'schema_version': version, 'harnesses': harnesses})
                self.assertEqual(self.reader.reviewer_models('t3-code', self.path), [])
        self.path.write_bytes(b'{')
        self.assertEqual(self.reader.reviewer_models('t3-code', self.path), [])
        self.path.unlink()
        self.assertEqual(self.reader.reviewer_models('t3-code', self.path), [])

    def test_reviewer_models_use_host_field_trim_case_and_first_occurrence(self):
        entries = [dict(model=' m01 ', provider=' p01/m01 '), dict(model='m02', provider='p02/m01'),
                   dict(model='m01', provider='p01/m01'), dict(model='M01', provider='P01/m01')]
        hosts = ('t3-code', 'paseo', 'claude-code', 'codex-cli', 'antigravity')
        self.set_roster({'schema_version': 2, 'harnesses': {h: {'roles': {'reviewers': entries}} for h in hosts}})
        for host in hosts:
            with self.subTest(host=host):
                expected = ['p01/m01', 'p02/m01', 'P01/m01'] if host == 'paseo' else ['m01', 'm02', 'M01']
                self.assertEqual(self.reader.reviewer_models(host, self.path), expected)


class TestReviewRecordIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-r1-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))
        use_roster(self, self.tmp)
        self.q_path = os.path.join(self.tmp, 'QUEUE.json')
        self.l_path = os.path.join(self.tmp, 'MERGE_LEDGER.jsonl')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'init').returncode, 0)
        with open(self.q_path, encoding='utf-8') as f:
            q = json.load(f)
        q['slots'] = {
            'w1': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
            'w2': {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'},
        }
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        spec = importlib.util.spec_from_file_location('_refinery_review_r1', os.path.join(REF_SCRIPTS, '_review.py'))
        self.review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.review)

    def _load_q(self):
        with open(self.q_path, encoding='utf-8') as f:
            return json.load(f)

    def _reserve_slot(self, slot, ticket):
        q = self._load_q()
        q['slots'][slot] = {'status': 'IN_PROGRESS', 'ticket_id': ticket, 'dispatch_state': 'PREPARED'}
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

    def _load_rows(self):
        rows = []
        with open(self.l_path, encoding='utf-8') as f:
            for line in f:
                s = line.strip()
                if s:
                    rows.append(json.loads(s))
        return rows

    def _cp(self, *args):
        return run_tool(CP_PY, self.tmp, *args)

    def test_ra_a1_a2_review_chain_survives_later_run_start(self):
        sha = '1' * 40
        # R-A / A1: approved chain in run 1 survives a later RUN_START on the promote path.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        info1, err1 = self.review.resolve_review(self._load_rows(), 'T1', sha)
        self.assertIsNone(err1)
        self.assertTrue(info1['family_independent'])

        # Second RUN_START with lead_model in the author's family (fernal): T1 still resolves under run 1 (A1).
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m51', 'goal=s2').returncode, 0)
        rows = self._load_rows()
        info_after, err_after = self.review.resolve_review(rows, 'T1', sha)
        self.assertIsNone(err_after)
        self.assertTrue(info_after['family_independent'])

        # A2: a row that no RUN_START precedes is not a chain row.
        sha_pre = '3' * 40
        pre_rows = [
            {'event': 'DISPATCH', 'ticket': 'TPRE', 'task_id': 'pre-w', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TPRE', 'task_id': 'pre-w', 'status': 'READY', 'worker_sha': sha_pre},
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'TPRE', 'task_id': 'pre-r', 'role': 'review', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1-readonly', 'review_sha': sha_pre},
            {'event': 'RECEIPT', 'ticket': 'TPRE', 'task_id': 'pre-r', 'status': 'APPROVED'},
            {'event': 'REVIEW', 'ticket': 'TPRE', 'task_id': 'pre-r', 'candidate_sha': sha_pre, 'verdict': 'APPROVED'},
        ]
        info_pre, err_pre = self.review.resolve_review(pre_rows, 'TPRE', sha_pre)
        self.assertIsNone(info_pre)
        self.assertIn('writer DISPATCH+RECEIPT', err_pre)

    def test_a3_append_path_accepts_chain_rows_before_latest_run_start(self):
        sha = '4' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        # Restart between receipt and verdict
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=s2').returncode, 0)
        r = self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED')
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'fernal')
        self.assertEqual(rec['reviewer_family'], 'cirrel')

    def test_a4_later_rework_in_later_run_defeats_earlier_approved(self):
        sha = '5' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=s2').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-2', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-2', 'status=REWORK').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-2', f'candidate_sha={sha}', 'verdict=REWORK').returncode, 0)

        info, err = self.review.resolve_review(self._load_rows(), 'T1', sha)
        self.assertIsNone(info)
        self.assertIn('not APPROVED', err)

    def test_a5_a6_degraded_not_inherited_full_survives_degraded_and_no_run_start(self):
        sha_deg = '6' * 40
        sha_full = '7' * 40
        # A6: no RUN_START refused as today
        info_empty, err_empty = self.review.resolve_review([], 'T1', sha_deg)
        self.assertIsNone(info_empty)
        self.assertIn('missing RUN_START', err_empty)

        # Degraded approval in run 1 -> valid while latest run is degraded, refused once latest run is Full (A5).
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=claude-code', 'lead_model=m01', 'goal=deg').returncode, 0)
        self._reserve_slot('w1', 'TDEG')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TDEG', 'task_id=wd', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TDEG', 'task_id=wd', 'status=READY', f'worker_sha={sha_deg}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TDEG', 'task_id=rd', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha_deg}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TDEG', 'task_id=rd', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TDEG', 'task_id=rd', f'candidate_sha={sha_deg}', 'verdict=APPROVED').returncode, 0)

        info_d1, err_d1 = self.review.resolve_review(self._load_rows(), 'TDEG', sha_deg)
        self.assertIsNone(err_d1)
        self.assertFalse(info_d1['family_independent'])

        # Run 2 is Full: TDEG must now be refused when require_full_independence=True; TFULL recorded here is independent.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=full').returncode, 0)
        info_d2, err_d2 = self.review.resolve_review(self._load_rows(), 'TDEG', sha_deg, require_full_independence=True)
        self.assertIsNone(info_d2)
        self.assertIn('family_independent=true', err_d2)

        self._reserve_slot('w2', 'TFULL')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TFULL', 'task_id=wf', 'role=implementation', 'model=m51', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TFULL', 'task_id=wf', 'status=READY', f'worker_sha={sha_full}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TFULL', 'task_id=rf', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha_full}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TFULL', 'task_id=rf', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TFULL', 'task_id=rf', f'candidate_sha={sha_full}', 'verdict=APPROVED').returncode, 0)

        # Run 3 is Degraded again: TFULL recorded under Full harness with independence true stays valid (A5).
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=codex-cli', 'lead_model=m51', 'goal=deg2').returncode, 0)
        info_f3, err_f3 = self.review.resolve_review(self._load_rows(), 'TFULL', sha_full, require_full_independence=True)
        self.assertIsNone(err_f3)
        self.assertTrue(info_f3['family_independent'])

    def test_review_reads_recorded_row_families(self):
        for row, expected in (
            ({'family': 'azurel'}, None),
            ({'model': None, 'family': 'azurel'}, None),
            ({'model': '  ', 'family': 'azurel'}, None),
            ({'model': [], 'family': 'azurel'}, 'unknown'),
            ({'model': 'm01'}, 'unknown'),
            ({'model': 'm01', 'family': ['azurel']}, 'unknown'),
            ({'model': 'm01', 'family': '  '}, 'unknown'),
            ({'model': 'm01', 'family': 'unknown'}, 'unknown'),
            ({'model': 'm01', 'family': 'brinel'}, 'brinel'),
        ):
            with self.subTest(row=row):
                self.assertEqual(self.review._model_field(row), expected)

    def test_review_mode_read_from_stored_run(self):
        fields = ({}, {'review_mode': 'one-family'}, {'review_mode': 'cross-family'},
                  *({'review_mode': v} for v in (' one-family ', 'ONE-FAMILY', '', None, False, 7, [], {})))
        for host in ('t3-code', 'paseo', 'claude-code', 'codex-cli', 'antigravity'):
            for supplied in fields:
                with self.subTest(host=host, supplied=supplied):
                    expected = host in ('t3-code', 'paseo') and supplied.get('review_mode') != 'one-family'
                    self.assertIs(self.review.run_is_cross_family(dict(harness=host, **supplied)), expected)

    def test_a7_degraded_run_anywhere_in_chain_disables_independence(self):
        sha = '8' * 40
        rs_full = {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'}
        rs_deg = {'event': 'RUN_START', 'harness': 'claude-code', 'lead_model': 'm01'}
        w_disp = {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'}
        w_rcpt = {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha}
        r_disp = {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'r1', 'role': 'review', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1-readonly', 'review_sha': sha}
        r_rcpt = {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'r1', 'status': 'APPROVED'}
        rev = {'event': 'REVIEW', 'ticket': 'T1', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}

        cases = {
            'writer_dispatch_degraded': [rs_deg, w_disp, rs_full, w_rcpt, r_disp, r_rcpt],
            'writer_receipt_degraded': [rs_full, w_disp, rs_deg, w_rcpt, rs_full, r_disp, r_rcpt],
            'reviewer_dispatch_degraded': [rs_full, w_disp, w_rcpt, rs_deg, r_disp, rs_full, r_rcpt],
            'reviewer_receipt_degraded': [rs_full, w_disp, w_rcpt, r_disp, rs_deg, r_rcpt, rs_full],
        }
        one_family_full_host = dict(rs_full, review_mode='one-family')
        for name, base_prefix in cases.items():
            for one_family in (rs_deg, one_family_full_host):
                prefix = [one_family if row is rs_deg else row for row in base_prefix]
                with self.subTest(case=name, harness=one_family['harness']):
                    # A cross-family latest run must refuse an approval from a mixed chain.
                    info_req, err_req = self.review.resolve_review(prefix, 'T1', sha, pending_review=dict(rev), require_full_independence=True)
                    self.assertIsNone(info_req)
                    self.assertIn('family_independent=true', err_req)
                    info_noreq, err_noreq = self.review.resolve_review(prefix, 'T1', sha, pending_review=dict(rev), require_full_independence=False)
                    self.assertIsNone(err_noreq)
                    self.assertFalse(info_noreq['family_independent'])
                    claimed = dict(rev, family_independent=True)
                    info, err = self.review.resolve_review(prefix, 'T1', sha, pending_review=claimed, require_full_independence=False)
                    self.assertIsNone(info)
                    self.assertIn('refused forged family_independent=true', err)

    def test_cross_family_approval_survives_later_one_family_run_on_full_host(self):
        sha = '8' * 40
        rows = [
            dict(event='RUN_START', harness='paseo', lead_model='p01/m01', review_mode='cross-family'),
            dict(event='DISPATCH', ticket='T1', task_id='w1', role='implementation', model='p01/m01', family='azurel'),
            dict(event='RECEIPT', ticket='T1', task_id='w1', worker_sha=sha),
            dict(event='DISPATCH', ticket='T1', task_id='r1', role='review', model='p02/m01', family='brinel', review_sha=sha),
            dict(event='RECEIPT', ticket='T1', task_id='r1', status='APPROVED'),
            dict(event='REVIEW', ticket='T1', task_id='r1', candidate_sha=sha, verdict='APPROVED', family_independent=True),
            dict(event='RUN_START', harness='paseo', lead_model='p01/m01', review_mode='one-family'),
        ]
        info, err = self.review.resolve_review(rows, 'T1', sha)
        self.assertIsNone(err)
        self.assertTrue(info['family_independent'])

    def test_rb_b1_b2_b3_b4_author_union_and_evidence_role(self):
        sha1 = '9' * 40
        sha2 = 'a' * 40
        sha3 = 'b' * 40
        # B1: role_kind('evidence') == 'evidence'
        self.assertEqual(self.review.role_kind('evidence'), 'evidence')
        self.assertEqual(self.review.role_kind('EVIDENCE'), 'evidence')

        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m21', 'goal=rb').returncode, 0)

        # R-B part 1 + B2 + B3: writer(fernal) + role=test(cirrel) -> fernal review refused naming both; azurel accepted with author_families.
        self._reserve_slot('w1', 'TRB1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=w-rb1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=w-rb1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self._reserve_slot('w1', 'TRB1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=t-rb1', 'role=test', 'model=m21', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=t-rb1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=r-m51', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=r-m51', 'status=APPROVED').returncode, 0)
        r_ref = self._cp('event', 'REVIEW', 'ticket=TRB1', 'task_id=r-m51', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_ref.returncode, 0)
        self.assertIn('cirrel', r_ref.stderr)
        self.assertIn('fernal', r_ref.stderr)

        # Distinct family reviewer (azurel) is accepted; author_family stays earliest ('fernal') and author_families is sorted list.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=r-m01', 'role=review', 'model=m01', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=r-m01', 'status=APPROVED').returncode, 0)
        r_ok = self._cp('event', 'REVIEW', 'ticket=TRB1', 'task_id=r-m01', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        rec = json.loads(r_ok.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'fernal')
        self.assertEqual(rec['author_families'], ['cirrel', 'fernal'])

        # R-B parts 2 & 3 + B1 slot lease behavior: role=evidence binds and releases slot, is never author or reviewer.
        self._reserve_slot('w2', 'TRB2')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=w-rb2', 'role=implementation', 'model=m51', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=w-rb2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        self._reserve_slot('w2', 'TRB2')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=ev-rb2', 'role=evidence', 'model=m21', 'slot=w2').returncode, 0)
        slot_mid = self._load_q()['slots']['w2']
        self.assertEqual(slot_mid['task_id'], 'ev-rb2')
        self.assertEqual(slot_mid['dispatch_state'], 'DISPATCHED')
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=ev-rb2', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertEqual(self._load_q()['slots']['w2']['status'], 'IDLE')

        # Part 3: with role=evidence, a fernal reviewer is STILL refused.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=r2-m51', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=r2-m51', 'status=APPROVED').returncode, 0)
        self.assertNotEqual(self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=r2-m51', f'candidate_sha={sha2}', 'verdict=APPROVED').returncode, 0)

        # Part 2: with role=evidence, a cirrel reviewer IS accepted, author_family=fernal, no author_families key.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=r2-m21', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=r2-m21', 'status=APPROVED').returncode, 0)
        r_ev_ok = self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=r2-m21', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertEqual(r_ev_ok.returncode, 0, r_ev_ok.stderr)
        rec2 = json.loads(r_ev_ok.stdout.strip())
        self.assertTrue(rec2['family_independent'])
        self.assertEqual(rec2['author_family'], 'fernal')
        self.assertNotIn('author_families', rec2)

        # B1: evidence is never an author (sole evidence receipt cannot satisfy writer requirement) and never a reviewer.
        self._reserve_slot('w2', 'TEVONLY')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TEVONLY', 'task_id=ev-only', 'role=evidence', 'model=m51', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TEVONLY', 'task_id=ev-only', 'status=READY', f'worker_sha={sha3}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TEVONLY', 'task_id=r3-m21', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha3}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TEVONLY', 'task_id=r3-m21', 'status=APPROVED').returncode, 0)
        r_no_author = self._cp('event', 'REVIEW', 'ticket=TEVONLY', 'task_id=r3-m21', f'candidate_sha={sha3}', 'verdict=APPROVED')
        self.assertNotEqual(r_no_author.returncode, 0)
        self.assertIn('writer DISPATCH+RECEIPT', r_no_author.stderr)
        r_ev_as_rev = self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=ev-rb2', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_ev_as_rev.returncode, 0)
        self.assertIn('review DISPATCH', r_ev_as_rev.stderr)

        # B3: writer receipt with empty/whitespace model refused; unknown family in union makes independence false.
        rows_missing = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'wm1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'wm1', 'status': 'READY', 'worker_sha': sha3},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'wm2', 'role': 'test', 'model': '   ', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'wm2', 'status': 'READY', 'worker_sha': sha3},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'rm1', 'role': 'review', 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha3},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'rm1', 'status': 'APPROVED'},
        ]
        info_m, err_m = self.review.resolve_review(rows_missing, 'TM', sha3, pending_review={'event': 'REVIEW', 'ticket': 'TM', 'task_id': 'rm1', 'candidate_sha': sha3, 'verdict': 'APPROVED'})
        self.assertIsNone(info_m)
        self.assertIn('missing model', err_m)

        rows_unk = [dict(r) for r in rows_missing]
        rows_unk[3].update(model='m93', family='unknown')
        info_u, err_u = self.review.resolve_review(rows_unk, 'TM', sha3, pending_review={'event': 'REVIEW', 'ticket': 'TM', 'task_id': 'rm1', 'candidate_sha': sha3, 'verdict': 'APPROVED'})
        self.assertIsNone(info_u)
        self.assertIn('fernal', err_u)
        self.assertIn('unknown', err_u)

    def test_b2_task_id_reuse_across_tickets_keeps_both_author_families(self):
        sha = 'f' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'x', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'x', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'x', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'y', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'y', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'm51', 'family': 'fernal', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        for label, rows, pending in (
            ('append', base_rows, rev),
            ('promote', base_rows + [rev], None),
        ):
            with self.subTest(path=label):
                info, err = self.review.resolve_review(rows, 'T', sha, pending_review=pending)
                self.assertIsNone(info)
                self.assertIn('cirrel', err)
                self.assertIn('fernal', err)

    def test_b2_task_id_reuse_across_tickets_single_writer_resolves(self):
        sha = 'e' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'x', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'x', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'x', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'm51', 'family': 'fernal', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        for label, rows, pending in (
            ('append', base_rows, rev),
            ('promote', base_rows + [rev], None),
        ):
            with self.subTest(path=label):
                info, err = self.review.resolve_review(rows, 'T', sha, pending_review=pending)
                self.assertIsNone(err)
                self.assertTrue(info['family_independent'])
                self.assertEqual(info['author_family'], 'cirrel')
                self.assertEqual(info['author_families'], ['cirrel'])

    def test_d1_d2_d3_review_receipt_status_review_sha_and_verdict_match(self):
        sha = 'd' * 40
        other_sha = 'e' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=d').returncode, 0)
        self._reserve_slot('w1', 'TD1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=w-d1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=w-d1', 'status=READY', f'worker_sha={sha}').returncode, 0)

        # D1: non-verdict review receipt status refused naming allowed values
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=r-d1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        for bad_st in ('DONE', 'READY', 'OK'):
            r_bad = self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=r-d1', f'status={bad_st}')
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse review receipt status={bad_st}')
            for allowed in ('APPROVED', 'REWORK', 'BLOCKED', 'CANCELLED', 'FAILED'):
                self.assertIn(allowed, r_bad.stderr)

        # D1: mismatched review_sha on review receipt refused; matching (case-insensitive) accepted
        r_mism = self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=r-d1', 'status=APPROVED', f'review_sha={other_sha}')
        self.assertNotEqual(r_mism.returncode, 0)
        self.assertIn('review_sha', r_mism.stderr)
        r_short = self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=r-d1', 'status=APPROVED', 'review_sha=dddd')
        self.assertNotEqual(r_short.returncode, 0)

        # D1: all 5 allowed statuses accepted (case-insensitive, first token) + D2: REWORK requires REWORK receipt
        for idx, st in enumerate(('blocked waiting', 'Cancelled', 'failed timeout')):
            rtid = f'r-nonrw-{idx}'
            self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', f'task_id={rtid}', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
            r_rc = self._cp('event', 'RECEIPT', 'ticket=TD1', f'task_id={rtid}', f'status={st}', f'review_sha={sha.upper()}')
            self.assertEqual(r_rc.returncode, 0, r_rc.stderr)
            r_rev = self._cp('event', 'REVIEW', 'ticket=TD1', f'task_id={rtid}', f'candidate_sha={sha}', 'verdict=REWORK')
            self.assertNotEqual(r_rev.returncode, 0, f'REVIEW REWORK must refuse receipt status={st}')

        # Matching REWORK receipt -> REVIEW REWORK accepted
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=r-rw', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=r-rw', 'status=rework 2 findings', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TD1', 'task_id=r-rw', f'candidate_sha={sha}', 'verdict=REWORK').returncode, 0)

        # D2 + D3: stored legacy REWORK row with non-REWORK receipt status is NOT re-validated on load,
        # and promote path fails with today's "not APPROVED" message before any receipt-status comparison for REWORK.
        legacy_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'TLEG', 'task_id': 'wl', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TLEG', 'task_id': 'wl', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'TLEG', 'task_id': 'rl', 'role': 'review', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'TLEG', 'task_id': 'rl', 'status': 'NEEDS_CHANGES'},
            {'event': 'REVIEW', 'ticket': 'TLEG', 'task_id': 'rl', 'candidate_sha': sha, 'verdict': 'REWORK'},
        ]
        info_leg, err_leg = self.review.resolve_review(legacy_rows, 'TLEG', sha)
        self.assertIsNone(info_leg)
        self.assertIn("is 'REWORK', not APPROVED", err_leg)

    def test_b2_json_type_distinct_identifiers_witness(self):
        sha = '1' * 40
        # E1 via cp.py: non-string task_id (int 1, bool true) is refused at entry.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=b2-type').returncode, 0)
        self._reserve_slot('w1', 'T')
        r_d1 = self._cp('event', 'DISPATCH', 'ticket=T', 'task_id:=1', 'role=implementation', 'model=m51', 'slot=w1')
        self.assertNotEqual(r_d1.returncode, 0)
        self.assertIn('task_id', r_d1.stderr)
        self.assertIn('task_id=value', r_d1.stderr)
        self._reserve_slot('w2', 'U')
        r_d2 = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=true', 'role=implementation', 'model=m21', 'slot=w2')
        self.assertNotEqual(r_d2.returncode, 0)
        self.assertIn('task_id', r_d2.stderr)
        self.assertIn('task_id=value', r_d2.stderr)
        r_rc = self._cp('event', 'RECEIPT', 'ticket=T', 'task_id:=true', 'status=READY', f'worker_sha={sha}')
        self.assertNotEqual(r_rc.returncode, 0)
        self.assertIn('task_id', r_rc.stderr)
        self.assertIn('task_id=value', r_rc.stderr)

        # Non-string ticket arguments (bool, int) are refused by the kept argument check.
        rows_tkt = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 1, 'task_id': 'w-num', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 1, 'task_id': 'w-num', 'status': 'READY', 'worker_sha': sha},
        ]
        for bad_tkt in (True, 1):
            info_tkt, err_tkt = self.review.resolve_review(
                rows_tkt, bad_tkt, sha,
                pending_review={'event': 'REVIEW', 'ticket': bad_tkt, 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
            )
            self.assertIsNone(info_tkt)
            self.assertIn('non-empty string', err_tkt)

    def test_d2_non_bool_lead_fast_path_refused_and_bool_false_checks_verdict(self):
        sha = '2' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=d2-fp').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=w-1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=r', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=r', 'status=REWORK').returncode, 0)

        # String "false" from CLI lead_fast_path=false must be refused at entry naming lead_fast_path:=true/false.
        r_str = self._cp('event', 'REVIEW', 'ticket=T', 'task_id=r', f'candidate_sha={sha}', 'verdict=APPROVED', 'lead_fast_path=false')
        self.assertNotEqual(r_str.returncode, 0, f'should refuse string lead_fast_path=false; got stdout={r_str.stdout!r}')
        self.assertIn('lead_fast_path:=true', r_str.stderr)
        self.assertIn('lead_fast_path:=false', r_str.stderr)

        # Other non-boolean JSON values (int 1, null) are also refused at entry.
        for bad_arg in ('lead_fast_path:=1', 'lead_fast_path:=null'):
            r_bad = self._cp('event', 'REVIEW', 'ticket=T', 'task_id=r', f'candidate_sha={sha}', 'verdict=APPROVED', bad_arg)
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse {bad_arg}')
            self.assertIn('lead_fast_path:=true', r_bad.stderr)
            self.assertIn('lead_fast_path:=false', r_bad.stderr)

        # JSON boolean false (lead_fast_path:=false) enters delegated review and is refused for verdict mismatch.
        r_bool = self._cp('event', 'REVIEW', 'ticket=T', 'task_id=r', f'candidate_sha={sha}', 'verdict=APPROVED', 'lead_fast_path:=false')
        self.assertNotEqual(r_bool.returncode, 0)
        self.assertIn('RECEIPT status=APPROVED', r_bool.stderr)
        self.assertIn("'REWORK'", r_bool.stderr)

    def test_a8_deeply_nested_task_id_append_and_internal_error_refused(self):
        sha = '3' * 40
        deep_json = '[' * 600 + '1' + ']' * 600
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=a8-deep').returncode, 0)
        self._reserve_slot('w1', 'TDEEP')
        # E1 refuses deeply nested list task_id cleanly at entry without Traceback or RecursionError.
        r_disp = self._cp('event', 'DISPATCH', 'ticket=TDEEP', f'task_id:={deep_json}', 'role=implementation', 'model=m51', 'slot=w1')
        self.assertNotEqual(r_disp.returncode, 0)
        self.assertIn('task_id', r_disp.stderr)
        self.assertIn('task_id=value', r_disp.stderr)
        self.assertNotIn('Traceback', r_disp.stderr)
        self.assertNotIn('RecursionError', r_disp.stderr)
        r_rcpt = self._cp('event', 'RECEIPT', 'ticket=TDEEP', f'task_id:={deep_json}', 'status=READY', f'worker_sha={sha}')
        self.assertNotEqual(r_rcpt.returncode, 0)
        self.assertIn('task_id', r_rcpt.stderr)
        self.assertIn('task_id=value', r_rcpt.stderr)
        self.assertNotIn('Traceback', r_rcpt.stderr)
        self.assertNotIn('RecursionError', r_rcpt.stderr)

        deep_val = json.loads(deep_json)

        # An internal error raised during evaluation becomes a refusal naming the error type.
        valid_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
        ]
        valid_rev = {'event': 'REVIEW', 'ticket': 'T1', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        with unittest.mock.patch.object(self.review, '_model_field', side_effect=RuntimeError('synthetic boom')):
            info_boom, err_boom = self.review.resolve_review(valid_rows, 'T1', sha, pending_review=valid_rev)
        self.assertIsNone(info_boom)
        self.assertIsNotNone(err_boom)
        self.assertIn('RuntimeError', err_boom)

        # Neighbouring malformed rows and arguments never raise.
        for bad_rows, bad_pending in (
            (None, valid_rev),
            (42, None),
            ([None, 123, 'bad'] + valid_rows, 'not-a-dict'),
            ([{'event': 'RUN_START', 'harness': deep_val, 'lead_model': deep_val}], valid_rev),
            (valid_rows, {'event': 'REVIEW', 'ticket': 'T1', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': deep_val}),
        ):
            info_m, err_m = self.review.resolve_review(bad_rows, 'T1', sha, pending_review=bad_pending)
            self.assertIsNone(info_m)
            self.assertIsInstance(err_m, str)

    def test_b2_non_scalar_ids_non_string_ticket_and_delegated_task_id_refused(self):
        sha = '4' * 40
        # resolve_review with non-string or blank ticket (1, True, False, '', '   ', None, ['T']) is refused.
        for bad_tkt in (1, True, False, '', '   ', None, ['T']):
            with self.subTest(ticket=bad_tkt):
                rows_t = [
                    {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
                    {'event': 'DISPATCH', 'ticket': bad_tkt, 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
                    {'event': 'RECEIPT', 'ticket': bad_tkt, 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
                ]
                rev_t = {'event': 'REVIEW', 'ticket': bad_tkt, 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
                for path_name, rlist, pend in (('append', rows_t, rev_t), ('promote', rows_t + [rev_t], None)):
                    info, err = self.review.resolve_review(rlist, bad_tkt, sha, pending_review=pend)
                    self.assertIsNone(info, f'{path_name} should refuse ticket={bad_tkt!r}')
                    self.assertIn('non-empty string', err)

        # Delegated REVIEW with non-string task_id refused at E1; blank string refused by resolve_review.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=b2-del').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=w-1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=1', 'status=APPROVED').returncode, 0)

        for bad_arg in ('task_id:=1', 'task_id:=true', 'task_id:=["1"]', 'task_id:={"id":"1"}', 'task_id:=null'):
            r_bad = self._cp('event', 'REVIEW', 'ticket=T', bad_arg, f'candidate_sha={sha}', 'verdict=APPROVED')
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse delegated REVIEW with {bad_arg}; stdout={r_bad.stdout!r}')
            self.assertIn('task_id', r_bad.stderr)
            self.assertIn('task_id=value', r_bad.stderr)
        r_blank = self._cp('event', 'REVIEW', 'ticket=T', 'task_id=   ', f'candidate_sha={sha}', 'verdict=APPROVED')
        self.assertNotEqual(r_blank.returncode, 0)
        self.assertIn('REVIEW refused:', r_blank.stderr)

    def test_d1_review_receipt_null_review_sha_refused_via_cp(self):
        sha = '6' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=d1-null').returncode, 0)
        self._reserve_slot('w1', 'TD1N')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1N', 'task_id=w-d1n', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1N', 'task_id=w-d1n', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1N', 'task_id=r-d1n', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)

        for bad_arg in ('review_sha:=null', 'review_sha:=123', 'review_sha:=true', 'review_sha:=["x"]'):
            r_bad = self._cp('event', 'RECEIPT', 'ticket=TD1N', 'task_id=r-d1n', 'status=APPROVED', bad_arg)
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse review RECEIPT with {bad_arg}; stdout={r_bad.stdout!r}')
            self.assertIn('review_sha', r_bad.stderr)
            self.assertIn('review_sha=value', r_bad.stderr)

        # Omitting review_sha remains accepted.
        r_ok = self._cp('event', 'RECEIPT', 'ticket=TD1N', 'task_id=r-d1n', 'status=APPROVED')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

    def test_d1_same_ticket_dispatch_cross_ticket_review_does_not_block_writer_receipt(self):
        sha = '7' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=d1-w1').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=x', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=U', 'task_id=x', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha}').returncode, 0)

        r_writer = self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=x', 'status=READY', f'worker_sha={sha}')
        self.assertEqual(r_writer.returncode, 0, r_writer.stderr)
        rec = json.loads(r_writer.stdout.splitlines()[0])
        self.assertEqual(rec['ticket'], 'T')
        self.assertEqual(rec['task_id'], 'x')
        self.assertEqual(rec['status'], 'READY')
        self.assertEqual(rec['worker_sha'], sha)

        # When no DISPATCH has the same task_id and ticket, D1 does not apply.
        r_other = self._cp('event', 'RECEIPT', 'ticket=V', 'task_id=x', 'status=READY', f'worker_sha={sha}')
        self.assertEqual(r_other.returncode, 0, r_other.stderr)

    def test_d1_same_ticket_dispatch_later_writer_does_not_bypass_review_receipt_check(self):
        sha = '8' * 40
        other_sha = '9' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=d1-w2').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=U', 'task_id=x', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha}').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=x', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)

        r_bad_sha = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id=x', 'status=APPROVED', f'review_sha={other_sha}')
        self.assertNotEqual(r_bad_sha.returncode, 0, f'should refuse mismatched review_sha; stdout={r_bad_sha.stdout!r}')
        self.assertIn('review_sha', r_bad_sha.stderr)

        r_null_sha = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id=x', 'status=APPROVED', 'review_sha:=null')
        self.assertNotEqual(r_null_sha.returncode, 0, f'should refuse null review_sha; stdout={r_null_sha.stdout!r}')
        self.assertIn('review_sha', r_null_sha.stderr)
        self.assertIn('review_sha=value', r_null_sha.stderr)

        r_bad_st = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id=x', 'status=READY')
        self.assertNotEqual(r_bad_st.returncode, 0, f'should refuse non-verdict status; stdout={r_bad_st.stdout!r}')
        self.assertIn('APPROVED', r_bad_st.stderr)

        r_ok = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id=x', 'status=APPROVED', f'review_sha={sha}')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)

        # E1 refuses non-string task_id:=1 and task_id:=true at entry on DISPATCH and RECEIPT.
        r_d_int = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=1', 'role=review', 'model=m21', 'slot=w2-readonly', f'review_sha={sha}')
        self.assertNotEqual(r_d_int.returncode, 0)
        self.assertIn('task_id', r_d_int.stderr)
        self.assertIn('task_id=value', r_d_int.stderr)
        self._reserve_slot('w2', 'U')
        r_d_bool = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=true', 'role=implementation', 'model=m51', 'slot=w2')
        self.assertNotEqual(r_d_bool.returncode, 0)
        self.assertIn('task_id', r_d_bool.stderr)
        self.assertIn('task_id=value', r_d_bool.stderr)
        r_typed = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id:=1', 'status=APPROVED', 'review_sha:=null')
        self.assertNotEqual(r_typed.returncode, 0, f'should refuse task_id:=1 / review_sha:=null; stdout={r_typed.stdout!r}')
        self.assertIn('task_id', r_typed.stderr)
        self.assertIn('task_id=value', r_typed.stderr)

    def test_e1_entry_rejects_malformed_typed_fields_without_mutating_state(self):
        sha = 'a' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=e1').returncode, 0)
        self._reserve_slot('w1', 'TE1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TE1', 'task_id=w-e1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TE1', 'task_id=w-e1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TE1', 'task_id=r-e1', 'role=review', 'model=m21', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TE1', 'task_id=r-e1', 'status=APPROVED').returncode, 0)
        self._reserve_slot('w2', 'TE1')

        def _snap():
            with open(self.l_path, 'rb') as f:
                ledger_bytes = f.read()
            with open(self.q_path, 'rb') as f:
                queue_bytes = f.read()
            return ledger_bytes, queue_bytes

        text_templates = {
            'harness': ('RUN_START', ['lead_model=m01']),
            'lead_model': ('RUN_START', ['harness=t3-code']),
            'ticket': ('DISPATCH', ['task_id=w-bad', 'role=implementation', 'model=m51', 'slot=w2']),
            'task_id': ('DISPATCH', ['ticket=TE1', 'role=implementation', 'model=m51', 'slot=w2']),
            'role': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'model=m51', 'slot=w2']),
            'model': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'role=implementation', 'slot=w2']),
            'slot': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'role=implementation', 'model=m51']),
            'review_sha': ('DISPATCH', ['ticket=TE1', 'task_id=r-bad', 'role=review', 'model=m21', 'slot=w1-readonly']),
            'status': ('RECEIPT', ['ticket=TE1', 'task_id=w-e1']),
            'worker_sha': ('RECEIPT', ['ticket=TE1', 'task_id=w-e1', 'status=READY']),
            'candidate_sha': ('REVIEW', ['ticket=TE1', 'task_id=r-e1', 'verdict=APPROVED']),
            'verdict': ('REVIEW', ['ticket=TE1', 'task_id=r-e1', f'candidate_sha={sha}']),
        }
        bad_json_values = ('1', 'true', 'null', '["x"]', '{"a":1}')

        for field, (ev, base_args) in text_templates.items():
            for raw_json in bad_json_values:
                with self.subTest(field=field, value=raw_json):
                    before = _snap()
                    r = self._cp('event', ev, *base_args, f'{field}:={raw_json}')
                    self.assertNotEqual(r.returncode, 0, f'{ev} with {field}:={raw_json} must be refused; stdout={r.stdout!r}')
                    self.assertIn(field, r.stderr)
                    self.assertIn(f'{field}=value', r.stderr)
                    self.assertEqual(_snap(), before, f'state mutated on refused {ev} {field}:={raw_json}')

        # FLAG fields given as string key=true (and non-bool JSON) are refused naming key:=true / key:=false.
        for field in ('lead_fast_path', 'family_independent'):
            for bad_arg in (f'{field}=true', f'{field}=false', f'{field}:=1', f'{field}:=null'):
                with self.subTest(flag=field, arg=bad_arg):
                    before = _snap()
                    r = self._cp('event', 'REVIEW', 'ticket=TE1', 'task_id=r-e1', f'candidate_sha={sha}', 'verdict=APPROVED', bad_arg)
                    self.assertNotEqual(r.returncode, 0, f'REVIEW with {bad_arg} must be refused; stdout={r.stdout!r}')
                    self.assertIn(field, r.stderr)
                    self.assertIn(f'{field}:=true', r.stderr)
                    self.assertIn(f'{field}:=false', r.stderr)
                    self.assertEqual(_snap(), before, f'state mutated on refused REVIEW {bad_arg}')

        # Dotted key that turns a TEXT or FLAG field into an object is refused; other dotted keys stay allowed.
        before = _snap()
        r_dot_txt = self._cp('event', 'DISPATCH', 'ticket.a=1', 'task_id=w-dot', 'role=implementation', 'model=m51', 'slot=w2')
        self.assertNotEqual(r_dot_txt.returncode, 0, f'dotted TEXT key must be refused; stdout={r_dot_txt.stdout!r}')
        self.assertIn('ticket', r_dot_txt.stderr)
        self.assertIn('ticket=value', r_dot_txt.stderr)
        self.assertEqual(_snap(), before)

        r_dot_flag = self._cp('event', 'REVIEW', 'ticket=TE1', 'task_id=r-e1', f'candidate_sha={sha}', 'verdict=APPROVED', 'lead_fast_path.a=1')
        self.assertNotEqual(r_dot_flag.returncode, 0, f'dotted FLAG key must be refused; stdout={r_dot_flag.stdout!r}')
        self.assertIn('lead_fast_path', r_dot_flag.stderr)
        self.assertIn('lead_fast_path:=true', r_dot_flag.stderr)
        self.assertEqual(_snap(), before)

        r_dot_other = self._cp('event', 'DECISION', 'what=note', 'meta.a=1')
        self.assertEqual(r_dot_other.returncode, 0, r_dot_other.stderr)

    def test_writer_families_shared_rule_across_rounds(self):
        sha_x = '1' * 40
        sha_y = '2' * 40
        # Round 1: DISPATCH(fernal) + RECEIPT(executed model=emberel) + unpaired DISPATCH(brinel) + evidence(azurel)
        # Other ticket U reuses task_id=w1 with havel (must not leak into T).
        # Round 2: DISPATCH(cirrel) + RECEIPT(worker_sha=sha_y).
        rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'w1', 'role': 'implementation', 'model': 'm71', 'family': 'havel', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'U', 'task_id': 'w1', 'status': 'READY', 'model': 'm31', 'family': 'dunel', 'worker_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w1', 'status': 'READY', 'model': 'm41', 'family': 'emberel', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w-abort', 'role': 'implementation', 'model': 'm11', 'family': 'brinel', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'ev1', 'role': 'evidence', 'model': 'm01', 'family': 'azurel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'ev1', 'status': 'READY', 'model': 'm02', 'family': 'azurel', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w2', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
        ]
        self.assertEqual(self.review.writer_families(rows, 'T'), {'fernal', 'emberel', 'brinel', 'cirrel'})

        # Every prior-round writer family (fernal, emberel, brinel) and current-round family (cirrel) is refused.
        for model in ('m52', 'm42', 'm12', 'm22'):
            with self.subTest(refused_reviewer=model):
                r_rows = rows + [
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': model, 'family': MODEL_FAMILIES[model], 'slot': 'w1-readonly', 'review_sha': sha_y},
                    {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
                info_a, err_a = self.review.resolve_review(r_rows, 'T', sha_y, pending_review=rev)
                self.assertIsNone(info_a)
                self.assertIn('family_independent=true', err_a)
                info_p, err_p = self.review.resolve_review(r_rows + [dict(rev, family_independent=True)], 'T', sha_y)
                self.assertIsNone(info_p)
                self.assertIn('forged family_independent=true', err_p)

        # Evidence-only family (azurel) and other-ticket families (havel, dunel) are allowed;
        # a later writer DISPATCH recorded AFTER the stored REVIEW in the reviewer's family
        # makes that approval not family-independent and refuses it on a Full host, while
        # a post-approval writer DISPATCH in a different known family or on another ticket does not.
        for model in ('m01', 'm71', 'm31'):
            with self.subTest(allowed_reviewer=model):
                r_rows = rows + [
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r-ok', 'role': 'review', 'model': model, 'family': MODEL_FAMILIES[model], 'slot': 'w1-readonly', 'review_sha': sha_y},
                    {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r-ok', 'status': 'APPROVED'},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r-ok', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
                info_a, err_a = self.review.resolve_review(r_rows, 'T', sha_y, pending_review=rev)
                self.assertIsNone(err_a)
                self.assertTrue(info_a['family_independent'])
                self.assertEqual(info_a['author_families'], ['brinel', 'cirrel', 'emberel', 'fernal'])
                after_same_fam = r_rows + [
                    dict(rev, family_independent=True),
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w-later', 'role': 'implementation', 'model': model, 'family': MODEL_FAMILIES[model], 'slot': 'w1'},
                ]
                info_p, err_p = self.review.resolve_review(after_same_fam, 'T', sha_y)
                self.assertIsNone(info_p)
                self.assertIn('T', err_p)
                self.assertIn('family_independent=true', err_p)
                after_other_ticket = r_rows + [
                    dict(rev, family_independent=True),
                    {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'w-later', 'role': 'implementation', 'model': model, 'family': MODEL_FAMILIES[model], 'slot': 'w1'},
                ]
                info_u, err_u = self.review.resolve_review(after_other_ticket, 'T', sha_y)
                self.assertIsNone(err_u)
                self.assertTrue(info_u['family_independent'])

        # Degraded-chain rule unchanged: round 1 on Degraded host does not poison round 2 on Full host,
        # while round 1's writer family (fernal) is still refused on round 2.
        deg_then_full = [
            {'event': 'RUN_START', 'harness': 'claude-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w2', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r-m51', 'role': 'review', 'model': 'm51', 'family': 'fernal', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'r-m51', 'status': 'APPROVED'},
        ]
        info_df_bad, err_df_bad = self.review.resolve_review(
            deg_then_full, 'TD', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TD', 'task_id': 'r-m51', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_df_bad)
        self.assertIn('family_independent=true', err_df_bad)

        deg_then_full_ok = deg_then_full[:-2] + [
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r-m01', 'role': 'review', 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'r-m01', 'status': 'APPROVED'},
        ]
        info_df_ok, err_df_ok = self.review.resolve_review(
            deg_then_full_ok, 'TD', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TD', 'task_id': 'r-m01', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_df_ok)
        self.assertTrue(info_df_ok['family_independent'])

        # Missing model on an earlier round writer DISPATCH adds 'unknown' unless a paired RECEIPT supplies a model.
        blank_unpaired = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm01'},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w1', 'role': 'implementation', 'model': '   ', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w2', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'r1', 'role': 'review', 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        self.assertEqual(self.review.writer_families(blank_unpaired, 'TB'), {'cirrel', 'unknown'})
        info_bu, err_bu = self.review.resolve_review(
            blank_unpaired, 'TB', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TB', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_bu)
        self.assertIn('unknown', err_bu)

        blank_with_rcpt_model = blank_unpaired[:2] + [
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'w1', 'status': 'READY', 'model': 'm51', 'family': 'fernal', 'worker_sha': sha_x},
        ] + blank_unpaired[2:]
        self.assertEqual(self.review.writer_families(blank_with_rcpt_model, 'TB'), {'cirrel', 'fernal'})
        info_br, err_br = self.review.resolve_review(
            blank_with_rcpt_model, 'TB', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TB', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_br)
        self.assertTrue(info_br['family_independent'])

        # A read_only=True writer-role DISPATCH (and receipts paired with its task_id) is excluded from writer_families.
        ro_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'ro1', 'status': 'OK', 'model': 'm41', 'family': 'emberel'},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'r1', 'role': 'review', 'model': 'm02', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        self.assertEqual(self.review.writer_families(ro_rows, 'TRO'), {'fernal'})
        info_ro, err_ro = self.review.resolve_review(
            ro_rows, 'TRO', sha_x,
            pending_review={'event': 'REVIEW', 'ticket': 'TRO', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_ro)
        self.assertTrue(info_ro['family_independent'])
        self.assertEqual(info_ro['author_families'], ['fernal'])

        # A hand-recorded read_only=True DISPATCH paired with a RECEIPT naming a full 40-hex worker_sha
        # is counted as a writing round by both writer_families and candidate-specific writer pairs.
        ro_cand_rows = ro_rows[:3] + [
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'ro2', 'role': 'implementation', 'read_only': True, 'model': 'm01', 'family': 'azurel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'ro2', 'status': 'READY', 'worker_sha': sha_x},
        ] + ro_rows[5:]
        self.assertEqual(self.review.writer_families(ro_cand_rows, 'TRO'), {'fernal', 'azurel'})
        info_rc, err_rc = self.review.resolve_review(
            ro_cand_rows, 'TRO', sha_x,
            pending_review={'event': 'REVIEW', 'ticket': 'TRO', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_rc)
        self.assertIn('azurel', err_rc)

    def test_post_approval_writer_round_refused_at_promotion_check(self):
        sha_x = '1' * 40
        sha_y = '2' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TPOST', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'r1', 'role': 'review', 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'TPOST', 'task_id': 'r1', 'status': 'APPROVED'},
            {'event': 'REVIEW', 'ticket': 'TPOST', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED',
             'author_family': 'fernal', 'reviewer_family': 'azurel', 'family_independent': True},
        ]

        # Post-approval writer DISPATCH in reviewer's family -> refused with ticket name; not family-independent.
        after_disp = base_rows + [
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'w2', 'role': 'implementation', 'model': 'm02', 'family': 'azurel', 'slot': 'w1'},
        ]
        info_d, err_d = self.review.resolve_review(after_disp, 'TPOST', sha_x)
        self.assertIsNone(info_d)
        self.assertIn('TPOST', err_d)
        self.assertIn('family_independent=true', err_d)
        info_d_nr, err_d_nr = self.review.resolve_review(after_disp, 'TPOST', sha_x, require_full_independence=False)
        self.assertIsNone(err_d_nr)
        self.assertFalse(info_d_nr['family_independent'])
        self.assertEqual(info_d_nr['author_families'], ['azurel', 'fernal'])

        # Post-approval RECEIPT naming reviewer's family paired with a pre-approval writer DISPATCH -> refused.
        after_rcpt = base_rows + [
            {'event': 'RECEIPT', 'ticket': 'TPOST', 'task_id': 'w1', 'status': 'READY', 'model': 'm02', 'family': 'azurel', 'worker_sha': sha_y},
        ]
        info_r, err_r = self.review.resolve_review(after_rcpt, 'TPOST', sha_x)
        self.assertIsNone(info_r)
        self.assertIn('TPOST', err_r)
        self.assertIn('azurel', err_r)

        # Post-approval writer DISPATCH with blank model -> adds 'unknown' and is refused on Full host.
        after_unk = base_rows + [
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'w-unk', 'role': 'implementation', 'model': '   ', 'slot': 'w1'},
        ]
        info_u, err_u = self.review.resolve_review(after_unk, 'TPOST', sha_x)
        self.assertIsNone(info_u)
        self.assertIn('TPOST', err_u)
        self.assertIn('unknown', err_u)

        # Post-approval writer DISPATCH in a different known family -> still independent and allowed.
        after_other_fam = base_rows + [
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'w-m21', 'role': 'implementation', 'model': 'm21', 'family': 'cirrel', 'slot': 'w1'},
        ]
        info_g, err_g = self.review.resolve_review(after_other_fam, 'TPOST', sha_x)
        self.assertIsNone(err_g)
        self.assertTrue(info_g['family_independent'])
        self.assertEqual(info_g['author_families'], ['cirrel', 'fernal'])

        # Degraded host: post-approval writer DISPATCH in reviewer's family stays allowed (family_independent=False).
        deg_rows = [
            {'event': 'RUN_START', 'harness': 'claude-code', 'lead_model': 'm01'},
            *base_rows[1:5],
            {'event': 'REVIEW', 'ticket': 'TPOST', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED',
             'author_family': 'fernal', 'reviewer_family': 'azurel', 'family_independent': False},
            {'event': 'DISPATCH', 'ticket': 'TPOST', 'task_id': 'w2', 'role': 'implementation', 'model': 'm02', 'family': 'azurel', 'slot': 'w1'},
        ]
        info_deg, err_deg = self.review.resolve_review(deg_rows, 'TPOST', sha_x)
        self.assertIsNone(err_deg)
        self.assertFalse(info_deg['family_independent'])

    def test_readonly_writer_dispatch_with_worker_sha_consistent(self):
        sha_x = '3' * 40
        sha_y = '4' * 40
        # Round 1: read_only=True writer-role DISPATCH + RECEIPT naming full 40-hex worker_sha=sha_x (plus receipt model).
        # Round 2: normal writer DISPATCH(fernal) + RECEIPT(worker_sha=sha_y).
        rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TRO2', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': 'm01', 'family': 'azurel', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO2', 'task_id': 'ro1', 'status': 'READY', 'model': 'm41', 'family': 'emberel', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'TRO2', 'task_id': 'w2', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO2', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
        ]
        self.assertEqual(self.review.writer_families(rows, 'TRO2'), {'azurel', 'emberel', 'fernal'})

        # Reviewing round 2 (sha_y) with either azurel or emberel (from round 1's read_only+worker_sha) is refused.
        for bad_model in ('m02', 'm42'):
            with self.subTest(bad_model=bad_model):
                r_rows = rows + [
                    {'event': 'DISPATCH', 'ticket': 'TRO2', 'task_id': 'r1', 'role': 'review', 'model': bad_model, 'family': MODEL_FAMILIES[bad_model], 'slot': 'w1-readonly', 'review_sha': sha_y},
                    {'event': 'RECEIPT', 'ticket': 'TRO2', 'task_id': 'r1', 'status': 'APPROVED'},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'TRO2', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
                info, err = self.review.resolve_review(r_rows, 'TRO2', sha_y, pending_review=rev)
                self.assertIsNone(info)
                self.assertIn('TRO2', err)
                self.assertIn('family_independent=true', err)

        # A read_only writer-role DISPATCH whose paired RECEIPT has blank/non-SHA worker_sha stays excluded.
        non_sha_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TRO3', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly'},
            {'event': 'RECEIPT', 'ticket': 'TRO3', 'task_id': 'ro1', 'status': 'OK', 'worker_sha': 'none'},
            {'event': 'DISPATCH', 'ticket': 'TRO3', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO3', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
        ]
        self.assertEqual(self.review.writer_families(non_sha_rows, 'TRO3'), {'fernal'})

        # Blank-model read_only writer-role DISPATCH + worker_sha RECEIPT without model -> 'unknown';
        # with receipt model -> that family only (no 'unknown').
        ro_blank_no_rcpt_model = [
            {'event': 'DISPATCH', 'ticket': 'TRO4', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': '  ', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO4', 'task_id': 'ro1', 'status': 'READY', 'worker_sha': sha_x},
        ]
        self.assertEqual(self.review.writer_families(ro_blank_no_rcpt_model, 'TRO4'), {'unknown'})
        ro_blank_with_rcpt_model = [
            {'event': 'DISPATCH', 'ticket': 'TRO4', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': '  ', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO4', 'task_id': 'ro1', 'status': 'READY', 'model': 'm01', 'family': 'azurel', 'worker_sha': sha_x},
        ]
        self.assertEqual(self.review.writer_families(ro_blank_with_rcpt_model, 'TRO4'), {'azurel'})

        # Post-approval read_only writer-role DISPATCH + worker_sha RECEIPT in reviewer's family -> refused at promotion;
        # without worker_sha -> still allowed.
        approved = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'm61'},
            {'event': 'DISPATCH', 'ticket': 'TRO5', 'task_id': 'w1', 'role': 'implementation', 'model': 'm51', 'family': 'fernal', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO5', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'TRO5', 'task_id': 'r1', 'role': 'review', 'model': 'm01', 'family': 'azurel', 'slot': 'w1-readonly', 'review_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'TRO5', 'task_id': 'r1', 'status': 'APPROVED'},
            {'event': 'REVIEW', 'ticket': 'TRO5', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED',
             'author_family': 'fernal', 'reviewer_family': 'azurel', 'family_independent': True},
            {'event': 'DISPATCH', 'ticket': 'TRO5', 'task_id': 'ro-after', 'role': 'implementation', 'read_only': True, 'model': 'm02', 'family': 'azurel', 'slot': 'w1-readonly'},
            {'event': 'RECEIPT', 'ticket': 'TRO5', 'task_id': 'ro-after', 'status': 'OK'},
        ]
        info_ok, err_ok = self.review.resolve_review(approved, 'TRO5', sha_x)
        self.assertIsNone(err_ok)
        self.assertTrue(info_ok['family_independent'])
        approved_with_sha = approved + [
            {'event': 'RECEIPT', 'ticket': 'TRO5', 'task_id': 'ro-after', 'status': 'READY', 'worker_sha': sha_y},
        ]
        info_bad, err_bad = self.review.resolve_review(approved_with_sha, 'TRO5', sha_x)
        self.assertIsNone(info_bad)
        self.assertIn('TRO5', err_bad)
        self.assertIn('family_independent=true', err_bad)


if __name__ == '__main__':
    unittest.main()
