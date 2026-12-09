#!/usr/bin/env python3
"""Tests for rounds whose model cannot run: another model takes a writer round over, a review without a verdict is
dispatched again, a reviewer of a writer's family reviews as a recorded fallback, and a second review that leaves
fewer ids open earns one more fix round."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_flow as tf  # noqa: E402

# The roster of the fixture: m51-m53 are one family (the writer's), m11 and m12 a second, m01 and m31 two more.
WRITER, REVIEWER = tf.WRITER, tf.REVIEWER
SAME_FAMILY, SECOND, SECOND_PEER, THIRD = 'm52', 'm11', 'm12', 'm31'
PASS3 = [('R1', 'pass', ''), ('R2', 'pass', ''), ('R3', 'pass', '')]
SUB = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST}
NEG = {'app.py': tf.APP_SUB, 'test_app.py': tf.TESTS + tf.SUB_TEST + tf.NEG_TEST}


class TestOutage(unittest.TestCase):
    # The fixture and helpers of test_flow.TestFlow, bound as functions so its tests are not collected again.
    setUp, ok, flow, json_file, contract_obj, plan, start, commit, submitted, verdict, snap, rows, queue, read, next_fields = (
        vars(tf.TestFlow)[n] for n in ('setUp', 'ok', 'flow', 'json_file', 'contract_obj', 'plan', 'start', 'commit',
                                       'submitted', 'verdict', 'snap', 'rows', 'queue', 'read', 'next_fields'))

    def refused(self, needle, *args):
        before = self.snap()
        r = self.flow(*args)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(needle, r.stderr, r.stdout + r.stderr)
        self.assertEqual(self.snap(), before, args)
        return r

    def fields(self, change='C1'):
        f = self.next_fields(change)
        return f['state'], f['builds'], f['reviews']

    # 1. A writer round changes hands.

    def test_another_model_takes_over_a_writer_round(self):
        self.plan()
        self.refused('refused: C1 is PLANNED; allowed: start', 'handover', 'C1', '--model', SECOND, '--reason', 'x')
        self.start()
        self.refused('refused: C1 is BUILDING; allowed: submit or handover', 'fix', 'C1', '--slot', 'w1', '--model', WRITER)
        first = self.rows()[-1]['task_id']
        part = self.commit({'app.py': tf.APP_SUB})
        self.refused(f'refused: {WRITER} is the recorded writer; retry it under the same record',
                     'handover', 'C1', '--model', WRITER, '--reason', 'capacity')
        self.refused('--model and --reason must be non-empty', 'handover', 'C1', '--model', SECOND, '--reason', ' ')

        r = self.ok(self.flow('handover', 'C1', '--model', SECOND, '--reason', 'the provider ended the task at capacity'))
        task, brief, slot = r.stdout.splitlines()
        self.assertEqual((task, os.path.realpath(slot)), ('C1-w1.2', self.w1))
        row = self.rows()[-1]
        self.assertEqual((row['event'], row['flow'], row['model'], row['replaces'], row['base_sha'], row['family']),
                         ('DISPATCH', 'handover', SECOND, first, self.base, 'brinel'))
        self.assertEqual(self.queue()['slots']['w1']['task_id'], task)
        check = tf.run_py(tf.CHECK_PY, '--repo', self.repo, '--strict')
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        text = self.read(brief)
        self.assertIn(f'You take this round over from {WRITER}, which ended without an answer. '
                      f'The slot holds 1 commit(s) of this round on top of the base commit; its HEAD is {part}.', text)
        self.assertIn('Do not rewrite or drop existing commits.', text)
        self.assertIn('confirm instead that HEAD is the commit named above and that the base commit is its ancestor.', text)
        self.assertIn(f'Base commit: {self.base}', text)
        self.assertEqual(self.fields(), ('BUILDING', '1', '0'))

        sha = self.commit({'test_app.py': tf.TESTS + tf.SUB_TEST})
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        # Both models wrote the change, so a reviewer of either family is refused.
        for model in (SAME_FAMILY, SECOND_PEER):
            self.refused("must be known and differ from every writer's (brinel, fernal)", 'review', 'C1', '--model', model)
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, PASS3))
        r = self.ok(self.flow('land', 'C1'))
        self.assertIn('family_independent=True', r.stdout)
        promote = [x for x in self.rows() if x['event'] == 'PROMOTE'][-1]
        self.assertEqual((promote['tickets'], promote['family_independent']), ({'C1': sha}, True))
        report = self.ok(self.flow('report')).stdout
        self.assertIn(f'  handover {first} ({WRITER}) -> {task} ({SECOND}): the provider ended the task at capacity', report)
        self.assertIn('model_runs=3 ', report)
        # A promoted change still takes the ruling that links it as a repair, and no other ruling.
        self.refused('refused: C1 is PROMOTED; allowed: next', 'rule', 'a late note', '--change', 'C1')
        self.ok(self.flow('rule', 'repairs C0: what it repairs', '--change', 'C1'))

    def test_a_fix_round_changes_hands_with_its_fix_lines(self):
        sha = self.submitted()
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.ok(self.verdict('C1', sha, [('R1', 'pass', ''), ('R2', 'fail', 'no negative case'), ('R3', 'pass', '')]))
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        r = self.ok(self.flow('handover', 'C1', '--model', SAME_FAMILY, '--reason', 'no answer'))
        task, brief, _ = r.stdout.splitlines()
        self.assertEqual(task, 'C1-w2.2')
        text = self.read(brief)
        self.assertIn('- R2: The new test covers a negative result. | evidence: no negative case', text)
        self.assertIn(f"Start's base commit (for comparisons): {self.base}", text)
        self.assertNotIn('Add criteria', text)
        fixed = self.commit(NEG)
        self.ok(self.flow('submit', 'C1', '--sha', fixed))
        self.assertEqual(self.fields(), ('SUBMITTED', '2', '1'))

    def test_the_lead_own_round_has_no_handover(self):
        self.plan()
        self.ok(self.flow('start', 'C1', '--slot', 'w1', '--base', 'main', '--self'))
        self.refused('refused: the Lead builds C1 itself (--self)', 'handover', 'C1', '--model', SECOND, '--reason', 'x')
        self.refused('refused: C1 is BUILDING; allowed: submit\n', 'fix', 'C1', '--slot', 'w1', '--self')

    # 2. A review that ended without a verdict.

    def test_a_review_without_a_verdict_goes_to_another_reviewer(self):
        sha = self.submitted()
        self.refused('refused: C1 is SUBMITTED; allowed: review', 'review', 'C1', '--model', THIRD, '--replace')
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        self.refused('refused: C1 is REVIEWING; allowed: verdict or review --replace', 'review', 'C1', '--model', THIRD)
        self.refused("must be known and differ from every writer's (fernal)",
                     'review', 'C1', '--model', SAME_FAMILY, '--replace')
        self.refused(f'refused: {REVIEWER} holds the recorded review; retry it under the same record',
                     'review', 'C1', '--model', REVIEWER, '--replace')
        r = self.ok(self.flow('review', 'C1', '--model', THIRD, '--replace'))
        task, _, verdict_path = r.stdout.splitlines()
        self.assertEqual(task, 'C1-r1.2')
        env = dict(os.environ, TMPDIR=self.tmp, TEMP=self.tmp, TMP=self.tmp)
        self.assertNotIn('not yet recorded', self.ok(self.flow('next', '--direction', 'C1', env=env)).stdout)
        with open(verdict_path, 'w', encoding='utf-8') as f:
            f.write('{}')
        self.assertIn(f'  verdict file not yet recorded: {verdict_path}',
                      self.ok(self.flow('next', '--direction', 'C1', env=env)).stdout)
        row = self.rows()[-1]
        self.assertEqual((row['model'], row['replaces'], row['asked'], row['review_sha']),
                         (THIRD, 'C1-r1', ['R1', 'R2', 'R3'], sha))
        # Still the first review: the replaced record counts no round.
        self.assertEqual(self.fields(), ('REVIEWING', '1', '1'))
        self.assertEqual(self.next_fields('C1')['waits'], task)
        r = self.ok(self.verdict('C1', sha, [('R1', 'pass', ''), ('R2', 'fail', 'no negative case'), ('R3', 'pass', '')]))
        self.assertIn('C1 REWORK -> REWORK', r.stdout)
        self.assertEqual(self.rows()[-1]['task_id'], task)

        # The second review is replaced too and still asks only what the first left open.
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        fixed = self.commit(NEG)
        self.ok(self.flow('submit', 'C1', '--sha', fixed))
        self.ok(self.flow('review', 'C1', '--model', THIRD))
        r = self.ok(self.flow('review', 'C1', '--model', REVIEWER, '--replace'))
        task, brief = r.stdout.splitlines()[:2]
        self.assertEqual((task, self.rows()[-1]['asked']), ('C1-r2.2', ['R2']))
        self.assertIn(f'The previous review read {sha} and failed it.', self.read(brief))
        self.ok(self.verdict('C1', fixed, [('R2', 'pass', '')]))
        self.assertEqual(self.fields(), ('READY', '2', '2'))
        report = self.ok(self.flow('report')).stdout
        self.assertIn(f'  review replaced C1-r1 ({REVIEWER}) -> C1-r1.2 ({THIRD})', report)
        self.assertIn('model_runs=6 ', report)

    # 3. No reviewer of another family can run.

    def test_a_same_family_reviewer_reviews_as_a_recorded_fallback(self):
        sha = self.submitted()
        r = self.refused("must be known and differ from every writer's (fernal). If no reviewer of another family can run, "
                         'pass --fallback "<reason>"', 'review', 'C1', '--model', SAME_FAMILY)
        self.refused('refused: --fallback needs the reason', 'review', 'C1', '--model', SAME_FAMILY, '--fallback', ' ')
        self.refused(f'refused: {REVIEWER} (azurel) is independent of every writer; dispatch it without --fallback',
                     'review', 'C1', '--model', REVIEWER, '--fallback', 'not needed')
        self.refused("refused: --fallback admits a reviewer of a writer's family, and this reviewer's family is unknown",
                     'review', 'C1', '--model', 'zz-unlisted', '--fallback', 'no other family')
        reason = 'the only other subscription is at its limit'
        self.ok(self.flow('review', 'C1', '--model', SAME_FAMILY, '--fallback', reason))
        row = self.rows()[-1]
        self.assertEqual((row['model'], row['family'], row['fallback']), (SAME_FAMILY, 'fernal', reason))
        r = self.ok(self.verdict('C1', sha, PASS3))
        self.assertIn('C1 APPROVED -> READY', r.stdout)
        review = self.rows()[-1]
        self.assertEqual((review['event'], review['family_independent'], review['reviewer_family']), ('REVIEW', False, 'fernal'))
        # A release between the approval and the landing does not hide the fallback from the next release.
        self.assertNotIn('fallback', self.ok(self.flow('release')).stdout)
        r = self.ok(self.flow('land', 'C1'))
        self.assertIn('family_independent=False', r.stdout)
        self.assertEqual(r.stdout.splitlines()[-1], f'[land] C1 PROMOTED target=main candidate={sha} fallback_review=C1')
        self.assertFalse([x for x in self.rows() if x['event'] == 'PROMOTE'][-1]['family_independent'])
        self.assertEqual(self.fields()[0], 'PROMOTED')
        report = self.ok(self.flow('report')).stdout
        self.assertIn(f'  fallback review C1-r1 ({SAME_FAMILY}, not family-independent): {reason}', report)
        self.assertIn('promoted_on_fallback_review=1 (C1)', report)
        r = self.ok(self.flow('release', '--dry-run'))
        self.assertIn('[release] promoted on a fallback review (not family-independent): C1', r.stdout)

    def test_an_approval_of_a_writer_family_needs_the_declared_fallback(self):
        sys.path.insert(0, tf.REF_SCRIPTS)
        import _review
        sha = self.submitted()
        self.ok(self.flow('review', 'C1', '--model', SAME_FAMILY, '--fallback', 'no other family'))
        rows = self.rows()
        rcpt = {'event': 'RECEIPT', 'ticket': 'C1', 'task_id': 'C1-r1', 'status': 'APPROVED', 'review_sha': sha}
        review = {'event': 'REVIEW', 'ticket': 'C1', 'task_id': 'C1-r1', 'candidate_sha': sha, 'verdict': 'APPROVED'}
        info, err = _review.resolve_review(rows + [rcpt], 'C1', sha, pending_review=review)
        self.assertIsNone(err)
        self.assertFalse(info['family_independent'])
        # The same rows without the declaration are refused as before.
        bare = [dict(r) for r in rows]
        del bare[-1]['fallback']
        info, err = _review.resolve_review(bare + [rcpt], 'C1', sha, pending_review=review)
        self.assertIn("requires family_independent=true for ticket 'C1'", err)
        # A declaration never makes a review independent.
        forged = dict(review, family_independent=True)
        info, err = _review.resolve_review(rows + [rcpt], 'C1', sha, pending_review=forged)
        self.assertIn('refused forged family_independent=true', err)

    def test_a_handover_across_families_then_reviews_on_fallback(self):
        # Two families can run: one wrote, the other finished, so no family is left to review.
        self.plan()
        self.start()
        self.commit({'app.py': tf.APP_SUB})
        self.ok(self.flow('handover', 'C1', '--model', SECOND, '--reason', 'capacity'))
        sha = self.commit({'test_app.py': tf.TESTS + tf.SUB_TEST})
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        # A writer's own model is refused while the roster lists another model of its family... here none is listed.
        self.ok(self.flow('review', 'C1', '--model', SECOND_PEER, '--fallback', 'only two families can run'))
        self.ok(self.verdict('C1', sha, PASS3))
        self.ok(self.flow('land', 'C1'))
        self.assertEqual(self.fields()[0], 'PROMOTED')

    # 4. A second review that leaves less open.

    def rework(self, sha, answers):
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        return self.ok(self.verdict('C1', sha, answers))

    def fix(self, files):
        self.ok(self.flow('fix', 'C1', '--slot', 'w1', '--model', WRITER))
        sha = self.commit(files)
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        return sha

    def test_fewer_open_ids_after_the_second_review_earn_one_more_round(self):
        sha = self.submitted()
        self.rework(sha, [('R1', 'fail', 'wrong sign'), ('R2', 'fail', 'no negative case'), ('R3', 'pass', '')])
        sha2 = self.fix(NEG)
        r = self.rework(sha2, [('R1', 'pass', ''), ('R2', 'fail', 'still no negative case')])
        self.assertEqual(r.stdout.splitlines(), [
            '[verdict] C1 REWORK -> REWORK failed=R2',
            'C1 has fewer ids open than after its first review: one more fix round, then a last review.'])
        self.assertEqual(self.fields(), ('REWORK', '2', '2'))
        # The verdict itself records the further round. A ledger written before this rule holds no such record, and its
        # second review still stops the change.
        sys.path.insert(0, tf.REF_SCRIPTS)
        import flow
        rows = self.rows()
        self.assertIs(rows[-1]['progress'], True)
        self.assertEqual(flow.derive(rows, 'C1')['state'], 'REWORK')
        old = rows[:-1] + [{k: v for k, v in rows[-1].items() if k != 'progress'}]
        s = flow.derive(old, 'C1')
        self.assertEqual((s['state'], s['stop_reason']), ('STOPPED', 'second review did not approve'))
        sha3 = self.fix(dict(NEG, **{'app.py': tf.APP_SUB + '\n'}))
        self.assertEqual(self.fields(), ('SUBMITTED', '3', '2'))
        self.ok(self.flow('review', 'C1', '--model', REVIEWER))
        row = self.rows()[-1]
        self.assertEqual((row['task_id'], row['asked']), ('C1-r3', ['R2']))
        r = self.ok(self.verdict('C1', sha3, [('R2', 'fail', 'still none')]))
        self.assertIn('C1 REWORK -> STOPPED failed=R2', r.stdout)
        self.assertIn('  stopped: third review did not approve', self.ok(self.flow('next', 'C1', '--all')).stdout
                      + self.ok(self.flow('report')).stdout)
        self.refused('refused: C1 is STOPPED; allowed: next', 'fix', 'C1', '--slot', 'w1', '--model', WRITER)

    def test_the_third_review_can_approve(self):
        sha = self.submitted()
        self.rework(sha, [('R1', 'fail', 'wrong sign'), ('R2', 'fail', 'no negative case'), ('R3', 'pass', '')])
        sha2 = self.fix(NEG)
        self.rework(sha2, [('R1', 'pass', ''), ('R2', 'fail', 'still no negative case')])
        sha3 = self.fix(dict(NEG, **{'app.py': tf.APP_SUB + '\n'}))
        r = self.rework(sha3, [('R2', 'pass', '')])
        self.assertIn('C1 APPROVED -> READY', r.stdout)
        self.ok(self.flow('land', 'C1'))
        self.assertEqual(self.fields(), ('PROMOTED', '3', '3'))

    def test_a_second_review_that_leaves_as_much_open_stops_the_change(self):
        sha = self.submitted()
        self.rework(sha, [('R1', 'pass', ''), ('R2', 'fail', 'no negative case'), ('R3', 'pass', '')])
        sha2 = self.fix(NEG)
        r = self.rework(sha2, [('R2', 'fail', 'still no negative case')])
        self.assertEqual(r.stdout.splitlines(), ['[verdict] C1 REWORK -> STOPPED failed=R2'])
        self.assertIn('  stopped: second review did not approve', self.ok(self.flow('report')).stdout)


if __name__ == '__main__':
    unittest.main()
