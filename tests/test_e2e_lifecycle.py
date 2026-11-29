#!/usr/bin/env python3
"""End-to-end real Git repository lifecycle smoke tests (Team mode + Private Degraded mode)."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
DISCOVER_PY = os.path.join(INIT_SCRIPTS, 'discover.py')
RENDER_PY = os.path.join(INIT_SCRIPTS, 'render.py')
CHECK_PY = os.path.join(REF_SCRIPTS, 'check.py')
SLOTS_PY = os.path.join(REF_SCRIPTS, 'slots.py')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
RM_PY = os.path.join(REF_SCRIPTS, 'run_metrics.py')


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

    def test_full_team_mode_lifecycle_single_and_wave(self):
        repo = self._seed_python_repo('team-e2e')

        # 1. Discover
        r_disc = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)
        disc = json.loads(r_disc.stdout)
        self.assertTrue(disc['git_ok'])
        self.assertEqual(disc['recommended_worktrees_dir'], '.refinery/worktrees')

        # 2. Render dry-run -> apply
        answers = {
            'repo_name': 'team-e2e',
            'mode': 'team',
            'default_branch': 'main',
            'integration_branch': 'dev',
            'worktrees_dir': disc['recommended_worktrees_dir'],
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -B -m unittest discover -s tests',
            'gate_cmd': 'python -B -W error -m unittest discover -s tests -v',
            'gate_success_regex': r'\bOK\b',
            'stacks': ['python'],
        }
        ans_path = os.path.join(self.tmp, 'team-answers.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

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
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=gemini-pro', 'goal=e2e-team').returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--strict').returncode, 0)

        # 4. Single-ticket fast-track promotion onto dev
        h0 = git(repo, 'rev-parse', 'refs/heads/dev')
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'E2E-1', f'base_sha={h0}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', h0, '--ticket', 'E2E-1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=E2E-1', 'task_id=tw-1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=E2E-1', 'task_id=tw-1', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'calc.py'), 'a', encoding='utf-8') as f:
            f.write('def sub(a, b):\n    return a - b\n')
        git(w1, 'add', 'calc.py')
        git(w1, 'commit', '-m', 'feat: add sub')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=E2E-1', 'task_id=tw-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Independent cross-family review
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=E2E-1', 'task_id=tr-1', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=E2E-1', 'task_id=tr-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=E2E-1', 'task_id=tr-1', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        # Gate + Promote to dev + Archive + Metrics
        r_g = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', h0, '--ticket', 'E2E-1')
        self.assertEqual(r_g.returncode, 0, r_g.stderr)
        r_p = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', h0, '--ticket', 'E2E-1')
        self.assertEqual(r_p.returncode, 0, r_p.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/dev'), sha1)

        r_arch = run_py(CP_PY, sdir, 'archive')
        self.assertEqual(r_arch.returncode, 0, r_arch.stderr)
        self.assertIn('E2E-1', r_arch.stdout)

        r_rm = run_py(RM_PY, sdir, '--since', 'last', '--append')
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
        self.assertIn('indep=1 degraded=0', r_rm.stdout)
        self.assertIn('appended RUN_METRICS', r_rm.stdout)

    def test_full_private_degraded_mode_lifecycle_sibling_worktrees(self):
        repo = self._seed_python_repo('priv-e2e')
        answers = {
            'repo_name': 'priv-e2e',
            'mode': 'private',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '../priv-e2e-refinery-worktrees',
            'worker_slots': ['w1'],
            'fast_cmd': 'python -B -m unittest discover -s tests',
            'gate_cmd': 'python -B -W error -m unittest discover -s tests -v',
            'gate_success_regex': r'\bOK\b',
            'stacks': ['python'],
        }
        ans_path = os.path.join(self.tmp, 'priv-answers.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        plan_hash = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', plan_hash).returncode, 0)
        # Zero tracked diff in private mode
        self.assertEqual(git(repo, 'status', '--porcelain'), '')

        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        sdir = os.path.join(repo, '.refinery', 'state')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RUN_START', 'harness=codex-cli', 'lead_model=gpt-pro', 'goal=e2e-priv').returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--strict').returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--probe-git-write').returncode, 0)

        h0 = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'P1', f'base_sha={h0}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', h0, '--ticket', 'P1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=P1', 'task_id=pw1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=P1', 'task_id=pw1', 'role=implementation', 'model=gpt-pro', 'slot=w1').returncode, 0)

        w1 = os.path.join(self.tmp, 'priv-e2e-refinery-worktrees', 'w1')
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--probe-git-write', '--dir', w1).returncode, 0)
        with open(os.path.join(w1, 'calc.py'), 'a', encoding='utf-8') as f:
            f.write('def neg(a):\n    return -a\n')
        git(w1, 'add', 'calc.py')
        git(w1, 'commit', '-m', 'feat: neg')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=P1', 'task_id=pw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Degraded single-family fresh-context review (family_independent=False)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=P1', 'task_id=pr1', 'role=review', 'model=gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=P1', 'task_id=pr1', 'status=APPROVED').returncode, 0)
        r_rev = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=P1', 'task_id=pr1', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
        self.assertIs(json.loads(r_rev.stdout)['family_independent'], False)

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', h0, '--ticket', 'P1').returncode, 0)
        r_p = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', h0, '--ticket', 'P1')
        self.assertEqual(r_p.returncode, 0, r_p.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), sha1)
        self.assertEqual(git(repo, 'status', '--porcelain'), '')

        self.assertEqual(run_py(CP_PY, sdir, 'archive').returncode, 0)
        r_rm = run_py(RM_PY, sdir, '--since', 'last', '--append')
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
        self.assertIn('indep=0 degraded=1', r_rm.stdout)


if __name__ == '__main__':
    unittest.main()
