"""``--self-check``: every bundled native module loads, and an App Control block is named as such."""

from __future__ import annotations

import importlib
import importlib.machinery
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from code4me2_agent import self_check
from code4me2_agent.self_check import (
    APPLICATION_CONTROL_BLOCKED,
    CORE_IMPORTS,
    THIRD_PARTY_NATIVE_MODULES,
    WINDOWS_MODULES,
    classify_failure,
    is_application_control_block,
    native_modules,
    run_self_check,
)

REPOSITORY = Path(__file__).resolve().parents[2]
RUNTIME_LOCK = REPOSITORY / "packaging" / "requirements-runtime.lock"
WINDOWS_REQUIREMENTS = REPOSITORY / "packaging" / "requirements-runtime-windows.txt"
# The runtime 0.0.7 fields plugin 0.0.1 parses (exit code, status, runtime_version).
LEGACY_FIELDS = {
    "runtime_version",
    "platform",
    "platform_supported",
    "python",
    "frozen",
    "os",
    "architecture",
    "dependencies",
    "status",
}
BLOCKED_TEXT = (
    "DLL load failed while importing _rust: An Application Control policy has blocked this file."
)
RUST_PYD = r"C:\Users\p\AppData\Local\code4me\agent\lib\cryptography\hazmat\bindings\_rust.pyd"


def _run(
    import_module,
    *,
    windows=False,
    probe=lambda path: None,
    platforms=("darwin", "linux", "win32"),
    retry_budget_seconds=0.0,
    sleep=lambda seconds: None,
):
    # No retry by default: these tests are about what a lasting refusal looks like.
    return run_self_check(
        runtime_version="9.9.9",
        supported_platforms=set(platforms),
        import_module=import_module,
        probe=probe,
        windows=windows,
        retry_budget_seconds=retry_budget_seconds,
        sleep=sleep,
    )


class _Anything:
    def __getattr__(self, name):
        return object()


def _fake_imports(failures: dict[str, BaseException]):
    """Every module imports (as a stand-in) except the ``failures``."""

    def import_module(name):
        if name in failures:
            raise failures[name]
        return _Anything()

    return import_module


def _counting(import_module):
    """``import_module`` that also counts the imports of each name."""
    counts: dict[str, int] = {}

    def counted(name):
        counts[name] = counts.get(name, 0) + 1
        return import_module(name)

    return counted, counts


# ------------------------------------------------------------- real runtime


def test_this_environment_passes_the_full_self_check():
    checks, exit_code = run_self_check(runtime_version="1.0.0", supported_platforms={sys.platform})

    assert (checks["status"], checks["code"], checks["dependencies"], exit_code) == (
        "ok",
        "ok",
        "ok",
        0,
    ), checks
    assert checks["modules_checked"] == len(native_modules(windows=os.name == "nt")) + len(
        CORE_IMPORTS
    )
    assert LEGACY_FIELDS <= set(checks)
    assert "failures" not in checks


def test_the_cli_prints_one_ascii_json_line_and_exits_zero():
    result = subprocess.run(
        [sys.executable, "-m", "code4me2_agent", "--self-check"],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 1 and lines[0].isascii()
    document = json.loads(lines[0])
    assert document["status"] == "ok" and document["code"] == "ok"
    assert LEGACY_FIELDS <= set(document)


def _locked_distributions(path: Path) -> list[str]:
    names = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if "==" in line:
            names.append(re.split(r"[=;\s\[]", line, maxsplit=1)[0])
    return names


def _extension_modules(distribution: str) -> set[str]:
    suffixes = sorted(importlib.machinery.EXTENSION_SUFFIXES, key=len, reverse=True)
    try:
        files = importlib.metadata.distribution(distribution).files or []
    except importlib.metadata.PackageNotFoundError:
        pytest.fail(
            f"{distribution} is not installed: install packaging/requirements-runtime.lock"
        )
    modules = set()
    for file in files:
        name = str(file).replace("\\", "/")
        suffix = next((s for s in suffixes if name.endswith(s)), None)
        if suffix is not None:
            modules.add(name[: -len(suffix)].replace("/", "."))
    return modules


def test_the_native_list_is_every_extension_module_the_lock_installs():
    """A new native dependency (or a renamed module) must be added to the self-check."""
    shipped: set[str] = set()
    for distribution in _locked_distributions(RUNTIME_LOCK):
        shipped |= _extension_modules(distribution)

    assert shipped == set(THIRD_PARTY_NATIVE_MODULES)


@pytest.mark.skipif(os.name != "nt", reason="pywin32 installs on Windows only")
def test_the_windows_modules_are_the_ones_pywin32_ships():
    names = _locked_distributions(WINDOWS_REQUIREMENTS)
    assert names == ["pywin32", "colorama"]
    shipped = {
        Path(str(file)).stem.split(".")[0]
        for file in importlib.metadata.distribution("pywin32").files or []
        if str(file).replace("\\", "/").startswith(("win32/", "win32/lib/"))
    }
    pywin32_modules = [m for m in WINDOWS_MODULES if "." not in m and not m.startswith("_")]
    assert set(pywin32_modules) <= shipped
    # colorama is pure Python: nothing native beyond pywin32 comes from this file.
    assert _extension_modules("colorama") == set()


def test_windows_modules_are_checked_only_on_windows():
    seen: list[str] = []

    def record(name):
        seen.append(name)
        return _Anything()

    _run(record, windows=False)
    assert not set(WINDOWS_MODULES) & set(seen)
    assert set(THIRD_PARTY_NATIVE_MODULES) <= set(seen)

    seen.clear()
    _run(record, windows=True)
    assert set(WINDOWS_MODULES) <= set(seen)
    # Native leaves come before the packages that import them.
    assert seen.index("pydantic_core._pydantic_core") < seen.index("acp")


# -------------------------------------------------------- App Control blocks


def test_a_blocked_native_module_is_reported_with_its_module_file_and_full_text():
    blocked = ImportError(BLOCKED_TEXT, name="_rust", path=RUST_PYD)

    checks, exit_code = _run(
        _fake_imports({"cryptography.hazmat.bindings._rust": blocked}), windows=True
    )

    assert exit_code == 1
    assert checks["status"] == "failed"
    assert checks["code"] == APPLICATION_CONTROL_BLOCKED
    assert checks["module"] == "cryptography.hazmat.bindings._rust"
    assert checks["file"] == RUST_PYD
    assert checks["error"] == f"ImportError: {BLOCKED_TEXT}"
    assert checks["dependencies"] == "blocked: cryptography.hazmat.bindings._rust"
    assert LEGACY_FIELDS <= set(checks)
    assert [f["code"] for f in checks["failures"]] == [APPLICATION_CONTROL_BLOCKED]
    json.dumps(checks)  # the document stays serialisable


def test_a_localized_dll_load_failure_is_recognised_by_its_win32_code():
    # Windows words the error in the user's language; the code comes from a re-probe.
    dutch = "DLL load failed while importing _pydantic_core: Een toepassingsbeheerbeleid heeft dit bestand geblokkeerd."
    probed: list[str] = []

    def probe(path):
        probed.append(path)
        return 4551

    error = ImportError(
        dutch, name="_pydantic_core", path=r"C:\rt\lib\pydantic_core\_pydantic_core.pyd"
    )
    checks, exit_code = _run(
        _fake_imports({"pydantic_core._pydantic_core": error}), windows=True, probe=probe
    )

    assert (checks["code"], checks["winerror"], exit_code) == (
        APPLICATION_CONTROL_BLOCKED,
        4551,
        1,
    )
    assert probed == [r"C:\rt\lib\pydantic_core\_pydantic_core.pyd"]
    assert dutch in checks["error"]


LOCALIZED_REFUSAL = (
    "DLL load failed while importing jiter: Een toepassingsbeheerbeleid heeft dit bestand geblokkeerd."
)
JITER_PYD = r"C:\rt\lib\jiter\jiter.pyd"


def _localized_refusals(times: int):
    """``jiter.jiter`` fails ``times`` times with a localized DLL load error, then loads."""
    left = [times]

    def import_module(name):
        if name == "jiter.jiter" and left[0] > 0:
            left[0] -= 1
            raise ImportError(LOCALIZED_REFUSAL, name="jiter", path=JITER_PYD)
        return _Anything()

    return import_module


def test_a_localized_refusal_lifted_before_the_probe_is_imported_again():
    # The text names no code and the probe then loads the file: Smart App Control may
    # just have allowed it, so the import is tried once more instead of failing for good.
    flaky, counts = _counting(_localized_refusals(1))
    probed, pauses = [], []

    def probe(path):
        probed.append(path)
        return None  # the file loads now

    checks, exit_code = _run(
        flaky, windows=True, probe=probe, retry_budget_seconds=14.0, sleep=pauses.append
    )

    assert (exit_code, checks["status"], checks["code"]) == (0, "ok", "ok")
    assert counts["jiter.jiter"] == 2 and probed == [JITER_PYD] and pauses == []
    # Not named as an Application Control refusal, so not under ``retried`` (which the
    # plugin and the e2e chain read as such), but under ``reimported`` with its own code.
    assert "retried" not in checks and "failures" not in checks
    [entry] = checks["reimported"]
    assert (entry["module"], entry["file"], entry["code"]) == ("jiter.jiter", JITER_PYD, "dependency_failed")
    assert LOCALIZED_REFUSAL in entry["error"]


def test_a_refusal_lifted_before_the_probe_on_a_retry_counts_as_a_refusal():
    # Refused (English text) at first; on the retry the text is localized and the file
    # loads when probed: the module loaded after an Application Control refusal.
    attempts = []

    def import_module(name):
        if name == "jiter.jiter":
            attempts.append(name)
            if len(attempts) == 1:
                raise _blocked(name, JITER_PYD)
            if len(attempts) == 2:
                raise ImportError(LOCALIZED_REFUSAL, name="jiter", path=JITER_PYD)
        return _Anything()

    pauses = []
    checks, exit_code = _run(
        import_module, windows=True, probe=lambda path: None, retry_budget_seconds=14.0, sleep=pauses.append
    )

    assert (exit_code, pauses, len(attempts)) == (0, [2.0], 3)
    [retry] = checks["retried"]
    assert (retry["code"], retry["waited_seconds"]) == (APPLICATION_CONTROL_BLOCKED, 2.0)
    assert "reimported" not in checks


def test_a_localized_failure_is_imported_again_only_once():
    flaky, counts = _counting(_localized_refusals(99))
    pauses = []

    checks, exit_code = _run(
        flaky, windows=True, probe=lambda path: None, retry_budget_seconds=14.0, sleep=pauses.append
    )

    assert (exit_code, checks["code"], checks["module"]) == (1, "dependency_failed", "jiter.jiter")
    assert counts["jiter.jiter"] == 2 and pauses == []
    assert LOCALIZED_REFUSAL in checks["error"]
    # Off Windows nothing is probed, so nothing is imported again.
    flaky, counts = _counting(_localized_refusals(1))
    checks, exit_code = _run(flaky, windows=False, probe=lambda path: None)
    assert (exit_code, counts["jiter.jiter"]) == (1, 1)


def test_the_probe_runs_only_for_windows_dll_load_failures():
    def probe(path):  # pragma: no cover - must not be called
        raise AssertionError("probed")

    missing = ImportError("No module named 'x'", name="x", path="/rt/x.so")
    failure = classify_failure("x", missing, windows=False, probe=probe)
    assert failure["code"] == "dependency_failed"
    failure = classify_failure("x", missing, windows=True, probe=probe)
    assert failure["code"] == "dependency_failed"


def test_another_dll_load_failure_is_not_called_a_block():
    error = ImportError(
        "DLL load failed while importing _rust: The specified module could not be found.",
        name="_rust",
        path=RUST_PYD,
    )
    checks, exit_code = _run(
        _fake_imports({"cryptography.hazmat.bindings._rust": error}),
        windows=True,
        probe=lambda path: 126,
    )

    assert (checks["code"], checks["winerror"], exit_code) == ("dependency_failed", 126, 1)
    assert checks["dependencies"] == "failed: cryptography.hazmat.bindings._rust"
    assert "could not be found" in checks["error"]


def test_a_winerror_anywhere_in_the_cause_chain_counts():
    os_error = OSError("cannot load")
    os_error.winerror = 4556  # set by Windows on a real OSError
    try:
        try:
            raise os_error
        except OSError as cause:
            raise ImportError("loading _cffi_backend failed", name="_cffi_backend") from cause
    except ImportError as chained:
        error = chained

    checks, _ = _run(_fake_imports({"_cffi_backend": error}), windows=True)

    assert checks["code"] == APPLICATION_CONTROL_BLOCKED and checks["winerror"] == 4556
    assert "caused by OSError: cannot load" in checks["error"]


def test_a_blocked_pywin32_system_dll_is_found_and_probed(tmp_path, monkeypatch):
    # pywin32 words its own error, with no path and no "DLL load failed" text.
    system32 = tmp_path / "lib" / "pywin32_system32"
    system32.mkdir(parents=True)
    dll = system32 / "pywintypes313.dll"
    dll.write_bytes(b"MZ")
    monkeypatch.setattr(sys, "path", [str(tmp_path / "missing"), str(tmp_path / "lib")])
    # Not beside this interpreter either (the runtime's own layout).
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bin" / "python.exe"))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "bin"))
    probed: list[str] = []

    def probe(path):
        probed.append(path)
        return 4551

    error = ImportError("No system module 'pywintypes' (pywintypes313.dll)")
    checks, exit_code = _run(_fake_imports({"pywintypes": error}), windows=True, probe=probe)

    assert (checks["code"], checks["module"], checks["winerror"], exit_code) == (
        APPLICATION_CONTROL_BLOCKED,
        "pywintypes",
        4551,
        1,
    )
    assert checks["file"] == str(dll) and probed == [str(dll)]
    # Off Windows, or when the DLL is nowhere on disk, nothing is probed.
    assert classify_failure("pywintypes", error, windows=False, probe=probe)["code"] == (
        "dependency_failed"
    )
    dll.unlink()
    failure = classify_failure("pywintypes", error, windows=True, probe=probe)
    assert failure["code"] == "dependency_failed" and "file" not in failure
    assert probed == [str(dll)]


def test_a_block_is_named_even_when_another_module_failed_first():
    checks, _ = _run(
        _fake_imports(
            {
                "_cffi_backend": ModuleNotFoundError(
                    "No module named '_cffi_backend'", name="_cffi_backend"
                ),
                "rpds.rpds": ImportError(
                    "DLL load failed while importing rpds: " + "Smart App Control blocked it",
                    name="rpds",
                    path=r"C:\rt\lib\rpds\rpds.pyd",
                ),
            }
        ),
        windows=True,
    )

    assert checks["code"] == APPLICATION_CONTROL_BLOCKED and checks["module"] == "rpds.rpds"
    # The legacy field still names the first failure, as runtime 0.0.7 did.
    assert checks["dependencies"] == "missing: _cffi_backend"
    assert [f["module"] for f in checks["failures"]] == ["_cffi_backend", "rpds.rpds"]


# --------------------------------------------- a refusal that lifts on retry


def _blocked(module="win32job", path=r"C:\rt\lib\win32\win32job.pyd"):
    leaf = module.rpartition(".")[2]
    return ImportError(
        f"DLL load failed while importing {leaf}: An Application Control policy has blocked this file.",
        name=leaf,
        path=path,
    )


def _flaky(refusals: dict[str, int]):
    """``refusals[name]`` imports of ``name`` are refused by Application Control, then it loads."""
    left = dict(refusals)

    def import_module(name):
        if left.get(name, 0) > 0:
            left[name] -= 1
            raise _blocked(name)
        return _Anything()

    return import_module


def test_a_refusal_that_lifts_on_retry_passes_and_is_reported():
    # Windows chain run 48436407464: Smart App Control refused win32job.pyd at the first
    # self-check; a new process loaded it seconds later.
    pauses = []
    checks, exit_code = _run(
        _flaky({"win32job": 1}), windows=True, retry_budget_seconds=14.0, sleep=pauses.append
    )

    assert (exit_code, checks["status"], checks["code"]) == (0, "ok", "ok")
    assert pauses == [2.0]
    [retry] = checks["retried"]
    assert retry["module"] == "win32job"
    assert retry["code"] == APPLICATION_CONTROL_BLOCKED
    assert retry["file"] == r"C:\rt\lib\win32\win32job.pyd"
    assert (retry["loaded_on_retry"], retry["waited_seconds"]) == (True, 2.0)
    assert "failures" not in checks
    json.dumps(checks)


def test_a_lasting_refusal_still_fails_after_the_retries():
    pauses = []
    checks, exit_code = _run(
        _flaky({"win32job": 99}), windows=True, retry_budget_seconds=14.0, sleep=pauses.append
    )

    assert (exit_code, checks["status"], checks["code"]) == (1, "failed", APPLICATION_CONTROL_BLOCKED)
    assert pauses == [2.0, 4.0, 8.0]
    assert checks["module"] == "win32job"
    assert checks["failures"][0]["retried_seconds"] == 14.0
    assert "retried" not in checks


def test_the_retries_share_one_budget():
    pauses = []
    checks, exit_code = _run(
        _flaky({"_cffi_backend": 99, "jiter.jiter": 99}),
        windows=True,
        retry_budget_seconds=10.0,
        sleep=pauses.append,
    )

    assert exit_code == 1
    assert pauses == [2.0, 4.0, 4.0]  # 2 + 4 + 4 (clipped) for both modules together
    assert [f["module"] for f in checks["failures"]] == ["_cffi_backend", "jiter.jiter"]
    assert [f["retried_seconds"] for f in checks["failures"]] == [10.0, 10.0]


def test_a_module_refused_after_a_lasting_block_still_gets_its_retries():
    # One module refused for good must not use up the retries of the next one.
    flaky, counts = _counting(_flaky({"_cffi_backend": 99, "win32job": 2}))
    pauses = []
    checks, exit_code = _run(flaky, windows=True, retry_budget_seconds=14.0, sleep=pauses.append)

    assert (exit_code, checks["code"], checks["module"]) == (1, APPLICATION_CONTROL_BLOCKED, "_cffi_backend")
    assert pauses == [2.0, 4.0, 8.0]
    [retry] = checks["retried"]
    assert (retry["module"], retry["loaded_on_retry"], retry["waited_seconds"]) == ("win32job", True, 6.0)
    [failure] = checks["failures"]
    assert (failure["module"], failure["retried_seconds"]) == ("_cffi_backend", 14.0)
    assert (counts["_cffi_backend"], counts["win32job"]) == (4, 3)


def test_a_lasting_block_of_every_native_module_waits_as_long_as_a_block_of_one():
    # A real machine refused all eight unsigned native files with no cloud verdict:
    # the self-check must still fail after one round of pauses, not one per module.
    unsigned = [*THIRD_PARTY_NATIVE_MODULES, "pywintypes", "win32api", "win32job"]
    flaky, counts = _counting(_flaky({module: 99 for module in unsigned}))
    pauses = []
    checks, exit_code = _run(flaky, windows=True, retry_budget_seconds=14.0, sleep=pauses.append)

    assert (exit_code, checks["status"], checks["code"]) == (1, "failed", APPLICATION_CONTROL_BLOCKED)
    assert pauses == [2.0, 4.0, 8.0]
    assert checks["module"] == "_cffi_backend" and checks["dependencies"] == "blocked: _cffi_backend"
    assert [f["module"] for f in checks["failures"]] == unsigned
    assert {f["retried_seconds"] for f in checks["failures"]} == {14.0}
    assert {counts[module] for module in unsigned} == {4}
    assert "retried" not in checks
    json.dumps(checks)


def test_no_retry_round_starts_past_the_deadline():
    # A refused load that is itself slow (here 12 s each) must not push the check
    # towards the plugin's 60-second bound.
    now = [0.0]
    pauses = []

    def sleep(seconds):
        pauses.append(seconds)
        now[0] += seconds

    def import_module(name):
        if name == "win32job":
            now[0] += 12.0
            raise _blocked(name)
        return _Anything()

    checks, exit_code = run_self_check(
        runtime_version="9.9.9",
        supported_platforms={"win32"},
        import_module=import_module,
        probe=lambda path: None,
        windows=True,
        sleep=sleep,
        clock=lambda: now[0],
        retry_budget_seconds=14.0,
    )

    # Rounds start at 12 s (2 s pause) and 26 s (4 s); at 42 s the third (8 s) would
    # start past the 40-second deadline, and so would the dependent imports.
    assert self_check.APPLICATION_CONTROL_RETRY_DEADLINE_SECONDS == 40.0
    assert pauses == [2.0, 4.0]
    assert exit_code == 1 and checks["failures"][0]["retried_seconds"] == 6.0
    assert checks["code"] == APPLICATION_CONTROL_BLOCKED
    assert checks["not_checked"] == ["mcp.os.win32.utilities"] + [m for m, _ in CORE_IMPORTS]


UNSIGNED = [*THIRD_PARTY_NATIVE_MODULES, "pywintypes", "win32api", "win32job"]


def _slow_lasting_block(seconds_per_load: float):
    """Every unsigned file is refused for good; each refused load and each probe takes time."""
    now = [0.0]
    pauses: list[float] = []

    def sleep(seconds):
        pauses.append(seconds)
        now[0] += seconds

    def import_module(name):
        if name in UNSIGNED:
            now[0] += seconds_per_load
            raise _blocked(name, rf"C:\rt\{name}.pyd")
        return _Anything()

    def probe(path):
        now[0] += seconds_per_load
        return 4551

    checks, exit_code = run_self_check(
        runtime_version="9.9.9",
        supported_platforms={"win32"},
        import_module=import_module,
        probe=probe,
        windows=True,
        sleep=sleep,
        clock=lambda: now[0],
        retry_budget_seconds=14.0,
    )
    return checks, exit_code, now[0], pauses


@pytest.mark.parametrize("seconds_per_load", [0.5, 1.5, 2.5, 4.0, 9.0])
def test_slow_refused_loads_cannot_push_a_lasting_block_past_the_bound(seconds_per_load):
    # Each refused import costs a load plus the probe's load. Every import after a refusal
    # starts before the deadline, so the check ends by the deadline plus one such attempt
    # (40 s + 2 loads), under the plugin's 60 s even at 9 s per refused load.
    checks, exit_code, elapsed, pauses = _slow_lasting_block(seconds_per_load)
    deadline = self_check.APPLICATION_CONTROL_RETRY_DEADLINE_SECONDS

    assert elapsed <= deadline + 2 * seconds_per_load < 60.0
    assert sum(pauses) <= 14.0
    assert (exit_code, checks["status"], checks["code"]) == (1, "failed", APPLICATION_CONTROL_BLOCKED)
    assert checks["module"] == "_cffi_backend"
    failed = [failure["module"] for failure in checks["failures"]]
    not_checked = checks.get("not_checked", [])
    # Every module is accounted for: loaded, failed, or (the rest, in order) not checked.
    order = [
        *self_check.native_leaves(windows=True),
        *self_check.WINDOWS_DEPENDENT_MODULES,
        *[module for module, _ in CORE_IMPORTS],
    ]
    assert not_checked == order[len(order) - len(not_checked) :]
    assert set(failed) <= set(UNSIGNED) <= set(failed) | set(not_checked)
    if 8 * 2 * seconds_per_load <= deadline:  # the first pass fits: every refusal is named
        assert failed == UNSIGNED


def test_a_lasting_block_with_slow_loads_still_gets_every_round_that_fits():
    # 0.25 s per load: 4 s for the first pass and for each round, 30 s in all.
    checks, exit_code, elapsed, pauses = _slow_lasting_block(0.25)

    assert (pauses, elapsed) == ([2.0, 4.0, 8.0], 30.0)
    assert [failure["module"] for failure in checks["failures"]] == UNSIGNED
    assert {failure["retried_seconds"] for failure in checks["failures"]} == {14.0}
    assert "not_checked" not in checks  # the dependents ran before the deadline


def test_a_round_cut_by_the_deadline_keeps_each_last_failure():
    # 1 s per load, 2 s per refused import: the first pass ends at 16 s, the 2 s round
    # at 34 s; the 4 s round retries only _cffi_backend (38 to 40 s) and the 8 s round
    # never starts.
    checks, exit_code, elapsed, pauses = _slow_lasting_block(1.0)

    assert (pauses, elapsed, exit_code) == ([2.0, 4.0], 40.0, 1)
    seconds = {failure["module"]: failure["retried_seconds"] for failure in checks["failures"]}
    assert seconds == {module: 6.0 if module == "_cffi_backend" else 2.0 for module in UNSIGNED}
    assert checks["not_checked"] == ["mcp.os.win32.utilities"] + [m for m, _ in CORE_IMPORTS]


def _timed(seconds: dict[str, float], refusals: dict[str, int] | None = None):
    """A fake clock, ``import_module`` (each import of a name takes ``seconds[name]``) and ``sleep``."""
    now = [0.0]
    left = dict(refusals or {})
    counts: dict[str, int] = {}

    def import_module(name):
        counts[name] = counts.get(name, 0) + 1
        now[0] += seconds.get(name, 0.01)
        if left.get(name, 0) > 0:
            left[name] -= 1
            raise _blocked(name)
        return _Anything()

    def sleep(pause):
        now[0] += pause

    return import_module, sleep, (lambda: now[0]), counts


def test_a_slow_but_successful_check_passes_and_reports_its_times():
    # Under Smart App Control a never-seen unsigned file loaded after 10.1 s (the cloud
    # lookup ran to its limit, then allowed it): a slow success, not a failure.
    import_module, sleep, clock, counts = _timed(
        {"cryptography.hazmat.bindings._rust": 10.1, "win32job": 1.0, "openai": 0.9}
    )
    checks, exit_code = run_self_check(
        runtime_version="9.9.9",
        supported_platforms={sys.platform},
        import_module=import_module,
        windows=True,
        sleep=sleep,
        clock=clock,
        retry_budget_seconds=14.0,
    )

    assert (exit_code, checks["status"], checks["code"], checks["dependencies"]) == (0, "ok", "ok", "ok")
    assert checks["slow_modules"] == [
        {"module": "cryptography.hazmat.bindings._rust", "seconds": 10.1},
        {"module": "win32job", "seconds": 1.0},
    ]
    modules = len(native_modules(windows=True)) + len(CORE_IMPORTS)
    assert checks["elapsed_seconds"] == round(10.1 + 1.0 + 0.9 + (modules - 3) * 0.01, 1)
    # Nothing is imported twice, and nothing the runtime does not ship is imported.
    assert set(counts.values()) == {1} and len(counts) == checks["modules_checked"] == modules
    assert LEGACY_FIELDS <= set(checks) and "failures" not in checks and "retried" not in checks
    json.dumps(checks)


def test_a_retried_modules_time_adds_up_its_attempts_without_the_pauses():
    import_module, sleep, clock, _ = _timed({"win32job": 0.6}, refusals={"win32job": 2})
    checks, exit_code = run_self_check(
        runtime_version="9.9.9",
        supported_platforms={sys.platform},
        import_module=import_module,
        probe=lambda path: 4551,
        windows=True,
        sleep=sleep,
        clock=clock,
        retry_budget_seconds=14.0,
    )

    assert exit_code == 0 and checks["retried"][0]["waited_seconds"] == 6.0
    assert checks["slow_modules"] == [{"module": "win32job", "seconds": 1.8}]  # 3 loads
    assert checks["elapsed_seconds"] >= 6.0 + 1.8


def test_a_quick_check_has_no_slow_modules_but_its_elapsed_time():
    checks, exit_code = _run(_fake_imports({}))

    assert exit_code == 0 and "slow_modules" not in checks
    assert isinstance(checks["elapsed_seconds"], float) and 0 <= checks["elapsed_seconds"] < 60


def test_dependents_are_imported_once_after_the_leaves_and_never_retried():
    # A package imported while a native file it needs is refused is left half-initialised,
    # so mcp.os.win32.utilities and the core imports come after every leaf's retries.
    seen = []
    left = {"win32job": 1, "acp": 99}

    def import_module(name):
        seen.append(name)
        if left.get(name, 0) > 0:
            left[name] -= 1
            raise _blocked(name)
        return _Anything()

    pauses = []
    checks, exit_code = _run(import_module, windows=True, retry_budget_seconds=14.0, sleep=pauses.append)

    dependents = [*self_check.WINDOWS_DEPENDENT_MODULES, *[m for m, _ in CORE_IMPORTS]]
    assert seen == [*self_check.native_leaves(windows=True), "win32job", *dependents]
    assert pauses == [2.0]
    assert (exit_code, checks["code"], [f["module"] for f in checks["failures"]]) == (
        1,
        APPLICATION_CONTROL_BLOCKED,
        ["acp"],
    )
    assert "retried_seconds" not in checks["failures"][0]
    assert checks["modules_checked"] == len(native_modules(windows=True)) + len(CORE_IMPORTS)


def test_a_failed_import_leaves_no_half_imported_package_behind(tmp_path, monkeypatch):
    # The package's __init__ imports a submodule, then fails on its native file: without
    # cleanup the submodule stays in sys.modules and a later import of the package gets
    # no ``helper`` attribute.
    package = tmp_path / "c4m_orphans"
    package.mkdir()
    (package / "__init__.py").write_text(
        "import c4m_orphans.helper\nfrom . import native\n", encoding="utf-8"
    )
    (package / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "native.py").write_text(
        "raise ImportError('DLL load failed while importing native: refused')\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("c4m_orphans", "c4m_orphans.helper", "c4m_orphans.native"):
        monkeypatch.delitem(sys.modules, name, raising=False)

    outcome = self_check.import_modules([("c4m_orphans.native", ())], windows=False)

    assert [failure["module"] for failure, _ in outcome.failures] == ["c4m_orphans.native"]
    assert not {"c4m_orphans", "c4m_orphans.helper"} & set(sys.modules)
    (package / "native.py").write_text("VALUE = 2\n", encoding="utf-8")
    importlib.invalidate_caches()
    assert self_check.import_modules([("c4m_orphans.native", ())], windows=False).failures == []
    assert sys.modules["c4m_orphans"].helper.VALUE == 1
    for name in ("c4m_orphans", "c4m_orphans.helper", "c4m_orphans.native"):
        sys.modules.pop(name, None)


REFUSE_EACH_LEAF = textwrap.dedent(
    """
    import importlib.abc, json, sys
    from code4me2_agent import self_check

    class Block(importlib.abc.MetaPathFinder):
        name = None

        def find_spec(self, name, path=None, target=None):
            if name == self.name:
                raise ImportError("DLL load failed while importing " + name + ": refused", name=name)
            return None

    block = Block()
    sys.meta_path.insert(0, block)
    report = {}
    for leaf in sys.argv[1:]:
        block.name = leaf
        before = set(sys.modules)
        outcome = self_check.import_modules([(leaf, ())], windows=False)
        orphans = [
            name for name in set(sys.modules) - before
            if any(".".join(name.split(".")[:end]) not in sys.modules for end in range(1, name.count(".") + 1))
        ]
        report[leaf] = {"failed": bool(outcome.failures), "orphans": sorted(orphans)}
    print(json.dumps(report))
    """
)


def test_a_refused_native_leaf_leaves_no_half_imported_package_behind():
    # The shipped packages, each refused at its native file in a fresh process.
    result = subprocess.run(
        [sys.executable, "-c", REFUSE_EACH_LEAF, *THIRD_PARTY_NATIVE_MODULES],
        capture_output=True,
        text=True,
        timeout=120,
        env=_subprocess_env(),
    )

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {leaf: {"failed": True, "orphans": []} for leaf in THIRD_PARTY_NATIVE_MODULES}


def test_no_retry_off_windows_or_for_other_failures():
    pauses = []
    _run(_flaky({"jiter.jiter": 1}), windows=False, retry_budget_seconds=14.0, sleep=pauses.append)
    missing = _fake_imports({"jiter.jiter": ModuleNotFoundError("No module named 'jiter'", name="jiter")})
    checks, _ = _run(missing, windows=True, retry_budget_seconds=14.0, sleep=pauses.append)
    assert pauses == []
    assert checks["code"] == "dependency_missing"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 14.0), ("", 14.0), ("0", 0.0), ("3.5", 3.5), ("-1", 0.0), ("many", 14.0), ("999", 56.0)],
)
def test_the_retry_budget_override(raw, expected):
    environ = {} if raw is None else {self_check.RETRY_BUDGET_ENV_VAR: raw}
    assert self_check.retry_budget(environ) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (BLOCKED_TEXT, True),
        ("[WinError 4551] An Application Control policy has blocked this file", True),
        ("Cannot run program: CreateProcess error=4551, ...", True),
        ("error 4559", True),
        ("Your organization used Device Guard to block this app.", True),
        ("Smart App Control blocked an app that may be unsafe", True),
        ("[WinError 126] The specified module could not be found", False),
        ("error 45510", False),
        ("[WinError 4580] (localized text)", True),
        ("error=4582", True),
        ("error 4583", False),
        ("No module named 'jiter'", False),
    ],
)
def test_application_control_texts(text, expected):
    assert is_application_control_block(OSError(text)) is expected


# --------------------------------------------------------- other failures


def test_a_missing_module_keeps_the_legacy_missing_text():
    error = ModuleNotFoundError("No module named 'acp'", name="acp")

    checks, exit_code = _run(_fake_imports({"acp": error}))

    assert (checks["code"], checks["dependencies"], checks["status"], exit_code) == (
        "dependency_missing",
        "missing: acp",
        "failed",
        1,
    )
    assert checks["error"] == "ModuleNotFoundError: No module named 'acp'"
    assert "file" not in checks


def test_a_missing_attribute_is_a_failed_dependency():
    class NoRouter:
        pass

    def import_module(name):
        return NoRouter() if name == "acp.agent.router" else _Anything()

    checks, exit_code = _run(import_module)

    assert (checks["code"], checks["module"], exit_code) == (
        "dependency_failed",
        "acp.agent.router",
        1,
    )
    assert "build_agent_router" in checks["error"]


def test_an_unsupported_platform_fails_with_its_own_code():
    checks, exit_code = _run(_fake_imports({}), platforms=())

    assert (checks["code"], checks["status"], checks["dependencies"], exit_code) == (
        "platform_unsupported",
        "failed",
        "ok",
        1,
    )


@pytest.mark.skipif(os.name == "nt", reason="the probe is real on Windows (next test)")
def test_the_load_probe_is_harmless_off_windows(tmp_path):
    # ctypes.WinDLL does not exist on POSIX: the probe reports nothing.
    assert self_check.load_error_code(str(tmp_path / "x.pyd")) is None


@pytest.mark.skipif(os.name != "nt", reason="LoadLibrary error codes")
def test_the_load_probe_reads_the_win32_error(tmp_path):
    not_a_dll = tmp_path / "broken.pyd"
    not_a_dll.write_bytes(b"MZ not really a DLL")
    assert self_check.load_error_code(str(not_a_dll)) == 193  # ERROR_BAD_EXE_FORMAT
    assert self_check.load_error_code(sys.executable) is None


# ------------------------------------------------- the CLI, end to end


SIMULATED_BLOCK = textwrap.dedent(
    """
    import importlib.abc, sys

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == "jiter.jiter":
                raise ImportError(
                    "DLL load failed while importing jiter: "
                    "An Application Control policy has blocked this file.",
                    name="jiter", path=r"C:\\rt\\lib\\jiter\\jiter.pyd",
                )
            return None

    sys.meta_path.insert(0, Block())
    from code4me2_agent.cli import main
    main(["--self-check"])
    """
)


def test_the_cli_reports_a_simulated_block_and_exits_non_zero(tmp_path):
    script = tmp_path / "blocked.py"
    script.write_text(SIMULATED_BLOCK, encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, self_check.RETRY_BUDGET_ENV_VAR: "0"},
    )

    assert result.returncode == 1, result.stderr
    document = json.loads(result.stdout.strip().splitlines()[-1])
    assert document["status"] == "failed"
    assert document["code"] == APPLICATION_CONTROL_BLOCKED
    assert document["module"] == "jiter.jiter"
    assert document["file"] == r"C:\rt\lib\jiter\jiter.pyd"
    assert "Application Control policy" in document["error"]


def test_the_cli_reports_a_missing_module(tmp_path):
    script = tmp_path / "missing.py"
    script.write_text(
        "import sys\nsys.modules['rpds'] = None\nfrom code4me2_agent.cli import main\nmain(['--self-check'])\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=120
    )

    assert result.returncode == 1
    document = json.loads(result.stdout.strip().splitlines()[-1])
    # ``missing: <ImportError.name>``, as runtime 0.0.7 wrote it.
    assert (document["code"], document["module"], document["dependencies"]) == (
        "dependency_missing",
        "rpds.rpds",
        "missing: rpds.rpds",
    )


def _subprocess_env() -> dict[str, str]:
    """The child imports this checkout's ``src`` (the package may not be installed)."""
    env = dict(os.environ)
    source = str(REPOSITORY / "src")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [source, env.get("PYTHONPATH")]))
    # The simulated blocks never lift: do not wait for a retry.
    env[self_check.RETRY_BUDGET_ENV_VAR] = "0"
    return env


IMPORT_GRAPH = textwrap.dedent(
    """
    import json, sys

    before = set(sys.modules)
    import code4me2_agent
    import code4me2_agent.__main__
    import code4me2_agent.cli
    import code4me2_agent.self_check

    print(json.dumps(sorted(set(sys.modules) - before)))
    """
)


def test_the_cli_and_the_self_check_load_no_native_or_third_party_module():
    """``--version`` and ``--self-check`` must start even when a native module is blocked."""
    result = subprocess.run(
        [sys.executable, "-c", IMPORT_GRAPH],
        capture_output=True,
        text=True,
        timeout=120,
        env=_subprocess_env(),
    )

    assert result.returncode == 0, result.stderr
    loaded = set(json.loads(result.stdout.strip().splitlines()[-1]))
    assert not loaded & set(native_modules(windows=os.name == "nt"))
    third_party = {"acp", "openai", "pydantic", "pydantic_core", "mcp", "httpx", "anyio"}
    third_party |= {"cryptography", "cffi", "jiter", "rpds", "certifi", "pywintypes", "win32api"}
    assert not {name.split(".")[0] for name in loaded} & third_party


SIMULATED_MODULE_BLOCK = textwrap.dedent(
    """
    import importlib.abc, runpy, sys

    BLOCKED, FILE = sys.argv[1], sys.argv[2]

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name == BLOCKED:
                leaf = name.rpartition(".")[2]
                raise ImportError(
                    "DLL load failed while importing " + leaf
                    + ": An Application Control policy has blocked this file.",
                    name=leaf, path=FILE,
                )
            return None

    sys.meta_path.insert(0, Block())
    sys.argv = ["code4me2_agent", "--self-check"]
    runpy.run_module("code4me2_agent", run_name="__main__", alter_sys=True)
    """
)
WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="pywin32 loads on Windows only")


@pytest.mark.parametrize(
    "module",
    [
        *THIRD_PARTY_NATIVE_MODULES,
        pytest.param("pywintypes", marks=WINDOWS_ONLY),
        pytest.param("win32api", marks=WINDOWS_ONLY),
        pytest.param("win32job", marks=WINDOWS_ONLY),
    ],
)
def test_python_m_self_check_names_any_blocked_native_module(tmp_path, module):
    """As the runtime starts it (``python -m code4me2_agent --self-check``), for each
    native module, including those the agent itself imports at startup."""
    script = tmp_path / "blocked.py"
    script.write_text(SIMULATED_MODULE_BLOCK, encoding="utf-8")
    blocked_file = rf"C:\rt\lib\{module.replace('.', '_')}.pyd"

    result = subprocess.run(
        [sys.executable, str(script), module, blocked_file],
        capture_output=True,
        text=True,
        timeout=120,
        env=_subprocess_env(),
    )

    assert result.returncode == 1, result.stdout + result.stderr
    document = json.loads(result.stdout.strip().splitlines()[-1])
    assert (document["status"], document["code"], document["module"], document["file"]) == (
        "failed",
        APPLICATION_CONTROL_BLOCKED,
        module,
        blocked_file,
    )
    assert document["dependencies"] == f"blocked: {module}"
    assert LEGACY_FIELDS <= set(document)
