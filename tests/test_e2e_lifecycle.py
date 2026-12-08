#!/usr/bin/env python3
"""End-to-end real Git repository lifecycle test: from a fresh repository to a promoted commit with flow.py verbs."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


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

from _roster_fixture import use_roster

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
DISCOVER_PY = os.path.join(INIT_SCRIPTS, 'discover.py')
RENDER_PY = os.path.join(INIT_SCRIPTS, 'render.py')
CHECK_PY = os.path.join(REF_SCRIPTS, 'check.py')
SLOTS_PY = os.path.join(REF_SCRIPTS, 'slots.py')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
FLOW_PY = os.path.join(REF_SCRIPTS, 'flow.py')


def run_py(script, *args):
    return subprocess.run(
        [sys.executable, '-B', '-W', 'error', script, *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
    )


def git(cwd, *args):
    p = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, encoding='utf-8')
    if p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {p.stderr or p.stdout}")
    return p.stdout.strip()


class TestEndToEndGitLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-e2e-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))
        use_roster(self, self.tmp)

    def _seed_python_repo(self, name):
        repo = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(repo, 'tests'))
        git(repo, 'init', '-b', 'main')
        git(repo, 'config', 'user.email', 'e2e@example.com')
        git(repo, 'config', 'user.name', 'E2E Runner')
        with open(os.path.join(repo, 'calc.py'), 'w', encoding='utf-8') as f:
            f.write('def mul(a, b):\n    return a * b\n')
        with open(os.path.join(repo, 'tests', 'test_calc.py'), 'w', encoding='utf-8') as f:
            f.write('import unittest\nimport calc\nclass C(unittest.TestCase):\n    def test_mul(self):\n        self.assertEqual(calc.mul(3, 4), 12)\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-m', 'initial commit')
        return repo

    def _write_json(self, name, obj):
        path = os.path.join(self.tmp, name)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(obj, f)
        return path

    def test_e2e_flow_lifecycle(self):
        repo = self._seed_python_repo('team e2e \u00e9')

        # 1. Discover
        r_disc = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)
        disc = json.loads(r_disc.stdout)
        self.assertTrue(disc['git_ok'])
        self.assertEqual(disc['recommended_worktrees_dir'], '.refinery/worktrees')

        # 2. Render dry-run -> apply
        ans_path = self._write_json('team-answers.json', {
            'repo_name': 'team-e2e',
            'mode': 'team',
            'default_branch': 'main',
            'integration_branch': 'dev',
            'worktrees_dir': disc['recommended_worktrees_dir'],
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -B -m unittest discover -s tests',
            'gate_cmd': 'python -B -W error -m unittest discover -s tests -v',
            'gate_success_regex': r'\bOK\b',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
            'stacks': ['python'],
        })
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        plan_hash = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', plan_hash)
        self.assertEqual(r_app.returncode, 0, r_app.stderr)

        git(repo, 'add', '.refinery')
        git(repo, 'commit', '-m', 'chore: add .refinery workflow kit')

        # 3. Bootstrap check -> slots init -> RUN_START -> strict check
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        sdir = os.path.join(repo, '.refinery', 'state')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m21', 'goal=e2e-team').returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--strict').returncode, 0)

        def flow(*args):
            r = run_py(FLOW_PY, '--repo', repo, *args)
            self.assertEqual(r.returncode, 0, f'flow.py {args[0]}: {r.stdout}{r.stderr}')
            return r.stdout

        # 4. Plan the change, then build it in slot w1 from the integration branch
        h0 = git(repo, 'rev-parse', 'refs/heads/dev')
        flow('plan', self._write_json('E2E-1.json', {
            'change': 'E2E-1',
            'goal': 'Add a subtraction helper.',
            'scope': ['calc.py', 'tests/test_calc.py'],
            'criteria': [
                {'id': 'K1', 'by': 'check', 'text': 'The fast check passes.'},
                {'id': 'R1', 'by': 'review', 'text': 'sub(a, b) returns a - b and a test covers it.'},
            ],
            'tests': ['def test_sub'],
        }))
        task, brief, spath = flow('start', 'E2E-1', '--slot', 'w1', '--base', 'dev', '--model', 'm21').splitlines()
        self.assertEqual(task, 'E2E-1-w1')
        self.assertTrue(os.path.isfile(brief))
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        self.assertEqual(os.path.normcase(os.path.realpath(spath)), os.path.normcase(os.path.realpath(w1)))

        with open(os.path.join(w1, 'calc.py'), 'a', encoding='utf-8') as f:
            f.write('def sub(a, b):\n    return a - b\n')
        with open(os.path.join(w1, 'tests', 'test_calc.py'), 'a', encoding='utf-8') as f:
            f.write('    def test_sub(self):\n        self.assertEqual(calc.sub(3, 4), -1)\n')
        git(w1, 'add', 'calc.py', 'tests/test_calc.py')
        git(w1, 'commit', '-m', 'feat: add sub')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertIn(f'E2E-1 SUBMITTED {sha1}', flow('submit', 'E2E-1', '--sha', sha1))

        # 5. Independent cross-family review and its verdict
        review_temp = Path(self.tmp, 'review temp \u00e9')
        review_temp.mkdir()
        with mock.patch.dict(os.environ, dict.fromkeys(('TMPDIR', 'TEMP', 'TMP'), str(review_temp))):
            r_task, r_brief, r_verdict = flow('review', 'E2E-1', '--model', 'm01').splitlines()
        self.assertEqual(r_task, 'E2E-1-r1')
        self.assertTrue(os.path.isfile(r_brief))
        verdict_path = Path(r_verdict)
        self.assertTrue(verdict_path.is_absolute())
        self.assertTrue(verdict_path.parent.is_dir())
        self.assertTrue(verdict_path.is_relative_to(review_temp))
        self.assertFalse(verdict_path.is_relative_to(repo))
        self.assertEqual(git(repo, '--no-optional-locks', 'status', '--porcelain'), '')
        v_path = self._write_json('verdict.json', {
            'review_sha': sha1,
            'answers': [{'id': 'R1', 'answer': 'pass', 'evidence': 'calc.py:4 and tests/test_calc.py:6'}],
            'notes': [],
        })
        verdict_path.write_bytes(Path(v_path).read_bytes())
        self.assertIn('E2E-1 APPROVED -> READY', flow('verdict', 'E2E-1', '--file', r_verdict, '--dry-run'))
        self.assertIn('E2E-1 APPROVED -> READY', flow('verdict', 'E2E-1', '--file', v_path))
        self.assertEqual(verdict_path.read_bytes(), Path(v_path).read_bytes())
        self.assertEqual(git(repo, '--no-optional-locks', 'status', '--porcelain'), '')

        # 6. Land: gate and promote onto dev
        self.assertIn('PROMOTED target=dev', flow('land', 'E2E-1'))
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/dev'), sha1)
        self.assertEqual(git(repo, 'rev-parse', f'{sha1}^'), h0)
        self.assertEqual(git(repo, 'status', '--porcelain'), '')

        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), encoding='utf-8') as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        review = [r for r in rows if r.get('event') == 'REVIEW'][-1]
        self.assertEqual((review['ticket'], review['candidate_sha'], review['verdict'], review['family_independent']),
                         ('E2E-1', sha1, 'APPROVED', True))
        promote = [r for r in rows if r.get('event') == 'PROMOTE'][-1]
        self.assertEqual((promote['candidate_sha'], promote['target_branch']), (sha1, 'dev'))

        # 7. The ledger carries the change's state and the run report
        self.assertTrue(flow('next', 'E2E-1').startswith('E2E-1 state=PROMOTED next=none '))
        report = flow('report').splitlines()
        self.assertTrue(report[0].startswith('E2E-1 '), report)
        self.assertIn('builds=1 reviews=1 fix_round=no state=PROMOTED', report[0])
        self.assertTrue(report[-1].startswith('total (whole ledger) changes=1 model_runs=2 '), report)
        self.assertTrue(report[-1].endswith(' approved_at_first_review=1'), report)


if __name__ == '__main__':
    unittest.main()
