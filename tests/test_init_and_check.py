#!/usr/bin/env python3
"""Unit tests for discover.py, render.py, and check.py (stacks, collisions, private mode, manifest --update)."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

from test_slots import baseline_warning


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


def init_repo(path):
    os.makedirs(path, exist_ok=True)
    git(path, 'init', '-b', 'main')
    git(path, 'config', 'user.email', 'test@example.com')
    git(path, 'config', 'user.name', 'Test User')
    with open(os.path.join(path, 'README.md'), 'w', encoding='utf-8') as f:
        f.write('# Demo\n')
    git(path, 'add', '-A')
    git(path, 'commit', '-m', 'init')


class TestDiscoverRenderAndCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='refinery-init-test-')
        self.addCleanup(lambda: _rmtree_force(self.tmp))

    def render_plan(self, repo, answers, *options):
        path = Path(self.tmp, 'render-answers.json')
        path.write_text(json.dumps(answers), encoding='utf-8')
        args = ('--repo', str(repo), '--answers', str(path), *options)
        plan = run_py(RENDER_PY, *args, '--dry-run')
        self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
        plan_hash = plan.stdout.splitlines()[0].removeprefix('PLAN_HASH=')
        return plan.stdout, (*args, '--apply', '--plan-hash', plan_hash)

    def apply_render_plan(self, args):
        result = run_py(RENDER_PY, *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_update_shows_diff_of_preserved_files(self):
        for mode in ('team', 'private'):
            repo = Path(self.tmp, mode)
            init_repo(repo)
            _, apply = self.render_plan(repo, {'mode': mode, 'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'})
            self.apply_render_plan(apply)
            names = ('profile.md', 'worker-envelope.md')
            originals = {name: (repo / '.refinery' / name).read_bytes() for name in names}
            samples = ((b'Local Caf\xe9\n', b'\n'), (b'Local CRLF\n', b'\r\n'), (b'Local last line', b'\n'))
            for index, (line, newline) in enumerate(samples):
                with self.subTest(mode=mode, line=line):
                    answers = {'gate_count_regex': f'^{index}$'}
                    expected_plan, _ = self.render_plan(repo, answers, '--update')
                    kept = {name: (content + line).replace(b'\n', newline)
                            for name, content in originals.items()}
                    for name, content in kept.items():
                        (repo / '.refinery' / name).write_bytes(content)

                    plan, apply = self.render_plan(repo, answers, '--update')
                    planned, *previews = plan.split('[PRESERVED] ')
                    self.assertIn('PRESERVED_CUSTOMIZED=profile.md,worker-envelope.md\n', planned)
                    self.assertEqual(planned.replace('PRESERVED_CUSTOMIZED=profile.md,worker-envelope.md\n', ''),
                                     expected_plan)
                    self.assertEqual(len(previews), len(names), plan)
                    for name, preview in zip(names, previews):
                        label = f'.refinery/{name}'
                        self.assertTrue(preview.startswith(
                            f'{label} (kept; diff to the new template, not applied)\n'
                            f'--- a/{label}\n+++ b/{label}\n'), preview)
                        self.assertIn('-' + line.decode('utf-8', errors='replace').rstrip('\n') + '\n', preview)

                    replaced, _ = self.render_plan(repo, answers, '--update', '--replace', names[0])
                    self.assertIn(f'[UPDATE] .refinery/{names[0]}\n', replaced)
                    self.assertNotIn(f'[PRESERVED] .refinery/{names[0]} ', replaced)
                    self.assertIn(f'[PRESERVED] .refinery/{names[1]} ', replaced)
                    self.apply_render_plan(apply)
                    for name, content in kept.items():
                        self.assertEqual((repo / '.refinery' / name).read_bytes(), content)
                        (repo / '.refinery' / name).write_bytes(originals[name])

    def test_topology_refusal_names_release_and_apply_reports_what_is_left(self):
        repo = Path(self.tmp, 'repo with spaces')
        init_repo(repo)
        _, apply = self.render_plan(repo, {'mode': 'private', 'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'})
        self.apply_render_plan(apply)
        repo_arg = ('--repo', str(repo))
        result = run_py(SLOTS_PY, *repo_arg, 'init')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        head = git(repo, 'rev-parse', 'HEAD')
        for slot in ('w1', 'w2'):
            result = run_py(SLOTS_PY, *repo_arg, 'prepare', slot, '--base', head, '--ticket', 'T1', '--reserve')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        refinery = repo / '.refinery'
        before = {path: path.read_bytes() for path in refinery.rglob('*') if path.is_file()}
        answers = {'worktrees_dir': 'new/slots'}
        answers_path = Path(self.tmp, 'topology.json')
        answers_path.write_text(json.dumps(answers), encoding='utf-8')
        result = run_py(RENDER_PY, *repo_arg, '--answers', str(answers_path), '--update', '--dry-run')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('refused topology update (worktrees_dir) while slots have active leases '
                      '(w1=IN_PROGRESS, w2=IN_PROGRESS)', result.stderr)
        self.assertIn('confirm', result.stderr)
        self.assertIn('work is finished', result.stderr)
        self.assertIn('commits it still holds', result.stderr)
        for slot in ('w1', 'w2'):
            self.assertRegex(result.stderr, rf'(?m)^.*slots\.py --repo .+ release {slot} --reason TEXT$')
        self.assertEqual({path: path.read_bytes() for path in refinery.rglob('*') if path.is_file()}, before)

        for slot in ('w1', 'w2'):
            result = run_py(SLOTS_PY, *repo_arg, 'release', slot, '--reason', 'work finished')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        queue = refinery / 'state/QUEUE.json'
        queue_before = queue.read_bytes()
        worktrees_before = git(repo, 'worktree', 'list', '--porcelain')
        _, apply = self.render_plan(repo, answers, '--update')
        report = self.apply_render_plan(apply).splitlines()
        self.assertEqual(len(report), 2, report)
        self.assertIn('settings files only', report[1])
        self.assertIn('queue and worktrees were not changed', report[1])
        self.assertRegex(report[1], r'slots\.py --repo .+ init.*check\.py --repo .+ --strict')
        self.assertEqual(queue.read_bytes(), queue_before)
        self.assertEqual(git(repo, 'worktree', 'list', '--porcelain'), worktrees_before)
        self.assertFalse((repo / 'new/slots').exists())

    def test_discover_reports_missing_keys_leases_and_existing_worktrees_dir(self):
        repo = Path(self.tmp, 'discovery')
        init_repo(repo)
        state = repo / '.refinery/state'
        state.mkdir(parents=True)
        config_path = state.parent / 'config.json'
        config = {'worktrees_dir': 'saved/slots', 'checks': {'gate_at_submit': False}}
        config_path.write_text(json.dumps(config), encoding='utf-8')
        os.utime(repo / 'README.md', ns=(1_000_000_000_000_000_000, 1_000_000_000_000_000_000))

        def read_discovery():
            before = {path: path.read_bytes() for path in repo.rglob('*') if path.is_file()}
            result = run_py(DISCOVER_PY, '--repo', str(repo))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            info = json.loads(result.stdout)
            self.assertFalse((state / '.cp.lock').exists())
            self.assertEqual({path: path.read_bytes() for path in repo.rglob('*') if path.is_file()}, before)
            return info

        info = read_discovery()
        existing = info['existing_refinery']
        self.assertEqual(existing['config'], config)
        self.assertEqual(existing['missing_required_keys'],
                         ['checks.gate_count_regex', 'checks.gate_cmd', 'checks.fast_cmd'])
        self.assertEqual(existing['active_leases'], [])
        keys = list(info)
        self.assertEqual(keys[keys.index('recommended_worktrees_dir') - 1], 'existing_worktrees_dir')
        self.assertEqual(info['existing_worktrees_dir'], 'saved/slots')
        self.assertEqual(info['recommended_worktrees_dir'], '.refinery/worktrees')
        self.assertTrue(info['worktree_recommendation_reason'].startswith(
            "The existing worktrees_dir 'saved/slots' is in use. Changing it is a topology change."))

        config['checks'].update(gate_script='.refinery/hooks/gate.py', fast_cmd='echo fast')
        config_path.write_text(json.dumps(config), encoding='utf-8')
        queue = state / 'QUEUE.json'
        queue.write_text(json.dumps({'control_plane': 'refinery', 'schema_version': 1, 'slots': {
            'w1': {'status': 'IN_PROGRESS', 'ticket_id': 'T1', 'task_id': 'T1-w1'},
            'w2': {'status': 'IDLE'},
        }}), encoding='utf-8')
        existing = read_discovery()['existing_refinery']
        self.assertEqual(existing['missing_required_keys'], ['checks.gate_count_regex'])
        self.assertEqual(existing['active_leases'], [
            {'slot': 'w1', 'status': 'IN_PROGRESS', 'ticket_id': 'T1', 'task_id': 'T1-w1'},
        ])
        for contents in (b'{bad json', b'{"slots":[]}', b'{"slots":{"w1":{"status":"\xff"}}}'):
            queue.write_bytes(contents)
            existing = read_discovery()['existing_refinery']
            self.assertTrue(existing['queue_error'])
            self.assertNotIn('active_leases', existing)

    def test_update_keeps_text_outside_managed_block(self):
        for mode in ('private', 'team'):
            for newline in (b'\n', b'\r\n'):
                with self.subTest(mode=mode, newline=newline):
                    repo = Path(self.tmp, f'{mode}-{len(newline)}')
                    init_repo(repo)
                    answers = {'mode': mode, 'worktrees_dir': 'nested/slots',
                               'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'}
                    _, apply = self.render_plan(repo, answers)
                    self.apply_render_plan(apply)
                    if mode == 'private':
                        target = repo / '.git/info/exclude'
                        begin, end = b'# >>> refinery-kit private >>>', b'# <<< refinery-kit private <<<'
                        managed = [b'.refinery/', b'/nested/slots/']
                        label = 'info/exclude'
                    else:
                        target = repo / '.gitignore'
                        begin, end = b'# >>> refinery-kit >>>', b'# <<< refinery-kit >>>'
                        managed = [b'/nested/slots/']
                        label = '.gitignore'
                    prefix = b'# before' + newline * 3
                    suffix = newline * 3 + b'# after\r\nuntracked.txt'
                    target.write_bytes(prefix + newline.join([begin, b'/old/path/', end]) + suffix)
                    expected = prefix + newline.join([begin, *managed, end]) + suffix
                    for attempt in range(3):
                        plan, apply = self.render_plan(repo, {}, '--update')
                        self.assertEqual(any(line.startswith('[UPDATE] ') and line.endswith(label)
                                             for line in plan.splitlines()), attempt == 0, plan)
                        self.apply_render_plan(apply)
                        self.assertEqual(target.read_bytes(), expected)

    def test_update_keeps_config_bytes_and_lists_changed_keys(self):
        repo = Path(self.tmp, 'formatted-config')
        init_repo(repo)
        _, apply = self.render_plan(repo, {'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'})
        self.apply_render_plan(apply)
        path = repo / '.refinery/config.json'
        config = json.loads(path.read_bytes())
        formatted = (json.dumps(config, ensure_ascii=False) + '\r\n').encode('utf-8')
        path.write_bytes(formatted)
        plan, apply = self.render_plan(repo, {}, '--update')
        with self.subTest('equal values'):
            self.assertNotIn('[UPDATE] .refinery/config.json', plan)
            self.apply_render_plan(apply)
            self.assertEqual(path.read_bytes(), formatted)

        del config['checks']['skip_regex']
        path.write_bytes(json.dumps(config).encode('utf-8'))
        plan, apply = self.render_plan(repo, {'gate_count_regex': '^pass$'}, '--update')
        with self.subTest('changed and added keys'):
            summary = plan.split('[UPDATE] .refinery/config.json\n', 1)[1].split('--- a/', 1)[0]
            self.assertEqual(summary.splitlines(), [
                'checks.gate_count_regex: "^ok$" -> "^pass$"',
                'checks.skip_regex: (absent) -> null',
            ])
            self.apply_render_plan(apply)
            config['checks'].update(gate_count_regex='^pass$', skip_regex=None)
            self.assertEqual(json.loads(path.read_bytes()), config)
            self.assertTrue(path.read_bytes().endswith(b'\n'))

    def test_update_preserves_and_replaces_non_utf8_files(self):
        repo = Path(self.tmp, 'legacy-encoding')
        init_repo(repo)
        _, apply = self.render_plan(repo, {'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'})
        self.apply_render_plan(apply)
        profile = repo / '.refinery/profile.md'
        original = profile.read_bytes()
        for legacy_line in (b'Caf\xe9', '사용자 설정'.encode('cp949')):
            with self.subTest(legacy_line=legacy_line):
                customized = original + b'\n' + legacy_line + b'\n'
                profile.write_bytes(customized)
                plan, apply = self.render_plan(repo, {}, '--update')
                self.assertIn('PRESERVED_CUSTOMIZED=profile.md', plan)
                self.apply_render_plan(apply)
                self.assertEqual(profile.read_bytes(), customized)

                plan, apply = self.render_plan(repo, {}, '--update', '--replace', 'profile.md')
                self.assertIn('[UPDATE] .refinery/profile.md', plan)
                self.apply_render_plan(apply)
                self.assertEqual(profile.read_bytes(), original)

        profile.write_bytes(original)
        with self.subTest('non-UTF-8 config value'):
            config = repo / '.refinery/config.json'
            customized = config.read_bytes().replace(b'{\n', b'{\n  "local_note": "Caf\xe9",\n', 1)
            config.write_bytes(customized)
            _, apply = self.render_plan(repo, {}, '--update')
            self.apply_render_plan(apply)
            self.assertEqual(config.read_bytes(), customized)

            _, apply = self.render_plan(repo, {'gate_count_regex': '^pass$'}, '--update')
            self.apply_render_plan(apply)
            updated = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual(updated['local_note'], 'Caf\ufffd')
            self.assertEqual(updated['checks']['gate_count_regex'], '^pass$')

    def test_update_manifest_is_stable_across_checkouts_and_config_formatting(self):
        repo = Path(self.tmp, 'team-checkout')
        init_repo(repo)
        git(repo, 'config', 'core.autocrlf', 'false')
        _, apply = self.render_plan(repo, {'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$',
                                          'worktrees_dir': 'nested/slots'})
        self.apply_render_plan(apply)
        tracked = ('.gitignore', *git(repo, 'ls-files', '--others', '--exclude-standard', '.refinery').splitlines())
        git(repo, 'add', '--', *tracked)
        git(repo, 'commit', '-m', 'Track the refinery setup')
        original = {name: (repo / name).read_bytes() for name in tracked}
        config_name = '.refinery/config.json'
        self.assertIn('.refinery/.manifest.json', original)

        for autocrlf, newline in (('false', b'\n'), ('true', b'\r\n')):
            git(repo, 'config', 'core.autocrlf', autocrlf)
            for name in tracked:
                (repo / name).unlink()
            git(repo, 'checkout-index', '--', *tracked)
            expected = {name: content.replace(b'\n', newline) for name, content in original.items()}
            self.assertEqual({name: (repo / name).read_bytes() for name in tracked}, expected)
            config = json.loads(expected[config_name])
            for reformatted in (False, True):
                with self.subTest(autocrlf=autocrlf, reformatted=reformatted):
                    if reformatted:
                        expected[config_name] = json.dumps(config, sort_keys=True).encode('utf-8') + newline
                        (repo / config_name).write_bytes(expected[config_name])
                    plan, apply = self.render_plan(repo, {}, '--update')
                    self.assertEqual(len(plan.splitlines()), 2, plan)
                    self.assertIn('written=none', self.apply_render_plan(apply))
                    self.assertEqual({name: (repo / name).read_bytes() for name in tracked}, expected)

    def test_update_crlf_diff_shows_only_changed_lines(self):
        repo = Path(self.tmp, 'crlf-diff')
        init_repo(repo)
        _, apply = self.render_plan(repo, {'mode': 'private', 'gate_cmd': 'echo ok',
                                          'gate_count_regex': '^ok$', 'worktrees_dir': 'nested/slots'})
        self.apply_render_plan(apply)
        exclude = repo / '.git/info/exclude'
        exclude.write_bytes(b'# Caf\xe9\n' + exclude.read_bytes().replace(b'/nested/slots/', b'/old/slots/'))
        config = repo / '.refinery/config.json'
        # Match the format used for a config with changed values.
        config.write_bytes((json.dumps(json.loads(config.read_bytes()), indent=2) + '\n').encode('utf-8'))
        for path in (config, repo / '.refinery/.manifest.json', exclude):
            path.write_bytes(path.read_bytes().replace(b'\n', b'\r\n'))

        answers = Path(self.tmp, 'crlf-answers.json')
        answers.write_text(json.dumps({'gate_count_regex': '^pass$'}), encoding='utf-8')
        args = ('--repo', str(repo), '--answers', str(answers), '--update')
        result = subprocess.run(
            [sys.executable, '-B', '-W', 'error', RENDER_PY, *args, '--dry-run'],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b'\r\r\n', result.stdout)
        changes = [line for line in result.stdout.splitlines()
                   if line.startswith((b'+', b'-')) and not line.startswith((b'+++ ', b'--- '))]
        self.assertEqual(changes[:4], [
            b'-    "gate_count_regex": "^ok$",', b'+    "gate_count_regex": "^pass$",',
            b'-/old/slots/', b'+/nested/slots/',
        ])
        self.assertEqual(len(changes), 6, changes)
        self.assertTrue(changes[4].startswith(b'-    "config.json": '))
        self.assertTrue(changes[5].startswith(b'+    "config.json": '))
        plan_hash = result.stdout.splitlines()[0].removeprefix(b'PLAN_HASH=').decode('ascii')
        self.apply_render_plan((*args, '--apply', '--plan-hash', plan_hash))
        self.assertTrue(exclude.read_bytes().startswith(b'# Caf\xe9\r\n'))

    def test_update_plans_manifest_and_binds_old_content(self):
        repo = Path(self.tmp, 'manifest-plan')
        init_repo(repo)
        manifest = repo / '.refinery/.manifest.json'
        first, apply = self.render_plan(repo, {'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$'})
        with self.subTest('first init'):
            self.assertFalse(manifest.exists())
            self.assertIn('[CREATE] .refinery/.manifest.json', first)
            self.assertIn('+++ b/.refinery/.manifest.json', first)
        self.apply_render_plan(apply)
        config = repo / '.refinery/config.json'
        extra = {'flags': ['keep', False]}
        manifest.write_bytes(json.dumps(dict(json.loads(manifest.read_bytes()), extension=extra)).encode('utf-8') + b'\n')
        answers = {'gate_count_regex': '^pass$'}
        plan, apply = self.render_plan(repo, answers, '--update')
        with self.subTest('manifest diff is last'):
            actions = [line for line in plan.splitlines() if line.startswith('[')]
            self.assertEqual(actions[-1], '[UPDATE] .refinery/.manifest.json', plan)
            self.assertIn('+++ b/.refinery/.manifest.json', plan)
        original = {path: path.read_bytes() for path in (manifest, config)}
        for changed_file, before, after in (
            (manifest, b'\n', b'\r\n'),
            (config, b'\n', b'\r\n'),
            (config, b'"^ok$"', b'"^other$"'),
        ):
            with self.subTest(stale=changed_file.name, changed=before):
                try:
                    edited = original[changed_file].replace(before, after)
                    self.assertNotEqual(edited, original[changed_file])
                    changed_file.write_bytes(edited)
                    result = run_py(RENDER_PY, *apply)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn('plan_hash mismatch (expected ', result.stderr)
                    self.assertIn('); rerun --dry-run', result.stderr)
                    self.assertEqual(changed_file.read_bytes(), edited)
                finally:
                    for path, content in original.items():
                        path.write_bytes(content)

        _, apply = self.render_plan(repo, answers, '--update')
        applied = self.apply_render_plan(apply)
        with self.subTest('unknown key persists'):
            self.assertEqual(json.loads(manifest.read_bytes()).get('extension'), extra)
            self.assertIn('.manifest.json preserved=', applied)
        with self.subTest('unchanged manifest'):
            timestamp = manifest.stat().st_mtime_ns
            plan, apply = self.render_plan(repo, answers, '--update')
            self.assertNotIn('.refinery/.manifest.json', plan)
            self.assertIn('written=none', self.apply_render_plan(apply))
            self.assertEqual(manifest.stat().st_mtime_ns, timestamp)

    def test_update_inherits_repo_name_and_extra_never(self):
        repo = Path(self.tmp, 'checkout-folder')
        init_repo(repo)
        _, apply = self.render_plan(repo, {
            'repo_name': 'Configured name', 'extra_never': 'Keep a local rule.', 'stacks': ['python'],
            'guidance_files': ['guidance.md'], 'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$',
        })
        self.apply_render_plan(apply)
        ref = repo / '.refinery'
        manifest = ref / '.manifest.json'
        data = json.loads(manifest.read_bytes())
        with self.subTest('stored answers'):
            self.assertEqual(data.get('extra_never'), 'Keep a local rule.')
            self.assertNotIn('stacks', data)
            self.assertNotIn('guidance_files', data)

        for answers, name, rule in (
            ({}, 'Configured name', 'Keep a local rule.'),
            ({'repo_name': 'New name', 'extra_never': ''}, 'New name', ''),
        ):
            with self.subTest(answers=answers):
                _, apply = self.render_plan(repo, answers, '--update')
                self.apply_render_plan(apply)
                self.assertEqual(json.loads((ref / 'config.json').read_bytes())['repo_name'], name)
                profile = (ref / 'profile.md').read_text(encoding='utf-8')
                self.assertIn(rule or 'Governance changes', profile)
                if not rule:
                    self.assertNotIn('Keep a local rule.', profile)
                self.assertNotIn('guidance.md', profile)
                checklist = (ref / 'review-checklist.md').read_text(encoding='utf-8')
                self.assertNotIn('Python Hygiene', checklist)
                self.assertEqual(json.loads(manifest.read_bytes()).get('extra_never'), rule or None)

    def test_render_help_lists_answer_keys_and_update_names_retired_keys(self):
        import ast
        import re

        tree = ast.parse(Path(RENDER_PY).read_text(encoding='utf-8'))
        answer_keys = set()
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func) == 'answers.get'):
                if isinstance(node.args[0], ast.Constant):
                    answer_keys.add(node.args[0].value)
            elif isinstance(node, ast.Subscript) and ast.unparse(node.value) == 'answers':
                answer_keys.add(ast.literal_eval(node.slice))
            elif isinstance(node, ast.Compare) and ast.unparse(node.comparators[0]) == 'answers':
                answer_keys.add(ast.literal_eval(node.left))
            elif isinstance(node, ast.Call) and ast.unparse(node.func) == '_optional_regex':
                answer_keys.add(ast.literal_eval(node.args[2]))
        help_result = run_py(RENDER_PY, '--help')
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        help_keys = re.findall(r'^  ([a-z][a-z_]+) +\S', help_result.stdout, re.M)
        with self.subTest('help keys'):
            self.assertCountEqual(help_keys, answer_keys)

        for with_manifest in (True, False):
            with self.subTest(with_manifest=with_manifest):
                repo = Path(self.tmp, f'retired-keys-{with_manifest}')
                init_repo(repo)
                _, apply = self.render_plan(repo, {
                    'repo_name': 'Configured name', 'gate_cmd': 'echo ok', 'gate_count_regex': '^ok$',
                })
                self.apply_render_plan(apply)
                ref = repo / '.refinery'
                if not with_manifest:
                    (ref / '.manifest.json').unlink()
                path = ref / 'config.json'
                config = json.loads(path.read_bytes())
                config.update(staging_slot='old', extension={'keep': 'value'})
                config['checks']['gate_at_submit'] = True
                path.write_bytes(json.dumps(config).encode('utf-8'))
                plan, apply = self.render_plan(repo, {'gate_count_regex': '^pass$'}, '--update')
                self.assertEqual([line for line in plan.splitlines() if line.startswith('RETIRED_CONFIG_KEY=')],
                                 ['RETIRED_CONFIG_KEY=staging_slot'])
                applied = self.apply_render_plan(apply)
                self.assertNotIn('RETIRED_CONFIG_KEY=', applied)
                config['checks']['gate_count_regex'] = '^pass$'
                self.assertEqual(json.loads(path.read_bytes()), config)


    def test_discover_node_ts_collisions_and_sibling_recommendation(self):
        repo = os.path.join(self.tmp, 'webapp')
        init_repo(repo)
        os.makedirs(os.path.join(repo, 'node_modules'))
        with open(os.path.join(repo, 'package.json'), 'w', encoding='utf-8') as f:
            json.dump({'name': 'webapp', 'scripts': {'test': 'jest', 'lint': 'eslint .'}}, f)
        with open(os.path.join(repo, 'jest.config.js'), 'w', encoding='utf-8') as f:
            f.write('module.exports = { testEnvironment: "node" };\n')
        with open(os.path.join(repo, 'eslint.config.mjs'), 'w', encoding='utf-8') as f:
            f.write('export default [];\n')
        with open(os.path.join(repo, 'Dockerfile'), 'w', encoding='utf-8') as f:
            f.write('FROM node:22\n')

        r = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertTrue(data['git_ok'])
        self.assertTrue(data['has_primary_node_modules'])
        self.assertTrue(data['extra_dir_required'])
        self.assertEqual(data['recommended_worktrees_dir'], '../webapp-refinery-worktrees')
        tools = {c['tool'] for c in data['scanner_collisions']}
        self.assertTrue({'node_modules', 'jest', 'eslint-flat', 'docker'}.issubset(tools))

    def test_discover_bare_repo_refuses_and_separate_gitdir_works(self):
        bare = os.path.join(self.tmp, 'bare.git')
        os.makedirs(bare)
        git(bare, 'init', '--bare')
        r = run_py(DISCOVER_PY, '--repo', bare, '--json')
        self.assertNotEqual(r.returncode, 0)
        data = json.loads(r.stdout)
        self.assertTrue(data['bare_requires_primary'])

        sep_wt = os.path.join(self.tmp, 'sep-work')
        sep_git = os.path.join(self.tmp, 'sep-gitdir')
        os.makedirs(sep_wt)
        git(sep_wt, 'init', '-b', 'main', '--separate-git-dir', sep_git)
        git(sep_wt, 'config', 'user.email', 'test@example.com')
        git(sep_wt, 'config', 'user.name', 'Test User')
        with open(os.path.join(sep_wt, 'main.go'), 'w', encoding='utf-8') as f:
            f.write('package main\n')
        with open(os.path.join(sep_wt, 'go.mod'), 'w', encoding='utf-8') as f:
            f.write('module example.com/demo\n')
        git(sep_wt, 'add', '-A')
        git(sep_wt, 'commit', '-m', 'init')

        r = run_py(DISCOVER_PY, '--repo', sep_wt, '--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout)
        self.assertTrue(info['is_primary_checkout'])
        self.assertTrue(info['is_submodule_or_separate_gitdir'])
        self.assertIn('go', info['stacks'])
        self.assertEqual(os.path.realpath(info['primary_checkout']), os.path.realpath(sep_wt))

    def test_render_private_mode_dollar_escape_manifest_update_and_caps(self):
        repo = os.path.join(self.tmp, 'pyapp')
        init_repo(repo)
        answers = {
            'repo_name': 'pyapp',
            'mode': 'private',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            # Literal ${{ github.sha }} must render verbatim without Template.substitute failure
            'fast_cmd': 'python3 -c "print(\'${{ github.sha }}\')"',
            'gate_cmd': 'python3 -m unittest discover -s tests',
            'gate_definition_globs': ['package.json', 'pyproject.toml', 'Makefile', '**/*.mk'],
            'stacks': ['python', 'typescript', 'rust', 'go'],
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
            'skip_regex': r'(?i)^(?:disabled|off):',
        }
        ans_path = os.path.join(self.tmp, 'ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        # Dry-run produces PLAN_HASH and previews info/exclude
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn('info/exclude', r_dry.stdout)
        plan_hash = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]

        # Wrong plan_hash refused
        r_bad = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', 'deadbeef')
        self.assertNotEqual(r_bad.returncode, 0)
        self.assertIn('plan_hash mismatch', r_bad.stderr)

        # Apply succeeds, creates ZERO state/worktrees, leaves git status clean in private mode!
        r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', plan_hash)
        self.assertEqual(r_app.returncode, 0, r_app.stderr)
        self.assertFalse(os.path.exists(os.path.join(repo, '.refinery', 'state')))
        self.assertFalse(os.path.exists(os.path.join(repo, '.refinery', 'worktrees')))
        self.assertEqual(git(repo, 'status', '--porcelain'), '')

        # Verify literal ${{ github.sha }} survived cleanly
        with open(os.path.join(repo, '.refinery', 'config.json'), encoding='utf-8') as f:
            cfg = json.load(f)
        self.assertIn('${{ github.sha }}', cfg['checks']['fast_cmd'])

        profile = Path(repo, '.refinery', 'profile.md').read_text(encoding='utf-8')
        self.assertEqual(
            profile.splitlines()[2],
            'Repository-specific workflow deltas for `pyapp`. Core invariants live in the `refinery` skill; '
            'worker contract lives in `.refinery/worker-envelope.md`. The review brief states when a finding blocks. '
            '`.refinery/review-checklist.md` says where reviewers look.',
        )

        checklist_path = Path(repo, '.refinery', 'review-checklist.md')
        checklist = checklist_path.read_text(encoding='utf-8')
        self.assertEqual(checklist.splitlines()[:6], [
            '# Where to look in pyapp',
            '',
            'The review brief states when a finding blocks, and each point below blocks only through a criterion or invariant of the contract.',
            '',
            '1. **Interfaces**. Public functions, file formats, command-line flags or wire formats changed without matching callers and tests.',
            '2. **Test integrity** (`package.json, pyproject.toml, Makefile, **/*.mk`). '
            'Removed or weakened tests, skip or disable markers, '
            'or runner configuration that lets `python3 -m unittest discover -s tests` pass without running the tests.',
        ])
        self.assertEqual(checklist.splitlines()[6],
                         "3. **Scope**. Edits outside the contract's `scope`, or leftover debug code or files.")
        self.assertEqual([line.split(':', 1)[0] for line in checklist.splitlines()[7:]],
                         ['4. **JS/TS Hygiene**', '5. **Python Hygiene**', '6. **Rust Hygiene**', '7. **Go Hygiene**'])

        # Simulate an unedited checklist from the previous template.
        manifest_path = Path(repo, '.refinery', '.manifest.json')
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        old_checklist = '# Review Checklist: pyapp\n\n## Blocking Defect Classes\n'
        checklist_path.write_text(old_checklist, encoding='utf-8')
        manifest['files'][checklist_path.name] = hashlib.sha256(old_checklist.encode()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding='utf-8')

        # check.py --bootstrap passes BEFORE state/ exists; --strict fails before slots.py init
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)
        self.assertNotEqual(run_py(CHECK_PY, '--repo', repo, '--strict').returncode, 0)

        # Customize profile.md -> --update preserves customized file AND applies updated nested checks.gate_cmd
        prof_path = os.path.join(repo, '.refinery', 'profile.md')
        with open(prof_path, 'a', encoding='utf-8') as f:
            f.write('\n## Custom Team Section\n- Keep me.\n')
        patterns = {key: answers.pop(key) for key in ('gate_count_regex', 'skip_regex')}
        self.assertEqual({key: cfg['checks'][key] for key in patterns}, patterns)
        answers['fast_cmd'] = 'pytest -q'
        answers['gate_cmd'] = 'pytest -v'
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        r_u_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertEqual(r_u_dry.returncode, 0, r_u_dry.stderr)
        self.assertIn('PRESERVED_CUSTOMIZED=profile.md', r_u_dry.stdout)
        uhash = [l.split('=', 1)[1] for l in r_u_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_u_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--update', '--plan-hash', uhash)
        self.assertEqual(r_u_app.returncode, 0, r_u_app.stderr)
        with open(prof_path, encoding='utf-8') as f:
            self.assertIn('Custom Team Section', f.read())
        with open(os.path.join(repo, '.refinery', 'config.json'), encoding='utf-8') as f:
            updated_cfg = json.load(f)
        self.assertEqual(updated_cfg['checks']['gate_cmd'], 'pytest -v')
        self.assertEqual({key: updated_cfg['checks'][key] for key in patterns}, patterns)

        regenerated = checklist.replace('python3 -m unittest discover -s tests', 'pytest -v')
        self.assertEqual(checklist_path.read_text(encoding='utf-8'), regenerated)

        custom = regenerated + '\n## Team checklist\n'
        checklist_path.write_text(custom, encoding='utf-8')
        for options, expected in (((), custom), (('--replace', checklist_path.name), regenerated)):
            with self.subTest(replace=bool(options)):
                args = ('--repo', repo, '--answers', ans_path, '--update', *options)
                plan = run_py(RENDER_PY, *args, '--dry-run')
                self.assertEqual(plan.returncode, 0, plan.stderr)
                if not options:
                    self.assertIn('PRESERVED_CUSTOMIZED=profile.md,review-checklist.md', plan.stdout)
                plan_hash = next(line.split('=', 1)[1] for line in plan.stdout.splitlines() if line.startswith('PLAN_HASH='))
                applied = run_py(RENDER_PY, *args, '--apply', '--plan-hash', plan_hash)
                self.assertEqual(applied.returncode, 0, applied.stderr)
                self.assertEqual(checklist_path.read_text(encoding='utf-8'), expected)

        # Topology change refused while active slot lease exists
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        head = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', head, '--ticket', 'T1', '--reserve').returncode, 0)
        answers['worker_slots'] = ['w1', 'w2', 'w3']
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_topo = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertNotEqual(r_topo.returncode, 0)
        self.assertIn('active leases', r_topo.stderr)

    def test_render_and_preflight_count_regex_validation(self):
        repo = os.path.join(self.tmp, 'invalid-regex')
        init_repo(repo)
        count_pattern = r'^OK$'
        answers = {'mode': 'private', 'fast_cmd': 'echo ok', 'gate_cmd': 'echo ok'}
        ans_path = os.path.join(self.tmp, 'answers.json')

        def dry_run(overrides, *flags):
            with open(ans_path, 'w', encoding='utf-8') as f:
                json.dump(dict(answers, **overrides), f)
            return run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', *flags)

        missing = 'config.json requires checks.gate_count_regex'
        count_cases = (
            ({}, missing),
            ({'gate_count_regex': None}, missing),
            ({'gate_count_regex': ' \t '}, missing),
            ({'gate_count_regex': 1}, 'checks.gate_count_regex must be a regex string or null'),
            ({'gate_count_regex': '('}, 'invalid checks.gate_count_regex'),
        )
        for override, diagnostic in count_cases:
            with self.subTest(fresh=override):
                result = dry_run(override)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(diagnostic, result.stderr)

        for key, pattern in (('gate_count_regex', '('), ('gate_count_regex', '(a)(b)'), ('skip_regex', '[')):
            with self.subTest(key=key, pattern=pattern):
                result = dry_run({'gate_count_regex': count_pattern, key: pattern})
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(f'checks.{key}', result.stderr)

        preview = dry_run({'gate_count_regex': count_pattern})
        self.assertEqual(preview.returncode, 0, preview.stderr)
        plan = preview.stdout.splitlines()[0].split('=', 1)[1]
        result = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', plan)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)

        def write_checks(count_answer):
            cfg['checks'].pop('gate_count_regex', None)
            cfg['checks'].update(count_answer)
            with open(cfg_path, 'w', encoding='utf-8') as f:
                json.dump(cfg, f)

        for existing in ({}, {'gate_count_regex': count_pattern}):
            write_checks(existing)
            for override, diagnostic in count_cases:
                with self.subTest(existing=existing, update=override):
                    result = dry_run(override, '--update')
                    if existing and not override:
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    else:
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn(diagnostic, result.stderr)

        for pattern, diagnostic in (
            ({'gate_count_regex': count_pattern}, None),
            *count_cases,
            ({'gate_count_regex': '(a)(b)'}, 'checks.gate_count_regex must have at most one capture group'),
        ):
            write_checks(pattern)
            for flags in (('--strict',), ('--bootstrap',)):
                with self.subTest(flags=flags, pattern=pattern):
                    result = run_py(CHECK_PY, '--repo', repo, '--json', *flags)
                    self.assertEqual(result.returncode, 2 if diagnostic else 0, result.stdout + result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual(len(report['errors']), int(diagnostic is not None), report)
                    if diagnostic:
                        self.assertIn(diagnostic, report['errors'][0])
                    self.assertEqual(report['warnings'], [baseline_warning(repo)] if flags == ('--strict',) else [])
        result = run_py(CHECK_PY, '--repo', repo, '--reconcile')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_render_drops_staging_slot_and_updates_legacy_config(self):
        repo = os.path.join(self.tmp, 'nostg-init')
        init_repo(repo)
        answers = {
            'repo_name': 'nostg-init',
            'mode': 'team',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'staging_slot': 'staging',
            'fast_cmd': 'python -B -m unittest',
            'gate_cmd': 'python -B -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
        }
        ans_path = os.path.join(self.tmp, 'nostg-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertNotIn('staging_slot', r_dry.stdout)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph)
        self.assertEqual(r_app.returncode, 0, r_app.stderr)

        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        self.assertNotIn('staging_slot', cfg)
        self.assertEqual(cfg['worker_slots'], ['w1', 'w2'])
        with open(os.path.join(repo, '.refinery', 'profile.md'), encoding='utf-8') as f:
            self.assertNotIn('staging', f.read().lower())

        # Legacy 2.0.x / 3.0.0 config containing staging_slot: non-topology --update succeeds even while a worker slot is leased.
        cfg['staging_slot'] = 'staging'
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
            f.write('\n')
        git(repo, 'add', '.refinery')
        git(repo, 'commit', '-m', 'chore: add legacy refinery config')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        head = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', head, '--ticket', 'T1', '--reserve').returncode, 0)

        answers['fast_cmd'] = 'python -B -m unittest -q'
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_upd = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertEqual(r_upd.returncode, 0, r_upd.stdout + r_upd.stderr)

    def test_topology_update_ignores_legacy_staging_lease(self):
        repo = os.path.join(self.tmp, 'legacy-pinned-stg')
        init_repo(repo)
        answers = {
            'repo_name': 'legacy-pinned-stg',
            'mode': 'team',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -B -m unittest',
            'gate_cmd': 'python -B -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
        }
        ans_path = os.path.join(self.tmp, 'legacy-pinned-stg-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)

        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        cfg['staging_slot'] = 'staging'
        with open(cfg_path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(cfg, f, indent=2)
            f.write('\n')
        git(repo, 'add', '.refinery')
        git(repo, 'commit', '-m', 'chore: legacy config with staging_slot')

        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'init').returncode, 0)
        q_path = os.path.join(repo, '.refinery', 'state', 'QUEUE.json')
        with open(q_path, encoding='utf-8') as f:
            q = json.load(f)
        staging_entry = {
            'status': 'PINNED',
            'ticket_id': 'OLD-WAVE',
            'pinned_at': '2026-11-29T10:00:00+09:00',
            'reason': 'legacy staging lease',
        }
        q['slots']['staging'] = dict(staging_entry)
        with open(q_path, 'w', encoding='utf-8') as f:
            json.dump(q, f, indent=2)

        # All configured worker slots are IDLE: adding w3 succeeds through --apply and leaves the staging entry untouched.
        answers['worker_slots'] = ['w1', 'w2', 'w3']
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_upd_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertEqual(r_upd_dry.returncode, 0, r_upd_dry.stdout + r_upd_dry.stderr)
        uph = [l.split('=', 1)[1] for l in r_upd_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_upd_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--update', '--plan-hash', uph)
        self.assertEqual(r_upd_app.returncode, 0, r_upd_app.stdout + r_upd_app.stderr)

        with open(cfg_path, encoding='utf-8') as f:
            updated_cfg = json.load(f)
        self.assertEqual(updated_cfg['worker_slots'], ['w1', 'w2', 'w3'])
        with open(q_path, encoding='utf-8') as f:
            q_after = json.load(f)
        self.assertEqual(q_after['slots']['staging'], staging_entry)

        # With a configured worker slot IN_PROGRESS, a worker topology change is still refused.
        head = git(repo, 'rev-parse', 'HEAD')
        self.assertEqual(run_py(SLOTS_PY, '--repo', repo, 'prepare', 'w1', '--base', head, '--ticket', 'T1', '--reserve').returncode, 0)
        answers['worker_slots'] = ['w1', 'w2', 'w3', 'w4']
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_inprog = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertNotEqual(r_inprog.returncode, 0)
        self.assertIn('active leases', r_inprog.stderr)
        self.assertIn('w1=IN_PROGRESS', r_inprog.stderr)
        self.assertNotIn('staging=', r_inprog.stderr)

        # With a configured worker slot PINNED, the same topology update is still refused.
        with open(q_path, encoding='utf-8') as f:
            q_pin = json.load(f)
        q_pin['slots']['w1'] = {'status': 'PINNED', 'ticket_id': 'T1', 'reason': 'waiting'}
        with open(q_path, 'w', encoding='utf-8') as f:
            json.dump(q_pin, f, indent=2)
        r_pinned = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertNotEqual(r_pinned.returncode, 0)
        self.assertIn('active leases', r_pinned.stderr)
        self.assertIn('w1=PINNED', r_pinned.stderr)
        self.assertNotIn('staging=', r_pinned.stderr)

    def test_render_refuses_todo_placeholders_and_line_cap_overflow_and_custom_nested_ignore(self):
        repo = os.path.join(self.tmp, 'capdemo')
        init_repo(repo)
        bad_todo = {
            'repo_name': 'capdemo',
            'mode': 'team',
            'fast_cmd': 'TODO fill test cmd',
            'gate_cmd': 'pytest',
            'gate_count_regex': r'(\d+) passed',
        }
        ans_path = os.path.join(self.tmp, 'bad.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(bad_todo, f)
        r = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('placeholder', r.stderr)

        # Overflow profile > 100 lines
        big = {
            'repo_name': 'capdemo',
            'mode': 'team',
            'fast_cmd': 'pytest',
            'gate_cmd': 'pytest',
            'gate_count_regex': r'(\d+) passed',
            'extra_never': '\n'.join(f'- line {i}' for i in range(95)),
        }
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(big, f)
        r = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('cap <= 100', r.stderr)

        # Custom nested worktrees_dir generates root .gitignore entry + check --strict before init has 0 traceback!
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump({'repo_name': 'capdemo', 'mode': 'team', 'worktrees_dir': 'custom-wts',
                       'fast_cmd': 'pytest', 'gate_cmd': 'pytest', 'gate_count_regex': r'(\d+) passed'}, f)
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn('/custom-wts/', r_dry.stdout)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)
        git(repo, 'add', '.refinery', '.gitignore')
        git(repo, 'commit', '-m', 'chore: add refinery')
        r_st = run_py(CHECK_PY, '--repo', repo, '--strict')
        self.assertNotEqual(r_st.returncode, 0)
        self.assertNotIn('Traceback', r_st.stderr)
        self.assertIn('missing runtime', r_st.stdout)

    def test_discover_existing_worktrees_subdirs_and_no_phantom_unittest(self):
        repo = os.path.join(self.tmp, 'embedded-mono')
        init_repo(repo)
        with open(os.path.join(repo, 'pyproject.toml'), 'w', encoding='utf-8') as f:
            f.write('[project]\nname = "embedded-mono"\n')
        os.makedirs(os.path.join(repo, 'app', 'tools'))
        with open(os.path.join(repo, 'app', 'CMakeLists.txt'), 'w', encoding='utf-8') as f:
            f.write('cmake_minimum_required(VERSION 3.20)\n')
        with open(os.path.join(repo, 'app', 'west.lock.json'), 'w', encoding='utf-8') as f:
            f.write('{}\n')
        with open(os.path.join(repo, 'app', 'tools', 'run_checks.py'), 'w', encoding='utf-8') as f:
            f.write('print("ok")\n')
        git(repo, 'add', '-A')
        git(repo, 'commit', '-m', 'add app subcomponent')

        wt_dir = os.path.join(repo, 'mono-worktrees', 'w1')
        os.makedirs(os.path.dirname(wt_dir), exist_ok=True)
        git(repo, 'worktree', 'add', '-b', 'slot/w1', wt_dir, 'HEAD')

        r = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data['recommended_worktrees_dir'], '.refinery/worktrees')
        self.assertEqual(len(data['existing_worktrees']), 2)
        self.assertIn('cmake', data['stacks'])
        self.assertIn('zephyr-west', data['stacks'])
        self.assertIn('app/tools/run_checks.py', data['runner_hints'])
        self.assertNotIn('python3 -m unittest discover -s tests', data['fast_candidates'])

    def test_discover_counts_untracked_files_with_show_untracked_no(self):
        import importlib.util
        from unittest import mock

        repo = os.path.join(self.tmp, 'hidden-untracked')
        init_repo(repo)
        wt_dir = os.path.join(self.tmp, 'hidden-untracked-wt')
        git(repo, 'worktree', 'add', '-b', 'slot/w1', wt_dir, 'HEAD')
        git(repo, 'config', 'status.showUntrackedFiles', 'no')

        r0 = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r0.returncode, 0, r0.stderr)
        d0 = json.loads(r0.stdout)
        self.assertEqual(d0['dirty_count'], 0)
        self.assertEqual({w['is_primary']: w['dirty'] for w in d0['existing_worktrees']}, {True: 0, False: 0})

        with open(os.path.join(repo, 'untracked-primary.txt'), 'w', encoding='utf-8') as f:
            f.write('primary\n')
        with open(os.path.join(wt_dir, 'untracked-wt.txt'), 'w', encoding='utf-8') as f:
            f.write('worktree\n')

        # Raw git status hides both untracked files under status.showUntrackedFiles=no.
        self.assertEqual(git(repo, 'status', '--porcelain'), '')
        self.assertEqual(git(wt_dir, 'status', '--porcelain'), '')

        # discover.py counts both untracked files as dirty in primary and linked worktree.
        r1 = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = json.loads(r1.stdout)
        self.assertEqual(d1['dirty_count'], 1)
        by_primary = {w['is_primary']: w['dirty'] for w in d1['existing_worktrees']}
        self.assertEqual(by_primary, {True: 1, False: 1})

        # _repo.run_git passes -c status.showUntrackedFiles=all on every git invocation.
        spec = importlib.util.spec_from_file_location('_init_repo_mod', os.path.join(INIT_SCRIPTS, '_repo.py'))
        repo_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(repo_mod)
        fake_proc = subprocess.CompletedProcess(['git'], 0, stdout='', stderr='')
        with mock.patch.object(repo_mod.subprocess, 'run', return_value=fake_proc) as m_run:
            repo_mod.run_git(repo, 'status', '--porcelain')
        argv = m_run.call_args[0][0]
        self.assertIn('status.showUntrackedFiles=all', argv)
        idx = argv.index('status.showUntrackedFiles=all')
        self.assertGreater(idx, 0)
        self.assertEqual(argv[idx - 1], '-c')

    def test_worker_envelope_uses_writer_answer_and_preserves_customizations(self):
        import ast
        import contextlib
        import hashlib
        import importlib.util
        import io
        from unittest import mock

        repo = os.path.join(self.tmp, 'fit-300')
        init_repo(repo)
        answers = {
            'repo_name': 'fit-300',
            'mode': 'team',
            'default_branch': 'main',
            'integration_branch': 'main',
            'worktrees_dir': '.refinery/worktrees',
            'worker_slots': ['w1', 'w2'],
            'fast_cmd': 'python -m unittest',
            'gate_cmd': 'python -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
            'stacks': ['python'],
        }
        ans_path = os.path.join(self.tmp, 'fit-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)

        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph)
        self.assertEqual(r_app.returncode, 0, r_app.stderr)
        self.assertFalse(os.path.exists(os.path.join(repo, '.refinery', 'state')))

        env_path = os.path.join(repo, '.refinery', 'worker-envelope.md')
        with open(env_path, encoding='utf-8') as f:
            env_txt = f.read()
        env_lines = env_txt.splitlines()
        # The answer section still takes two lines and the rendered envelope keeps the base's 15 lines.
        self.assertEqual(len(env_lines), 15)
        self.assertLessEqual(len(env_lines), 40)
        self.assertEqual(env_lines[-2], '## Required Answer')
        self.assertEqual(env_lines[-1], 'Answer in the form the writer brief gives.')
        for phrase in (
            "the contract's `scope`",
            'If the preflight fails, answer BLOCKED.',
            'Run the targeted check as often as needed: `python -m unittest`.',
            'when progress needs input, permission or a scope change you do not have',
            'when no new observation or different hypothesis is left to test',
        ):
            self.assertIn(phrase, env_txt)
        self.assertEqual(env_txt.count('## '), 3)
        for retired in ('Required Receipt', 'worker_sha', 'changed_files', 'checks_passed', 'open_risks', 'FAILED',
                        'owned_paths', 'once', 'Stop on repeat', 'Two failures', 'status:', 'commit:', 'tests:', 'concerns:'):
            self.assertNotIn(retired, env_txt)

        # Simulate a 2.0.x / 3.0.0 repo with old 7-field worker-envelope.md:
        # unedited worker-envelope.md is re-rendered on --update; edited profile.md is preserved.
        old_env = (
            '# Worker Envelope: fit-300\n\n'
            '## Required Receipt (<= 500 words)\n'
            'Report exactly: `status` (`READY`|`BLOCKED`|`FAILED`), `base_sha`, `worker_sha`, `slot`, `changed_files`, `checks_passed`, `open_risks`.\n'
        )
        with open(env_path, 'w', encoding='utf-8') as f:
            f.write(old_env)
        manifest_path = os.path.join(repo, '.refinery', '.manifest.json')
        with open(manifest_path, encoding='utf-8') as f:
            manifest = json.load(f)
        manifest['files']['worker-envelope.md'] = hashlib.sha256(old_env.encode('utf-8')).hexdigest()
        with open(manifest_path, 'w', encoding='utf-8') as f:
            json.dump(manifest, f, indent=2)
        prof_path = os.path.join(repo, '.refinery', 'profile.md')
        with open(prof_path, 'a', encoding='utf-8') as f:
            f.write('\n## Custom Upgrade Note\n- Keep me.\n')

        r_udry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertEqual(r_udry.returncode, 0, r_udry.stderr)
        self.assertIn('PRESERVED_CUSTOMIZED=profile.md', r_udry.stdout)
        uph = [l.split('=', 1)[1] for l in r_udry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_uapp = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--update', '--plan-hash', uph)
        self.assertEqual(r_uapp.returncode, 0, r_uapp.stderr)
        with open(prof_path, encoding='utf-8') as f:
            self.assertIn('Custom Upgrade Note', f.read())
        with open(env_path, encoding='utf-8') as f:
            upgraded_env = f.read()
        self.assertEqual(upgraded_env, env_txt)

        # If worker-envelope.md itself was customized, --update preserves it.
        with open(env_path, 'a', encoding='utf-8') as f:
            f.write('\n- Repo-local worker rule.\n')
        answers['fast_cmd'] = 'python -m unittest -q'
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(answers, f)
        r_u2 = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run', '--update')
        self.assertEqual(r_u2.returncode, 0, r_u2.stderr)
        self.assertIn('worker-envelope.md', [l.split('=', 1)[1] for l in r_u2.stdout.splitlines() if l.startswith('PRESERVED_CUSTOMIZED=')][0].split(','))

        # render.py main holds plan-and-apply once, locking .refinery/state/.cp.lock iff state/ exists.
        with open(RENDER_PY, encoding='utf-8') as f:
            tree = ast.parse(f.read(), filename=RENDER_PY)
        main_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
        calls = [n.func.id for n in ast.walk(main_fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)]
        self.assertEqual(calls.count('_build_plan'), 1)
        self.assertEqual(calls.count('_apply'), 1)

        spec = importlib.util.spec_from_file_location('_init_render_mod', RENDER_PY)
        render_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render_mod)
        lock_calls = []

        @contextlib.contextmanager
        def _rec_lock(path, timeout=30.0):
            lock_calls.append(os.path.realpath(path))
            yield

        with mock.patch.object(render_mod, 'file_lock', side_effect=_rec_lock):
            with io.TextIOWrapper(io.BytesIO(), encoding='utf-8') as buf, contextlib.redirect_stdout(buf):
                rc = render_mod.main(['--repo', repo, '--answers', ans_path, '--dry-run', '--update'])
            self.assertEqual(rc, 0)
            self.assertEqual(lock_calls, [])

            state_dir = os.path.join(repo, '.refinery', 'state')
            os.makedirs(state_dir, exist_ok=True)
            with io.TextIOWrapper(io.BytesIO(), encoding='utf-8') as buf2, contextlib.redirect_stdout(buf2):
                rc2 = render_mod.main(['--repo', repo, '--answers', ans_path, '--dry-run', '--update'])
            self.assertEqual(rc2, 0)
            self.assertEqual(lock_calls, [os.path.realpath(os.path.join(state_dir, '.cp.lock'))])

        # codex-cli.md PREFLIGHT write-probe creates a unique file (mktemp) in git-dir and removes it.
        codex_path = os.path.join(REPO_ROOT, 'skills', 'refinery', 'references', 'adapters', 'codex-cli.md')
        with open(codex_path, encoding='utf-8') as f:
            codex_doc = f.read()
        self.assertNotIn(': > "$p"', codex_doc)
        self.assertNotIn('-$$', codex_doc)
        self.assertIn('mktemp "$d/', codex_doc)
        self.assertIn('XXXXXX', codex_doc)
        self.assertIn('rm ', codex_doc)

    def test_fast_command_is_optional_when_submit_runs_the_gate(self):
        import contextlib
        import importlib.util
        import io

        spec = importlib.util.spec_from_file_location('_init_render_fast_cmd', RENDER_PY)
        render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render)
        repo = os.path.join(self.tmp, 'optional-fast')
        init_repo(repo)
        exclude = os.path.join(repo, '.git', 'info', 'exclude')
        answers = {'gate_cmd': 'python -m unittest', 'fast_cmd': 'python -m unittest -q',
                   'gate_count_regex': r'^Ran ([0-9]+) tests? in '}
        _, ops, _, _, _ = render._build_plan(repo, exclude, answers, False, [])
        render._apply(ops)
        cfg_path = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)

        def plan_update(fast_answer, expected):
            _, ops, preserved, _, _ = render._build_plan(repo, exclude, fast_answer, True, [])
            self.assertEqual(preserved, [])
            files = {op['label']: op['new'] for op in ops}
            for name in ('config.json', 'profile.md', 'worker-envelope.md'):
                path = os.path.join(repo, '.refinery', name)
                with open(path, encoding='utf-8') as f:
                    files.setdefault(f'.refinery/{name}', f.read())
            self.assertEqual(json.loads(files['.refinery/config.json'])['checks']['fast_cmd'], expected)
            self.assertIn(f"**Worker fast check**: `{expected or 'none'}`", files['.refinery/profile.md'])
            env = files['.refinery/worker-envelope.md'].splitlines()
            self.assertEqual(len(env), 15)
            step = next(line for line in env if 'Fail-first check' in line)
            if expected:
                self.assertIn(f'`{expected}`', step)
            else:
                self.assertTrue(step.endswith('verify failure before fix, pass after).'), step)
            return files

        plan_update({}, answers['fast_cmd'])
        for fast_answer in (None, '', ' \t'):
            with self.subTest(fast_answer=fast_answer):
                plan_update({'fast_cmd': fast_answer}, None)
        fresh = render._normalize_answers({key: answers[key] for key in ('gate_cmd', 'gate_count_regex')}, repo)
        self.assertIsNone(json.loads(render._render_files(fresh, repo)['config.json'])['checks']['fast_cmd'])

        def write_checks(**checks):
            with open(cfg_path, 'w', encoding='utf-8') as f:
                json.dump(dict(cfg, checks=dict(gate_cmd=answers['gate_cmd'],
                                                gate_count_regex=answers['gate_count_regex'], **checks)), f)

        write_checks()
        plan_update({}, None)
        write_checks(fast_cmd=None)
        plan_update({}, None)
        for checks, diagnostic in (
            ({}, None),
            ({'gate_at_submit': True, 'fast_cmd': None}, None),
            ({'gate_at_submit': False, 'fast_cmd': None}, 'requires checks.fast_cmd'),
            ({'gate_at_submit': False, 'fast_cmd': answers['fast_cmd']}, None),
            ({'fast_cmd': 'echo one && echo two'}, 'checks.fast_cmd contains a shell operator'),
        ):
            with self.subTest(checks=checks):
                write_checks(**checks)
                result = run_py(CHECK_PY, '--repo', repo, '--bootstrap')
                self.assertEqual(result.returncode, 2 if diagnostic else 0, result.stdout + result.stderr)
                if diagnostic:
                    self.assertIn(diagnostic, result.stdout + result.stderr)

        write_checks(gate_at_submit=False, fast_cmd=None)
        for fast_answer in ({}, {'fast_cmd': None}, {'fast_cmd': ''}, {'fast_cmd': ' \t'}):
            with self.subTest(fast_answer=fast_answer):
                error = io.StringIO()
                with contextlib.redirect_stderr(error), self.assertRaises(SystemExit):
                    render._build_plan(repo, exclude, fast_answer, True, [])
                self.assertIn('fast_cmd when checks.gate_at_submit is false', error.getvalue())
        write_checks(gate_at_submit=False, fast_cmd=answers['fast_cmd'])
        self.assertIs(json.loads(plan_update({}, answers['fast_cmd'])['.refinery/config.json'])['checks']['gate_at_submit'],
                      False)

    def test_nested_node_non_shell_commands_refinery_subdir_gitignore_and_private_home_path(self):
        repo = os.path.join(self.tmp, 'mono-node')
        init_repo(repo)
        os.makedirs(os.path.join(repo, 'web app'))
        with open(os.path.join(repo, 'web app', 'package.json'), 'w', encoding='utf-8') as f:
            json.dump({'name': 'web-app', 'scripts': {'test': 'vitest run', 'build': 'tsc'}}, f)
        os.makedirs(os.path.join(repo, 'R&D'))
        with open(os.path.join(repo, 'R&D', 'package.json'), 'w', encoding='utf-8') as f:
            json.dump({'name': 'rd', 'scripts': {'test': 'vitest run'}}, f)
        os.makedirs(os.path.join(repo, 'api'))
        with open(os.path.join(repo, 'api', 'package.json'), 'w', encoding='utf-8') as f:
            json.dump({'name': 'api', 'scripts': {'test': 'jest', 'ci': 'jest --ci'}}, f)
        with open(os.path.join(repo, 'api', 'pnpm-lock.yaml'), 'w', encoding='utf-8') as f:
            f.write('lockfileVersion: 9.0\n')

        r_disc = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)
        data = json.loads(r_disc.stdout)
        self.assertIn('npm --prefix "web app" run test', data['fast_candidates'])
        self.assertIn('npm --prefix "R&D" run test', data['fast_candidates'])
        self.assertIn('pnpm --dir api run test', data['fast_candidates'])
        self.assertIn('pnpm --dir api run ci', data['gate_candidates'])
        for c in data['fast_candidates'] + data['gate_candidates']:
            self.assertNotIn('(cd ', c)
        # Verify quoted path parses as a single argument in _proc.build_command_argv
        sys.path.insert(0, REF_SCRIPTS)
        import _proc  # noqa: E402
        argv_sp = _proc.build_command_argv('npm --prefix "web app" run test')
        self.assertEqual(argv_sp[1:], ['--prefix', 'web app', 'run', 'test'])

        # Team mode with custom subdir inside .refinery/ -> writes wt/ into .refinery/.gitignore
        ans = {
            'repo_name': 'mono-node',
            'mode': 'team',
            'worktrees_dir': '.refinery/wt',
            'fast_cmd': 'npm --prefix "web app" run test',
            'gate_cmd': 'pnpm --dir api run ci',
            'gate_count_regex': r'(\d+) passed',
        }
        ans_path = os.path.join(self.tmp, 'mono-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(ans, f)
        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph).returncode, 0)
        with open(os.path.join(repo, '.refinery', '.gitignore'), encoding='utf-8') as f:
            self.assertIn('wt/', f.read().splitlines())
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)

        # Windows personal home path appearing ONLY in config.json (JSON-escaped \\) MUST be caught by check.py AND render.py!
        win_home = 'C:\\' + 'Users\\' + 'alice\\bin\\tool'
        cfg_file = os.path.join(repo, '.refinery', 'config.json')
        with open(cfg_file, encoding='utf-8') as f:
            orig_cfg = json.load(f)
        bad_cfg = json.loads(json.dumps(orig_cfg))
        bad_cfg['checks']['fast_cmd'] = win_home
        with open(cfg_file, 'w', encoding='utf-8') as f:
            json.dump(bad_cfg, f, indent=2)
        r_win_cfg = run_py(CHECK_PY, '--repo', repo, '--bootstrap')
        self.assertNotEqual(r_win_cfg.returncode, 0)
        self.assertIn('personal home path', r_win_cfg.stdout)
        with open(cfg_file, 'w', encoding='utf-8') as f:
            json.dump(orig_cfg, f, indent=2)

        bad_win_ans = dict(ans, fast_cmd=win_home)
        bad_win_path = os.path.join(self.tmp, 'bad-win-ans.json')
        with open(bad_win_path, 'w', encoding='utf-8') as f:
            json.dump(bad_win_ans, f)
        r_win_rend = run_py(RENDER_PY, '--repo', repo, '--answers', bad_win_path, '--dry-run', '--update')
        self.assertNotEqual(r_win_rend.returncode, 0)
        self.assertIn('personal home path', r_win_rend.stderr)

        # Valid team paths/URLs containing lowercase 'users' and wildcard globs MUST NOT false-positive,
        # while personal home paths (Windows, POSIX, compiler flags, Git Bash/WSL mounts) MUST be refused.
        ok_users_ans = dict(
            ans,
            fast_cmd='npm --prefix packages/users/web run test',
            gate_cmd='npm --prefix packages/users/web run build',
            gate_definition_globs=['**/home/*.ts', '*/home/*.ts'],
            extra_never='Keep REST docs /api/users/list, https://api.github.com/users/octocat, and data:/users/app accurate.',
        )
        ok_users_path = os.path.join(self.tmp, 'ok-users-ans.json')
        with open(ok_users_path, 'w', encoding='utf-8') as f:
            json.dump(ok_users_ans, f)
        r_ok_u = run_py(RENDER_PY, '--repo', repo, '--answers', ok_users_path, '--dry-run', '--update')
        self.assertEqual(r_ok_u.returncode, 0, r_ok_u.stderr)
        uph = [l.split('=', 1)[1] for l in r_ok_u.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', repo, '--answers', ok_users_path, '--apply', '--update', '--plan-hash', uph).returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)

        for idx, bad_cmd in enumerate((
            '/' + 'home/' + 'alice/bin/test',
            'clang -I/' + 'home/' + 'alice/sdk/include -fsyntax-only main.c',
            'clang-cl /I/' + 'home/' + 'alice/include /c main.cpp',
            'clang-cl /I C:\\' + 'Users\\' + 'alice\\include /c main.cpp',
            '/c/' + 'Users/' + 'alice/proj/.venv/Scripts/python -m unittest',
            '/mnt/c/' + 'Users/' + 'alice',
            '//wsl.localhost/Ubuntu/' + 'home/' + 'alice/bin/tool',
        )):
            bad_p = os.path.join(self.tmp, f'bad-home-{idx}.json')
            with open(bad_p, 'w', encoding='utf-8') as f:
                json.dump(dict(ans, fast_cmd=bad_cmd), f)
            r_bh = run_py(RENDER_PY, '--repo', repo, '--answers', bad_p, '--dry-run', '--update')
            self.assertNotEqual(r_bh.returncode, 0, f'should refuse {bad_cmd}')
            self.assertIn('personal home path', r_bh.stderr)

        # Team mode refuses personal home path in profile.md, whereas private mode allows it!
        fake_home = '/' + 'Users/' + 'alice'
        with open(os.path.join(repo, '.refinery', 'profile.md'), 'a', encoding='utf-8') as f:
            f.write(f'\n- Local tool: {fake_home}/bin/tool\n')
        r_team_home = run_py(CHECK_PY, '--repo', repo, '--bootstrap')
        self.assertNotEqual(r_team_home.returncode, 0)
        self.assertIn('personal home path', r_team_home.stdout)

        priv = os.path.join(self.tmp, 'priv-home')
        init_repo(priv)
        priv_ans = {
            'repo_name': 'priv-home',
            'mode': 'private',
            'fast_cmd': f'{fake_home}/.venv/bin/python -m unittest',
            'gate_cmd': f'{fake_home}/.venv/bin/python -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
        }
        priv_ans_path = os.path.join(self.tmp, 'priv-ans.json')
        with open(priv_ans_path, 'w', encoding='utf-8') as f:
            json.dump(priv_ans, f)
        r_pd = run_py(RENDER_PY, '--repo', priv, '--answers', priv_ans_path, '--dry-run')
        self.assertEqual(r_pd.returncode, 0, r_pd.stderr)
        pph = [l.split('=', 1)[1] for l in r_pd.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', priv, '--answers', priv_ans_path, '--apply', '--plan-hash', pph).returncode, 0)
        r_priv_chk = run_py(CHECK_PY, '--repo', priv, '--bootstrap')
        self.assertEqual(r_priv_chk.returncode, 0, r_priv_chk.stdout + r_priv_chk.stderr)

        # Private -> Team --update MUST refuse a preserved lowercase Windows home path in config.json OR profile.md!
        lower_win_home = 'c:\\' + 'users\\' + 'Example\\sdk'
        priv_cfg_path = os.path.join(priv, '.refinery', 'config.json')
        with open(priv_cfg_path, encoding='utf-8') as f:
            pcfg = json.load(f)
        pcfg['custom_local_sdk'] = lower_win_home
        with open(priv_cfg_path, 'w', encoding='utf-8') as f:
            json.dump(pcfg, f, indent=2)
        team_mig_ans = {
            'repo_name': 'priv-home',
            'mode': 'team',
            'fast_cmd': 'python -m unittest',
            'gate_cmd': 'python -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
        }
        team_mig_path = os.path.join(self.tmp, 'team-mig-ans.json')
        with open(team_mig_path, 'w', encoding='utf-8') as f:
            json.dump(team_mig_ans, f)
        r_mig = run_py(RENDER_PY, '--repo', priv, '--answers', team_mig_path, '--dry-run', '--update')
        self.assertNotEqual(r_mig.returncode, 0)
        self.assertIn('personal home path', r_mig.stderr)

        # Remove from config.json, place forward-slash Windows home path in preserved profile.md -> STILL refused!
        pcfg.pop('custom_local_sdk', None)
        with open(priv_cfg_path, 'w', encoding='utf-8') as f:
            json.dump(pcfg, f, indent=2)
        fwd_win_home = 'C:/' + 'users/' + 'Example/sdk'
        with open(os.path.join(priv, '.refinery', 'profile.md'), 'a', encoding='utf-8') as f:
            f.write(f'\n- Local: {fwd_win_home}\n')
        r_mig2 = run_py(RENDER_PY, '--repo', priv, '--answers', team_mig_path, '--dry-run', '--update')
        self.assertNotEqual(r_mig2.returncode, 0)
        self.assertIn('personal home path', r_mig2.stderr)

    def test_check_ignores_scanner_collisions_init_still_reports(self):
        repo = os.path.join(self.tmp, 'scan-app')
        init_repo(repo)
        ans = {
            'repo_name': 'scan-app',
            'mode': 'team',
            'worktrees_dir': '.refinery/worktrees',
            'fast_cmd': 'python -m unittest',
            'gate_cmd': 'python -m unittest -v',
            'gate_count_regex': r'^Ran ([0-9]+) tests? in ',
        }
        ans_path = os.path.join(self.tmp, 'scan-ans.json')
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(ans, f)

        r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertNotIn('scanner_excludes_verified', r_dry.stdout)
        ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph)
        self.assertEqual(r_app.returncode, 0, r_app.stderr)

        with open(os.path.join(repo, '.refinery', 'config.json'), encoding='utf-8') as f:
            rendered_cfg = json.load(f)
        self.assertNotIn('scanner_excludes_verified', rendered_cfg)

        git(repo, 'add', '.refinery')
        git(repo, 'commit', '-m', 'chore: add refinery')
        r_init = run_py(SLOTS_PY, '--repo', repo, 'init')
        self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)

        r_boot_clean = run_py(CHECK_PY, '--repo', repo, '--bootstrap', '--json')
        r_strict_clean = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_boot_clean.returncode, 0, r_boot_clean.stdout + r_boot_clean.stderr)
        self.assertEqual(r_strict_clean.returncode, 0, r_strict_clean.stdout + r_strict_clean.stderr)
        boot_clean = json.loads(r_boot_clean.stdout)
        strict_clean = json.loads(r_strict_clean.stdout)
        self.assertTrue(boot_clean['ok'])
        self.assertTrue(strict_clean['ok'])

        # Add scanners that refinery-init flags (both error and warning severity) without .refinery excludes
        os.makedirs(os.path.join(repo, 'node_modules'))
        with open(os.path.join(repo, 'jest.config.js'), 'w', encoding='utf-8') as f:
            f.write('module.exports = { testEnvironment: "node" };\n')
        with open(os.path.join(repo, 'tsconfig.json'), 'w', encoding='utf-8') as f:
            f.write('{"compilerOptions": {}}\n')

        # refinery-init discovery still reports scanner_collisions as in the base
        r_disc = run_py(DISCOVER_PY, '--repo', repo, '--json')
        self.assertEqual(r_disc.returncode, 0, r_disc.stderr)
        disc_tools = {c['tool'] for c in json.loads(r_disc.stdout)['scanner_collisions']}
        self.assertTrue({'node_modules', 'jest', 'tsconfig'}.issubset(disc_tools))

        # check.py --bootstrap and --strict get the exact same result as without those scanner files
        r_boot_col = run_py(CHECK_PY, '--repo', repo, '--bootstrap', '--json')
        r_strict_col = run_py(CHECK_PY, '--repo', repo, '--strict', '--json')
        self.assertEqual(r_boot_col.returncode, 0, r_boot_col.stdout + r_boot_col.stderr)
        self.assertEqual(r_strict_col.returncode, 0, r_strict_col.stdout + r_strict_col.stderr)
        self.assertEqual(json.loads(r_boot_col.stdout), boot_clean)
        self.assertEqual(json.loads(r_strict_col.stdout), strict_clean)

        # Legacy config.json still carrying scanner_excludes_verified loads and passes check.py --strict
        legacy = os.path.join(self.tmp, 'legacy-cfg')
        init_repo(legacy)
        with open(os.path.join(legacy, 'jest.config.js'), 'w', encoding='utf-8') as f:
            f.write('module.exports = {};\n')
        r_ldry = run_py(RENDER_PY, '--repo', legacy, '--answers', ans_path, '--dry-run')
        self.assertEqual(r_ldry.returncode, 0, r_ldry.stderr)
        lph = [l.split('=', 1)[1] for l in r_ldry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
        self.assertEqual(run_py(RENDER_PY, '--repo', legacy, '--answers', ans_path, '--apply', '--plan-hash', lph).returncode, 0)
        lcfg_path = os.path.join(legacy, '.refinery', 'config.json')
        with open(lcfg_path, encoding='utf-8') as f:
            lcfg = json.load(f)
        lcfg['scanner_excludes_verified'] = False
        with open(lcfg_path, 'w', encoding='utf-8') as f:
            json.dump(lcfg, f, indent=2)
        git(legacy, 'add', '.refinery', 'jest.config.js')
        git(legacy, 'commit', '-m', 'chore: legacy config')
        self.assertEqual(run_py(SLOTS_PY, '--repo', legacy, 'init').returncode, 0)
        r_lstrict = run_py(CHECK_PY, '--repo', legacy, '--strict', '--json')
        self.assertEqual(r_lstrict.returncode, 0, r_lstrict.stdout + r_lstrict.stderr)
        ldata = json.loads(r_lstrict.stdout)
        self.assertTrue(ldata['ok'])
        self.assertEqual(ldata['errors'], [])
        self.assertEqual(ldata['warnings'], [baseline_warning(legacy)])

        # Docs no longer mention scanner_excludes_verified and scanner-collisions.md keeps exclusions
        init_dir = os.path.join(REPO_ROOT, 'skills', 'refinery-init')
        for rel in ('SKILL.md', os.path.join('references', 'interview-guide.md'), os.path.join('references', 'scanner-collisions.md')):
            with open(os.path.join(init_dir, rel), encoding='utf-8') as f:
                self.assertNotIn('scanner_excludes_verified', f.read(), rel)
        with open(os.path.join(init_dir, 'references', 'scanner-collisions.md'), encoding='utf-8') as f:
            sc_doc = f.read()
        for tool in ('Jest', 'Vitest', 'TypeScript', 'Flat ESLint', 'Pytest', 'Docker'):
            self.assertIn(tool, sc_doc)
        self.assertIn('.refinery', sc_doc)

    def test_check_writes_no_state_and_reports_refused_hooks_as_before(self):
        # check.py --strict and --bootstrap leave .refinery/state/ unchanged in private and team mode (no hook staging), report a
        # private-mode hook the trusted-hook checks refuse as the base does (the loader's message on stderr), and no longer fail
        # on the staging cache .refinery/state/trusted-hooks, so an error such a failure masked is reported.
        def snap(sdir):
            out = {}
            for root, dirs, files in os.walk(sdir):
                for name in dirs:
                    out[os.path.relpath(os.path.join(root, name), sdir)] = 'dir'
                for name in files:
                    path = os.path.join(root, name)
                    with open(path, 'rb') as f:
                        out[os.path.relpath(path, sdir)] = (os.stat(path).st_mtime_ns, f.read())
            return out

        def assert_report(r, mode, code, errors, stderr='', warnings=()):
            self.assertEqual((r.returncode, r.stderr), (code, stderr), r.stdout + r.stderr)
            lines = r.stdout.splitlines()
            first = lines[0] if lines else ''
            self.assertTrue(first.startswith(f'[check:{mode}] {"FAIL" if errors else "PASS"} primary='), r.stdout)
            suffix = ' usable_slots=2' if mode == 'strict' else ''
            self.assertTrue(first.endswith(f' errors={len(errors)} warnings={len(warnings)}{suffix}'), r.stdout)
            self.assertEqual(lines[1:], [f'  WARN: {w}' for w in warnings] + [f'  ERR:  {e}' for e in errors])

        def make_repo(mode):
            name = f'nowrite-{mode}'
            repo = os.path.join(self.tmp, name)
            init_repo(repo)
            hooks = os.path.join(repo, '.refinery', 'hooks')
            os.makedirs(hooks)
            for fname, body in (('post_prepare.py', 'print("pp")\n'), ('gate.py', 'print("GATE_OK")\n'), ('gate.txt', 'not a hook\n')):
                with open(os.path.join(hooks, fname), 'w', encoding='utf-8') as f:
                    f.write(body)
            ans = {
                'repo_name': name, 'mode': mode, 'default_branch': 'main', 'integration_branch': 'main',
                'worktrees_dir': '.refinery/worktrees', 'worker_slots': ['w1', 'w2'], 'fast_cmd': 'python -c "print(1)"',
                'gate_cmd': '', 'gate_script': '.refinery/hooks/gate.py', 'gate_success_regex': 'GATE_OK',
                'gate_count_regex': r'^GATE_OK$',
                'post_prepare': '.refinery/hooks/post_prepare.py',
            }
            ans_path = os.path.join(self.tmp, f'{name}-ans.json')
            with open(ans_path, 'w', encoding='utf-8') as f:
                json.dump(ans, f)
            r_dry = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            ph = [l.split('=', 1)[1] for l in r_dry.stdout.splitlines() if l.startswith('PLAN_HASH=')][0]
            r_app = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--apply', '--plan-hash', ph)
            self.assertEqual(r_app.returncode, 0, r_app.stderr)
            if mode == 'team':
                git(repo, 'add', '-A')
                git(repo, 'commit', '-m', 'chore: add refinery')
            r_init = run_py(SLOTS_PY, '--repo', repo, 'init')
            self.assertEqual(r_init.returncode, 0, r_init.stdout + r_init.stderr)
            sdir = os.path.join(repo, '.refinery', 'state')
            trusted = os.path.join(sdir, 'trusted-hooks')
            self.assertTrue(os.path.isdir(trusted))
            shutil.rmtree(trusted)  # slots.py init staged the hooks; without that cache a check that stages writes again
            return repo, sdir, trusted

        # 1) Private and team mode: --strict and --bootstrap pass and change nothing under .refinery/state/.
        repos = {mode: make_repo(mode) for mode in ('private', 'team')}
        for mode, (repo, sdir, _) in repos.items():
            before = snap(sdir)
            for flag in ('--strict', '--bootstrap'):
                warnings = [baseline_warning(repo)] if flag == '--strict' else []
                assert_report(run_py(CHECK_PY, '--repo', repo, flag), flag[2:], 0, [], warnings=warnings)
                self.assertEqual(snap(sdir), before, f'{mode} {flag}')
        # Match the integration tree under the trusted hook and gate-script digests, without restaging either.
        team, sdir, trusted = repos['team']
        cfg_path = os.path.join(team, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            team_cfg = json.load(f)
        del team_cfg['checks']['gate_count_regex']
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(team_cfg, f)
        git(team, 'commit', '-am', 'Remove the count pattern')
        head = git(team, 'rev-parse', 'HEAD')
        gate = run_py(SLOTS_PY, '--repo', team, 'gate', '--candidate', head, '--base', head, '--ticket', 'T1')
        self.assertEqual(gate.returncode, 2, gate.stdout + gate.stderr)
        receipt_path = gate.stderr.strip().split('recorded at ', 1)[1]
        shutil.rmtree(trusted)
        with open(receipt_path, encoding='utf-8') as f:
            receipt = json.load(f)
        self.assertIsNone(receipt['test_count'])
        del receipt['test_count_error']
        legacy = {k: v for k, v in receipt.items() if k != 'test_count'}
        missing = 'config.json requires checks.gate_count_regex'
        for record in (
            receipt,
            dict(legacy, unittest_zero_tests=None),
            dict(legacy, unittest_zero_tests=True),
            dict(legacy, unittest_zero_tests=False),
            dict(receipt, cmd_sha='f' * 64),
        ):
            with open(receipt_path, 'w', encoding='utf-8') as f:
                json.dump(record, f)
            before = snap(sdir)
            result = run_py(CHECK_PY, '--repo', team, '--json')
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report['errors'], [missing])
            self.assertEqual(report['warnings'], [baseline_warning(team, head)])
            self.assertEqual(snap(sdir), before)
        with open(receipt_path, 'w', encoding='utf-8') as f:
            json.dump(receipt, f)
        before = snap(sdir)
        assert_report(run_py(CHECK_PY, '--repo', team, '--bootstrap'), 'bootstrap', 2, [missing])
        self.assertEqual(snap(sdir), before)

        priv, sdir, trusted = repos['private']

        # 2) A staging cache that cannot be created (trusted-hooks is a file) no longer fails the check, and an error that
        #    failure masked in the base (a pending journal) is reported.
        with open(trusted, 'w', encoding='utf-8') as f:
            f.write('not a directory\n')
        before = snap(sdir)
        assert_report(run_py(CHECK_PY, '--repo', priv, '--strict'), 'strict', 0, [], warnings=[baseline_warning(priv)])
        self.assertEqual(snap(sdir), before)
        jpath = os.path.join(sdir, '.promote.journal.json')
        with open(jpath, 'w', encoding='utf-8') as f:
            json.dump({}, f)
        before = snap(sdir)
        assert_report(run_py(CHECK_PY, '--repo', priv, '--strict'), 'strict', 2,
                      ['unresolved .promote.journal.json present; run check.py --reconcile'], warnings=[baseline_warning(priv)])
        self.assertEqual(snap(sdir), before)
        os.remove(jpath)
        os.remove(trusted)

        # 3) Private mode: a configured hook the trusted-hook checks refuse (a refused extension; a path that resolves outside
        #    .refinery/hooks/) is reported as in the base, with the message slots.py's loader gives on stderr, the summary
        #    and the validation error on stdout and exit 2, and nothing is staged.
        outside = os.path.join(self.tmp, 'outside-hooks')
        os.makedirs(outside)
        with open(os.path.join(outside, 'pp.py'), 'w', encoding='utf-8') as f:
            f.write('print("outside")\n')
        link = os.path.join(priv, '.refinery', 'hooks', 'ext')
        if os.name == 'nt':
            subprocess.run(['cmd', '/c', 'mklink', '/J', link, outside], check=True, capture_output=True)
        else:
            os.symlink(outside, link)
        cfg_path = os.path.join(priv, '.refinery', 'config.json')
        with open(cfg_path, encoding='utf-8') as f:
            cfg = json.load(f)
        hook_error = 'private-mode hooks failed trusted hook validation (see the message above)'
        for pp_rel, gs_rel, message in (
            ('.refinery/hooks/post_prepare.py', '.refinery/hooks/gate.txt',
             "refinery: refused: gate_script '.refinery/hooks/gate.txt' extension must be one of ['.ps1', '.py', '.sh']\n"),
            ('.refinery/hooks/ext/pp.py', '.refinery/hooks/gate.py',
             'refinery: configured post_prepare missing or escapes .refinery/hooks/: .refinery/hooks/ext/pp.py\n'),
        ):
            cfg['hooks']['post_prepare'] = pp_rel
            cfg['checks']['gate_script'] = gs_rel
            with open(cfg_path, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, indent=2)
            r_rcpt = run_py(SLOTS_PY, '--repo', priv, 'receipt', 'w1', '--task-id', 't1', '--worker-sha', '0' * 40)
            self.assertEqual((r_rcpt.returncode, r_rcpt.stderr), (2, message), r_rcpt.stdout + r_rcpt.stderr)
            if os.path.isdir(trusted):
                shutil.rmtree(trusted)
            before = snap(sdir)
            r_chk = run_py(CHECK_PY, '--repo', priv, '--strict')
            assert_report(r_chk, 'strict', 2, [hook_error], stderr=message)
            self.assertEqual(snap(sdir), before, pp_rel)
        del cfg['checks']['gate_count_regex']
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f)
        assert_report(run_py(CHECK_PY, '--repo', priv, '--strict'), 'strict', 2, [hook_error, missing], stderr=message)
        self.assertEqual(snap(sdir), before)
        if os.name == 'nt':
            os.rmdir(link)
        else:
            os.unlink(link)

    def test_probe_git_write_removed(self):
        repo = os.path.join(self.tmp, 'probe-gone')
        init_repo(repo)
        git_dir = git(repo, 'rev-parse', '--absolute-git-dir')
        before = sorted(os.listdir(git_dir))

        r_probe = run_py(CHECK_PY, '--repo', repo, '--probe-git-write')
        self.assertEqual(r_probe.returncode, 2, r_probe.stdout + r_probe.stderr)
        self.assertIn('unrecognized arguments', r_probe.stderr)
        self.assertEqual(sorted(os.listdir(git_dir)), before)

        r_dir = run_py(CHECK_PY, '--repo', repo, '--dir', repo)
        self.assertEqual(r_dir.returncode, 2, r_dir.stdout + r_dir.stderr)
        self.assertIn('unrecognized arguments', r_dir.stderr)

        r_help = run_py(CHECK_PY, '--help')
        self.assertEqual(r_help.returncode, 0, r_help.stderr)
        self.assertNotIn('--probe-git-write', r_help.stdout)
        self.assertNotIn('--dir', r_help.stdout)

        with open(CHECK_PY, encoding='utf-8') as f:
            check_src = f.read()
        self.assertNotIn('probe_git_write', check_src)
        self.assertNotIn('probe-git-write', check_src)
        self.assertNotIn('detect_scanner_collisions', check_src)
        self.assertNotIn('--dir', check_src)

        codex_path = os.path.join(REPO_ROOT, 'skills', 'refinery', 'references', 'adapters', 'codex-cli.md')
        with open(codex_path, encoding='utf-8') as f:
            codex_doc = f.read()
        self.assertNotIn('--probe-git-write', codex_doc)
        self.assertIn('during preflight', codex_doc.lower())
        self.assertIn('git rev-parse --git-dir', codex_doc)
        self.assertIn('if the probe fails, stop the run', codex_doc.lower())

        init_dir = os.path.join(REPO_ROOT, 'skills', 'refinery-init')
        for rel in ('SKILL.md', os.path.join('references', 'interview-guide.md'), os.path.join('references', 'scanner-collisions.md')):
            with open(os.path.join(init_dir, rel), encoding='utf-8') as f:
                self.assertNotIn('--probe-git-write', f.read(), rel)


if __name__ == '__main__':
    unittest.main()
