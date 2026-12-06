#!/usr/bin/env python3
"""Managed subprocess runner with Windows pre-resume Job Object assignment & secret stripping."""
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys

from _fs import fail

SECRET_ENV_RE = re.compile(
    r'(?:(?:^|_)TOKENS?(?:$|_)|TOKENS?$|SECRET|API_?KEY|PASSWORD|PASSWD|CREDENTIAL|'
    r'PRIVATE_?KEY|COOKIE|(?:^|_)AUTH(?:$|_|TOKEN|KEY)|AUTHORIZ|AUTHTOKEN|AUTHKEY|'
    r'BEARER|SESSION_?ID|_PWD$)',
    re.I,
)


def sanitize_gate_env(base_env, extra_env=None):
    """Strip common secret environment variables while preserving OS/toolchain and REFINERY_* vars."""
    out = {k: v for k, v in base_env.items() if not SECRET_ENV_RE.search(k)}
    if os.name == 'nt':
        out['NoDefaultCurrentDirectoryInExePath'] = '1'
    if extra_env:
        out.update(extra_env)
    return out


def build_script_argv(script_path, extra_args=(), env=None):
    ext = os.path.splitext(script_path)[1].lower()
    if ext == '.py':
        return [sys.executable, '-B', script_path, *extra_args]
    if ext == '.ps1':
        if os.name == 'nt':
            pwsh = _which_win_path_only('pwsh', env=env) or _which_win_path_only('powershell', env=env)
            if not pwsh:
                fail('PowerShell (pwsh/powershell) not found on PATH')
        else:
            pwsh = shutil.which('pwsh') or shutil.which('powershell') or 'pwsh'
        return [pwsh, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', script_path, *extra_args]
    if ext == '.sh':
        if os.name == 'nt':
            sh_exe = _which_win_path_only('sh', env=env)
            if not sh_exe:
                fail('sh interpreter not found on PATH')
        else:
            sh_exe = shutil.which('sh') or '/bin/sh'
        return [sh_exe, script_path, *extra_args]
    return [script_path, *extra_args]


def _which_win_path_only(exe, env=None):
    """Search explicit Windows PATH entries only (never caller CWD, even on Python 3.10/3.11)."""
    src = env if env is not None else os.environ
    path_val = next((v for k, v in src.items() if k.upper() == 'PATH' and v), '')
    pathext_raw = next((v for k, v in src.items() if k.upper() == 'PATHEXT' and v), '.COM;.EXE;.BAT;.CMD')
    exts = [e for e in pathext_raw.split(os.pathsep) if e]
    ext_set = {e.lower() for e in exts}
    _, ext = os.path.splitext(exe)
    candidates = [exe] if (ext and ext.lower() in ext_set) else [exe + e for e in exts]
    for entry in path_val.split(os.pathsep):
        d = entry.strip().strip('"')
        if not d or d == '.' or not os.path.isabs(d):
            continue
        for name in candidates:
            fp = os.path.join(d, name)
            if os.path.isfile(fp):
                return os.path.abspath(fp)
    return None


def _resolve_win_executable(argv, env=None):
    """Resolve bare command names (including .cmd/.bat shims like npm.cmd) on Windows without CWD hijack."""
    if os.name == 'nt' and argv:
        exe = argv[0]
        if not os.path.isabs(exe) and os.sep not in exe and '/' not in exe:
            resolved = _which_win_path_only(exe, env=env)
            if resolved:
                return [resolved, *argv[1:]]
    return list(argv)


def _win_batch_cmdline(argv):
    """Quote arguments for Windows .cmd/.bat shims so cmd.exe never splits metachars or expands %VAR%."""
    parts = []
    for a in argv:
        if any(c in a for c in '\r\n\x00"%!'):
            fail(f'unsupported character in Windows batch shim argument: {a!r}')
        if not a or any(c in a for c in ' \t&|<>^();,='):
            parts.append(f'"{a}"')
        else:
            parts.append(a)
    return ' '.join(parts)


def _split_command(raw):
    argv = shlex.split(raw, posix=(os.name != 'nt'))
    if os.name == 'nt':
        argv = [a[1:-1] if len(a) >= 2 and a[0] == a[-1] and a[0] in ('"', "'") else a for a in argv]
    return argv


def shell_operator_error(key, command):
    if isinstance(command, str):
        try:
            argv = _split_command(command.strip())
        except ValueError:
            return None
        if {'&&', '||', '|', ';', '&', '>', '>>', '<'}.intersection(argv):
            return (f'checks.{key} contains a shell operator. Commands run without a shell. '
                    'Use checks.gate_script for a several-step gate (a .py wrapper also runs on Windows).')
    return None


def build_command_argv(cmd, env=None):
    if isinstance(cmd, list):
        argv = [str(x) for x in cmd if str(x)]
    else:
        raw = str(cmd or '').strip()
        if not raw:
            fail('empty gate command')
        argv = _split_command(raw)
    if not argv:
        fail('empty gate command')
    if argv[0] in ('python', 'python3'):
        argv[0] = sys.executable
    return _resolve_win_executable(argv, env=env)


def _create_win_job():
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint]
    k32.SetInformationJobObject.restype = ctypes.c_bool
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError('CreateJobObjectW failed')
    size = 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112
    buf = ctypes.create_string_buffer(size)
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION.BasicLimitInformation.LimitFlags @ offset 16
    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000)
    ctypes.memmove(ctypes.addressof(buf) + 16, ctypes.byref(ctypes.c_uint32(0x2000)), 4)
    if not k32.SetInformationJobObject(job, 9, buf, size):
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle(job)
        raise OSError('SetInformationJobObject failed')
    return job


def _assign_and_resume_win(job, proc_handle):
    import ctypes
    k32 = ctypes.windll.kernel32
    nt = ctypes.windll.ntdll
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_bool
    nt.NtResumeProcess.argtypes = [ctypes.c_void_p]
    nt.NtResumeProcess.restype = ctypes.c_long
    if not k32.AssignProcessToJobObject(job, proc_handle):
        raise OSError('AssignProcessToJobObject failed before process start')
    status = nt.NtResumeProcess(proc_handle)
    if status != 0:
        raise OSError(f'NtResumeProcess failed (NTSTATUS={status:#x})')


def _terminate_win_job(job):
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    try:
        k32.TerminateJobObject(job, 1)
    finally:
        k32.CloseHandle(job)


def run_managed_process(argv, cwd, timeout=None, capture=True, env=None):
    """Run command with guaranteed full process-tree cleanup (including grandchildren) on timeout."""
    argv = _resolve_win_executable(argv, env=env)
    stdout_opt = subprocess.PIPE if capture else None
    stderr_opt = subprocess.PIPE if capture else None

    if os.name == 'nt':
        if argv and not os.path.isabs(argv[0]) and os.sep not in argv[0] and '/' not in argv[0]:
            raise FileNotFoundError(f'executable {argv[0]!r} not found on PATH')
        CREATE_SUSPENDED = 0x4
        popen_args = _win_batch_cmdline(argv) if argv and argv[0].lower().endswith(('.cmd', '.bat')) else argv
        job = _create_win_job()
        proc = None
        try:
            proc = subprocess.Popen(
                popen_args,
                cwd=cwd,
                env=env,
                stdout=stdout_opt,
                stderr=stderr_opt,
                text=True,
                encoding='utf-8',
                errors='replace',
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED,
            )
            _assign_and_resume_win(job, int(proc._handle))
            try:
                out, err = proc.communicate(timeout=timeout)
                return proc.returncode, out or '', err or '', False
            except subprocess.TimeoutExpired:
                _terminate_win_job(job)
                job = None
                try:
                    out, err = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = proc.communicate()
                return 124, out or '', err or '', True
        except BaseException:
            if job is not None:
                _terminate_win_job(job)
                job = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            raise
        finally:
            if job is not None:
                import ctypes
                k32 = ctypes.windll.kernel32
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                k32.CloseHandle(job)

    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=stdout_opt,
        stderr=stderr_opt,
        text=True,
        encoding='utf-8',
        errors='replace',
        start_new_session=True,
    )
    pgid = proc.pid
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out or '', err or '', False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
        return 124, out or '', err or '', True
    finally:
        # Reap any lingering background descendants in the session process group on POSIX.
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
