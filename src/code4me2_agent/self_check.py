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
from dataclasses import dataclass, field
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
#: The module of ``WINDOWS_MODULES`` that is no native leaf: it imports ``mcp`` (and
#: through it pydantic). Imported while a native file it needs is refused, such a
#: package is left half-initialised, so it is imported once, after the leaves.
WINDOWS_DEPENDENT_MODULES = ("mcp.os.win32.utilities",)

ImportModule = Callable[[str], Any]
LoadProbe = Callable[[str], "int | None"]
Sleep = Callable[[float], None]
Clock = Callable[[], float]

#: Smart App Control asks Microsoft's cloud about a file the first time it loads. On a
#: Windows 11 runner with Smart App Control on, that first evaluation refused one pywin32
#: file per run (CodeIntegrity 3092 with PassesSmartlocker=false, then 3077) that a new
#: process loaded a few seconds later (Windows chain run 48436407464). So every module
#: refused by Application Control is imported again after each of these pauses before the
#: refusal counts. All refused modules share the pauses (see ``import_modules``).
APPLICATION_CONTROL_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0, 8.0)
#: The most the retries may wait in one self-check, however many modules are refused, so
#: a lasting block still finishes well inside the plugin's 60-second Prepare bound on
#: Windows. ``CODE4ME_SELF_CHECK_RETRY_SECONDS`` overrides it (``0`` turns the retry off;
#: the test suite uses that for simulated blocks).
APPLICATION_CONTROL_RETRY_BUDGET_SECONDS = 14.0
RETRY_BUDGET_ENV_VAR = "CODE4ME_SELF_CHECK_RETRY_SECONDS"
#: Once this long has passed since the first import while a refusal stands (so the
#: check fails anyway), no further import starts, and no retry pause may end later.
#: However slow a refused load is, a self-check with a refusal then ends at most one
#: import attempt (a refused load and its probe, twice on a re-import) after it.
APPLICATION_CONTROL_RETRY_DEADLINE_SECONDS = 40.0
#: An import this slow is reported (``slow_modules``), never failed: Smart App Control's
#: cloud lookup of a file Windows has not seen ran 10.1 s before it allowed the file.
SLOW_IMPORT_SECONDS = 1.0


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


def native_leaves(*, windows: bool) -> tuple[str, ...]:
    """``native_modules`` without ``WINDOWS_DEPENDENT_MODULES``: the ones retried."""
    modules = native_modules(windows=windows)
    return tuple(module for module in modules if module not in WINDOWS_DEPENDENT_MODULES)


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
    return _classify(module, exc, windows=windows, probe=probe)[0]


def _classify(
    module: str, exc: BaseException, *, windows: bool, probe: LoadProbe
) -> tuple[dict[str, Any], bool]:
    """``classify_failure``, and whether the file the import failed to load loaded when probed."""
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
    loadable = False
    if winerror is None and windows and reprobe:
        winerror = probe(str(path))
        loadable = winerror is None
    if winerror is not None:
        failure["winerror"] = winerror
    if is_application_control_block(exc, winerror):
        failure["code"] = APPLICATION_CONTROL_BLOCKED
    elif isinstance(exc, ModuleNotFoundError):
        failure["code"] = "dependency_missing"
    else:
        failure["code"] = "dependency_failed"
    return failure, loadable


def _import(module: str, attributes: tuple[str, ...], import_module: ImportModule) -> None:
    loaded = import_module(module)
    for attribute in attributes:
        getattr(loaded, attribute)


def _forget_orphans(before: "set[str]") -> None:
    """Drop the modules a failed import added whose package did not survive it.

    A package whose ``__init__`` fails leaves ``sys.modules``, but the submodules it had
    already imported stay; a later import would build a new package object without them.
    """
    for name in set(sys.modules) - before:
        parts = name.split(".")
        if any(".".join(parts[:end]) not in sys.modules for end in range(1, len(parts))):
            sys.modules.pop(name, None)


def _attempt(
    module: str,
    attributes: tuple[str, ...],
    import_module: ImportModule,
    *,
    windows: bool,
    probe: LoadProbe,
) -> "tuple[bool, dict[str, Any] | None, BaseException | None]":
    """Import ``module`` once: ``(loaded, failure, error)``.

    A DLL load failure the error text does not name as an Application Control refusal,
    whose file then loads when probed, is imported once more before it counts: on a
    non-English Windows only the probe recognises a refusal (the system text is
    localized), and Smart App Control may have allowed the file in between. A module
    that then loads comes back as ``(True, <its first failure>, None)``.
    """
    before = set(sys.modules)
    try:
        _import(module, attributes, import_module)
        return True, None, None
    except Exception as exc:  # noqa: BLE001 - every failure is reported, none is fatal here
        _forget_orphans(before)
        failure, loadable = _classify(module, exc, windows=windows, probe=probe)
        error: BaseException = exc
    if loadable and failure["code"] != APPLICATION_CONTROL_BLOCKED:
        before = set(sys.modules)
        try:
            _import(module, attributes, import_module)
            return True, failure, None
        except Exception as again:  # noqa: BLE001 - reported like the first failure
            _forget_orphans(before)
            failure = classify_failure(module, again, windows=windows, probe=probe)
            error = again
    return False, failure, error


@dataclass
class ImportOutcome:
    """What ``import_modules`` found."""

    #: Each lasting failure with its exception, in import order.
    failures: list[tuple[dict[str, Any], BaseException]] = field(default_factory=list)
    #: Modules Application Control refused at first that loaded on a retry: the first
    #: failure plus ``loaded_on_retry`` and ``waited_seconds``.
    retried: list[dict[str, Any]] = field(default_factory=list)
    #: Modules whose first failure was no recognised refusal and that loaded when imported
    #: again at once (see ``_attempt``): the first failure, with its own ``code``.
    reimported: list[dict[str, Any]] = field(default_factory=list)
    #: Modules never tried: the deadline passed while a refusal stood.
    not_checked: list[str] = field(default_factory=list)
    #: Seconds spent importing each module tried, over all its attempts (probes included,
    #: retry pauses not).
    seconds: dict[str, float] = field(default_factory=dict)

    def slow(self) -> list[dict[str, Any]]:
        """``{"module", "seconds"}`` of each module that took ``SLOW_IMPORT_SECONDS`` or more."""
        return [
            {"module": module, "seconds": round(spent, 1)}
            for module, spent in self.seconds.items()
            if spent >= SLOW_IMPORT_SECONDS
        ]


def import_modules(
    leaves: Sequence[tuple[str, tuple[str, ...]]],
    *,
    windows: bool,
    then: Sequence[tuple[str, tuple[str, ...]]] = (),
    import_module: ImportModule = importlib.import_module,
    probe: LoadProbe = load_error_code,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    delays: Sequence[float] = APPLICATION_CONTROL_RETRY_DELAYS,
    budget_seconds: float | None = None,
) -> ImportOutcome:
    """Import the ``(module, attributes)`` of ``leaves``, retrying refusals; then ``then``, once.

    Every leaf is tried once first, so Windows sees each refused file (and asks the
    cloud about it) at about the same time. On Windows, after each pause of ``delays``
    (at most ``budget_seconds`` in all, by default ``retry_budget()``), every leaf
    Application Control still refuses is imported again, in order. The pauses are
    shared: a leaf refused late gets the same retries as the first, and a lasting block
    of many leaves waits no longer than a block of one. The modules of ``then`` import
    leaves (packages such as ``mcp``): each is imported once, after the leaves, so none
    is half-initialised while a leaf it needs is refused.

    Once ``APPLICATION_CONTROL_RETRY_DEADLINE_SECONDS`` have passed while a refusal
    stands, nothing more is imported (see ``ImportOutcome.not_checked``).
    """
    budget = retry_budget() if budget_seconds is None else max(budget_seconds, 0.0)
    deadline = clock() + APPLICATION_CONTROL_RETRY_DEADLINE_SECONDS
    imports = [*leaves, *then]
    outcome = ImportOutcome()
    failed: dict[int, tuple[dict[str, Any], BaseException]] = {}
    first: dict[int, dict[str, Any]] = {}
    tried: set[int] = set()

    def refused() -> list[int]:
        blocked = APPLICATION_CONTROL_BLOCKED
        return [index for index, (failure, _) in failed.items() if failure["code"] == blocked]

    def attempt(index: int, waited: float) -> None:
        tried.add(index)
        module, attributes = imports[index]
        started = clock()
        loaded, failure, error = _attempt(
            module, attributes, import_module, windows=windows, probe=probe
        )
        outcome.seconds[module] = outcome.seconds.get(module, 0.0) + clock() - started
        if not loaded:
            first.setdefault(index, failure)
            if waited:
                failure = {**failure, "retried_seconds": round(waited, 1)}
            failed[index] = (failure, error)
        elif index in first:
            del failed[index]
            outcome.retried.append(
                {**first[index], "loaded_on_retry": True, "waited_seconds": round(waited, 1)}
            )
        elif failure is not None:
            outcome.reimported.append(failure)

    def run_once(indices: range) -> None:
        for index in indices:
            if clock() >= deadline and refused():
                return
            attempt(index, 0.0)

    run_once(range(len(leaves)))
    waited = 0.0
    for delay in delays:
        pause = min(delay, budget - waited)
        if not windows or not refused() or pause <= 0 or clock() + pause > deadline:
            break
        sleep(pause)
        waited += pause
        for index in refused():
            if clock() >= deadline:
                break  # the refusal stands with its last failure
            attempt(index, waited)
    run_once(range(len(leaves), len(imports)))
    outcome.failures = [failed[index] for index in sorted(failed)]
    outcome.not_checked = [imports[i][0] for i in range(len(imports)) if i not in tried]
    return outcome


def _dependencies_text(failure: dict[str, Any], exc: BaseException) -> str:
    """The runtime 0.0.7 ``dependencies`` value: ``missing: <module>`` and friends."""
    if failure["code"] == APPLICATION_CONTROL_BLOCKED:
        return f"blocked: {failure['module']}"
    if isinstance(exc, ModuleNotFoundError):
        return f"missing: {exc.name or failure['module']}"
    return f"failed: {failure['module']}"


def run_self_check(
    *,
    runtime_version: str,
    supported_platforms: set[str] | frozenset[str],
    import_module: ImportModule = importlib.import_module,
    probe: LoadProbe = load_error_code,
    windows: bool | None = None,
    sleep: Sleep = time.sleep,
    clock: Clock = time.monotonic,
    retry_delays: Sequence[float] = APPLICATION_CONTROL_RETRY_DELAYS,
    retry_budget_seconds: float | None = None,
) -> tuple[dict[str, Any], int]:
    """The self-check document and the process exit code (0 only when it passed).

    On Windows every native module that Application Control refused is imported again
    (see ``import_modules``); one that then loads is listed under ``retried`` and does
    not fail the check, one that stays refused does. Optional lists: ``reimported``
    (a load failure not named as a refusal that loaded when imported again at once),
    ``not_checked`` (modules not tried because the deadline passed during a block) and
    ``slow_modules`` (``{"module", "seconds"}`` of each import that took at least
    ``SLOW_IMPORT_SECONDS``). ``elapsed_seconds`` is the whole check, without the
    interpreter's own start.
    """
    started = clock()
    windows = os.name == "nt" if windows is None else windows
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
    leaves = native_leaves(windows=windows)
    dependents = [m for m in native_modules(windows=windows) if m not in leaves]
    outcome = import_modules(
        [(module, ()) for module in leaves],
        windows=windows,
        then=[(module, ()) for module in dependents] + list(CORE_IMPORTS),
        import_module=import_module,
        probe=probe,
        sleep=sleep,
        clock=clock,
        delays=retry_delays,
        budget_seconds=retry_budget_seconds,
    )
    failed = outcome.failures
    failures = [failure for failure, _ in failed]
    checks["modules_checked"] = len(leaves) + len(dependents) + len(CORE_IMPORTS)
    for key in ("retried", "reimported", "not_checked"):
        if getattr(outcome, key):
            checks[key] = getattr(outcome, key)
    if slow := outcome.slow():
        checks["slow_modules"] = slow

    if failed:
        primary = next(
            (item for item in failures if item["code"] == APPLICATION_CONTROL_BLOCKED), failures[0]
        )
        checks["dependencies"] = _dependencies_text(*failed[0])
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
    checks["elapsed_seconds"] = round(clock() - started, 1)
    return checks, 0 if ok else 1
