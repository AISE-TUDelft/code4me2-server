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
):
    return run_self_check(
        runtime_version="9.9.9",
        supported_platforms=set(platforms),
        import_module=import_module,
        probe=probe,
        windows=windows,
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
        [sys.executable, str(script)], capture_output=True, text=True, timeout=120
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
