#!/usr/bin/env python3
"""Tests for flow.py: builds by the Lead itself (--self), charter and rulings, land, the PROMOTED state and report."""
import datetime
import hashlib
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_flow as tf  # noqa: E402

WRITER, REVIEWER = tf.WRITER, tf.REVIEWER
PASS3 = [('R1', 'pass', ''), ('R2', 'pass', ''), ('R3', 'pass', '')]
SUB = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST}
NOTES = {'notes.md': '# Notes\n'}


class TestFlowLand(unittest.TestCase):
    # The fixture and helpers of test_flow.TestFlow (a team repo with slots w1, w2 and staging, and a t3-code RUN_START whose
    # Lead is gemini-pro), bound as functions so that TestFlow's own tests are not collected here a second time.
    setUp, ok, flow, json_file, contract_obj, plan, commit, verdict, snap, rows, queue, next_fields = (
        vars(tf.TestFlow)[n] for n in ('setUp', 'ok', 'flow', 'json_file', 'contract_obj', 'plan', 'commit', 'verdict', 'snap',
                                       'rows', 'queue', 'next_fields'))

    # helpers

    def wt(self, slot):
        return os.path.realpath(os.path.join(self.repo, '.refinery', 'worktrees', slot))

    def ready(self, change, files, slot='w1', mode=('--model', WRITER), **contract):
        """Plan, build, submit and approve a change on main; return its approved commit."""
        self.plan(change, **contract)
        self.ok(self.flow('start', change, '--slot', slot, '--base', 'main', *mode))
        sha = self.commit(files, wt=self.wt(slot))
        self.ok(self.flow('submit', change, '--sha', sha))
        self.ok(self.flow('review', change, '--model', REVIEWER))
        self.ok(self.verdict(change, sha, PASS3))
        return sha

    def run_start(self, lead='gemini-pro'):
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'event', 'RUN_START', 'harness=t3-code', f'lead_model={lead}', 'goal=next session'))

    def head(self, branch='main'):
        return tf.git(self.repo, 'rev-parse', f'refs/heads/{branch}')

    def refs(self):
        return tf.git(self.repo, 'for-each-ref', '--format=%(refname) %(objectname)')

    def staging(self):
        stg = self.wt('staging')
        return self.queue()['slots']['staging']['status'], tf.git(stg, 'rev-parse', 'HEAD'), tf.git(stg, 'status', '--porcelain')

    def park_staging(self):
        """Put the idle staging slot at main's head, where a land leaves it after a refusal."""
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'prepare', 'staging', '--base', 'main'))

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
                         {'event': 'DISPATCH', 'ticket': 'C1', 'task_id': 'C1-w1', 'role': 'implementation', 'model': 'gemini-pro',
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
        self.run_start()
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER))
        refused(('start', 'C3', '--slot', 'w2', '--base', 'main', '--self'), f'it holds a writer round of C2; {fresh}')

        # fix uses the mode of the change's start, and a --self fix binds its run as a --self start does.
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'fail', 'app.py:5 returns a + b'), ('R2', 'pass', ''), ('R3', 'pass', '')]))
        refused(('fix', 'C1', '--slot', 'w1', '--model', WRITER), "refused: fix uses the mode of C1's start; pass --self")
        refused(('fix', 'C1', '--slot', 'w1', '--self'), f'it holds a writer round of C2; {fresh}')
        self.run_start()
        lines = self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--self')).stdout.splitlines()
        self.assertEqual(lines[0], 'C1-w2')
        self.same_path(lines[1], os.path.join(self.sdir, 'contracts', 'C1.json'))
        self.same_path(lines[2], self.wt('w1'))
        self.assertIn(f'The base commit is the previous submission {sha}: add commits on top of it.', lines)
        self.assertIn('- R1: sub(a, b) returns a - b. | evidence: app.py:5 returns a + b', lines)
        self.assertFalse(os.path.exists(os.path.join(self.sdir, 'briefs', 'C1-w2.md')))
        d = self.rows()[-1]
        self.assertEqual((d['flow'], d['model'], d['self'], d['base_sha']), ('fix', 'gemini-pro', True, sha))
        self.assertEqual(self.states('C1', 'C2', 'C3'), ['FIXING', 'BUILDING', 'PLANNED'])

    def test_self_built_change_refuses_lead_family_reviewer(self):
        self.run_start('claude-opus')
        self.plan()
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        before = self.snap()
        for model in ('claude-sonnet', 'anthropic/claude-haiku', 'mystery-model'):
            r = self.flow('review', 'C1', '--model', model)
            self.assertNotEqual(r.returncode, 0, model)
            self.assertIn("reviewer's family", r.stderr, model)
            self.assertEqual(self.snap(), before, model)
        # Nor may the Lead approve its own build on the fast path.
        r = tf.run_py(tf.CP_PY, self.sdir, 'event', 'REVIEW', 'ticket=C1', f'candidate_sha={sha}', 'verdict=APPROVED',
                      'lead_fast_path:=true')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('lead_fast_path requires distinct known author_family (claude) and lead_family (claude)', r.stderr)
        self.assertEqual(self.snap(), before)

        # A later session led by another family does not change who wrote the change.
        self.run_start('openai/gpt-pro')
        r = self.flow('review', 'C1', '--model', 'claude-sonnet')
        self.assertIn("reviewer's family (claude) must be known and differ from every writer's (claude)", r.stderr)
        self.ok(self.flow('review', 'C1', '--model', 'gemini-pro'))
        self.ok(self.verdict('C1', sha, PASS3))
        rv = self.rows()[-1]
        self.assertEqual((rv['event'], rv['verdict'], rv['author_family'], rv['reviewer_family'], rv['family_independent']),
                         ('REVIEW', 'APPROVED', 'claude', 'google', True))
        self.assertEqual(self.states('C1'), ['READY'])

    # B2

    def test_charter_and_rulings_printed_by_next(self):
        self.plan('C1')
        r = self.ok(self.flow('next'))
        self.assertEqual(r.stderr.splitlines(), ['charter: none'])
        self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], ['C1'])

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
        texts = [f'ruling {n}: no new dependencies' for n in range(1, 6)] + ['C1 keeps the old flag ' + 'x' * 278]
        for text in texts[:-1]:
            self.ok(self.flow('rule', text))
        self.assertEqual(len(texts[-1]), 300)
        self.ok(self.flow('rule', f'  {texts[-1]}  ', '--change', 'C1'))
        row = self.rows()[-1]
        self.assertEqual({k: row.get(k) for k in ('event', 'flow', 'ticket', 'ruling')},
                         {'event': 'DECISION', 'flow': 'rule', 'ticket': 'C1', 'ruling': texts[-1]})
        self.assertEqual(self.states('C1'), ['PLANNED'])

        # next prints the charter's path and first 12 lines, then the last five rulings, then the changes.
        r = self.ok(self.flow('next'))
        err = r.stderr.splitlines()
        self.assertEqual(len(err), 1 + 12 + 5, err)
        self.same_path(err[0], f'charter: {stored}')
        self.assertEqual(err[1:13], lines[:12])
        for ln, (ticket, text) in zip(err[13:], [('-', t) for t in texts[1:5]] + [('C1', texts[-1])]):
            self.assertTrue(ln.startswith('rule ') and ln.endswith(f' {ticket}: {text}'), ln)
        self.assertEqual([ln.split()[0] for ln in r.stdout.splitlines()], ['C1'])
        r = self.ok(self.flow('next', 'C1'))
        self.assertEqual(r.stderr, '')

    # B3

    def test_land_promotes_ready_change(self):
        sha = self.ready('C1', SUB)
        stage = self.staging()
        r = self.ok(self.flow('land', 'C1', '--dry-run'))
        for needle in ('[gate] PASS', f'[promote:dry-run] PASS target=main {self.base[:12]} -> {sha[:12]}',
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
        self.assertEqual(self.staging(), stage)
        with open(os.path.join(self.sdir, 'gates', f'{sha}.json'), encoding='utf-8') as f:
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
        ticket = [t for t in self.queue()['tickets'] if t['id'] == 'C1'][0]
        self.assertEqual((ticket['status'], ticket['approved_sha']), ('PROMOTED', sha))

    def test_land_merges_diverged_changes_by_script(self):
        sha1 = self.ready('C1', SUB)
        sha2 = self.ready('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        head = self.commit({'README.md': 'demo\n'}, wt=self.repo, msg='docs: the target moves on')
        r = self.ok(self.flow('land', 'C1', 'C2', '--dry-run'))
        self.assertIn('[gate] PASS', r.stdout)
        cand = re.search(r'\[land\] C1,C2 dry-run PASS target=main candidate=([0-9a-f]{40})', r.stdout).group(1)
        self.assertEqual((self.head(), self.staging()), (head, ('IDLE', head, '')))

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
        self.assertEqual(self.staging(), ('IDLE', cand, ''))
        self.assertEqual([row['tickets'] for row in self.rows() if row['event'] == 'PROMOTE'], [{'C1': sha1, 'C2': sha2}])
        self.assertEqual(self.states('C1', 'C2'), ['PROMOTED', 'PROMOTED'])

    # B4

    def test_land_refuses_conflict_busy_staging_and_generated_paths(self):
        mul = {'app.py': tf.APP + '\n\ndef mul(a, b):\n    return a * b\n',
               'test_app.py': tf.TESTS + '\n    def test_mul(self):\n        self.assertEqual(app.mul(2, 3), 6)\n'}
        self.ready('C1', SUB)
        self.ready('C2', mul, slot='w2', tests=['def test_mul'])
        head = self.head()

        def refused(args, needle, touched=False):
            before, refs = self.snap(), self.refs()
            r = self.flow('land', *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertIn(needle, r.stderr, args)
            self.assertEqual((self.snap()[1], self.refs()), (before[1], refs), args)
            if not touched:
                self.assertEqual(self.snap(), before, args)

        # A busy staging slot: land touches nothing.
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'prepare', 'staging', '--base', 'main', '--ticket', 'WAVE', '--reserve'))
        refused(('C1',), 'refused: the staging slot staging is IN_PROGRESS (ticket WAVE); land needs it IDLE')
        refused(('C1', 'C2'), 'refused: the staging slot staging is IN_PROGRESS (ticket WAVE); land needs it IDLE')
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'set', 'slot:staging', 'status=IDLE'))

        # Conflicting changes: the merge stops, the staging slot is back at main's head and IDLE, nothing lands.
        refused(('C1', 'C2'), 'refused: merging C2 conflicts in: app.py, test_app.py; nothing was landed', touched=True)
        self.assertEqual((self.head(), self.staging()), (head, ('IDLE', head, '')))
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])

        # The target changed a generated path since C1's base: a script merge would need an integration writer.
        moved = self.commit({'manifest.gen.txt': 'regenerated\n'}, wt=self.repo, msg='chore: regenerate the manifest')
        self.park_staging()
        refused(('C1',), 'refused: an integration writer is needed: merging C1 meets generated path(s) manifest.gen.txt')
        self.assertEqual((self.head(), self.staging()), (moved, ('IDLE', moved, '')))
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])
        self.assertNotIn('land', [row.get('flow') for row in self.rows()])

    def test_land_passes_gate_and_promote_refusals_on(self):
        # The gate runs the tests with -v and this test fails only there: the fast check passes, the gate refuses.
        quiet = '\n    def test_quiet(self):\n        import sys\n        self.assertNotIn("-v", sys.argv)\n'
        self.ready('C1', {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + quiet})
        head = self.commit({'README.md': 'demo\n'}, wt=self.repo, msg='docs: the target moves on')
        self.park_staging()
        ledger, refs = self.snap()[1], self.refs()
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('refinery: gate FAILED for', r.stderr)
        self.assertIn('exit_code=1', r.stderr)
        self.assertEqual((self.snap()[1], self.refs(), self.head(), self.staging()), (ledger, refs, head, ('IDLE', head, '')))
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
        self.assertEqual((self.head('release'), self.staging(), self.states('C1', 'C2')), (release, ('IDLE', release, ''), ['READY'] * 2))
        gate = os.path.join(self.sdir, 'gates', f'{cand}.json')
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

    # F1 (R2)

    def test_land_refuses_a_merge_over_ignored_staging_files(self):
        # The review's trigger: local.cache is ignored on main and the staging slot holds a local copy; C1 tracks local.cache,
        # local.d/conf where the slot has an ignored file local.d and a file build where it has an ignored directory build;
        # C2 conflicts with C1 on app.py.
        mul = {'app.py': tf.APP + '\n\ndef mul(a, b):\n    return a * b\n',
               'test_app.py': tf.TESTS + '\n    def test_mul(self):\n        self.assertEqual(app.mul(2, 3), 6)\n'}
        self.commit({'.gitignore': 'local.cache\nlocal.d\nbuild/\n'}, wt=self.repo, msg='chore: ignore local files')
        self.plan('C1', scope=['app.py', 'test_app.py', 'local.cache', 'local.d/conf', 'build'])
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        w1 = self.wt('w1')
        os.makedirs(os.path.join(w1, 'local.d'))
        for name in ('local.cache', os.path.join('local.d', 'conf')):
            with open(os.path.join(w1, name), 'w', encoding='utf-8') as f:
                f.write('tracked by C1\n')
        tf.git(w1, 'add', '-f', 'local.cache', 'local.d/conf')
        sha1 = self.commit({**SUB, 'build': 'a file named build\n'}, wt=w1)
        self.ok(self.flow('submit', 'C1', '--sha', sha1))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha1, PASS3))
        self.ready('C2', mul, slot='w2', tests=['def test_mul'])
        self.park_staging()
        stg, head = self.wt('staging'), self.head()
        os.makedirs(os.path.join(stg, 'build'))
        local = {'local.cache': b'local bytes\n', 'local.d': b'a local file\n', os.path.join('build', 'out.bin'): b'\x00built\n'}
        for name, raw in local.items():
            with open(os.path.join(stg, name), 'wb') as f:
                f.write(raw)
        ledger, refs = self.snap()[1], self.refs()
        r = self.flow('land', 'C1', 'C2')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('refused: merging C1 would overwrite or remove untracked or ignored file(s) in the staging slot: '
                      'build/out.bin, local.cache, local.d; nothing was landed', r.stderr)
        for name, raw in local.items():
            with open(os.path.join(stg, name), 'rb') as f:
                self.assertEqual(f.read(), raw, name)
        self.assertEqual((self.snap()[1], self.refs(), self.head(), self.staging()), (ledger, refs, head, ('IDLE', head, '')))
        self.assertEqual(self.states('C1', 'C2'), ['READY', 'READY'])

    # F2 (R4)

    def test_land_keeps_its_lease_on_a_slot_it_cannot_restore(self):
        # git's index.lock in the staging worktree makes `git reset --hard` fail there, standing in for a merged file another
        # process holds open; the gate (the only run with -v) creates it.
        lock = os.path.join(tf.git(self.wt('staging'), 'rev-parse', '--absolute-git-dir'), 'index.lock')
        self.addCleanup(lambda: os.path.exists(lock) and os.remove(lock))
        hold = f'\n    def test_hold(self):\n        import sys\n        if "-v" in sys.argv:\n            open({lock!r}, "w").close()\n'
        self.ready('C1', {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + hold})
        head = self.commit({'README.md': 'demo\n'}, wt=self.repo, msg='docs: the target moves on')
        ledger = self.snap()[1]
        r = self.flow('land', 'C1', '--dry-run')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('[promote:dry-run] PASS', r.stdout)
        self.assertNotIn('[land]', r.stdout)
        self.assertIn(f'was not restored to {head[:12]}', r.stderr)
        self.assertIn('land keeps its lease', r.stderr)
        lease = self.queue()['slots']['staging']
        self.assertEqual((lease['status'], lease['ticket_id']), ('IN_PROGRESS', 'flow-land'))
        self.assertEqual((self.snap()[1], self.head()), (ledger, head))
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('refused: the staging slot staging is IN_PROGRESS (ticket flow-land); land needs it IDLE', r.stderr)

        # The repair the message names: reset the slot to the target's head, then release the lease.
        os.remove(lock)
        tf.git(self.wt('staging'), 'reset', '-q', '--hard', head)
        self.ok(tf.run_py(tf.CP_PY, self.sdir, 'set', 'slot:staging', 'status=IDLE'))
        self.assertIn('[land] C1 PROMOTED', self.ok(self.flow('land', 'C1')).stdout)

    # F3

    def test_land_restores_the_slot_after_a_failed_prepare(self):
        self.ready('C1', SUB)
        # A trusted post_prepare hook that edits a tracked file in the staging slot and fails while the flag file exists.
        flag = os.path.join(self.tmp, 'hook-fails')
        hook = ('import os\nimport sys\n'
                f'if os.path.basename(os.getcwd()) == "staging" and os.path.exists({flag!r}):\n'
                '    with open("app.py", "a") as f:\n        f.write("# left by the hook\\n")\n    sys.exit(1)\n')
        cfg_path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg.setdefault('hooks', {})['post_prepare'] = '.refinery/hooks/post_prepare.py'
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        os.makedirs(os.path.join(self.repo, '.refinery', 'hooks'), exist_ok=True)
        with open(os.path.join(self.repo, '.refinery', 'hooks', 'post_prepare.py'), 'w', encoding='utf-8', newline='\n') as f:
            f.write(hook)
        tf.git(self.repo, 'add', '.refinery/config.json', '.refinery/hooks/post_prepare.py')
        tf.git(self.repo, 'commit', '-m', 'chore: add a post_prepare hook')
        head = self.head()

        # An uncommitted file in the idle slot: prepare refuses before it changes the slot, and land restores nothing.
        self.park_staging()
        scratch = os.path.join(self.wt('staging'), 'scratch.txt')
        with open(scratch, 'w', encoding='utf-8') as f:
            f.write('keep\n')
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("slot 'staging' has 1 uncommitted entries", r.stderr)
        self.assertEqual(self.staging(), ('IDLE', head, '?? scratch.txt'))
        os.remove(scratch)

        # The hook fails after prepare checked out the target's head: land restores the slot to that head and leaves it IDLE.
        with open(flag, 'w', encoding='utf-8'):
            pass
        ledger, refs = self.snap()[1], self.refs()
        r = self.flow('land', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('post_prepare hook failed (exit 1)', r.stderr)
        self.assertEqual((self.snap()[1], self.refs(), self.head(), self.staging()), (ledger, refs, head, ('IDLE', head, '')))
        os.remove(flag)
        self.assertIn('[land] C1 PROMOTED', self.ok(self.flow('land', 'C1')).stdout)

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
            'total changes=3 model_runs=5 median_to_ready=25.5m approved_at_first_review=1'])
        self.assertEqual(files(), before)


if __name__ == '__main__':
    unittest.main()
