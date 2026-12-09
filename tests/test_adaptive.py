#!/usr/bin/env python3
"""Tests for the adaptive path: the trusted policy routes each change, light-lane changes land before review,
cover reviews them on the integration branch and release checks the branch before it leaves."""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_flow as tf  # noqa: E402

WRITER, REVIEWER = tf.WRITER, tf.REVIEWER
PASS3 = [('R1', 'pass', ''), ('R2', 'pass', ''), ('R3', 'pass', '')]
SUB = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST}
NEG = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + tf.NEG_TEST}
NOTES = {'notes.md': '# Notes\n'}


class TestAdaptive(unittest.TestCase):
    # The fixture and helpers of test_flow.TestFlow (a team repo whose integration branch is main, slots w1 and w2,
    # Lead m21, writer m51 and reviewer m01 of three families), bound as functions so its tests are not collected again.
    setUp, ok, flow, json_file, contract_obj, plan, commit, verdict, snap, rows, queue, next_fields = (
        vars(tf.TestFlow)[n] for n in ('setUp', 'ok', 'flow', 'json_file', 'contract_obj', 'plan', 'commit', 'verdict', 'snap',
                                       'rows', 'queue', 'next_fields'))

    # helpers

    def config(self, **keys):
        path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg.update(keys)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        tf.git(self.repo, 'commit', '-am', 'chore: trusted config for the test')

    def policy(self, **policy):
        self.config(policy=policy)

    def read(self, path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    def wt(self, slot):
        return os.path.realpath(os.path.join(self.repo, '.refinery', 'worktrees', slot))

    def head(self):
        return tf.git(self.repo, 'rev-parse', 'refs/heads/main')

    def tmp_env(self):
        return dict(os.environ, TMPDIR=self.tmp, TEMP=self.tmp, TMP=self.tmp)

    def cover(self, *args):
        return self.flow('cover', *args, env=self.tmp_env())

    def build(self, change, files, slot='w1', mode=('--model', WRITER), submit=(), **contract):
        """Plan, start, commit and submit a change; return (commit, submit result)."""
        self.plan(change, **contract)
        self.ok(self.flow('start', change, '--slot', slot, '--base', 'main', *mode))
        sha = self.commit(files, wt=self.wt(slot))
        return sha, self.ok(self.flow('submit', change, '--sha', sha, *submit))

    def refused(self, needle, *args, stream='stderr', code=None):
        before = self.snap()
        r = self.cover(*args[1:]) if args[0] == 'cover' else self.flow(*args)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        if code is not None:
            self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        self.assertIn(needle, getattr(r, stream), r.stdout + r.stderr)
        self.assertEqual(self.snap(), before, args)
        return r

    def state(self, change):
        return self.next_fields(change)['state']

    # 1. Without a policy nothing changes.

    def test_without_policy_every_change_stays_on_the_reviewed_path(self):
        sha, r = self.build('C1', SUB)
        self.assertNotIn('lane=', r.stdout)
        receipt = self.rows()[-1]
        self.assertIn('gate', receipt)
        self.assertNotIn('lane', receipt)
        self.assertNotIn('lane', self.next_fields('C1'))
        self.refused('refused: C1 is SUBMITTED; allowed: review', 'land', 'C1')
        self.refused('refused: no change is LANDED and waiting for review', 'cover', '--model', REVIEWER)
        self.assertEqual(self.head(), self.base)

    # 2. The light lane from submit to release.

    def test_light_change_lands_before_review_and_is_covered(self):
        self.policy(default_lane='light')
        sha, r = self.build('C1', SUB)
        self.assertIn(f'[submit] C1 SUBMITTED {sha} log=', r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith('lane=light'), r.stdout)
        receipt = self.rows()[-1]
        self.assertEqual((receipt['lane'], receipt['lane_reason']), ('light', 'policy'))
        self.assertNotIn('gate', receipt)
        self.assertFalse(os.path.isdir(os.path.join(self.sdir, 'gates')) and os.listdir(os.path.join(self.sdir, 'gates')))
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next'], fields['lane']), ('SUBMITTED', 'land', 'light'))
        self.refused('refused: C1 is SUBMITTED; allowed: land or review', 'fix', 'C1', '--slot', 'w1', '--model', WRITER)

        r = self.ok(self.flow('land', 'C1'))
        self.assertEqual(r.stdout.splitlines()[-1], f'[land] C1 LANDED target=main candidate={sha} unreviewed=C1')
        self.assertEqual(self.head(), sha)
        promote = [x for x in self.rows() if x['event'] == 'PROMOTE'][-1]
        self.assertEqual((promote['tickets'], promote['unreviewed'], promote['family_independent']), ({'C1': sha}, ['C1'], False))
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next']), ('LANDED', 'cover'))
        self.assertIn('unreviewed or flagged on the integration branch: 1 (C1)', self.ok(self.flow('next')).stdout)

        # The branch may not leave while a change on it is unreviewed, and a stop no longer applies to it.
        r = self.refused(f'FAIL review: C1@{sha[:12]} is LANDED', 'release', stream='stdout', code=1)
        self.assertIn('REFUSED', r.stdout)
        self.refused('refused: C1 is LANDED; allowed: cover or review', 'stop', 'C1', '--reason', 'too late')
        self.plan('C9')
        self.refused('skipped C9: is PLANNED, not LANDED', 'cover', '--model', REVIEWER, 'C9')

        r = self.ok(self.cover('--model', REVIEWER))
        batch, batch_brief, line = r.stdout.splitlines()
        self.assertEqual(batch, 'cover-batch-1')
        change, task, brief, verdict_path = line.split(' ', 3)
        self.assertEqual((change, task), ('C1', 'C1-r1'))
        self.assertIn(f'- C1: {brief} | verdict file: {verdict_path}', self.read(batch_brief))
        self.assertIn('This change is already on the integration branch: it landed before review.', self.read(brief))
        self.assertEqual(self.state('C1'), 'CHECKING')

        r = self.ok(self.verdict('C1', sha, PASS3))
        self.assertIn('[verdict] C1 APPROVED -> PROMOTED', r.stdout)
        self.assertEqual(self.state('C1'), 'PROMOTED')
        self.assertNotIn('unreviewed', self.ok(self.flow('next', '--all')).stdout)

        r = self.ok(self.flow('release', '--dry-run'))
        self.assertIn(f'[release] main {sha} dry-run PASS', r.stdout)
        self.assertFalse(any(x.get('flow') == 'release' for x in self.rows()))
        r = self.ok(self.flow('release'))
        self.assertIn(f'[release] main {sha} PASS', r.stdout)
        self.assertEqual(self.rows()[-1]['released_sha'], sha)
        report = self.ok(self.flow('report')).stdout
        self.assertIn('lane=light to_landed=', report)
        self.assertIn('model_runs=2 ', report)
        self.assertIn('approved_at_first_review=1', report)
        self.assertIn('lane light: changes=1 median_to_integration=', report)
        self.assertIn('unreviewed or flagged on the integration branch: 0', report)

    # 3. What sends a change to the strict lane.

    def test_strict_paths_send_a_change_to_review_first(self):
        self.policy(strict_paths=['app.py'])
        sha, r = self.build('C1', SUB)
        self.assertTrue(r.stdout.rstrip().endswith('lane=strict'), r.stdout)
        receipt = self.rows()[-1]
        self.assertEqual((receipt['lane'], receipt['lane_reason']), ('strict', 'app.py matches app.py'))
        self.assertIn('gate', receipt)
        self.refused('refused: C1 is SUBMITTED on the strict lane (app.py matches app.py); allowed: review', 'land', 'C1')
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, PASS3))
        r = self.ok(self.flow('land', 'C1'))
        self.assertEqual(r.stdout.splitlines()[-1], f'[land] C1 PROMOTED target=main candidate={sha}')
        self.assertNotIn('unreviewed', [x for x in self.rows() if x['event'] == 'PROMOTE'][-1])

    def test_the_lead_can_raise_a_change_and_never_lower_it(self):
        self.policy()
        sha, r = self.build('C1', SUB, submit=('--strict',))
        self.assertTrue(r.stdout.rstrip().endswith('lane=strict'), r.stdout)
        self.assertEqual(self.rows()[-1]['lane_reason'], 'raised by the Lead')
        self.refused('refused: C1 is SUBMITTED on the strict lane (raised by the Lead); allowed: review', 'land', 'C1')
        # A raised change stays raised in its fix round.
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'fail', 'app.py:5 is wrong'), ('R2', 'pass', ''), ('R3', 'pass', '')]))
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        fixed = self.commit(NEG)
        r = self.ok(self.flow('submit', 'C1', '--sha', fixed))
        self.assertTrue(r.stdout.rstrip().endswith('lane=strict'), r.stdout)

    def test_a_change_reviewed_before_landing_keeps_its_fix_round(self):
        self.policy()
        sha, _ = self.build('C1', SUB)
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'pass', ''), ('R2', 'fail', 'no negative result'), ('R3', 'pass', '')]))
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        fixed = self.commit(NEG)
        r = self.ok(self.flow('submit', 'C1', '--sha', fixed))
        self.assertTrue(r.stdout.rstrip().endswith('lane=light'), r.stdout)
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next']), ('SUBMITTED', 'review'))
        self.refused('refused: C1 is SUBMITTED; allowed: review', 'land', 'C1')
        self.ok(self.flow('review', 'C1', '--model', 'm02'))
        self.ok(self.verdict('C1', fixed, [('R2', 'fail', 'still no negative result')]))
        self.assertEqual(self.state('C1'), 'STOPPED')

    def test_a_fix_that_shrinks_the_diff_keeps_the_strict_lane(self):
        self.policy(light_max_lines=2)
        self.plan(scope=['**'], tests=[])
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        sha = self.commit({'notes.md': 'one\ntwo\nthree\n'})
        r = self.ok(self.flow('submit', 'C1', '--sha', sha))
        self.assertTrue(r.stdout.rstrip().endswith('lane=strict'), r.stdout)
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'fail', 'too long'), ('R2', 'pass', ''), ('R3', 'pass', '')]))
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        fixed = self.commit({'notes.md': 'one\n'})
        r = self.ok(self.flow('submit', 'C1', '--sha', fixed))
        self.assertTrue(r.stdout.rstrip().endswith('lane=strict'), r.stdout)
        receipt = self.rows()[-1]
        self.assertEqual((receipt['lane'], receipt['lane_reason']), ('strict', 'an earlier round of this change was strict'))
        self.assertIn('gate', receipt)

    def test_routing_rules_and_policy_validation(self):
        sys.path.insert(0, tf.REF_SCRIPTS)
        import _trust
        self.plan(scope=['**'], tests=[])
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        small = self.commit({'notes.md': 'one\n'})
        three = self.commit({'notes.md': 'one\ntwo\nthree\n'})
        os.makedirs(os.path.join(self.w1, '.refinery'), exist_ok=True)
        governed = self.commit({os.path.join('.refinery', 'profile.md'): 'changed\n'})
        base = self.base

        def lane(policy, sha, **cfg):
            return _trust.lane_of(self.repo, dict(cfg, **({} if policy is None else {'policy': policy})), base, sha)
        self.assertEqual(lane(None, small), ('strict', 'the trusted config has no policy'))
        self.assertEqual(lane({}, small), ('light', 'policy'))
        self.assertEqual(lane({'default_lane': 'strict'}, small), ('strict', 'policy default_lane is strict'))
        self.assertEqual(lane({'strict_paths': ['*.md']}, small), ('strict', 'notes.md matches *.md'))
        self.assertEqual(lane({}, small, gate_definition_globs=['notes.*']), ('strict', 'notes.md matches notes.*'))
        self.assertEqual(lane({'light_max_lines': 1}, small), ('light', 'policy'))
        self.assertEqual(lane({'light_max_lines': 1}, governed)[0], 'strict')
        self.assertEqual(lane({}, governed), ('strict', '.refinery/profile.md is under .refinery/'))
        self.assertEqual(_trust.lane_of(self.repo, {'policy': {}}, base, small, forced=True), ('strict', 'raised by the Lead'))
        self.assertEqual(lane({'light_max_lines': 3}, three), ('light', 'policy'))
        self.assertEqual(lane({'light_max_lines': 2}, three), ('strict', '3 changed lines exceed light_max_lines 2'))
        # A change within light_paths ignores the line cap. Strict paths and paths outside light_paths still count.
        self.assertEqual(lane({'light_max_lines': 2, 'light_paths': ['*.md']}, three), ('light', 'policy'))
        self.assertEqual(lane({'light_max_lines': 2, 'light_paths': ['docs/**']}, three)[0], 'strict')
        self.assertEqual(lane({'light_max_lines': 2, 'light_paths': ['**']}, governed),
                         ('strict', '.refinery/profile.md is under .refinery/'))
        self.assertEqual(lane({'light_max_lines': 2, 'light_paths': ['*.md'], 'strict_paths': ['notes.md']}, three),
                         ('strict', 'notes.md matches notes.md'))

        for bad in ([], {'strict_path': []}, {'default_lane': 'fast'}, {'strict_paths': 'app.py'}, {'strict_paths': ['']},
                    {'light_paths': 'docs'}, {'light_paths': [' ']}, {'light_max_lines': 0}, {'light_max_lines': True}, {'max_unreviewed': 0}, {'targets_minutes': {'slow': 5}},
                    {'targets_minutes': {'light': 0}}):
            with self.assertRaises(SystemExit, msg=bad):
                with open(os.devnull, 'w') as null, mock.patch.object(sys, 'stderr', null):
                    _trust.policy_of({'policy': bad})
        self.assertEqual(_trust.policy_of({'policy': {}})['max_unreviewed'], 8)
        self.assertIsNone(_trust.policy_of({'policy': None}))

    def test_light_lane_needs_a_fast_check(self):
        path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(path, encoding='utf-8') as f:
            checks = json.load(f)['checks']
        checks['fast_cmd'] = None
        self.config(policy={}, checks=checks)
        self.plan()
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        sha = self.commit(SUB)
        r = self.refused('FAIL fast_cmd: the trusted config has no checks.fast_cmd; the light lane needs checks.fast_cmd '
                         '(or submit --strict)', 'submit', 'C1', '--sha', sha, stream='stdout', code=1)
        self.assertEqual(self.state('C1'), 'BUILDING')
        r = self.ok(self.flow('submit', 'C1', '--sha', sha, '--strict'))
        self.assertIn('gate=', r.stdout)

    # 4. Where a change may land before review, and how many.

    def test_unreviewed_changes_are_capped_and_stay_off_other_targets(self):
        self.policy(max_unreviewed=1)
        tf.git(self.repo, 'branch', 'release-line', 'main')
        first, _ = self.build('C1', SUB)
        self.refused("refused: C1 not reviewed; a change lands before its review only on the unprotected integration branch 'main'",
                     'land', 'C1', '--target', 'release-line')
        self.ok(self.flow('land', 'C1'))
        second, _ = self.build('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        self.refused('refused: 1 unreviewed change(s) are on main (C1) and policy.max_unreviewed is 1; run flow.py cover '
                     'and record the verdicts first', 'land', 'C2')
        self.ok(self.cover('--model', REVIEWER, 'C1'))
        self.ok(self.verdict('C1', first, PASS3))
        r = self.ok(self.flow('land', 'C2'))
        self.assertIn('[land] C2 LANDED target=main', r.stdout)
        self.assertEqual(self.head(), second)

    def test_a_protected_integration_branch_takes_reviewed_changes_only(self):
        self.config(policy={}, protected_branches=['main'])
        sha, r = self.build('C1', SUB)
        self.assertTrue(r.stdout.rstrip().endswith('lane=light'), r.stdout)
        self.refused("refused: C1 not reviewed; a change lands before its review only on the unprotected integration branch 'main'",
                     'land', 'C1')
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, PASS3))
        self.assertEqual(self.state('C1'), 'READY')
        self.refused('is protected; record USER_DECISION decision=APPROVE action=promote-protected', 'land', 'C1')

    def test_a_reviewed_and_an_unreviewed_change_land_together_through_the_gate(self):
        self.policy()
        strict, _ = self.build('C1', SUB, submit=('--strict',))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', strict, PASS3))
        light, _ = self.build('C2', NOTES, slot='w2', scope=['notes.md'], tests=[])
        r = self.ok(self.flow('land', 'C1', 'C2'))
        self.assertIn('[land] C1,C2 PROMOTED target=main', r.stdout)
        self.assertTrue(r.stdout.rstrip().endswith('unreviewed=C2'), r.stdout)
        promote = [x for x in self.rows() if x['event'] == 'PROMOTE'][-1]
        self.assertEqual((promote['unreviewed'], promote['family_independent']), (['C2'], False))
        self.assertEqual((self.state('C1'), self.state('C2')), ('PROMOTED', 'LANDED'))
        # The merged tree passed the gate at land, so release only waits for the review of C2.
        self.refused(f'FAIL review: C2@{light[:12]} is LANDED', 'release', stream='stdout', code=1)

    # 5. A change the review rejects after landing.

    def test_a_repair_is_linked_after_it_was_promoted(self):
        self.policy()
        sha, _ = self.build('C1', SUB)
        self.ok(self.flow('land', 'C1'))
        self.ok(self.cover('--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'pass', ''), ('R2', 'fail', 'test_app.py: no negative result'), ('R3', 'pass', '')]))
        # The repair takes the reviewed path and is promoted before anyone links it.
        self.plan('C2', goal='Cover a negative result.', tests=['def test_sub_negative'])
        self.ok(self.flow('start', 'C2', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        repair = self.commit(NEG)
        self.ok(self.flow('submit', 'C2', '--sha', repair, '--strict'))
        self.ok(self.flow('review', 'C2', '--model', REVIEWER))
        self.ok(self.verdict('C2', repair, PASS3))
        self.ok(self.flow('land', 'C2'))
        self.assertEqual(self.state('C2'), 'PROMOTED')
        self.refused(f'FAIL review: C1@{sha[:12]} is FLAGGED', 'release', stream='stdout', code=1)
        self.ok(self.flow('rule', 'repairs C1: R2 the test of a negative result', '--change', 'C2'))
        self.assertIn(f'[release] main {repair} PASS', self.ok(self.flow('release')).stdout)

    def test_a_flagged_change_holds_the_release_until_a_reviewed_change_repairs_it(self):
        self.policy()
        sha, _ = self.build('C1', SUB)
        self.ok(self.flow('land', 'C1'))
        self.ok(self.cover('--model', REVIEWER))
        r = self.ok(self.verdict('C1', sha, [('R1', 'pass', ''), ('R2', 'fail', 'test_app.py: no negative result'), ('R3', 'pass', '')]))
        self.assertIn('[verdict] C1 REWORK -> FLAGGED failed=R2', r.stdout)
        self.assertIn('flow.py rule "repairs C1: <ids it repairs>" --change <repair id>', r.stdout)
        fields = self.next_fields('C1')
        self.assertEqual((fields['state'], fields['next']), ('FLAGGED', 'repair'))
        self.refused('refused: C1 is FLAGGED; allowed: plan a repair change (flow.py rule "repairs ...")', 'fix', 'C1', '--slot', 'w1', '--model', WRITER)
        self.refused(f'FAIL review: C1@{sha[:12]} is FLAGGED', 'release', stream='stdout', code=1)

        # The repair is a change of its own on top of the branch. The link alone repairs nothing.
        self.plan('C2', goal='Cover a negative result.', tests=['def test_sub_negative'])
        self.ok(self.flow('start', 'C2', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        repair = self.commit(NEG)
        self.ok(self.flow('submit', 'C2', '--sha', repair))
        self.ok(self.flow('land', 'C2'))
        self.ok(self.flow('rule', 'repairs C1: R2 the test of a negative result', '--change', 'C2'))
        self.assertEqual(self.next_fields('C1')['next'], 'repair')
        self.assertIn('  flagged: failed=R2 findings=-', self.ok(self.flow('report')).stdout)
        r = self.refused(f'FAIL review: C1@{sha[:12]} is FLAGGED', 'release', stream='stdout', code=1)
        self.assertIn(f'FAIL review: C2@{repair[:12]} is LANDED', r.stdout)

        self.ok(self.cover('--model', REVIEWER))
        self.ok(self.verdict('C2', repair, PASS3))
        self.assertEqual((self.state('C2'), self.next_fields('C1')['next']), ('PROMOTED', 'none'))
        self.assertNotIn('C1', self.ok(self.flow('next')).stdout)
        self.assertIn(f'[release] main {repair} PASS', self.ok(self.flow('release')).stdout)

    def test_release_needs_the_review_itself_and_a_recorded_history(self):
        self.policy()
        sha, _ = self.build('C1', SUB)
        self.ok(self.flow('land', 'C1'))
        # A repair of a change no review has rejected stands in for nothing.
        self.plan('C2', goal='Cover a negative result.', tests=['def test_sub_negative'])
        self.ok(self.flow('start', 'C2', '--slot', 'w1', '--base', 'main', '--model', WRITER))
        self.ok(self.flow('rule', 'repairs C1: everything', '--change', 'C2'))
        repair = self.commit(NEG)
        self.ok(self.flow('submit', 'C2', '--sha', repair))
        self.ok(self.flow('land', 'C2'))
        self.ok(self.cover('--model', REVIEWER, 'C2'))
        self.ok(self.verdict('C2', repair, PASS3))
        r = self.refused(f'FAIL review: C1@{sha[:12]} is LANDED', 'release', stream='stdout', code=1)
        self.assertNotIn('C2@', r.stdout)
        self.ok(self.cover('--model', REVIEWER, 'C1'))
        self.ok(self.verdict('C1', sha, PASS3))
        self.ok(self.flow('release', '--dry-run'))
        # A commit made on the branch outside land is not covered by any record.
        tf.git(self.repo, 'commit', '--allow-empty', '-m', 'chore: by hand')
        self.refused(f'FAIL history: 1 commit(s) after the last recorded promotion {repair[:12]} did not come through flow.py land',
                     'release', stream='stdout', code=1)

    # 6. The Lead writes a small change without ending its session.

    def test_self_build_leaves_the_run_free_under_a_policy(self):
        self.policy()
        self.plan('C1')
        self.plan('C2', scope=['notes.md'], tests=[])
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        self.ok(self.flow('start', 'C2', '--slot', 'w2', '--base', 'main', '--model', WRITER))
        sha = self.commit(SUB)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        self.ok(self.flow('land', 'C1'))
        # The Lead (m21) wrote C1, so a reviewer of its family cannot cover it.
        r = self.cover('--model', 'm22', 'C1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("skipped C1: refinery: refused: on a Full host the reviewer's family (cirrel) must be known", r.stderr)
        self.assertEqual(self.state('C1'), 'LANDED')
        self.ok(self.cover('--model', REVIEWER, 'C1'))
        self.ok(self.verdict('C1', sha, PASS3))
        self.assertEqual(self.state('C1'), 'PROMOTED')

    # 7. Release without the light lane is the gate on the branch head.

    def test_release_reuses_only_a_receipt_from_its_own_base(self):
        self.policy()
        sha, _ = self.build('C1', SUB)
        self.ok(self.flow('land', 'C1'))
        self.ok(self.cover('--model', REVIEWER))
        self.ok(self.verdict('C1', sha, PASS3))
        # A zero-diff run leaves a passing receipt for the head's tree. A gate that picks checks from the diff ran none of them.
        self.ok(tf.run_py(tf.SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha, '--base', sha, '--ticket', 'BASELINE'))
        gates = os.path.join(self.sdir, 'gates')
        (name,) = os.listdir(gates)

        def receipt_base():
            with open(os.path.join(gates, name), encoding='utf-8') as f:
                return json.load(f)['base_sha']
        self.assertEqual(receipt_base(), sha)
        before = self.head()
        r = self.ok(self.flow('release'))
        self.assertIn('[gate] PASS', r.stdout)
        policy_commit = tf.git(self.repo, 'rev-parse', f'{sha}^')
        self.assertEqual(receipt_base(), policy_commit)
        self.assertEqual(self.head(), before)
        self.assertNotIn('[gate]', self.ok(self.flow('release')).stdout)

    def test_release_gates_the_head_once(self):
        r = self.ok(self.flow('release'))
        self.assertIn('[gate] PASS', r.stdout)
        self.assertIn(f'[release] main {self.base} PASS', r.stdout)
        r = self.ok(self.flow('release'))
        self.assertNotIn('[gate]', r.stdout)
        self.assertEqual([x['released_sha'] for x in self.rows() if x.get('flow') == 'release'], [self.base, self.base])

    # 8. Preflight and setup read the policy as the flow does.

    def test_preflight_and_setup_check_the_policy(self):
        def strict_check():
            return tf.run_py(tf.CHECK_PY, '--repo', self.repo, '--strict')
        self.policy(strict_path=['app.py'])
        r = strict_check()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn('config.json policy has unknown key(s): strict_path', r.stdout + r.stderr)
        path = os.path.join(self.repo, '.refinery', 'config.json')
        with open(path, encoding='utf-8') as f:
            checks = json.load(f)['checks']
        self.config(policy={}, checks=dict(checks, fast_cmd=None))
        r = strict_check()
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn('checks.fast_cmd when the policy allows the light lane', r.stdout + r.stderr)
        self.config(policy={'default_lane': 'strict'})
        self.ok(strict_check())
        self.config(policy={}, checks=checks)
        self.ok(strict_check())

    def test_setup_writes_and_keeps_the_policy(self):
        def render(answers, *options):
            answers_path = self.json_file(answers)
            args = (tf.RENDER_PY, '--repo', self.repo, '--answers', answers_path, '--update')
            plan = tf.run_py(*args, '--dry-run')
            if plan.returncode:
                return plan
            plan_hash = plan.stdout.splitlines()[0].removeprefix('PLAN_HASH=')
            return self.ok(tf.run_py(*args, '--apply', '--plan-hash', plan_hash))

        def config():
            with open(os.path.join(self.repo, '.refinery', 'config.json'), encoding='utf-8') as f:
                return json.load(f)
        self.assertNotIn('policy', config())
        policy = {'strict_paths': ['src/core/**'], 'max_unreviewed': 4}
        render({'policy': policy})
        self.assertEqual(config()['policy'], policy)
        render({})
        self.assertEqual(config()['policy'], policy)
        render({'policy': None})
        self.assertNotIn('policy', config())
        render({'policy': policy})
        r = render({'policy': {'lanes': 2}})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('policy must be an object with keys from: default_lane', r.stderr)
        r = render({'policy': {}, 'fast_cmd': ''})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('answers must provide non-empty fast_cmd when the policy allows the light lane', r.stderr)


if __name__ == '__main__':
    unittest.main()
