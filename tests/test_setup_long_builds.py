"""C build discovery and long-running gate regressions."""
import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tests import test_flow as fixtures
from tests.test_init_and_check import (
    DISCOVER_PY, INIT_SCRIPTS, RENDER_PY, SLOTS_PY, _rmtree_force, init_repo, run_py,
)

check = fixtures._load('build_test_check', 'check.py')
flow = fixtures._load('build_test_flow', 'flow.py')
with mock.patch.object(sys, 'path', [INIT_SCRIPTS, *sys.path]):
    import discover
    import render
import _gate
import _proc
import _promote
import _trust


class TestBuildDiscovery(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='build-discovery-'))
        self.addCleanup(_rmtree_force, self.root)

    def discover(self, files, cli=False):
        repo = Path(tempfile.mkdtemp(dir=self.root))
        if cli:
            init_repo(repo)
        for name, contents in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding='utf-8')
        if not cli:
            return discover._discover_stacks(repo)
        result = run_py(DISCOVER_PY, '--repo', os.fspath(repo), '--json')
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_discover_make_targets(self):
        report = self.discover({'Makefile': 'check \\\n test: all\n'}, cli=True)
        self.assertEqual(report['stacks'], ['make'])
        self.assertEqual(report['fast_candidates'], ['make'])
        self.assertEqual(report['gate_candidates'], ['make check', 'make test'])
        self.assertEqual(report['gate_definition_globs'], ['Makefile', '**/*.mk'])
        self.assertEqual(report['build_steps'], [
            {'dir': '.', 'tool': 'make', 'steps': ['make check']},
            {'dir': '.', 'tool': 'make', 'steps': ['make test']},
        ])
        self.assertIs(report['submodules'], False)

    def test_discover_cmake_presets_at_root_and_below(self):
        presets = json.dumps({
            f'{kind}Presets': [
                None, {'name': 7}, {'name': ''}, {'name': f'hidden-{kind}', 'hidden': True},
                {'name': f'first-{kind}', 'hidden': 1}, {'name': f'next-{kind}'},
            ]
            for kind in ('configure', 'build', 'test', 'workflow')
        })
        for prefix in ('', 'native/'):
            with self.subTest(prefix=prefix):
                report = self.discover({prefix + 'CMakeLists.txt': '', prefix + 'CMakePresets.json': presets})
                component = prefix.rstrip('/') or '.'
                chdir = 'cmake -E chdir native ' if prefix else ''
                self.assertEqual(report['stacks'], ['cmake'])
                self.assertEqual(report['gate_definition_globs'], [
                    prefix + glob for glob in ('**/CMakeLists.txt', '**/*.cmake', 'CMakePresets.json')
                ])
                self.assertEqual(report['build_steps'], [{'dir': component, 'tool': 'cmake', 'steps': [
                    chdir + 'cmake --preset first-configure',
                    chdir + 'cmake --build --preset first-build',
                    chdir + 'ctest --preset first-test --no-tests=error --output-on-failure',
                ]}])
                self.assertEqual(report['gate_candidates'], [chdir + 'cmake --workflow --preset first-workflow'])
                self.assertEqual(report['subcomponents'], [{'dir': component, 'stacks': ['cmake'], 'runners': []}] if prefix else [])

    def test_discover_cmake_omits_hidden_only_preset_kind(self):
        report = self.discover({
            'CMakeLists.txt': '',
            'CMakePresets.json': json.dumps({
                'configurePresets': [{'name': 'configure'}],
                'buildPresets': [{'name': 'hidden-build', 'hidden': True}],
            }),
        })
        self.assertEqual(report['build_steps'], [
            {'dir': '.', 'tool': 'cmake', 'steps': ['cmake --preset configure']},
        ])

    def test_discover_cmake_without_usable_presets_and_meson(self):
        report = self.discover({
            'CMakeLists.txt': '', 'child/CMakeLists.txt': '', 'CMakePresets.json': '{',
            'meson.build': '', 'meson.options': '', 'child/meson.build': '', 'child/meson_options.txt': '',
            'nested/project/CMakeLists.txt': '',
        })
        self.assertEqual(report['stacks'], ['cmake', 'meson'])
        self.assertEqual(report['subcomponents'], [])
        self.assertEqual(report['gate_candidates'], [])
        self.assertEqual(report['gate_definition_globs'], [
            '**/CMakeLists.txt', '**/*.cmake', 'CMakePresets.json', '**/meson.build', 'meson.options',
        ])
        self.assertEqual(report['build_steps'], [
            {'dir': '.', 'tool': 'cmake', 'steps': [
                'cmake -S . -B build', 'cmake --build build',
                'ctest --test-dir build --no-tests=error --output-on-failure',
            ]},
            {'dir': '.', 'tool': 'meson', 'steps': [
                'meson setup build .', 'meson compile -C build', 'meson test -C build',
            ]},
        ])

    def test_discover_subdirectory_builds_and_submodules(self):
        report = self.discover({
            '.gitmodules': '[submodule "lib"]\n\tpath = lib\n',
            'one/makefile': 'test: all\n', 'two/CMakeLists.txt': '',
            'three/meson.build': '', 'three/meson_options.txt': '',
        })
        self.assertIs(report['submodules'], True)
        self.assertEqual(report['fast_candidates'], ['make -C one'])
        self.assertEqual(report['gate_candidates'], ['make -C one test'])
        self.assertEqual(report['subcomponents'], [
            {'dir': directory, 'stacks': [tool], 'runners': []}
            for directory, tool in (('one', 'make'), ('three', 'meson'), ('two', 'cmake'))
        ])
        self.assertEqual(report['gate_definition_globs'], [
            'one/makefile', 'one/**/*.mk', 'three/**/meson.build', 'three/meson_options.txt',
            'two/**/CMakeLists.txt', 'two/**/*.cmake',
        ])
        self.assertEqual(report['build_steps'], [
            {'dir': 'one', 'tool': 'make', 'steps': ['make -C one test']},
            {'dir': 'three', 'tool': 'meson', 'steps': [
                'meson setup three/build three', 'meson compile -C three/build', 'meson test -C three/build',
            ]},
            {'dir': 'two', 'tool': 'cmake', 'steps': [
                'cmake -S two -B two/build', 'cmake --build two/build',
                'ctest --test-dir two/build --no-tests=error --output-on-failure',
            ]},
        ])

    def test_discover_appends_candidates_after_base_limit(self):
        scripts = ('test:unit', 'test:fast', 'test', 'lint', 'typecheck', 'check', 'verify', 'ci', 'build')
        report = self.discover({
            'package.json': json.dumps({'scripts': dict.fromkeys(scripts, 'echo fixture')}),
            'Cargo.toml': '', 'go.mod': '', 'GNUmakefile': 'check test: all\n',
            'ignore/Makefile': 'check: all\n',
            'keep/Makefile': 'check: all\n', 'keep/scripts/test.py': '',
        })
        self.assertEqual(report['fast_candidates'], [
            *(f'npm run {name}' for name in scripts[:5]), 'cargo test --lib', 'make',
        ])
        self.assertEqual(report['gate_candidates'], [
            *(f'npm run {name}' for name in ('check', 'verify', 'ci', 'test', 'build')),
            'cargo test', 'make check', 'make test',
        ])
        self.assertEqual(report['subcomponents'], [{'dir': 'keep', 'stacks': [], 'runners': ['keep/scripts/test.py']}])
        self.assertEqual(report['gate_definition_globs'], ['package.json', 'Cargo.toml', 'go.mod', 'GNUmakefile', '**/*.mk'])


class TestCheckConfiguration(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='check-config-'))
        self.addCleanup(_rmtree_force, self.root)
        self.ref = self.root / '.refinery'
        state, slot = self.ref / 'state', self.ref / 'worktrees' / 'w1'
        state.mkdir(parents=True)
        slot.mkdir(parents=True)
        (state / 'QUEUE.json').touch()
        for name in ('profile.md', 'worker-envelope.md', 'review-checklist.md'):
            (self.ref / name).touch()
        self.cfg = {'schema_version': 1, 'mode': 'private', 'worker_slots': ['w1'],
                    'checks': {'fast_cmd': 'echo ok', 'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'}}
        patch = mock.patch.multiple(
            check,
            parse_git_version=mock.Mock(return_value=((2, 50), 'git version 2.50')),
            resolve_repo_context=mock.Mock(return_value={'primary': os.fspath(self.root)}),
            load_trusted_governance=mock.Mock(return_value=(self.cfg, 'configsha', 'private-primary')),
            run_git=mock.Mock(return_value=subprocess.CompletedProcess([], 0, '')),
            load_queue_unlocked=mock.Mock(return_value=(os.fspath(state / 'QUEUE.json'), {'slots': {}})),
            list_worktrees=mock.Mock(return_value=[{'path': os.fspath(slot)}]),
            find_checked_out_worktree_for_branch=mock.Mock(return_value=None),
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_check_and_render_shell_operators(self):
        commands = [f'make {token} next' for token in ('&&', '||', '|', ';', '&', '>', '>>', '<')]
        commands.append('make "|"')
        for os_name in ('nt', 'posix'):
            platform = SimpleNamespace(name=os_name, path=os.path)
            with mock.patch.object(_proc, 'os', platform), mock.patch.object(render, 'os', platform):
                for key in ('fast_cmd', 'gate_cmd'):
                    cases = [(command, True) for command in commands] + [
                        ('ctest -R "a|b"', False), ('make "unmatched', False), (r'make \|', os_name == 'posix'),
                    ]
                    for command, refused in cases:
                        with self.subTest(os=os_name, key=key, command=command):
                            answers = dict(self.cfg['checks'], **{key: command})
                            stderr = io.StringIO()
                            with contextlib.redirect_stderr(stderr):
                                if refused:
                                    with self.assertRaises(SystemExit):
                                        render._normalize_answers(answers, os.fspath(self.root))
                                else:
                                    self.assertEqual(render._normalize_answers(answers, os.fspath(self.root))[key], command)
                            with mock.patch.dict(self.cfg['checks'], {key: command}):
                                for bootstrap in (True, False):
                                    result = check.run_checks(self.root, None, bootstrap=bootstrap)
                                    self.assertEqual(result['ok'], not refused, result)
                                    if refused:
                                        self.assertEqual(len(result['errors']), 1, result)
                                        for diagnostic in (stderr.getvalue(), result['errors'][0]):
                                            for snippet in (f'checks.{key}', 'without a shell', 'checks.gate_script', '.py'):
                                                self.assertIn(snippet, diagnostic)

    def test_blank_patterns_and_invalid_skip_preflight(self):
        count_pattern = self.cfg['checks']['gate_count_regex']
        absent_checks = {key: value for key, value in self.cfg['checks'].items() if key != 'gate_count_regex'}
        absent = _trust.compute_gate_cmd_sha(dict(self.cfg, checks=absent_checks))
        for pattern in ('', ' \t '):
            with self.subTest(pattern=pattern):
                for answers, existing in ((dict(self.cfg['checks'], skip_regex=pattern), None),
                                          (absent_checks, {'checks': {'gate_count_regex': count_pattern, 'skip_regex': pattern}})):
                    normalized = render._normalize_answers(answers, os.fspath(self.root), existing_cfg=existing)
                    config = json.loads(render._render_files(normalized, os.fspath(self.root))['config.json'])
                    self.assertEqual(config['checks']['gate_count_regex'], count_pattern)
                    self.assertIsNone(config['checks']['skip_regex'])
                with mock.patch.dict(self.cfg['checks'], gate_count_regex=pattern, skip_regex=pattern):
                    self.assertEqual(_trust.compute_gate_cmd_sha(self.cfg), absent)
                    for output in ('Ran 0 tests in 0s', 'no unittest summary'):
                        self.assertEqual(_gate.gate_test_count(self.cfg['checks'], output),
                                         (None, 'test count unknown: set checks.gate_count_regex'))
                    for bootstrap in (True, False):
                        report = check.run_checks(self.root, None, bootstrap=bootstrap)
                        self.assertFalse(report['ok'], report)
                        self.assertEqual(report['errors'], ['config.json requires checks.gate_count_regex'])
                        self.assertEqual(report['warnings'], [])

        hooks = self.ref / 'hooks'
        hooks.mkdir()
        (hooks / 'bad.txt').touch()
        self.cfg['hooks'] = {'post_prepare': '.refinery/hooks/bad.txt'}
        baseline_stderr = io.StringIO()
        with contextlib.redirect_stderr(baseline_stderr):
            baseline = check.run_checks(self.root, None)
        self.assertIn('private-mode hooks failed trusted hook validation', baseline['errors'][0])

        self.cfg['checks'].update(skip_regex='[', fast_cmd='make && make test')
        for bootstrap in (True, False):
            with self.subTest(bootstrap=bootstrap):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    report = check.run_checks(self.root, None, bootstrap=bootstrap)
                existing = [] if bootstrap else baseline['errors']
                self.assertEqual(report['errors'][:-2], existing)
                self.assertIn('checks.fast_cmd', report['errors'][-2])
                self.assertIn('invalid checks.skip_regex', report['errors'][-1])
                self.assertEqual(stderr.getvalue(), '' if bootstrap else baseline_stderr.getvalue())

    def test_review_brief_skip_patterns(self):
        self.cfg['gate_definition_globs'] = ['**/CMakeLists.txt']
        with mock.patch.multiple(
            flow,
            load_trusted_governance=check.load_trusted_governance,
            read_gate_cmd_sha=mock.Mock(return_value=None),
            git_diff_status_no_renames=mock.Mock(return_value=[('M', 'CMakeLists.txt')]),
            git_diff_changed_lines=mock.Mock(return_value=[('+', 'DISABLED test'), ('+', 'CUSTOM marker')]),
        ):
            for pattern in (None, '', ' \t ', '[', 'CUSTOM'):
                with self.subTest(pattern=pattern):
                    self.cfg['checks']['skip_regex'] = pattern
                    lines = flow.review_brief(self.root, self.ref / 'state', 'contract', 'C1', 'task',
                                              'head', 'base', None, ['R1'], None, [])
                    notice = 'Invalid checks.skip_regex. Using default skip and disable markers.'
                    self.assertEqual(lines.count(notice), int(pattern == '['))
                    self.assertEqual('- CMakeLists.txt: DISABLED test' in lines, pattern != 'CUSTOM')
                    self.assertEqual('- CMakeLists.txt: CUSTOM marker' in lines, pattern == 'CUSTOM')


class TestGateRuntime(unittest.TestCase):
    def test_all_post_prepare_hooks_use_gate_timeout(self):
        root = Path(tempfile.mkdtemp(prefix='hook-timeout-'))
        self.addCleanup(_rmtree_force, root)
        repo = root / 'repo'
        init_repo(repo)
        hook = repo / '.refinery' / 'hooks' / 'prepare.py'
        hook.parent.mkdir(parents=True)
        hook.write_text('import time\ntime.sleep(1.4)\n', encoding='utf-8')
        answers = root / 'answers.json'
        answers.write_text(json.dumps({
            'mode': 'private', 'worker_slots': ['w1'], 'post_prepare': '.refinery/hooks/prepare.py',
            'fast_cmd': 'python -c "print(1)"', 'gate_cmd': 'python -c "print(1)"', 'gate_timeout_seconds': 1,
            'gate_count_regex': r'^1$',
        }), encoding='utf-8')
        render_args = ('--repo', os.fspath(repo), '--answers', os.fspath(answers))
        preview = run_py(RENDER_PY, *render_args, '--dry-run')
        self.assertEqual(preview.returncode, 0, preview.stderr)
        plan_hash = preview.stdout.splitlines()[0].split('=', 1)[1]
        applied = run_py(RENDER_PY, *render_args, '--apply', '--plan-hash', plan_hash)
        self.assertEqual(applied.returncode, 0, applied.stderr)

        def slots(*args):
            return run_py(SLOTS_PY, '--repo', os.fspath(repo), *args)

        for args in (('init',), ('prepare', 'w1', '--base', 'HEAD', '--ticket', 'C1'),
                     ('gate', '--candidate', 'HEAD', '--base', 'HEAD', '--ticket', 'C1')):
            with self.subTest(verb=args[0]):
                result = slots(*args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('post_prepare hook failed (exit 124)', result.stderr)
                if args[0] == 'init':
                    # The retry registers the existing slot without re-running the create hook.
                    retry = slots('init')
                    self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertFalse((repo / '.refinery' / 'state' / 'logs').exists())

    def test_gate_and_land_lock_waits(self):
        class StopAtLock(Exception):
            pass

        repo, state = 'repo', os.path.join('repo', '.refinery', 'state')
        promote_args = argparse.Namespace(repo=repo, primary=None)
        gate_callers = (
            lambda: _gate.execute_gate(repo, None, 'head', 'base'),
            lambda: check.reconcile(repo),
            lambda: _promote.run_promote(promote_args),
        )
        for call in gate_callers:
            with mock.patch.object(_gate, 'file_lock', side_effect=StopAtLock) as lock:
                with mock.patch.object(_gate, 'resolve_repo_context', return_value={'primary': repo}), \
                     mock.patch.object(_promote, 'resolve_repo_context', return_value={'primary': repo}), \
                     mock.patch.object(_promote, 'parse_git_version', return_value=((2, 50), 'git version 2.50')):
                    with self.assertRaises(StopAtLock):
                        call()
                lock.assert_called_once_with(os.path.join(state, '.gate.lock'), timeout=10800)

        for verb, opts in (('land', []), ('stop', ['--reason', 'test'])):
            with self.subTest(verb=verb), mock.patch.object(flow, 'resolve_repo_context', return_value={'primary': repo}), \
                 mock.patch.object(flow, 'file_lock', side_effect=StopAtLock) as lock:
                with self.assertRaises(StopAtLock):
                    flow.main([verb, 'C1', *opts])
                lock.assert_called_once_with(os.path.join(state, '.land.lock'), timeout=10800)


class TestGateLogs(unittest.TestCase):
    setUp, ok, flow, json_file, contract_obj, plan, start, commit, verdict = (
        vars(fixtures.TestFlow)[name] for name in (
            'setUp', 'ok', 'flow', 'json_file', 'contract_obj', 'plan', 'start', 'commit', 'verdict',
        )
    )

    def test_gate_logs_for_slots_submit_and_land(self):
        ref = Path(self.repo) / '.refinery'
        cfg_path = ref / 'config.json'
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        cfg['checks']['gate_cmd'] = 'python -B gate_output.py'
        cfg['hooks']['post_prepare'] = '.refinery/hooks/prepare.py'
        (ref / 'hooks').mkdir()
        self.commit({
            '.refinery/config.json': json.dumps(cfg),
            '.refinery/hooks/prepare.py': (
                'import os\nfrom pathlib import Path\n'
                'primary = os.getenv("REFINERY_PRIMARY")\n'
                'if primary and (Path(primary) / ".refinery/state/prelaunch-fail").exists():\n'
                '    raise SystemExit(1)\n'
            ),
            'gate_output.py': (
                'import os, sys\nfrom pathlib import Path\n'
                'print("first line")\n'
                'for n in range(30):\n    print(f"line {n}")\n'
                'print("Ran 2 tests in 0s\\nOK", file=sys.stderr)\n'
                'if not (Path(os.environ["REFINERY_PRIMARY"]) / ".refinery/state/gate-pass").exists():\n'
                '    raise SystemExit(1)\n'
            ),
        }, wt=self.repo)
        base = fixtures.git(self.repo, 'rev-parse', 'HEAD')
        self.plan(scope=['app.py'], tests=[])
        self.start()
        sha = self.commit({'app.py': fixtures.APP_SUB})
        sdir = Path(self.sdir)
        expected = 'first line\n' + ''.join(f'line {n}\n' for n in range(30)) + '\nRan 2 tests in 0s\nOK\n'

        def slots_gate():
            return run_py(SLOTS_PY, '--repo', self.repo, 'gate', '--candidate', sha, '--base', base, '--ticket', 'C1')

        result = slots_gate()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        receipt, = (sdir / 'gates').glob('*.json')
        log = sdir / 'logs' / f'gate-{receipt.stem}.log'
        log_line = f'log: {log}'
        stderr = result.stderr.splitlines()
        self.assertEqual(stderr[0], log_line)
        self.assertIn('gate FAILED', stderr[1])
        self.assertEqual(log.read_bytes(), expected.encode())
        record = json.loads(receipt.read_text(encoding='utf-8'))
        tail = expected.strip().splitlines()[-20:]
        self.assertEqual(record['output_tail'], tail)
        self.assertEqual(record['test_count'], 2)

        prelaunch = sdir / 'prelaunch-fail'
        prelaunch.touch()
        before = log.stat().st_mtime_ns
        result = slots_gate()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('post_prepare hook failed', result.stderr)
        self.assertNotIn('log:', result.stderr)
        self.assertEqual(log.read_bytes(), expected.encode())
        self.assertEqual(log.stat().st_mtime_ns, before)
        prelaunch.unlink()

        log.write_text('stale output', encoding='utf-8')
        result = self.flow('submit', 'C1', '--sha', sha)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(result.stdout.splitlines(), ['FAIL gate: exit_code=1', log_line, f'gate: {receipt}', *tail])
        self.assertEqual(log.read_bytes(), expected.encode())

        passed = sdir / 'gate-pass'
        passed.touch()
        log.write_text('stale output', encoding='utf-8')
        self.ok(self.flow('submit', 'C1', '--sha', sha))
        self.assertEqual(log.read_bytes(), expected.encode())
        self.ok(self.flow('review', 'C1', '--model', fixtures.REVIEWER))
        self.ok(self.verdict('C1', sha, [(key, 'pass', '') for key in ('R1', 'R2', 'R3')]))
        passed.unlink()
        receipt.unlink()  # Force land to gate the same tree again.
        result = self.flow('land', 'C1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        stderr = result.stderr.splitlines()
        self.assertEqual(stderr[0], log_line)
        self.assertIn('gate FAILED', stderr[1])
        self.assertIn('still READY', stderr[2])
