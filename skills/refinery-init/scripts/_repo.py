#!/usr/bin/env python3
"""Standalone Git, locking, and scanner-collision helpers for refinery-init."""
import contextlib
import hashlib
import os
import re
import subprocess
import sys
import time

MIN_GIT_VERSION = (2, 38, 0)
if os.name == 'nt':
    os.environ['NoDefaultCurrentDirectoryInExePath'] = '1'


def fail(msg):
    sys.stderr.write(f'refinery-init: {msg}\n')
    sys.exit(2)


def sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def read_text(path, max_bytes=262144):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read(max_bytes)
    except OSError:
        return ''


def run_git(cwd, *args, check=True):
    proc = subprocess.run(
        ['git', '--no-replace-objects', '-c', 'core.fsmonitor=false', '-c', 'status.showUntrackedFiles=all', '-C', cwd, *args],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
    )
    if check and proc.returncode != 0:
        fail(f"git {' '.join(args)} failed: {(proc.stderr or proc.stdout).strip()}")
    return proc


def parse_git_version(cwd):
    p = run_git(cwd, '--version', check=False)
    if p.returncode != 0:
        return None, (p.stderr or p.stdout).strip()
    m = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', p.stdout)
    if not m:
        return None, p.stdout.strip()
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)), p.stdout.strip()


def list_worktrees(repo_path):
    p = run_git(repo_path, 'worktree', 'list', '--porcelain', check=False)
    if p.returncode != 0:
        return []
    entries, cur = [], {}
    for line in p.stdout.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(' ')
        if k in ('worktree', 'HEAD', 'branch'):
            cur['path' if k == 'worktree' else k.lower()] = v.strip()
        elif k in ('bare', 'detached', 'locked', 'prunable'):
            cur[k] = True
    if cur:
        entries.append(cur)
    return entries


def resolve_repo_identity(repo_path, explicit_primary=None):
    start = os.path.realpath(repo_path)
    if not os.path.isdir(start):
        fail(f'repository path not found: {repo_path}')
    p_bare = run_git(start, 'rev-parse', '--is-bare-repository', check=False)
    if p_bare.returncode != 0:
        fail(f'not a git repository: {start}')
    is_bare = p_bare.stdout.strip().lower() == 'true'
    if is_bare and not explicit_primary:
        return {'is_bare': True, 'bare_requires_primary': True, 'primary_checkout': None}

    target = os.path.realpath(explicit_primary) if explicit_primary else start
    top = os.path.realpath(run_git(target, 'rev-parse', '--show-toplevel').stdout.strip())
    abs_git = os.path.realpath(run_git(top, 'rev-parse', '--absolute-git-dir').stdout.strip())
    common = os.path.realpath(run_git(top, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip())
    exclude_path = run_git(top, 'rev-parse', '--path-format=absolute', '--git-path', 'info/exclude').stdout.strip()
    is_sep_gitdir = os.path.isfile(os.path.join(top, '.git'))

    primary = top
    is_primary = (abs_git == common)
    if not is_primary and not explicit_primary:
        for e in list_worktrees(top):
            if e.get('bare'):
                continue
            ep = os.path.realpath(e['path'])
            pg = run_git(ep, 'rev-parse', '--absolute-git-dir', check=False)
            if pg.returncode == 0 and os.path.realpath(pg.stdout.strip()) == common:
                primary = ep
                break
    return {
        'is_bare': False,
        'bare_requires_primary': False,
        'primary_checkout': primary,
        'git_dir': abs_git,
        'git_common_dir': common,
        'exclude_path': exclude_path,
        'is_primary_checkout': is_primary,
        'is_submodule_or_separate_gitdir': is_sep_gitdir,
    }


@contextlib.contextmanager
def file_lock(lock_path, timeout=30.0):
    """Standalone byte-0 cross-platform exclusive file lock matching refinery/_fs.py."""
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    f = open(lock_path, 'a+b')
    acquired = False
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0, os.SEEK_END)
            if f.tell() == 0:
                f.write(b'\x00')
                f.flush()
            deadline = time.monotonic() + float(timeout)
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        fail(f'timed out waiting for lock {lock_path}')
                    time.sleep(0.05)
        else:
            import fcntl
            deadline = time.monotonic() + float(timeout)
            while True:
                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        fail(f'timed out waiting for lock {lock_path}')
                    time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == 'nt':
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def detect_collisions(primary):
    has_nm = os.path.isdir(os.path.join(primary, 'node_modules'))
    cols = []
    if has_nm:
        cols.append({'tool': 'node_modules', 'severity': 'error', 'detail': 'nested worktrees inherit <primary>/node_modules upward; use sibling worktrees_dir.'})
    pkg = read_text(os.path.join(primary, 'package.json')) if os.path.isfile(os.path.join(primary, 'package.json')) else ''

    specs = (
        ('jest', ('jest.config.js', 'jest.config.cjs', 'jest.config.mjs', 'jest.config.ts', 'jest.config.json'), '"jest"', 'error', 'Jest detected without .refinery in testPathIgnorePatterns.'),
        ('vitest', ('vitest.config.ts', 'vitest.config.js', 'vitest.config.mts', 'vitest.config.mjs', 'vite.config.ts'), '"vitest"', 'error', 'Vitest detected without explicit .refinery exclude.'),
        ('eslint-flat', ('eslint.config.js', 'eslint.config.mjs', 'eslint.config.cjs', 'eslint.config.ts'), None, 'error', 'Flat ESLint config lacks global .refinery/** ignore.'),
        ('tsconfig', ('tsconfig.json',), None, 'warn', 'tsconfig.json does not exclude .refinery.'),
    )
    for tool, files, marker, sev, detail in specs:
        found = [fn for fn in files if os.path.isfile(os.path.join(primary, fn))]
        if found or (marker and marker in pkg):
            texts = [read_text(os.path.join(primary, fn)) for fn in found] + ([pkg] if marker else [])
            if not any('.refinery' in t for t in texts):
                cols.append({'tool': tool, 'severity': sev, 'detail': detail})

    for py_cfg in ('pyproject.toml', 'pytest.ini', 'setup.cfg'):
        p = os.path.join(primary, py_cfg)
        if os.path.isfile(p):
            t = read_text(p)
            if 'norecursedirs' in t and '.refinery' not in t and '.*' not in t:
                cols.append({'tool': 'pytest', 'severity': 'error', 'detail': f'{py_cfg} sets custom norecursedirs without .* or .refinery.'})

    if os.path.isfile(os.path.join(primary, 'Dockerfile')):
        dign = os.path.join(primary, '.dockerignore')
        if not os.path.isfile(dign) or '.refinery' not in read_text(dign):
            cols.append({'tool': 'docker', 'severity': 'error', 'detail': 'Dockerfile present without .refinery in .dockerignore.'})

    return has_nm, cols
