#!/usr/bin/env python3
"""Unit tests for Refinery v1 enforced control-plane (cp.py, _review.py, run_metrics.py, shared locks)."""
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
RM_PY = os.path.join(REF_SCRIPTS, 'run_metrics.py')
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
        self.assertEqual(q, {'control_plane': 'refinery', 'schema_version': 1, 'integration_head': None, 'slots': {}, 'tickets': []})
        # Re-init refused
        self.assertNotEqual(run_tool(CP_PY, fresh, 'init').returncode, 0)

        # Reserved event & queue & ticket fields refused
        for args in (
            ('event', 'DECISION', 'what=x', 'event=REVIEW'),
            ('event', 'DECISION', 'what=x', 'ts.nested=1'),
            ('add', 'T1', 'id=T2'),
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

    def test_6_archive_idempotency_active_lease_guard_and_shadow_refusal(self):
        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'DONE1', 'status=PROMOTED').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'HELD1', 'status=DONE').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'set', 'slot:w1', 'status=PINNED', 'ticket_id=HELD1').returncode, 0)

        done1 = next(t for t in self.load_q()['tickets'] if t['id'] == 'DONE1')
        with open(os.path.join(self.tmp, 'QUEUE.archive.json'), 'w', encoding='utf-8') as f:
            json.dump({'schema_version': 1, 'tickets': [done1]}, f)

        r = run_tool(CP_PY, self.tmp, 'archive')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('deduped 1', r.stdout)
        self.assertIn('skipped active leases: HELD1', r.stdout)

        # Shadowing archived ticket id refused
        r2 = run_tool(CP_PY, self.tmp, 'add', 'DONE1')
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn('QUEUE.archive.json', r2.stderr)

        # Conflicting archive payload refused
        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'DONE2', 'status=DONE').returncode, 0)
        with open(os.path.join(self.tmp, 'QUEUE.archive.json'), encoding='utf-8') as f:
            arch = json.load(f)
        arch['tickets'].append({'id': 'DONE2', 'status': 'DIFFERENT'})
        with open(os.path.join(self.tmp, 'QUEUE.archive.json'), 'w', encoding='utf-8') as f:
            json.dump(arch, f)
        r3 = run_tool(CP_PY, self.tmp, 'archive')
        self.assertNotEqual(r3.returncode, 0)
        self.assertIn('archive conflict', r3.stderr)

    def test_7_detail_confinement_and_junction_refused(self):
        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'T1', 'detail=../escape.json').returncode, 0)
        r = run_tool(CP_PY, self.tmp, 'detail', 'T1', 'a=1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('escapes control-plane directory', r.stderr)

        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'T2', 'detail=QUEUE.json').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'detail', 'T2', 'schema_version:=99').returncode, 0)

        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'T3', 'detail=details/T3.json').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'detail', 'T3', 'note=ok').returncode, 0)

        # Symlink / Windows NTFS junction at details/ MUST be refused under lock
        link_tmp = tempfile.mkdtemp(prefix='refinery_detlink_')
        try:
            ext_target = os.path.join(link_tmp, 'outside')
            os.makedirs(ext_target, exist_ok=True)
            s_dir = os.path.join(link_tmp, 'state')
            os.makedirs(s_dir, exist_ok=True)
            self.assertEqual(run_tool(CP_PY, s_dir, 'init').returncode, 0)
            self.assertEqual(run_tool(CP_PY, s_dir, 'add', 'TJ', 'detail=details/evil.json').returncode, 0)
            det_link = os.path.join(s_dir, 'details')
            if os.name == 'nt':
                subprocess.run(['cmd', '/c', 'mklink', '/J', det_link, ext_target], check=True, capture_output=True)
            else:
                os.symlink(ext_target, det_link)
            rj = run_tool(CP_PY, s_dir, 'detail', 'TJ', 'hack=1')
            self.assertNotEqual(rj.returncode, 0)
            self.assertIn('symlink or junction', rj.stderr)
            self.assertFalse(os.path.exists(os.path.join(ext_target, 'evil.json')))
            if os.name == 'nt':
                os.rmdir(det_link)
            else:
                os.unlink(det_link)
        finally:
            _rmtree_force(link_tmp)

    def test_8_review_chain_provider_prefix_cross_ticket_degraded_and_metrics(self):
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

        # Degraded host blocks lead_fast_path & forged family_independent=true
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=claude-code', 'lead_model=claude-opus', 'goal=deg').returncode, 0)
        self._reserve_slot('w2', 'T3')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=w-3', 'role=implementation', 'model=claude-opus', 'slot=w2').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T3', 'task_id=w-3', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T3', f'candidate_sha={sha2}', 'verdict=APPROVED', 'lead_fast_path:=true').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=T3', 'task_id=r-3', 'role=review', 'model=claude-opus', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=T3', 'task_id=r-3', 'status=APPROVED').returncode, 0)
        self.assertNotEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T3', 'task_id=r-3', f'candidate_sha={sha2}', 'verdict=APPROVED', 'family_independent:=true').returncode, 0)
        r_deg = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=T3', 'task_id=r-3', f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertEqual(r_deg.returncode, 0, r_deg.stderr)
        self.assertFalse(json.loads(r_deg.stdout.strip())['family_independent'])

        # run_metrics.py with heavy CSV + --append
        csv_path = os.path.join(self.tmp, 'runs.csv')
        with open(csv_path, 'w', encoding='utf-8') as f:
            f.write('end,heavy,peak,killed\n2026-11-29T10:35:00+09:00,1,42,\n2026-11-29T10:36:00+09:00,0,88,\n')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'add', 'DONE1', 'status=PROMOTED').returncode, 0)
        r_m = run_tool(RM_PY, self.tmp, '--runs', csv_path, '--append')
        self.assertEqual(r_m.returncode, 0, r_m.stderr)
        self.assertIn('indep=1 degraded=1', r_m.stdout)
        self.assertIn('kills 0, peaks [42]', r_m.stdout)
        self.assertIn('archivable 1', r_m.stdout)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, 'RUN_METRICS.jsonl')))

    def test_9_foreign_or_missing_queue_refused_everywhere_and_lock_contract(self):
        foreign = tempfile.mkdtemp(prefix='refinery-foreign-')
        self.addCleanup(lambda: _rmtree_force(foreign))
        # Missing QUEUE.json refuses events and metrics
        self.assertNotEqual(run_tool(CP_PY, foreign, 'event', 'DECISION', 'what=x').returncode, 0)
        self.assertNotEqual(run_tool(RM_PY, foreign).returncode, 0)

        # Foreign schema_version=2 queue without control_plane="refinery" refused on ALL commands
        with open(os.path.join(foreign, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump({'schema_version': 2, 'workflow_id': 'legacy', 'tickets': []}, f)
        for cmd in (('show',), ('add', 'T1'), ('event', 'DECISION', 'what=x')):
            r = run_tool(CP_PY, foreign, *cmd)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('not a Refinery queue', r.stderr)
        self.assertNotEqual(run_tool(RM_PY, foreign).returncode, 0)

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

    def test_10_review_executed_model_duplicate_rework_fastpath_wrong_ticket_and_gate_lock(self):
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

        # 3. REWORK by distinct family (claude) succeeds, duplicate REVIEW for same task_id refused,
        #    and Lead fast-path is forbidden for TR1 after REWORK even on a new commit sha2!
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=rr-rw', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=rr-rw', 'status=REWORK').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK').returncode, 0)
        r_dup = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', 'task_id=rr-rw', f'candidate_sha={sha1}', 'verdict=REWORK')
        self.assertNotEqual(r_dup.returncode, 0)
        self.assertIn('duplicate REVIEW', r_dup.stderr)

        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r2', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r2', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        r_fp = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', f'candidate_sha={sha2}', 'verdict=APPROVED', 'lead_fast_path:=true')
        self.assertNotEqual(r_fp.returncode, 0)
        self.assertIn('after a prior REWORK', r_fp.stderr)

        # 3b. Cross-RUN_START REWORK persistence + single-use reviewer task_id + post-DISPATCH causality:
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=new-session').returncode, 0)
        self._reserve_slot('w1', 'TR1')
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'DISPATCH', 'ticket=TR1', 'task_id=tw-r3', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_tool(CP_PY, self.tmp, 'event', 'RECEIPT', 'ticket=TR1', 'task_id=tw-r3', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        r_fp_xrun = run_tool(CP_PY, self.tmp, 'event', 'REVIEW', 'ticket=TR1', f'candidate_sha={sha2}', 'verdict=APPROVED', 'lead_fast_path:=true')
        self.assertNotEqual(r_fp_xrun.returncode, 0)
        self.assertIn('after a prior REWORK', r_fp_xrun.stderr)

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


if __name__ == '__main__':
    unittest.main()
