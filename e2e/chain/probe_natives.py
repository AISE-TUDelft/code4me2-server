"""Runs INSIDE a shipped launcher (``code4me2-agent.exe -I -B probe_natives.py ...``).

Standard library only and self-contained: with ``-I`` the script's directory is not
on ``sys.path``, so it imports nothing from the chain package.

``import --out <json> (--modules a,b,c | --self-check-modules)``
    Imports each module (the runtime's own self-check list with
    ``--self-check-modules``), then lists every image loaded in this process.
    Those images are what the runtime (or proxy) really loads when it imports
    what it needs.
``load --out <json> --list <file>``
    ``ctypes.WinDLL`` on each path in the list (one per line): ``loaded``,
    ``blocked`` (an Application Control error) or ``failed``.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
import traceback

BLOCKED = {4551, 4556, 4557, 4558, 4559, 4580, 4581, 4582}


def _winerror(exc):
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "winerror", None)
        if isinstance(code, int):
            return code
        current = current.__cause__ or current.__context__
    return None


def _describe(exc):
    return f"{type(exc).__name__}: {exc}"


def loaded_images():
    """Every module of this process (Toolhelp32 snapshot of the current process)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class MODULEENTRY32W(ctypes.Structure):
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

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Module32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    kernel32.Module32FirstW.restype = wintypes.BOOL
    kernel32.Module32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MODULEENTRY32W)]
    kernel32.Module32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    handle = kernel32.CreateToolhelp32Snapshot(0x8 | 0x10, 0)
    if not handle or handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    paths = []
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        ok = kernel32.Module32FirstW(handle, ctypes.byref(entry))
        while ok:
            paths.append(entry.szExePath)
            ok = kernel32.Module32NextW(handle, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(handle)
    return sorted(set(paths))


def self_check_modules():
    from code4me2_agent import self_check

    return list(self_check.native_modules(windows=True)) + [name for name, _ in self_check.CORE_IMPORTS]


def run_imports(modules):
    results = []
    for module in modules:
        try:
            importlib.import_module(module)
            results.append({"module": module, "ok": True})
        except BaseException as exc:  # noqa: BLE001 - every failure is data
            item = {"module": module, "ok": False, "error": _describe(exc), "winerror": _winerror(exc)}
            path = getattr(exc, "path", None)
            if path:
                item["file"] = str(path)
            item["blocked"] = item["winerror"] in BLOCKED or "application control" in str(exc).lower()
            results.append(item)
    return results


def run_loads(paths):
    import ctypes

    results = []
    for path in paths:
        try:
            ctypes.WinDLL(path)
            results.append({"path": path, "result": "loaded"})
        except OSError as exc:
            code = _winerror(exc)
            blocked = code in BLOCKED or "application control" in str(exc).lower()
            results.append({"path": path, "result": "blocked" if blocked else "failed",
                            "winerror": code, "error": _describe(exc)})
    return results


def parse(argv):
    import argparse

    parser = argparse.ArgumentParser(prog="probe_natives.py")
    parser.add_argument("mode", choices=("import", "load"))
    parser.add_argument("--out", required=True)
    parser.add_argument("--modules", default="")
    parser.add_argument("--self-check-modules", action="store_true")
    parser.add_argument("--list")
    return parser.parse_args(argv)


def main(argv):
    args = parse(argv)
    document = {"mode": args.mode, "executable": sys.executable, "python": sys.version, "prefix": sys.prefix}
    out = args.out
    try:
        if args.mode == "import":
            if args.self_check_modules:
                modules = self_check_modules()
            else:
                modules = [name for name in args.modules.split(",") if name]
            document["imports"] = run_imports(modules)
        else:
            with open(args.list, encoding="utf-8") as stream:
                paths = [line.strip() for line in stream if line.strip()]
            document["loads"] = run_loads(paths)
        try:
            document["loaded_images"] = loaded_images()
        except Exception as exc:  # noqa: BLE001
            document["loaded_images_error"] = _describe(exc)
    except BaseException as exc:  # noqa: BLE001 - the caller needs the reason, not a traceback on stderr only
        document["error"] = _describe(exc)
        document["traceback"] = traceback.format_exc().splitlines()[-8:]
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as stream:
        json.dump(document, stream, indent=1)
    return 1 if "error" in document else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
