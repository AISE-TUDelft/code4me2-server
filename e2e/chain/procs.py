"""Process-tree inspection and cleanup without third-party packages.

POSIX uses ``ps -A -o pid=,ppid=,stat=,comm=`` (the same columns on macOS and
Linux). Windows uses ``CreateToolhelp32Snapshot`` through ctypes, and
:class:`Watch` keeps an open process handle so a pid cannot be reused while it
is being watched.
"""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional

IS_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    name: str
    state: str = ""

    @property
    def zombie(self) -> bool:
        return self.state.startswith("Z")


def parse_ps(output: str) -> Dict[int, Proc]:
    table: Dict[int, Proc] = {}
    for line in output.splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        table[pid] = Proc(pid, ppid, os.path.basename(parts[3].strip()), parts[2])
    return table


def _snapshot_posix() -> Dict[int, Proc]:
    output = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,stat=,comm="],
        check=True, capture_output=True, text=True, timeout=30,
    ).stdout
    return parse_ps(output)


if IS_WINDOWS:  # pragma: no cover - exercised on the Windows runners
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _TH32CS_SNAPPROCESS = 0x00000002
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _SYNCHRONIZE = 0x00100000
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _WAIT_TIMEOUT = 0x00000102

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _TH32CS_SNAPMODULE = 0x00000008
    _TH32CS_SNAPMODULE32 = 0x00000010
    _ERROR_BAD_LENGTH = 24

    class _MODULEENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("th32ModuleID", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("GlblcntUsage", wintypes.DWORD),
            ("ProccntUsage", wintypes.DWORD),
            ("modBaseAddr", ctypes.c_void_p),
            ("modBaseSize", wintypes.DWORD),
            ("hModule", wintypes.HMODULE),
            ("szModule", wintypes.WCHAR * 256),
            ("szExePath", wintypes.WCHAR * 260),
        ]

    _kernel32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
    _kernel32.Module32FirstW.restype = wintypes.BOOL
    _kernel32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MODULEENTRY32W)]
    _kernel32.Module32NextW.restype = wintypes.BOOL

    def _modules_windows(pid: int) -> List[str]:
        handle = None
        for _ in range(10):
            handle = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPMODULE | _TH32CS_SNAPMODULE32, pid)
            if handle and handle != _INVALID_HANDLE_VALUE:
                break
            error = ctypes.get_last_error()
            if error != _ERROR_BAD_LENGTH:
                raise ctypes.WinError(error)
            time.sleep(0.1)
        if not handle or handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(_ERROR_BAD_LENGTH)
        paths: List[str] = []
        try:
            entry = _MODULEENTRY32W()
            entry.dwSize = ctypes.sizeof(_MODULEENTRY32W)
            ok = _kernel32.Module32FirstW(handle, ctypes.byref(entry))
            while ok:
                paths.append(entry.szExePath)
                ok = _kernel32.Module32NextW(handle, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(handle)
        return sorted(set(paths))

    def _snapshot_windows() -> Dict[int, Proc]:
        handle = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not handle or handle == _INVALID_HANDLE_VALUE:
            raise ctypes.WinError(ctypes.get_last_error())
        table: Dict[int, Proc] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _kernel32.Process32FirstW(handle, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                table[pid] = Proc(pid, int(entry.th32ParentProcessID), entry.szExeFile, "")
                ok = _kernel32.Process32NextW(handle, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(handle)
        return table


def snapshot() -> Dict[int, Proc]:
    return _snapshot_windows() if IS_WINDOWS else _snapshot_posix()


def modules(pid: int) -> List[str]:
    """Paths of the images (exe, DLLs, .pyd) loaded in process ``pid``. Windows only."""
    if not IS_WINDOWS:
        raise NotImplementedError("module lists are read on Windows only")
    return _modules_windows(pid)


def under(paths: Iterable[str], root: str) -> List[str]:
    """The paths inside ``root`` (Windows rules: any case, either separator)."""
    prefix = os.path.normpath(root).replace("/", "\\").rstrip("\\").lower() + "\\"
    return sorted(path for path in paths if os.path.normpath(path).replace("/", "\\").lower().startswith(prefix))


def children(table: Dict[int, Proc], pid: int) -> List[Proc]:
    return sorted((proc for proc in table.values() if proc.ppid == pid and proc.pid != pid), key=lambda p: p.pid)


def descendants(table: Dict[int, Proc], pid: int) -> List[Proc]:
    """Every process below ``pid`` by parent links (breadth first)."""
    found: List[Proc] = []
    seen = {pid}
    frontier = [pid]
    while frontier:
        parent = frontier.pop(0)
        for child in children(table, parent):
            if child.pid not in seen:
                seen.add(child.pid)
                found.append(child)
                frontier.append(child.pid)
    return found


class Watch:
    """Liveness of one process; on Windows an open handle pins the pid."""

    def __init__(self, proc: Proc) -> None:
        self.proc = proc
        self._handle = None
        if IS_WINDOWS:
            self._handle = _kernel32.OpenProcess(
                _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_TERMINATE, False, proc.pid
            ) or None

    def alive(self) -> bool:
        if IS_WINDOWS:
            if self._handle is None:
                return False
            return _kernel32.WaitForSingleObject(self._handle, 0) == _WAIT_TIMEOUT
        current = _snapshot_posix().get(self.proc.pid)
        return current is not None and not current.zombie

    def kill(self) -> None:
        if IS_WINDOWS:
            if self._handle is not None:
                _kernel32.TerminateProcess(self._handle, 1)
            return
        try:
            os.kill(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        if IS_WINDOWS and self._handle is not None:
            _kernel32.CloseHandle(self._handle)
            self._handle = None

    def to_dict(self) -> Dict[str, object]:
        return {"pid": self.proc.pid, "ppid": self.proc.ppid, "name": self.proc.name}


def wait_until(predicate: Callable[[], bool], timeout: float, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(interval)


def alive_among(watches: Iterable[Watch]) -> List[Watch]:
    return [watch for watch in watches if watch.alive()]


def find_descendant(root_pid: int, match: Callable[[Proc], bool]) -> Optional[Proc]:
    for proc in descendants(snapshot(), root_pid):
        if match(proc):
            return proc
    return None
