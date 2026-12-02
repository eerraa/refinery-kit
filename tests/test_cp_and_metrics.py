#!/usr/bin/env python3
"""Unit tests for Refinery v1 enforced control-plane (cp.py, _review.py, shared locks)."""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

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
        self.assertEqual(q, {'control_plane': 'refinery', 'schema_version': 1, 'integration_head': None, 'slots': {}})
        # Re-init refused
        self.assertNotEqual(run_tool(CP_PY, fresh, 'init').returncode, 0)

        # Reserved event & queue fields refused
        for args in (
            ('event', 'DECISION', 'what=x', 'event=REVIEW'),
            ('event', 'DECISION', 'what=x', 'ts.nested=1'),
            ('set', 'queue', 'control_plane=other'),
            ('set', 'queue', 'schema_version:=2'),
            ('set', 'queue', 'integration_head=abc'),
            ('event', 'PROMOTE', 'candidate_sha=abc', 'expected_head=def', 'target_branch=main'),
        ):
            r = run_tool(CP_PY, self.tmp, *args)
            self.assertNotEqual(r.returncode, 0, f'should refuse {args}')

    def test_2_case_collision_and_direct_in_progress_refused(self):
        r = run_tool(CP_PY, self.tmp, 'set', 'slot:W1', 'status=PINNED', 'ticket_id=T1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('collides in case', r.stderr)

        # Direct IDLE -> IN_PROGRESS and PINNED -> IN_PROGRESS refused
        r = run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=T1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('prepare --reserve', r.stderr)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=PINNED', 'ticket_id=T1').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=T1').returncode, 0)

    def test_3_dispatch_auto_binds_task_id_and_takeover_refused(self):
        self._reserve_slot('w1', 'T1')
        r = run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=task-1', 'role=implementation', 'model=gemini-pro', 'slot=w1')
        self.assertEqual(r.returncode, 0, r.stderr)
        slot = self.load_q()['slots']['w1']
        self.assertEqual(slot['task_id'], 'task-1')
        self.assertEqual(slot['dispatch_state'], 'DISPATCHED')

        # Active takeover by another ticket or task_id refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=T2').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=task-2', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)

    def test_4_readonly_dispatch_cannot_release_writer_lease(self):
        sha1 = '1' * 40
        self._reserve_slot('w1', 'T1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tr', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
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
        self.assertEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=PINNED', 'ticket_id=T1', 'task_id=t-pin', 'release_on=owner verdict').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=t-pin', 'status=APPROVED').returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'PINNED')

    def test_ticket_commands_are_gone(self):
        # A queue an older release left may hold tickets: no command reads or writes them.
        tickets = [{'id': 'T1', 'title': 'old work', 'status': 'IN_PROGRESS', 'worker_sha': None, 'approved_sha': None}]
        q = self.load_q()
        q.update(tickets=tickets, integration_head='a' * 40)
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
                             (('set', 'T1', 'status=DONE'), "cannot set 'T1': QUEUE.json keeps no tickets"),
                             (('set', 'T2', 'title=x'), "cannot set 'T2': QUEUE.json keeps no tickets"),
                             (('show', 'all'), 'QUEUE.json keeps no tickets'), (('show', 'T1'), 'QUEUE.json keeps no tickets')):
            r = run_tool(CP_PY, self.tmp, *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(needle, r.stderr, args)
        self.assertEqual(snap(), before)
        self.assertIn('usage: cp.py DIR (init|show|set|event) ...', run_tool(CP_PY, self.tmp).stderr)

        # show prints the integration head and the slots; set slot:, show slot:, event and init stay.
        r = run_tool(CP_PY, self.tmp, 'show')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ['control_plane refinery schema_version 1', f"integration_head {'a' * 12}",
                                                 'slot staging: IDLE  init', 'slot w1: IDLE  init', 'slot w2: IDLE  init'])
        self.assertEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=PINNED', 'ticket_id=T1', 'release_on=owner verdict').returncode, 0)
        r = run_tool(CP_PY, self.tmp, 'show', 'slot:w1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)['w1']['status'], 'PINNED')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DECISION', 'what=x').returncode, 0)
        self.assertEqual(self.load_q()['tickets'], tickets)

        # Promotion records the PROMOTE row and integration head and writes no ticket status or approved_sha.
        sys.path.insert(0, REF_SCRIPTS)
        import _promote as ref_promote  # noqa: E402
        import _state as ref_state  # noqa: E402
        cand = 'b' * 40
        ref_promote.record_promotion_state_unlocked(self.tmp, {
            'candidate_sha': cand, 'expected_head': 'a' * 40, 'target_branch': 'main', 'is_integration_branch': True,
            'ticket_shas': {'T1': cand}, 'family_independent': True})
        self.assertEqual((self.load_q()['integration_head'], self.load_q()['tickets']), (cand, tickets))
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
            {'ts': ts, 'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus', 'goal': 'old run', 'lead_family': 'claude'},
            {'ts': ts, 'event': 'DISPATCH', 'ticket': 'DONE1', 'task_id': 'w-1', 'role': 'implementation', 'model': 'openai/gpt-pro',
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
            self.assertEqual(r_n.stderr.splitlines(), ['charter: none'])
        self.assertEqual(snap(), before)

    def test_8_review_chain_provider_prefix_cross_ticket_and_degraded(self):
        sha1 = '1' * 40
        sha2 = '2' * 40
        # Missing harness / lead_model refused on RUN_START
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'goal=g').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=google/future-lead', 'goal=g').returncode, 0)

        # Writer T1 using unknown model name with known provider prefix -> infers google!
        self._reserve_slot('w1', 'T1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=google/future-worker-9', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Review DISPATCH missing review_sha refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r-bad', 'role=review', 'model=openai/future-x9', 'slot=w1-readonly').returncode, 0)

        # Cross-ticket writer evidence refused: review for T2 referencing sha1 (written by T1) must fail!
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T2', 'task_id=r-t2', 'role=review', 'model=openai/future-x9', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T2', 'task_id=r-t2', 'status=APPROVED').returncode, 0)
        r_xt = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T2', 'task_id=r-t2', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_xt.returncode, 0)
        self.assertIn('same-ticket', r_xt.stderr)

        # Valid cross-family review with unknown future model slug + known provider prefix (openai/future-x9 vs google/future-worker-9)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=openai/future-x9', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        # Mismatched verdict REWORK vs APPROVED receipt refused
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha1}', 'verdict=REWORK').returncode, 0)
        r_ok = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        rec = json.loads(r_ok.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'google')
        self.assertEqual(rec['reviewer_family'], 'openai')

        # Degraded host blocks forged family_independent=true
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=claude-code', 'lead_model=claude-opus', 'goal=deg').returncode, 0)
        self._reserve_slot('w2', 'T3')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=w-3', 'role=implementation', 'model=claude-opus', 'slot=w2').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T3', 'task_id=w-3', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=r-3', 'role=review', 'model=claude-opus', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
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
        for cmd in (('show',), ('set', 'slot:w1', 'status=IDLE'), ('event', 'DECISION', 'what=x')):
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
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=r1').returncode, 0)

        # 1. Wrong-ticket RECEIPT must NOT release active writer slot lease!
        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r1', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        r_wrong = run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR_OTHER', 'task_id=tw-r1', 'status=READY', f'worker_sha={sha1}')
        self.assertEqual(r_wrong.returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IN_PROGRESS')
        self.assertEqual(self.load_q()['slots']['w1']['ticket_id'], 'TR1')

        # 2. Writer RECEIPT executed model (openai/gpt-pro) must block same-family reviewer even when DISPATCH said gemini-pro!
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r1', 'status=READY', 'model=openai/gpt-pro', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(self.load_q()['slots']['w1']['status'], 'IDLE')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-same', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-same', 'status=APPROVED').returncode, 0)
        r_same = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-same', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_same.returncode, 0)
        self.assertIn('family_independent=true', r_same.stderr)

        # 3. REWORK by distinct family (claude) succeeds, duplicate REVIEW for same task_id refused.
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-rw', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-rw', 'status=REWORK').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK').returncode, 0)
        r_dup = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK')
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn('duplicate REVIEW', r_dup.stderr)

        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r2', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # 3b. After a new RUN_START: single-use reviewer task_id + post-DISPATCH causality:
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=new-session').returncode, 0)
        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r3', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r3', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # Reusing reviewer task_id rr-rw on a DIFFERENT sha2 MUST be refused (single-use reviewer task_id)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-rw', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-rw', 'status=APPROVED').returncode, 0)
        r_reuse = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_reuse.returncode, 0)
        self.assertIn('already consumed', r_reuse.stderr)

        # RECEIPT predating its latest DISPATCH MUST be refused (causality check)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-causal', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-causal', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha2}').returncode, 0)
        r_caus = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-causal', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_caus.returncode, 0)
        self.assertIn('post-DISPATCH', r_caus.stderr)

        # 4. Holding .gate.lock refuses sensitive ledger events (USER_DECISION, REVIEW, RUN_START) cleanly
        #    while benign DECISION still succeeds!
        sys.path.insert(0, REF_SCRIPTS)
        import _fs as ref_fs  # noqa: E402
        with ref_fs.file_lock(os.path.join(self.tmp, '.gate.lock'), timeout=2.0):
            r_ud = run_tool(CP_PY, self.tmp, 'event', 'USER_DECISION', 'what=blocked during gate')
            self.assertNotEqual(r_ud.returncode, 0)
            self.assertIn('while slots.py gate is running', r_ud.stderr)
            r_dec = run_tool(CP_PY, self.tmp, 'event', 'DECISION', 'what=allowed during gate')
            self.assertEqual(r_dec.returncode, 0, r_dec.stderr)

    def test_11_wrapper_qualified_same_family_review_rejected_as_not_independent(self):
        sha1 = 'a' * 40
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=gemini-4-neon', 'goal=g').returncode, 0)
        self._reserve_slot('w1', 'TW1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TW1', 'task_id=ww-1', 'role=implementation', 'model=antigravity/claude-opus-5-5', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TW1', 'task_id=ww-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TW1', 'task_id=wr-1', 'role=review', 'model=anthropic/claude-opus-5-5', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TW1', 'task_id=wr-1', 'status=APPROVED').returncode, 0)
        r = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TW1', 'task_id=wr-1', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("author='claude'", r.stderr)
        self.assertIn("reviewer='claude'", r.stderr)


class TestInferFamily(unittest.TestCase):
    def test_wrapper_router_boundary_and_unknown_model_ids(self):
        spec = importlib.util.spec_from_file_location('_refinery_review_family', os.path.join(REF_SCRIPTS, '_review.py'))
        review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(review)
        cases = {
            'antigravity/claude-opus-5-5': 'claude',
            'antigravity/future-unknown': 'unknown',
            'google/antigravity/future-unknown': 'unknown',
            'google/octopus-9': 'google',
            'octopus': 'unknown',
            'o10': 'unknown',
            'o3-mini': 'openai',
            'codex/gemini-4-neon': 'google',
            'claudeAgent/gpt-6.2-astra': 'openai',
            'ollama/qwen3-coder:30b': 'qwen',
            'ollama/mistral-small3.2': 'mistral',
            'ollama/gemma3:27b': 'google',
            'ollama/future-unknown': 'unknown',
            'mistral.rs/qwen3': 'qwen',
            'openrouter/mistralai/devstral-medium': 'mistral',
            'openrouter/mistralai/future-9': 'mistral',
            'AIS/gemini-4-neon': 'google',
            'AIS/future-9': 'unknown',
            'Vertex AI/gemini-4-neon': 'google',
            'Vertex AI/future-9': 'unknown',
            'pi/anthropic/future-9': 'claude',
            'pi/anthropic/openai/future-9': 'openai',
            'pi/default': 'unknown',
            'default': 'unknown',
            'claude/future-9': 'claude',
            'gemini/default': 'google',
            'google/future-worker-9': 'google',
            'openai/future-x9': 'openai',
            'Meta-Llama-3': 'meta',
            'qwen2.5': 'qwen',
            'anthropic/': 'unknown',
            '': 'unknown',
        }
        for model, expected in cases.items():
            with self.subTest(model=model):
                self.assertEqual(review.infer_family(model), expected)


class TestReviewRecordIntegrity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-r1-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))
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
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        info1, err1 = self.review.resolve_review(self._load_rows(), 'T1', sha)
        self.assertIsNone(err1)
        self.assertTrue(info1['family_independent'])

        # Second RUN_START with lead_model in the author's family (openai): T1 still resolves under run 1 (A1).
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=openai/gpt-pro', 'goal=s2').returncode, 0)
        rows = self._load_rows()
        info_after, err_after = self.review.resolve_review(rows, 'T1', sha)
        self.assertIsNone(err_after)
        self.assertTrue(info_after['family_independent'])

        # A2: a row that no RUN_START precedes is not a chain row.
        sha_pre = '3' * 40
        pre_rows = [
            {'event': 'DISPATCH', 'ticket': 'TPRE', 'task_id': 'pre-w', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TPRE', 'task_id': 'pre-w', 'status': 'READY', 'worker_sha': sha_pre},
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TPRE', 'task_id': 'pre-r', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha_pre},
            {'event': 'RECEIPT', 'ticket': 'TPRE', 'task_id': 'pre-r', 'status': 'APPROVED'},
            {'event': 'REVIEW', 'ticket': 'TPRE', 'task_id': 'pre-r', 'candidate_sha': sha_pre, 'verdict': 'APPROVED'},
        ]
        info_pre, err_pre = self.review.resolve_review(pre_rows, 'TPRE', sha_pre)
        self.assertIsNone(info_pre)
        self.assertIn('writer DISPATCH+RECEIPT', err_pre)

    def test_a3_append_path_accepts_chain_rows_before_latest_run_start(self):
        sha = '4' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        # Restart between receipt and verdict
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s2').returncode, 0)
        r = self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED')
        self.assertEqual(r.returncode, 0, r.stderr)
        rec = json.loads(r.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'openai')
        self.assertEqual(rec['reviewer_family'], 'google')

    def test_a4_later_rework_in_later_run_defeats_earlier_approved(self):
        sha = '5' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s1').returncode, 0)
        self._reserve_slot('w1', 'T1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=T1', 'task_id=r-1', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s2').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=r-2', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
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
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=claude-code', 'lead_model=claude-opus', 'goal=deg').returncode, 0)
        self._reserve_slot('w1', 'TDEG')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TDEG', 'task_id=wd', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TDEG', 'task_id=wd', 'status=READY', f'worker_sha={sha_deg}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TDEG', 'task_id=rd', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha_deg}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TDEG', 'task_id=rd', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TDEG', 'task_id=rd', f'candidate_sha={sha_deg}', 'verdict=APPROVED').returncode, 0)

        info_d1, err_d1 = self.review.resolve_review(self._load_rows(), 'TDEG', sha_deg)
        self.assertIsNone(err_d1)
        self.assertFalse(info_d1['family_independent'])

        # Run 2 is Full: TDEG must now be refused when require_full_independence=True; TFULL recorded here is independent.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=full').returncode, 0)
        info_d2, err_d2 = self.review.resolve_review(self._load_rows(), 'TDEG', sha_deg, require_full_independence=True)
        self.assertIsNone(info_d2)
        self.assertIn('family_independent=true', err_d2)

        self._reserve_slot('w2', 'TFULL')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TFULL', 'task_id=wf', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TFULL', 'task_id=wf', 'status=READY', f'worker_sha={sha_full}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TFULL', 'task_id=rf', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha_full}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TFULL', 'task_id=rf', 'status=APPROVED').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TFULL', 'task_id=rf', f'candidate_sha={sha_full}', 'verdict=APPROVED').returncode, 0)

        # Run 3 is Degraded again: TFULL recorded under Full harness with independence true stays valid (A5).
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=codex-cli', 'lead_model=openai/gpt-pro', 'goal=deg2').returncode, 0)
        info_f3, err_f3 = self.review.resolve_review(self._load_rows(), 'TFULL', sha_full, require_full_independence=True)
        self.assertIsNone(err_f3)
        self.assertTrue(info_f3['family_independent'])

    def test_a7_degraded_run_anywhere_in_chain_disables_independence(self):
        sha = '8' * 40
        rs_full = {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'}
        rs_deg = {'event': 'RUN_START', 'harness': 'claude-code', 'lead_model': 'claude-opus'}
        w_disp = {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'}
        w_rcpt = {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha}
        r_disp = {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'r1', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha}
        r_rcpt = {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'r1', 'status': 'APPROVED'}
        rev = {'event': 'REVIEW', 'ticket': 'T1', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}

        cases = {
            'writer_dispatch_degraded': [rs_deg, w_disp, rs_full, w_rcpt, r_disp, r_rcpt],
            'writer_receipt_degraded': [rs_full, w_disp, rs_deg, w_rcpt, rs_full, r_disp, r_rcpt],
            'reviewer_dispatch_degraded': [rs_full, w_disp, w_rcpt, rs_deg, r_disp, rs_full, r_rcpt],
            'reviewer_receipt_degraded': [rs_full, w_disp, w_rcpt, r_disp, rs_deg, r_rcpt, rs_full],
        }
        for name, prefix in cases.items():
            with self.subTest(case=name):
                # Append path under Full latest RUN_START must refuse (and never yield family_independent=true)
                info_req, err_req = self.review.resolve_review(prefix, 'T1', sha, pending_review=dict(rev), require_full_independence=True)
                self.assertIsNone(info_req)
                self.assertIn('family_independent=true', err_req)
                info_noreq, err_noreq = self.review.resolve_review(prefix, 'T1', sha, pending_review=dict(rev), require_full_independence=False)
                self.assertIsNone(err_noreq)
                self.assertFalse(info_noreq['family_independent'])

    def test_rb_b1_b2_b3_b4_author_union_and_evidence_role(self):
        sha1 = '9' * 40
        sha2 = 'a' * 40
        sha3 = 'b' * 40
        # B1: role_kind('evidence') == 'evidence'
        self.assertEqual(self.review.role_kind('evidence'), 'evidence')
        self.assertEqual(self.review.role_kind('EVIDENCE'), 'evidence')

        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=gemini-pro', 'goal=rb').returncode, 0)

        # R-B part 1 + B2 + B3: writer(openai) + role=test(gemini) -> openai review refused naming both; claude accepted with author_families.
        self._reserve_slot('w1', 'TRB1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=w-rb1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=w-rb1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self._reserve_slot('w1', 'TRB1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=t-rb1', 'role=test', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=t-rb1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=r-oai', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=r-oai', 'status=APPROVED').returncode, 0)
        r_ref = self._cp('event', 'REVIEW', 'ticket=TRB1', 'task_id=r-oai', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_ref.returncode, 0)
        self.assertIn('google', r_ref.stderr)
        self.assertIn('openai', r_ref.stderr)

        # Distinct family reviewer (claude) is accepted; author_family stays earliest ('openai') and author_families is sorted list.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB1', 'task_id=r-cl', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB1', 'task_id=r-cl', 'status=APPROVED').returncode, 0)
        r_ok = self._cp('event', 'REVIEW', 'ticket=TRB1', 'task_id=r-cl', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        rec = json.loads(r_ok.stdout.strip())
        self.assertTrue(rec['family_independent'])
        self.assertEqual(rec['author_family'], 'openai')
        self.assertEqual(rec['author_families'], ['google', 'openai'])

        # R-B parts 2 & 3 + B1 slot lease behavior: role=evidence binds and releases slot, is never author or reviewer.
        self._reserve_slot('w2', 'TRB2')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=w-rb2', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=w-rb2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        self._reserve_slot('w2', 'TRB2')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=ev-rb2', 'role=evidence', 'model=gemini-pro', 'slot=w2').returncode, 0)
        slot_mid = self._load_q()['slots']['w2']
        self.assertEqual(slot_mid['task_id'], 'ev-rb2')
        self.assertEqual(slot_mid['dispatch_state'], 'DISPATCHED')
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=ev-rb2', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertEqual(self._load_q()['slots']['w2']['status'], 'IDLE')

        # Part 3: with role=evidence, an openai reviewer is STILL refused.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=r2-oai', 'role=review', 'model=openai/gpt-pro', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=r2-oai', 'status=APPROVED').returncode, 0)
        self.assertNotEqual(self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=r2-oai', f'candidate_sha={sha2}', 'verdict=APPROVED').returncode, 0)

        # Part 2: with role=evidence, a google reviewer IS accepted, author_family=openai, no author_families key.
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TRB2', 'task_id=r2-gem', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TRB2', 'task_id=r2-gem', 'status=APPROVED').returncode, 0)
        r_ev_ok = self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=r2-gem', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertEqual(r_ev_ok.returncode, 0, r_ev_ok.stderr)
        rec2 = json.loads(r_ev_ok.stdout.strip())
        self.assertTrue(rec2['family_independent'])
        self.assertEqual(rec2['author_family'], 'openai')
        self.assertNotIn('author_families', rec2)

        # B1: evidence is never an author (sole evidence receipt cannot satisfy writer requirement) and never a reviewer.
        self._reserve_slot('w2', 'TEVONLY')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TEVONLY', 'task_id=ev-only', 'role=evidence', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TEVONLY', 'task_id=ev-only', 'status=READY', f'worker_sha={sha3}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TEVONLY', 'task_id=r3-gem', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha3}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TEVONLY', 'task_id=r3-gem', 'status=APPROVED').returncode, 0)
        r_no_author = self._cp('event', 'REVIEW', 'ticket=TEVONLY', 'task_id=r3-gem', f'candidate_sha={sha3}', 'verdict=APPROVED')
        self.assertNotEqual(r_no_author.returncode, 0)
        self.assertIn('writer DISPATCH+RECEIPT', r_no_author.stderr)
        r_ev_as_rev = self._cp('event', 'REVIEW', 'ticket=TRB2', 'task_id=ev-rb2', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_ev_as_rev.returncode, 0)
        self.assertIn('review DISPATCH', r_ev_as_rev.stderr)

        # B3: writer receipt with empty/whitespace model refused; unknown family in union makes independence false.
        rows_missing = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'wm1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'wm1', 'status': 'READY', 'worker_sha': sha3},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'wm2', 'role': 'test', 'model': '   ', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'wm2', 'status': 'READY', 'worker_sha': sha3},
            {'event': 'DISPATCH', 'ticket': 'TM', 'task_id': 'rm1', 'role': 'review', 'model': 'claude-opus', 'slot': 'w1-readonly', 'review_sha': sha3},
            {'event': 'RECEIPT', 'ticket': 'TM', 'task_id': 'rm1', 'status': 'APPROVED'},
        ]
        info_m, err_m = self.review.resolve_review(rows_missing, 'TM', sha3, pending_review={'event': 'REVIEW', 'ticket': 'TM', 'task_id': 'rm1', 'candidate_sha': sha3, 'verdict': 'APPROVED'})
        self.assertIsNone(info_m)
        self.assertIn('missing model', err_m)

        rows_unk = [dict(r) for r in rows_missing]
        rows_unk[3]['model'] = 'octopus'
        info_u, err_u = self.review.resolve_review(rows_unk, 'TM', sha3, pending_review={'event': 'REVIEW', 'ticket': 'TM', 'task_id': 'rm1', 'candidate_sha': sha3, 'verdict': 'APPROVED'})
        self.assertIsNone(info_u)
        self.assertIn('openai', err_u)
        self.assertIn('unknown', err_u)

    def test_b2_task_id_reuse_across_tickets_keeps_both_author_families(self):
        sha = 'f' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'x', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'x', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'x', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'y', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'y', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'openai/gpt-pro', 'slot': 'w1-readonly', 'review_sha': sha},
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
                self.assertIn('google', err)
                self.assertIn('openai', err)

    def test_b2_task_id_reuse_across_tickets_single_writer_resolves(self):
        sha = 'e' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'x', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'x', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'x', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'openai/gpt-pro', 'slot': 'w1-readonly', 'review_sha': sha},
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
                self.assertEqual(info['author_family'], 'google')
                self.assertEqual(info['author_families'], ['google'])

    def test_d1_d2_d3_review_receipt_status_review_sha_and_verdict_match(self):
        sha = 'd' * 40
        other_sha = 'e' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=d').returncode, 0)
        self._reserve_slot('w1', 'TD1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=w-d1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=w-d1', 'status=READY', f'worker_sha={sha}').returncode, 0)

        # D1: non-verdict review receipt status refused naming allowed values
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=r-d1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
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
            self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', f'task_id={rtid}', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
            r_rc = self._cp('event', 'RECEIPT', 'ticket=TD1', f'task_id={rtid}', f'status={st}', f'review_sha={sha.upper()}')
            self.assertEqual(r_rc.returncode, 0, r_rc.stderr)
            r_rev = self._cp('event', 'REVIEW', 'ticket=TD1', f'task_id={rtid}', f'candidate_sha={sha}', 'verdict=REWORK')
            self.assertNotEqual(r_rev.returncode, 0, f'REVIEW REWORK must refuse receipt status={st}')

        # Matching REWORK receipt -> REVIEW REWORK accepted
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1', 'task_id=r-rw', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1', 'task_id=r-rw', 'status=rework 2 findings', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'REVIEW', 'ticket=TD1', 'task_id=r-rw', f'candidate_sha={sha}', 'verdict=REWORK').returncode, 0)

        # D2 + D3: stored legacy REWORK row with non-REWORK receipt status is NOT re-validated on load,
        # and promote path fails with today's "not APPROVED" message before any receipt-status comparison for REWORK.
        legacy_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TLEG', 'task_id': 'wl', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TLEG', 'task_id': 'wl', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'TLEG', 'task_id': 'rl', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'TLEG', 'task_id': 'rl', 'status': 'NEEDS_CHANGES'},
            {'event': 'REVIEW', 'ticket': 'TLEG', 'task_id': 'rl', 'candidate_sha': sha, 'verdict': 'REWORK'},
        ]
        info_leg, err_leg = self.review.resolve_review(legacy_rows, 'TLEG', sha)
        self.assertIsNone(info_leg)
        self.assertIn("is 'REWORK', not APPROVED", err_leg)

    def test_b2_json_type_distinct_identifiers_witness(self):
        sha = '1' * 40
        # E1 via cp.py: non-string task_id (int 1, bool true) is refused at entry.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=b2-type').returncode, 0)
        self._reserve_slot('w1', 'T')
        r_d1 = self._cp('event', 'DISPATCH', 'ticket=T', 'task_id:=1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self.assertNotEqual(r_d1.returncode, 0)
        self.assertIn('task_id', r_d1.stderr)
        self.assertIn('task_id=value', r_d1.stderr)
        self._reserve_slot('w2', 'U')
        r_d2 = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=true', 'role=implementation', 'model=gemini-pro', 'slot=w2')
        self.assertNotEqual(r_d2.returncode, 0)
        self.assertIn('task_id', r_d2.stderr)
        self.assertIn('task_id=value', r_d2.stderr)
        r_rc = self._cp('event', 'RECEIPT', 'ticket=T', 'task_id:=true', 'status=READY', f'worker_sha={sha}')
        self.assertNotEqual(r_rc.returncode, 0)
        self.assertIn('task_id', r_rc.stderr)
        self.assertIn('task_id=value', r_rc.stderr)

        # E2 on promote path with stored non-string task_id rows refuses with position and field.
        rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 1, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': True, 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': True, 'status': 'READY', 'worker_sha': sha},
            {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
        ]
        info_p, err_p = self.review.resolve_review(rows, 'T', sha)
        self.assertIsNone(info_p)
        self.assertIn('2', err_p)
        self.assertIn('task_id', err_p)

        # Non-string ticket arguments (bool, int) are refused by the kept argument check.
        rows_tkt = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 1, 'task_id': 'w-num', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 1, 'task_id': 'w-num', 'status': 'READY', 'worker_sha': sha},
        ]
        for bad_tkt in (True, 1):
            info_tkt, err_tkt = self.review.resolve_review(
                rows_tkt, bad_tkt, sha,
                pending_review={'event': 'REVIEW', 'ticket': bad_tkt, 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
            )
            self.assertIsNone(info_tkt)
            self.assertIn('non-empty string', err_tkt)

        # E2 refuses stored integer task_id even when both DISPATCH and RECEIPT match.
        rows_num_tid = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 1, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 1, 'status': 'READY', 'worker_sha': sha},
        ]
        info_same, err_same = self.review.resolve_review(
            rows_num_tid, 'T', sha,
            pending_review={'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_same)
        self.assertIn('2', err_same)
        self.assertIn('task_id', err_same)

    def test_d2_non_bool_lead_fast_path_refused_and_bool_false_checks_verdict(self):
        sha = '2' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=d2-fp').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=r', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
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

        # E2 refuses stored non-bool lead_fast_path on the promote path with position and field.
        stored_rows = self._load_rows() + [
            {'event': 'REVIEW', 'ticket': 'T', 'candidate_sha': sha, 'verdict': 'APPROVED', 'lead_fast_path': 'true'},
        ]
        info_stored, err_stored = self.review.resolve_review(stored_rows, 'T', sha)
        self.assertIsNone(info_stored)
        self.assertIn('6', err_stored)
        self.assertIn('lead_fast_path', err_stored)

    def test_a8_deeply_nested_task_id_append_and_internal_error_refused(self):
        sha = '3' * 40
        deep_json = '[' * 600 + '1' + ']' * 600
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=a8-deep').returncode, 0)
        self._reserve_slot('w1', 'TDEEP')
        # E1 refuses deeply nested list task_id cleanly at entry without Traceback or RecursionError.
        r_disp = self._cp('event', 'DISPATCH', 'ticket=TDEEP', f'task_id:={deep_json}', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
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

        # E2 refuses stored rows with deeply nested task_id cleanly on append and promote paths.
        deep_val = json.loads(deep_json)
        rows_deep = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TDEEP', 'task_id': deep_val, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TDEEP', 'task_id': deep_val, 'status': 'READY', 'worker_sha': sha},
        ]
        rev_deep = {'event': 'REVIEW', 'ticket': 'TDEEP', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        info_app, err_app = self.review.resolve_review(rows_deep, 'TDEEP', sha, pending_review=rev_deep)
        self.assertIsNone(info_app)
        self.assertIn('2', err_app)
        self.assertIn('task_id', err_app)
        info_prom, err_prom = self.review.resolve_review(rows_deep + [rev_deep], 'TDEEP', sha)
        self.assertIsNone(info_prom)
        self.assertIn('2', err_prom)
        self.assertIn('task_id', err_prom)

        # An internal error raised during evaluation becomes a refusal naming the error type.
        valid_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T1', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T1', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
        ]
        valid_rev = {'event': 'REVIEW', 'ticket': 'T1', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        with unittest.mock.patch.object(self.review, 'infer_family', side_effect=RuntimeError('synthetic boom')):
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
        # E2 refuses list, object, and null task_id on stored DISPATCH and RECEIPT rows.
        for bad_tid in (['w1'], {'id': 'w1'}, None):
            with self.subTest(writer_task_id=bad_tid):
                rows_bad = [
                    {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': bad_tid, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
                    {'event': 'RECEIPT', 'ticket': 'T', 'task_id': bad_tid, 'status': 'READY', 'worker_sha': sha},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
                for path_name, rlist, pend in (('append', rows_bad, rev), ('promote', rows_bad + [rev], None)):
                    info, err = self.review.resolve_review(rlist, 'T', sha, pending_review=pend)
                    self.assertIsNone(info, f'{path_name} should refuse {bad_tid!r}')
                    self.assertIn('2', err)
                    self.assertIn('task_id', err)

        # resolve_review with non-string or blank ticket (1, True, False, '', '   ', None, ['T']) is refused.
        for bad_tkt in (1, True, False, '', '   ', None, ['T']):
            with self.subTest(ticket=bad_tkt):
                rows_t = [
                    {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
                    {'event': 'DISPATCH', 'ticket': bad_tkt, 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
                    {'event': 'RECEIPT', 'ticket': bad_tkt, 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
                ]
                rev_t = {'event': 'REVIEW', 'ticket': bad_tkt, 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
                for path_name, rlist, pend in (('append', rows_t, rev_t), ('promote', rows_t + [rev_t], None)):
                    info, err = self.review.resolve_review(rlist, bad_tkt, sha, pending_review=pend)
                    self.assertIsNone(info, f'{path_name} should refuse ticket={bad_tkt!r}')
                    self.assertIn('non-empty string', err)

        # Delegated REVIEW with non-string task_id refused at E1; blank string refused by resolve_review.
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=b2-del').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=w-1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T', 'task_id=1', 'status=APPROVED').returncode, 0)

        for bad_arg in ('task_id:=1', 'task_id:=true', 'task_id:=["1"]', 'task_id:={"id":"1"}', 'task_id:=null'):
            r_bad = self._cp('event', 'REVIEW', 'ticket=T', bad_arg, f'candidate_sha={sha}', 'verdict=APPROVED')
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse delegated REVIEW with {bad_arg}; stdout={r_bad.stdout!r}')
            self.assertIn('task_id', r_bad.stderr)
            self.assertIn('task_id=value', r_bad.stderr)
        r_blank = self._cp('event', 'REVIEW', 'ticket=T', 'task_id=   ', f'candidate_sha={sha}', 'verdict=APPROVED')
        self.assertNotEqual(r_blank.returncode, 0)
        self.assertIn('REVIEW refused:', r_blank.stderr)

        # E2 refuses stored delegated REVIEW with integer task_id=1 on promote path.
        base_rows = self._load_rows()
        info_int_rev, err_int_rev = self.review.resolve_review(
            base_rows + [{'event': 'REVIEW', 'ticket': 'T', 'task_id': 1, 'candidate_sha': sha, 'verdict': 'APPROVED'}],
            'T', sha,
        )
        self.assertIsNone(info_int_rev)
        self.assertIn('6', err_int_rev)
        self.assertIn('task_id', err_int_rev)

        # E2 refuses a ledger containing any malformed prior REVIEW row (even for another ticket).
        rows_with_int_prior = base_rows + [
            {'event': 'REVIEW', 'ticket': 'OTHER', 'task_id': 1, 'candidate_sha': sha, 'verdict': 'REWORK'},
        ]
        info_ok, err_ok = self.review.resolve_review(
            rows_with_int_prior, 'T', sha,
            pending_review={'event': 'REVIEW', 'ticket': 'T', 'task_id': '1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_ok)
        self.assertIn('6', err_ok)
        self.assertIn('task_id', err_ok)

    def test_b3_non_string_model_refused_in_all_four_places(self):
        sha = '5' * 40
        bad_models = (7, True, 1.5, ['x'])
        place_pos = {'writer_dispatch': 2, 'writer_receipt': 3, 'reviewer_dispatch': 4, 'reviewer_receipt': 5}
        for place, pos in place_pos.items():
            for bad_val in bad_models:
                w_disp = {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'}
                w_rcpt = {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha}
                r_disp = {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha}
                r_rcpt = {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'}
                if place == 'writer_dispatch':
                    w_disp['model'] = bad_val
                    w_rcpt['model'] = 'openai/gpt-pro'
                elif place == 'writer_receipt':
                    w_rcpt['model'] = bad_val
                elif place == 'reviewer_dispatch':
                    r_disp['model'] = bad_val
                    r_rcpt['model'] = 'gemini-pro'
                elif place == 'reviewer_receipt':
                    r_rcpt['model'] = bad_val
                base_rows = [
                    {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
                    w_disp,
                    w_rcpt,
                    r_disp,
                    r_rcpt,
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
                for path_name, rlist, pend in (('append', base_rows, rev), ('promote', base_rows + [rev], None)):
                    with self.subTest(place=place, model=bad_val, path=path_name):
                        info, err = self.review.resolve_review(rlist, 'T', sha, pending_review=pend)
                        self.assertIsNone(info, f'{place} model={bad_val!r} on {path_name} must be refused')
                        self.assertIn(str(pos), err)
                        self.assertIn('model', err)

    def test_b3_stored_40_digit_int_sha_cannot_bypass_refusal(self):
        sha = '1' * 40
        sha_int = int(sha)
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        # 1. E2 refuses stored REWORK with 40-digit int candidate_sha naming row position and field.
        rework_rows = base_rows + [
            {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
            {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r2', 'candidate_sha': sha_int, 'verdict': 'REWORK'},
        ]
        info_rw, err_rw = self.review.resolve_review(rework_rows, 'T', sha)
        self.assertIsNone(info_rw)
        self.assertIn('7', err_rw)
        self.assertIn('candidate_sha', err_rw)

        # 2. E2 refuses a stored REVIEW with 40-digit int candidate_sha on the append path naming row position and field.
        fp_rows = base_rows[:3] + [
            {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r0', 'candidate_sha': sha_int, 'verdict': 'APPROVED'},
        ]
        info_fp, err_fp = self.review.resolve_review(
            fp_rows, 'T', sha,
            pending_review={'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_fp)
        self.assertIn('4', err_fp)
        self.assertIn('candidate_sha', err_fp)

        # 3. E2 refuses stored writer RECEIPT with 40-digit int worker_sha naming row position and field.
        writer_int_rows = base_rows[:3] + [
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w2', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_int},
        ] + base_rows[3:]
        rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        for path_name, rlist, pend in (('append', writer_int_rows, rev), ('promote', writer_int_rows + [rev], None)):
            with self.subTest(path=path_name):
                info_w, err_w = self.review.resolve_review(rlist, 'T', sha, pending_review=pend)
                self.assertIsNone(info_w)
                self.assertIn('5', err_w)
                self.assertIn('worker_sha', err_w)

    def test_d1_review_receipt_null_review_sha_refused_via_cp(self):
        sha = '6' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=d1-null').returncode, 0)
        self._reserve_slot('w1', 'TD1N')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1N', 'task_id=w-d1n', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TD1N', 'task_id=w-d1n', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TD1N', 'task_id=r-d1n', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)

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
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=d1-w1').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=x', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=U', 'task_id=x', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha}').returncode, 0)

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
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=d1-w2').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=U', 'task_id=x', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha}').returncode, 0)
        self._reserve_slot('w1', 'T')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T', 'task_id=x', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)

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
        r_d_int = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=1', 'role=review', 'model=gemini-pro', 'slot=w2-readonly', f'review_sha={sha}')
        self.assertNotEqual(r_d_int.returncode, 0)
        self.assertIn('task_id', r_d_int.stderr)
        self.assertIn('task_id=value', r_d_int.stderr)
        self._reserve_slot('w2', 'U')
        r_d_bool = self._cp('event', 'DISPATCH', 'ticket=U', 'task_id:=true', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2')
        self.assertNotEqual(r_d_bool.returncode, 0)
        self.assertIn('task_id', r_d_bool.stderr)
        self.assertIn('task_id=value', r_d_bool.stderr)
        r_typed = self._cp('event', 'RECEIPT', 'ticket=U', 'task_id:=1', 'status=APPROVED', 'review_sha:=null')
        self.assertNotEqual(r_typed.returncode, 0, f'should refuse task_id:=1 / review_sha:=null; stdout={r_typed.stdout!r}')
        self.assertIn('task_id', r_typed.stderr)
        self.assertIn('task_id=value', r_typed.stderr)

    def test_e1_entry_rejects_malformed_typed_fields_without_mutating_state(self):
        sha = 'a' * 40
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=e1').returncode, 0)
        self._reserve_slot('w1', 'TE1')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TE1', 'task_id=w-e1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TE1', 'task_id=w-e1', 'status=READY', f'worker_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=TE1', 'task_id=r-e1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=TE1', 'task_id=r-e1', 'status=APPROVED').returncode, 0)
        self._reserve_slot('w2', 'TE1')

        def _snap():
            with open(self.l_path, 'rb') as f:
                ledger_bytes = f.read()
            with open(self.q_path, 'rb') as f:
                queue_bytes = f.read()
            return ledger_bytes, queue_bytes

        text_templates = {
            'harness': ('RUN_START', ['lead_model=claude-opus']),
            'lead_model': ('RUN_START', ['harness=t3-code']),
            'ticket': ('DISPATCH', ['task_id=w-bad', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2']),
            'task_id': ('DISPATCH', ['ticket=TE1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2']),
            'role': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'model=openai/gpt-pro', 'slot=w2']),
            'model': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'role=implementation', 'slot=w2']),
            'slot': ('DISPATCH', ['ticket=TE1', 'task_id=w-bad', 'role=implementation', 'model=openai/gpt-pro']),
            'review_sha': ('DISPATCH', ['ticket=TE1', 'task_id=r-bad', 'role=review', 'model=gemini-pro', 'slot=w1-readonly']),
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
        r_dot_txt = self._cp('event', 'DISPATCH', 'ticket.a=1', 'task_id=w-dot', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2')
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

    def test_e2_reader_rejects_malformed_rows_with_position_and_field(self):
        sha = 'b' * 40
        other_sha = 'c' * 40
        base_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': 'gemini-pro', 'slot': 'w1-readonly', 'review_sha': sha},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        valid_rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}

        # Four events x (one TEXT case, one FLAG case) on both append and promote paths.
        event_cases = (
            ('RUN_START_text', 1, 'model', lambda rows: rows[0].__setitem__('model', 123)),
            ('RUN_START_flag', 1, 'lead_fast_path', lambda rows: rows[0].__setitem__('lead_fast_path', 'true')),
            ('DISPATCH_text', 2, 'slot', lambda rows: rows[1].__setitem__('slot', 1)),
            ('DISPATCH_flag', 2, 'family_independent', lambda rows: rows[1].__setitem__('family_independent', 'true')),
            ('RECEIPT_text', 3, 'status', lambda rows: rows[2].__setitem__('status', 1)),
            ('RECEIPT_flag', 3, 'lead_fast_path', lambda rows: rows[2].__setitem__('lead_fast_path', 'false')),
            ('REVIEW_text', 6, 'model', lambda rows: rows.append({'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r0', 'candidate_sha': other_sha, 'verdict': 'APPROVED', 'model': 123})),
            ('REVIEW_flag', 6, 'lead_fast_path', lambda rows: rows.append({'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r0', 'candidate_sha': other_sha, 'verdict': 'APPROVED', 'lead_fast_path': 'false'})),
            ('other_ticket_text', 6, 'task_id', lambda rows: rows.append({'event': 'DISPATCH', 'ticket': 'OTHER', 'task_id': 99, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w2'})),
            ('other_ticket_flag', 6, 'family_independent', lambda rows: rows.append({'event': 'RECEIPT', 'ticket': 'OTHER', 'task_id': 'o1', 'status': 'READY', 'family_independent': 'yes'})),
            ('non_object_row', 2, 'not an object', lambda rows: rows.insert(1, 'not-a-dict')),
        )
        for label, pos, expected_tok, mutate in event_cases:
            rows = [dict(r) for r in base_rows]
            mutate(rows)
            for path_name, rlist, pend in (('append', rows, dict(valid_rev)), ('promote', rows + [dict(valid_rev)], None)):
                with self.subTest(case=label, path=path_name):
                    info, err = self.review.resolve_review(rlist, 'T', sha, pending_review=pend)
                    self.assertIsNone(info, f'{label} on {path_name} must be refused')
                    self.assertIn(str(pos), err)
                    self.assertIn(expected_tok, err)

        # Pending REVIEW malformed (TEXT and FLAG) names "the REVIEW being recorded" and the field.
        for bad_field, bad_val in (('model', 7), ('family_independent', 'true'), ('ticket', None)):
            with self.subTest(pending_field=bad_field):
                bad_rev = dict(valid_rev, **{bad_field: bad_val})
                info, err = self.review.resolve_review(base_rows, 'T', sha, pending_review=bad_rev)
                self.assertIsNone(info)
                self.assertIn('the REVIEW being recorded', err)
                self.assertIn(bad_field, err)

        # Rows of other events that are objects are not looked at.
        other_ev_rows = base_rows + [{'event': 'DECISION', 'what': 'note', 'ticket': 123, 'lead_fast_path': 'yes'}]
        for path_name, rlist, pend in (('append', other_ev_rows, dict(valid_rev)), ('promote', other_ev_rows + [dict(valid_rev)], None)):
            with self.subTest(other_event=path_name):
                info, err = self.review.resolve_review(rlist, 'T', sha, pending_review=pend)
                self.assertIsNone(err, f'other event object should not be refused on {path_name}: {err}')
                self.assertTrue(info['family_independent'])

    def test_writer_families_shared_rule_across_rounds(self):
        sha_x = '1' * 40
        sha_y = '2' * 40
        # Round 1: DISPATCH(openai) + RECEIPT(executed model=mistral) + unpaired DISPATCH(deepseek) + evidence(claude)
        # Other ticket U reuses task_id=w1 with xai (must not leak into T).
        # Round 2: DISPATCH(google) + RECEIPT(worker_sha=sha_y).
        rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'qwen2.5'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'U', 'task_id': 'w1', 'role': 'implementation', 'model': 'grok-3', 'slot': 'w2'},
            {'event': 'RECEIPT', 'ticket': 'U', 'task_id': 'w1', 'status': 'READY', 'model': 'llama-3', 'worker_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w1', 'status': 'READY', 'model': 'mistral-large', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w-abort', 'role': 'implementation', 'model': 'deepseek-r1', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'ev1', 'role': 'evidence', 'model': 'claude-opus', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'ev1', 'status': 'READY', 'model': 'claude-sonnet', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w2', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
        ]
        self.assertEqual(self.review.writer_families(rows, 'T'), {'openai', 'mistral', 'deepseek', 'google'})

        # Every prior-round writer family (openai, mistral, deepseek) and current-round family (google) is refused.
        for model in ('openai/gpt-mini', 'devstral-small', 'deepseek-v3', 'gemini-flash'):
            with self.subTest(refused_reviewer=model):
                r_rows = rows + [
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r1', 'role': 'review', 'model': model, 'slot': 'w1-readonly', 'review_sha': sha_y},
                    {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r1', 'status': 'APPROVED'},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
                info_a, err_a = self.review.resolve_review(r_rows, 'T', sha_y, pending_review=rev)
                self.assertIsNone(info_a)
                self.assertIn('family_independent=true', err_a)
                info_p, err_p = self.review.resolve_review(r_rows + [dict(rev, family_independent=True)], 'T', sha_y)
                self.assertIsNone(info_p)
                self.assertIn('forged family_independent=true', err_p)

        # Evidence-only family (claude) and other-ticket families (xai, meta) are allowed;
        # a later writer DISPATCH recorded AFTER the stored REVIEW does not invalidate it.
        for model in ('claude-opus', 'grok-3', 'llama-3'):
            with self.subTest(allowed_reviewer=model):
                r_rows = rows + [
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'r-ok', 'role': 'review', 'model': model, 'slot': 'w1-readonly', 'review_sha': sha_y},
                    {'event': 'RECEIPT', 'ticket': 'T', 'task_id': 'r-ok', 'status': 'APPROVED'},
                ]
                rev = {'event': 'REVIEW', 'ticket': 'T', 'task_id': 'r-ok', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
                info_a, err_a = self.review.resolve_review(r_rows, 'T', sha_y, pending_review=rev)
                self.assertIsNone(err_a)
                self.assertTrue(info_a['family_independent'])
                self.assertEqual(info_a['author_families'], ['deepseek', 'google', 'mistral', 'openai'])
                after_rows = r_rows + [
                    rev,
                    {'event': 'DISPATCH', 'ticket': 'T', 'task_id': 'w-later', 'role': 'implementation', 'model': model, 'slot': 'w1'},
                ]
                info_p, err_p = self.review.resolve_review(after_rows, 'T', sha_y)
                self.assertIsNone(err_p)
                self.assertTrue(info_p['family_independent'])

        # Degraded-chain rule unchanged: round 1 on Degraded host does not poison round 2 on Full host,
        # while round 1's writer family (openai) is still refused on round 2.
        deg_then_full = [
            {'event': 'RUN_START', 'harness': 'claude-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'qwen2.5'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w2', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r-oai', 'role': 'review', 'model': 'openai/gpt-pro', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'r-oai', 'status': 'APPROVED'},
        ]
        info_df_bad, err_df_bad = self.review.resolve_review(
            deg_then_full, 'TD', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TD', 'task_id': 'r-oai', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_df_bad)
        self.assertIn('family_independent=true', err_df_bad)

        deg_then_full_ok = deg_then_full[:-2] + [
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r-cl', 'role': 'review', 'model': 'claude-opus', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'r-cl', 'status': 'APPROVED'},
        ]
        info_df_ok, err_df_ok = self.review.resolve_review(
            deg_then_full_ok, 'TD', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TD', 'task_id': 'r-cl', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_df_ok)
        self.assertTrue(info_df_ok['family_independent'])

        # Missing model on an earlier round writer DISPATCH adds 'unknown' unless a paired RECEIPT supplies a model.
        blank_unpaired = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'claude-opus'},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w1', 'role': 'implementation', 'model': '   ', 'slot': 'w1'},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w2', 'role': 'implementation', 'model': 'gemini-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'w2', 'status': 'READY', 'worker_sha': sha_y},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'r1', 'role': 'review', 'model': 'claude-opus', 'slot': 'w1-readonly', 'review_sha': sha_y},
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        self.assertEqual(self.review.writer_families(blank_unpaired, 'TB'), {'google', 'unknown'})
        info_bu, err_bu = self.review.resolve_review(
            blank_unpaired, 'TB', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TB', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_bu)
        self.assertIn('unknown', err_bu)

        blank_with_rcpt_model = blank_unpaired[:2] + [
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'w1', 'status': 'READY', 'model': 'openai/gpt-pro', 'worker_sha': sha_x},
        ] + blank_unpaired[2:]
        self.assertEqual(self.review.writer_families(blank_with_rcpt_model, 'TB'), {'google', 'openai'})
        info_br, err_br = self.review.resolve_review(
            blank_with_rcpt_model, 'TB', sha_y,
            pending_review={'event': 'REVIEW', 'ticket': 'TB', 'task_id': 'r1', 'candidate_sha': sha_y, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_br)
        self.assertTrue(info_br['family_independent'])

        # A read_only=True writer-role DISPATCH (and receipts paired with its task_id) is excluded from writer_families.
        ro_rows = [
            {'event': 'RUN_START', 'harness': 't3-code', 'lead_model': 'qwen2.5'},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'w1', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'w1', 'status': 'READY', 'worker_sha': sha_x},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'ro1', 'role': 'implementation', 'read_only': True, 'model': 'claude-opus', 'slot': 'w1-readonly'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'ro1', 'status': 'OK', 'model': 'mistral-large'},
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'r1', 'role': 'review', 'model': 'claude-sonnet', 'slot': 'w1-readonly', 'review_sha': sha_x},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'r1', 'status': 'APPROVED'},
        ]
        self.assertEqual(self.review.writer_families(ro_rows, 'TRO'), {'openai'})
        info_ro, err_ro = self.review.resolve_review(
            ro_rows, 'TRO', sha_x,
            pending_review={'event': 'REVIEW', 'ticket': 'TRO', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(err_ro)
        self.assertTrue(info_ro['family_independent'])
        self.assertEqual(info_ro['author_families'], ['openai'])

        # A hand-recorded read_only=True DISPATCH paired with a RECEIPT naming candidate_sha still excludes its family (R1).
        ro_cand_rows = ro_rows[:3] + [
            {'event': 'DISPATCH', 'ticket': 'TRO', 'task_id': 'ro2', 'role': 'implementation', 'read_only': True, 'model': 'claude-opus', 'slot': 'w1'},
            {'event': 'RECEIPT', 'ticket': 'TRO', 'task_id': 'ro2', 'status': 'READY', 'worker_sha': sha_x},
        ] + ro_rows[5:]
        info_rc, err_rc = self.review.resolve_review(
            ro_cand_rows, 'TRO', sha_x,
            pending_review={'event': 'REVIEW', 'ticket': 'TRO', 'task_id': 'r1', 'candidate_sha': sha_x, 'verdict': 'APPROVED'},
        )
        self.assertIsNone(info_rc)
        self.assertIn('claude', err_rc)


class TestReworkBudget(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-rb-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))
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
        spec = importlib.util.spec_from_file_location('_refinery_review_rb', os.path.join(REF_SCRIPTS, '_review.py'))
        self.review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.review)
        self.assertEqual(self._cp('event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=rb').returncode, 0)

    def _cp(self, *args):
        return run_tool(CP_PY, self.tmp, *args)

    def _reserve_slot(self, slot, ticket):
        with open(self.q_path, encoding='utf-8') as f:
            q = json.load(f)
        q['slots'][slot] = {'status': 'IN_PROGRESS', 'ticket_id': ticket, 'dispatch_state': 'PREPARED'}
        with open(self.q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

    def _snap(self):
        with open(self.q_path, 'rb') as f:
            qb = f.read()
        with open(self.l_path, 'rb') as f:
            lb = f.read()
        return qb, lb

    def _append_raw(self, row):
        with open(self.l_path, 'a', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(row) + '\n')

    def _writer_run(self, ticket, task_id, sha=None, slot='w1', model='openai/gpt-pro', status='READY'):
        self._reserve_slot(slot, ticket)
        r_d = self._cp('event', 'DISPATCH', f'ticket={ticket}', f'task_id={task_id}', 'role=implementation', f'model={model}', f'slot={slot}')
        if r_d.returncode != 0:
            return r_d
        rcpt_args = ['event', 'RECEIPT', f'ticket={ticket}', f'task_id={task_id}', f'status={status}']
        if sha is not None:
            rcpt_args.append(f'worker_sha={sha}')
        r_r = self._cp(*rcpt_args)
        self.assertEqual(r_r.returncode, 0, r_r.stderr)
        return r_d

    def _review_round(self, ticket, task_id, sha, verdict, model='gemini-pro'):
        r_d = self._cp('event', 'DISPATCH', f'ticket={ticket}', f'task_id={task_id}', 'role=review', f'model={model}', 'slot=w1-readonly', f'review_sha={sha}')
        if r_d.returncode != 0:
            return r_d
        self.assertEqual(self._cp('event', 'RECEIPT', f'ticket={ticket}', f'task_id={task_id}', f'status={verdict}').returncode, 0)
        r_v = self._cp('event', 'REVIEW', f'ticket={ticket}', f'task_id={task_id}', f'candidate_sha={sha}', f'verdict={verdict}')
        self.assertEqual(r_v.returncode, 0, r_v.stderr)
        return r_d

    def _load_rows(self):
        with open(self.l_path, encoding='utf-8') as f:
            return [json.loads(ln) for ln in f if ln.strip()]

    def _assert_budget_refusal(self, res, ticket, units, budget=2):
        self.assertNotEqual(res.returncode, 0, f'expected budget refusal for {ticket} at {units} (budget {budget}); stdout={res.stdout!r}')
        lines = [ln for ln in res.stderr.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, f'refusal must be one line: {res.stderr!r}')
        msg = lines[0]
        self.assertIn(f'ticket {ticket!r}', msg)
        self.assertIn(f'{units} rework units recorded (budget {budget}) with no unused owner decision', msg)
        self.assertIn('split the open part off into a new ticket', msg)
        self.assertIn('cancel any run already launched for the refused DISPATCH', msg)
        self.assertIn('one decision allows one more unit', msg)
        self.assertIn(
            f'event USER_DECISION ticket={ticket} decision=APPROVE action=rework-past-cap what="<the owner\'s words>"',
            msg,
        )

    def test_1_writer_budget_refusal_message_and_byte_identical_state(self):
        sha1, sha2, sha3 = '1' * 40, '2' * 40, '3' * 40
        self.assertEqual(self._writer_run('T1', 'w1', sha1).returncode, 0)
        self.assertEqual(self._writer_run('T1', 'w2', sha2).returncode, 0)
        self.assertEqual(self._writer_run('T1', 'w3', sha3).returncode, 0)

        self._reserve_slot('w1', 'T1')
        before = self._snap()
        r_ref = self._cp('event', 'DISPATCH', 'ticket=T1', 'task_id=w4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref, 'T1', 2, 2)
        self.assertEqual(self._snap(), before)

    def test_2_grant_allows_one_more_unit_then_refuses_again(self):
        sha1, sha2, sha3, sha4 = '1' * 40, '2' * 40, '3' * 40, '4' * 40
        self.assertEqual(self._writer_run('T2', 'w1', sha1).returncode, 0)
        self.assertEqual(self._writer_run('T2', 'w2', sha2).returncode, 0)
        self.assertEqual(self._writer_run('T2', 'w3', sha3).returncode, 0)

        self._reserve_slot('w1', 'T2')
        r_ref1 = self._cp('event', 'DISPATCH', 'ticket=T2', 'task_id=w4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref1, 'T2', 2, 2)

        r_grant = self._cp(
            'event', 'USER_DECISION', 'ticket=T2', 'decision=APPROVE',
            'action=rework-past-cap', 'what=allow one more pass',
        )
        self.assertEqual(r_grant.returncode, 0, r_grant.stderr)
        r_ok = self._cp('event', 'DISPATCH', 'ticket=T2', 'task_id=w4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T2', 'task_id=w4', 'status=READY', f'worker_sha={sha4}').returncode, 0)

        self._reserve_slot('w1', 'T2')
        before = self._snap()
        r_ref2 = self._cp('event', 'DISPATCH', 'ticket=T2', 'task_id=w5', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref2, 'T2', 3, 2)
        self.assertEqual(self._snap(), before)

    def test_3_pre_receipt_dispatches_not_units_and_failed_blocked_receipts_spend_budget(self):
        sha1 = '1' * 40
        # Part A: writer DISPATCHes recorded before any writer RECEIPT of the ticket are not units.
        for tid in ('p0a', 'p0b', 'p0c'):
            self._reserve_slot('w1', 'T3A')
            r_d = self._cp('event', 'DISPATCH', 'ticket=T3A', f'task_id={tid}', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
            self.assertEqual(r_d.returncode, 0, r_d.stderr)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T3A'), (0, 0))
        # Recording the first writer RECEIPT opens the budget; two further writer DISPATCHes are accepted, third refused.
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T3A', 'task_id=p0c', 'status=FAILED').returncode, 0)
        self.assertEqual(self._writer_run('T3A', 'p1', sha=None, status='FAILED').returncode, 0)
        self.assertEqual(self._writer_run('T3A', 'p2', sha=None, status='BLOCKED').returncode, 0)
        self._reserve_slot('w1', 'T3A')
        r_ref_a = self._cp('event', 'DISPATCH', 'ticket=T3A', 'task_id=p3', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref_a, 'T3A', 2, 2)

        # Part B: three first attempts with FAILED/BLOCKED receipts (without worker_sha) spend the budget -> 4th refused.
        self.assertEqual(self._writer_run('T3B', 'b1', sha=None, status='FAILED').returncode, 0)
        self.assertEqual(self._writer_run('T3B', 'b2', sha='   ', status='BLOCKED').returncode, 0)
        self.assertEqual(self._writer_run('T3B', 'b3', sha=None, status='FAILED').returncode, 0)
        self._reserve_slot('w1', 'T3B')
        r_ref_b = self._cp('event', 'DISPATCH', 'ticket=T3B', 'task_id=b4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref_b, 'T3B', 2, 2)

        # Part C: same with worker_sha present on FAILED/BLOCKED receipts -> 4th refused.
        self.assertEqual(self._writer_run('T3C', 'c1', sha=sha1, status='BLOCKED').returncode, 0)
        self.assertEqual(self._writer_run('T3C', 'c2', sha=sha1, status='FAILED').returncode, 0)
        self.assertEqual(self._writer_run('T3C', 'c3', sha=None, status='BLOCKED').returncode, 0)
        self._reserve_slot('w1', 'T3C')
        r_ref_c = self._cp('event', 'DISPATCH', 'ticket=T3C', 'task_id=c4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref_c, 'T3C', 2, 2)

    def test_4_review_dispatches_under_rework_alternating_shas_and_exempt_reviews(self):
        sha1, sha2, sha3 = 'a' * 40, 'b' * 40, 'c' * 40
        # Part A: review of SHA under REWORK is a unit even with a writer run in between, then refuses once spent.
        self.assertEqual(self._writer_run('T4A', 'w1', sha1).returncode, 0)
        self.assertEqual(self._review_round('T4A', 'r1', sha1, 'REWORK').returncode, 0)  # 0 units; sha1 under REWORK
        self.assertEqual(self._writer_run('T4A', 'w2', sha=None, status='FAILED').returncode, 0)  # unit 1 (writer after first receipt)
        self.assertEqual(self._review_round('T4A', 'r2', sha1, 'REWORK').returncode, 0)  # unit 2 (re-review of sha1 under REWORK)
        # Budget (2) is now spent: another re-review of sha1 is refused.
        before = self._snap()
        r_ref = self._cp('event', 'DISPATCH', 'ticket=T4A', 'task_id=r3', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha1}')
        self._assert_budget_refusal(r_ref, 'T4A', 2, 2)
        self.assertEqual(self._snap(), before)

        # Review of a SHA with NO REWORK verdict is not a unit and is accepted over budget.
        r_fresh = self._cp('event', 'DISPATCH', 'ticket=T4A', 'task_id=r-fresh', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha2}')
        self.assertEqual(r_fresh.returncode, 0, r_fresh.stderr)

        # Grant once, approve sha1, then review of sha1 (latest verdict APPROVED) is no longer a unit and accepted over budget.
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T4A', 'decision=APPROVE', 'action=rework-past-cap', 'what=ok').returncode, 0)
        self.assertEqual(self._review_round('T4A', 'r-app', sha1, 'APPROVED').returncode, 0)  # unit 3 (grant used up)
        r_post_app = self._cp('event', 'DISPATCH', 'ticket=T4A', 'task_id=r-after-app', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha1}')
        self.assertEqual(r_post_app.returncode, 0, r_post_app.stderr)
        # Still refused on a writer unit (3 recorded, budget 2, 0 spare).
        self._reserve_slot('w1', 'T4A')
        r_still_ref = self._cp('event', 'DISPATCH', 'ticket=T4A', 'task_id=w3', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_still_ref, 'T4A', 3, 2)

        # Part B: re-reviews alternating between two SHAs under REWORK are a unit each.
        self.assertEqual(self._writer_run('T4B', 'wb1', sha1).returncode, 0)
        self.assertEqual(self._review_round('T4B', 'rb1', sha1, 'REWORK').returncode, 0)  # 0 units; sha1 under REWORK
        self.assertEqual(self._writer_run('T4B', 'wb2', sha2).returncode, 0)  # unit 1
        self.assertEqual(self._review_round('T4B', 'rb2', sha2, 'REWORK').returncode, 0)  # 0 units (sha2 had no REWORK yet); sha2 now under REWORK
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T4B', 'decision=APPROVE', 'action=rework-past-cap', 'what=more').returncode, 0)  # 1 spare grant
        self.assertEqual(self._review_round('T4B', 'rb3', sha1, 'REWORK').returncode, 0)  # unit 2 (re-review sha1)
        self.assertEqual(self._review_round('T4B', 'rb4', sha2, 'REWORK').returncode, 0)  # unit 3 (re-review sha2; uses grant)
        # Next alternating re-review of sha1 is refused (3 recorded, budget 2, 0 spare).
        r_alt_ref = self._cp('event', 'DISPATCH', 'ticket=T4B', 'task_id=rb5', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha1}')
        self._assert_budget_refusal(r_alt_ref, 'T4B', 3, 2)
        # Unreviewed sha3 is still accepted over budget.
        r_sha3 = self._cp('event', 'DISPATCH', 'ticket=T4B', 'task_id=rb6', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha3}')
        self.assertEqual(r_sha3.returncode, 0, r_sha3.stderr)

    def test_5_evidence_and_research_dispatches_not_units_and_accepted_over_budget(self):
        sha1, sha2, sha3 = '1' * 40, '2' * 40, '3' * 40
        self.assertEqual(self._writer_run('T5', 'w1', sha1).returncode, 0)
        self.assertEqual(self._writer_run('T5', 'w2', sha2).returncode, 0)
        self.assertEqual(self._writer_run('T5', 'w3', sha3).returncode, 0)

        # Evidence, research, advisor, and audit dispatches are accepted over budget.
        self._reserve_slot('w1', 'T5')
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T5', 'task_id=ev1', 'role=evidence', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(self._cp('event', 'RECEIPT', 'ticket=T5', 'task_id=ev1', 'status=READY', f'worker_sha={sha3}').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T5', 'task_id=res1', 'role=research', 'model=gemini-pro', 'slot=w1-readonly').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T5', 'task_id=adv1', 'role=advisor', 'model=gemini-pro', 'slot=w1-readonly').returncode, 0)
        self.assertEqual(self._cp('event', 'DISPATCH', 'ticket=T5', 'task_id=aud1', 'role=audit', 'model=gemini-pro', 'slot=w1-readonly').returncode, 0)

        # None of them consumed units or grants; next writer dispatch is still refused at 2/2.
        self._reserve_slot('w1', 'T5')
        r_ref = self._cp('event', 'DISPATCH', 'ticket=T5', 'task_id=w4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref, 'T5', 2, 2)

    def test_6_non_grants_and_other_ticket_isolation(self):
        sha1, sha2, sha3 = '1' * 40, '2' * 40, '3' * 40
        # Spend budget on T6.
        self.assertEqual(self._writer_run('T6', 'w1', sha1).returncode, 0)
        self.assertEqual(self._writer_run('T6', 'w2', sha2).returncode, 0)
        self.assertEqual(self._writer_run('T6', 'w3', sha3).returncode, 0)

        # Non-grants: another ticket, decision=DENY, another action.
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=OTHER', 'decision=APPROVE', 'action=rework-past-cap', 'what=other').returncode, 0)
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T6', 'decision=DENY', 'action=rework-past-cap', 'what=no').returncode, 0)
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T6', 'decision=APPROVE', 'action=promote-protected', 'what=other act').returncode, 0)

        self._reserve_slot('w1', 'T6')
        r_ref = self._cp('event', 'DISPATCH', 'ticket=T6', 'task_id=w4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref, 'T6', 2, 2)

        # Units of T6 do not count for T6B (fresh ticket still gets candidate + 2 units).
        self.assertEqual(self._writer_run('T6B', 'wb1', sha1, slot='w2').returncode, 0)
        self.assertEqual(self._writer_run('T6B', 'wb2', sha2, slot='w2').returncode, 0)
        self.assertEqual(self._writer_run('T6B', 'wb3', sha3, slot='w2').returncode, 0)
        self._reserve_slot('w2', 'T6B')
        r_ref_b = self._cp('event', 'DISPATCH', 'ticket=T6B', 'task_id=wb4', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2')
        self._assert_budget_refusal(r_ref_b, 'T6B', 2, 2)

    def test_7_promote_window_reset_unrelated_promote_pre_promote_grant_and_direct_rework_units(self):
        shas = [str(i) * 40 for i in range(1, 9)]
        # (a) Same ticket id promoted after each run, three times in a row, is never refused.
        for i in range(3):
            self.assertEqual(self._writer_run('WAVE', f'wv-{i}', shas[i]).returncode, 0)
            self._append_raw({
                'ts': '2026-11-30T10:00:00+09:00',
                'event': 'PROMOTE',
                'candidate_sha': shas[i],
                'expected_head': '0' * 40,
                'target_branch': 'main',
            })
        # Fourth run after third promote is still the first writer run of its new window -> accepted.
        self.assertEqual(self._writer_run('WAVE', 'wv-3', shas[3]).returncode, 0)

        # (b) PROMOTE of another commit opens no new window; pre-PROMOTE grant does not count after a real PROMOTE.
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=WAVE', 'decision=APPROVE', 'action=rework-past-cap', 'what=pre').returncode, 0)
        # Promote via tickets map opens a new window and clears the pre-PROMOTE grant.
        self._append_raw({
            'ts': '2026-11-30T10:01:00+09:00',
            'event': 'PROMOTE',
            'candidate_sha': 'f' * 40,
            'tickets': {'WAVE': shas[3].upper()},
            'expected_head': shas[2],
            'target_branch': 'main',
        })
        self.assertEqual(self._writer_run('WAVE', 'wv-4', shas[4]).returncode, 0)  # candidate in new window (0 units)
        self.assertEqual(self._writer_run('WAVE', 'wv-5', shas[5]).returncode, 0)  # unit 1
        self.assertEqual(self._writer_run('WAVE', 'wv-6', shas[6]).returncode, 0)  # unit 2
        # PROMOTE of an unrelated commit opens NO new window.
        self._append_raw({
            'ts': '2026-11-30T10:02:00+09:00',
            'event': 'PROMOTE',
            'candidate_sha': 'e' * 40,
            'tickets': {'OTHER': 'd' * 40},
            'expected_head': 'f' * 40,
            'target_branch': 'main',
        })
        # Pre-promote grant did not carry over, and unrelated PROMOTE did not reset -> refused at 2/2.
        self._reserve_slot('w1', 'WAVE')
        r_ref = self._cp('event', 'DISPATCH', 'ticket=WAVE', 'task_id=wv-7', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref, 'WAVE', 2, 2)

        # (c) Direct rework_units tests: malformed chain rows skipped, malformed PROMOTE/USER_DECISION safe,
        #     blank SHAs equal nothing, and RECEIPT whose writer DISPATCH lies before the window is ignored.
        self.assertEqual(self.review.REWORK_BUDGET, 2)
        direct_rows = [
            'not-a-dict',
            {'event': 123},
            {'event': 'RUN_START', 'harness': 123},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w1', 'role': 'implementation'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w_bad', 'role': 'implementation', 'model': 99},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w_bad', 'worker_sha': 'aaa'},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w1', 'worker_sha': '  '},
            {'event': 'REVIEW', 'ticket': 'TD', 'candidate_sha': '', 'verdict': 'REWORK'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r_blank', 'role': 'review', 'review_sha': ''},
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w1', 'worker_sha': 'ABC123'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w_pre', 'role': 'implementation'},  # unit 1
            {'event': 'PROMOTE', 'candidate_sha': 123, 'tickets': ['not-a-map']},
            {'event': 'PROMOTE', 'candidate_sha': None, 'tickets': {'k': 42, 'ok': ' abc123 '}},  # resets window!
            # RECEIPT paired only with w_pre (from before window) is NOT a writer RECEIPT!
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w_pre', 'worker_sha': 'def456'},
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w2', 'role': 'implementation'},  # 0 units (no candidate yet)
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w2', 'worker_sha': 'def456', 'lead_fast_path': 'no'},  # malformed -> skipped!
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'w3', 'role': 'implementation'},  # still 0 units
            {'event': 'RECEIPT', 'ticket': 'TD', 'task_id': 'w3', 'worker_sha': 'def456'},  # candidate!
            {'event': 'REVIEW', 'ticket': 'TD', 'candidate_sha': 'DEF456', 'verdict': ' rework '},
            {'event': 'REVIEW', 'ticket': 'TD', 'candidate_sha': 'def456', 'verdict': 'APPROVED', 'family_independent': 'yes'},  # malformed -> skipped!
            {'event': 'DISPATCH', 'ticket': 'TD', 'task_id': 'r1', 'role': 'review', 'review_sha': ' def456 '},  # unit 1
            {'event': 'USER_DECISION', 'ticket': 'TD', 'action': ' Rework-Past-Cap ', 'decision': ' allow '},  # grant 1
            {'event': 'USER_DECISION', 'ticket': 'TD', 'action': 123, 'decision': ['APPROVE']},  # safe non-grant
        ]
        self.assertEqual(self.review.rework_units(direct_rows, 'TD'), (1, 1))
        # Blank worker_sha opens the budget via first receipt, but blank PROMOTE SHAs match nothing and open no new window.
        blank_rows = [
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w1', 'role': 'implementation'},
            {'event': 'RECEIPT', 'ticket': 'TB', 'task_id': 'w1', 'status': 'FAILED', 'worker_sha': '  '},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w2', 'role': 'implementation'},  # unit 1
            {'event': 'PROMOTE', 'candidate_sha': '  ', 'tickets': {'TB': ''}},
            {'event': 'DISPATCH', 'ticket': 'TB', 'task_id': 'w3', 'role': 'implementation'},  # unit 2
        ]
        self.assertEqual(self.review.rework_units(blank_rows, 'TB'), (2, 0))

    def test_8_over_budget_ledger_grant_consumption_and_pre_budget_grants(self):
        sha0 = '0' * 40
        # Part A: ledger already at 5 units and no grant -> next unit refused; 1 grant allows 1 unit, then refused again.
        self._append_raw({'ts': '2026-11-30T10:00:00+09:00', 'event': 'DISPATCH', 'ticket': 'T8A', 'task_id': 'w0', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'})
        self._append_raw({'ts': '2026-11-30T10:00:01+09:00', 'event': 'RECEIPT', 'ticket': 'T8A', 'task_id': 'w0', 'status': 'READY', 'worker_sha': sha0})
        for i in range(1, 6):
            self._append_raw({'ts': f'2026-11-30T10:00:0{i+1}+09:00', 'event': 'DISPATCH', 'ticket': 'T8A', 'task_id': f'w{i}', 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'})
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8A'), (5, 0))

        self._reserve_slot('w1', 'T8A')
        before = self._snap()
        r_ref1 = self._cp('event', 'DISPATCH', 'ticket=T8A', 'task_id=w6', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref1, 'T8A', 5, 2)
        self.assertEqual(self._snap(), before)

        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T8A', 'decision=APPROVE', 'action=rework-past-cap', 'what=one more').returncode, 0)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8A'), (5, 1))
        r_ok = self._cp('event', 'DISPATCH', 'ticket=T8A', 'task_id=w6', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8A'), (6, 0))

        self._reserve_slot('w1', 'T8A')
        before2 = self._snap()
        r_ref2 = self._cp('event', 'DISPATCH', 'ticket=T8A', 'task_id=w7', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1')
        self._assert_budget_refusal(r_ref2, 'T8A', 6, 2)
        self.assertEqual(self._snap(), before2)

        # Part B: two grants recorded before the budget is spent allow the 3rd and 4th unit and not the 5th.
        self.assertEqual(self._writer_run('T8B', 'wb0', sha0, slot='w2').returncode, 0)
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T8B', 'decision=APPROVE', 'action=rework-past-cap', 'what=grant 1').returncode, 0)
        self.assertEqual(self._cp('event', 'USER_DECISION', 'ticket=T8B', 'decision=APPROVE', 'action=rework-past-cap', 'what=grant 2').returncode, 0)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8B'), (0, 2))
        self.assertEqual(self._writer_run('T8B', 'wb1', sha0, slot='w2').returncode, 0)  # unit 1
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8B'), (1, 2))
        self.assertEqual(self._writer_run('T8B', 'wb2', sha0, slot='w2').returncode, 0)  # unit 2
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8B'), (2, 2))
        self.assertEqual(self._writer_run('T8B', 'wb3', sha0, slot='w2').returncode, 0)  # unit 3 (uses grant 1)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8B'), (3, 1))
        self.assertEqual(self._writer_run('T8B', 'wb4', sha0, slot='w2').returncode, 0)  # unit 4 (uses grant 2)
        self.assertEqual(self.review.rework_units(self._load_rows(), 'T8B'), (4, 0))

        self._reserve_slot('w2', 'T8B')
        before3 = self._snap()
        r_ref3 = self._cp('event', 'DISPATCH', 'ticket=T8B', 'task_id=wb5', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2')
        self._assert_budget_refusal(r_ref3, 'T8B', 4, 2)
        self.assertEqual(self._snap(), before3)


if __name__ == '__main__':
    unittest.main()
