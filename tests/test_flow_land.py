#!/usr/bin/env python3
"""Tests for flow.py: builds by the Lead itself (--self), charter and rulings, land, the PROMOTED state and report."""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_flow as tf  # noqa: E402

WRITER, REVIEWER = tf.WRITER, tf.REVIEWER
PASS3 = [('R1', 'pass', ''), ('R2', 'pass', ''), ('R3', 'pass', '')]
SUB = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST}
NOTES = {'notes.md': '# Notes\n'}


class TestFlowLand(unittest.TestCase):
    # The fixture and helpers of test_flow.TestFlow (a team repo with slots w1 and w2, and a t3-code RUN_START whose
    # Lead is m21), bound as functions so that TestFlow's own tests are not collected here a second time.
    setUp, ok, flow, json_file, contract_obj, plan, commit, verdict, snap, rows, queue, next_fields = (
        vars(tf.TestFlow)[n] for n in ('setUp', 'ok', 'flow', 'json_file', 'contract_obj', 'plan', 'commit', 'verdict', 'snap',
                                       'rows', 'queue', 'next_fields'))

    # helpers

    def wt(self, slot):
        return os.path.realpath(os.path.join(self.repo, '.refinery', 'worktrees', slot))

    def ready(self, change, files, slot='w1', mode=('--model', WRITER), *, base='main', **contract):
        """Plan, build, submit and approve a change; return its approved commit."""
        self.plan(change, **contract)
        self.ok(self.flow('start', change, '--slot', slot, '--base', base, *mode))
        sha = self.commit(files, wt=self.wt(slot))
        self.ok(self.flow('submit', change, '--sha', sha))
        self.ok(self.flow('review', change, '--model', REVIEWER))
        self.ok(self.verdict(change, sha, PASS3))
        return sha

    def run_start(self, lead='m21'):
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RUN_START', 'harness=t3-code', f'lead_model={lead}', 'goal=next session'))

    def head(self, branch='main'):
        return tf.git(self.repo, 'rev-parse', f'refs/heads/{branch}')

    def refs(self):
        return tf.git(self.repo, 'for-each-ref', '--format=%(refname) %(objectname)')

    def states(self, *changes):
        return [self.next_fields(c)['state'] for c in changes]

    def same_path(self, a, b):
        self.assertEqual(os.path.normcase(a), os.path.normcase(b))

    # B1

    def test_self_start_binds_run_to_one_change(self):
        for change in ('C1', 'C2', 'C3'):
            self.plan(change)
        r = self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        task, cpath, spath = r.stdout.splitlines()
        self.assertEqual(task, 'C1-w1')
        self.same_path(cpath, os.path.join(self.sdir, 'contracts', 'C1.json'))
        self.same_path(spath, self.wt('w1'))
        self.assertFalse(os.path.exists(os.path.join(self.sdir, 'briefs')))
        d = self.rows()[-1]
        self.assertEqual({k: d.get(k) for k in ('event', 'ticket', 'task_id', 'role', 'model', 'slot', 'flow', 'self')},
                         {'event': 'DISPATCH', 'ticket': 'C1', 'task_id': 'C1-w1', 'role': 'implementation', 'model': 'm21',
                          'slot': 'w1', 'flow': 'start', 'self': True})
        self.assertEqual(self.queue()['slots']['w1']['task_id'], 'C1-w1')

        def refused(args, needle):
            before = self.snap()
            r = self.flow(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(needle, r.stderr, args)
            self.assertEqual(self.snap(), before, args)

        # The run is bound to C1: another change cannot be started in it, by a delegate or by the Lead.
        fresh = 'record a new RUN_START in a fresh session to build another change'
        refused(('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER), f'this run is bound by --self to C1; {fresh}')
        refused(('start', 'C2', '--slot', 'w2', '--base', 'main', '--self'), f'it holds a writer round of C1; {fresh}')
        self.assertEqual(self.queue()['slots']['w2']['status'], 'IDLE')

        # A new run may start another change; --self is then refused, as this run already holds a start of another change.
        self.run_start('m90')
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER))
        refused(('start', 'C3', '--slot', 'w2', '--base', 'main', '--self'), f'it holds a writer round of C2; {fresh}')

        # fix uses the mode of the change's start, and a --self fix binds its run as a --self start does.
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'fail', 'app.py:5 returns a + b'), ('R2', 'pass', ''), ('R3', 'pass', '')]))
        refused(('fix', 'C1', '--slot', 'w1', '--model', WRITER), "refused: fix uses the mode of C1's start; pass --self")
        refused(('fix', 'C1', '--slot', 'w1', '--self'), f'it holds a writer round of C2; {fresh}')
        with mock.patch.dict(os.environ, {'REFINERY_USER_CONFIG': os.path.join(self.tmp, 'missing-roster.json')}):
            self.run_start()
        self.assertEqual(self.rows()[-1]['lead_family'], 'unknown')
        lines = self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--self')).stdout.splitlines()
        self.assertEqual(lines[0], 'C1-w2')
        self.same_path(lines[1], os.path.join(self.sdir, 'contracts', 'C1.json'))
        self.same_path(lines[2], self.wt('w1'))
        self.assertIn(f'The base commit is the previous submission {sha}: add commits on top of it.', lines)
        self.assertIn('- R1: sub(a, b) returns a - b. | evidence: app.py:5 returns a + b', lines)
        self.assertFalse(os.path.exists(os.path.join(self.sdir, 'briefs', 'C1-w2.md')))
        d = self.rows()[-1]
        self.assertEqual((d['flow'], d['model'], d['self'], d['base_sha']), ('fix', 'm21', True, sha))
        self.assertEqual(self.states('C1', 'C2', 'C3'), ['FIXING', 'BUILDING', 'PLANNED'])

    def test_degraded_self_start_accepts_unknown_lead_family(self):
        self.plan()
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RUN_START', 'harness=claude-code', 'lead_model=m90'))
        self.assertEqual(self.rows()[-1]['lead_family'], 'unknown')
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        self.assertEqual((self.rows()[-1]['flow'], self.rows()[-1]['family']), ('start', 'unknown'))

    def test_one_family_full_hosts_review_both_rounds_and_promote(self):
        def roster(host, reviewers, families):
            self.roster.write_text(json.dumps({
                'schema_version': 2, 'families': families,
                'harnesses': {host: {'roles': {'reviewers': reviewers}}},
            }), encoding='utf-8')

        def refused(needle, *args):
            before = self.snap()
            result = self.flow(*args)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(needle, result.stderr)
            self.assertEqual(self.snap(), before)
            return result.stderr

        review = ('review', 'C1', '--model')
        roster('t3-code', [{'model': 'm90'}, {'model': ' M90 '}, {'model': 'M90'}, {'model': 'm02'}], {'azurel': []})
        self.run_start('m90')
        self.assertEqual((self.rows()[-1]['review_mode'], self.rows()[-1]['lead_family']), ('one-family', 'unknown'))
        report = self.ok(self.flow('report')).stdout
        self.assertEqual(report, 'total (whole ledger) changes=0 model_runs=0 median_to_ready=- '
                                 'approved_at_first_review=0 latest_review_mode=one-family\n')
        refused('C1 is UNPLANNED', *review, 'm90')
        self.plan()
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        contract = os.path.join(self.sdir, 'contracts', 'C1.json')
        with open(contract, 'rb') as f:
            raw = f.read()
        with open(contract, 'wb') as f:
            f.write(b'{}')
        refused('differs from the contract recorded by plan', *review, 'm90', '--task-id', 'C1-w1')
        with open(contract, 'wb') as f:
            f.write(raw)
        refused('task id C1-w1 is already used', *review, 'm90', '--task-id', 'C1-w1')
        self.assertNotIn('families table', refused('--model must be non-empty', *review, ' '))
        self.assertIn(str(self.roster), refused("use reviewer 'M90'", *review, '  m90  '))
        self.assertFalse(os.path.exists(os.path.join(self.sdir, 'briefs', 'C1-r1.md')))
        self.ok(self.flow(*review, ' M90 '))
        self.ok(self.verdict('C1', sha, [('R1', 'fail', 'missing check'), *PASS3[1:]]))
        self.assertFalse(self.rows()[-1]['family_independent'])
        report = self.ok(self.flow('report')).stdout.splitlines()
        self.assertIn('state=REWORK', report[0])
        self.assertEqual(report[1], '  one-family review: writer_models=["m90"] reviewer_model="M90"')

        roster('paseo', [{'model': 'm02'}, {'provider': ' p01/m90 '}, {'provider': ' p02/m90 '},
                         {'provider': 'p02/m90'}, {'provider': 'p03/m90'}], {'azurel': []})
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RUN_START', 'harness=paseo', 'lead_model=p01/m90'))
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--self'))
        fixed = self.commit({'test_app.py': tf.TESTS + tf.SUB_TEST + tf.NEG_TEST})
        self.ok(self.flow('submit', 'C1', '--sha', fixed))
        for writer in ('m90', 'p01/m90'):
            self.assertIn(str(self.roster), refused("use reviewer 'p02/m90'", *review, writer))
        self.assertFalse(os.path.exists(os.path.join(self.sdir, 'briefs', 'C1-r2.md')))
        # Changing the roster changes the available reviewers but leaves the active mode fixed.
        roster('paseo', [{'provider': 'p01/m90'}], {'azurel': ['p01/m90'], 'brinel': ['p02/m90']})
        self.ok(self.flow(*review, 'p01/m90'))
        self.assertEqual((self.rows()[-1]['role'], self.rows()[-1]['read_only']), ('review', True))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C1', 'task_id=C1-r2', 'status=APPROVED'))

        def refused_verdict(needle, *fields):
            result = tf.run_py(tf.CP_PY, self.sdir, 'event', 'REVIEW', 'ticket=C1',
                               f'candidate_sha={fixed}', 'verdict=APPROVED', *fields)
            self.assertEqual(result.returncode, 2)
            self.assertIn(needle, result.stderr)

        refused_verdict('has no valid read-only review DISPATCH', 'task_id=C1-w2')
        refused_verdict("refused forged family_independent=true for ticket 'C1' on harness='paseo'",
                        'task_id=C1-r2', 'family_independent:=true')
        self.ok(self.verdict('C1', fixed, PASS3[:1]))
        refused_verdict('duplicate REVIEW verdict', 'task_id=C1-r2')
        self.assertFalse(self.rows()[-1]['family_independent'])
        report = self.ok(self.flow('report')).stdout.splitlines()
        self.assertEqual(report[1], '  one-family review: writer_models=["m90", "p01/m90"] reviewer_model="p01/m90"')
        self.run_start()
        report = self.ok(self.flow('report')).stdout.splitlines()
        self.assertEqual(report[1], '  one-family review: writer_models=["m90", "p01/m90"] reviewer_model="p01/m90"')
        self.assertNotIn('latest_review_mode', report[-1])
        refused("Full harness 't3-code' requires family_independent=true", 'land', 'C1')
        roster('paseo', [], {'azurel': ['p01/m90']})
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RUN_START', 'harness=paseo', 'lead_model=p01/m90'))
        self.ok(self.flow('land', 'C1'))
        promote = next(row for row in self.rows() if row['event'] == 'PROMOTE')
        self.assertEqual((self.head(), promote['family_independent']), (fixed, False))

    def test_self_built_change_refuses_lead_family_reviewer(self):
        self.run_start('m01')
        self.plan()
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        before = self.snap()
        for model in ('m02', 'm03', 'm90'):
            r = self.flow('review', 'C1', '--model', model)
            self.assertNotEqual(r.returncode, 0, model)
            self.assertIn("reviewer's family", r.stderr, model)
            self.assertEqual(self.snap(), before, model)
        # Nor may the Lead approve its own build with a fast-path verdict.
        r = tf.run_py(tf.CP_PY, self.sdir, 'event', 'REVIEW', 'ticket=C1', f'candidate_sha={sha}', 'verdict=APPROVED',
                      'lead_fast_path:=true')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('REVIEW refused: lead_fast_path is not an approval', r.stderr)
        self.assertEqual(self.snap(), before)

        # A later session led by another family does not change who wrote the change.
        self.run_start('m51')
        r = self.flow('review', 'C1', '--model', 'm02')
        self.assertIn("reviewer's family (azurel) must be known and differ from every writer's (azurel)", r.stderr)
        self.ok(self.flow('review', 'C1', '--model', 'm21'))
        self.ok(self.verdict('C1', sha, PASS3))
        rv = self.rows()[-1]
        self.assertEqual((rv['event'], rv['verdict'], rv['author_family'], rv['reviewer_family'], rv['family_independent']),
                         ('REVIEW', 'APPROVED', 'azurel', 'cirrel', True))
        self.assertEqual(self.states('C1'), ['READY'])

    # B2

    def test_charter_and_rulings_printed_by_next(self):
        self.plan('C1')
        r = self.ok(self.flow('next'))
        self.assertEqual(r.stderr, '')
        self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], ['C1'])

        self.ok(self.flow('rule', 'before the first charter'))
        prior = self.rows()[-1]
        view = self.ok(self.flow('next', '--direction')).stdout.splitlines()
        self.assertEqual(view[:3], ['charter: none', f"rule {prior['ts']} -: before the first charter",
                                    'C1 state=PLANNED slot=- sha=-'])
        self.ok(self.flow('rule', 'C1 ruling before both charters', '--change', 'C1'))

        stored = os.path.join(self.sdir, 'charter.md')
        before = self.snap()
        for label, raw, needle in (('oversize', b'x' * (16 * 1024 + 1), 'larger than 16 KB'),
                                   ('not utf-8', b'goal: \xff\xfe keep\n', 'is not UTF-8 text')):
            r = self.flow('charter', self.json_file(None, raw=raw))
            self.assertNotEqual(r.returncode, 0, label)
            self.assertIn(needle, r.stderr, label)
            self.assertEqual(self.snap(), before, label)
        self.assertFalse(os.path.exists(stored))
        self.ok(self.flow('charter', self.json_file(None, raw=b'x' * (16 * 1024))))
        self.ok(self.flow('rule', 'between charters'))
        lines = [f'line {n}: keep the command line stable — ünïcode' for n in range(1, 21)]
        raw = ('\n'.join(lines) + '\n').encode('utf-8')
        self.ok(self.flow('charter', self.json_file(None, raw=raw)))
        with open(stored, 'rb') as f:
            self.assertEqual(f.read(), raw)
        row = self.rows()[-1]
        self.assertEqual({k: row.get(k) for k in ('event', 'flow', 'charter_sha256', 'ticket')},
                         {'event': 'DECISION', 'flow': 'charter', 'charter_sha256': hashlib.sha256(raw).hexdigest(), 'ticket': None})

        before = self.snap()
        for text in ('two\nlines', 'x' * 301, '  ', 'tab\x0bline'):
            r = self.flow('rule', text)
            self.assertNotEqual(r.returncode, 0, text)
            self.assertIn('a ruling must be one non-empty line of at most 300 characters', r.stderr, text)
        r = self.flow('rule', 'C9 waits for C1', '--change', 'C9')
        self.assertIn('refused: C9 is UNPLANNED; allowed: plan', r.stderr)
        self.assertEqual(self.snap(), before)
        texts = [f'ruling {n}: no  new dependencies' for n in range(1, 7)] + ['C1 keeps the old flag ' + 'x' * 278]
        for text in texts[:-1]:
            self.ok(self.flow('rule', text))
        self.assertEqual(len(texts[-1]), 300)
        self.ok(self.flow('rule', f'  {texts[-1]}  ', '--change', 'C1'))
        row = self.rows()[-1]
        self.assertEqual({k: row.get(k) for k in ('event', 'flow', 'ticket', 'ruling')},
                         {'event': 'DECISION', 'flow': 'rule', 'ticket': 'C1', 'ruling': texts[-1]})
        self.assertEqual(self.states('C1'), ['PLANNED'])

        # Identical timestamps still separate earlier global rulings from those following the last charter row.
        ts = '2026-11-02T09:00:00+00:00'
        rows = self.rows()
        for row in rows:
            if row.get('flow') in ('charter', 'rule'):
                row['ts'] = ts
        with open(os.path.join(self.sdir, 'MERGE_LEDGER.jsonl'), 'w', encoding='utf-8', newline='\n') as f:
            f.writelines(json.dumps(row) + '\n' for row in rows)

        r = self.ok(self.flow('next'))
        self.assertEqual(r.stderr, '')
        self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], ['C1'])
        r = self.ok(self.flow('next', 'C1'))
        self.assertEqual(r.stderr, '')

        global_rules = [f'rule {ts} -: {text}' for text in texts[:-1]]
        change_rules = [f'  rule {ts}: C1 ruling before both charters', f'  rule {ts}: {texts[-1]}']
        r = self.ok(self.flow('next', '--direction', 'C1'))
        out = r.stdout.splitlines()
        self.assertEqual(r.stderr, '')
        self.assertEqual(len(out), 1 + 12 + len(global_rules) + 1 + len(change_rules) + 1, out)
        self.same_path(out[0], f'charter: {stored}')
        self.assertEqual(out[1:13], lines[:12])
        self.assertEqual(out[13:-1], [*global_rules, 'C1 state=PLANNED slot=- sha=-', *change_rules])
        self.assertEqual(out[-1].split()[:5], ['C1', 'state=PLANNED', 'next=start', 'waits=-', 'handle=-'])

        report = self.ok(self.flow('report')).stdout.splitlines()
        self.assertEqual(report[1:-1], change_rules + global_rules)
        self.assertTrue(report[-1].startswith('total (whole ledger) changes=1 model_runs=0 '))

    # B3

    def test_land_promotes_ready_change(self):
        sha = self.ready('C1', SUB)
        r = self.ok(self.flow('land', 'C1', '--dry-run'))
        self.assertNotIn('[gate]', r.stdout)
        for needle in (f'[promote:dry-run] PASS target=main {self.base[:12]} -> {sha[:12]}',
                       f'[land] C1 dry-run PASS target=main candidate={sha}'):
            self.assertIn(needle, r.stdout)
        self.assertEqual((self.head(), self.states('C1')), (self.base, ['READY']))
        self.assertNotIn('land', [row.get('flow') for row in self.rows()])

        # The approved commit descends from main's head, so it is the candidate; promote accepts the stored gate result.
        r = self.ok(self.flow('land', 'C1'))
        self.assertNotIn('[gate]', r.stdout)
        self.assertIn(f'[promote] OK target=main {self.base[:12]} -> {sha[:12]}', r.stdout)
        self.assertIn(f'[land] C1 PROMOTED target=main candidate={sha}', r.stdout)
        self.assertEqual((self.head(), tf.git(self.repo, 'rev-parse', 'HEAD'), tf.git(self.repo, 'status', '--porcelain')), (sha, sha, ''))
        gfiles = [fn for fn in os.listdir(os.path.join(self.sdir, 'gates')) if fn.endswith('.json')]
        self.assertEqual(len(gfiles), 1)
        with open(os.path.join(self.sdir, 'gates', gfiles[0]), encoding='utf-8') as f:
            gate = json.load(f)
        self.assertEqual((gate['exit_code'], gate['base_sha'], gate['ticket_shas']), (0, self.base, {'C1': sha}))
        rows = self.rows()
        self.assertEqual([row['tickets'] for row in rows if row['event'] == 'PROMOTE'], [{'C1': sha}])
        keys = ('event', 'ticket', 'flow', 'approved_sha', 'candidate_sha', 'target_branch')
        self.assertEqual({k: rows[-1].get(k) for k in keys},
                         {'event': 'DECISION', 'ticket': 'C1', 'flow': 'land', 'approved_sha': sha, 'candidate_sha': sha,
                          'target_branch': 'main'})
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next']), ('PROMOTED', 'none'))
        self.assertNotIn('tickets', self.queue())

    def test_land_merges_diverged_changes_by_script(self):
        sha1 = self.ready('C1', SUB)
        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        head = self.commit({'README.md': 'demo\n'}, wt=self.repo, msg='docs: the target moves on')
        before = self.snap(), self.refs(), tf.git(self.repo, 'worktree', 'list', '--porcelain')
        r = self.ok(self.flow('land', 'C1', 'C2', '--dry-run'))
        self.assertIn('[gate] PASS', r.stdout)
        cand = re.search(r'\[land\] C1,C2 dry-run PASS target=main candidate=([0-9a-f]{40})', r.stdout).group(1)
        # The candidate is built without a working tree: no queue, ledger, ref or worktree HEAD changed.
        self.assertEqual((self.snap(), self.refs(), tf.git(self.repo, 'worktree', 'list', '--porcelain')), before)

        # The same head and approved commits give the same merge commits, so the gate result of the dry run is reused.
        r = self.ok(self.flow('land', 'C1', 'C2'))
        self.assertNotIn('[gate]', r.stdout)
        self.assertIn(f'[land] C1,C2 PROMOTED target=main candidate={cand}', r.stdout)
        self.assertEqual(self.head(), cand)
        m1, second = tf.git(self.repo, 'rev-list', '--parents', '-n', '1', cand).split()[1:]
        self.assertEqual(second, sha2)
        self.assertEqual(tf.git(self.repo, 'rev-list', '--parents', '-n', '1', m1).split()[1:], [head, sha1])
        self.assertEqual(tf.git(self.repo, 'rev-list', cand, f'^{head}', f'^{sha1}', f'^{sha2}').split(), [cand, m1])
        self.assertEqual([tf.git(self.repo, 'log', '-1', '--format=%s', c) for c in (m1, cand)],
                         [f'Merge C1 ({sha1[:12]}) by flow.py land', f'Merge C2 ({sha2[:12]}) by flow.py land'])
        self.assertEqual(tf.git(self.repo, 'diff', '--name-only', head, cand).split(), ['app.py', 'notes.md', 'test_app.py'])
        self.assertEqual([row['tickets'] for row in self.rows() if row['event'] == 'PROMOTE'], [{'C1': sha1, 'C2': sha2}])
        self.assertEqual(self.states('C1', 'C2'), ['PROMOTED', 'PROMOTED'])

    def set_gate_at_submit(self, enabled):
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_at_submit'] = enabled
        self.commit({'.refinery/config.json': json.dumps(cfg, indent=2) + '\n'}, wt=self.repo,
                    msg=f'chore: gate_at_submit {enabled}')

    def test_land_refuses_stacked_tip_alone(self):
        self.set_gate_at_submit(False)
        head = self.head()
        self.plan('C1')
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', head, '--model', WRITER))
        sha1 = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha1))
        sha2 = self.ready('C2', NOTES, slot='w2', base=sha1, scope=['notes.md'], tests=[])

        def refused(c1_state):
            before = self.snap(), self.refs()
            def check(r):
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertNotIn('[gate]', r.stdout + r.stderr)
                self.assertIn(f'1 commit outside every named reviewed range, including 1 unverified wave commit ({sha1[:12]})', r.stderr)
                self.assertIn('Name the changes they belong to in the same land, or land those first.', r.stderr)
                self.assertEqual((self.snap(), self.refs()), before)
                self.assertEqual((self.head(), self.states('C1', 'C2')), (head, [c1_state, 'READY']))
                self.assertNotIn(sha1, tf.git(self.repo, 'rev-list', 'main').splitlines())

            check(self.flow('land', 'C2', '--dry-run'))
            check(self.flow('land', 'C2'))
            check(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha2,
                            '--expected-head', head, '--ticket', 'C2'))

        refused('SUBMITTED')
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha1, PASS3))
        refused('READY')

    def test_land_refuses_unowned_base(self):
        head = self.head()
        tree = tf.git(self.repo, 'rev-parse', 'main^{tree}')
        unowned = tf.git(self.repo, 'commit-tree', tree, '-p', head, '-m', 'unowned')
        self.ready('C1', SUB, base=unowned)
        before = self.snap(), self.refs()
        for flags in (('--dry-run',), ()):
            r = self.flow('land', 'C1', *flags)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(f'1 commit outside every named reviewed range, including 1 unverified wave commit ({unowned[:12]})', r.stderr)
            self.assertEqual((self.snap(), self.refs(), self.head(), self.states('C1')), (*before, head, ['READY']))
            self.assertNotIn(unowned, tf.git(self.repo, 'rev-list', 'main').splitlines())

    def test_land_promotes_whole_stack(self):
        for gate_at_submit in (True, False):
            self.set_gate_at_submit(gate_at_submit)
            for together in (True, False):
                with self.subTest(gate_at_submit=gate_at_submit, together=together):
                    # Give each stack its own files so the target can keep the earlier stacks.
                    tag = f'{int(gate_at_submit)}{int(together)}'
                    c1, c2 = f'Base{tag}', f'Tip{tag}'
                    f1, f2 = f'base{tag}.txt', f'tip{tag}.txt'
                    sha1 = self.ready(c1, {f1: 'base\n'}, scope=[f1], tests=[])
                    sha2 = self.ready(c2, {f2: 'tip\n'}, slot='w2', base=sha1, scope=[f2], tests=[])
                    if together:
                        head = self.head()
                        linear = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha2,
                                           '--expected-head', head, '--tickets', f'{c1}={sha1},{c2}={sha2}')
                        self.assertEqual(linear.returncode, 2, linear.stdout + linear.stderr)
                        self.assertIn('linear-multi-ticket', linear.stderr)
                        self.assertEqual(self.head(), head)
                        r = self.ok(self.flow('land', c1, c2))
                    else:
                        r = self.ok(self.flow('land', c1))
                        self.assertEqual('[gate] PASS' in r.stdout, not gate_at_submit)
                        self.assertEqual((self.head(), self.states(c1, c2)), (sha1, ['PROMOTED', 'READY']))
                        r = self.ok(self.flow('land', c2))
                        self.assertEqual(self.head(), sha2)
                    self.assertEqual('[gate] PASS' in r.stdout, not gate_at_submit)
                    self.assertEqual(self.states(c1, c2), ['PROMOTED', 'PROMOTED'])
                    self.assertTrue({sha1, sha2}.issubset(tf.git(self.repo, 'rev-list', 'main').splitlines()))

    def test_promotion_refuses_missing_start_base(self):
        sha = self.ready('C1', SUB)
        rows = self.rows()
        start = next(row for row in rows if row.get('flow') == 'start')
        del start['base_sha']
        with open(os.path.join(self.sdir, 'MERGE_LEDGER.jsonl'), 'w', encoding='utf-8', newline='\n') as f:
            f.writelines(json.dumps(row) + '\n' for row in rows)
        before = self.snap(), self.refs()
        for r in (self.flow('land', 'C1'),
                  tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha,
                            '--expected-head', self.base, '--ticket', 'C1')):
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn('C1 has no recorded start base', r.stderr)
            self.assertNotIn('[gate]', r.stdout + r.stderr)
        self.assertEqual((self.snap(), self.refs(), self.states('C1')), (*before, ['READY']))

    # B4

    def test_land_refuses_conflict(self):
        mul = {'app.py': tf.APP + '\n\ndef mul(a, b):\n    return a * b\n',
               'test_app.py': tf.TESTS + '\n    def test_mul(self):\n        self.assertEqual(app.mul(2, 3), 6)\n'}
        self.ready('C1', SUB)
        self.ready('C2', mul, slot='w2', tests=['def test_mul'])

        def refused(args, needle):
            before, refs = self.snap(), self.refs()
            r = self.flow('land', *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(needle, r.stderr, args)
            self.assertEqual((self.snap(), self.refs()), (before, refs), args)

        # Conflicting changes: merge-tree reports the conflicting paths and nothing lands.
        refused(('C1', 'C2'), 'refused: merging C2 conflicts in: app.py, test_app.py; nothing was landed')
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])
        self.assertNotIn('land', [row.get('flow') for row in self.rows()])

    def test_land_passes_gate_and_promote_refusals_on(self):
        # With gate_at_submit=false, the fast check passes at submit and the gate runs at land (where -v fails test_quiet).
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_at_submit'] = False
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: gate_at_submit false for land refusal test')
        quiet = '\n    def test_quiet(self):\n        import sys\n        self.assertNotIn("-v", sys.argv)\n'
        self.ready('C1', {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + quiet})
        head = self.commit({'README.md': 'demo\n'}, wt=self.repo, msg='docs: the target moves on')
        ledger, refs = self.snap()[1], self.refs()
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('refinery: gate FAILED for', r.stderr)
        self.assertIn('exit_code=1', r.stderr)
        self.assertEqual((self.snap()[1], self.refs(), self.head()), (ledger, refs, head))
        self.assertEqual(self.states('C1'), ['READY'])

        # promote refuses a checked-out target with an uncommitted tracked change, after a passing gate.
        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        with open(os.path.join(self.repo, 'README.md'), 'a', encoding='utf-8') as f:
            f.write('local edit\n')
        ledger, refs = self.snap()[1], self.refs()
        r = self.flow('land', 'C2')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f'[gate] PASS candidate={sha2[:12]}', r.stdout)
        self.assertIn('refinery: refused promote: checked-out target worktree', r.stderr)
        self.assertIn('has 1 uncommitted tracked entries', r.stderr)
        self.assertEqual((self.snap()[1], self.refs(), self.head()), (ledger, refs, head))
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])

    # B5

    def test_land_reruns_and_refuses_a_zero_test_gate_receipt(self):
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_at_submit'] = False
        cfg['checks']['gate_cmd'] = 'python -c "print(\'Ran 1 test in 0s\\nOK\')"'
        cfg['checks']['gate_count_regex'] = r'^PASS '
        base = self.commit({'.refinery/config.json': json.dumps(cfg)}, wt=self.repo)
        sha = self.ready('C1', SUB)
        r = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha, '--base', base, '--ticket', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('no tests ran', r.stderr)
        receipt = r.stderr.strip().split('recorded at ', 1)[1]
        with open(receipt, encoding='utf-8') as f:
            stored = json.load(f)
        self.assertEqual(stored['exit_code'], 0)
        self.assertIs(stored['regex_matched'], True)
        self.assertEqual(stored['test_count'], 0)

        before = self.snap()
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('no tests ran', r.stderr)
        self.assertIn('still READY', r.stderr)
        self.assertEqual((self.snap(), self.head('main')), (before, base))

    def test_land_does_not_rerun_a_passed_gate(self):
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['protected_branches'] = ['release']
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: protect release')
        tf.git(self.repo, 'branch', 'release', 'main')
        release = self.head('release')
        self.ready('C1', SUB)
        self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])

        # The gate passes, then promote refuses: release is protected and the owner has not decided.
        r = self.flow('land', 'C1', 'C2', '--target', 'release')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('[gate] PASS', r.stdout)
        cand = re.search(r'action=promote-protected candidate_sha=([0-9a-f]{40})', r.stderr).group(1)
        self.assertEqual((self.head('release'), self.states('C1', 'C2')), (release, ['READY'] * 2))
        gate = re.search(r'\[gate\] PASS .* result=(.+)', r.stdout).group(1)
        with open(gate, 'rb') as f:
            stored = f.read()
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'USER_DECISION', f'candidate_sha={cand}', 'decision=APPROVE',
                          'action=promote-protected', 'what=owner approves the release'))

        # The second land builds the same candidate and promotes it on the stored gate result.
        r = self.ok(self.flow('land', 'C1', 'C2', '--target', 'release'))
        self.assertNotIn('[gate]', r.stdout)
        self.assertIn(f'[promote] OK target=release {release[:12]} -> {cand[:12]}', r.stdout)
        with open(gate, 'rb') as f:
            self.assertEqual(f.read(), stored)
        self.assertEqual((self.head('release'), self.head('main')), (cand, release))
        self.assertEqual(self.states('C1', 'C2'), ['PROMOTED', 'PROMOTED'])

    def test_land_requires_a_positive_count_for_legacy_receipt_reuse(self):
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        del cfg['checks']['gate_count_regex']
        cfg['checks']['gate_at_submit'] = False
        base = self.commit({'.refinery/config.json': json.dumps(cfg)}, wt=self.repo)
        sha = self.ready('C1', SUB)
        result = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha, '--base', base, '--ticket', 'C1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        path = result.stderr.strip().split('recorded at ', 1)[1]
        with open(path, encoding='utf-8') as f:
            receipt = json.load(f)
        self.assertIn('Ran 2 tests in ', '\n'.join(receipt['output_tail']))
        reason = 'test count unknown: set checks.gate_count_regex'
        self.assertEqual(receipt.pop('test_count_error'), reason)
        self.assertIsNone(receipt['test_count'])
        # Model otherwise passing receipts under the original config and command digests.
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(receipt, f)
        before = self.snap()
        result = self.flow('land', 'C1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f'({reason}); recorded at {path}', result.stderr)
        self.assertIn('still READY', result.stderr)
        self.assertEqual((self.snap(), self.head()), (before, base))
        with open(path, encoding='utf-8') as f:
            self.assertEqual(json.load(f)['test_count_error'], reason)

        # The former summary parser would have recorded a positive count for this output.
        receipt['test_count'] = 2
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(receipt, f)
        result = self.ok(self.flow('land', 'C1'))
        self.assertNotIn('[gate]', result.stdout)
        self.assertIn(f'[land] C1 PROMOTED target=main candidate={sha}', result.stdout)
        self.assertEqual(self.head(), sha)
        with open(path, encoding='utf-8') as f:
            self.assertEqual(json.load(f), receipt)

    # B6

    def test_promoted_state_and_next_listing(self):
        sha = self.ready('C1', SUB)
        self.ok(self.flow('land', 'C1'))
        self.plan('C2')
        self.ok(self.flow('stop', 'C2', '--reason', 'dropped'))
        self.plan('C3')
        vfile = self.json_file({'review_sha': sha, 'answers': [], 'notes': []})
        for args in (('plan', self.json_file(self.contract_obj())), ('start', 'C1', '--slot', 'w2', '--base', 'main', '--model', WRITER),
                     ('start', 'C1', '--slot', 'w2', '--base', 'main', '--self'), ('submit', 'C1', '--sha', sha),
                     ('review', 'C1', '--model', REVIEWER), ('verdict', 'C1', '--file', vfile), ('fix', 'C1', '--slot', 'w1', '--self'),
                     ('stop', 'C1', '--reason', 'late'), ('land', 'C1'), ('land', 'C1', '--dry-run'), ('rule', 'late', '--change', 'C1')):
            before = self.snap()
            r = self.flow(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn('refused: C1 is PROMOTED; allowed: next', r.stderr, args)
            self.assertEqual(self.snap(), before, args)
        lines = self.ok(self.flow('next')).stdout.splitlines()
        self.assertEqual([ln.split()[0] for ln in lines], ['C3'])
        lines = self.ok(self.flow('next', '--all')).stdout.splitlines()
        self.assertEqual([ln.split()[:3] for ln in lines], [['C1', 'state=PROMOTED', 'next=none'], ['C2', 'state=STOPPED', 'next=none'],
                                                            ['C3', 'state=PLANNED', 'next=start']])
        self.assertEqual(self.states('C1', 'C2'), ['PROMOTED', 'STOPPED'])

        lines = self.ok(self.flow('next', '--direction')).stdout.splitlines()
        self.assertEqual(lines[:2], ['charter: none', 'C3 state=PLANNED slot=- sha=-'])
        self.assertEqual(len(lines), 3)
        lines = self.ok(self.flow('next', '--direction', '--all')).stdout.splitlines()
        self.assertEqual(lines[:2], ['charter: none', f'C1 state=PROMOTED slot=w1 sha={sha}'])
        self.same_path(lines[2], f"  verdict: {os.path.join(self.sdir, 'verdicts', 'C1-r1.json')}")
        self.assertEqual(lines[3:6], ['C2 state=STOPPED slot=- sha=-', '  stopped: dropped', 'C3 state=PLANNED slot=- sha=-'])
        self.assertEqual([ln.split()[:3] for ln in lines[6:]], [['C1', 'state=PROMOTED', 'next=none'],
                                                                ['C2', 'state=STOPPED', 'next=none'],
                                                                ['C3', 'state=PLANNED', 'next=start']])

        # A change promoted by slots.py promote itself: land records the promotion and runs neither gate nor promote.
        head = self.head()
        sha4 = self.ready('C4', NOTES, slot='w2', scope=['notes.md'], tests=[])
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha4, '--base', head, '--ticket', 'C4'))
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha4, '--expected-head', head, '--ticket', 'C4'))
        self.assertEqual(self.states('C4'), ['READY'])
        r = self.ok(self.flow('land', 'C4'))
        self.assertEqual(r.stdout.splitlines(), [f'[land] C4 PROMOTED target=main candidate={sha4}'])
        self.assertEqual((self.rows()[-1]['flow'], self.states('C4')), ('land', ['PROMOTED']))

    # B7

    def test_report_times_and_runs(self):
        self.ready('C1', SUB, mode=('--self',))
        self.ok(self.flow('land', 'C1'))
        self.run_start()
        self.plan('C2', scope=['notes.md'], tests=[])
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER))
        sha2 = self.commit(NOTES, wt=self.wt('w2'))
        self.ok(self.flow('submit', 'C2', '--sha', sha2))
        self.ok(self.flow('review', 'C2', '--model', REVIEWER))
        self.ok(self.verdict('C2', sha2, [('R1', 'fail', 'notes.md:1 says nothing about sub'), ('R2', 'pass', ''), ('R3', 'pass', '')]))
        self.ok(self.flow('fix', 'C2', '--slot', 'w2', '--model', WRITER))
        sha3 = self.commit({'notes.md': '# Notes\n\nsub(a, b) returns a - b.\n'}, wt=self.wt('w2'))
        self.ok(self.flow('submit', 'C2', '--sha', sha3))
        self.ok(self.flow('review', 'C2', '--model', REVIEWER))
        self.ok(self.verdict('C2', sha3, [('R1', 'pass', '')]))
        self.plan('C3')

        # Fixed times on the rows that start a change and move it to READY and PROMOTED; report reads only the ledger.
        t0 = datetime.datetime(2026, 11, 2, 9, 0, tzinfo=datetime.timezone.utc)
        minutes = {('C1', 'start'): 0, ('C1', 'verdict'): 10, ('C1', 'land'): 25, ('C2', 'start'): 0, ('C2', 'verdict'): 41}
        rows = self.rows()
        for row in rows:
            if (row.get('ticket'), row.get('flow')) in minutes:
                row['ts'] = (t0 + datetime.timedelta(minutes=minutes[row['ticket'], row['flow']])).isoformat(timespec='seconds')
        with open(os.path.join(self.sdir, 'MERGE_LEDGER.jsonl'), 'w', encoding='utf-8', newline='\n') as f:
            f.writelines(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)

        def files():
            out = {}
            for root, _, names in os.walk(self.sdir):
                for name in names:
                    with open(os.path.join(root, name), 'rb') as f:
                        out[os.path.join(root, name)] = f.read()
            return out
        before = files()
        r = self.ok(self.flow('report'))
        self.assertEqual(r.stdout.splitlines(), [
            'C1 to_ready=10m to_promoted=25m builds=1 reviews=1 fix_round=no state=PROMOTED',
            'C2 to_ready=41m to_promoted=- builds=2 reviews=2 fix_round=yes state=READY',
            'C3 to_ready=- to_promoted=- builds=0 reviews=0 fix_round=no state=PLANNED',
            'total (whole ledger) changes=3 model_runs=5 median_to_ready=25.5m approved_at_first_review=1'])
        self.assertEqual(files(), before)

    # S1

    def test_stop_accepts_ready_change(self):
        self.ready('C1', SUB)
        refs = self.refs()
        fs = tf._load('_flow_land_test_fs', '_fs.py')
        t = time.monotonic()
        self.ok(self.flow('next'))
        hold = min(20.0, max(1.5, 4 * (time.monotonic() - t)))

        def held(*args):
            # Run a verb while this test holds <state>/.land.lock as a running land does: it must wait, writing nothing, until
            # the lock is free. The hold is scaled as in test_flow's probe of the state lock and stays below the 30 s wait.
            before = self.snap()
            with fs.file_lock(os.path.join(self.sdir, '.land.lock'), timeout=5):
                p = subprocess.Popen([sys.executable, '-B', '-W', 'error', tf.FLOW_PY, '--repo', self.repo, *args],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8')
                time.sleep(hold)
                waiting, unchanged = p.poll() is None, self.snap() == before
            out, err = p.communicate()
            self.assertTrue(waiting, args[0] + out + err)
            self.assertTrue(unchanged, args[0])
            return p.returncode, out, err

        # stop accepts the READY change once no land runs: it records the BLOCKED row and the change is STOPPED.
        rc, out, err = held('stop', 'C1', '--reason', 'the gate keeps failing')
        self.assertEqual((rc, out.splitlines()), (0, ['[stop] C1 STOPPED released=none']), err)
        row = self.rows()[-1]
        self.assertEqual({k: row.get(k) for k in ('event', 'ticket', 'reason', 'flow')},
                         {'event': 'BLOCKED', 'ticket': 'C1', 'reason': 'the gate keeps failing', 'flow': 'stop'})
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next']), ('STOPPED', 'none'))

        # land, which waits for the same lock, then refuses the stopped change, and stop stays refused for it.
        rc, _, err = held('land', 'C1')
        self.assertEqual(rc, 2, err)
        self.assertIn('refused: C1 is STOPPED; allowed: next', err)
        for args in (('land', 'C1', '--dry-run'), ('stop', 'C1', '--reason', 'again')):
            before = self.snap()
            r = self.flow(*args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn('refused: C1 is STOPPED; allowed: next', r.stderr, args)
            self.assertEqual(self.snap(), before, args)
        self.assertEqual(self.refs(), refs)

        # stop stays refused for a PROMOTED change.
        self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        self.ok(self.flow('land', 'C2'))
        before = self.snap()
        r = self.flow('stop', 'C2', '--reason', 'late')
        self.assertEqual(r.returncode, 2)
        self.assertIn('refused: C2 is PROMOTED; allowed: next', r.stderr)
        self.assertEqual(self.snap(), before)
        self.assertEqual(self.states('C1', 'C2'), ['STOPPED', 'PROMOTED'])

    # S2

    def test_land_refusal_names_next_steps(self):
        # With gate_at_submit=false, the gate runs at land (where -v fails C1's test_quiet); promote refuses a checked-out target
        # with an uncommitted tracked change. Each refusal passes through, and the last line on stderr names the next steps.
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_at_submit'] = False
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: gate_at_submit false for next steps test')
        quiet = '\n    def test_quiet(self):\n        import sys\n        self.assertNotIn("-v", sys.argv)\n'
        self.ready('C1', {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + quiet})
        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        head = self.head()

        def refused(changes, needle):
            ledger, refs = self.snap()[1], self.refs()
            r = self.flow('land', *changes)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(needle, r.stderr)
            self.assertEqual(r.stderr.splitlines()[-1],
                             f"[land] {','.join(changes)} still READY: land again, or stop with flow.py stop CHANGE --reason TEXT")
            self.assertEqual((self.snap()[1], self.refs(), self.head()), (ledger, refs, head))
            self.assertEqual(self.states(*changes), ['READY'] * len(changes))

        refused(('C1', 'C2'), 'refinery: gate FAILED for')
        with open(os.path.join(self.repo, 'app.py'), 'a', encoding='utf-8') as f:
            f.write('# local edit\n')
        refused(('C2',), 'refinery: refused promote: checked-out target worktree')

        # Both next steps work: C1 is stopped, and C2 lands once the target is clean, on its stored gate result.
        tf.git(self.repo, 'checkout', '--', 'app.py')
        self.ok(self.flow('stop', 'C1', '--reason', 'its test fails under the gate'))
        r = self.ok(self.flow('land', 'C2'))
        self.assertNotIn('[gate]', r.stdout)
        self.assertEqual((self.states('C1', 'C2'), self.head()), (['STOPPED', 'PROMOTED'], sha2))

    def test_round_one_writer_family_cannot_approve_round_two_commit(self):
        # On a Full host, round 1 (family A = fernal) produces commit X -> REWORK,
        # round 2 (family B = emberel) produces commit Y on top of X.
        # Family A is refused for Y at all three points (flow.py review, cp.py event REVIEW,
        # slots.py promote / flow.py land even with forged ledger rows); family C (azurel) succeeds.
        self.plan('C1')
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', 'm51'))
        sha_x = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha_x))
        self.ok(self.flow('review', 'C1', '--model', 'm01'))
        self.ok(self.verdict('C1', sha_x, [('R1', 'pass', ''), ('R2', 'fail', 'test_app.py:9 missing negative case'),
                                           ('R3', 'pass', '')]))

        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', 'm41'))
        sha_y = self.commit({'test_app.py': tf.TESTS + tf.SUB_TEST + tf.NEG_TEST})
        self.ok(self.flow('submit', 'C1', '--sha', sha_y))

        # 1) flow.py review refuses round-1 family A (and round-2 family B) for Y.
        before_review = self.snap()
        for model in ('m52', 'm42'):
            r = self.flow('review', 'C1', '--model', model)
            self.assertNotEqual(r.returncode, 0, model)
            self.assertIn("reviewer's family", r.stderr, model)
        self.assertEqual(self.snap(), before_review)

        # 2) Recording an APPROVED REVIEW of Y for family A by hand via cp.py event is refused
        #    and cannot carry family_independent=true.
        ledger_path = os.path.join(self.sdir, 'MERGE_LEDGER.jsonl')
        with open(ledger_path, 'rb') as f:
            clean_ledger = f.read()

        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C1', 'task_id=C1-r-hand',
                          'role=review', 'model=m52', 'slot=w1-readonly', f'review_sha={sha_y}'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C1', 'task_id=C1-r-hand', 'status=APPROVED'))
        snap_before_cp_rev = self.snap()
        for extra in ((), ('family_independent:=true',)):
            r_rev = tf.run_py(tf.CP_PY, self.sdir, 'event', 'REVIEW', 'ticket=C1', 'task_id=C1-r-hand',
                              f'candidate_sha={sha_y}', 'verdict=APPROVED', *extra)
            self.assertNotEqual(r_rev.returncode, 0, f'cp.py event REVIEW must refuse round-1 family A ({extra})')
        self.assertEqual(self.snap(), snap_before_cp_rev)

        review_mod = tf._load('_flow_land_review_i1', '_review.py')
        pending = {'event': 'REVIEW', 'ticket': 'C1', 'task_id': 'C1-r-hand', 'candidate_sha': sha_y, 'verdict': 'APPROVED'}
        info_noreq, err_noreq = review_mod.resolve_review(self.rows(), 'C1', sha_y, pending_review=pending,
                                                          require_full_independence=False)
        self.assertIsNone(err_noreq)
        self.assertFalse(info_noreq['family_independent'])

        # 3) slots.py promote and flow.py land refuse Y even when forged APPROVED REVIEW rows
        #    for family A are written straight to MERGE_LEDGER.jsonl.
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha_y, '--base', self.base, '--ticket', 'C1'))
        with open(ledger_path, 'rb') as f:
            before_forged = f.read()
        for claimed_indep in (True, False):
            forged = {
                'ts': '2026-12-02T12:00:00+09:00',
                'event': 'REVIEW',
                'ticket': 'C1',
                'task_id': 'C1-r-hand',
                'candidate_sha': sha_y,
                'verdict': 'APPROVED',
                'author_family': 'emberel',
                'reviewer_family': 'fernal',
                'family_independent': claimed_indep,
            }
            with open(ledger_path, 'wb') as f:
                f.write(before_forged + (json.dumps(forged) + '\n').encode('utf-8'))
            r_prom = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha_y,
                               '--expected-head', self.base, '--ticket', 'C1')
            self.assertNotEqual(r_prom.returncode, 0, f'promote must refuse forged family_independent={claimed_indep}')
            self.assertEqual(self.head(), self.base)

        # Also check flow.py land with forged flow rows that move C1 to READY on family A's review.
        forged_flow_rows = [
            {'ts': '2026-12-02T12:00:00+09:00', 'event': 'DISPATCH', 'ticket': 'C1', 'task_id': 'C1-r-forged',
             'role': 'review', 'model': 'm52', 'family': 'fernal', 'slot': 'w1-readonly', 'review_sha': sha_y,
             'read_only': True, 'flow': 'review', 'asked': ['R2']},
            {'ts': '2026-12-02T12:00:01+09:00', 'event': 'RECEIPT', 'ticket': 'C1', 'task_id': 'C1-r-forged',
             'status': 'APPROVED', 'review_sha': sha_y, 'flow': 'verdict'},
            {'ts': '2026-12-02T12:00:02+09:00', 'event': 'REVIEW', 'ticket': 'C1', 'task_id': 'C1-r-forged',
             'candidate_sha': sha_y, 'verdict': 'APPROVED', 'flow': 'verdict', 'failed': [], 'findings': [],
             'dismissed': [], 'author_family': 'emberel', 'reviewer_family': 'fernal', 'family_independent': True},
        ]
        with open(ledger_path, 'wb') as f:
            f.write(clean_ledger + ''.join(json.dumps(r) + '\n' for r in forged_flow_rows).encode('utf-8'))
        r_land = self.flow('land', 'C1')
        self.assertNotEqual(r_land.returncode, 0, 'flow.py land must refuse forged round-1 family approval')
        self.assertEqual(self.head(), self.base)

        # Restore clean SUBMITTED ledger: a third family C (azurel) still approves and promotes Y.
        with open(ledger_path, 'wb') as f:
            f.write(clean_ledger)
        self.ok(self.flow('review', 'C1', '--model', 'm01'))
        self.ok(self.verdict('C1', sha_y, [('R2', 'pass', '')]))
        rv = self.rows()[-1]
        self.assertEqual((rv['verdict'], rv['reviewer_family'], rv['family_independent'], rv['author_families']),
                         ('APPROVED', 'azurel', True, ['emberel', 'fernal']))
        r_ok = self.ok(self.flow('land', 'C1'))
        self.assertIn(f'[land] C1 PROMOTED target=main candidate={sha_y}', r_ok.stdout)
        self.assertEqual(self.head(), sha_y)

    def test_readonly_writer_role_dispatch_does_not_block_reviewer(self):
        # On a Full host, family A (fernal) submits the only writing round (commit X).
        # A same-ticket role=implementation read_only:=true dispatch for family B (azurel),
        # plus a receipt paired with its task_id (carrying emberel), is not a writing round:
        # B can still review, approve and promote X.
        self.plan('C1')
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', 'm51'))
        sha_x = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha_x))

        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C1', 'task_id=C1-ro1',
                          'role=implementation', 'read_only:=true', 'model=m01', 'slot=w1-readonly'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C1', 'task_id=C1-ro1',
                          'status=OK', 'model=m41'))

        self.ok(self.flow('review', 'C1', '--model', 'm02'))
        self.ok(self.verdict('C1', sha_x, PASS3))
        rv = self.rows()[-1]
        self.assertEqual((rv['verdict'], rv['author_family'], rv['reviewer_family'], rv['family_independent']),
                         ('APPROVED', 'fernal', 'azurel', True))
        self.assertNotIn('author_families', rv)
        r_ok = self.ok(self.flow('land', 'C1'))
        self.assertIn(f'[land] C1 PROMOTED target=main candidate={sha_x}', r_ok.stdout)
        self.assertEqual(self.head(), sha_x)

    # G3

    def test_land_reuses_submit_gate_for_same_tree(self):
        # Count every execution of the gate command via a counter log outside the repo.
        gate_log = os.path.join(self.tmp, 'gate_runs.log')
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_cmd'] = (
            f'python -c "import os, subprocess, unittest; '
            f't = subprocess.check_output([\'git\', \'rev-parse\', \'HEAD^{{tree}}\'], text=True).strip(); '
            f'open({gate_log!r}, \'a\', encoding=\'utf-8\').write(t + \'\\n\'); '
            f'r = unittest.main(module=\'test_app\', exit=False); print(\'OK\' if r.result.wasSuccessful() else \'FAIL\'); '
            f'raise SystemExit(0 if r.result.wasSuccessful() else 1)"'
        )
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: counting gate_cmd')
        self.base = self.head()

        # 1) Single READY change descending from main: submit runs gate once; land reuses it (no gate command run).
        sha1 = self.ready('C1', SUB)
        with open(gate_log, encoding='utf-8') as f:
            runs_after_submit = f.read().splitlines()
        self.assertEqual(runs_after_submit, [tf.git(self.repo, 'rev-parse', f'{sha1}^{{tree}}')])

        r_land = self.ok(self.flow('land', 'C1'))
        self.assertNotIn('[gate]', r_land.stdout)
        self.assertIn(f'[land] C1 PROMOTED target=main candidate={sha1}', r_land.stdout)
        self.assertEqual(self.head(), sha1)
        with open(gate_log, encoding='utf-8') as f:
            runs_after_land = f.read().splitlines()
        self.assertEqual(runs_after_land, runs_after_submit)

        # 2) When the trusted config / gate command changes since submit (on the same tree and same target head),
        #    land MUST rerun the gate before promoting!
        # Commit integration_branch='dev' on main first so team governance reads refs/heads/dev, then branch dev from main.
        cfg['integration_branch'] = 'dev'
        cfg['protected_branches'] = []
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: use dev as integration_branch')
        tf.git(self.repo, 'branch', 'dev', 'main')

        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        tree2 = tf.git(self.repo, 'rev-parse', f'{sha2}^{{tree}}')
        with open(gate_log, encoding='utf-8') as f:
            before_cfg_change = f.read().splitlines()
        self.assertEqual(before_cfg_change[-1], tree2)

        # Update trusted gate_cmd on integration_branch 'dev' (main does NOT move; C2 still descends from main).
        tf.git(self.repo, 'checkout', 'dev')
        cfg['checks']['gate_cmd'] = (
            f'python -c "import os, subprocess, unittest; '
            f't = subprocess.check_output([\'git\', \'rev-parse\', \'HEAD^{{tree}}\'], text=True).strip(); '
            f'open({gate_log!r}, \'a\', encoding=\'utf-8\').write(\'v2:\' + t + \'\\n\'); '
            f'r = unittest.main(module=\'test_app\', exit=False); print(\'OK\' if r.result.wasSuccessful() else \'FAIL\'); '
            f'raise SystemExit(0 if r.result.wasSuccessful() else 1)"'
        )
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: change gate_cmd on dev')
        tf.git(self.repo, 'checkout', 'main')

        r_land2 = self.ok(self.flow('land', 'C2', '--target', 'main'))
        self.assertIn('[gate] PASS', r_land2.stdout)
        self.assertIn(f'[land] C2 PROMOTED target=main candidate={sha2}', r_land2.stdout)
        self.assertEqual(self.head('main'), sha2)
        with open(gate_log, encoding='utf-8') as f:
            after_cfg_change = f.read().splitlines()
        self.assertEqual(after_cfg_change, before_cfg_change + [f'v2:{tree2}'])

    def test_wave_land_gates_new_tree(self):
        gate_log = os.path.join(self.tmp, 'wave_gate_runs.log')
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['gate_cmd'] = (
            f'python -c "import subprocess, unittest; '
            f't = subprocess.check_output([\'git\', \'rev-parse\', \'HEAD^{{tree}}\'], text=True).strip(); '
            f'open({gate_log!r}, \'a\', encoding=\'utf-8\').write(t + \'\\n\'); '
            f'r = unittest.main(module=\'test_app\', exit=False); print(\'OK\' if r.result.wasSuccessful() else \'FAIL\'); '
            f'raise SystemExit(0 if r.result.wasSuccessful() else 1)"'
        )
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: counting gate_cmd for wave')

        # 1) Multi-change wave land: submit gates C1 and C2 (2 runs); wave land builds 2 merge commits
        #    and runs the gate ONCE on the final merged tree (3 runs total).
        sha1 = self.ready('C1', SUB)
        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        tree1 = tf.git(self.repo, 'rev-parse', f'{sha1}^{{tree}}')
        tree2 = tf.git(self.repo, 'rev-parse', f'{sha2}^{{tree}}')
        with open(gate_log, encoding='utf-8') as f:
            self.assertEqual(f.read().splitlines(), [tree1, tree2])

        r_wave = self.ok(self.flow('land', 'C1', 'C2'))
        self.assertIn('[gate] PASS', r_wave.stdout)
        cand_wave = re.search(r'\[land\] C1,C2 PROMOTED target=main candidate=([0-9a-f]{40})', r_wave.stdout).group(1)
        tree_wave = tf.git(self.repo, 'rev-parse', f'{cand_wave}^{{tree}}')
        self.assertNotIn(tree_wave, (tree1, tree2))
        with open(gate_log, encoding='utf-8') as f:
            self.assertEqual(f.read().splitlines(), [tree1, tree2, tree_wave])

        # 2) Single change when target moved since change started: submit gates C3; target moves;
        #    land merges and runs the gate ONCE on the new merged tree.
        sha3 = self.ready('C3', {'extra.txt': 'hello\n'}, slot='w1', scope=['extra.txt'], tests=[])
        tree3 = tf.git(self.repo, 'rev-parse', f'{sha3}^{{tree}}')
        self.commit({'README.md': 'target moved\n'}, wt=self.repo, msg='docs: move target')
        r_single_merge = self.ok(self.flow('land', 'C3'))
        self.assertIn('[gate] PASS', r_single_merge.stdout)
        cand_m = re.search(r'\[land\] C3 PROMOTED target=main candidate=([0-9a-f]{40})', r_single_merge.stdout).group(1)
        tree_m = tf.git(self.repo, 'rev-parse', f'{cand_m}^{{tree}}')
        self.assertNotEqual(tree_m, tree3)
        with open(gate_log, encoding='utf-8') as f:
            self.assertEqual(f.read().splitlines(), [tree1, tree2, tree_wave, tree3, tree_m])

    def test_generated_globs_ignored(self):
        # 1) _git no longer exposes any_glob_match, while glob_match stays.
        import importlib.util
        spec = importlib.util.spec_from_file_location('_git_check', os.path.join(tf.REF_SCRIPTS, '_git.py'))
        git_mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, tf.REF_SCRIPTS)
        spec.loader.exec_module(git_mod)
        self.assertFalse(hasattr(git_mod, 'any_glob_match'))
        self.assertTrue(git_mod.glob_match('a/b/c.py', '**/*.py'))

        # 2) discover.py and render.py no longer emit generated_globs.
        disc_py = os.path.join(tf.INIT_SCRIPTS, 'discover.py')
        with open(os.path.join(self.repo, 'package.json'), 'w', encoding='utf-8') as f:
            json.dump({'name': 'demo', 'scripts': {'test': 'echo ok'}}, f)
        with open(os.path.join(self.repo, 'package-lock.json'), 'w', encoding='utf-8') as f:
            f.write('{}\n')
        r_disc = self.ok(tf.run_py(disc_py, '--repo', self.repo, '--json'))
        self.assertNotIn('generated_globs', json.loads(r_disc.stdout))
        os.remove(os.path.join(self.repo, 'package.json'))
        os.remove(os.path.join(self.repo, 'package-lock.json'))

        with open(os.path.join(self.repo, '.refinery', 'config.json'), encoding='utf-8') as f:
            fresh_cfg = json.load(f)
        self.assertNotIn('generated_globs', fresh_cfg)
        for fname in ('profile.md', 'review-checklist.md', 'worker-envelope.md'):
            with open(os.path.join(self.repo, '.refinery', fname), encoding='utf-8') as f:
                txt = f.read()
            self.assertNotIn('generated_globs', txt)

        # 3) Legacy config.json that still carries generated_globs passes check.py --strict,
        #    brief omits generated_globs, and submit + land ignore the key.
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        fresh_cfg['generated_globs'] = ['manifest.gen.txt']
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(fresh_cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: keep legacy generated_globs key')
        self.ok(tf.run_py(tf.CHECK_PY, '--repo', self.repo, '--strict'))

        self.plan('C1', scope=['app.py', 'test_app.py', 'manifest.gen.txt'])
        _, brief_path, _ = self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER)).stdout.splitlines()
        with open(brief_path, encoding='utf-8') as f:
            self.assertNotIn('generated_globs', f.read())
        sha1 = self.commit({'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST, 'manifest.gen.txt': 'v1\n'})
        r_sub = self.ok(self.flow('submit', 'C1', '--sha', sha1))
        self.assertNotIn('generated', r_sub.stdout)
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha1, PASS3))

        # Target moves on (C1 changes manifest.gen.txt; C2 branches from pre-C1 main and touches notes.md)
        self.plan('C2', scope=['notes.md'], tests=[])
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER))
        sha2 = self.commit(NOTES, wt=self.wt('w2'))
        self.ok(self.flow('submit', 'C2', '--sha', sha2))
        self.ok(self.flow('review', 'C2', '--model', REVIEWER))
        self.ok(self.verdict('C2', sha2, PASS3))

        # Land C1 (which changes manifest.gen.txt) first, advancing target's manifest.gen.txt, then land C2 (merges over it)
        self.ok(self.flow('land', 'C1'))
        self.ok(self.flow('land', 'C2'))
        self.assertEqual(self.states('C1', 'C2'), ['PROMOTED', 'PROMOTED'])

        # 4) Missing base commit is still refused by slots.py receipt's base check.
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'prepare', 'w1', '--base', 'main', '--ticket', 'TMISS', '--reserve'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=TMISS', 'task_id=tmiss-w1',
                          'role=implementation', f'model={WRITER}', 'slot=w1'))
        sha_m = self.commit({'extra_miss.txt': 'x\n'}, wt=self.wt('w1'))
        q_path = os.path.join(self.sdir, 'QUEUE.json')
        with open(q_path, encoding='utf-8') as f:
            q = json.load(f)
        q['slots']['w1']['base_sha'] = '0' * 40
        with open(q_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(q, f, indent=2)
        r_miss = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'receipt', 'w1', '--task-id', 'tmiss-w1', '--worker-sha', sha_m)
        self.assertEqual(r_miss.returncode, 1, r_miss.stdout + r_miss.stderr)
        self.assertIn('FAIL base: base 000000000000 missing', r_miss.stdout)

    def test_land_refuses_unrelated_history_even_via_earlier_merge(self):
        # Use a trivial gate so an orphan-history commit without app.py can pass submit and gate.
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks']['fast_cmd'] = 'python -B -c "print(\'OK\')"'
        cfg['checks']['gate_cmd'] = 'python -B -c "print(\'OK\')"'
        cfg['checks']['gate_count_regex'] = r'^OK$'
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: trivial gate for unrelated-history test')
        head = self.head()

        # Create an unrelated orphan history on branch `imported`.
        p_blob = subprocess.run(
            ['git', '-C', self.repo, 'hash-object', '-w', '--stdin'],
            input=b'imported\n', capture_output=True, check=True,
        )
        blob = p_blob.stdout.decode('utf-8').strip()
        p_tree = subprocess.run(
            ['git', '-C', self.repo, 'mktree'],
            input=f'100644 blob {blob}\timp_base.txt\n'.encode('utf-8'), capture_output=True, check=True,
        )
        imp_root = tf.git(self.repo, 'commit-tree', p_tree.stdout.decode('utf-8').strip(), '-m', 'chore: unrelated root')
        tf.git(self.repo, 'branch', 'imported', imp_root)
        self.assertNotEqual(
            subprocess.run(['git', '-C', self.repo, 'merge-base', head, imp_root], capture_output=True).returncode, 0
        )

        # C1 descends from both main and `imported`.
        self.plan('C1', scope=['imp_base.txt', 'c1.txt'], tests=[])
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        tf.git(self.wt('w1'), 'merge', '--allow-unrelated-histories', '--no-ff', 'imported', '-m', 'merge imported')
        sha1 = self.commit({'c1.txt': 'c1\n'}, wt=self.wt('w1'))
        self.ok(self.flow('submit', 'C1', '--sha', sha1))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha1, PASS3))

        # C2 descends only from `imported` (no merge base with main).
        self.plan('C2', scope=['c2.txt'], tests=[])
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'imported', '--model', WRITER))
        sha2 = self.commit({'c2.txt': 'c2\n'}, wt=self.wt('w2'))
        self.ok(self.flow('submit', 'C2', '--sha', sha2))
        self.ok(self.flow('review', 'C2', '--model', REVIEWER))
        self.ok(self.verdict('C2', sha2, PASS3))

        before, refs = self.snap(), self.refs()
        r = self.flow('land', 'C1', 'C2')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('C2', r.stderr)
        self.assertIn('merge base', r.stderr)
        self.assertEqual((self.snap(), self.refs(), self.head()), (before, refs, head))
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])
        self.assertFalse(any(row.get('event') == 'PROMOTE' for row in self.rows()))

    # W3

    def test_report_lists_dismissals_and_rulings(self):
        # C1 has a dismissed finding and a fail ruling in review 1, then a pass ruling and another dismissed finding in review 2.
        self.plan('C1')
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        sha1 = self.commit(SUB, wt=self.wt('w1'))
        self.ok(self.flow('submit', 'C1', '--sha', sha1))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        v1 = self.json_file({
            'review_sha': sha1,
            'answers': [
                {'id': 'R1', 'answer': 'pass', 'evidence': ''},
                {'id': 'R2', 'answer': 'uncertain', 'evidence': 'test_app.py:9 only checks one pair'},
                {'id': 'R3', 'answer': 'pass', 'evidence': ''},
            ],
            'findings': [
                {'location': 'app.py:5', 'trigger': 'sub(1, True)', 'consequence': 'accepts bool input'},
                {'location': 'app.py:1', 'trigger': 'add(None, 1)', 'consequence': 'pre-existing in base'},
            ],
            'notes': [],
        })
        self.ok(self.flow('verdict', 'C1', '--file', v1, '--rule', 'R2=fail:add a negative case',
                          '--dismiss', 'F2:already present in the base commit'))

        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        sha2 = self.commit({'test_app.py': tf.TESTS + tf.SUB_TEST + tf.NEG_TEST}, wt=self.wt('w1'))
        self.ok(self.flow('submit', 'C1', '--sha', sha2))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        v2 = self.json_file({
            'review_sha': sha2,
            'answers': [
                {'id': 'R2', 'answer': 'pass', 'evidence': 'test_app.py:12 checks sub(1, 4)'},
                {'id': 'F1', 'answer': 'uncertain', 'evidence': 'callers are outside diff'},
            ],
            'findings': [
                {'location': 'test_app.py:12', 'trigger': 'readability', 'consequence': 'naming style nit'},
            ],
            'notes': [],
        })
        self.ok(self.flow('verdict', 'C1', '--file', v2, '--rule', 'F1=pass:callers pass ints only',
                          '--dismiss', 'F3:naming style is a note'))
        self.ok(self.flow('rule', 'leave caller validation to another change', '--change', 'C1'))
        lead_rule = self.rows()[-1]
        self.ok(self.flow('land', 'C1'))

        # C2 has neither dismissed findings nor rulings: report prints nothing new for it.
        self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])

        def files():
            out = {}
            for root, _, names in os.walk(self.sdir):
                for name in names:
                    with open(os.path.join(root, name), 'rb') as f:
                        out[os.path.join(root, name)] = f.read()
            return out
        before = files()
        lines = self.ok(self.flow('report')).stdout.splitlines()
        self.assertEqual(files(), before)

        c1_idx = next(i for i, ln in enumerate(lines) if ln.startswith('C1 '))
        c2_idx = next(i for i, ln in enumerate(lines) if ln.startswith('C2 '))
        tot_idx = len(lines) - 1
        self.assertIn('builds=2 reviews=2 fix_round=yes state=PROMOTED', lines[c1_idx])
        self.assertIn('builds=1 reviews=1 fix_round=no state=READY', lines[c2_idx])
        self.assertTrue(lines[tot_idx].startswith('total (whole ledger) changes=2 model_runs=6 '), lines[tot_idx])
        self.assertTrue(lines[tot_idx].endswith(' approved_at_first_review=1'), lines[tot_idx])

        # C2 has no extra lines between its summary line and total.
        self.assertEqual(c2_idx + 1, tot_idx, lines)

        # C1 has lines naming both dismissed findings (F2, F3) with reasons, and both rulings (R2=fail, F1=pass) with reasons.
        self.assertEqual(lines[c2_idx - 1], f"  rule {lead_rule['ts']}: leave caller validation to another change")
        c1_details = lines[c1_idx + 1:c2_idx - 1]
        self.assertEqual(len(c1_details), 4, c1_details)
        self.assertIn('  dismissed F2: already present in the base commit', c1_details)
        self.assertIn('  dismissed F3: naming style is a note', c1_details)
        self.assertIn('  ruling R2=fail: add a negative case', c1_details)
        self.assertIn('  ruling F1=pass: callers pass ints only', c1_details)

    def test_post_approval_writer_and_readonly_worker_sha_rounds(self):
        # 1) On a Full host, C1 is built by fernal (sha_x), reviewed and approved by azurel (READY).
        #    A post-approval writer DISPATCH in azurel's family makes both slots.py promote and flow.py land refuse,
        #    naming C1 and leaving main unchanged.
        sha_x = self.ready('C1', SUB, slot='w1', mode=('--model', 'm51'))
        ledger_path = os.path.join(self.sdir, 'MERGE_LEDGER.jsonl')
        with open(ledger_path, 'rb') as f:
            ready_ledger = f.read()

        # Post-approval writer DISPATCH in reviewer's family (azurel).
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C1', 'task_id=C1-w-after',
                          'role=implementation', 'model=m01', 'slot=w1'))
        r_prom = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha_x,
                           '--expected-head', self.base, '--ticket', 'C1')
        self.assertNotEqual(r_prom.returncode, 0)
        self.assertIn('C1', r_prom.stderr)
        self.assertEqual(self.head(), self.base)

        r_land = self.flow('land', 'C1')
        self.assertNotEqual(r_land.returncode, 0)
        self.assertIn('C1', r_land.stderr)
        self.assertEqual(self.head(), self.base)

        # Post-approval read_only writer-role DISPATCH in reviewer's family:
        # without a worker_sha receipt it does not block; once paired with a 40-hex worker_sha receipt it blocks both.
        with open(ledger_path, 'wb') as f:
            f.write(ready_ledger)
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C1', 'task_id=C1-ro-after',
                          'role=implementation', 'read_only:=true', 'model=m01', 'slot=w1-readonly'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C1', 'task_id=C1-ro-after', 'status=OK'))
        self.ok(self.flow('land', 'C1', '--dry-run'))

        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C1', 'task_id=C1-ro-after',
                          'status=READY', f'worker_sha={"9" * 40}'))
        r_prom2 = tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'promote', '--candidate', sha_x,
                            '--expected-head', self.base, '--ticket', 'C1')
        self.assertNotEqual(r_prom2.returncode, 0)
        self.assertIn('C1', r_prom2.stderr)
        r_land2 = self.flow('land', 'C1')
        self.assertNotEqual(r_land2.returncode, 0)
        self.assertIn('C1', r_land2.stderr)
        self.assertEqual(self.head(), self.base)

        # 2) Round 1 hand-recorded as read_only writer-role DISPATCH (azurel) + RECEIPT naming worker_sha,
        #    followed by round 2 built by fernal: flow.py review and cp.py event REVIEW both refuse azurel,
        #    while a third family (cirrel) approves and lands C2.
        self.plan('C2', scope=['notes.md'], tests=[])
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C2', 'task_id=C2-ro-w1',
                          'role=implementation', 'read_only:=true', 'model=m01', 'slot=w2'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C2', 'task_id=C2-ro-w1',
                          'status=READY', f'worker_sha={"a" * 40}'))
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', 'm51'))
        sha2 = self.commit(NOTES, wt=self.wt('w2'))
        self.ok(self.flow('submit', 'C2', '--sha', sha2))

        r_rev_flow = self.flow('review', 'C2', '--model', 'm02')
        self.assertNotEqual(r_rev_flow.returncode, 0)
        self.assertIn('azurel', r_rev_flow.stderr)

        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'DISPATCH', 'ticket=C2', 'task_id=C2-r-hand',
                          'role=review', 'model=m02', 'slot=w2-readonly', f'review_sha={sha2}'))
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RECEIPT', 'ticket=C2', 'task_id=C2-r-hand', 'status=APPROVED'))
        r_rev_cp = tf.run_py(tf.CP_PY, self.sdir, 'event', 'REVIEW', 'ticket=C2', 'task_id=C2-r-hand',
                             f'candidate_sha={sha2}', 'verdict=APPROVED')
        self.assertNotEqual(r_rev_cp.returncode, 0)
        self.assertIn('C2', r_rev_cp.stderr)

        self.ok(self.flow('review', 'C2', '--model', 'm21'))
        self.ok(self.verdict('C2', sha2, PASS3))
        rv = self.rows()[-1]
        self.assertEqual((rv['verdict'], rv['reviewer_family'], rv['family_independent'], rv['author_families']),
                         ('APPROVED', 'cirrel', True, ['azurel', 'fernal']))
        r_land_ok = self.ok(self.flow('land', 'C2'))
        self.assertIn(f'[land] C2 PROMOTED target=main candidate={sha2}', r_land_ok.stdout)
        self.assertEqual(self.head(), sha2)


if __name__ == '__main__':
    unittest.main()
