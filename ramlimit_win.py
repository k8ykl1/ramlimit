"""Windows backend for ramlimit, built on Job Objects.

A Job Object is the Windows equivalent of a cgroup: processes assigned to it
(including their children) share a `JOB_OBJECT_LIMIT_JOB_MEMORY` cap. When a
process in the job tries to commit memory past the cap, the allocation fails,
much like hitting `memory.max` on Linux.

Only the hard limit has a direct Windows equivalent. `memory.high`, swap
limits and privilege dropping are Linux/cgroup concepts and are ignored here.

This module is imported only on Windows. It is not tested on Windows in this
repository.
"""

from __future__ import annotations

import subprocess
import ctypes
from ctypes import wintypes

if not hasattr(ctypes, "WinDLL"):
    raise RuntimeError("ramlimit_win is only usable on Windows")

# -- Win32 constants -------------------------------------------------------------
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
THREAD_SUSPEND_RESUME = 0x0002
TH32CS_SNAPTHREAD = 0x00000004

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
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


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    ]


kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.QueryInformationJobObject.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
)
kernel32.QueryInformationJobObject.restype = wintypes.BOOL
kernel32.SetInformationJobObject.argtypes = (
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
)
kernel32.SetInformationJobObject.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
kernel32.TerminateJobObject.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
kernel32.CloseHandle.restype = wintypes.BOOL
kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))
kernel32.Thread32First.restype = wintypes.BOOL
kernel32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(THREADENTRY32))
kernel32.Thread32Next.restype = wintypes.BOOL
kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
kernel32.OpenThread.restype = wintypes.HANDLE
kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
kernel32.ResumeThread.restype = wintypes.DWORD


def _last_error() -> str:
    return ctypes.FormatError(ctypes.get_last_error())


def _query(job: wintypes.HANDLE) -> JOBOBJECT_EXTENDED_LIMIT_INFORMATION:
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    needed = wintypes.DWORD()
    if not kernel32.QueryInformationJobObject(
        job, JobObjectExtendedLimitInformation, ctypes.byref(info),
        ctypes.sizeof(info), ctypes.byref(needed),
    ):
        raise RuntimeError(f"QueryInformationJobObject failed: {_last_error()}")
    return info


def _resume_process(pid: int) -> None:
    """Resume the main thread of a process created with CREATE_SUSPENDED."""
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise RuntimeError(f"CreateToolhelp32Snapshot failed: {_last_error()}")
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel32.Thread32First(snapshot, ctypes.byref(entry)):
            raise RuntimeError(f"Thread32First failed: {_last_error()}")
        while True:
            if entry.th32OwnerProcessID == pid:
                thread = kernel32.OpenThread(
                    THREAD_SUSPEND_RESUME, False, entry.th32ThreadID
                )
                if not thread:
                    raise RuntimeError(f"OpenThread failed: {_last_error()}")
                try:
                    if kernel32.ResumeThread(thread) == 0xFFFFFFFF:
                        raise RuntimeError(f"ResumeThread failed: {_last_error()}")
                finally:
                    kernel32.CloseHandle(thread)
                return
            if not kernel32.Thread32Next(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    raise RuntimeError("could not find the main thread of the launched process")


class WindowsSession:
    """One Job Object plus the process launched into it."""

    backend_name = "Windows Job Object"
    usage_label = "Peak"

    def __init__(self, command, memory, *, high=None, swap=None,
                 oom_group=False, user=None, name=None, root=None):
        self.command = command
        self.memory = memory
        self.high = high
        self.warned = False
        self.swap = swap
        self.oom_group = oom_group
        self.user = user
        self.job = None
        self.proc: subprocess.Popen | None = None

    def start(self) -> subprocess.Popen:
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise RuntimeError(f"CreateJobObjectW failed: {_last_error()}")
        self.job = job

        info = _query(job)  # start from the system defaults
        info.BasicLimitInformation.LimitFlags |= (
            JOB_OBJECT_LIMIT_JOB_MEMORY
            | JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        info.JobMemoryLimit = self.memory
        if not kernel32.SetInformationJobObject(
            job, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise RuntimeError(f"SetInformationJobObject failed: {_last_error()}")

        # Start suspended so the process cannot allocate before the limit is set.
        proc = subprocess.Popen(self.command, creationflags=subprocess.CREATE_SUSPENDED)
        self.proc = proc

        handle = kernel32.OpenProcess(
            PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, proc.pid
        )
        if not handle:
            raise RuntimeError(f"OpenProcess failed: {_last_error()}")
        try:
            if not kernel32.AssignProcessToJobObject(job, handle):
                raise RuntimeError(
                    f"AssignProcessToJobObject failed: {_last_error()}\n"
                    "The process may already belong to another job."
                )
        finally:
            kernel32.CloseHandle(handle)

        _resume_process(proc.pid)
        return proc

    def attach(self, pid: int) -> list[int]:
        raise RuntimeError("attaching to an existing process is not supported on Windows")

    def poll(self) -> int | None:
        return self.proc.poll() if self.proc else None

    def usage(self) -> int | None:
        if not self.job:
            return None
        return _query(self.job).PeakJobMemoryUsed

    def sample(self) -> dict:
        # Job Objects only expose peak committed memory.
        peak = self.usage() or 0
        return {"current": peak, "working": peak, "peak": peak, "swap": 0, "stat": {}}

    def check_warning(self) -> bool:
        """Peak crossed the soft threshold; warn once (Job Object poll fallback)."""
        if self.high and not self.warned and (self.usage() or 0) >= self.high:
            self.warned = True
            return True
        return False

    def events(self) -> dict[str, int]:
        # Windows has no equivalent of cgroup memory.events.
        return {}

    def describe(self) -> list[str]:
        return [
            f"job limit : {self.memory} bytes (job-wide committed memory)",
            "note      : soft limit, swap and run-as are Linux-only and ignored",
        ]

    def stop(self) -> None:
        if self.job and self.proc and self.proc.poll() is None:
            kernel32.TerminateJobObject(self.job, 1)
        elif self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def close(self) -> None:
        self.stop()
        if self.job:
            # KILL_ON_JOB_CLOSE makes this also kill anything still in the job.
            kernel32.CloseHandle(self.job)
            self.job = None
