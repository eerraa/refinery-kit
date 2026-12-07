#!/usr/bin/env python3
"""Hardened Git wrappers, worktree inventory, and glob helpers for Refinery."""
import os
import re
import subprocess

from _fs import fail

MIN_GIT_VERSION = (2, 38, 0)


def _git_cmd(cwd, args):
    return ['git', '--no-replace-objects', '-c', 'core.fsmonitor=false', '-c', 'status.showUntrackedFiles=all', '-C', cwd, *args]


def run_git(cwd, *args, check=True, env=None):
    proc = subprocess.run(
        _git_cmd(cwd, args),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        env=env,
    )
    if check and proc.returncode != 0:
        fail(f"git {' '.join(args)} failed in {cwd}: {(proc.stderr or proc.stdout).strip()}")
    return proc


def run_git_bytes(cwd, *args, check=True):
    proc = subprocess.run(_git_cmd(cwd, args), capture_output=True)
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode('utf-8', errors='replace').strip()
        fail(f"git {' '.join(args)} failed in {cwd}: {err}")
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
    out = run_git(repo_path, 'worktree', 'list', '--porcelain').stdout
    entries = []
    cur = {}
    for line in out.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(' ')
        if k == 'worktree':
            cur['path'] = v.strip()
        elif k == 'HEAD':
            cur['head'] = v.strip()
        elif k == 'branch':
            cur['branch'] = v.strip()
        elif k in ('bare', 'detached', 'locked', 'prunable'):
            cur[k] = True
    if cur:
        entries.append(cur)
    return entries


def resolve_repo_context(repo_path, explicit_primary=None):
    """Resolve primary checkout root using --absolute-git-dir == --git-common-dir."""
    start = os.path.realpath(repo_path)
    if not os.path.isdir(start):
        fail(f'repository path not found: {repo_path}')
    is_bare = run_git(start, 'rev-parse', '--is-bare-repository').stdout.strip().lower() == 'true'
    if is_bare and not explicit_primary:
        fail('bare repository detected; pass --primary <primary-checkout-path>')

    if explicit_primary:
        cand = os.path.realpath(explicit_primary)
        if not os.path.isdir(cand):
            fail(f'--primary path not found: {explicit_primary}')
        top = os.path.realpath(run_git(cand, 'rev-parse', '--show-toplevel').stdout.strip())
        abs_git = os.path.realpath(run_git(top, 'rev-parse', '--absolute-git-dir').stdout.strip())
        common = os.path.realpath(run_git(top, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip())
        return {'primary': top, 'git_dir': abs_git, 'common_dir': common}

    top = os.path.realpath(run_git(start, 'rev-parse', '--show-toplevel').stdout.strip())
    abs_git = os.path.realpath(run_git(top, 'rev-parse', '--absolute-git-dir').stdout.strip())
    common = os.path.realpath(run_git(top, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.strip())
    if abs_git == common:
        return {'primary': top, 'git_dir': abs_git, 'common_dir': common}

    for entry in list_worktrees(top):
        if entry.get('bare'):
            continue
        ep = os.path.realpath(entry['path'])
        p_git = run_git(ep, 'rev-parse', '--absolute-git-dir', check=False)
        if p_git.returncode == 0 and os.path.realpath(p_git.stdout.strip()) == common:
            return {'primary': ep, 'git_dir': common, 'common_dir': common}
    fail('unable to locate primary checkout (bare-worktree layout?); pass --primary <path>')


def find_checked_out_worktree_for_branch(primary, branch_name):
    target_ref = f'refs/heads/{branch_name}'
    for e in list_worktrees(primary):
        if e.get('bare'):
            continue
        br = e.get('branch') or ''
        if br == target_ref or (os.name == 'nt' and br.lower() == target_ref.lower()):
            return os.path.realpath(e['path'])
    return None


def require_exact_branch_ref(primary, branch_name):
    """Verify exact-case branch ref via for-each-ref (blocks Windows case-variant bypass)."""
    want = f'refs/heads/{branch_name}'
    raw = run_git(primary, 'for-each-ref', '--format=%(refname)', 'refs/heads').stdout.splitlines()
    refs = [r.strip() for r in raw if r.strip()]
    if want in refs:
        return want
    ci = [r for r in refs if r.lower() == want.lower()]
    if ci:
        fail(f"refused: branch {branch_name!r} differs in case from canonical ref {ci[0]!r}; use exact canonical spelling")
    fail(f"branch ref {want!r} does not exist")


def git_diff_names_no_renames(primary, base_sha, cand_sha):
    """Return exact changed/deleted/added paths between commits using --no-renames -z."""
    raw = run_git_bytes(primary, 'diff', '--no-renames', '--ignore-submodules=none', '-z', '--name-only', f'{base_sha}..{cand_sha}').stdout
    return [p.decode('utf-8', errors='replace') for p in raw.split(b'\x00') if p]


def git_diff_status_no_renames(primary, base_sha, cand_sha):
    """Yield (status, path) pairs, with renames treated as deletions and additions."""
    diff = run_git_bytes(primary, 'diff', '--no-renames', '--ignore-submodules=none', '--name-status', '-z',
                         base_sha, cand_sha, '--', check=False)
    if diff.returncode:
        raise OSError('git diff --name-status failed')
    fields = diff.stdout.decode('utf-8', errors='surrogateescape').split('\0')
    yield from zip(fields[::2], fields[1::2])


def git_diff_changed_lines(primary, base_sha, cand_sha, path):
    """Yield (sign, line) for a file that is still present in the candidate."""
    diff = run_git_bytes(primary, 'diff', '--no-renames', '--ignore-submodules=none', '--no-ext-diff', '--no-textconv',
                         '--no-color', '--unified=0', '--diff-filter=AMT', base_sha, cand_sha, '--',
                         f':(top,literal){path}', check=False)
    if diff.returncode:
        raise OSError('git diff --patch failed')
    in_hunk = False
    for line in diff.stdout.split(b'\n'):
        if line.startswith(b'@@ '):
            in_hunk = True
        elif line.startswith(b'diff --git '):
            in_hunk = False
        elif in_hunk and line[:1] in (b'+', b'-'):
            yield line[:1].decode('ascii'), line[1:].decode('utf-8', errors='replace')


def git_untracked_files(worktree):
    raw = run_git_bytes(worktree, 'ls-files', '--others', '--exclude-standard', '-z').stdout
    return [p.decode('utf-8', errors='replace') for p in raw.split(b'\x00') if p]


def glob_match(path, pattern):
    norm_p = path.replace('\\', '/').lstrip('/')
    norm_g = pattern.replace('\\', '/').lstrip('/')
    tokens = []
    i = 0
    while i < len(norm_g):
        if norm_g[i:i + 3] == '**/':
            tokens.append('(?:.*/)?')
            i += 3
        elif norm_g[i:i + 2] == '**':
            tokens.append('.*')
            i += 2
        elif norm_g[i] == '*':
            tokens.append('[^/]*')
            i += 1
        elif norm_g[i] == '?':
            tokens.append('[^/]')
            i += 1
        else:
            tokens.append(re.escape(norm_g[i]))
            i += 1
    return bool(re.match('^' + ''.join(tokens) + '$', norm_p, re.I if os.name == 'nt' else 0))
