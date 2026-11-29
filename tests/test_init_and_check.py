#!/usr/bin/env python3
"""Unit tests for discover.py, render.py, and check.py (stacks, collisions, private mode, manifest --update)."""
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
            'stacks': ['python'],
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

        # check.py --bootstrap passes BEFORE state/ exists; --strict fails before slots.py init
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--bootstrap').returncode, 0)
        self.assertNotEqual(run_py(CHECK_PY, '--repo', repo, '--strict').returncode, 0)
        self.assertEqual(run_py(CHECK_PY, '--repo', repo, '--probe-git-write').returncode, 0)

        # Customize profile.md -> --update preserves customized file AND applies updated nested checks.gate_cmd
        prof_path = os.path.join(repo, '.refinery', 'profile.md')
        with open(prof_path, 'a', encoding='utf-8') as f:
            f.write('\n## Custom Team Section\n- Keep me.\n')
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

    def test_render_refuses_todo_placeholders_and_line_cap_overflow_and_custom_nested_ignore(self):
        repo = os.path.join(self.tmp, 'capdemo')
        init_repo(repo)
        bad_todo = {
            'repo_name': 'capdemo',
            'mode': 'team',
            'fast_cmd': 'TODO fill test cmd',
            'gate_cmd': 'pytest',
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
            'extra_never': '\n'.join(f'- line {i}' for i in range(95)),
        }
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump(big, f)
        r = run_py(RENDER_PY, '--repo', repo, '--answers', ans_path, '--dry-run')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('cap <= 100', r.stderr)

        # Custom nested worktrees_dir generates root .gitignore entry + check --strict before init has 0 traceback!
        with open(ans_path, 'w', encoding='utf-8') as f:
            json.dump({'repo_name': 'capdemo', 'mode': 'team', 'worktrees_dir': 'custom-wts', 'fast_cmd': 'pytest', 'gate_cmd': 'pytest'}, f)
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
            generated_globs=['**/home/*.ts', '*/home/*.ts'],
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


if __name__ == '__main__':
    unittest.main()
