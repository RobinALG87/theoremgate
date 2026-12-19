"""Run one fixed-argv child and contain every descendant it starts.

The runner must not leave processes behind when a check times out or when the
direct child exits while its descendants keep running.

* **Windows:** the child is created suspended, assigned to a new Job Object with
  ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` and only then resumed, so no descendant can
  start outside the job. When the check ends the job is terminated and the runner
  waits, with a bound, until the job reports no active process; otherwise the check
  fails closed. If the runner itself dies, closing the job handle kills the tree.
* **POSIX:** the child starts in a new session and process group. When the check
  ends the whole group receives ``SIGKILL``. The direct child is kept unreaped (a
  zombie) until the group was signalled, so its process-group id cannot be reused by
  an unrelated process in between (where ``os.waitid`` exists, e.g. Linux).

Limits: this is not a sandbox. On POSIX a descendant that calls ``setsid()`` or
``setpgid()`` leaves the process group and is not contained, and descendants are not
killed if the runner itself is killed with ``SIGKILL``. Use a CI container, cgroup or
dedicated machine as the isolation boundary for untrusted repository code.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_TREE_EXIT_WAIT_SECONDS = 5.0


class ContainmentError(Exception):
    """The child could not be placed under process-tree containment."""


@dataclass(frozen=True)
class TreeResult:
    returncode: int | None
    timed_out: bool


def run_contained(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float) -> TreeResult:
    """Run ``argv`` without a shell, discard its output and contain its process tree.

    Raises ``OSError`` when the executable cannot be started and ``ContainmentError``
    when the tree cannot be contained or could not be confirmed terminated.
    """
    if sys.platform == "win32":
        return _run_windows(argv, cwd, env, timeout)
    else:
        return _run_posix(argv, cwd, env, timeout)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _CREATE_SUSPENDED = 0x00000004
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
    _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SET_QUOTA = 0x0100
    _THREAD_SUSPEND_RESUME = 0x0002
    _TH32CS_SNAPTHREAD = 0x00000004
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class _BasicLimit(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            (name, ctypes.c_uint64)
            for name in (
                "ReadOperationCount",
                "WriteOperationCount",
                "OtherOperationCount",
                "ReadTransferCount",
                "WriteTransferCount",
                "OtherTransferCount",
            )
        ]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimit),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_int64),
            ("TotalKernelTime", ctypes.c_int64),
            ("ThisPeriodTotalUserTime", ctypes.c_int64),
            ("ThisPeriodTotalKernelTime", ctypes.c_int64),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    _kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    _kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenThread.restype = wintypes.HANDLE
    _kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.ResumeThread.restype = wintypes.DWORD
    _kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.Thread32First.restype = wintypes.BOOL
    _kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.Thread32Next.restype = wintypes.BOOL
    _kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    def _create_job() -> int:
        job = _kernel32.CreateJobObjectW(None, None)
        if not job:
            raise ContainmentError("CreateJobObjectW failed")
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _kernel32.SetInformationJobObject(
            job,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            _kernel32.CloseHandle(job)
            raise ContainmentError("SetInformationJobObject failed")
        return int(job)

    def _assign(job: int, pid: int) -> None:
        process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            raise ContainmentError("OpenProcess failed")
        try:
            if not _kernel32.AssignProcessToJobObject(job, process):
                raise ContainmentError("AssignProcessToJobObject failed")
        finally:
            _kernel32.CloseHandle(process)

    def _resume(pid: int) -> None:
        snapshot = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
        if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
            raise ContainmentError("CreateToolhelp32Snapshot failed")
        resumed = 0
        try:
            entry = _ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            more = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
            while more:
                if entry.th32OwnerProcessID == pid:
                    thread = _kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                    if not thread:
                        raise ContainmentError("OpenThread failed")
                    try:
                        if _kernel32.ResumeThread(thread) == 0xFFFFFFFF:
                            raise ContainmentError("ResumeThread failed")
                        resumed += 1
                    finally:
                        _kernel32.CloseHandle(thread)
                more = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        if not resumed:
            raise ContainmentError("no thread to resume")

    def _active_processes(job: int) -> int:
        info = _Accounting()
        if not _kernel32.QueryInformationJobObject(
            job,
            _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
            None,
        ):
            raise ContainmentError("QueryInformationJobObject failed")
        return int(info.ActiveProcesses)

    def _terminate_job(job: int) -> None:
        if not _kernel32.TerminateJobObject(job, 1):
            raise ContainmentError("TerminateJobObject failed")
        deadline = time.monotonic() + _TREE_EXIT_WAIT_SECONDS
        while _active_processes(job):
            if time.monotonic() >= deadline:
                raise ContainmentError("process tree did not terminate")
            time.sleep(0.02)

    def _run_windows(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> TreeResult:
        job = _create_job()
        try:
            process = subprocess.Popen(  # fixed argv from a reviewed profile, no shell
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=_CREATE_SUSPENDED,
            )
            try:
                _assign(job, process.pid)
                _resume(process.pid)
            except BaseException:
                process.kill()
                try:
                    process.wait(timeout=_TREE_EXIT_WAIT_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
                raise
            returncode: int | None = None
            timed_out = False
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                try:
                    _terminate_job(job)
                finally:
                    try:
                        process.wait(timeout=_TREE_EXIT_WAIT_SECONDS)
                    except subprocess.TimeoutExpired:
                        pass
            return TreeResult(returncode, timed_out)
        finally:
            _kernel32.CloseHandle(job)

else:
    import signal

    def _killpg(pgid: int) -> None:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            raise ContainmentError("killpg permission denied") from exc

    def _live_group_member_in_proc(pgid: int) -> bool | None:
        """Classify ``pgid`` from ``/proc``: True (a live member is visible), False
        (proven drained), or None (unknown).

        In Linux containers without an init reaper, killed grandchildren can linger
        as zombies (state ``Z``/``X``) in ``pgid``; ``os.killpg(pgid, 0)`` still
        succeeds on them, so ``/proc`` distinguishes dead zombies from live processes.
        False is returned only when every entry was read and at least one zombie of
        ``pgid`` explains why the group still answers ``killpg``. Unreadable entries,
        ``hidepid`` mounts and foreign PID namespaces yield None, which callers treat
        as "still alive" (fail closed).
        """
        proc = Path("/proc")
        if not proc.is_dir():
            return None
        try:
            entries = list(proc.iterdir())
        except OSError:
            return None
        complete = True
        zombie_seen = False
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text(encoding="ascii", errors="ignore")
            except (FileNotFoundError, ProcessLookupError):
                continue  # exited between listing and reading
            except OSError:
                complete = False
                continue
            close = stat.rfind(")")
            if close == -1:
                complete = False
                continue
            fields = stat[close + 2 :].split()
            if len(fields) < 3:
                complete = False
                continue
            state = fields[0]
            try:
                pgrp = int(fields[2])
            except ValueError:
                complete = False
                continue
            if pgrp != pgid:
                continue
            if state not in {"Z", "X", "x"}:
                return True
            zombie_seen = True
        if complete and zombie_seen:
            return False
        return None

    def _wait_group_exit(pgid: int) -> None:
        deadline = time.monotonic() + _TREE_EXIT_WAIT_SECONDS
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            except PermissionError as exc:
                raise ContainmentError("process group containment check denied") from exc
            if _live_group_member_in_proc(pgid) is False:
                return
            # A member forked before the first SIGKILL, or one we cannot see, may still
            # be alive: signal the group again on every pass until the deadline.
            _killpg(pgid)
            if time.monotonic() >= deadline:
                raise ContainmentError("process tree did not terminate")
            time.sleep(0.02)

    _waitid = getattr(os, "waitid", None)

    def _wait_unreaped(process: subprocess.Popen[bytes], timeout: float) -> bool:
        """Wait for the child to exit, without reaping it where the OS allows that.

        Returns False on timeout. Where ``os.waitid`` is unavailable the child
        is reaped on exit; the group is still signalled afterwards, which reaches any
        remaining member but leaves a theoretical group-id reuse window once the
        group is empty.
        """
        deadline = time.monotonic() + timeout
        while True:
            if _waitid is not None:
                exited = (
                    _waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None
                )
            else:
                exited = process.poll() is not None
            if exited:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)

    def _run_posix(argv: list[str], cwd: Path, env: dict[str, str], timeout: float) -> TreeResult:
        process = subprocess.Popen(  # fixed argv from a reviewed profile, no shell
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
            start_new_session=True,
        )
        timed_out = False
        try:
            timed_out = not _wait_unreaped(process, timeout)
        finally:
            # The direct child is the group leader and still unreaped here, so the
            # group id still belongs to this tree when it is signalled.
            _killpg(process.pid)
            try:
                returncode = process.wait(timeout=_TREE_EXIT_WAIT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                raise ContainmentError("process did not terminate") from exc
            _wait_group_exit(process.pid)
        return TreeResult(None if timed_out else returncode, timed_out)
