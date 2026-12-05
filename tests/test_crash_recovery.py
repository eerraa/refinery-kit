"""Recovery of interrupted gate, ledger and promotion operations."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from test_flow import CHECK_PY, CP_PY, FLOW_PY, SLOTS_PY, _load, git, make_repo, run_py


class TestCrashRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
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
        queue = self.sdir / 'QUEUE.json'
        dispatch = [('ticket', 'T1'), ('task_id', 'T1-w1'), ('slot', 'w1'),
                    ('role', 'writer'), ('model', 'openai/gpt-pro')]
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

        _state.append_event_locked(str(self.sdir), 'DISPATCH', dispatch)
        with mock.patch.object(_state, 'write_json', side_effect=InterruptedError('before queue write')):
            with self.assertRaisesRegex(InterruptedError, 'before queue write'):
                _state.append_event_locked(str(self.sdir), 'RECEIPT', receipt)
        self.assertEqual(json.loads(queue.read_bytes())['slots']['w1'], lease)
        self.assertEqual(json.loads(self.ledger.read_bytes().splitlines()[-1])['event'], 'RECEIPT')
        r = run_py(SLOTS_PY, '--repo', self.repo, 'prepare', 'w1', '--base', self.base)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn('slots.py release', r.stderr)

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
        self.assertEqual(len(warnings), 3, warnings)
        for path in (stale, orphan):
            matching = [w for w in warnings if path.name in w]
            self.assertEqual(len(matching), 1, warnings)
            self.assertIn('gate worktree', matching[0])
            self.assertIn('unless a gate is running', matching[0])
            self.assertIn('check.py --reconcile', matching[0])
        self.assertTrue(any(external.name in w and 'unmanaged/external' in w for w in warnings))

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
