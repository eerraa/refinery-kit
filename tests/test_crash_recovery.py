"""Recovery of interrupted gate, ledger and promotion operations."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from _roster_fixture import use_roster
from test_flow import CHECK_PY, CP_PY, FLOW_PY, REF_SCRIPTS, SLOTS_PY, WRITER, _load, git, make_repo, run_py
from test_slots import baseline_warning


class TestCrashRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        use_roster(self, tmp.name)
        self.repo = make_repo(tmp.name)
        self.base = git(self.repo, 'rev-parse', 'HEAD')
        self.wt_root = Path(self.repo, '.refinery', 'worktrees')
        self.sdir = Path(self.repo, '.refinery', 'state')
        self.ledger = self.sdir / 'MERGE_LEDGER.jsonl'
        self.archive = self.sdir / 'MERGE_LEDGER.torn'
        self.ok(run_py(SLOTS_PY, '--repo', self.repo, 'init'))

    def ok(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def check(self, *args):
        return run_py(CHECK_PY, '--repo', self.repo, *args)

    def event(self, *args):
        return run_py(CP_PY, str(self.sdir), 'event', *args)

    def flow(self, *args):
        return run_py(FLOW_PY, '--repo', self.repo, *args)

    def contract_input(self, name, change, **fields):
        obj = dict(change=change, goal='A change', scope=['app.py'], tests=[],
                   criteria=[dict(id='R1', by='review', text='Review the change.')])
        obj.update(fields)
        path = Path(self.repo).parent / f'{name}.json'
        path.write_bytes((json.dumps(obj, indent=2) + '\r\n').encode('utf-8-sig'))
        return path

    def revision(self, source):
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        return self.sdir / 'contract_revisions' / f'{digest}.json'

    def interrupt_plan(self, source, path, after):
        code = """
import os
import sys
from argparse import Namespace

scripts, repo, sdir, source, revision, contract, after = sys.argv[1:]
sys.path.insert(0, scripts)
import flow

def stop(*args):
    os._exit(73)

write = flow.write_bytes
def stop_at_write(path, raw):
    if path == (revision if after == 'prior revision' else contract):
        stop()
    write(path, raw)

if after == 'new revision':
    flow.append_event_unlocked = stop
else:
    flow.write_bytes = stop_at_write
flow.cmd_plan(Namespace(file=source), repo, sdir)
"""
        r = run_py('-c', code, REF_SCRIPTS, self.repo, str(self.sdir), str(source),
                   str(self.revision(source)), str(path), after)
        self.assertEqual(r.returncode, 73, r.stdout + r.stderr)

    def leftover(self, name='.g-0123abcd'):
        path = self.wt_root / name
        git(self.repo, 'worktree', 'add', '--detach', str(path), self.base)
        return path

    def assert_unregistered(self, path):
        registered = git(self.repo, 'worktree', 'list', '--porcelain')
        self.assertNotIn(path.name, registered)
        self.assertFalse(os.path.lexists(path))

    def test_reconcile_preserves_ledger_prefix_and_archives_torn_bytes(self):
        archive = b'previous crash\n'
        self.archive.write_bytes(archive)
        for boundary, tail in (
            (b'', b'{'),
            (b'\n', b' ' * 5000),
            (b'\r\n', b'{"text":"\xc3'),
            (b'\r', b'{"x":'),
        ):
            with self.subTest(boundary=boundary):
                prefix = b'{"event":"DECISION","what":"kept"}' + boundary if boundary else b''
                self.ledger.write_bytes(prefix + tail)
                for r in (
                    run_py(FLOW_PY, '--repo', self.repo, 'next'),
                    self.event('DECISION', 'what=refused'),
                    self.check('--strict'),
                ):
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn('MERGE_LEDGER.jsonl', r.stdout + r.stderr)
                    self.assertIn('check.py --reconcile', r.stdout + r.stderr)
                self.ok(run_py(CP_PY, str(self.sdir), 'show'))
                r = run_py(CP_PY, str(self.sdir), 'init')
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn('already exists', r.stderr)
                self.assertEqual(self.ledger.read_bytes(), prefix + tail)
                out = self.ok(self.check('--reconcile')).splitlines()
                self.assertEqual(len(out), 2)
                self.assertIn('MERGE_LEDGER.jsonl', out[0])
                self.assertIn('MERGE_LEDGER.torn', out[0])
                self.assertEqual(self.ledger.read_bytes(), prefix)
                archive += tail + b'\n'
                self.assertEqual(self.archive.read_bytes(), archive)
                self.ok(self.event('DECISION', 'what=recovered'))

    def test_reconcile_only_changes_torn_final_lines(self):
        for row, message in (
            (b'{"event":"DECISION","what":"untouched"}', None),
            (b'[]', 'non-object JSONL row'),
            (b'{"unfinished":\r{}', 'corrupt JSONL'),
            (b'{"unfinished":\r\n', 'corrupt JSONL'),
        ):
            with self.subTest(row=row):
                self.ledger.write_bytes(row)
                self.assertEqual(self.ok(self.check('--reconcile')),
                                 '[reconcile] OK no pending promotion journal\n')
                self.assertEqual(self.ledger.read_bytes(), row)
                self.assertFalse(self.archive.exists())
                r = self.event('DECISION', 'what=append')
                if message is None:
                    self.ok(r)
                    self.assertTrue(self.ledger.read_bytes().startswith(row + b'\n{'))
                else:
                    self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                    self.assertIn(message, r.stderr)
                    self.assertNotIn('check.py --reconcile', r.stderr)
                    self.assertEqual(self.ledger.read_bytes(), row)

        earlier = b'{"unfinished":\r\n{}\r'
        self.ledger.write_bytes(earlier + b'{')
        self.ok(self.check('--reconcile'))
        self.assertEqual(self.ledger.read_bytes(), earlier)
        self.assertIn('corrupt JSONL', self.event('DECISION', 'what=blocked').stderr)

        wt = self.wt_root / 'w1'
        git(str(wt), 'commit', '--allow-empty', '-m', 'unpromoted')
        self.ledger.write_bytes(b'{"unfinished":')
        r = run_py(SLOTS_PY, '--repo', self.repo, 'prepare', 'w1', '--base', self.base)
        self.assertIn('strand unpromoted commit', r.stderr)
        self.assertNotIn('check.py --reconcile', r.stderr)

    def test_dispatch_binds_before_append_and_receipt_releases_after_append(self):
        _load('check_crash_test', 'check.py')
        import _state

        self.ok(run_py(SLOTS_PY, '--repo', self.repo, 'prepare', 'w1',
                       '--base', self.base, '--ticket', 'T1', '--reserve'))
        self.ok(self.check('--strict'))
        queue = self.sdir / 'QUEUE.json'
        dispatch = [('ticket', 'T1'), ('task_id', 'T1-w1'), ('slot', 'w1'),
                    ('role', 'writer'), ('model', 'm51')]
        receipt = [('ticket', 'T1'), ('task_id', 'T1-w1'), ('status', 'READY')]

        original = self.ledger.read_bytes()
        real_open = open

        def stop_before_append(path, mode='r', *args, **kwargs):
            if path == str(self.ledger) and mode == 'a':
                raise InterruptedError('before dispatch append')
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(_state, 'open', side_effect=stop_before_append, create=True):
            with self.assertRaisesRegex(InterruptedError, 'before dispatch append'):
                _state.append_event_locked(str(self.sdir), 'DISPATCH', dispatch)
        lease = json.loads(queue.read_bytes())['slots']['w1']
        self.assertEqual((lease['task_id'], lease['dispatch_state']), ('T1-w1', 'DISPATCHED'))
        self.assertEqual(self.ledger.read_bytes(), original)
        r = self.check('--strict')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("slot 'w1'", r.stdout)
        self.assertIn("'T1-w1'", r.stdout)
        self.assertIn('slots.py release w1 --reason TEXT', r.stdout)
        self.assertIn('flow.py start or fix', r.stdout)
        self.assertIn('cp.py event DISPATCH', r.stdout)
        self.ok(self.check('--bootstrap'))

        _state.append_event_locked(str(self.sdir), 'DISPATCH', dispatch)
        self.ok(self.check('--strict'))
        with (mock.patch.object(_state, 'write_json', side_effect=InterruptedError('before queue write')),
              mock.patch.object(os, 'fsync', wraps=os.fsync) as sync):
            with self.assertRaisesRegex(InterruptedError, 'before queue write'):
                _state.append_event_locked(str(self.sdir), 'RECEIPT', receipt)
            sync.assert_called_once()
        self.assertEqual(json.loads(queue.read_bytes())['slots']['w1'], lease)
        self.assertEqual(json.loads(self.ledger.read_bytes().splitlines()[-1])['event'], 'RECEIPT')
        r = run_py(SLOTS_PY, '--repo', self.repo, 'prepare', 'w1', '--base', self.base)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('slots.py release', r.stderr)

    def test_interrupted_plan_recovers_first_plan_and_writer_completion(self):
        path = self.sdir / 'contracts' / 'C1.json'
        first = self.contract_input('first', 'C1')
        first_revision = self.revision(first)
        prior = self.ledger.read_bytes()
        self.interrupt_plan(first, path, 'new revision')
        self.assertEqual(first_revision.read_bytes(), first.read_bytes())
        self.assertEqual(self.ledger.read_bytes(), prior)
        self.assertFalse(path.exists())
        self.assertNotIn('C1 state=', self.ok(self.flow('next')))
        self.assertIn('warnings=1', self.ok(self.check('--strict')))
        self.assertNotIn('restored contract', self.ok(self.check('--reconcile')))
        self.assertFalse(path.exists())

        self.interrupt_plan(first, path, 'decision')
        self.assertFalse(path.exists())
        self.assertEqual(json.loads(self.ledger.read_bytes().splitlines()[-1])['contract_sha256'], first_revision.stem)
        for args in (('next',), ('next', 'C1')):
            self.assertIn('C1 state=PLANNED', self.ok(self.flow(*args)))
        self.assertRegex(self.ok(self.flow('report')), r'C1 .*state=PLANNED')
        other_case = self.contract_input('case', 'c1')
        before = self.ledger.read_bytes()
        r = self.flow('plan', str(other_case))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('differs from c1 only in case', r.stderr)
        self.assertEqual(self.ledger.read_bytes(), before)
        self.assertFalse(self.revision(other_case).exists())
        start = ('start', 'C1', '--slot', 'w1', '--base', self.base, '--model', WRITER)
        r = self.flow(*start)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('run check.py --reconcile', r.stderr)
        self.assert_reconciles_plan(path, first)
        self.ok(self.flow('plan', str(first)))

        self.ok(self.event('RUN_START', 'harness=t3-code', 'lead_model=m21'))
        self.ok(self.flow(*start))
        start_contract = json.loads(first.read_bytes())
        completed = self.contract_input('completed', 'C1', tests=['def test_add'], criteria=[
            *start_contract['criteria'], dict(id='R2', by='review', text='Review the added criterion.'),
        ])
        completion_revision = self.revision(completed)
        prior = self.ledger.read_bytes()
        first_revision.unlink()
        self.interrupt_plan(completed, path, 'prior revision')
        self.assertEqual(first_revision.read_bytes(), first.read_bytes())
        self.assertFalse(completion_revision.exists())
        self.assertEqual(path.read_bytes(), first.read_bytes())
        self.assertEqual(self.ledger.read_bytes(), prior)
        self.assertIn('warnings=1', self.ok(self.check('--strict')))
        self.assertNotIn('restored contract', self.ok(self.check('--reconcile')))

        self.interrupt_plan(completed, path, 'new revision')
        self.assertEqual(completion_revision.read_bytes(), completed.read_bytes())
        self.assertEqual(path.read_bytes(), first.read_bytes())
        self.assertEqual(self.ledger.read_bytes(), prior)
        self.assertIn('warnings=1', self.ok(self.check('--strict')))
        self.assertNotIn('restored contract', self.ok(self.check('--reconcile')))

        self.interrupt_plan(completed, path, 'decision')
        self.assertEqual(path.read_bytes(), first.read_bytes())
        self.assertEqual(json.loads(self.ledger.read_bytes().splitlines()[-1])['contract_sha256'], completion_revision.stem)
        for args in (('plan', str(completed)), ('submit', 'C1', '--sha', self.base)):
            r = self.flow(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn('run check.py --reconcile', r.stderr)
        self.assert_reconciles_plan(path, completed)
        self.ok(self.flow('plan', str(completed)))
        self.assertIn('C1 state=BUILDING', self.ok(self.flow('next', 'C1')))
        self.assertEqual(json.loads(path.read_bytes())['criteria'][:1], start_contract['criteria'])
        self.assertNotIn(b'USER_DECISION', self.ledger.read_bytes())

    def assert_reconciles_plan(self, path, source):
        revision = self.revision(source)
        ledger = self.ledger.read_bytes()
        r = self.check('--strict')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('contract for C1', r.stdout)
        self.assertIn('run check.py --reconcile', r.stdout)
        self.ok(self.check('--bootstrap'))
        r = self.check('--reconcile')
        self.assertIn(f'[reconcile] restored contract {path} from {revision}', self.ok(r))
        self.assertEqual(r.stderr, '')
        self.assertEqual(path.read_bytes(), source.read_bytes())
        saved = (path.stat().st_mtime_ns, revision.stat().st_mtime_ns)
        r = self.check('--reconcile')
        self.assertNotIn('restored contract', self.ok(r))
        self.assertEqual(r.stderr, '')
        self.assertEqual((path.stat().st_mtime_ns, revision.stat().st_mtime_ns), saved)
        self.assertEqual(self.ledger.read_bytes(), ledger)
        self.assertIn('warnings=1', self.ok(self.check('--strict')))

    def test_reconcile_backfills_legacy_contract_and_rejects_unverified_revision(self):
        source = self.contract_input('legacy', 'C1')
        self.ok(self.flow('plan', str(source)))
        path = self.sdir / 'contracts' / 'C1.json'
        revision = self.revision(source)
        revision.unlink()
        r = self.check('--reconcile')
        self.assertEqual(self.ok(r), '[reconcile] OK no pending promotion journal\n')
        self.assertEqual(r.stderr, '')
        self.assertEqual(revision.read_bytes(), source.read_bytes())
        legacy_only = path.with_name('UNPLANNED.json')
        legacy_only.write_bytes(b'{}')
        self.assertIn('UNPLANNED state=UNPLANNED', self.ok(self.flow('next', 'UNPLANNED')))
        self.assertRegex(self.ok(self.flow('report')), r'UNPLANNED .*state=UNPLANNED')

        path.write_bytes(b'{')
        start = ('start', 'C1', '--slot', 'w1', '--base', self.base, '--model', WRITER)
        self.assertIn('run check.py --reconcile', self.flow(*start).stderr)
        revision.write_bytes(b'unverified')
        out = self.ok(self.check('--strict'))
        self.assertIn('errors=0 warnings=2', out)
        self.assertIn('contract for C1', out)
        r = self.check('--reconcile')
        self.assertEqual(self.ok(r), '[reconcile] OK no pending promotion journal\n')
        self.assertEqual(len(r.stderr.splitlines()), 1)
        self.assertIn('contract for C1', r.stderr)
        self.assertEqual(path.read_bytes(), b'{')
        self.assertEqual(revision.read_bytes(), b'unverified')
        r = self.flow(*start)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('is not UTF-8 JSON', r.stderr)
        self.assertNotIn('check.py --reconcile', r.stderr)
        self.ok(self.flow('plan', str(source)))
        self.assertEqual(revision.read_bytes(), source.read_bytes())

    def test_unreadable_ledger_defers_contract_and_lease_diagnostics(self):
        source = self.contract_input('first', 'C1')
        self.ok(self.flow('plan', str(source)))
        path = self.sdir / 'contracts' / 'C1.json'
        path.unlink()
        queue = self.sdir / 'QUEUE.json'
        q = json.loads(queue.read_bytes())
        q['slots']['w1'] = dict(status='IN_PROGRESS', dispatch_state='DISPATCHED', task_id='disconnected')
        queue.write_text(json.dumps(q), encoding='utf-8')
        valid = self.ledger.read_bytes()
        interior = valid + b'invalid JSONL\n'
        self.ledger.write_bytes(interior + b'{')
        r = self.check('--strict')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('torn last line', r.stdout)
        self.assertNotIn('contract for C1', r.stdout)
        self.assertNotIn('disconnected', r.stdout)
        r = self.check('--reconcile')
        self.assertIn('saved torn last line', self.ok(r))
        self.assertNotIn('restored contract', r.stdout)
        self.assertEqual(r.stderr, '')
        self.assertEqual(self.ledger.read_bytes(), interior)
        self.assertFalse(path.exists())
        r = self.check('--strict')
        self.assertIn('errors=0 warnings=1', self.ok(r))
        self.assertEqual(r.stderr, '')
        self.ledger.write_bytes(valid)
        r = self.check('--strict')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('contract for C1', r.stdout)
        self.assertIn('disconnected', r.stdout)

    def test_gate_prunes_leftovers_before_starting_its_timer(self):
        stale = self.leftover()
        external = self.leftover('.g-1111111A')
        orphan = self.wt_root / '.g-22222222'
        orphan.write_text('gate entry', encoding='utf-8')
        _load('check_crash_test', 'check.py')
        import _gate

        with _gate.gate_lock(str(self.sdir)):
            report = json.loads(self.ok(self.check('--strict', '--json')))
        warnings = report['warnings']
        self.assertEqual(len(warnings), 4, warnings)
        for path in (stale, orphan):
            matching = [w for w in warnings if path.name in w]
            self.assertEqual(len(matching), 1, warnings)
            self.assertIn('gate worktree', matching[0])
            self.assertIn('unless a gate is running', matching[0])
            self.assertIn('check.py --reconcile', matching[0])
        self.assertIn('1 unmanaged worktree detected. The kit leaves them alone. Use --json to list them.', warnings)
        self.assertIn(baseline_warning(self.repo, self.base), warnings)
        self.assertEqual(report['unmanaged_worktrees'], [{'path': os.path.realpath(external), 'branch': 'detached'}])

        monotonic = _gate.time.monotonic

        def at_timer():
            self.assert_unregistered(stale)
            self.assertFalse(orphan.exists())
            self.assertTrue(external.is_dir())
            return monotonic()

        timer = mock.Mock(monotonic=at_timer)
        with mock.patch.object(_gate, 'time', timer):
            result = _gate.execute_gate(self.repo, None, self.base, self.base, ticket='T1')
        self.assertTrue(result['passed'], result['reasons'])
        self.assertEqual(result['record']['exit_code'], 0)
        self.assertIsNone(result['record']['cleanup_error'])

    def test_gate_and_reconcile_handle_leftover_cleanup_failure(self):
        check = _load('reconcile_crash_test', 'check.py')
        import _gate

        candidate = (self.repo, None, self.base, self.base)
        first = _gate.execute_gate(*candidate, ticket='T1')
        stale = self.leftover()
        real_cleanup = _gate.safe_cleanup_temp_worktree

        def fail_leftover(root, path, *args, **kwargs):
            if os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(stale)):
                raise PermissionError('test leftover access denied')
            return real_cleanup(root, path, *args, **kwargs)

        with mock.patch.object(_gate, 'safe_cleanup_temp_worktree', side_effect=fail_leftover):
            result = _gate.execute_gate(*candidate, ticket='T1')
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(check.reconcile(self.repo), 2)
        self.assertTrue(result['passed'], result['reasons'])
        self.assertEqual(result['reasons'], [])
        self.assertIsNone(result['record']['cleanup_error'])
        self.assertEqual(result['record'].keys(), first['record'].keys())
        self.assertEqual(result['result_path'], first['result_path'])
        self.assertIn(stale.name, stderr.getvalue())
        self.assertIn('test leftover access denied', stderr.getvalue())
        self.assertTrue(stale.is_dir())

    def test_reconcile_unlinks_gate_entries_before_finishing_promotion(self):
        stale = self.leftover()
        linked = self.wt_root / '.g-44444444'
        sentinel = Path(self.repo, '.refinery', 'outside-gate')
        sentinel.mkdir()
        keep = sentinel / 'keep'
        keep.write_bytes(b'untouched')
        if os.name == 'nt':
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(linked), str(sentinel)],
                           check=True, capture_output=True)
        else:
            linked.symlink_to(sentinel, target_is_directory=True)
        git(self.repo, 'commit', '--allow-empty', '-m', 'post-CAS candidate')
        candidate = git(self.repo, 'rev-parse', 'HEAD')
        journal = self.sdir / '.promote.journal.json'
        journal.write_text(json.dumps({
            'target_branch': 'main', 'target_ref': 'refs/heads/main', 'target_worktree': self.repo,
            'expected_head': self.base, 'candidate_sha': candidate, 'ticket_shas': {'T1': candidate},
            'family_independent': True,
        }), encoding='utf-8')
        prefix = b'{"event":"DECISION","what":"kept"}\r\n'
        self.ledger.write_bytes(prefix + b'{"event":"PROM')
        lines = self.ok(self.check('--reconcile')).splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertIn('MERGE_LEDGER.torn', lines[0])
        self.assertIn(stale.name, lines[1])
        self.assertIn(linked.name, lines[2])
        self.assertIn('finalized promotion', lines[3])
        self.assert_unregistered(stale)
        self.assertFalse(os.path.lexists(linked))
        self.assertEqual(keep.read_bytes(), b'untouched')
        self.assertFalse(journal.exists())
        self.assertTrue(self.ledger.read_bytes().startswith(prefix))
        self.assertEqual(json.loads(self.ledger.read_bytes().splitlines()[1])['event'], 'PROMOTE')

    def test_reconcile_requires_both_locks_and_a_successful_archive(self):
        check = _load('reconcile_crash_test', 'check.py')
        import _gate
        import _state

        torn = b'{"unfinished":'
        self.ledger.write_bytes(torn)
        leftover = self.wt_root / '.g-55555555'
        leftover.mkdir()
        actual_gate_lock = check.gate_lock
        with (
            mock.patch.object(check, 'gate_lock', side_effect=lambda sdir: actual_gate_lock(sdir, timeout=0)),
            mock.patch.object(check, 'locked', side_effect=lambda sdir: _state.locked(sdir, timeout=0)) as cp_lock,
        ):
            for lock, name in ((_gate.gate_lock, '.gate.lock'), (_state.locked, '.cp.lock')):
                with self.subTest(lock=name), lock(str(self.sdir)):
                    stderr = io.StringIO()
                    with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as cm:
                        check.reconcile(self.repo)
                    self.assertEqual(cm.exception.code, 2)
                    self.assertIn(name, stderr.getvalue())
                    if name == '.gate.lock':
                        cp_lock.assert_not_called()
        self.assertEqual(self.ledger.read_bytes(), torn)
        self.assertFalse(self.archive.exists())
        self.archive.mkdir()
        r = self.check('--reconcile')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('MERGE_LEDGER.torn', r.stderr)
        self.assertEqual(self.ledger.read_bytes(), torn)
        self.assertTrue(leftover.is_dir())


class TestStateDurability(unittest.TestCase):
    def test_atomic_state_writes_sync_before_replace_and_sync_directories(self):
        _load('durability_test', 'check.py')
        import _fs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, write, value, expected in (
                ('bytes', _fs.write_bytes, b'exact bytes', b'exact bytes'),
                ('json', _fs.write_json, {'value': 'a'}, b'{\n  "value": "a"\n}\n'),
            ):
                with self.subTest(name=name):
                    parent = root / name
                    directory = parent / 'nested'
                    path = directory / 'state'
                    temporary = path.with_name(f'{path.name}.{os.getpid()}.tmp')
                    dirs_synced = []

                    def sync(fd):
                        st = os.fstat(fd)
                        if stat.S_ISDIR(st.st_mode):
                            self.assertEqual(path.read_bytes(), expected)
                            dirs_synced.append((st.st_dev, st.st_ino))
                            raise OSError('directory fsync unsupported')
                        self.assertFalse(path.exists())
                        self.assertEqual(temporary.read_bytes(), expected)

                    with mock.patch.object(os, 'fsync', side_effect=sync) as fsync:
                        write(path, value)
                    self.assertEqual(path.read_bytes(), expected)
                    expected_dirs = [directory, parent, root] if os.name == 'posix' else []
                    self.assertEqual(fsync.call_count, 1 + len(expected_dirs))
                    self.assertEqual(dirs_synced, [(p.stat().st_dev, p.stat().st_ino) for p in expected_dirs])

    def test_ledger_syncs_every_append_and_state_directory_on_creation(self):
        _load('ledger_durability_test', 'check.py')
        import _state

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp, 'MERGE_LEDGER.jsonl')
            calls = []

            def sync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    calls.append(('directory', ledger.exists()))
                elif ledger.exists():
                    calls.append(('ledger', json.loads(ledger.read_bytes().splitlines()[-1])['what']))
                else:
                    calls.append(('queue', False))

            posix = os.name == 'posix'
            with mock.patch.object(os, 'fsync', side_effect=sync):
                _state.init_queue_unlocked(tmp, allow_existing=True, sync_ledger=True)
                self.assertTrue(ledger.is_file())
                self.assertEqual(calls, [('queue', False)] + ([('directory', False), ('directory', True)] if posix else []))
                ledger.unlink()
                calls.clear()
                for description in ('first', 'second'):
                    _state.append_event_locked(tmp, 'DECISION', [('what', description)])
                self.assertEqual(calls, [('ledger', 'first')] + ([('directory', True)] if posix else []) + [('ledger', 'second')])
