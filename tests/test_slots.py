#!/usr/bin/env python3
"""Unit tests for slots.py and check.py (prepare, isolated gate, CAS promote, waves, reconcile, lock)."""
import json
import os
from pathlib import Path
import re
import shlex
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
REF_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery', 'scripts')
INIT_SCRIPTS = os.path.join(REPO_ROOT, 'skills', 'refinery-init', 'scripts')
CP_PY = os.path.join(REF_SCRIPTS, 'cp.py')
SLOTS_PY = os.path.join(REF_SCRIPTS, 'slots.py')
CHECK_PY = os.path.join(REF_SCRIPTS, 'check.py')
FLOW_PY = os.path.join(REF_SCRIPTS, 'flow.py')
RENDER_PY = os.path.join(INIT_SCRIPTS, 'render.py')
DISCOVER_PY = os.path.join(INIT_SCRIPTS, 'discover.py')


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


def repo_argument(repo):
    primary = os.path.realpath(repo)
    return f'"{primary}"' if os.name == 'nt' else shlex.quote(primary)


def baseline_warning(repo, head=None):
    head = head or git(repo, 'rev-parse', 'HEAD')
    return ("No passing gate receipt for the integration head's tree under the current settings. "
            'The settings may have changed or the integration branch may have moved outside the kit since the last gate, '
            'or the tree may never have been gated. Review briefs will give the base test count as unknown for this tree. '
            f'The Lead decides whether to run `slots.py --repo {repo_argument(repo)} gate '
            f'--candidate {head} --base {head} --ticket BASELINE`. '
            'If the gate selects its checks from the base..candidate diff, a run with one commit as both checks little: '
            'name a base that covers what must be checked.')


def make_team_repo(parent_dir, name='demo', integration_branch='main', gate_cmd=None, gate_regex=None,
                   worktrees_dir='.refinery/worktrees', post_prepare=None, count_regex=r'^Ran ([0-9]+) tests? in '):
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
        'gate_count_regex': count_regex,
        'gate_definition_globs': ['test_app.py'],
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
        use_roster(self, self.tmp)

    def _bootstrap_and_start(self, repo, harness='t3-code', lead_model='m21'):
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

    def test_check_reports_usable_slots_and_compares_leases_with_git(self):
        repo = os.path.realpath(make_team_repo(self.tmp, name='repo with spaces'))
        sdir = self._bootstrap_and_start(repo)
        w1, w2 = (os.path.join(repo, '.refinery', 'worktrees', slot) for slot in ('w1', 'w2'))

        def check(code=0):
            result = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return json.loads(result.stdout)

        initial = check()
        self.assertEqual(initial['usable_slots'], ['w1', 'w2'])
        self.assertEqual(initial['warnings'], [baseline_warning(repo)])
        summary = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(summary.returncode, 0, summary.stdout + summary.stderr)
        self.assertTrue(summary.stdout.splitlines()[0].endswith(' errors=0 warnings=1 usable_slots=2'))

        reserved = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', 'main', '--ticket', 'first', '--reserve')
        self.assertEqual(reserved.returncode, 0, reserved.stdout + reserved.stderr)
        queue_path = Path(sdir, 'QUEUE.json')
        queue = self._read_queue(sdir)
        queue['slots']['w2'] = {'status': 'PINNED', 'ticket_id': 'second'}
        queue_path.write_text(json.dumps(queue), encoding='utf-8')
        blocked = check()
        self.assertEqual(blocked['usable_slots'], [])
        capacity, receipt = blocked['warnings']
        self.assertEqual(receipt, baseline_warning(repo))
        for part in (
            "w1 (status='IN_PROGRESS', ticket='first')", "w2 (status='PINNED', ticket='second')",
            'No change can start until a slot is free', "confirm that the slot's work is finished",
            'look at the commits it holds', f'slots.py --repo {repo_argument(repo)} release <slot> --reason TEXT',
        ):
            self.assertIn(part, capacity)

        released = run_py(SLOTS_PY, '--repo', repo, 'release', 'w2', '--reason', 'fixture')
        self.assertEqual(released.returncode, 0, released.stdout + released.stderr)
        reserved = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', 'main', '--ticket', 'second', '--reserve')
        self.assertEqual(reserved.returncode, 0, reserved.stdout + reserved.stderr)
        git(w1, 'checkout', '--detach')
        git(repo, 'branch', '-D', 'slot/w1')
        git(w2, 'switch', '-c', 'switched')
        missing_branch, wrong_branch, still_blocked, receipt = check()['warnings']
        self.assertIn("leases branch 'slot/w1', which does not exist in Git", missing_branch)
        self.assertIn("checked out 'switched' instead of the leased branch 'slot/w2'", wrong_branch)
        expected_capacity = capacity.replace("w2 (status='PINNED'", "w2 (status='IN_PROGRESS'")
        self.assertEqual((still_blocked, receipt), (expected_capacity, baseline_warning(repo)))

        git(w2, 'checkout', '--detach')
        self.assertIn("has a detached HEAD instead of the leased branch 'slot/w2'", check()['warnings'][1])
        os.rename(w2, w2 + '-moved')
        unavailable = check(2)
        self.assertEqual(unavailable['errors'], [f"configured slot 'w2' missing or unregistered at {w2}; run slots.py init"])
        self.assertEqual(unavailable['warnings'], [missing_branch, expected_capacity, baseline_warning(repo)])

    def test_check_warns_when_integration_head_has_no_gate_receipt(self):
        repo = make_team_repo(self.tmp, name='baseline with spaces')
        init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        state = Path(repo, '.refinery', 'state')
        head = git(repo, 'rev-parse', 'HEAD')

        def snapshot():
            return {path.relative_to(state): path.read_bytes() if path.is_file() else None
                    for path in state.rglob('*') if path != state / '.cp.lock'}

        def warnings():
            before = snapshot()
            result = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
            self.assertEqual((result.returncode, result.stderr), (0, ''), result.stdout + result.stderr)
            self.assertEqual(snapshot(), before)
            return json.loads(result.stdout)['warnings']

        self.assertEqual(warnings(), [baseline_warning(repo, head)])
        gate = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'BASELINE')
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
        self.assertEqual(warnings(), [])
        git(repo, 'commit', '--allow-empty', '-m', 'Reuse the gated tree')
        self.assertEqual(warnings(), [])

        cfg_path = Path(repo, '.refinery', 'config.json')
        cfg = json.loads(cfg_path.read_bytes())
        cfg['checks']['fast_cmd'] += ' -q'
        cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
        git(repo, 'commit', '-am', 'Change the trusted config')
        self.assertEqual(warnings(), [baseline_warning(repo)])

    def test_check_warns_on_placeholder_commands_and_summarizes_unmanaged_worktrees(self):
        repo = make_team_repo(self.tmp)
        init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        cfg_path = Path(repo, '.refinery', 'config.json')
        cfg = json.loads(cfg_path.read_bytes())
        cfg['checks'].update(fast_cmd='make <check-id> <check-id> <1skip>', gate_cmd=['make', '<gate_2>', '<\uac80\uc0ac>'])
        cfg_path.write_text(json.dumps(cfg), encoding='utf-8')
        git(repo, 'commit', '-am', 'Set placeholder-shaped commands')

        detached = os.path.realpath(os.path.join(self.tmp, 'external detached'))
        named = os.path.realpath(os.path.join(self.tmp, 'external named'))
        git(repo, 'worktree', 'add', '--detach', detached)
        git(repo, 'worktree', 'add', '-b', 'external', named)
        for mode in ('--strict', '--bootstrap'):
            with self.subTest(mode=mode):
                result = run_py(CHECK_PY, '--repo', repo, mode, '--json')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                placeholders = [w for w in report['warnings'] if 'substitutes nothing' in w]
                self.assertEqual(len(placeholders), 3, report)
                for key, word in (('fast_cmd', '<check-id>'), ('gate_cmd', '<gate_2>'), ('gate_cmd', '<\uac80\uc0ac>')):
                    self.assertTrue(any(f'checks.{key}' in w and word in w and 'as written' in w
                                        for w in placeholders), placeholders)
                if mode == '--strict':
                    self.assertEqual([w for w in report['warnings'] if w not in placeholders],
                                     ['2 unmanaged worktrees detected. The kit leaves them alone. Use --json to list them.',
                                      baseline_warning(repo)])
                    self.assertCountEqual(report['unmanaged_worktrees'],
                                          [{'path': detached, 'branch': 'detached'}, {'path': named, 'branch': 'external'}])
                else:
                    self.assertEqual(report['warnings'], placeholders)

    def test_check_handles_absent_runtime_and_queue_slots(self):
        repo = os.path.realpath(make_team_repo(self.tmp))
        state = Path(repo, '.refinery', 'state')
        result = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        uninitialized = json.loads(result.stdout)
        self.assertIn(f'missing runtime {state / "QUEUE.json"}; run slots.py init', uninitialized['errors'])
        self.assertEqual(uninitialized['warnings'], [])
        self.assertEqual(uninitialized['usable_slots'], [])
        self.assertFalse(state.exists())

        sdir = self._bootstrap_and_start(repo)
        queue_path = Path(sdir, 'QUEUE.json')
        queue = self._read_queue(sdir)
        del queue['slots']['w2']
        queue['slots']['outside'] = {'status': 'IDLE', 'branch': 'does-not-exist'}
        queue_path.write_text(json.dumps(queue), encoding='utf-8')
        result = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report['usable_slots'], ['w1', 'w2'])
        self.assertEqual(report['warnings'], [baseline_warning(repo)])

        contract_path = Path(self.tmp, 'start.json')
        contract_path.write_text(json.dumps({
            'change': 'T1', 'goal': 'Update the module.', 'scope': ['app.py'], 'tests': [],
            'criteria': [{'id': 'R1', 'by': 'review', 'text': 'Review the change.'}],
        }), encoding='utf-8')
        plan = run_py(FLOW_PY, '--repo', repo, 'plan', str(contract_path))
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        queue['slots']['W1'] = queue['slots'].pop('w1')
        queue_path.write_text(json.dumps(queue), encoding='utf-8')
        result = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['usable_slots'], ['w2'])
        for slot, refusal in (('outside', 'not in configured worker slots'), ('w1', 'case-colliding slot'), ('w2', None)):
            start = run_py(FLOW_PY, '--repo', repo, 'start', 'T1', '--slot', slot, '--base', 'main', '--self')
            self.assertEqual(start.returncode, 2 if refusal else 0, start.stdout + start.stderr)
            if refusal:
                self.assertIn(refusal, start.stderr)

    def test_promote_refuses_unreviewed_base_commits(self):
        repo = make_team_repo(self.tmp)
        sdir = self._bootstrap_and_start(repo)
        head = git(repo, 'rev-parse', 'HEAD')
        tree = git(repo, 'rev-parse', 'HEAD^{tree}')
        outside = []
        for i in range(6):
            parent = outside[-1] if outside else head
            outside.append(git(repo, 'commit-tree', tree, '-p', parent, '-m', f'unowned {i + 1}'))
        sha = self._approve_t1(repo, sdir, outside[-1])
        merge_tree = git(repo, 'merge-tree', '--write-tree', head, sha)
        merge = git(repo, 'commit-tree', merge_tree, '-p', head, '-p', sha, '-m', 'merge T1')
        gate = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha, '--base', head, '--ticket', 'T1')
        self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)

        # A later flow start using the same ticket cannot move the base of the earlier approval.
        cpath = os.path.join(self.tmp, 't1.json')
        with open(cpath, 'w', encoding='utf-8') as f:
            json.dump({'change': 'T1', 'goal': 'Update the module.', 'scope': ['mod1.py'], 'tests': [],
                       'criteria': [{'id': 'R1', 'by': 'review', 'text': 'mod1.py is updated.'}]}, f)
        for args in (('plan', cpath), ('start', 'T1', '--slot', 'w2', '--base', head, '--model', 'm21')):
            r = run_py(FLOW_PY, '--repo', repo, *args)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        refs = git(repo, 'for-each-ref', '--format=%(refname) %(objectname)')
        cases = ((merge, ('--tickets', f'T1={sha}', '--dry-run')), (sha, ('--ticket', 'T1')))
        for candidate, args in cases:
            with self.subTest(candidate=candidate):
                r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', candidate,
                           '--expected-head', head, *args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                total = 7 if candidate == merge else 6
                self.assertIn(f'{total} commits outside every named reviewed range,', r.stderr)
                match = re.search(r'including 6 unverified wave commits \(([^)]+)\)', r.stderr)
                self.assertIsNotNone(match, r.stderr)
                shown = match.group(1).split(', ')
                self.assertEqual(len(set(shown)), 5)
                self.assertTrue(set(shown).issubset({commit[:12] for commit in outside}), shown)
                self.assertIn('Name the changes they belong to in the same land, or land those first.', r.stderr)
                self.assertEqual(git(repo, 'for-each-ref', '--format=%(refname) %(objectname)'), refs)
                self.assertEqual(git(repo, 'rev-parse', 'HEAD'), head)
                self.assertTrue(set(outside).isdisjoint(git(repo, 'rev-list', 'main').splitlines()))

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
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'release', 'w1', '--reason', 'manual release').returncode, 0)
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

    def test_drop_staging_slot_init_check_and_legacy_compat(self):
        # 1) Fresh repository: slots.py init creates only worker_slots, no staging worktree or lease, and check --strict passes with a baseline warning.
        repo = make_team_repo(self.tmp, name='freshdemo')
        with open(os.path.join(repo, '.refinery', 'config.json'), encoding='utf-8') as f:
            cfg = json.load(f)
        self.assertNotIn('staging_slot', cfg)

        r_init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
        self.assertIn('slots=w1,w2 created=w1,w2', r_init.stdout)
        self.assertNotIn('staging', r_init.stdout)

        wt_root = os.path.join(repo, '.refinery', 'worktrees')
        self.assertEqual(sorted(os.listdir(wt_root)), ['w1', 'w2'])
        self.assertFalse(os.path.exists(os.path.join(wt_root, 'staging')))
        branches = git(repo, 'branch', '--format=%(refname:short)').splitlines()
        self.assertNotIn('slot/staging', branches)
        self.assertIn('slot/w1', branches)
        self.assertIn('slot/w2', branches)

        sdir = os.path.join(repo, '.refinery', 'state')
        q = self._read_queue(sdir)
        self.assertEqual(sorted(q['slots'].keys()), ['w1', 'w2'])

        r_chk = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_chk.returncode, 0, r_chk.stdout + r_chk.stderr)
        chk = json.loads(r_chk.stdout)
        self.assertTrue(chk['ok'])
        self.assertEqual(chk['errors'], [])
        self.assertEqual(chk['warnings'], [baseline_warning(repo)])

        base = git(repo, 'rev-parse', 'HEAD')
        for cmd in (
            ('prepare', 'staging', '--base', base, '--ticket', 'T1', '--reserve'),
            ('release', 'staging', '--reason', 'nope'),
            ('receipt', 'staging', '--task-id', 't1', '--worker-sha', base),
        ):
            r_ref = run_py(SLOTS_PY, '--repo', repo, *cmd)
            self.assertNotEqual(r_ref.returncode, 0, cmd)
            self.assertIn('not in configured slots', r_ref.stderr)

        # 2) Legacy 2.0.x / 3.0.0 repo with staging_slot in config.json AND an existing staging worktree:
        #    slots.py init leaves the staging worktree untouched and does not lease it; check.py --strict passes with unmanaged-worktree and baseline warnings.
        legacy = make_team_repo(self.tmp, name='legacystaging')
        lcfg_path = os.path.join(legacy, '.refinery', 'config.json')
        with open(lcfg_path, encoding='utf-8') as f:
            lcfg = json.load(f)
        lcfg['staging_slot'] = 'staging'
        with open(lcfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(lcfg, f, indent=2)
            f.write('\n')
        git(legacy, 'add', '.refinery/config.json')
        git(legacy, 'commit', '-m', 'chore: legacy config with staging_slot')

        stg_dir = os.path.join(legacy, '.refinery', 'worktrees', 'staging')
        os.makedirs(os.path.dirname(stg_dir), exist_ok=True)
        git(legacy, 'worktree', 'add', '-b', 'slot/staging', stg_dir, 'HEAD')
        with open(os.path.join(stg_dir, 'legacy_commit.txt'), 'w', encoding='utf-8') as f:
            f.write('from older version\n')
        git(stg_dir, 'add', 'legacy_commit.txt')
        git(stg_dir, 'commit', '-m', 'legacy staging commit')
        stg_head_before = git(stg_dir, 'rev-parse', 'HEAD')
        untracked = os.path.join(stg_dir, 'local_notes.txt')
        with open(untracked, 'w', encoding='utf-8') as f:
            f.write('keep untouched\n')

        r_linit = run_py(SLOTS_PY, '--repo', legacy, 'init')
        self.assertEqual(r_linit.returncode, 0, r_linit.stdout + r_linit.stderr)
        self.assertIn('slots=w1,w2', r_linit.stdout)
        self.assertEqual(git(stg_dir, 'rev-parse', 'HEAD'), stg_head_before)
        self.assertEqual(git(stg_dir, 'rev-parse', '--abbrev-ref', 'HEAD'), 'slot/staging')
        with open(untracked, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep untouched\n')

        lsdir = os.path.join(legacy, '.refinery', 'state')
        lq = self._read_queue(lsdir)
        self.assertEqual(sorted(lq['slots'].keys()), ['w1', 'w2'])

        r_lchk = run_py(CHECK_PY, '--repo', legacy, '--strict', '--json')
        self.assertEqual(r_lchk.returncode, 0, r_lchk.stdout + r_lchk.stderr)
        lchk = json.loads(r_lchk.stdout)
        self.assertTrue(lchk['ok'])
        self.assertEqual(lchk['errors'], [])
        self.assertEqual(lchk['warnings'], [
            '1 unmanaged worktree detected. The kit leaves them alone. Use --json to list them.',
            baseline_warning(legacy),
        ])
        self.assertEqual(lchk['unmanaged_worktrees'], [{'path': os.path.realpath(stg_dir), 'branch': 'slot/staging'}])
        self.assertEqual(git(stg_dir, 'rev-parse', 'HEAD'), stg_head_before)
        with open(untracked, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep untouched\n')

        # Legacy QUEUE.json that also holds a staging entry still passes check.py --strict and slots.py init leaves it untouched.
        lq['slots']['staging'] = {'status': 'IDLE', 'ticket_id': None, 'reason': 'init'}
        with open(os.path.join(lsdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(lq, f, indent=2)
        self.assertEqual(run_py(SLOTS_PY, '--repo', legacy, 'init').returncode, 0)
        r_lchk2 = run_py(CHECK_PY, '--repo', legacy, '--strict', '--json')
        self.assertEqual(r_lchk2.returncode, 0, r_lchk2.stdout + r_lchk2.stderr)
        self.assertTrue(json.loads(r_lchk2.stdout)['ok'])

        # 3) Legacy config whose staging_slot collides with a worker slot is ignored rather than failing configured_slots.
        lcfg['staging_slot'] = 'W1'
        with open(lcfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(lcfg, f, indent=2)
            f.write('\n')
        git(legacy, 'add', '.refinery/config.json')
        git(legacy, 'commit', '-m', 'chore: staging_slot ignored even if colliding')
        r_lchk3 = run_py(CHECK_PY, '--repo', legacy, '--strict', '--json')
        self.assertEqual(r_lchk3.returncode, 0, r_lchk3.stdout + r_lchk3.stderr)
        self.assertTrue(json.loads(r_lchk3.stdout)['ok'])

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

    def test_gate_requires_a_count_pattern(self):
        repo = make_team_repo(self.tmp, gate_cmd='python -B gate_output.py')
        sdir = self._bootstrap_and_start(repo)
        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['checks'].pop('gate_count_regex', None)
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f)
        git(repo, 'commit', '-am', 'Keep the count key absent')
        base = git(repo, 'rev-parse', 'HEAD')
        count_error = 'test count unknown: set checks.gate_count_regex'
        for label, script, code, regex_matched, reasons in (
            ('zero last', "print('Ran 1 test in 0s\\nOK'); print('Ran 0 tests in 0s', file=sys.stderr); print('noise\\n'*21, file=sys.stderr)",
             0, True, count_error),
            ('positive last', "print('Ran 0 tests in 0s\\nRan 1 test in 0s\\nOK')",
             0, True, count_error),
            ('no summary', "print('prefix Ran 0 tests in 0s\\nRan 0 tests without timing\\nOK')",
             0, True, count_error),
            ('exit and regex failure', "print('Ran 0 tests in 0s\\nNO TESTS RAN'); sys.exit(5)",
             5, False, "exit_code=5; gate_success_regex '\\\\bOK\\\\b' not matched; " + count_error),
        ):
            with self.subTest(label=label):
                with open(os.path.join(repo, 'gate_output.py'), 'w', encoding='utf-8') as f:
                    f.write(f'import sys\n{script}\n')
                git(repo, 'add', 'gate_output.py')
                git(repo, 'commit', '-m', label)
                sha = git(repo, 'rev-parse', 'HEAD')
                r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha, '--base', base, '--ticket', 'T1')
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(f'({reasons}); recorded at ', r.stderr)
                path = r.stderr.strip().split('recorded at ', 1)[1]
                with open(path, encoding='utf-8') as f:
                    receipt = json.load(f)
                self.assertEqual(receipt['exit_code'], code)
                self.assertIs(receipt['regex_matched'], regex_matched)
                self.assertIsNone(receipt['test_count'])
                self.assertEqual(receipt['test_count_error'], count_error)
                self.assertNotIn('unittest_zero_tests', receipt)
                self.assertTrue(os.path.samefile(os.path.dirname(path), os.path.join(sdir, 'gates')))

        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha, '--base', 'bad-base', '--ticket', 'T1')
        self.assertNotEqual(r.returncode, 0)
        with open(path, encoding='utf-8') as f:
            provisional = json.load(f)
        self.assertIsNone(provisional['test_count'])
        self.assertEqual(provisional['setup_error'], 'gate in progress or aborted')

    def test_gate_configured_counts_and_receipt_refusal(self):
        from unittest import mock

        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _gate as ref_gate
        finally:
            sys.path.remove(REF_SCRIPTS)
        repo = make_team_repo(self.tmp, gate_cmd='python -B gate_output.py')
        sdir = self._bootstrap_and_start(repo)
        sha = git(repo, 'rev-parse', 'HEAD')
        cfg, cfg_sha, gov_ref = ref_gate.load_trusted_governance(repo)
        checks = cfg['checks']
        capture = r'^Passed: (.*)$'
        no_capture = r'^PASS \w+$'
        for pattern, out, err, exit_code, timed_out, expected, reasons in (
            (capture, 'Ran 0 tests in 0s\nPassed: 0\nOK', 'Passed: 2', 0, False, 2, []),
            (no_capture, 'PASS first\nSKIP second\nOK', 'PASS third', 0, False, 2, []),
            (capture, 'Ran 1 test in 0s\nOK', '', 0, False, None, ['no test count was found']),
            (capture, 'Passed: 0\nOK', '', 0, False, 0, ['no tests ran']),
            (no_capture, 'SKIP\nOK', '', 0, False, 0, ['no tests ran']),
            (capture, 'Passed: 2\nOK', 'Passed: invalid', 0, False, None, ['non-negative integer']),
            (capture, 'Passed: -2\nOK', '', 0, False, None, ['non-negative integer']),
            ('(', 'OK', '', 0, False, None, ['invalid checks.gate_count_regex']),
            ('(a)(b)', 'OK', '', 0, False, None, ['checks.gate_count_regex must have at most one capture group']),
            (no_capture, 'SKIP', '', 5, False, 0, ['exit_code=5', 'gate_success_regex', 'no tests ran']),
            (capture, 'Passed: 3\nOK', '', 124, True, 3, ['timed_out', 'exit_code=124']),
            (None, 'OK', '', 0, False, None, ['test count unknown: set checks.gate_count_regex']),
        ):
            with self.subTest(pattern=pattern, out=out, err=err):
                checks['gate_count_regex'] = pattern
                with mock.patch.object(ref_gate, 'load_trusted_governance', return_value=(cfg, cfg_sha, gov_ref)), \
                        mock.patch.object(ref_gate, 'run_managed_process', return_value=(exit_code, out, err, timed_out)):
                    result = ref_gate.execute_gate(repo, None, sha, sha, ticket='T1')
                self.assertEqual(result['passed'], not reasons, result['reasons'])
                self.assertEqual(len(result['reasons']), len(reasons), result['reasons'])
                for reason, expected_reason in zip(result['reasons'], reasons):
                    self.assertIn(expected_reason, reason)
                record = result['record']
                self.assertEqual(record['test_count'], expected)
                self.assertEqual(record['exit_code'], exit_code)
                self.assertIs(record['regex_matched'], 'OK' in out)
                _, refused = ref_gate.check_gate_receipt(sdir, record['tree_sha'], cfg_sha, record['cmd_sha'])
                self.assertEqual(refused is None, not reasons, refused)

        checks['gate_count_regex'] = '('
        with mock.patch.object(ref_gate, 'load_trusted_governance', return_value=(cfg, cfg_sha, gov_ref)), \
                mock.patch.object(ref_gate, 'run_managed_process', side_effect=FileNotFoundError('gate fixture')):
            result = ref_gate.execute_gate(repo, None, sha, sha, ticket='T1')
        self.assertEqual(result['reasons'], ['gate process launch failed: gate fixture'])
        self.assertIsNone(result['record']['test_count'])
        self.assertNotIn('test_count_error', result['record'])

    def test_gate_count_digest_matches_base_when_unset(self):
        import hashlib

        sys.path.insert(0, REF_SCRIPTS)
        try:
            from _trust import compute_gate_cmd_sha
        finally:
            sys.path.remove(REF_SCRIPTS)
        checks = {'gate_cmd': 'run tests', 'gate_script': '.refinery/hooks/gate.py', 'gate_success_regex': '^OK$'}
        cfg = {'checks': checks}
        pp_sha, gs_sha = 'a' * 64, 'b' * 64
        base_payload = dict(checks, post_prepare_sha=pp_sha, gate_script_sha=gs_sha)
        base_sha = hashlib.sha256(json.dumps(base_payload, sort_keys=True).encode('utf-8')).hexdigest()
        self.assertEqual(compute_gate_cmd_sha(cfg, pp_sha, gs_sha), base_sha)
        checks['gate_count_regex'] = None
        self.assertEqual(compute_gate_cmd_sha(cfg, pp_sha, gs_sha), base_sha)
        checks['gate_count_regex'] = r'^Passed: ([0-9]+)$'
        self.assertNotEqual(compute_gate_cmd_sha(cfg, pp_sha, gs_sha), base_sha)

    def test_promote_guards_governance_consent_dirty_target_and_wave(self):
        repo = make_team_repo(self.tmp, name='wavedemo', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m21')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        # Ticket T1 in w1
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'mod1.py'), 'w', encoding='utf-8') as f:
            f.write('X = 1\n')
        git(w1, 'add', 'mod1.py')
        git(w1, 'commit', '-m', 'feat: mod1')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        # Ticket T2 in w2
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw2', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        with open(os.path.join(w2, 'mod2.py'), 'w', encoding='utf-8') as f:
            f.write('Y = 2\n')
        git(w2, 'add', 'mod2.py')
        git(w2, 'commit', '-m', 'feat: mod2')
        sha2 = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T2', 'task_id=tw2', 'status=READY', f'worker_sha={sha2}').returncode, 0)

        # Same-family APPROVED review on Full host (t3-code) MUST be refused immediately!
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1-same', 'role=review', 'model=m22', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1-same', 'status=APPROVED').returncode, 0)
        r_same = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1-same', f'candidate_sha={sha1}', 'verdict=APPROVED')
        self.assertNotEqual(r_same.returncode, 0)
        self.assertIn('family_independent=true', r_same.stderr)

        # Cross-family approvals for both T1 and T2
        for tid, sha, rtid in (('T1', sha1, 'r1-xf'), ('T2', sha2, 'r2-xf')):
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', f'ticket={tid}', f'task_id={rtid}', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha}').returncode, 0)
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', f'ticket={tid}', f'task_id={rtid}', 'status=APPROVED').returncode, 0)
            self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', f'ticket={tid}', f'task_id={rtid}', f'candidate_sha={sha}', 'verdict=APPROVED').returncode, 0)

        # Build clean --no-ff wave without a worktree (matching flow.py land)
        t1 = git(repo, 'merge-tree', '--write-tree', base, sha1).splitlines()[0]
        m1 = git(repo, 'commit-tree', t1, '-p', base, '-p', sha1, '-m', 'merge T1')
        t2 = git(repo, 'merge-tree', '--write-tree', m1, sha2).splitlines()[0]
        wave_sha = git(repo, 'commit-tree', t2, '-p', m1, '-p', sha2, '-m', 'merge T2')

        # Gate wave with exact T1=sha1,T2=sha2 map
        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', wave_sha, '--base', base, '--tickets', f'T1={sha1},T2={sha2}')
        self.assertEqual(r.returncode, 0, r.stderr)

        # Mismatched ticket map at promote (omitting T2) refused!
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('unverified wave commit', r.stderr)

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

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'TGOV', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TGOV', 'task_id=twg', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, '.refinery', 'profile.md'), 'a', encoding='utf-8') as f:
            f.write('\n- Updated rule\n')
        git(w1, 'add', '.refinery/profile.md')
        git(w1, 'commit', '-m', 'chore: update profile')
        gsha = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TGOV', 'task_id=twg', 'status=READY', f'worker_sha={gsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TGOV', 'task_id=rg', 'role=review', 'model=m01', 'slot=w1-readonly', f'review_sha={gsha}').returncode, 0)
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

    def test_consent_names_only_candidate_sha(self):
        # Promotion consent (promote-protected, governance-change) is given only through candidate_sha: an approving
        # USER_DECISION that names the SHA under another key gives none.
        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _review as ref_review  # noqa: E402
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)
        sha = 'd' * 40
        for action in ('promote-protected', 'governance-change'):
            for key in ('governance_sha', 'config_sha', 'post_prepare_sha', 'gate_script_sha'):
                rows = [{'event': 'USER_DECISION', key: sha, 'decision': 'APPROVE', 'action': action, 'what': 'owner'}]
                self.assertFalse(ref_review.has_user_decision(rows, sha, action), (action, key))
            rows = [{'event': 'USER_DECISION', 'candidate_sha': sha.upper(), 'decision': 'APPROVE', 'action': action, 'what': 'owner'}]
            self.assertTrue(ref_review.has_user_decision(rows, sha, action), action)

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

    def test_rework_invalidates_approval(self):
        repo = make_team_repo(self.tmp, name='waveextra')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')

        # T1 edits test_app.py (in gate_definition_globs)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'test_app.py'), 'a', encoding='utf-8') as f:
            f.write('# comment\n')
        git(w1, 'add', 'test_app.py')
        git(w1, 'commit', '-m', 'test: touch gate def')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)

        # Proper delegated cross-family review approves T1, then a subsequent REWORK invalidates it
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1a', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1a', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1a', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1b', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1b', 'status=REWORK').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1b', f'candidate_sha={sha1}', 'verdict=REWORK', 'class=test-gap').returncode, 0)
        r_inv = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertNotEqual(r_inv.returncode, 0)
        self.assertIn('not APPROVED', r_inv.stderr)

        # Re-approving T1 unblocks promotion
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1c', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1c', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1c', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)
        r_ok = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), sha1)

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
            'gate_count_regex': r'^GATE_ENV_AND_SDK_OK$',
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

    def test_v12_hardening_branch_allowlist_case_target_renames_negative_decision_and_gate_tamper(self):
        repo = make_team_repo(self.tmp, name='hardenv12', integration_branch='dev')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'refs/heads/dev')

        # Create an unrelated branch (like hw/dev) to verify promote --target refuses non-allowed branches
        git(repo, 'branch', 'hw/dev', base)

        # 1. prepare --branch refuses dev/main/arbitrary branch names
        for bad_br in ('dev', 'main', 'feature/foo'):
            r = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve', '--branch', bad_br)
            self.assertNotEqual(r.returncode, 0, f'should refuse --branch {bad_br}')

        # 2. Rename out of .refinery/ MUST be caught by --no-renames -z governance check
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'TREN', '--reserve', '--branch', 'ticket/TREN').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TREN', 'task_id=twr', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        git(w1, 'mv', '.refinery/review-checklist.md', 'moved-checklist.md')
        git(w1, 'commit', '-m', 'refactor: move checklist out of .refinery')
        rsha = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=TREN', 'task_id=twr', 'status=READY', f'worker_sha={rsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=TREN', 'task_id=rr', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={rsha}').returncode, 0)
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

    def test_gate_runs_without_tamper_snapshot(self):
        repo = make_team_repo(self.tmp, name='notamper')
        with open(os.path.join(repo, 'test_app.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import json, os, unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_writes_hook_and_ledger(self):\n'
                '        primary = os.environ["REFINERY_PRIMARY"]\n'
                '        hook = os.path.join(primary, ".git", "hooks", "post-checkout")\n'
                '        os.makedirs(os.path.dirname(hook), exist_ok=True)\n'
                '        with open(hook, "w", encoding="utf-8") as fp:\n'
                '            fp.write("#!/bin/sh\\nexit 0\\n")\n'
                '        ledger = os.path.join(primary, ".refinery", "state", "MERGE_LEDGER.jsonl")\n'
                '        with open(ledger, "a", encoding="utf-8", newline="\\n") as fp:\n'
                '            fp.write(json.dumps({"event": "REVIEW", "ticket": "T1", "verdict": "APPROVED"}) + "\\n")\n'
            )
        git(repo, 'add', 'test_app.py')
        git(repo, 'commit', '-m', 'test: write git hook and REVIEW ledger row during gate')
        sdir = self._bootstrap_and_start(repo)
        head = git(repo, 'rev-parse', 'HEAD')

        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T1')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        gate_json = r.stdout.strip().rsplit('result=', 1)[1]
        with open(gate_json, encoding='utf-8') as f:
            rec = json.load(f)
        self.assertNotIn('state_tampered', rec)
        self.assertNotIn('tampered_reasons', rec)
        self.assertEqual(rec['exit_code'], 0)
        self.assertTrue(rec['clean_before'])
        self.assertTrue(rec['tracked_clean_after'])

        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _gate as ref_gate  # noqa: E402
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)

        for removed in ('_hash_dir_tree', '_snapshot_integrity', '_diff_integrity', 'SENSITIVE_LEDGER_EVENTS'):
            self.assertFalse(hasattr(ref_gate, removed), removed)

        tree_sha, cfg_sha, cmd_sha = rec['tree_sha'], rec['config_sha'], rec['cmd_sha']
        _, err = ref_gate.check_gate_receipt(sdir, tree_sha, cfg_sha, cmd_sha)
        self.assertIsNone(err)

        # Non-snapshot refusals (e.g. modifying a tracked file during gate) still refuse and omit tamper fields.
        with open(os.path.join(repo, 'test_app.py'), 'w', encoding='utf-8') as f:
            f.write(
                'import unittest\n'
                'class T(unittest.TestCase):\n'
                '    def test_dirty_tracked(self):\n'
                '        with open("app.py", "a", encoding="utf-8") as fp:\n'
                '            fp.write("# dirty\\n")\n'
            )
        git(repo, 'add', 'test_app.py')
        git(repo, 'commit', '-m', 'test: dirty tracked file during gate')
        head2 = git(repo, 'rev-parse', 'HEAD')
        r_dirty = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head2, '--base', head2, '--ticket', 'T2')
        self.assertNotEqual(r_dirty.returncode, 0)
        self.assertIn('worktree tracked files modified during gate', r_dirty.stderr)
        dirty_json = r_dirty.stderr.strip().rsplit('recorded at ', 1)[1]
        with open(dirty_json, encoding='utf-8') as f:
            dirty_rec = json.load(f)
        self.assertNotIn('state_tampered', dirty_rec)
        self.assertNotIn('tampered_reasons', dirty_rec)
        self.assertFalse(dirty_rec['tracked_clean_after'])

    def test_gate_receipt_judged_without_state_tampered(self):
        # A tree-keyed receipt is judged on its other fields: state_tampered no longer refuses it, a failing field still does.
        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _gate as ref_gate  # noqa: E402
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)
        sdir = os.path.join(self.tmp, 'state')
        tree_sha, cfg_sha, cmd_sha = 'a' * 40, 'b' * 64, 'c' * 64
        path = ref_gate.gate_receipt_path(sdir, tree_sha, cfg_sha, cmd_sha)
        os.makedirs(os.path.dirname(path))
        passing = {'schema_version': 1, 'tree_sha': tree_sha, 'config_sha': cfg_sha, 'cmd_sha': cmd_sha, 'exit_code': 0,
                   'timed_out': False, 'setup_error': None, 'regex_matched': True, 'clean_before': True,
                   'tracked_clean_after': True, 'cleanup_error': None, 'test_count': 1}
        missing_count = {key: value for key, value in passing.items() if key != 'test_count'}
        for label, rec, accepted in (
            ('positive integer', passing, True),
            ('null', dict(passing, test_count=None), False),
            ('missing', missing_count, False),
            ('boolean', dict(passing, test_count=True), False),
            ('string', dict(passing, test_count='1'), False),
            ('float', dict(passing, test_count=1.0), False),
            ('zero', dict(passing, test_count=0), False),
            ('negative', dict(passing, test_count=-1), False),
            ('no unittest summary', dict(missing_count, unittest_zero_tests=None), False),
            ('positive unittest summary', dict(missing_count, unittest_zero_tests=False), False),
            ('zero unittest summary', dict(passing, unittest_zero_tests=True), False),
            ('count error', dict(passing, test_count_error='failed to count'), False),
            ('false', dict(passing, state_tampered=False, tampered_reasons=[]), True),
            ('true', dict(passing, state_tampered=True, tampered_reasons=['git/hooks']), True),
            ('true and failed', dict(passing, state_tampered=True, tampered_reasons=['git/hooks'], exit_code=1), False),
        ):
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(rec, f)
            gate_path, receipt, err = ref_gate.read_gate_receipt(sdir, tree_sha, cfg_sha, cmd_sha, require_pass=True)
            self.assertEqual(gate_path, path, label)
            self.assertEqual(err is None, accepted, (label, err))
            self.assertEqual(receipt, rec if accepted else None, label)
            self.assertEqual(ref_gate.read_gate_receipt(sdir, tree_sha, cfg_sha, cmd_sha, require_pass=False),
                             (path, rec, None), label)

    def test_cleanup_walk_never_follows_links(self):
        from unittest import mock

        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _fs as ref_fs  # noqa: E402
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)

        for removed in ('_strip_reparse_points', '_has_any_reparse', '_remove_plain_tree'):
            self.assertFalse(hasattr(ref_fs, removed), removed)

        def make_dir_link(link_path, target_dir):
            if os.name == 'nt':
                subprocess.run(['cmd', '/c', 'mklink', '/J', link_path, target_dir], check=True, capture_output=True)
            else:
                os.symlink(target_dir, link_path)

        gate_root = os.path.join(self.tmp, 'gate_root')
        os.makedirs(gate_root)
        gate_root = os.path.realpath(gate_root)

        outside_a = os.path.join(self.tmp, 'outside_a')
        os.makedirs(outside_a)
        keep_a = os.path.join(outside_a, 'keep_a.txt')
        with open(keep_a, 'w', encoding='utf-8') as f:
            f.write('keep-a\n')

        outside_b = os.path.join(self.tmp, 'outside_b')
        os.makedirs(os.path.join(outside_b, 'sub'))
        keep_b = os.path.join(outside_b, 'sub', 'keep_b.txt')
        with open(keep_b, 'w', encoding='utf-8') as f:
            f.write('keep-b\n')

        outside_root_target = os.path.join(self.tmp, 'outside_root_target')
        os.makedirs(outside_root_target)
        keep_root = os.path.join(outside_root_target, 'keep_root.txt')
        with open(keep_root, 'w', encoding='utf-8') as f:
            f.write('keep-root\n')

        outside_file = os.path.join(self.tmp, 'outside_file.txt')
        with open(outside_file, 'w', encoding='utf-8') as f:
            f.write('keep-file\n')

        # 1. Single-walk removal of regular files, read-only files, nested/read-only dirs, and links/junctions.
        wt = os.path.join(gate_root, '.g-11111111')
        os.makedirs(os.path.join(wt, 'nested', 'deep'))
        os.makedirs(os.path.join(wt, 'ro_dir'))
        with open(os.path.join(wt, 'plain.txt'), 'w', encoding='utf-8') as f:
            f.write('plain\n')
        ro_file = os.path.join(wt, 'ro.txt')
        with open(ro_file, 'w', encoding='utf-8') as f:
            f.write('readonly\n')
        os.chmod(ro_file, stat.S_IREAD)
        with open(os.path.join(wt, 'nested', 'deep', 'inner.txt'), 'w', encoding='utf-8') as f:
            f.write('inner\n')
        inner_ro = os.path.join(wt, 'nested', 'deep', 'inner_ro.txt')
        with open(inner_ro, 'w', encoding='utf-8') as f:
            f.write('inner-ro\n')
        os.chmod(inner_ro, stat.S_IREAD)
        ro_dir = os.path.join(wt, 'ro_dir')
        with open(os.path.join(ro_dir, 'inside_ro_dir.txt'), 'w', encoding='utf-8') as f:
            f.write('inside\n')
        os.chmod(ro_dir, stat.S_IREAD | stat.S_IEXEC)
        self.addCleanup(lambda: os.path.exists(ro_dir) and os.chmod(ro_dir, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC))

        make_dir_link(os.path.join(wt, 'link_a'), outside_a)
        make_dir_link(os.path.join(wt, 'nested', 'link_b'), outside_b)
        if os.name != 'nt':
            os.symlink(outside_file, os.path.join(wt, 'nested', 'file_link'))
            os.symlink(os.path.join(self.tmp, 'missing_target'), os.path.join(wt, 'broken_link'))

        st = os.lstat(wt)
        expected_stat = (st.st_dev, st.st_ino)
        prune_calls = []
        scanned = []
        orig_scandir = os.scandir

        def spy_scandir(path='.'):
            scanned.append(os.path.normcase(os.path.abspath(os.fspath(path))))
            return orig_scandir(path)

        with mock.patch('os.scandir', side_effect=spy_scandir):
            ref_fs.safe_cleanup_temp_worktree(gate_root, wt, lambda: prune_calls.append(1), expected_stat=expected_stat)

        self.assertFalse(os.path.lexists(wt))
        self.assertEqual(len(prune_calls), 1)
        self.assertEqual(len(scanned), len(set(scanned)), f'each directory must be scanned once, got: {scanned}')
        for forbidden in (outside_a, outside_b, os.path.join(wt, 'link_a'), os.path.join(wt, 'nested', 'link_b')):
            self.assertNotIn(os.path.normcase(os.path.abspath(forbidden)), scanned)
        with open(keep_a, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep-a\n')
        with open(keep_b, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep-b\n')
        with open(outside_file, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep-file\n')

        # 2. Refuses a path not directly under gate_root (outside root or nested two levels down), without calling prune.
        nested_wt = os.path.join(gate_root, 'sub', '.g-22222222')
        os.makedirs(nested_wt)
        for bad_path in (outside_a, nested_wt):
            prune_bad = []
            with self.assertRaises(RuntimeError):
                ref_fs.safe_cleanup_temp_worktree(gate_root, bad_path, lambda: prune_bad.append(1))
            self.assertTrue(os.path.isdir(bad_path))
            self.assertEqual(prune_bad, [])

        # 3. Refuses a path whose directory identity differs from expected_stat, without calling prune.
        wt_id = os.path.join(gate_root, '.g-33333333')
        os.makedirs(wt_id)
        keep_id = os.path.join(wt_id, 'stay.txt')
        with open(keep_id, 'w', encoding='utf-8') as f:
            f.write('stay\n')
        st_id = os.lstat(wt_id)
        prune_id = []
        with self.assertRaises(RuntimeError):
            ref_fs.safe_cleanup_temp_worktree(
                gate_root, wt_id, lambda: prune_id.append(1), expected_stat=(st_id.st_dev, st_id.st_ino + 1),
            )
        self.assertTrue(os.path.isfile(keep_id))
        self.assertEqual(prune_id, [])

        # 4. Removes a temporary path that is itself a link/junction as a link, preserving its target and calling prune.
        wt_link = os.path.join(gate_root, '.g-44444444')
        make_dir_link(wt_link, outside_root_target)
        prune_link = []
        ref_fs.safe_cleanup_temp_worktree(gate_root, wt_link, lambda: prune_link.append(1))
        self.assertFalse(os.path.lexists(wt_link))
        self.assertEqual(len(prune_link), 1)
        with open(keep_root, encoding='utf-8') as f:
            self.assertEqual(f.read(), 'keep-root\n')

    def test_cleanup_never_changes_hard_linked_outside_file(self):
        sys.path.insert(0, REF_SCRIPTS)
        try:
            import _fs as ref_fs  # noqa: E402
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)

        gate_root = os.path.join(self.tmp, 'gate_root_hl')
        os.makedirs(gate_root)
        gate_root = os.path.realpath(gate_root)
        wt = os.path.join(gate_root, '.g-55555555')
        os.makedirs(wt)

        outside_file = os.path.join(self.tmp, 'outside_hardlink_target.sh')
        content = '#!/bin/sh\necho keep-outside\n'
        with open(outside_file, 'w', encoding='utf-8') as f:
            f.write(content)

        linked = os.path.join(wt, 'linked_outside.sh')
        try:
            os.link(outside_file, linked)
        except OSError as e:
            self.skipTest(f'hard links unavailable: {e}')

        st_wt = os.lstat(wt)
        expected_stat = (st_wt.st_dev, st_wt.st_ino)
        prune_calls = []

        if os.name == 'nt':
            os.chmod(outside_file, stat.S_IREAD)
            self.addCleanup(
                lambda: os.path.exists(outside_file) and os.chmod(outside_file, stat.S_IWRITE | stat.S_IREAD)
            )
            with self.assertRaises(OSError):
                ref_fs.safe_cleanup_temp_worktree(
                    gate_root, wt, lambda: prune_calls.append(1), expected_stat=expected_stat,
                )
            self.assertEqual(prune_calls, [])
            self.assertTrue(os.path.isdir(wt))
            self.assertTrue(os.path.isfile(linked))
            self.assertTrue(bool(os.lstat(outside_file).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY))
            with open(outside_file, encoding='utf-8') as f:
                self.assertEqual(f.read(), content)
        else:
            os.chmod(outside_file, 0o755)
            ref_fs.safe_cleanup_temp_worktree(
                gate_root, wt, lambda: prune_calls.append(1), expected_stat=expected_stat,
            )
            self.assertFalse(os.path.lexists(wt))
            self.assertEqual(len(prune_calls), 1)
            self.assertEqual(stat.S_IMODE(os.lstat(outside_file).st_mode), 0o755)
            with open(outside_file, encoding='utf-8') as f:
                self.assertEqual(f.read(), content)

    def test_concurrent_gates_serialize_team_uncommitted_redirect_blocked_and_reconcile_post_cas(self):
        # 1. Overlapping concurrent gates serialize via full-duration .gate.lock with zero dir:gates false tamper!
        repo = make_team_repo(
            self.tmp,
            name='concdemo',
            gate_cmd='python -c "import time; time.sleep(0.5); print(\'OK\')"',
            gate_regex=r'\bOK\b',
            count_regex=r'^OK$',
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
        gp_h1 = r_hijack.stdout.strip().rsplit('result=', 1)[1]
        with open(gp_h1, encoding='utf-8') as f:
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
        r_pp1 = run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph, '--base', pph, '--ticket', 'TP')
        self.assertEqual(r_pp1.returncode, 0, r_pp1.stderr)
        gp = r_pp1.stdout.strip().rsplit('result=', 1)[1]
        with open(gp, encoding='utf-8') as f:
            self.assertEqual(json.load(f)['exit_code'], 0)
        # Switch post_prepare to fail based on an env toggle and rerun gate on the SAME SHA
        pp_hook = os.path.join(pp_repo, '.refinery', 'hooks', 'post_prepare.py')
        with open(pp_hook, 'w', encoding='utf-8') as f:
            f.write('import os, sys\nif os.environ.get("FAIL_PP") == "1": sys.exit(9)\nprint("ok")\n')
        git(pp_repo, 'add', '.refinery/hooks/post_prepare.py')
        git(pp_repo, 'commit', '-m', 'chore: toggleable post_prepare')
        pph2 = git(pp_repo, 'rev-parse', 'HEAD')
        r_pp2 = run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP')
        self.assertEqual(r_pp2.returncode, 0, r_pp2.stderr)
        gp2 = r_pp2.stdout.strip().rsplit('result=', 1)[1]
        fail_env = os.environ.copy()
        fail_env['FAIL_PP'] = '1'
        r_ppfail = subprocess.run(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP'],
            capture_output=True, text=True, encoding='utf-8', env=fail_env,
        )
        self.assertNotEqual(r_ppfail.returncode, 0)
        with open(gp2, encoding='utf-8') as f:
            rec_fail = json.load(f)
        self.assertIsNotNone(rec_fail.get('setup_error'))
        self.assertFalse(rec_fail.get('clean_before'))

        # 4b. Rerun with bad --base also overwrites an earlier PASS receipt immediately!
        self.assertEqual(run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', pph2, '--ticket', 'TP').returncode, 0)
        r_badbase = run_py(SLOTS_PY, '--repo', pp_repo, 'gate', '--candidate', pph2, '--base', 'nonexistent-ref', '--ticket', 'TP')
        self.assertNotEqual(r_badbase.returncode, 0)
        with open(gp2, encoding='utf-8') as f:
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

            shim_repo = make_team_repo(self.tmp, name='shimdemo', gate_cmd='fake_node_gate --prefix "R&D" run test',
                                       gate_regex=r'SHIM_OK --prefix "R&D" run test', count_regex=r'^SHIM_OK ')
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

    def test_reconcile_after_interrupted_promotion(self):
        # check.py --reconcile after a promotion stopped right before or right after its CAS ref move, for journals written by
        # this version (a real slots.py promote that dies) and by the base version (with phase, is_integration_branch and
        # started_at): the base's printed lines, streams and exit codes. While a journal is pending, the commands refuse.
        repo = make_team_repo(self.tmp, name='recon')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'refs/heads/main')
        sha1 = self._approve_t1(repo, sdir, base)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        jpath = os.path.join(sdir, '.promote.journal.json')
        lpath = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        target_wt = os.path.realpath(repo)

        def reconcile():
            r = run_py(CHECK_PY, '--repo', repo, '--reconcile')
            return r.returncode, r.stdout, r.stderr

        def finalized(expected, cand):
            return 0, f'[reconcile] OK finalized promotion {expected[:12]} -> {cand[:12]} and cleared journal\n', ''

        def promotes(cand, branch='main'):
            return [r for r in self._read_ledger(sdir) if r.get('event') == 'PROMOTE' and r.get('candidate_sha') == cand and r.get('target_branch') == branch]

        def read_bytes(path):
            with open(path, 'rb') as f:
                return f.read()

        def write_journal(expected, cand, ticket, base_version, branch='main', wt=target_wt):
            journal = {
                'target_branch': branch, 'target_ref': f'refs/heads/{branch}', 'target_worktree': wt,
                'expected_head': expected, 'candidate_sha': cand, 'ticket_shas': {ticket: cand}, 'family_independent': True,
            }
            if base_version:
                journal.update({'phase': 'PRE_CAS', 'is_integration_branch': branch == 'main', 'started_at': '2026-01-01T00:00:00+00:00'})
            with open(jpath, 'w', encoding='utf-8') as f:
                json.dump(journal, f)
            return read_bytes(jpath)

        def commit_in_w1(name):
            with open(os.path.join(w1, name), 'w', encoding='utf-8') as f:
                f.write(f'{name}\n')
            git(w1, 'add', name)
            git(w1, 'commit', '-m', f'feat: {name}')
            return git(w1, 'rev-parse', 'HEAD')

        def promote_dies(before_cas):
            # slots.py promote of sha1 as a real process that dies (os._exit) right before or right after its CAS update-ref.
            code = (
                'import os, sys\n'
                f'sys.path.insert(0, {REF_SCRIPTS!r})\n'
                'import _promote, slots\n'
                'real_run_git = _promote.run_git\n'
                'def run_git(cwd, *args, **kw):\n'
                '    cas = args[:1] == ("update-ref",)\n'
                f'    if cas and {before_cas}:\n'
                '        os._exit(17)\n'
                '    p = real_run_git(cwd, *args, **kw)\n'
                '    if cas and p.returncode == 0:\n'
                '        os._exit(17)\n'
                '    return p\n'
                '_promote.run_git = run_git\n'
                f'slots.main(["--repo", {repo!r}, "promote", "--candidate", {sha1!r}, "--expected-head", {base!r}, "--ticket", "T1"])\n'
            )
            r = subprocess.run([sys.executable, '-B', '-W', 'error', '-c', code], capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(r.returncode, 17, r.stdout + r.stderr)
            with open(jpath, encoding='utf-8') as f:
                return json.load(f)

        self.assertEqual(reconcile(), (0, '[reconcile] OK no pending promotion journal\n', ''))

        # 1) Stopped before the CAS: the journal, written before the ref move, is cleared and nothing is recorded.
        promote_dies(before_cas=True)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), base)
        self.assertEqual(reconcile(), (0, f'[reconcile] OK pre-CAS journal cleared (ref stayed at {base[:12]})\n', ''))
        self.assertFalse(os.path.exists(jpath))
        self.assertEqual(promotes(sha1), [])

        # 2) Stopped right after the CAS: this version's journal holds exactly the fields reconcile reads; reconcile syncs the
        #    checked-out target, appends one PROMOTE row and clears the journal.
        journal = promote_dies(before_cas=False)
        self.assertEqual(sorted(journal), ['candidate_sha', 'expected_head', 'family_independent', 'target_branch', 'target_ref', 'target_worktree', 'ticket_shas'])
        self.assertEqual(
            (journal['candidate_sha'], journal['expected_head'], journal['target_branch'], journal['target_ref'], journal['ticket_shas'], journal['family_independent']),
            (sha1, base, 'main', 'refs/heads/main', {'T1': sha1}, True))
        self.assertTrue(os.path.samefile(journal['target_worktree'], repo))
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha1)
        self.assertFalse(os.path.exists(os.path.join(repo, 'mod1.py')))
        self.assertEqual(reconcile(), finalized(base, sha1))
        self.assertFalse(os.path.exists(jpath))
        self.assertTrue(os.path.isfile(os.path.join(repo, 'mod1.py')))
        self.assertEqual(git(repo, 'status', '--porcelain'), '')
        self.assertEqual([(r['expected_head'], r['tickets'], r['family_independent']) for r in promotes(sha1)], [(base, {'T1': sha1}, True)])

        # 3) A PROMOTE row with the same candidate_sha and target_branch exists: the journal is cleared without a new row,
        #    for this version's journal and the base version's.
        for base_version in (False, True):
            ledger = read_bytes(lpath)
            write_journal(base, sha1, 'T1', base_version)
            self.assertEqual(reconcile(), finalized(base, sha1))
            self.assertFalse(os.path.exists(jpath))
            self.assertEqual(read_bytes(lpath), ledger)

        # 4) The base version's journal after the ref moved: the checked-out target is synced, one row appended, journal cleared.
        sha2 = commit_in_w1('base_journal.txt')
        git(repo, 'update-ref', 'refs/heads/main', sha2, sha1)
        write_journal(sha1, sha2, 'T2', base_version=True)
        self.assertEqual(reconcile(), finalized(sha1, sha2))
        self.assertFalse(os.path.exists(jpath))
        self.assertTrue(os.path.isfile(os.path.join(repo, 'base_journal.txt')))
        self.assertEqual(git(repo, 'status', '--porcelain'), '')
        self.assertEqual([(r['expected_head'], r['tickets'], r['family_independent']) for r in promotes(sha2)], [(sha1, {'T2': sha2}, True)])

        # 5) The same candidate on another target branch that is not checked out: nothing to sync, a row of its own.
        git(repo, 'branch', 'side', sha1)
        git(repo, 'update-ref', 'refs/heads/side', sha2, sha1)
        write_journal(sha1, sha2, 'T2', base_version=False, branch='side', wt=None)
        self.assertEqual(reconcile(), finalized(sha1, sha2))
        self.assertEqual((len(promotes(sha2, 'side')), len(promotes(sha2))), (1, 1))

        # 6) The sync fails (an untracked file in the way): STOPPED on stderr, exit 2, journal kept and no row, for both journal
        #    versions. While the journal is pending, promote, gate, prepare and receipt refuse and check.py --strict reports it.
        #    Once the file is gone, a rerun syncs and appends the row before it clears the journal (a ledger it cannot append
        #    to leaves the journal in place).
        for base_version in (False, True):
            head = git(repo, 'rev-parse', 'refs/heads/main')
            name = f'collide{int(base_version)}.txt'
            cand = commit_in_w1(name)
            git(repo, 'update-ref', 'refs/heads/main', cand, head)
            blocker = os.path.join(repo, name)
            with open(blocker, 'wb') as f:
                f.write(b'untracked local file\n')
            jbytes = write_journal(head, cand, 'T3', base_version)
            ledger = read_bytes(lpath)
            self.assertEqual(reconcile(), (2, '', f'check.py: reconcile STOPPED: read-tree -u -m failed in {target_wt}\n'))
            self.assertEqual((read_bytes(jpath), read_bytes(lpath), read_bytes(blocker)), (jbytes, ledger, b'untracked local file\n'))
            if not base_version:
                for args in (
                    ('promote', '--candidate', cand, '--expected-head', head, '--ticket', 'T3'),
                    ('gate', '--candidate', cand, '--base', head, '--ticket', 'T3'),
                    ('prepare', 'w2', '--base', head, '--ticket', 'T4'),
                    ('receipt', 'w1', '--task-id', 'tw1', '--worker-sha', cand),
                ):
                    r = run_py(SLOTS_PY, '--repo', repo, *args)
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn('pending promotion journal found in', r.stderr)
                    self.assertIn('run check.py --reconcile first', r.stderr)
                r = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertEqual(json.loads(r.stdout)['errors'], ['unresolved .promote.journal.json present; run check.py --reconcile'])
                self.assertEqual(read_bytes(jpath), jbytes)
            os.remove(blocker)
            if not base_version:
                with open(lpath, 'ab') as f:
                    f.write(b'not json\n')
                code, out, err = reconcile()
                self.assertEqual((code, out), (2, ''), err)
                self.assertIn('corrupt JSONL', err)
                self.assertEqual(read_bytes(jpath), jbytes)
                with open(lpath, 'wb') as f:
                    f.write(ledger)
            self.assertEqual(reconcile(), finalized(head, cand))
            self.assertFalse(os.path.exists(jpath))
            self.assertTrue(os.path.isfile(blocker))
            self.assertEqual(git(repo, 'status', '--porcelain'), '')
            self.assertEqual(len(promotes(cand)), 1)

        # 7) The target moved to a third commit: STOPPED on stderr, exit 2, journal kept.
        head = git(repo, 'rev-parse', 'refs/heads/main')
        jbytes = write_journal(base, sha1, 'T1', base_version=False)
        self.assertEqual(reconcile(), (2, '', f'check.py: reconcile STOPPED: refs/heads/main drifted to third OID {head[:12]}\n'))
        self.assertEqual(read_bytes(jpath), jbytes)

    def test_status_command_is_gone(self):
        repo = make_team_repo(self.tmp, name='nostatus')
        r = run_py(SLOTS_PY, '--repo', repo, 'status')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("invalid choice: 'status'", r.stderr)

    def _approve_t1(self, repo, sdir, base, review=True):
        """Reserve w1 for T1, commit a writer change (cirrel) and record its receipt, then a reviewer (fernal) receipt and,
        unless review is false, its APPROVED verdict; return the writer commit."""
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'mod1.py'), 'w', encoding='utf-8') as f:
            f.write('X = 1\n')
        git(w1, 'add', 'mod1.py')
        git(w1, 'commit', '-m', 'feat: mod1')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=tw1', 'status=READY', f'worker_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1', 'status=APPROVED').returncode, 0)
        if review:
            r = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1', f'candidate_sha={sha1}', 'verdict=APPROVED')
            self.assertEqual(r.returncode, 0, r.stderr)
        return sha1

    def test_previous_queue_with_tickets_still_loads(self):
        # QUEUE.json with a tickets list of any content and QUEUE.archive.json beside it, as an older release left them.
        repo = make_team_repo(self.tmp, name='oldqueue')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')
        tickets = [
            {'id': 'T1', 'title': 'old ticket with the promoted id', 'status': 'IN_PROGRESS', 'base_sha': base, 'worker_sha': None,
             'approved_sha': None, 'slot': 'w1', 'branch': None, 'depends_on': [], 'blocked_by': [], 'detail': None, 'next': None},
            {'id': 'DONE1', 'status': 'PROMOTED', 'approved_sha': base},
            {'no_id': True, 'nested': {'k': [1, 2.5, None, 'ü']}},
            'a string', 42, None, ['x'], [],
        ]
        q = self._read_queue(sdir)
        q['tickets'] = tickets
        with open(os.path.join(sdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        arch_path = os.path.join(sdir, 'QUEUE.archive.json')
        with open(arch_path, 'w', encoding='utf-8') as f:
            json.dump({'schema_version': 1, 'tickets': [{'id': 'ARCH1', 'status': 'DONE', 'approved_sha': base}]}, f)
        with open(arch_path, 'rb') as f:
            archive = f.read()

        def kept():
            self.assertEqual(self._read_queue(sdir)['tickets'], tickets)
            with open(arch_path, 'rb') as f:
                self.assertEqual(f.read(), archive)

        r = run_py(CP_PY, sdir, 'show')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('slot w1: IDLE', r.stdout)
        self.assertNotIn('old ticket', r.stdout)
        r = run_py(FLOW_PY, '--repo', repo, 'next')
        self.assertEqual((r.returncode, r.stdout), (0, ''), r.stderr)
        r = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kept()

        sha1 = self._approve_t1(repo, sdir, base)
        kept()
        r = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1')
        self.assertEqual(r.returncode, 0, r.stderr)
        kept()
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha1)
        self.assertNotIn('integration_head', self._read_queue(sdir))
        kept()

    def test_fast_path_review_is_refused(self):
        repo = make_team_repo(self.tmp, name='nofastpath')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')
        l_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')
        # Writer cirrel, Lead azurel, and a reviewer of another family who returned APPROVED: only the flag can refuse.
        sha1 = self._approve_t1(repo, sdir, base, review=False)

        def snap():
            out = []
            for p in (os.path.join(sdir, 'QUEUE.json'), l_path):
                with open(p, 'rb') as f:
                    out.append(f.read())
            return out
        before = snap()
        for extra in ((), ('task_id=r1',)):
            r = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', f'candidate_sha={sha1}', 'verdict=APPROVED', *extra, 'lead_fast_path:=true')
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn('REVIEW refused: lead_fast_path is not an approval', r.stderr)
            self.assertEqual(snap(), before, extra)

        # A fast-path approval an older release recorded is no approval for promote.
        old = {'ts': '2026-11-29T10:00:00+09:00', 'event': 'REVIEW', 'ticket': 'T1', 'candidate_sha': sha1, 'verdict': 'APPROVED',
               'lead_fast_path': True, 'author_family': 'cirrel', 'reviewer_family': 'azurel', 'family_independent': True}
        with open(l_path, 'a', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(old) + '\n')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(f'review validation failed for T1@{sha1[:12]}: lead_fast_path is not an approval', r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), base)

        # The ledger holding that row still parses: the reviewer's verdict (lead_fast_path:=false as before) approves.
        r = run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1', f'candidate_sha={sha1}', 'verdict=APPROVED', 'lead_fast_path:=false')
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha1)

    def test_config_with_old_fast_path_key_loads(self):
        repo = make_team_repo(self.tmp, name='oldcfg')
        # refinery-init neither offers the key nor writes it.
        r = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('no_fast_path_globs', json.loads(r.stdout))
        for name in ('config.json', 'profile.md', 'review-checklist.md', 'worker-envelope.md'):
            with open(os.path.join(repo, '.refinery', name), encoding='utf-8') as f:
                text = f.read()
            for needle in ('no_fast_path', 'fast-path'):
                self.assertNotIn(needle, text, name)

        # A config.json written by an older release still holds the key: every script loads it.
        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['no_fast_path_globs'] = ['**']
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
        git(repo, 'commit', '-am', 'chore: config.json as an older release wrote it')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')
        sha1 = self._approve_t1(repo, sdir, base)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        r = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha1)
        r = run_py(RENDER_PY, '--repo', repo, '--answers', os.path.join(self.tmp, 'oldcfg-answers.json'), '--dry-run', '--update')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_check_strict_ignores_queue_tickets(self):
        repo = make_team_repo(self.tmp, name='chkqueue')
        sdir = self._bootstrap_and_start(repo)

        def strict():
            r = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            data = json.loads(r.stdout)
            return data['ok'], data['errors'], data['warnings']

        # An approved ticket whose commit is neither promoted nor reviewed raises no warning.
        unreviewed = git(repo, 'commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', 'feat: unreviewed')
        q = self._read_queue(sdir)
        q['tickets'] = [{'id': 'T1', 'status': 'APPROVED', 'approved_sha': unreviewed}]
        with open(os.path.join(sdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        self.assertEqual(strict(), (True, [], [baseline_warning(repo)]))

        # The ledger is not read either: an unreadable one changes nothing.
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), 'w', encoding='utf-8') as f:
            f.write('{corrupt-json\n')
        self.assertEqual(strict(), (True, [], [baseline_warning(repo)]))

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

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'feature.py'), 'w', encoding='utf-8') as f:
            f.write('VALUE = 42\n')
        git(w1, 'add', 'feature.py')
        git(w1, 'commit', '-m', 'feat: add feature')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        r = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1.upper())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ('lease', 'dispatch', 'head', 'branch', 'slot clean', 'primary clean', 'base'):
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
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw2', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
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

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)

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

        # 1. SHA that is not HEAD (check 7 skipped when 3 fails)
        assert_refused('w1', w1, 'tw1', base, 'FAIL head:', expect_absent=('ok base', 'FAIL base:'))

        # 2. SHA that git does not know (40 zeros)
        assert_refused('w1', w1, 'tw1', '0' * 40, 'FAIL head:', expect_absent=('ok base', 'FAIL base:'))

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

        # 6. No new commit (HEAD == base_sha)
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
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw1', 'role=implementation', 'model=m51', 'slot=w2').returncode, 0)
        assert_refused('w1', w1, 'tw1', sha1, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # 12. DISPATCH whose role is evidence (stops at check 2)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'release', 'w2', '--reason', 'release for T3').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T3', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=ev1', 'role=evidence', 'model=m51', 'slot=w2').returncode, 0)
        with open(os.path.join(w2, 'ev.txt'), 'w', encoding='utf-8') as f:
            f.write('evidence\n')
        git(w2, 'add', 'ev.txt')
        git(w2, 'commit', '-m', 'chore: evidence commit')
        sha_ev = git(w2, 'rev-parse', 'HEAD')
        assert_refused('w2', w2, 'ev1', sha_ev, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # 13. DISPATCH with read_only:=true is refused at dispatch check
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=ev1', 'role=implementation', 'read_only:=true', 'model=m51', 'slot=w2').returncode, 0)
        assert_refused('w2', w2, 'ev1', sha_ev, 'FAIL dispatch:', expect_absent=('ok head', 'FAIL head:'))

        # Pre-check error (unknown slot) fails like prepare (exit 2, not a check failure)
        r_unk = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'no_such_slot', '--task-id', 'tw1', '--worker-sha', sha1)
        self.assertEqual(r_unk.returncode, 2)
        self.assertIn('not in configured slots', r_unk.stderr)

    def test_receipt_merge_generated_and_pinned_lease(self):
        repo = make_team_repo(self.tmp, name='rcptmrg')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        # Worker commit on w1 with a PINNED lease after DISPATCH -> accepted and stays PINNED
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw-pin', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
        q_pin = self._read_queue(sdir)
        q_pin['slots']['w1'].update({'status': 'PINNED', 'reason': 'probe', 'release_on': 'owner verdict'})
        with open(os.path.join(sdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(q_pin, f, indent=2)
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

        # Worker slot w2: merge commit accepted, commit count matches rev-list --count base..HEAD
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'WAVE', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=tw-wave', 'role=integrator', 'model=m51', 'slot=w2').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        git(w2, 'merge', '--no-ff', '--no-commit', sha1)
        with open(os.path.join(w2, 'manifest.gen.txt'), 'w', encoding='utf-8') as f:
            f.write('regenerated on w2\n')
        git(w2, 'add', 'manifest.gen.txt')
        git(w2, 'commit', '-m', 'merge T1 with manifest')
        wave_sha = git(w2, 'rev-parse', 'HEAD')
        expected_commits = git(repo, 'rev-list', '--count', f'{base}..{wave_sha}')
        self.assertEqual(expected_commits, '2')

        r_mrg = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w2', '--task-id', 'tw-wave', '--worker-sha', wave_sha)
        self.assertEqual(r_mrg.returncode, 0, r_mrg.stdout + r_mrg.stderr)
        self.assertIn(f'commits={expected_commits}', r_mrg.stdout)
        self.assertIn('manifest.gen.txt', r_mrg.stdout)
        self.assertEqual(self._read_queue(sdir)['slots']['w2']['status'], 'IDLE')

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

        # slots.py release removes base_sha and branch
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'release', 'w1', '--reason', 'release w1').returncode, 0)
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
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)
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

    def test_receipt_reports_moved_gitlink_under_ignore_submodules(self):
        repo = make_team_repo(self.tmp, name='rcptgitlink')
        os.makedirs(os.path.join(repo, 'submod'))
        git(repo, 'update-index', '--add', '--cacheinfo', f'160000,{"1" * 40},submod')
        git(repo, 'commit', '-m', 'chore: add gitlink')
        git(repo, 'config', 'diff.ignoreSubmodules', 'all')

        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m51', 'slot=w1').returncode, 0)

        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        git(w1, 'update-index', '--cacheinfo', f'160000,{"2" * 40},submod')
        git(w1, 'commit', '-m', 'chore: move gitlink')
        sha1 = git(w1, 'rev-parse', 'HEAD')

        # Confirm diff.ignoreSubmodules=all hides the moved gitlink from plain git diff
        self.assertEqual(git(repo, 'diff', '--name-only', f'{base}..{sha1}'), '')

        # slots.py receipt uses --ignore-submodules=none so it sees and reports the moved gitlink
        r = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for name in ('lease', 'dispatch', 'head', 'branch', 'slot clean', 'primary clean', 'base'):
            self.assertIn(f'ok {name}', r.stdout)
        self.assertIn('files=1', r.stdout)
        self.assertIn('  submod', r.stdout.splitlines())

    def test_status_config_cannot_hide_untracked_files(self):
        # 1) A post_prepare hook that writes an untracked file in the isolated gate worktree
        #    causes slots.py gate to refuse as not clean, even with status.showUntrackedFiles=no.
        repo = make_team_repo(self.tmp, name='untracked_gate', post_prepare='.refinery/hooks/post_prepare.py')
        hook_path = os.path.join(repo, '.refinery', 'hooks', 'post_prepare.py')
        with open(hook_path, 'w', encoding='utf-8', newline='\n') as f:
            f.write('import os\nwith open(os.path.join(os.getcwd(), "hook_leftover.tmp"), "w", encoding="utf-8") as f:\n    f.write("dirty\\n")\n')
        git(repo, 'add', '.refinery/hooks/post_prepare.py')
        git(repo, 'commit', '-m', 'test: post_prepare writes untracked file')
        sdir = self._bootstrap_and_start(repo)
        base = git(repo, 'rev-parse', 'HEAD')

        r_default = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', base, '--base', base, '--ticket', 'T1')
        self.assertNotEqual(r_default.returncode, 0, r_default.stdout + r_default.stderr)
        self.assertIn('not clean', r_default.stderr)
        gate_json = r_default.stderr.strip().rsplit('recorded at ', 1)[1]
        with open(gate_json, encoding='utf-8') as f:
            self.assertFalse(json.load(f)['clean_before'])

        git(repo, 'config', 'status.showUntrackedFiles', 'no')
        r_hidden = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', base, '--base', base, '--ticket', 'T1')
        self.assertNotEqual(r_hidden.returncode, 0, f'gate must refuse untracked file under status.showUntrackedFiles=no: {r_hidden.stdout}{r_hidden.stderr}')
        self.assertIn('not clean', r_hidden.stderr)
        with open(gate_json, encoding='utf-8') as f:
            self.assertFalse(json.load(f)['clean_before'])

        # 2) Calls passing --untracked-files=no keep that explicit option: an untracked file
        #    created by gate_cmd itself still passes the post-run tracked-only cleanliness check.
        repo2 = make_team_repo(
            self.tmp,
            name='untracked_post',
            gate_cmd='python -c "open(\'gate_artifact.tmp\', \'w\').write(\'ok\'); print(\'OK\')"',
            count_regex=r'^OK$',
            gate_regex=r'\bOK\b',
        )
        self._bootstrap_and_start(repo2)
        base2 = git(repo2, 'rev-parse', 'HEAD')
        git(repo2, 'config', 'status.showUntrackedFiles', 'no')
        r_ok = run_py(SLOTS_PY, '--repo', repo2, 'gate', '--candidate', base2, '--base', base2, '--ticket', 'T2')
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        with open(r_ok.stdout.strip().rsplit('result=', 1)[1], encoding='utf-8') as f:
            rec2 = json.load(f)
        self.assertTrue(rec2['clean_before'])
        self.assertTrue(rec2['tracked_clean_after'])

        # 3) _git._git_cmd passes -c status.showUntrackedFiles=all on every call.
        import importlib.util
        spec = importlib.util.spec_from_file_location('_refinery_git_i2', os.path.join(REF_SCRIPTS, '_git.py'))
        git_mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, REF_SCRIPTS)
        try:
            spec.loader.exec_module(git_mod)
        finally:
            if REF_SCRIPTS in sys.path:
                sys.path.remove(REF_SCRIPTS)
        cmd = git_mod._git_cmd(repo, ('status', '--porcelain'))
        self.assertIn('status.showUntrackedFiles=all', cmd)
        idx = cmd.index('status.showUntrackedFiles=all')
        self.assertGreater(idx, 0)
        self.assertEqual(cmd[idx - 1], '-c')

    def test_gate_receipt_keyed_by_tree(self):
        repo = make_team_repo(self.tmp, name='treekey', post_prepare='.refinery/hooks/post_prepare.py')
        pp_hook = os.path.join(repo, '.refinery', 'hooks', 'post_prepare.py')
        with open(pp_hook, 'w', encoding='utf-8', newline='\n') as f:
            f.write('import os, sys\nif os.environ.get("FAIL_PP") == "1": sys.exit(9)\nprint("ok")\n')
        git(repo, 'add', '.refinery/hooks/post_prepare.py')
        git(repo, 'commit', '-m', 'chore: toggleable post_prepare')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')

        # 1) Gate commit c1 for ticket T1 -> passing receipt stored under <state>/gates/, NOT named <c1>.json.
        sha1 = self._approve_t1(repo, sdir, base)
        tree1 = git(repo, 'rev-parse', f'{sha1}^{{tree}}')
        r_g1 = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1')
        self.assertEqual(r_g1.returncode, 0, r_g1.stdout + r_g1.stderr)
        gates_dir = os.path.join(sdir, 'gates')
        self.assertFalse(os.path.exists(os.path.join(gates_dir, f'{sha1}.json')))
        gfiles = [fn for fn in os.listdir(gates_dir) if fn.endswith('.json')]
        self.assertEqual(len(gfiles), 1)
        receipt1 = os.path.join(gates_dir, gfiles[0])

        # 2) Different commit c2 with the EXACT SAME tree as c1, different ticket T2, promoted without rerunning gate!
        sha2 = git(repo, 'commit-tree', tree1, '-p', base, '-m', 'feat: same tree different commit')
        self.assertNotEqual(sha2, sha1)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw2', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T2', 'task_id=tw2', 'status=READY', f'worker_sha={sha2}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=r2', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T2', 'task_id=r2', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T2', 'task_id=r2', f'candidate_sha={sha2}', 'verdict=APPROVED').returncode, 0)

        r_p2_dry = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha2, '--expected-head', base, '--ticket', 'T2', '--dry-run')
        self.assertEqual(r_p2_dry.returncode, 0, r_p2_dry.stdout + r_p2_dry.stderr)

        # 3) Different commit c3 with a DIFFERENT tree is refused by promote (missing receipt).
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        git(w2, 'checkout', '-B', 'slot/w2', base)
        with open(os.path.join(w2, 'mod3.py'), 'w', encoding='utf-8') as f:
            f.write('Z = 3\n')
        git(w2, 'add', 'mod3.py')
        git(w2, 'commit', '-m', 'feat: different tree')
        sha3 = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T3', '--reserve', '--force-reset-unpromoted').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=tw3', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T3', 'task_id=tw3', 'status=READY', f'worker_sha={sha3}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T3', 'task_id=r3', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={sha3}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T3', 'task_id=r3', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T3', 'task_id=r3', f'candidate_sha={sha3}', 'verdict=APPROVED').returncode, 0)
        r_p3 = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha3, '--expected-head', base, '--ticket', 'T3')
        self.assertNotEqual(r_p3.returncode, 0)
        self.assertIn('missing Lead-owned gate result', r_p3.stderr)

        # 4) Tampering with tree_sha / config_sha / cmd_sha inside receipt1 causes promote of sha2 to refuse.
        with open(receipt1, 'rb') as f:
            orig_bytes = f.read()
        for field in ('tree_sha', 'config_sha', 'cmd_sha'):
            tampered = json.loads(orig_bytes.decode('utf-8'))
            tampered[field] = '0' * 40
            with open(receipt1, 'w', encoding='utf-8') as f:
                json.dump(tampered, f)
            r_t = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha2, '--expected-head', base, '--ticket', 'T2', '--dry-run')
            self.assertNotEqual(r_t.returncode, 0, f'tampered {field} must be refused')
        with open(receipt1, 'wb') as f:
            f.write(orig_bytes)

        # 5) Failing gate rerun on the SAME tree, config and command (even via another commit sha2, failing before
        #    the command runs via FAIL_PP=1) replaces the earlier passing receipt so promote now refuses!
        fail_env = dict(os.environ, FAIL_PP='1')
        r_fail = subprocess.run(
            [sys.executable, '-B', '-W', 'error', SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha2, '--base', base, '--ticket', 'T2'],
            capture_output=True, text=True, encoding='utf-8', env=fail_env,
        )
        self.assertNotEqual(r_fail.returncode, 0)
        with open(receipt1, encoding='utf-8') as f:
            rec_after_fail = json.load(f)
        self.assertIsNotNone(rec_after_fail.get('setup_error'))
        r_p1_after_fail = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertNotEqual(r_p1_after_fail.returncode, 0)
        self.assertIn('did not pass cleanly', r_p1_after_fail.stderr)

        # 6) Passing gate again on sha1 restores receipt1; promoting sha2 succeeds (even with different candidate & ticket),
        #    and promoting another commit with the same tree from a new base also succeeds without rerunning gate!
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        r_p2 = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha2, '--expected-head', base, '--ticket', 'T2')
        self.assertEqual(r_p2.returncode, 0, r_p2.stdout + r_p2.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha2)

        # Different base (sha2) + new commit sha4 with SAME tree1 -> promote accepts the existing receipt!
        sha4 = git(repo, 'commit-tree', tree1, '-p', sha2, '-m', 'feat: same tree on new base')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', sha2, '--ticket', 'T4', '--reserve', '--force-reset-unpromoted').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T4', 'task_id=tw4', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T4', 'task_id=tw4', 'status=READY', f'worker_sha={sha4}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T4', 'task_id=r4', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={sha4}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T4', 'task_id=r4', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T4', 'task_id=r4', f'candidate_sha={sha4}', 'verdict=APPROVED').returncode, 0)
        r_p4 = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha4, '--expected-head', sha2, '--ticket', 'T4')
        self.assertEqual(r_p4.returncode, 0, r_p4.stdout + r_p4.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha4)

    def test_slot_release_replaces_cp_set(self):
        repo = make_team_repo(self.tmp, name='reldemo')
        base = git(repo, 'rev-parse', 'HEAD')
        sdir = os.path.join(repo, '.refinery', 'state')
        q_path = os.path.join(sdir, 'QUEUE.json')
        l_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')

        # Pre-existing worktree on a different branch at w1 so slots.py init pins it naming slots.py release.
        wt_root = os.path.join(repo, '.refinery', 'worktrees')
        os.makedirs(wt_root, exist_ok=True)
        w1 = os.path.join(wt_root, 'w1')
        git(repo, 'worktree', 'add', '-b', 'preexisting/w1', w1, base)
        r_init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
        pinned = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(pinned['status'], 'PINNED')
        self.assertIn('slots.py release', pinned.get('reason', ''))

        # cp.py DIR set ... fails as unknown command and leaves QUEUE.json unchanged; usage does not mention set.
        with open(q_path, 'rb') as f:
            q_before = f.read()
        for bad_args in (('set', 'slot:w1', 'status=IDLE'), ('set', 'queue', 'note=x')):
            r_set = run_py(CP_PY, sdir, *bad_args)
            self.assertEqual(r_set.returncode, 2, bad_args)
            self.assertIn("unknown command 'set'", r_set.stderr)
            with open(q_path, 'rb') as f:
                self.assertEqual(f.read(), q_before)
        r_usage = run_py(CP_PY, sdir)
        self.assertEqual(r_usage.returncode, 2)
        self.assertNotIn('set', r_usage.stderr)

        # update_queue_unlocked and set-only constants are removed from _state.py.
        sys.path.insert(0, REF_SCRIPTS)
        import _state as ref_state  # noqa: E402
        for removed_name in ('update_queue_unlocked', 'RESERVED_QUEUE_KEYS', '_RELEASE_ON_HINT'):
            self.assertFalse(hasattr(ref_state, removed_name), removed_name)

        # prepare refuses PINNED lease naming slots.py release.
        r_prep_pin = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve')
        self.assertNotEqual(r_prep_pin.returncode, 0)
        self.assertIn('slots.py release', r_prep_pin.stderr)

        # release refuses unconfigured slot (including case mismatch) and empty/blank reason without changing QUEUE.json.
        with open(q_path, 'rb') as f:
            q_before = f.read()
        for bad_rel in (
            ('release', 'no_such_slot', '--reason', 'cleanup'),
            ('release', 'W1', '--reason', 'cleanup'),
            ('release', 'w1', '--reason', ''),
            ('release', 'w1', '--reason', '   \t\n '),
        ):
            r_bad = run_py(SLOTS_PY, '--repo', repo, *bad_rel)
            self.assertNotEqual(r_bad.returncode, 0, bad_rel)
            with open(q_path, 'rb') as f:
                self.assertEqual(f.read(), q_before, bad_rel)

        # Seed all 8 lease fields on PINNED w1, make a tracked change in w1 to prove release touches no worktree/branch/ledger.
        q = self._read_queue(sdir)
        q['slots']['w1'].update({
            'ticket_id': 'T1', 'task_id': 't-pin', 'dispatch_state': 'DISPATCHED',
            'reservation_id': 'res-1', 'release_on': 'owner verdict', 'pinned_at': '2026-12-01T00:00:00+00:00',
            'base_sha': base, 'branch': 'preexisting/w1',
        })
        with open(q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)
        with open(os.path.join(w1, 'note.txt'), 'w', encoding='utf-8') as f:
            f.write('keep\n')
        with open(l_path, 'rb') as f:
            ledger_before = f.read()
        branch_before = git(w1, 'rev-parse', '--abbrev-ref', 'HEAD')
        head_before = git(w1, 'rev-parse', 'HEAD')

        r_rel_pin = run_py(SLOTS_PY, '--repo', repo, 'release', 'w1', '--reason', '  owner approved handoff  ')
        self.assertEqual(r_rel_pin.returncode, 0, r_rel_pin.stdout + r_rel_pin.stderr)
        lease_w1 = self._read_queue(sdir)['slots']['w1']
        self.assertEqual(lease_w1['status'], 'IDLE')
        self.assertEqual(lease_w1['reason'], 'owner approved handoff')
        for k in ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch'):
            self.assertNotIn(k, lease_w1)
        self.assertEqual(git(w1, 'rev-parse', '--abbrev-ref', 'HEAD'), branch_before)
        self.assertEqual(git(w1, 'rev-parse', 'HEAD'), head_before)
        self.assertTrue(os.path.isfile(os.path.join(w1, 'note.txt')))
        with open(l_path, 'rb') as f:
            self.assertEqual(f.read(), ledger_before)

        # Releasing an already IDLE lease leaves QUEUE.json unchanged and says so.
        with open(q_path, 'rb') as f:
            q_idle_bytes = f.read()
        r_idle = run_py(SLOTS_PY, '--repo', repo, 'release', 'w1', '--reason', 'second release')
        self.assertEqual(r_idle.returncode, 0, r_idle.stdout + r_idle.stderr)
        self.assertIn('IDLE', r_idle.stdout)
        with open(q_path, 'rb') as f:
            self.assertEqual(f.read(), q_idle_bytes)

        # IN_PROGRESS lease on w2: prepare refuses naming slots.py release; release returns it to IDLE cleanly.
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=t2-w1', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        r_prep_inp = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T3', '--reserve')
        self.assertNotEqual(r_prep_inp.returncode, 0)
        self.assertIn('slots.py release', r_prep_inp.stderr)
        with open(l_path, 'rb') as f:
            ledger_before_w2 = f.read()
        w2 = os.path.join(wt_root, 'w2')
        w2_branch = git(w2, 'rev-parse', '--abbrev-ref', 'HEAD')
        r_rel_inp = run_py(SLOTS_PY, '--repo', repo, 'release', 'w2', '--reason', 'abandoned run')
        self.assertEqual(r_rel_inp.returncode, 0, r_rel_inp.stdout + r_rel_inp.stderr)
        lease_w2 = self._read_queue(sdir)['slots']['w2']
        self.assertEqual(lease_w2['status'], 'IDLE')
        self.assertEqual(lease_w2['reason'], 'abandoned run')
        for k in ('ticket_id', 'task_id', 'dispatch_state', 'reservation_id', 'release_on', 'pinned_at', 'base_sha', 'branch'):
            self.assertNotIn(k, lease_w2)
        self.assertEqual(git(w2, 'rev-parse', '--abbrev-ref', 'HEAD'), w2_branch)
        with open(l_path, 'rb') as f:
            self.assertEqual(f.read(), ledger_before_w2)

    def test_prepare_accepts_promoted_commit_after_squash(self):
        repo = make_team_repo(self.tmp, name='squashdemo')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        l_path = os.path.join(sdir, 'MERGE_LEDGER.jsonl')

        # 1) Promote T1 (candidate_sha == sha1) on main.
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        with open(os.path.join(w1, 'a.py'), 'w', encoding='utf-8') as f:
            f.write('A = 1\n')
        git(w1, 'add', 'a.py')
        git(w1, 'commit', '-m', 'feat: a')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1).returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1').returncode, 0)

        # 2) Build T2 with two commits (sha2_anc -> sha2) and promote via wave merge (candidate_sha=wave_sha, tickets={T2: sha2}).
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=tw2', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        with open(os.path.join(w2, 'b1.py'), 'w', encoding='utf-8') as f:
            f.write('B1 = 1\n')
        git(w2, 'add', 'b1.py')
        git(w2, 'commit', '-m', 'feat: b1')
        sha2_anc = git(w2, 'rev-parse', 'HEAD')
        with open(os.path.join(w2, 'b2.py'), 'w', encoding='utf-8') as f:
            f.write('B2 = 2\n')
        git(w2, 'add', 'b2.py')
        git(w2, 'commit', '-m', 'feat: b2')
        sha2 = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w2', '--task-id', 'tw2', '--worker-sha', sha2).returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T2', 'task_id=r2', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={sha2}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T2', 'task_id=r2', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T2', 'task_id=r2', f'candidate_sha={sha2}', 'verdict=APPROVED').returncode, 0)

        mt = git(repo, 'merge-tree', '--write-tree', sha1, sha2).splitlines()[0]
        wave_sha = git(repo, 'commit-tree', mt, '-p', sha1, '-p', sha2, '-m', 'merge T2')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', wave_sha, '--base', sha1, '--tickets', f'T2={sha2}').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wave_sha, '--expected-head', sha1, '--tickets', f'T2={sha2}').returncode, 0)

        # Leave w2 pointing at sha2_anc (an ancestor of ticket commit sha2) so no other branch holds sha2/wave_sha.
        git(w2, 'reset', '--hard', sha2_anc)

        # 3) Replace main with a single squash commit on top of base: none of sha1, sha2_anc, sha2, wave_sha is reachable from main!
        wave_tree = git(repo, 'rev-parse', f'{wave_sha}^{{tree}}')
        squash_sha = git(repo, 'commit-tree', wave_tree, '-p', base, '-m', 'squash merge T1 and T2')
        git(repo, 'reset', '--hard', squash_sha)
        self.assertNotEqual(subprocess.run(['git', '-C', repo, 'merge-base', '--is-ancestor', sha1, squash_sha]).returncode, 0)
        self.assertNotEqual(subprocess.run(['git', '-C', repo, 'merge-base', '--is-ancestor', sha2_anc, squash_sha]).returncode, 0)

        # 4) Without --force-reset-unpromoted, prepare resets w1 (holds promoted candidate_sha sha1) and w2 (holds ancestor sha2_anc of promoted ticket sha2).
        r_w1 = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', squash_sha)
        self.assertEqual(r_w1.returncode, 0, r_w1.stdout + r_w1.stderr)
        self.assertEqual(git(w1, 'rev-parse', 'HEAD'), squash_sha)

        r_w2 = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', squash_sha)
        self.assertEqual(r_w2.returncode, 0, r_w2.stdout + r_w2.stderr)
        self.assertEqual(git(w2, 'rev-parse', 'HEAD'), squash_sha)

        # 5) An unpromoted commit on w1 is still refused; malformed PROMOTE rows naming it are ignored.
        with open(os.path.join(w1, 'unp.py'), 'w', encoding='utf-8') as f:
            f.write('U = 1\n')
        git(w1, 'add', 'unp.py')
        git(w1, 'commit', '-m', 'unpromoted work')
        unp_sha = git(w1, 'rev-parse', 'HEAD')
        with open(l_path, 'a', encoding='utf-8', newline='\n') as f:
            for bad_row in (
                {'event': 'PROMOTE', 'candidate_sha': 123, 'tickets': {'TU': unp_sha}},
                {'event': 'PROMOTE', 'candidate_sha': unp_sha, 'tickets': ['not-a-dict']},
                {'event': 'PROMOTE', 'candidate_sha': unp_sha, 'tickets': {'TU': unp_sha}, 'family_independent': 'true'},
                {'event': 'PROMOTE', 'candidate_sha': unp_sha, 'tickets': {'TU': 'not-a-sha'}},
            ):
                f.write(json.dumps(bad_row) + '\n')
        r_unp = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', squash_sha)
        self.assertNotEqual(r_unp.returncode, 0)
        self.assertIn('strand unpromoted commit', r_unp.stderr)

        # 6) Corrupt ledger: prepare does NOT read ledger when commit is already kept (w2 at squash_sha),
        #    and leaves the base refusal when a commit would otherwise be refused (w1 reset to promoted sha1).
        with open(l_path, 'a', encoding='utf-8', newline='\n') as f:
            f.write('{corrupt-json\n')
        r_kept_corrupt = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', squash_sha)
        self.assertEqual(r_kept_corrupt.returncode, 0, r_kept_corrupt.stdout + r_kept_corrupt.stderr)

        git(w1, 'reset', '--hard', sha1)
        r_refuse_corrupt = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', squash_sha)
        self.assertNotEqual(r_refuse_corrupt.returncode, 0)
        self.assertIn('strand unpromoted commit', r_refuse_corrupt.stderr)
        self.assertNotIn('corrupt JSONL', r_refuse_corrupt.stderr)

    def test_wave_extra_commit_refused_without_wave_ticket(self):
        repo = make_team_repo(self.tmp, name='nowaveticket')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'HEAD')

        # Build and approve T1 on w1
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', base, '--ticket', 'T1', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=tw1', 'role=implementation', 'model=m21', 'slot=w1').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'f1.py'), 'w', encoding='utf-8') as f:
            f.write('A = 1\n')
        git(w1, 'add', 'f1.py')
        git(w1, 'commit', '-m', 'feat: t1')
        sha1 = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 'tw1', '--worker-sha', sha1).returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=T1', 'task_id=r1', 'role=review', 'model=m51', 'slot=w1-readonly', f'review_sha={sha1}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=T1', 'task_id=r1', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=T1', 'task_id=r1', f'candidate_sha={sha1}', 'verdict=APPROVED').returncode, 0)

        # Build an extra non-merge commit on top of a merge on w2 and record an APPROVED cross-family WAVE review for it
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'WAVE', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=twave', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        git(w2, 'merge', '--no-ff', sha1, '-m', 'merge T1')
        clean_merge = git(w2, 'rev-parse', 'HEAD')
        with open(os.path.join(w2, 'hand_edit.txt'), 'w', encoding='utf-8') as f:
            f.write('extra hand edit\n')
        git(w2, 'add', 'hand_edit.txt')
        git(w2, 'commit', '-m', 'chore: extra hand edit')
        wsha = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w2', '--task-id', 'twave', '--worker-sha', wsha).returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=rwave', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={wsha}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=WAVE', 'task_id=rwave', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=WAVE', 'task_id=rwave', f'candidate_sha={wsha}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', wsha, '--base', base, '--tickets', f'T1={sha1}').returncode, 0)

        # 1) --wave-ticket is no longer accepted by argparse
        r_flag = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wsha, '--expected-head', base, '--tickets', f'T1={sha1}', '--wave-ticket', 'WAVE')
        self.assertEqual(r_flag.returncode, 2)
        self.assertIn('unrecognized arguments', r_flag.stderr)

        # 2) Candidate with extra non-merge commit is refused even with APPROVED WAVE review
        r_extra = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', wsha, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertNotEqual(r_extra.returncode, 0)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), base)

        # 3) Candidate whose merge commit alters the merge-tree result is also refused even with APPROVED WAVE review
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', base, '--ticket', 'WAVE', '--reserve', '--force-reset-unpromoted').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=twave2', 'role=implementation', 'model=m21', 'slot=w2').returncode, 0)
        git(w2, 'merge', '--no-ff', '--no-commit', sha1)
        with open(os.path.join(w2, 'altered.txt'), 'w', encoding='utf-8') as f:
            f.write('altered merge tree\n')
        git(w2, 'add', 'altered.txt')
        git(w2, 'commit', '-m', 'merge T1 with hand edit')
        altered_merge = git(w2, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w2', '--task-id', 'twave2', '--worker-sha', altered_merge).returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DISPATCH', 'ticket=WAVE', 'task_id=rwave2', 'role=review', 'model=m51', 'slot=w2-readonly', f'review_sha={altered_merge}').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RECEIPT', 'ticket=WAVE', 'task_id=rwave2', 'status=APPROVED').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'REVIEW', 'ticket=WAVE', 'task_id=rwave2', f'candidate_sha={altered_merge}', 'verdict=APPROVED').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', altered_merge, '--base', base, '--tickets', f'T1={sha1}').returncode, 0)
        r_alt = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', altered_merge, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertNotEqual(r_alt.returncode, 0)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), base)

        # 4) Clean merge-tree candidate (tree == merge-tree --write-tree of its two parents) is still accepted
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', clean_merge, '--base', base, '--tickets', f'T1={sha1}').returncode, 0)
        r_clean = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', clean_merge, '--expected-head', base, '--tickets', f'T1={sha1}')
        self.assertEqual(r_clean.returncode, 0, r_clean.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'HEAD'), clean_merge)

    def test_private_mode_has_no_trust_anchor(self):
        repo = os.path.join(self.tmp, 'priv-no-anchor')
        os.makedirs(repo)
        git(repo, 'init', '-b', 'main')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'user.name', 'Test User')
        with open(os.path.join(repo, 'app.py'), 'w', encoding='utf-8') as f:
            f.write('V = 1\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-m', 'init')

        hooks_dir = os.path.join(repo, '.refinery', 'hooks')
        os.makedirs(hooks_dir, exist_ok=True)
        pp_path = os.path.join(hooks_dir, 'post_prepare.py')
        gs_path = os.path.join(hooks_dir, 'gate.py')
        with open(pp_path, 'w', encoding='utf-8') as f:
            f.write('print("pp-v1")\n')
        with open(gs_path, 'w', encoding='utf-8') as f:
            f.write('print("GATE_OK_V1")\n')

        answers = {
            'repo_name': 'priv-no-anchor',
            'mode': 'private',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -c "print(1)"',
            'gate_cmd': '',
            'gate_script': '.refinery/hooks/gate.py',
            'gate_success_regex': r'GATE_OK',
            'gate_count_regex': r'^GATE_OK_V1$',
            'post_prepare': '.refinery/hooks/post_prepare.py',
        }
        ans_path = os.path.join(self.tmp, 'priv-no-anchor-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)

        sdir = os.path.join(repo, '.refinery', 'state')
        hpath = os.path.join(sdir, 'host.json')
        head = git(repo, 'rev-parse', 'HEAD')

        # 1) init writes no host.json, re-init with QUEUE.json and no host.json succeeds without USER_DECISION.
        r_init1 = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init1.returncode, 0, r_init1.stderr)
        self.assertTrue(os.path.isfile(os.path.join(sdir, 'QUEUE.json')))
        self.assertFalse(os.path.exists(hpath))

        r_init2 = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init2.returncode, 0, r_init2.stderr)
        self.assertFalse(os.path.exists(hpath))

        # 2) --recover-anchor is refused as an unknown argument.
        r_flag = run_py(SLOTS_PY, '--repo', repo, 'init', '--recover-anchor')
        self.assertEqual(r_flag.returncode, 2)
        self.assertIn('unrecognized arguments', r_flag.stderr)

        def run_gate_receipt_key():
            r_g = run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', head, '--base', head, '--ticket', 'T0')
            self.assertEqual(r_g.returncode, 0, r_g.stdout + r_g.stderr)
            toks = [t for t in r_g.stdout.split() if t.startswith('result=')]
            self.assertEqual(len(toks), 1, r_g.stdout)
            # The path runs to the end of the [gate] PASS line, so a path with spaces is read whole.
            return os.path.basename(re.search(r'\[gate\] PASS .* result=(.+)', r_g.stdout).group(1))

        key0 = run_gate_receipt_key()

        # Prepare a flow change so flow.py start/submit/next are exercised after edits.
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'RUN_START', 'harness=t3-code', 'lead_model=m01', 'goal=priv').returncode, 0)
        cpath = os.path.join(self.tmp, 'c-priv.json')
        with open(cpath, 'w', encoding='utf-8') as f:
            json.dump({
                'change': 'C1', 'goal': 'Bump V.', 'scope': ['app.py'], 'tests': [],
                'criteria': [{'id': 'R1', 'by': 'review', 'text': 'V is bumped.'}],
            }, f)
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'plan', cpath).returncode, 0)

        # 3) A leftover host.json (even unparseable bytes) is neither read nor removed.
        stale_host = b'{stale host.json from earlier version - not json\n'
        with open(hpath, 'wb') as f:
            f.write(stale_host)

        # 4) Editing post_prepare hook, gate_script hook, and config.json on disk:
        #    prepare, gate, flow.py, and check.py --strict all succeed and each edit changes the receipt key.
        with open(pp_path, 'a', encoding='utf-8') as f:
            f.write('# edited post_prepare\n')
        r_p1 = run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', head, '--ticket', 'T0')
        self.assertEqual(r_p1.returncode, 0, r_p1.stderr)
        key1 = run_gate_receipt_key()
        self.assertNotEqual(key1, key0)
        r_c1 = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r_c1.returncode, 0, r_c1.stdout + r_c1.stderr)

        with open(gs_path, 'a', encoding='utf-8') as f:
            f.write('# edited gate_script\n')
        key2 = run_gate_receipt_key()
        self.assertNotIn(key2, (key0, key1))
        r_c2 = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r_c2.returncode, 0, r_c2.stdout + r_c2.stderr)

        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg_obj = json.load(f)
        cfg_obj['checks']['gate_timeout_seconds'] = 601
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg_obj, f, indent=2)
        r_st = run_py(FLOW_PY, '--repo', repo, 'start', 'C1', '--slot', 'w1', '--base', head, '--model', 'm21')
        self.assertEqual(r_st.returncode, 0, r_st.stdout + r_st.stderr)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'app.py'), 'w', encoding='utf-8') as f:
            f.write('V = 2\n')
        git(w1, 'add', 'app.py')
        git(w1, 'commit', '-m', 'feat: bump V')
        c1_sha = git(w1, 'rev-parse', 'HEAD')
        r_sub = run_py(FLOW_PY, '--repo', repo, 'submit', 'C1', '--sha', c1_sha)
        self.assertEqual(r_sub.returncode, 0, r_sub.stdout + r_sub.stderr)
        key3 = run_gate_receipt_key()
        self.assertEqual(len({key0, key1, key2, key3}), 4)
        r_c3 = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r_c3.returncode, 0, r_c3.stdout + r_c3.stderr)
        r_init3 = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init3.returncode, 0, r_init3.stderr)

        # Leftover host.json is untouched.
        self.assertTrue(os.path.isfile(hpath))
        with open(hpath, 'rb') as f:
            self.assertEqual(f.read(), stale_host)

        # 5) No script names host.json, anchor-drift or recover-anchor.
        for sroot in (REF_SCRIPTS, INIT_SCRIPTS):
            for fn in sorted(os.listdir(sroot)):
                if not fn.endswith('.py'):
                    continue
                with open(os.path.join(sroot, fn), encoding='utf-8') as f:
                    src = f.read()
                for forbidden in ('host.json', 'anchor-drift', 'recover-anchor'):
                    self.assertNotIn(forbidden, src, f'{fn} still mentions {forbidden!r}')

    def test_queue_has_no_integration_head(self):
        repo = make_team_repo(self.tmp, name='no-q-head')
        sdir = self._bootstrap_and_start(repo, harness='t3-code', lead_model='m01')
        base = git(repo, 'rev-parse', 'refs/heads/main')

        # 1) init creates QUEUE.json without integration_head; re-init does not add one; cp.py show omits it.
        self.assertNotIn('integration_head', self._read_queue(sdir))
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        self.assertNotIn('integration_head', self._read_queue(sdir))
        r_show = run_py(CP_PY, sdir, 'show')
        self.assertEqual(r_show.returncode, 0, r_show.stderr)
        self.assertNotIn('integration_head', r_show.stdout)

        # 2) slots.py promote appends PROMOTE row and does not add integration_head.
        sha1 = self._approve_t1(repo, sdir, base)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'gate', '--candidate', sha1, '--base', base, '--ticket', 'T1').returncode, 0)
        r_prom = run_py(SLOTS_PY, '--repo', repo, 'promote', '--candidate', sha1, '--expected-head', base, '--ticket', 'T1')
        self.assertEqual(r_prom.returncode, 0, r_prom.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), sha1)
        self.assertNotIn('integration_head', self._read_queue(sdir))
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), encoding='utf-8') as f:
            rows = [json.loads(ln) for ln in f if ln.strip()]
        self.assertTrue(any(r.get('event') == 'PROMOTE' and r.get('candidate_sha') == sha1 and r.get('target_branch') == 'main' for r in rows))

        # 3) flow.py land promotes without adding integration_head.
        cpath = os.path.join(self.tmp, 'c-land.json')
        with open(cpath, 'w', encoding='utf-8') as f:
            json.dump({
                'change': 'C1', 'goal': 'Add a note.', 'scope': ['note.txt'], 'tests': [],
                'criteria': [{'id': 'R1', 'by': 'review', 'text': 'note.txt exists.'}],
            }, f)
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'plan', cpath).returncode, 0)
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'start', 'C1', '--slot', 'w1', '--base', 'main', '--model', 'm21').returncode, 0)
        w1 = os.path.join(repo, '.refinery', 'worktrees', 'w1')
        with open(os.path.join(w1, 'note.txt'), 'w', encoding='utf-8') as f:
            f.write('hello\n')
        git(w1, 'add', 'note.txt')
        git(w1, 'commit', '-m', 'docs: add note')
        c1_sha = git(w1, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'submit', 'C1', '--sha', c1_sha).returncode, 0)
        with mock.patch.dict(os.environ, dict(TMPDIR=self.tmp, TEMP=self.tmp, TMP=self.tmp)):
            self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'review', 'C1', '--model', 'm51').returncode, 0)
        vpath = os.path.join(self.tmp, 'v-land.json')
        with open(vpath, 'w', encoding='utf-8') as f:
            json.dump({'review_sha': c1_sha, 'answers': [{'id': 'R1', 'answer': 'pass', 'evidence': 'note.txt added'}], 'notes': []}, f)
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'verdict', 'C1', '--file', vpath).returncode, 0)
        r_land = run_py(FLOW_PY, '--repo', repo, 'land', 'C1')
        self.assertEqual(r_land.returncode, 0, r_land.stdout + r_land.stderr)
        self.assertEqual(git(repo, 'rev-parse', 'refs/heads/main'), c1_sha)
        self.assertNotIn('integration_head', self._read_queue(sdir))

        # 4) Moving the integration branch outside the kit produces a baseline receipt warning in check.py --strict.
        with open(os.path.join(repo, 'outside.txt'), 'w', encoding='utf-8') as f:
            f.write('out-of-band commit\n')
        git(repo, 'add', 'outside.txt')
        git(repo, 'commit', '-m', 'chore: outside commit')
        outside_sha = git(repo, 'rev-parse', 'refs/heads/main')
        r_chk = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_chk.returncode, 0, r_chk.stdout + r_chk.stderr)
        res = json.loads(r_chk.stdout)
        self.assertTrue(res['ok'])
        self.assertEqual(res['warnings'], [baseline_warning(repo, outside_sha)])

        # 5) An earlier-version QUEUE.json that has integration_head is accepted by every command,
        #    cp.py show omits integration_head, and check.py --strict reports the same baseline receipt warning.
        q_legacy = self._read_queue(sdir)
        q_legacy['integration_head'] = base
        with open(os.path.join(sdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(q_legacy, f, indent=2)
        r_show2 = run_py(CP_PY, sdir, 'show')
        self.assertEqual(r_show2.returncode, 0, r_show2.stderr)
        self.assertNotIn('integration_head', r_show2.stdout)
        r_chk2 = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_chk2.returncode, 0, r_chk2.stdout + r_chk2.stderr)
        self.assertEqual(json.loads(r_chk2.stdout)['warnings'], [baseline_warning(repo, outside_sha)])
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', outside_sha, '--ticket', 'T2', '--reserve').returncode, 0)
        self.assertEqual(run_py(CP_PY, sdir, 'event', 'DECISION', 'what=accept legacy queue').returncode, 0)
        self.assertEqual(run_py(FLOW_PY, '--repo', repo, 'next').returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'release', 'w1', '--reason', 'done').returncode, 0)

        # 6) Pending post-CAS journal: check.py --reconcile appends missing PROMOTE row, removes journal,
        #    and does not add integration_head to QUEUE.json.
        q_clean = self._read_queue(sdir)
        q_clean.pop('integration_head', None)
        with open(os.path.join(sdir, 'QUEUE.json'), 'w', encoding='utf-8') as f:
            json.dump(q_clean, f, indent=2)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w2', '--base', outside_sha, '--ticket', 'TREC').returncode, 0)
        w2 = os.path.join(repo, '.refinery', 'worktrees', 'w2')
        with open(os.path.join(w2, 'rec.txt'), 'w', encoding='utf-8') as f:
            f.write('reconciled\n')
        git(w2, 'add', 'rec.txt')
        git(w2, 'commit', '-m', 'feat: post-cas commit')
        rec_sha = git(w2, 'rev-parse', 'HEAD')
        git(repo, 'update-ref', 'refs/heads/main', rec_sha, outside_sha)
        git(repo, 'read-tree', '-u', '-m', outside_sha, rec_sha)
        jpath = os.path.join(sdir, '.promote.journal.json')
        with open(jpath, 'w', encoding='utf-8') as f:
            json.dump({
                'phase': 'PRE_CAS', 'target_branch': 'main', 'target_ref': 'refs/heads/main',
                'target_worktree': os.path.realpath(repo), 'expected_head': outside_sha,
                'candidate_sha': rec_sha, 'ticket_shas': {'TREC': rec_sha},
                'is_integration_branch': True, 'family_independent': True,
            }, f)
        r_rec = run_py(CHECK_PY, '--repo', repo, '--reconcile')
        self.assertEqual(r_rec.returncode, 0, r_rec.stdout + r_rec.stderr)
        self.assertFalse(os.path.exists(jpath))
        self.assertNotIn('integration_head', self._read_queue(sdir))
        with open(os.path.join(sdir, 'MERGE_LEDGER.jsonl'), encoding='utf-8') as f:
            rows2 = [json.loads(ln) for ln in f if ln.strip()]
        self.assertTrue(any(
            r.get('event') == 'PROMOTE' and r.get('candidate_sha') == rec_sha and r.get('tickets') == {'TREC': rec_sha}
            for r in rows2
        ))

    def test_private_mode_still_validates_hooks(self):
        repo = os.path.join(self.tmp, 'priv-hook-val')
        os.makedirs(repo)
        git(repo, 'init', '-b', 'main')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'user.name', 'Test User')
        with open(os.path.join(repo, 'app.py'), 'w', encoding='utf-8') as f:
            f.write('V = 1\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-m', 'init')

        hooks_dir = os.path.join(repo, '.refinery', 'hooks')
        os.makedirs(hooks_dir, exist_ok=True)
        with open(os.path.join(hooks_dir, 'gate.py'), 'w', encoding='utf-8') as f:
            f.write('print("GATE_OK")\n')
        with open(os.path.join(hooks_dir, 'gate.txt'), 'w', encoding='utf-8') as f:
            f.write('not a valid hook extension\n')

        answers = {
            'repo_name': 'priv-hook-val',
            'mode': 'private',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -c "print(1)"',
            'gate_cmd': '',
            'gate_script': '.refinery/hooks/gate.py',
            'gate_success_regex': r'GATE_OK',
            'gate_count_regex': r'^GATE_OK$',
        }
        ans_path = os.path.join(self.tmp, 'priv-hook-val-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)

        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg_obj = json.load(f)
        cfg_obj['checks']['gate_script'] = '.refinery/hooks/gate.txt'
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg_obj, f, indent=2)

        r_chk = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertNotEqual(r_chk.returncode, 0, r_chk.stdout + r_chk.stderr)
        self.assertIn('private-mode hooks failed trusted hook validation (see the message above)', r_chk.stdout)
        self.assertNotIn('host.json', r_chk.stdout + r_chk.stderr)

        r_rcpt = run_py(SLOTS_PY, '--repo', repo, 'receipt', 'w1', '--task-id', 't1', '--worker-sha', '0' * 40)
        self.assertNotEqual(r_rcpt.returncode, 0, r_rcpt.stdout + r_rcpt.stderr)
        self.assertIn('extension must be one of', r_rcpt.stderr)

        r_flow = run_py(FLOW_PY, '--repo', repo, 'start', 'C1', '--slot', 'w1', '--base', 'main', '--model', 'm21')
        self.assertNotEqual(r_flow.returncode, 0, r_flow.stdout + r_flow.stderr)
        self.assertIn('extension must be one of', r_flow.stderr)

        cfg_obj['checks']['gate_script'] = '.refinery/hooks/gate.py'
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg_obj, f, indent=2)
        r_chk_ok = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertEqual(r_chk_ok.returncode, 0, r_chk_ok.stdout + r_chk_ok.stderr)


if __name__ == '__main__':
    unittest.main()
