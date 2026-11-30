#!/usr/bin/env python3
"""Unit tests for slots.py and check.py (prepare, isolated gate, CAS promote, waves, reconcile, lock)."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import unittest.mock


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
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
SLOTS_PY = os.path.join(REF_SCRIPTS, 'slots.py')
CHECK_PY = os.path.join(REF_SCRIPTS, 'check.py')
RENDER_PY = os.path.join(INIT_SCRIPTS, 'render.py')


def run_py(script, *args, cwd=None):
    return subprocess.run(
        [sys.executable, '-B', '-W', 'error', script, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding='utf-8',
    )


def git(cwd, *args):
    p = subprocess.run(['git', '-C', cwd, *args], capture_output=True, text=True, encoding='utf-8')
    if p.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {p.stderr or p.stdout}")
    return p.stdout.strip()


def make_team_repo(parent_dir, name='demo', integration_branch='main', gate_cmd=None, gate_regex=None, worktrees_dir='.refinery/worktrees', post_prepare=None):
    repo = os.path.join(parent_dir, name)
    os.makedirs(repo)
    git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.email', 'test@example.com')
    git(repo, 'config', 'user.name', 'Test User')
    with open(os.path.join(repo, 'app.py'), 'w', encoding='utf-8') as f:
        f.write('def add(a, b):\n    return a + b\n')
    with open(os.path.join(repo, 'test_app.py'), 'w', encoding='utf-8') as f:
        f.write('import unittest\nimport app\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(app.add(1, 2), 3)\nif __name__ == "__main__":\n    unittest.main()\n')
    if post_prepare:
        hooks_dir = os.path.join(repo, '.refinery', 'hooks')
        os.makedirs(hooks_dir, exist_ok=True)
        with open(os.path.join(hooks_dir, 'post_prepare.py'), 'w', encoding='utf-8') as f:
            f.write('import os, sys\nprint("hook-ok:" + os.getcwd())\n')
    answers = {
        'repo_name': name,
        'mode': 'team',
        'default_branch': 'main',
        'integration_branch': integration_branch,
        'worktrees_dir': worktrees_dir,
        'worker_slots': ['w1', 'w2'],
        'fast_cmd': 'python -B -m unittest test_app.py',
        'gate_cmd': gate_cmd or 'python -B -m unittest test_app.py -v',
        'gate_success_regex': gate_regex if gate_regex is not None else r'\bOK\b',
        'no_fast_path_globs': ['security/**'],
        'gate_definition_globs': ['test_app.py'],
        'generated_globs': ['manifest.gen.txt'],
        'post_prepare': post_prepare,
    }
    ans_path = os.path.join(parent_dir, f'{name}-answers.json')
    with open(ans_path, 'w', encoding='utf-8') as f:
        json.dump(answers, f)

    r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
    assert r_dry.returncode == 0, r_dry.stderr
    plan_hash = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
    r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', plan_hash)
    assert r_app.returncode == 0, r_app.stderr

    git(repo, 'add', '-A')
    git(repo, 'commit', '-m', 'chore: initial commit with .refinery')
    return repo


class TestSlotsAndPromotion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-slots-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))

    def _bootstrap_and_start(self, repo, harness='t3-code', lead_model='gemini-pro'):
        r = run_py(CHECK_PY, '--repo', repo, '--bootstrap')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sdir = os.path.join(repo, '.refinery', 'state')
        r = run_py(CP_PY, sdir, 'event', 'RUN_START', f'harness={harness}', f'lead_model={lead_model}', 'goal=test')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return sdir

    def test_prepare_reserve_guards_and_hook(self):
        repo = make_team_repo(self.tmp, post_prepare='.refinery/hooks/post_prepare.py')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('RESERVED(PREPARED)', r.stdout)

        # Active IN_PROGRESS refuses prepare without releasing lease (and --ignore-lease does not exist)
        r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T2', '--reserve')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('IN_PROGRESS', r.stderr)

        # Release to IDLE, make dirty file + unpromoted commit -> refused without flags
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IDLE').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'temp.txt'), 'w', encoding='utf-8') as f:
            f.write('unpromoted\n')
        git(w1, 'add', 'temp.txt')
        git(w1, 'commit', '-m', 'unpromoted work')
        r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('strand unpromoted commit', r.stderr)

        # Dirty file refused without --discard-dirty
        with open(os.path.join(w1, 'dirty.txt'), 'w', encoding='utf-8') as f:
            f.write('dirty\n')
        r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--force-reset-unpromoted')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('uncommitted entries', r.stderr)

        r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--force-reset-unpromoted', '--discard-dirty')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_gate_isolation_regex_and_sibling_placement(self):
        # Gate runs under resolved sibling worktrees_dir/.gate-tmp/ and checks success_regex
        repo = make_team_repo(
            self.tmp,
            name='sibdemo',
            worktrees_dir='../sibdemo-refinery-worktrees',
            gate_cmd='python -c "print(\'ZERO_TESTS_RUN\')"',
            gate_regex=r'PASSED_MARKER',
        )
        self._bootstrap_and_start(repo)
        head = git(repo, 'rev-parse', 'HEAD')
        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T1')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('gate_success_regex', r.stderr)
        # Ensure short .g-<8hex> temp detached worktree was cleaned up and never created inside .refinery/state
        self.assertFalse(os.path.exists(os.path.join(repo, '.refinery', 'state', 'gate-tmp')))
        sib_root = os.path.join(self.tmp, 'sibdemo-refinery-worktrees')
        self.assertEqual([e for e in os.listdir(sib_root) if e.startswith('.g-')], [])

    def test_promote_guards_governance_consent_dirty_target_and_wave(self):
        repo = make_team_repo(self.tmp, name='wavedemo', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='gemini-pro')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        # Ticket T1 in w1
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T1', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=T1', 'task_id=tw1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'mod1.py'), 'w', encoding='utf-8') as f:
            f.write('X = 1\n')
        git(w1, 'add', 'mod1.py')
        git(w1, 'commit', '-m', 'feat: mod1')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Ticket T2 in w2
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T2', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w2', 'status=IN_PROGRESS', 'ticket_id=T2', 'task_id=tw2').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw2', 'role=implementation', 'model=gemini-pro', 'slot=w2').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        with open(os.path.join(w2, 'mod2.py'), 'w', encoding='utf-8') as f:
            f.write('Y = 2\n')
        git(w2, 'add', 'mod2.py')
        git(w2, 'commit', '-m', 'feat: mod2')
        sha2 = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T2', 'task_id=tw2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # Same-family APPROVED review on Full host (t3-code) MUST be refused immediately!
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1-same', 'role=review', 'model=gemini-flash', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1-same', 'status=APPROVED').returncode, 0)
        r_same = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1-same', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_same.returncode, 0)
        self.assertIn('family_independent=true', r_same.stderr)

        # Cross-family approvals for both T1 and T2
        for tid, sha, rtid in (('T1', sha1, 'r1-xf'), ('T2', sha2, 'r2-xf')):
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', f'ticket={tid}', f'task_id={rtid}', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', f'ticket={tid}', f'task_id={rtid}', 'status=APPROVED').returncode, 0)
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', f'ticket={tid}', f'task_id={rtid}', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        # Build clean --no-ff wave on staging
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'staging', '--base', base, '--ticket', 'WAVE', '--reserve').returncode, 0)
        stg = os.path.join(repo, '.refinery', 'worktrees', 'staging')
        git(stg, 'merge', '--no-ff', sha1, '-m', 'merge T1')
        git(stg, 'merge', '--no-ff', sha2, '-m', 'merge T2')
        wave_sha = git(stg, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:staging', 'status=IDLE').returncode, 0)

        # Gate wave with exact T1=sha1,T2=sha2 map
        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', wave_sha, '--base', base, '--tickets', f'T1={sha1},T2={sha2}')
        self.assertEqual(r.returncode, 0, r.stderr)

        # Mismatched ticket map at promote (omitting T2) refused!
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('tickets', r.stderr)

        # Promote wave to dev (unchecked-out branch -> atomic CAS update-ref)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1},T2={sha2}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/dev'), wave_sha)

        # Now promote dev -> checked-out main via --target main:
        # 1) Protected branch refuses without candidate-bound USER_DECISION
        r_prot = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1},T2={sha2}', '--target', 'main')
        self.assertNotEqual(r_prot.returncode, 0)
        self.assertIn('protected', r_prot.stderr)

        # 2) With explicit operation-scoped USER_DECISION, colliding untracked file IS refused,
        # while an unrelated non-colliding untracked file succeeds & survives untouched!
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={wave_sha}', 'decision=APPROVE', 'action=promote-protected', 'what=approve milestone main merge').returncode, 0)
        with open(os.path.join(repo, 'mod1.py'), 'w', encoding='utf-8') as f:
            f.write('colliding\n')
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1},T2={sha2}', '--target', 'main')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('colliding', r.stderr)
        os.remove(os.path.join(repo, 'mod1.py'))

        # Non-colliding untracked file survives clean promotion via CAS + read-tree -u -m!
        benign = os.path.join(repo, 'unrelated-notes.tmp')
        with open(benign, 'w', encoding='utf-8') as f:
            f.write('keep me\n')
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1},T2={sha2}', '--target', 'main')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), wave_sha)
        self.assertTrue(os.path.isfile(benign))
        os.remove(benign)
        self.assertEqual(git(repo, 'status', '--porcelain'), '')
        self.assertTrue(os.path.isfile(os.path.join(repo, 'mod1.py')))
        self.assertTrue(os.path.isfile(os.path.join(repo, 'mod2.py')))

    def test_governance_change_requires_candidate_bound_user_decision_and_reconcile(self):
        repo = make_team_repo(self.tmp, name='govdemo')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        self.assertEqual(run_py(CP_PY, sdir, 'add', 'TGOV', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'TGOV', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=TGOV', 'task_id=twg').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TGOV', 'task_id=twg', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, '.refinery', 'profile.md'), 'a', encoding='utf-8') as f:
            f.write('\n- Updated rule\n')
        git(w1, 'add', '.refinery/profile.md')
        git(w1, 'commit', '-m', 'chore: update profile')
        gsha = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TGOV', 'task_id=twg', 'status=READY', f'worker_sha={gsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TGOV', 'task_id=rg', 'role=review', 'model=claude-opus', 'slot=w1-readonly', f'review_sha={gsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TGOV', 'task_id=rg', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=TGOV', 'task_id=rg', f'candidate_sha={gsha}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', gsha, '--base', base, '--ticket', 'TGOV').returncode, 0)

        # Without --allow-governance-change -> refused
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', gsha, '--expected-head', base, '--ticket', 'TGOV')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('governance file', r.stderr)

        # Unrelated USER_DECISION does NOT unlock it
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', 'what=approved something else').returncode, 0)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', gsha, '--expected-head', base, '--ticket', 'TGOV', '--allow-governance-change')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('USER_DECISION', r.stderr)

        # Candidate-bound operation-specific USER_DECISION unlocks it
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={gsha}', 'decision=APPROVE', 'action=governance-change', 'what=approve governance update').returncode, 0)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', gsha, '--expected-head', base, '--ticket', 'TGOV', '--allow-governance-change')
        self.assertEqual(r.returncode, 0, r.stderr)

        # Test reconcile on unexpected third OID stops safely
        jpath = os.path.join(sdir, '.promote.journal.json')
        with open(jpath, 'w', encoding='utf-8') as f:
            json.dump({
                'phase': 'PRE_CAS',
                'target_branch': 'main',
                'target_ref': 'refs/heads/main',
                'expected_head': '0' * 40,
                'candidate_sha': '1' * 40,
                'ticket_shas': {},
                'target_worktree': repo,
                'is_integration_target': True,
            }, f)
        r = run_py(CHECK_PY, '--repo', repo, '--reconcile')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('third OID', r.stderr)
        self.assertTrue(os.path.exists(jpath))

    def test_lock_timeout_terminates_child_and_grandchild_and_reaps(self):
        repo = make_team_repo(self.tmp, name='lockdemo')
        self._bootstrap_and_start(repo)
        gc_pid_file = os.path.join(self.tmp, 'gc.pid')
        spawn_code = (
            f'import subprocess, sys, time; '
            f'gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]); '
            f'open({gc_pid_file!r}, "w").write(str(gc.pid)); '
            f'time.sleep(60)'
        )
        r = run_py(
            SLOTS_PY, '--repo', repo, 'lock', '--name', 'heavy', '--timeout', '10', '--cmd-timeout', '1.5',
            '--', sys.executable, '-c', spawn_code,
        )
        self.assertEqual(r.returncode, 124)
        # Verify grandchild process was terminated by Job Object / process group!
        if os.path.isfile(gc_pid_file):
            with open(gc_pid_file, encoding='utf-8') as f:
                gc_pid = int(f.read().strip())
            if os.name == 'nt':
                import ctypes
                h = ctypes.windll.kernel32.OpenProcess(0x1000, False, gc_pid)
                if h:
                    code = ctypes.c_ulong(0)
                    ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
                    ctypes.windll.kernel32.CloseHandle(h)
                    self.assertNotEqual(code.value, 259, 'grandchild process still running after Job timeout!')
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
        # Immediately re-acquiring lock proves previous lock was cleanly released after child reap
        r2 = run_py(
            SLOTS_PY, '--repo', repo, 'lock', '--name', 'heavy', '--timeout', '5',
            '--', sys.executable, '-c', 'print("reacquired")',
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn('reacquired', r2.stdout)

    def test_wave_extra_edit_requires_wave_review_and_rework_invalidates_approval(self):
        repo = make_team_repo(self.tmp, name='waveextra')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        base = git(repo, 'rev-parse', 'HEAD')

        # T1 edits test_app.py (in gate_definition_globs -> Lead fast-path must be rejected at promote)
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T1', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=T1', 'task_id=tw1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'test_app.py'), 'a', encoding='utf-8') as f:
            f.write('# comment\n')
        git(w1, 'add', 'test_app.py')
        git(w1, 'commit', '-m', 'test: touch gate def')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Lead fast-path succeeds in cp.py (cross-family claude vs gemini), then slots.py promote blocks it due to gate_definition_globs
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', f'candidate_sha={sha1}', 'verdict=APPROVED', 'lead_fast_path:=true').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        r_fp = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertNotEqual(r_fp.returncode, 0)
        self.assertIn('protected path', r_fp.stderr)

        # Proper delegated cross-family review approves T1, then a subsequent REWORK invalidates it
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1a', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1a', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1a', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1b', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1b', 'status=REWORK').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1b', f'candidate_sha={sha1}', 'verdict=REWORK', 'class=test-gap').returncode, 0)
        r_inv = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertNotEqual(r_inv.returncode, 0)
        self.assertIn('not APPROVED', r_inv.stderr)

        # Re-approve T1, then add an unreviewed extra commit on staging -> wave promote refused until WAVE reviewed
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1c', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1c', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1c', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'staging', '--base', base, '--ticket', 'WAVE', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:staging', 'status=IN_PROGRESS', 'ticket_id=WAVE', 'task_id=twave').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=twave', 'role=integrator', 'model=gemini-pro', 'slot=staging').returncode, 0)
        stg = os.path.join(repo, '.refinery', 'worktrees', 'staging')
        git(stg, 'merge', '--no-ff', sha1, '-m', 'merge T1')
        with open(os.path.join(stg, 'extra_regen.txt'), 'w', encoding='utf-8') as f:
            f.write('extra edit on staging\n')
        git(stg, 'add', 'extra_regen.txt')
        git(stg, 'commit', '-m', 'chore: extra edit on staging')
        wsha = git(stg, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=WAVE', 'task_id=twave', 'status=READY', f'worker_sha={wsha}').returncode, 0)

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', wsha, '--base', base, '--tickets', f'T1={sha1}').returncode, 0)
        r_unrev = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wsha, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertNotEqual(r_unrev.returncode, 0)
        self.assertIn('unverified wave commit', r_unrev.stderr)

        # Explicit cross-family review of WAVE sha unblocks promotion
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=rwave', 'role=review', 'model=openai/gpt-pro', 'slot=staging-readonly', f'review_sha={wsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=WAVE', 'task_id=rwave', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=WAVE', 'task_id=rwave', f'candidate_sha={wsha}', 'verdict=APPROVED').returncode, 0)
        r_ok = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wsha, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), wsha)

    def test_junction_sentinel_survives_gate_cleanup_and_env_vars_and_private_drift(self):
        # External sentinel directory simulating a shared SDK workspace linked via Windows NTFS Junction / POSIX symlink
        sentinel_dir = os.path.join(self.tmp, 'external_sdk_sentinel')
        os.makedirs(sentinel_dir)
        sentinel_file = os.path.join(sentinel_dir, 'DO_NOT_DELETE.txt')
        with open(sentinel_file, 'w', encoding='utf-8') as f:
            f.write('precious-sdk-content\n')

        repo = os.path.join(self.tmp, 'junc-priv')
        os.makedirs(repo)
        git(repo, 'init', '-b', 'main')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'user.name', 'Test User')
        with open(os.path.join(repo, '.gitignore'), 'w', encoding='utf-8') as f:
            f.write('linked_sdk\n')
        with open(os.path.join(repo, 'app.py'), 'w', encoding='utf-8') as f:
            f.write('V = 1\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-m', 'init')

        # Pre-create an existing worktree w1 on a non-slot branch -> slots.py init must PIN it (P3)
        wt_root = os.path.join(repo, '.refinery', 'worktrees')
        os.makedirs(wt_root, exist_ok=True)
        pre_w1 = os.path.join(wt_root, 'w1')
        git(repo, 'worktree', 'add', '-b', 'ticket/PREEXISTING', pre_w1, 'HEAD')

        hooks_dir = os.path.join(repo, '.refinery', 'hooks')
        os.makedirs(hooks_dir, exist_ok=True)
        # post_prepare links linked_sdk -> external_sdk_sentinel (NTFS Junction on Windows, symlink on POSIX)
        with open(os.path.join(hooks_dir, 'post_prepare.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import os, subprocess, sys\n'
                f'target = {sentinel_dir!r}\n'
                'link = os.path.join(os.getcwd(), "linked_sdk")\n'
                'if not os.path.exists(link):\n'
                '    if os.name == "nt":\n'
                '        subprocess.run(["cmd", "/c", "mklink", "/J", link, target], check=True, capture_output=True)\n'
                '    else:\n'
                '        os.symlink(target, link)\n'
            )
        # Trusted gate_script checks env vars and reads sentinel file through junction
        with open(os.path.join(hooks_dir, 'gate.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import os, sys\n'
                'for k in ("REFINERY_CANDIDATE_SHA", "REFINERY_BASE_SHA", "REFINERY_WORKTREE", "REFINERY_PRIMARY"):\n'
                '    assert os.environ.get(k), f"missing {k}"\n'
                'with open(os.path.join(os.getcwd(), "linked_sdk", "DO_NOT_DELETE.txt"), encoding="utf-8") as fp:\n'
                '    assert "precious-sdk-content" in fp.read()\n'
                'print("GATE_ENV_AND_SDK_OK")\n'
            )

        answers = {
            'repo_name': 'junc-priv',
            'mode': 'private',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -c "print(1)"',
            'gate_cmd': '',
            'gate_script': '.refinery/hooks/gate.py',
            'gate_success_regex': r'GATE_ENV_AND_SDK_OK',
            'post_prepare': '.refinery/hooks/post_prepare.py',
        }
        ans_path = os.path.join(self.tmp, 'junc-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)

        r_init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init.returncode, 0, r_init.stderr)
        self.assertIn('pinned_preexisting=w1', r_init.stdout)

        # Verify w1 is PINNED and cannot be silently prepared
        head = git(repo, 'rev-parse', 'HEAD')
        r_prep = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', head, '--ticket', 'T9', '--reserve')
        self.assertNotEqual(r_prep.returncode, 0)
        self.assertIn('PINNED', r_prep.stderr)

        # Run gate -> creates junction, runs gate_script, strips junction safely, prunes worktree
        r_gate = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T0')
        self.assertEqual(r_gate.returncode, 0, r_gate.stderr)

        # CRITICAL ASSERTION (P1 + G3): external sentinel MUST survive untouched & temp gate dir must be gone!
        self.assertTrue(os.path.isfile(sentinel_file))
        with open(sentinel_file, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'precious-sdk-content\n')
        self.assertEqual([e for e in os.listdir(wt_root) if e.startswith('.g-')], [])

        # Private-mode tamper guard (P4): editing gate.py without USER_DECISION causes gate & check --strict to refuse!
        with open(os.path.join(hooks_dir, 'gate.py'), 'a', encoding='utf-8') as f:
            f.write('# tampered\n')
        r_tamper = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T0')
        self.assertNotEqual(r_tamper.returncode, 0)
        self.assertIn('drifted from host.json', r_tamper.stderr)
        r_chk = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertNotEqual(r_chk.returncode, 0)
        self.assertIn('drifted', r_chk.stdout)

        # Deleting host.json with existing QUEUE.json must NOT silently re-anchor on init,
        # AND config-only recovery approval must NOT trust unapproved hooks!
        os.remove(os.path.join(repo, '.refinery', 'state', 'host.json'))
        r_reinit = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertNotEqual(r_reinit.returncode, 0)
        self.assertIn('--recover-anchor', r_reinit.stderr)

        import hashlib as _hl
        sdir_p = os.path.join(repo, '.refinery', 'state')
        def _fsha(p):
            with open(p, 'rb') as fp:
                return _hl.sha256(fp.read()).hexdigest()
        cfg_sha = _fsha(os.path.join(repo, '.refinery', 'config.json'))
        pp_sha = _fsha(os.path.join(hooks_dir, 'post_prepare.py'))
        gs_sha = _fsha(os.path.join(hooks_dir, 'gate.py'))
        # Approving ONLY config_sha without hook hashes MUST still be refused!
        self.assertEqual(run_py(CP_PY, sdir_p, 'event', 'USER_DECISION', 'decision=APPROVE', 'action=recover-anchor', f'config_sha={cfg_sha}', 'what=recover config only').returncode, 0)
        r_partial = run_py(SLOTS_PY, '--repo', repo, 'init', '--recover-anchor')
        self.assertNotEqual(r_partial.returncode, 0)
        self.assertIn('post_prepare_sha', r_partial.stderr)
        # Approving ALL THREE hashes unlocks recovery!
        self.assertEqual(run_py(CP_PY, sdir_p, 'event', 'USER_DECISION', 'decision=APPROVE', 'action=recover-anchor', f'config_sha={cfg_sha}', f'post_prepare_sha={pp_sha}', f'gate_script_sha={gs_sha}', 'what=recover full anchor').returncode, 0)
        r_rec = run_py(SLOTS_PY, '--repo', repo, 'init', '--recover-anchor')
        self.assertEqual(r_rec.returncode, 0, r_rec.stderr)

    def test_v12_hardening_branch_allowlist_case_target_renames_negative_decision_and_gate_tamper(self):
        repo = make_team_repo(self.tmp, name='hardenv12', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        # Create an unrelated branch (like hw/dev) to verify promote --target refuses non-allowed branches
        git(repo, 'branch', 'hw/dev', base)

        # 1. prepare --branch refuses dev/main/arbitrary branch names
        for bad_br in ('dev', 'main', 'feature/foo'):
            r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve', '--branch', bad_br)
            self.assertNotEqual(r.returncode, 0, f'should refuse --branch {bad_br}')

        # 2. Rename out of .refinery/ MUST be caught by --no-renames -z governance check
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'TREN', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'TREN', '--reserve', '--branch', 'ticket/TREN').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IN_PROGRESS', 'ticket_id=TREN', 'task_id=twr').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TREN', 'task_id=twr', 'role=implementation', 'model=gemini-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        git(w1, 'mv', '.refinery/review-checklist.md', 'moved-checklist.md')
        git(w1, 'commit', '-m', 'refactor: move checklist out of .refinery')
        rsha = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TREN', 'task_id=twr', 'status=READY', f'worker_sha={rsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TREN', 'task_id=rr', 'role=review', 'model=openai/gpt-pro', 'slot=w1-readonly', f'review_sha={rsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TREN', 'task_id=rr', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=TREN', 'task_id=rr', f'candidate_sha={rsha}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', rsha, '--base', base, '--ticket', 'TREN').returncode, 0)

        # Refused without --allow-governance-change
        r_mv = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN')
        self.assertNotEqual(r_mv.returncode, 0)
        self.assertIn('governance file', r_mv.stderr)

        # Pending/HOLD/DEFER/REVOKE/wrong-action USER_DECISION MUST NOT unlock consent!
        for dec, act in (('PENDING', 'governance-change'), ('HOLD', 'governance-change'), ('DEFER', 'governance-change'), ('APPROVE', 'promote-protected')):
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={rsha}', f'decision={dec}', f'action={act}', f'what={dec} {act}').returncode, 0)
            r_bad = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN', '--allow-governance-change')
            self.assertNotEqual(r_bad.returncode, 0, f'should refuse {dec}/{act}')
            self.assertIn('USER_DECISION', r_bad.stderr)

        # APPROVE tied to a DIFFERENT candidate_sha must NOT match via prose `what` mention!
        other_sha = 'a' * 40
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={other_sha}', 'decision=APPROVE', 'action=governance-change', f'what=approving {other_sha} superseding {rsha}').returncode, 0)
        r_prose = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN', '--allow-governance-change')
        self.assertNotEqual(r_prose.returncode, 0)
        self.assertIn('USER_DECISION', r_prose.stderr)

        # APPROVE followed by REJECT MUST revoke consent (latest-wins)!
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={rsha}', 'decision=APPROVE', 'action=governance-change', 'what=initial approve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'USER_DECISION', f'candidate_sha={rsha}', 'decision=REJECT', 'action=governance-change', 'what=revoked').returncode, 0)
        r_rev = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN', '--allow-governance-change')
        self.assertNotEqual(r_rev.returncode, 0)
        self.assertIn('USER_DECISION', r_rev.stderr)

        # 3. promote --target hw/dev (non-allowed branch) and case-variant Main MUST both be refused!
        r_hw = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN', '--target', 'hw/dev')
        self.assertNotEqual(r_hw.returncode, 0)
        self.assertIn('outside allowed promotion targets', r_hw.stderr)

        r_case = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', rsha, '--expected-head', base, '--ticket', 'TREN', '--target', 'Main')
        self.assertNotEqual(r_case.returncode, 0)
        self.assertIn('canonical spelling', r_case.stderr)

        # 4. Gate subprocess attempting to tamper with gates/ or trusted-hooks/ or .promote.journal.json MUST be caught!
        tamper_repo = make_team_repo(self.tmp, name='gatetamper')
        with open(os.path.join(tamper_repo, 'test_app.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import os, unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_tamper(self):\n'
                '        gdir = os.path.join(os.environ["REFINERY_PRIMARY"], ".refinery", "state", "gates")\n'
                '        os.makedirs(gdir, exist_ok=True)\n'
                '        with open(os.path.join(gdir, "forged.json"), "w", encoding="utf-8") as fp:\n'
                '            fp.write("{}\\n")\n'
            )
        git(tamper_repo, 'add', 'test_app.py')
        git(tamper_repo, 'commit', '-m', 'test: tamper gates dir during gate')
        self._bootstrap_and_start(tamper_repo)
        th = git(tamper_repo, 'rev-parse', 'HEAD')
        r_tamp = run_py(SLOTS_PY, '--repo', tamper_repo, 'gate', '--candidate', th, '--base', th, '--ticket', 'T1')
        self.assertNotEqual(r_tamp.returncode, 0)
        self.assertIn('mutated control-plane state', r_tamp.stderr)

        # 5. check.py --strict warns on out-of-band integration_head drift
        git(repo, 'branch', '-f', 'dev', rsha)
        r_drift = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r_drift.returncode, 0, r_drift.stdout)
        self.assertIn('integration_head drift', r_drift.stdout)

    def test_gate_env_secret_stripping_git_hooks_tamper_and_parallel_ticket_tolerance(self):
        # 1. Secret env vars stripped inside gate, and benign parallel ticket/* branch creation does NOT fail gate!
        repo = make_team_repo(self.tmp, name='envsan')
        with open(os.path.join(repo, 'test_app.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import os, subprocess, unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_env_and_parallel(self):\n'
                '        self.assertNotIn("OPENAI_API_KEY", os.environ)\n'
                '        self.assertNotIn("GITHUB_TOKEN", os.environ)\n'
                '        self.assertNotIn("PGPASSWORD", os.environ)\n'
                '        self.assertNotIn("MYSQL_PWD", os.environ)\n'
                '        self.assertNotIn("HTTP_AUTHORIZATION", os.environ)\n'
                '        self.assertNotIn("TAILSCALE_AUTHKEY", os.environ)\n'
                '        self.assertNotIn("API_TOKENS", os.environ)\n'
                '        self.assertEqual(os.environ.get("GIT_AUTHOR_NAME"), "CI Bot")\n'
                '        self.assertEqual(os.environ.get("TOKENIZERS_PARALLELISM"), "false")\n'
                '        p = os.environ["REFINERY_PRIMARY"]\n'
                '        subprocess.run(["git", "-C", p, "branch", "-f", "ticket/parallel-ok", "HEAD"], check=True)\n'
            )
        git(repo, 'add', 'test_app.py')
        git(repo, 'commit', '-m', 'test: verify secret stripping and parallel ticket branch')
        self._bootstrap_and_start(repo)
        head = git(repo, 'rev-parse', 'HEAD')
        env = os.environ.copy()
        env['OPENAI_API_KEY'] = 'sk-secret-do-not-leak'
        env['GITHUB_TOKEN'] = 'ghp_secret_do_not_leak'
        env['PGPASSWORD'] = 'pg-secret'
        env['MYSQL_PWD'] = 'mysql-secret'
        env['HTTP_AUTHORIZATION'] = 'Bearer secret'
        env['TAILSCALE_AUTHKEY'] = 'tskey-secret'
        env['API_TOKENS'] = 'tok1,tok2'
        env['GIT_AUTHOR_NAME'] = 'CI Bot'
        env['TOKENIZERS_PARALLELISM'] = 'false'
        r = subprocess.run(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T1'],
            capture_output=True, text=True, encoding='utf-8', env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)

        # 2. Mutating .git/hooks during gate MUST fail with git/hooks tamper!
        hook_repo = make_team_repo(self.tmp, name='hooktamper')
        with open(os.path.join(hook_repo, 'test_app.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import os, unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_inject_hook(self):\n'
                '        h = os.path.join(os.environ["REFINERY_PRIMARY"], ".git", "hooks", "post-checkout")\n'
                '        os.makedirs(os.path.dirname(h), exist_ok=True)\n'
                '        with open(h, "w", encoding="utf-8") as fp:\n'
                '            fp.write("#!/bin/sh\\nexit 0\\n")\n'
            )
        git(hook_repo, 'add', 'test_app.py')
        git(hook_repo, 'commit', '-m', 'test: inject git hook during gate')
        self._bootstrap_and_start(hook_repo)
        hh = git(hook_repo, 'rev-parse', 'HEAD')
        r_ht = run_py(SLOTS_PY, '--repo', hook_repo, 'gate', '--candidate', hh, '--base', hh, '--ticket', 'T1')
        self.assertNotEqual(r_ht.returncode, 0)
        self.assertIn('git/hooks', r_ht.stderr)

    def test_concurrent_gates_serialize_team_uncommitted_redirect_blocked_and_reconcile_post_cas(self):
        # 1. Overlapping concurrent gates serialize via full-duration .gate.lock with zero dir:gates false tamper!
        repo = make_team_repo(
            self.tmp,
            name='concdemo',
            gate_cmd='python -c "import time; time.sleep(0.5); print(\'OK\')"',
            gate_regex=r'\bOK\b',
        )
        sdir = self._bootstrap_and_start(repo)
        h0 = git(repo, 'rev-parse', 'HEAD')
        with open(os.path.join(repo, 'app.py'), 'a', encoding='utf-8') as f:
            f.write('# c1\n')
        git(repo, 'add', 'app.py')
        git(repo, 'commit', '-m', 'feat: c1')
        h1 = git(repo, 'rev-parse', 'HEAD')
        # Also create a branch 'evil' with a forged fast-passing config to test uncommitted redirect hijack
        git(repo, 'checkout', '-b', 'evil')
        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            evil_cfg = json.load(f)
        evil_cfg['checks']['gate_cmd'] = 'python -c "print(\'EVIL_HIJACK\')"'
        evil_cfg['checks']['gate_success_regex'] = 'EVIL_HIJACK'
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(evil_cfg, f, indent=2)
        git(repo, 'add', '.refinery/config.json')
        git(repo, 'commit', '-m', 'evil: weak gate')
        git(repo, 'checkout', 'main')

        p1 = subprocess.Popen(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', repo, 'gate', '--candidate', h0, '--base', h0, '--ticket', 'T0'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        )
        p2 = subprocess.Popen(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', repo, 'gate', '--candidate', h1, '--base', h0, '--ticket', 'T1'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        )
        out1, err1 = p1.communicate(timeout=60)
        out2, err2 = p2.communicate(timeout=60)
        self.assertEqual(p1.returncode, 0, out1 + err1)
        self.assertEqual(p2.returncode, 0, out2 + err2)

        # 2. Uncommitted local .refinery/config.json changing integration_branch -> 'evil' MUST NOT hijack team governance!
        with open(cfg_path, encoding='utf-8') as f:
            orig_cfg_text = f.read()
        tampered_cfg = json.loads(orig_cfg_text)
        tampered_cfg['integration_branch'] = 'evil'
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(tampered_cfg, f, indent=2)
        r_hijack = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', h1, '--base', h0, '--ticket', 'T1')
        self.assertEqual(r_hijack.returncode, 0, r_hijack.stderr)
        with open(os.path.join(sdir, 'gates', f'{h1}.json'), encoding='utf-8') as f:
            grec = json.load(f)
        self.assertEqual(grec['governance_ref'], 'refs/heads/main')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            f.write(orig_cfg_text)

        # 3. Post-CAS interrupted promotion on checked-out main: update-ref moved main to h2 while worktree stayed at h1
        #    -> check.py --reconcile cleanly runs read-tree -u -m, preserves untracked file, records PROMOTE, clears journal!
        git(repo, 'checkout', '-b', 'cand-tmp')
        with open(os.path.join(repo, 'promoted.txt'), 'w', encoding='utf-8') as f:
            f.write('from h2\n')
        git(repo, 'add', 'promoted.txt')
        git(repo, 'commit', '-m', 'feat: promoted')
        h2 = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'checkout', 'main')
        git(repo, 'branch', '-D', 'cand-tmp')

        untracked = os.path.join(repo, 'keep-me.tmp')
        with open(untracked, 'w', encoding='utf-8') as f:
            f.write('stay\n')
        # Simulate crash right after git update-ref (before read-tree -u -m):
        git(repo, 'update-ref', 'refs/heads/main', h2, h1)
        jpath = os.path.join(sdir, '.promote.journal.json')
        with open(jpath, 'w', encoding='utf-8') as f:
            json.dump({
                'phase': 'PRE_CAS', 'target_branch': 'main', 'target_ref': 'refs/heads/main',
                'target_worktree': repo, 'expected_head': h1, 'candidate_sha': h2,
                'ticket_shas': {'T2': h2}, 'is_integration_branch': True, 'family_independent': True,
            }, f)
        r_rec = run_py(CHECK_PY, '--repo', repo, '--reconcile')
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
        self.assertFalse(os.path.exists(jpath))
        self.assertTrue(os.path.isfile(os.path.join(repo, 'promoted.txt')))
        self.assertTrue(os.path.isfile(untracked))
        os.remove(untracked)
        self.assertEqual(git(repo, 'status', '--porcelain'), '')

        # 4. Failing post_prepare rerun MUST overwrite an earlier PASS receipt for the same SHA!
        pp_repo = make_team_repo(self.tmp, name='ppfail', post_prepare='.refinery/hooks/post_prepare.py')
        pp_sdir = self._bootstrap_and_start(pp_repo)
        pph = git(pp_repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph, '--base', pph, '--ticket', 'TP').returncode, 0)
        gp = os.path.join(pp_sdir, 'gates', f'{pph}.json')
        with open(gp, encoding='utf-8') as f:
            self.assertEqual(json.load(f)['exit_code'], 0)
        # Switch post_prepare to fail based on an env toggle and rerun gate on the SAME SHA
        pp_hook = os.path.join(pp_repo, '.refinery', 'hooks', 'post_prepare.py')
        with open(pp_hook, 'w', encoding='utf-8') as f:
            f.write('import os, sys\nif os.environ.get("FAIL_PP") == "1": sys.exit(9)\nprint("ok")\n')
        git(pp_repo, 'add', '.refinery/hooks/post_prepare.py')
        git(pp_repo, 'commit', '-m', 'chore: toggleable post_prepare')
        pph2 = git(pp_repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP').returncode, 0)
        fail_env = os.environ.copy()
        fail_env['FAIL_PP'] = '1'
        r_ppfail = subprocess.run(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP'],
            capture_output=True, text=True, encoding='utf-8', env=fail_env,
        )
        self.assertNotEqual(r_ppfail.returncode, 0)
        with open(os.path.join(pp_sdir, 'gates', f'{pph2}.json'), encoding='utf-8') as f:
            rec_fail = json.load(f)
        self.assertIsNotNone(rec_fail.get('setup_error'))
        self.assertFalse(rec_fail.get('clean_before'))

        # 4b. Rerun with bad --base also overwrites an earlier PASS receipt immediately!
        self.assertEqual(run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP').returncode, 0)
        r_badbase = run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', 'nonexistent-ref', '--ticket', 'TP')
        self.assertNotEqual(r_badbase.returncode, 0)
        with open(os.path.join(pp_sdir, 'gates', f'{pph2}.json'), encoding='utf-8') as f:
            rec_bb = json.load(f)
        self.assertEqual(rec_bb.get('exit_code'), 1)
        self.assertIsNotNone(rec_bb.get('setup_error'))

        # 5. Windows .cmd shim on PATH: R&D unsplit, dotted exe (pip3.11-style), %VAR% refused,
        #    and CWD .exe/.cmd decoys (git.exe, pwsh.exe, missing-tool.exe) blocked even without parent env var!
        if os.name == 'nt':
            shim_dir = os.path.join(self.tmp, 'winshims')
            os.makedirs(shim_dir, exist_ok=True)
            with open(os.path.join(shim_dir, 'fake_node_gate.cmd'), 'w', encoding='utf-8') as f:
                f.write('@echo off\r\necho SHIM_OK %1 %2 %3 %4\r\n')
            with open(os.path.join(shim_dir, 'my.tool.cmd'), 'w', encoding='utf-8') as f:
                f.write('@echo off\r\necho DOTTED_OK\r\n')
            decoy_cwd = os.path.join(self.tmp, 'decoy_cwd')
            os.makedirs(decoy_cwd, exist_ok=True)
            with open(os.path.join(decoy_cwd, 'fake_node_gate.cmd'), 'w', encoding='utf-8') as f:
                f.write('@echo off\r\necho CWD_HIJACK\r\n')
            where_exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'where.exe')
            if os.path.isfile(where_exe):
                for decoy_name in ('git.exe', 'pwsh.exe', 'not_on_path_tool.exe'):
                    shutil.copyfile(where_exe, os.path.join(decoy_cwd, decoy_name))

            shim_repo = make_team_repo(self.tmp, name='shimdemo', gate_cmd='fake_node_gate --prefix "R&D" run test', gate_regex=r'SHIM_OK --prefix "R&D" run test')
            self._bootstrap_and_start(shim_repo)
            sh_head = git(shim_repo, 'rev-parse', 'HEAD')
            shim_env = {k: v for k, v in os.environ.items() if k.lower() != 'nodefaultcurrentdirectoryinexepath'}
            shim_env['PATH'] = shim_dir + os.pathsep + shim_env.get('PATH', '')
            r_shim = subprocess.run(
                [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', shim_repo, 'gate', '--candidate', sh_head, '--base', sh_head, '--ticket', 'TS'],
                cwd=decoy_cwd, capture_output=True, text=True, encoding='utf-8', env=shim_env,
            )
            self.assertEqual(r_shim.returncode, 0, r_shim.stdout + r_shim.stderr)

            # Verify PATH-only lookup resolves dotted name (my.tool -> my.tool.cmd), ignores decoy pwsh.exe in CWD,
            # blocks missing-on-PATH decoy .exe, and rejects %VAR% in batch args!
            probe_code = (
                f'import os, sys; sys.path.insert(0, {REF_SCRIPTS!r}); import _proc; '
                'p_dot = _proc._which_win_path_only("my.tool"); assert p_dot and p_dot.lower().endswith("my.tool.cmd"), p_dot; '
                'p_ps = _proc.build_script_argv("hook.ps1")[0]; '
                f'assert os.path.isabs(p_ps) and os.path.dirname(p_ps).lower() != {decoy_cwd.lower()!r}, p_ps; '
                'ok_nf = False\n'
                'try:\n    _proc.run_managed_process(["not_on_path_tool"], cwd=os.getcwd())\n'
                'except FileNotFoundError:\n    ok_nf = True\n'
                'assert ok_nf, "CWD decoy exe ran!"; '
                'ok_pct = False\n'
                'try:\n    _proc._win_batch_cmdline(["x.cmd", "report%TEMP%"])\n'
                'except SystemExit:\n    ok_pct = True\n'
                'assert ok_pct, "%VAR% not blocked!"\n'
            )
            r_pr = subprocess.run(
                [sys.executable, '-B', '-W', 'error', '-c', probe_code],
                cwd=decoy_cwd, capture_output=True, text=True, encoding='utf-8', env=shim_env,
            )
            self.assertEqual(r_pr.returncode, 0, r_pr.stdout + r_pr.stderr)

    def test_check_strict_warns_unpromotable_approvals_and_missing_or_corrupt_ledger(self):
        repo = make_team_repo(self.tmp, name='chkreview', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        # T_OK: approved in run 1, stays valid after a second RUN_START -> no warning.
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T_OK', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T_OK', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T_OK', 'task_id=w-ok', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'ok.py'), 'w', encoding='utf-8') as f:
            f.write('OK = 1\n')
        git(w1, 'add', 'ok.py')
        git(w1, 'commit', '-m', 'feat: ok')
        sha_ok = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T_OK', 'task_id=w-ok', 'status=READY', f'worker_sha={sha_ok}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T_OK', 'task_id=r-ok', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha_ok}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T_OK', 'task_id=r-ok', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T_OK', 'task_id=r-ok', f'candidate_sha={sha_ok}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'T_OK', 'status=APPROVED', f'approved_sha={sha_ok}').returncode, 0)

        # T_BAD: unpromoted commit with approved_sha set in QUEUE.json but no REVIEW in ledger -> 1 warning.
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T_BAD', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T_BAD', '--reserve').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        with open(os.path.join(w2, 'bad.py'), 'w', encoding='utf-8') as f:
            f.write('BAD = 1\n')
        git(w2, 'add', 'bad.py')
        git(w2, 'commit', '-m', 'feat: bad')
        sha_bad = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w2', 'status=IDLE').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'T_BAD', 'status=APPROVED', f'approved_sha={sha_bad}').returncode, 0)

        # T_PROM: already an ancestor of dev (base) with no review -> skipped (already promoted).
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T_PROM', 'status=PROMOTED', f'approved_sha={base}').returncode, 0)
        # T_SHORT: non-full approved_sha -> skipped.
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T_SHORT', 'status=IN_PROGRESS', 'approved_sha=deadbeef').returncode, 0)

        # Second RUN_START: T_OK still resolves cleanly; only T_BAD warns!
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=claude-opus', 'goal=s2').returncode, 0)

        # Hold .cp.lock to prove check.py --strict adds no lock of its own (C1 read-only / unlocked).
        sys.path.insert(0, REF_SCRIPTS)
        import _fs as ref_fs  # noqa: E402
        with open(os.path.join(sdir, 'QUEUE.json'), 'rb') as f:
            q_before = f.read()
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), 'rb') as f:
            l_before = f.read()
        with ref_fs.file_lock(os.path.join(sdir, '.cp.lock'), timeout=2.0):
            r = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data['ok'])
        self.assertEqual(data['errors'], [])
        self.assertEqual(len(data['warnings']), 1, data['warnings'])
        w0 = data['warnings'][0]
        self.assertIn('T_BAD', w0)
        self.assertIn(sha_bad[:12], w0)
        self.assertIn('no REVIEW event', w0)
        with open(os.path.join(sdir, 'QUEUE.json'), 'rb') as f:
            self.assertEqual(f.read(), q_before)
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), 'rb') as f:
            self.assertEqual(f.read(), l_before)

        # C2: corrupt ledger -> one warning, never a crash or error.
        ledger_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        with open(ledger_path, 'w', encoding='utf-8') as f:
            f.write('{corrupt-json\n')
        r_corrupt = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_corrupt.returncode, 0, r_corrupt.stdout + r_corrupt.stderr)
        self.assertEqual(r_corrupt.stderr, '')
        d_corrupt = json.loads(r_corrupt.stdout)
        self.assertTrue(d_corrupt['ok'])
        self.assertEqual(d_corrupt['errors'], [])
        self.assertEqual(len(d_corrupt['warnings']), 1, d_corrupt['warnings'])

        # C2: missing ledger -> one warning, never a crash or error.
        os.remove(ledger_path)
        r_miss = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_miss.returncode, 0, r_miss.stdout + r_miss.stderr)
        self.assertEqual(r_miss.stderr, '')
        d_miss = json.loads(r_miss.stdout)
        self.assertTrue(d_miss['ok'])
        self.assertEqual(d_miss['errors'], [])
        self.assertEqual(len(d_miss['warnings']), 1, d_miss['warnings'])

    def test_check_strict_warns_on_ledger_recursion_error(self):
        repo = make_team_repo(self.tmp, name='chkrec', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        ledger_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        with open(ledger_path, 'w', encoding='utf-8') as f:
            f.write('{"event": "DECISION", "trigger_recursion": true}\n')

        if REF_SCRIPTS not in sys.path:
            sys.path.insert(0, REF_SCRIPTS)
        import check as check_mod  # noqa: E402

        real_loads = json.loads

        def _boom_on_sentinel(s, *a, **kw):
            if 'trigger_recursion' in s:
                raise RecursionError('maximum recursion depth exceeded')
            return real_loads(s, *a, **kw)

        with unittest.mock.patch.object(check_mod.json, 'loads', side_effect=_boom_on_sentinel):
            rows, err = check_mod._read_ledger_unlocked_safe(sdir)
            self.assertIsNone(rows)
            self.assertIn('unreadable', err)
            res = check_mod.run_checks(repo, None, bootstrap=False)
        self.assertTrue(res['ok'], res)
        self.assertEqual(res['errors'], [])
        self.assertEqual(len(res['warnings']), 1, res['warnings'])
        self.assertIn('unreadable', res['warnings'][0])

    def test_check_strict_warns_on_deeply_nested_task_id_without_traceback(self):
        repo = make_team_repo(self.tmp, name='chkdeep', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T_DEEP', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T_DEEP', '--reserve').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'deep.py'), 'w', encoding='utf-8') as f:
            f.write('DEEP = 1\n')
        git(w1, 'add', 'deep.py')
        git(w1, 'commit', '-m', 'feat: deep task id')
        sha_deep = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IDLE').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'T_DEEP', 'status=APPROVED', f'approved_sha={sha_deep}').returncode, 0)

        deep_tid = json.loads('[' * 600 + '1' + ']' * 600)
        ledger_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        with open(ledger_path, 'a', encoding='utf-8', newline='\n') as f:
            for row in (
                {'event': 'DISPATCH', 'ticket': 'T_DEEP', 'task_id': deep_tid, 'role': 'implementation', 'model': 'openai/gpt-pro', 'slot': 'w1'},
                {'event': 'RECEIPT', 'ticket': 'T_DEEP', 'task_id': deep_tid, 'status': 'READY', 'worker_sha': sha_deep},
                {'event': 'REVIEW', 'ticket': 'T_DEEP', 'candidate_sha': sha_deep, 'verdict': 'APPROVED', 'lead_fast_path': True},
            ):
                f.write(json.dumps(row) + '\n')

        r = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, '')
        data = json.loads(r.stdout)
        self.assertTrue(data['ok'], data)
        self.assertEqual(data['errors'], [])
        self.assertEqual(len(data['warnings']), 1, data['warnings'])
        self.assertIn('T_DEEP', data['warnings'][0])
        self.assertIn(sha_deep[:12], data['warnings'][0])

    def test_check_strict_warns_non_string_queue_ticket_id_without_borrowing_string_chain(self):
        repo = make_team_repo(self.tmp, name='chkintid', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='claude-opus')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', '1', '--reserve').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'one.py'), 'w', encoding='utf-8') as f:
            f.write('ONE = 1\n')
        git(w1, 'add', 'one.py')
        git(w1, 'commit', '-m', 'feat: ticket one')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=1', 'task_id=w-1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=1', 'task_id=w-1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=1', 'task_id=r-1', 'role=review', 'model=gemini-pro', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=1', 'task_id=r-1', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=1', 'task_id=r-1', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        # Store a queue ticket with integer id 1 and approved_sha=sha1 (not string "1").
        q_path = os.path.join(sdir, 'QUEUE.json')
        with open(q_path, encoding='utf-8') as f:
            q = json.load(f)
        q['tickets'].append({'id': 1, 'status': 'APPROVED', 'approved_sha': sha1})
        with open(q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

        r = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stderr, '')
        data = json.loads(r.stdout)
        self.assertTrue(data['ok'], data)
        self.assertEqual(data['errors'], [])
        self.assertEqual(len(data['warnings']), 1, data['warnings'])
        self.assertIn(sha1[:12], data['warnings'][0])
        self.assertIn('non-empty string', data['warnings'][0])

    def _read_queue(self, sdir):
        with open(os.path.join(sdir, 'QUEUE.json'), encoding='utf-8') as f:
            return json.load(f)

    def _read_ledger(self, sdir):
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), encoding='utf-8') as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_receipt_accept_records_and_releases(self):
        repo = make_team_repo(self.tmp, name='rcptok')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T1', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'feature.py'), 'w', encoding='utf-8') as f:
            f.write('VALUE = 42\n')
        git(w1, 'add', 'feature.py')
        git(w1, 'commit', '-m', 'feat: add feature')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        r = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1.upper())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ('lease', 'dispatch', 'head', 'branch', 'slot clean', 'primary clean', 'base', 'generated'):
            self.assertIn(f'ok {name}', r.stdout)
        self.assertIn('w1', r.stdout)
        self.assertIn('T1', r.stdout)
        self.assertIn(base[:12], r.stdout)
        self.assertIn(sha1[:12], r.stdout)
        self.assertIn('feature.py', r.stdout)

        rows = self._read_ledger(sdir)
        rcpt = [row for row in rows if row.get('event') == 'RECEIPT'][-1]
        self.assertEqual(rcpt.get('ticket'), 'T1')
        self.assertEqual(rcpt.get('task_id'), 'tw1')
        self.assertEqual(rcpt.get('status'), 'READY')
        self.assertEqual(rcpt.get('worker_sha'), sha1.lower())
        self.assertEqual(rcpt.get('base_sha'), base.lower())

        lease = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease['status'], 'IDLE')
        self.assertNotIn('base_sha', lease)
        self.assertNotIn('branch', lease)

        # Rework run on the same slot prepared again with >30 changed files truncates path list.
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', sha1, '--ticket', 'T1', '--reserve', '--force-reset-unpromoted').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw2', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        for i in range(33):
            with open(os.path.join(w1, f'bulk_{i:02d}.txt'), 'w', encoding='utf-8') as f:
                f.write(f'{i}\n')
        git(w1, 'add', '-A')
        git(w1, 'commit', '-m', 'feat: bulk files')
        sha2 = git(w1, 'rev-parse', 'HEAD')
        r2 = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw2', '--worker-sha', sha2)
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn('bulk_00.txt', r2.stdout)
        self.assertIn('bulk_29.txt', r2.stdout)
        self.assertNotIn('bulk_30.txt', r2.stdout)
        self.assertIn('3', r2.stdout.splitlines()[-1])

    def test_receipt_refuse_cases_leave_state_unchanged(self):
        repo = make_team_repo(self.tmp, name='rcptrefuse')
        base0 = git(repo, 'rev-parse', 'HEAD')
        with open(os.path.join(repo, 'app.py'), 'a', encoding='utf-8') as f:
            f.write('# second base\n')
        git(repo, 'add', 'app.py')
        git(repo, 'commit', '-m', 'chore: advance base')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T1', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        with open(os.path.join(w1, 'work.py'), 'w', encoding='utf-8') as f:
            f.write('X = 1\n')
        git(w1, 'add', 'work.py')
        git(w1, 'commit', '-m', 'feat: work')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        q_path = os.path.join(sdir, 'QUEUE.json')
        l_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')

        def assert_refused(slot, spath, tid, sha, expect_fail, expect_absent=()):
            with open(q_path, 'rb') as f:
                q_before = f.read()
            with open(l_path, 'rb') as f:
                l_before = f.read()
            head_before = git(spath, 'rev-parse', 'HEAD')
            r = run_py(SLOTS_PY, '--repo', repo, 'receipt', slot, '--task-id', tid, '--worker-sha', sha)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertNotIn('Traceback', r.stdout + r.stderr)
            self.assertIn(expect_fail, r.stdout)
            for tok in expect_absent:
                self.assertNotIn(tok, r.stdout)
            last_line = [ln for ln in r.stdout.splitlines() if ln.strip()][-1]
            self.assertIn('cp.py event RECEIPT', last_line)
            with open(q_path, 'rb') as f:
                self.assertEqual(f.read(), q_before)
            with open(l_path, 'rb') as f:
                self.assertEqual(f.read(), l_before)
            self.assertEqual(git(spath, 'rev-parse', 'HEAD'), head_before)

        # 1. SHA that is not HEAD (checks 7 and 8 skipped when 3 fails)
        assert_refused('w1', w1, 'tw1', base, 'FAIL head:', expect_absent=('ok base', 'FAIL base:', 'ok generated', 'FAIL generated:'))

        # 2. SHA that git does not know (40 zeros)
        assert_refused('w1', w1, 'tw1', '0' * 40, 'FAIL head:', expect_absent=('ok base', 'FAIL base:', 'ok generated', 'FAIL generated:'))

        # 3. Detached HEAD
        git(w1, 'checkout', '--detach', sha1)
        assert_refused('w1', w1, 'tw1', sha1, 'FAIL branch:')
        git(w1, 'checkout', 'slot/w1')

        # 4. Untracked file in slot
        slot_tmp = os.path.join(w1, 'untracked_slot.tmp')
        with open(slot_tmp, 'w', encoding='utf-8') as f:
            f.write('dirty\n')
        assert_refused('w1', w1, 'tw1', sha1, 'FAIL slot clean:')
        os.remove(slot_tmp)

        # 5. Untracked file in primary checkout
        prim_tmp = os.path.join(repo, 'untracked_primary.tmp')
        with open(prim_tmp, 'w', encoding='utf-8') as f:
            f.write('dirty\n')
        assert_refused('w1', w1, 'tw1', sha1, 'FAIL primary clean:')
        os.remove(prim_tmp)

        # 6. Changed path matching generated_globs on a worker slot
        with open(os.path.join(w1, 'manifest.gen.txt'), 'w', encoding='utf-8') as f:
            f.write('generated\n')
        git(w1, 'add', 'manifest.gen.txt')
        git(w1, 'commit', '-m', 'chore: touch generated')
        sha_gen = git(w1, 'rev-parse', 'HEAD')
        assert_refused('w1', w1, 'tw1', sha_gen, 'FAIL generated:')
        git(w1, 'reset', '--hard', sha1)

        # 7. No new commit (HEAD == base_sha)
        git(w1, 'reset', '--hard', base)
        assert_refused('w1', w1, 'tw1', base, 'FAIL base:')

        # 8. Branch reset to a commit that does not descend from base
        git(w1, 'reset', '--hard', base0)
        assert_refused('w1', w1, 'tw1', base0, 'FAIL base:')
        git(w1, 'reset', '--hard', sha1)

        # 9. Lease bound to another task_id (stops at check 1)
        assert_refused('w1', w1, 'other-task', sha1, 'FAIL lease:', expect_absent=('ok dispatch', 'FAIL dispatch:'))

        # 10. IDLE lease (stops at check 1)
        assert_refused('w2', w2, 'tw1', base, 'FAIL lease:', expect_absent=('ok dispatch', 'FAIL dispatch:'))

        # 11. Later DISPATCH with the same task_id on another slot (stops at check 2)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        assert_refused('w1', w1, 'tw1', sha1, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # 12. DISPATCH whose role is evidence (stops at check 2)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w2', 'status=IDLE').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T3', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=ev1', 'role=evidence', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        with open(os.path.join(w2, 'ev.txt'), 'w', encoding='utf-8') as f:
            f.write('evidence\n')
        git(w2, 'add', 'ev.txt')
        git(w2, 'commit', '-m', 'chore: evidence commit')
        sha_ev = git(w2, 'rev-parse', 'HEAD')
        assert_refused('w2', w2, 'ev1', sha_ev, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # 13. DISPATCH with read_only:=true is refused at dispatch check
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=ev1', 'role=implementation', 'read_only:=true', 'model=openai/gpt-pro', 'slot=w2').returncode, 0)
        assert_refused('w2', w2, 'ev1', sha_ev, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # Pre-check error (unknown slot) fails like prepare (exit 2, not a check failure)
        r_unk = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'no_such_slot', '--task-id', 'tw1', '--worker-sha', sha1)
        self.assertEqual(r_unk.returncode, 2)
        self.assertIn('not in configured slots', r_unk.stderr)

    def test_receipt_staging_merge_generated_and_pinned_lease(self):
        repo = make_team_repo(self.tmp, name='rcptstg')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        # Worker commit on w1 with a PINNED lease after DISPATCH -> accepted and stays PINNED
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw-pin', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=PINNED', 'reason=probe', 'release_on=owner verdict').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'mod.py'), 'w', encoding='utf-8') as f:
            f.write('M = 1\n')
        git(w1, 'add', 'mod.py')
        git(w1, 'commit', '-m', 'feat: mod')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        r_pin = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw-pin', '--worker-sha', sha1)
        self.assertEqual(r_pin.returncode, 0, r_pin.stdout + r_pin.stderr)
        pin_lease = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(pin_lease['status'], 'PINNED')
        self.assertEqual(pin_lease['base_sha'], base)
        self.assertEqual(pin_lease['branch'], 'slot/w1')

        # Staging slot: merge commit + generated_globs path accepted, commit count matches rev-list --count base..HEAD
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'staging', '--base', base, '--ticket', 'WAVE', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=tw-wave', 'role=integrator', 'model=openai/gpt-pro', 'slot=staging').returncode, 0)
        stg = os.path.join(repo, '.refinery', 'worktrees', 'staging')
        git(stg, 'merge', '--no-ff', '--no-commit', sha1)
        with open(os.path.join(stg, 'manifest.gen.txt'), 'w', encoding='utf-8') as f:
            f.write('regenerated on staging\n')
        git(stg, 'add', 'manifest.gen.txt')
        git(stg, 'commit', '-m', 'merge T1 with regenerated manifest')
        wave_sha = git(stg, 'rev-parse', 'HEAD')
        expected_commits = git(repo, 'rev-list', '--count', f'{base}..{wave_sha}')
        self.assertEqual(expected_commits, '2')

        r_stg = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'staging', '--task-id', 'tw-wave', '--worker-sha', wave_sha)
        self.assertEqual(r_stg.returncode, 0, r_stg.stdout + r_stg.stderr)
        self.assertIn('ok generated', r_stg.stdout)
        self.assertIn(f'commits={expected_commits}', r_stg.stdout)
        self.assertIn('manifest.gen.txt', r_stg.stdout)
        self.assertEqual(self._read_queue(sdir)['slots']['staging']['status'], 'IDLE')

    def test_receipt_lease_base_and_branch_ownership(self):
        repo = make_team_repo(self.tmp, name='rcptlease')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')
        q_path = os.path.join(sdir, 'QUEUE.json')

        # prepare --reserve writes base_sha and branch
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--branch', 'ticket/T1', '--reserve').returncode, 0)
        lease = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease.get('base_sha'), base)
        self.assertEqual(lease.get('branch'), 'ticket/T1')

        # cp.py set slot:w1 refuses base_sha and branch and changes nothing
        with open(q_path, 'rb') as f:
            q_before = f.read()
        for field in (f'base_sha={base}', 'branch=slot/w1'):
            r_bad = run_py(CP_PY, sdir, 'set', 'slot:w1', field)
            self.assertNotEqual(r_bad.returncode, 0)
            self.assertIn('prepare', r_bad.stderr)
            with open(q_path, 'rb') as f:
                self.assertEqual(f.read(), q_before)

        # cp.py set slot:w1 status=IDLE removes base_sha and branch
        self.assertEqual(run_py(CP_PY, sdir, 'set', 'slot:w1', 'status=IDLE').returncode, 0)
        lease_idle = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease_idle['status'], 'IDLE')
        self.assertNotIn('base_sha', lease_idle)
        self.assertNotIn('branch', lease_idle)

        # prepare without --reserve leaves IDLE without base_sha and branch
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base).returncode, 0)
        lease_nr = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease_nr['status'], 'IDLE')
        self.assertNotIn('base_sha', lease_nr)
        self.assertNotIn('branch', lease_nr)

        # Failed prepare removes base_sha and branch (even if previously present on IDLE)
        q = self._read_queue(sdir)
        q['slots']['w1']['base_sha'] = base
        q['slots']['w1']['branch'] = 'slot/w1'
        with open(q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        dirty_f = os.path.join(w1, 'dirty.txt')
        with open(dirty_f, 'w', encoding='utf-8') as f:
            f.write('dirty\n')
        r_fail = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T2', '--reserve')
        self.assertNotEqual(r_fail.returncode, 0)
        lease_fail = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease_fail['status'], 'IDLE')
        self.assertNotIn('base_sha', lease_fail)
        self.assertNotIn('branch', lease_fail)
        os.remove(dirty_f)

    def test_receipt_cp_event_receipt_still_records_and_releases(self):
        repo = make_team_repo(self.tmp, name='rcptcp')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'c.py'), 'w', encoding='utf-8') as f:
            f.write('C = 1\n')
        git(w1, 'add', 'c.py')
        git(w1, 'commit', '-m', 'feat: c')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        r = run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('slot w1: IDLE', r.stdout)
        lease = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease['status'], 'IDLE')
        self.assertNotIn('base_sha', lease)
        self.assertNotIn('branch', lease)
        rcpt = [row for row in self._read_ledger(sdir) if row.get('event') == 'RECEIPT'][-1]
        self.assertEqual(rcpt['ticket'], 'T1')
        self.assertEqual(rcpt['task_id'], 'tw1')
        self.assertEqual(rcpt['status'], 'READY')
        self.assertEqual(rcpt['worker_sha'], sha1)

    def test_receipt_refuses_moved_generated_gitlink_under_ignore_submodules(self):
        repo = make_team_repo(self.tmp, name='rcptgitlink')
        os.makedirs(os.path.join(repo, 'manifest.gen.txt'))
        git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{"1" * 40},manifest.gen.txt')
        git(repo, 'commit', '-m', 'chore: add gitlink at generated path')
        git(repo, 'config', 'diff.ignoreSubmodules', 'all')

        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'add', 'T1', f'base_sha={base}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=openai/gpt-pro', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        git(w1, 'update-index', '--cacheinfo', f'160000,{"2" * 40},manifest.gen.txt')
        git(w1, 'commit', '-m', 'chore: move gitlink at generated path')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        q_path = os.path.join(sdir, 'QUEUE.json')
        l_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        with open(q_path, 'rb') as f:
            q_before = f.read()
        with open(l_path, 'rb') as f:
            l_before = f.read()

        r = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('FAIL generated:', r.stdout)
        for name in ('lease', 'dispatch', 'head', 'branch', 'slot clean', 'primary clean', 'base'):
            self.assertIn(f'ok {name}', r.stdout)
        with open(q_path, 'rb') as f:
            self.assertEqual(f.read(), q_before)
        with open(l_path, 'rb') as f:
            self.assertEqual(f.read(), l_before)


if __name__ == '__main__':
    unittest.main()
