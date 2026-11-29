#!/usr/bin/env python3
"""Filesystem primitives for Refinery: locks, atomic JSON, and junction-safe cleanup."""
import contextlib
import datetime
import hashlib
import json
import os
import stat
import sys
import time

WIN_REPARSE_ATTR = 0x400
if os.name == 'nt':
    os.environ['NoDefaultCurrentDirectoryInExePath'] = '1'


def fail(msg):
    sys.stderr.write(f'refinery: {msg}\n')
    sys.exit(2)


def warn(msg):
    sys.stderr.write(f'warning: {msg}\n')


def now():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


def file_stat_sig(path):
    st = os.stat(path)
    return (st.st_mtime_ns, st.st_size)


@contextlib.contextmanager
def file_lock(lock_path, timeout=30.0):
    """Cross-platform byte-0 exclusive file lock with bounded retry."""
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


def write_json(path, data, backup=False, expect=None):
    """Atomically write JSON with fsync; optionally back up prior bytes and guard concurrent edits."""
    if expect is not None and os.path.exists(path) and file_stat_sig(path) != expect:
        fail(f'{os.path.basename(path)} changed on disk while editing; rerun')
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if backup and os.path.exists(path):
        with open(path, 'rb') as src:
            old_bytes = src.read()
        bak = path + '.bak'
        bak_tmp = f'{bak}.{os.getpid()}.tmp'
        with open(bak_tmp, 'wb') as dst:
            dst.write(old_bytes)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(bak_tmp, bak)
    tmp = f'{path}.{os.getpid()}.tmp'
    raw = (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    with open(tmp, 'wb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def is_reparse_or_link(path):
    """True for POSIX symlinks and Windows NTFS junctions / mount points / symlinks."""
    if os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if os.name == 'nt':
        return bool(getattr(st, 'st_file_attributes', 0) & WIN_REPARSE_ATTR)
    return stat.S_ISLNK(st.st_mode)


def assert_no_reparse_walk(root, rel_parts, label='path'):
    """Walk every segment under `root` and fail if any segment is a symlink or NTFS junction."""
    cur = os.path.realpath(root)
    for seg in rel_parts:
        cur = os.path.join(cur, seg)
        if is_reparse_or_link(cur):
            fail(f"{label} traverses symlink or junction at {os.path.relpath(cur, root)!r}")
    return cur


def _unlink_reparse_only(path):
    """Remove a symlink or Windows junction reparse point WITHOUT recursing into its target."""
    if os.name == 'nt':
        st = os.lstat(path)
        if not (getattr(st, 'st_file_attributes', 0) & WIN_REPARSE_ATTR):
            raise RuntimeError(f'refusing non-reparse unlink on {path}')
        if stat.S_ISDIR(st.st_mode):
            os.rmdir(path)
        else:
            os.unlink(path)
    else:
        os.unlink(path)


def _strip_reparse_points(root_dir):
    if not os.path.exists(root_dir) and not is_reparse_or_link(root_dir):
        return
    if is_reparse_or_link(root_dir):
        _unlink_reparse_only(root_dir)
        return
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            p = entry.path
            if is_reparse_or_link(p):
                _unlink_reparse_only(p)
            elif entry.is_dir(follow_symlinks=False):
                stack.append(p)


def _has_any_reparse(root_dir):
    if is_reparse_or_link(root_dir):
        return True
    stack = [root_dir]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except OSError:
            continue
        for entry in entries:
            if is_reparse_or_link(entry.path):
                return True
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
    return False


def _remove_plain_tree(root_dir):
    """Delete a verified reparse-free tree bottom-up (never calls git worktree remove or shutil.rmtree)."""
    if is_reparse_or_link(root_dir):
        raise RuntimeError(f'refusing tree delete on reparse root: {root_dir}')
    for dirpath, dirnames, filenames in os.walk(root_dir, topdown=False, followlinks=False):
        if is_reparse_or_link(dirpath):
            raise RuntimeError(f'refusing delete inside reparse dir: {dirpath}')
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            if is_reparse_or_link(fp):
                _unlink_reparse_only(fp)
            else:
                try:
                    os.chmod(fp, stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
                os.unlink(fp)
        for dn in dirnames:
            dp = os.path.join(dirpath, dn)
            if is_reparse_or_link(dp):
                _unlink_reparse_only(dp)
            else:
                try:
                    os.chmod(dp, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                except OSError:
                    pass
                os.rmdir(dp)
    os.rmdir(root_dir)


def safe_cleanup_temp_worktree(tmp_parent, tmp_wt, git_prune_fn, expected_stat=None):
    """Safely remove an isolated gate worktree without following Windows NTFS junctions."""
    abs_parent = os.path.realpath(tmp_parent)
    abs_wt = os.path.abspath(tmp_wt)
    if os.path.dirname(abs_wt).lower() != abs_parent.lower():
        raise RuntimeError(f'refusing temp cleanup outside gate root: {abs_wt}')
    if os.path.lexists(abs_wt):
        if is_reparse_or_link(abs_wt):
            _unlink_reparse_only(abs_wt)
            git_prune_fn()
            return
        st = os.lstat(abs_wt)
        if expected_stat is not None and (st.st_dev, st.st_ino) != expected_stat:
            raise RuntimeError(f'refusing temp cleanup: directory identity changed at {abs_wt}')
        _strip_reparse_points(abs_wt)
        if _has_any_reparse(abs_wt):
            raise RuntimeError(f'refusing tree removal: residual reparse point detected under {abs_wt}')
        _remove_plain_tree(abs_wt)
    git_prune_fn()
