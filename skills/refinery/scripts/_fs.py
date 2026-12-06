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


def sync_directory(path):
    """Best-effort persistence of directory entries on POSIX."""
    if os.name != 'posix':
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def write_bytes(path, raw):
    directory = os.path.dirname(os.path.abspath(path))
    parents = []
    if os.name == 'posix':
        missing = directory
        while not os.path.isdir(missing):
            missing = os.path.dirname(missing)
            parents.append(missing)
    os.makedirs(directory, exist_ok=True)
    # Failed writes or replacements can leave the sibling .tmp file and preserve the old destination.
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'wb') as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    sync_directory(directory)
    for parent in parents:
        sync_directory(parent)


def write_json(path, data):
    """Atomically write JSON with the same durability as write_bytes."""
    raw = (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
    write_bytes(path, raw)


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


def _unlink_file_no_follow(path):
    try:
        os.unlink(path)
    except PermissionError:
        if is_reparse_or_link(path) or os.lstat(path).st_nlink != 1:
            raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(path)


def _remove_tree_no_follow(root_dir):
    """Remove a directory tree in one walk without descending into any link or reparse point."""
    if is_reparse_or_link(root_dir):
        raise RuntimeError(f'refusing tree delete on reparse root: {root_dir}')
    stack = [(root_dir, False)]
    while stack:
        cur, visited = stack.pop()
        if is_reparse_or_link(cur):
            _unlink_reparse_only(cur)
            continue
        if visited:
            try:
                os.chmod(cur, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
            os.rmdir(cur)
            continue
        try:
            os.chmod(cur, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        stack.append((cur, True))
        with os.scandir(cur) as it:
            entries = list(it)
        for entry in entries:
            p = entry.path
            if is_reparse_or_link(p):
                _unlink_reparse_only(p)
            elif entry.is_dir(follow_symlinks=False):
                stack.append((p, False))
            else:
                _unlink_file_no_follow(p)


def safe_cleanup_temp_worktree(tmp_parent, tmp_wt, git_prune_fn=None, expected_stat=None):
    """Safely remove an isolated gate worktree without following Windows NTFS junctions."""
    abs_parent = os.path.realpath(tmp_parent)
    abs_wt = os.path.abspath(tmp_wt)
    if os.path.dirname(abs_wt).lower() != abs_parent.lower():
        raise RuntimeError(f'refusing temp cleanup outside gate root: {abs_wt}')
    if os.path.lexists(abs_wt):
        if is_reparse_or_link(abs_wt):
            _unlink_reparse_only(abs_wt)
        else:
            st = os.lstat(abs_wt)
            if expected_stat is not None and (st.st_dev, st.st_ino) != expected_stat:
                raise RuntimeError(f'refusing temp cleanup: directory identity changed at {abs_wt}')
            if expected_stat is None and not stat.S_ISDIR(st.st_mode):
                _unlink_file_no_follow(abs_wt)
            else:
                _remove_tree_no_follow(abs_wt)
    if git_prune_fn is not None:
        git_prune_fn()
