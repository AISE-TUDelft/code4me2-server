"""``code4me2-agent --self-check``: can this runtime start and load every native module it ships?

The plugin runs the self-check before it registers the agent. It prints one JSON
object on stdout and exits non-zero when the runtime cannot work here.

Windows Smart App Control (and an organisation's App Control policy) may refuse
a third-party ``.pyd`` the runtime loads *inside* the signed interpreter. That
surfaces as ``ImportError: DLL load failed ...``, not as a CreateProcess error, and
Repair cannot help. Such a failure carries ``"code": "application_control_blocked"``
plus the module and file, so the plugin can say what happened.

The fields of runtime 0.0.7 (``status``, ``dependencies``, ``runtime_version`` and
the platform fields) keep their meaning for older plugins.
"""

from __future__ import annotations

import importlib
import os
import platform
import re
import sys
import time
from typing import Any, Callable, Iterator, Sequence

#: Win32 errors of a code-integrity refusal: ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION
#: (4551), the ERROR_SYSTEM_INTEGRITY_REPUTATION_* codes Smart App Control uses
#: (4556-4559), and the reputation codes newer Windows SDKs add (4580-4582:
#: UNFRIENDLY_FILE, UNATTAINABLE, EXPLICIT_DENY_FILE).
APPLICATION_CONTROL_ERRORS = frozenset({4551, 4556, 4557, 4558, 4559, 4580, 4581, 4582})
APPLICATION_CONTROL_BLOCKED = "application_control_blocked"

# English system texts of those errors, and the codes as Python and Java print them.
# The system text is localized, so a Windows DLL-load failure is also re-probed for
# its numeric code (see ``load_error_code``).
_APPLICATION_CONTROL_TEXT = re.compile(
    r"application control|smart app control|device guard"
    r"|(?:winerror|error)\s*[=:]?\s*(?:4551|455[6-9]|458[0-2])\b",
    re.IGNORECASE,
)
# pywin32's own error when it cannot load its system DLL (pywintypes313.dll):
# no path and no "DLL load failed" text, so the DLL is looked up and probed.
_PYWIN32_SYSTEM_MODULE = re.compile(r"No system module '\w+' \((?P<file>[\w.-]+\.dll)\)")

#: What the agent needs to start: ``(module, attributes)``.
CORE_IMPORTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("acp", ()),
    ("openai", ()),
    ("acp.agent.router", ("build_agent_router",)),
    ("mcp", ("Client", "StdioServerParameters")),
)

#: Native extension modules of the locked third-party packages
#: (``packaging/requirements-runtime.lock``). A test keeps this list equal to the
#: extension modules those distributions install, so a new native dependency
#: cannot ship unchecked.
THIRD_PARTY_NATIVE_MODULES = (
    "_cffi_backend",  # cffi
    "cryptography.hazmat.bindings._rust",  # cryptography
    "jiter.jiter",  # jiter
    "pydantic_core._pydantic_core",  # pydantic-core
    "rpds.rpds",  # rpds-py
)

#: Standard-library extensions the agent cannot work without: event loop,
#: sockets, hashing and TLS for the backend calls.
STDLIB_NATIVE_MODULES = ("_asyncio", "_hashlib", "_socket", "_ssl", "select")

#: Windows only. pywin32 as the runtime uses it: ``import mcp`` loads
#: ``mcp.os.win32.utilities``, whose stdio transport puts MCP servers in a Job
#: Object. Naming the pywin32 modules first attributes a block to the right file.
#: ``_overlapped`` backs asyncio's Proactor event loop. The rest of pywin32
#: (Pythonwin, isapi, win32comext) ships but is never loaded, so a block there
#: must not fail the check.
WINDOWS_MODULES = (
    "pywintypes",
    "win32api",
    "win32con",
    "win32job",
    "mcp.os.win32.utilities",
    "_overlapped",
)

ImportModule = Callable[[str], Any]
LoadProbe = Callable[[str], "int | None"]
Sleep = Callable[[float], None]

#: Smart App Control asks Microsoft's cloud about a file the first time it loads. On a
#: Windows 11 runner with Smart App Control on, that first evaluation refused one pywin32
#: file per run (CodeIntegrity 3092 with PassesSmartlocker=false, then 3077) that a new
#: process loaded a few seconds later (Windows chain run 48436407464). So a module refused
#: by Application Control is imported again after these pauses before the refusal counts.
APPLICATION_CONTROL_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)
#: The most the retries may wait in one self-check, so a lasting block still finishes well
#: inside the plugin's 60-second Prepare bound on Windows. ``CODE4ME_SELF_CHECK_RETRY_SECONDS``
#: overrides it (``0`` turns the retry off; the test suite uses that for simulated blocks).
APPLICATION_CONTROL_RETRY_BUDGET_SECONDS = 14.0
RETRY_BUDGET_ENV_VAR = "CODE4ME_SELF_CHECK_RETRY_SECONDS"


def retry_budget(environ: "dict[str, str] | os._Environ[str]" = os.environ) -> float:
    """The retry budget in seconds: the default, or a non-negative override from the environment."""
    raw = environ.get(RETRY_BUDGET_ENV_VAR)
    if raw is None or not raw.strip():
        return APPLICATION_CONTROL_RETRY_BUDGET_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return APPLICATION_CONTROL_RETRY_BUDGET_SECONDS
    return min(max(value, 0.0), APPLICATION_CONTROL_RETRY_BUDGET_SECONDS * 4)


def native_modules(*, windows: bool) -> tuple[str, ...]:
    """Every native (and Windows-only) module the self-check imports."""
    modules = THIRD_PARTY_NATIVE_MODULES + STDLIB_NATIVE_MODULES
    return modules + WINDOWS_MODULES if windows else modules


def load_error_code(path: str) -> int | None:
    """The Win32 error of loading ``path`` as a DLL, or None when it loads.

    CPython words a failed extension load with the system's (localized) message
    and drops the numeric code; loading the same file through ctypes, with the
    same search flags, recovers it. Windows only.
    """
    try:
        import ctypes

        ctypes.WinDLL(path)  # type: ignore[attr-defined]
    except OSError as exc:
        code = getattr(exc, "winerror", None)
        return code if isinstance(code, int) else None
    except Exception:  # noqa: BLE001 - a probe must never fail the check itself
        return None
    return None


def pywin32_system_dll(error_text: str) -> str | None:
    """The file behind pywin32's ``No system module 'pywintypes' (pywintypes313.dll)``.

    The Windows runtime keeps those DLLs beside the executable (and in
    ``pywin32_system32`` on the import path); the first copy on disk is the one
    the loader refused.
    """
    match = _PYWIN32_SYSTEM_MODULE.search(error_text)
    if match is None:
        return None
    name = match.group("file")
    directories = [os.path.dirname(sys.executable), sys.prefix]
    directories += [os.path.join(entry, "pywin32_system32") for entry in sys.path if entry]
    for directory in directories:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 8:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def describe(exc: BaseException) -> str:
    """The full text of ``exc`` and the exceptions that caused it."""
    return "; caused by ".join(f"{type(item).__name__}: {item}" for item in _chain(exc))


def is_application_control_block(exc: BaseException, winerror: int | None = None) -> bool:
    """Whether ``exc`` (or ``winerror``) is a Windows code-integrity refusal."""
    if winerror in APPLICATION_CONTROL_ERRORS:
        return True
    return any(
        getattr(item, "winerror", None) in APPLICATION_CONTROL_ERRORS
        or _APPLICATION_CONTROL_TEXT.search(str(item)) is not None
        for item in _chain(exc)
    )


def classify_failure(
    module: str, exc: BaseException, *, windows: bool, probe: LoadProbe = load_error_code
) -> dict[str, Any]:
    """One failed import: the module, the full error text, the file and a stable code."""
    failure: dict[str, Any] = {"module": module, "error": describe(exc)}
    path = getattr(exc, "path", None) if isinstance(exc, ImportError) else None
    reprobe = bool(path) and "DLL load failed" in str(exc)
    if not path and windows:
        path = pywin32_system_dll(str(exc))
        reprobe = path is not None
    if path:
        failure["file"] = str(path)
    winerror = next(
        (code for item in _chain(exc) if isinstance(code := getattr(item, "winerror", None), int)),
        None,
    )
    if winerror is None and windows and reprobe:
        winerror = probe(str(path))
    if winerror is not None:
        failure["winerror"] = winerror
    if is_application_control_block(exc, winerror):
        failure["code"] = APPLICATION_CONTROL_BLOCKED
    elif isinstance(exc, ModuleNotFoundError):
        failure["code"] = "dependency_missing"
    else:
        failure["code"] = "dependency_failed"
    return failure


def _import(module: str, attributes: tuple[str, ...], import_module: ImportModule) -> None:
    loaded = import_module(module)
    for attribute in attributes:
        getattr(loaded, attribute)


def _dependencies_text(failure: dict[str, Any], exc: BaseException) -> str:
    """The runtime 0.0.7 ``dependencies`` value: ``missing: <module>`` and friends."""
    if failure["code"] == APPLICATION_CONTROL_BLOCKED:
        return f"blocked: {failure['module']}"
    if isinstance(exc, ModuleNotFoundError):
        return f"missing: {exc.name or failure['module']}"
    return f"failed: {failure['module']}"


def _import_with_retries(
    module: str,
    attributes: tuple[str, ...],
    import_module: ImportModule,
    first: dict[str, Any],
    *,
    windows: bool,
    probe: LoadProbe,
    sleep: Sleep,
    delays: Sequence[float],
    budget: list[float],
) -> "tuple[bool, dict[str, Any], BaseException | None]":
    """Retry a module Application Control refused, within ``budget[0]`` seconds of pauses.

    Returns ``(loaded, last_failure, last_error)``; ``budget[0]`` is decremented in place.
    """
    failure, error = first, None
    for delay in delays:
        if budget[0] <= 0:
            break
        pause = min(delay, budget[0])
        sleep(pause)
        budget[0] -= pause
        try:
            _import(module, attributes, import_module)
        except Exception as exc:  # noqa: BLE001 - a retry failure is reported like the first
            failure, error = classify_failure(module, exc, windows=windows, probe=probe), exc
            if failure["code"] != APPLICATION_CONTROL_BLOCKED:
                break
            continue
        return True, failure, None
    return False, failure, error


def run_self_check(
    *,
    runtime_version: str,
    supported_platforms: set[str] | frozenset[str],
    import_module: ImportModule = importlib.import_module,
    probe: LoadProbe = load_error_code,
    windows: bool | None = None,
    sleep: Sleep = time.sleep,
    retry_delays: Sequence[float] = APPLICATION_CONTROL_RETRY_DELAYS,
    retry_budget_seconds: float | None = None,
) -> tuple[dict[str, Any], int]:
    """The self-check document and the process exit code (0 only when it passed).

    On Windows a module that Application Control refused is imported again (see
    ``APPLICATION_CONTROL_RETRY_DELAYS``); one that then loads is listed under
    ``retried`` and does not fail the check, one that stays refused does.
    """
    windows = os.name == "nt" if windows is None else windows
    budget = [retry_budget() if retry_budget_seconds is None else max(retry_budget_seconds, 0.0)]
    checks: dict[str, Any] = {
        "runtime_version": runtime_version,
        "platform": sys.platform,
        "platform_supported": sys.platform in supported_platforms,
        "python": platform.python_version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "os": platform.system(),
        "architecture": platform.machine(),
    }
    # Native leaves first, so a blocked file is named by its own module rather
    # than by the first package that happens to import it.
    imports = [(module, ()) for module in native_modules(windows=windows)] + list(CORE_IMPORTS)
    failures: list[dict[str, Any]] = []
    retried: list[dict[str, Any]] = []
    first_error: BaseException | None = None
    for module, attributes in imports:
        try:
            _import(module, attributes, import_module)
        except Exception as exc:  # noqa: BLE001 - every failure is reported, none is fatal here
            failure = classify_failure(module, exc, windows=windows, probe=probe)
            if windows and failure["code"] == APPLICATION_CONTROL_BLOCKED:
                waited_before = budget[0]
                loaded, last, last_error = _import_with_retries(
                    module, attributes, import_module, failure, windows=windows, probe=probe,
                    sleep=sleep, delays=retry_delays, budget=budget,
                )
                waited = round(waited_before - budget[0], 1)
                if loaded:
                    retried.append({**failure, "loaded_on_retry": True, "waited_seconds": waited})
                    continue
                if waited:
                    last = {**last, "retried_seconds": waited}
                failure, exc = last, last_error or exc
            failures.append(failure)
            if first_error is None:
                first_error = exc
    checks["modules_checked"] = len(imports)
    if retried:
        checks["retried"] = retried

    if failures and first_error is not None:
        primary = next(
            (item for item in failures if item["code"] == APPLICATION_CONTROL_BLOCKED), failures[0]
        )
        checks["dependencies"] = _dependencies_text(failures[0], first_error)
        checks["code"] = primary["code"]
        checks.update(
            {
                key: primary[key]
                for key in ("module", "file", "error", "winerror")
                if key in primary
            }
        )
        checks["failures"] = failures
    else:
        checks["dependencies"] = "ok"
        checks["code"] = "ok" if checks["platform_supported"] else "platform_unsupported"
    ok = checks["platform_supported"] and not failures
    checks["status"] = "ok" if ok else "failed"
    return checks, 0 if ok else 1
