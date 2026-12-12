from unittest.mock import patch

from code4me2_agent.cli import _resolve_agent_command


def test_resolve_agent_command_checks_the_full_console_script_name():
    with patch("code4me2_agent.cli.sys.argv", ["unavailable-launcher"]), patch(
        "code4me2_agent.cli.shutil.which",
        side_effect=lambda command: "/tools/code4me2-agent"
        if command == "code4me2-agent"
        else None,
    ) as which:
        assert _resolve_agent_command() == "/tools/code4me2-agent"

    assert [call.args[0] for call in which.call_args_list] == [
        "unavailable-launcher",
        "code4me2-agent",
    ]


def test_the_package_runs_as_a_module():
    # The Windows runtime launches the agent as ``python -m code4me2_agent``.
    import subprocess
    import sys

    from code4me2_agent.cli import _runtime_version

    result = subprocess.run(
        [sys.executable, "-m", "code4me2_agent", "--version"], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == _runtime_version()


def _fake_runtime(monkeypatch, events):
    """Stand in for ``code4me2_agent.acp_runtime``; note when ``main`` imports and runs it."""
    import sys
    import types

    async def run_acp_stdio(config):
        events.append("run")

    runtime = types.ModuleType("code4me2_agent.acp_runtime")

    def module_getattr(name):
        if name != "run_acp_stdio":
            raise AttributeError(name)
        events.append("import runtime")
        return run_acp_stdio

    runtime.__getattr__ = module_getattr
    monkeypatch.setitem(sys.modules, "code4me2_agent.acp_runtime", runtime)


def _record_preloads(monkeypatch, events):
    from code4me2_agent import self_check

    def import_modules(imports, **options):
        events.append(("preload", [module for module, _ in imports], options))
        return self_check.ImportOutcome()

    monkeypatch.setattr(self_check, "import_modules", import_modules)


def test_a_windows_chat_start_loads_the_native_modules_through_the_retry_first(monkeypatch, tmp_path):
    from code4me2_agent import cli
    from code4me2_agent.self_check import native_leaves

    events: list = []
    _fake_runtime(monkeypatch, events)
    _record_preloads(monkeypatch, events)
    monkeypatch.setattr(cli, "_windows_host", lambda: True)
    monkeypatch.chdir(tmp_path)

    cli.main(["--managed"])

    assert events == [
        # The leaves only: the runtime import then loads the packages (mcp and the rest).
        ("preload", list(native_leaves(windows=True)), {"windows": True}),
        "import runtime",
        "run",
    ]


def test_a_chat_start_off_windows_loads_nothing_first(monkeypatch, tmp_path):
    from code4me2_agent import cli

    events: list = []
    _fake_runtime(monkeypatch, events)
    _record_preloads(monkeypatch, events)
    monkeypatch.setattr(cli, "_windows_host", lambda: False)
    monkeypatch.chdir(tmp_path)

    cli.main(["--managed"])

    assert events == ["import runtime", "run"]


def test_the_chat_start_preload_retries_a_refused_module_and_logs_it(monkeypatch, caplog):
    import functools
    import logging

    from code4me2_agent import cli, self_check

    refusals = {"win32job": 1, "rpds.rpds": 99}
    pauses: list[float] = []
    localized = ["jiter.jiter"]

    def import_module(name):
        if name in localized:  # a localized failure whose file loads when probed
            localized.remove(name)
            raise ImportError("DLL load failed while importing jiter: (localized)", name=name, path="j.pyd")
        if refusals.get(name, 0) > 0:
            refusals[name] -= 1
            raise ImportError(
                "DLL load failed while importing x: An Application Control policy has blocked this file.",
                name=name,
                path=rf"C:\rt\{name}.pyd",
            )
        return object()

    monkeypatch.setattr(
        self_check,
        "import_modules",
        functools.partial(
            self_check.import_modules,
            import_module=import_module,
            probe=lambda path: None if path == "j.pyd" else 4551,
            sleep=pauses.append,
            budget_seconds=14.0,
        ),
    )

    with caplog.at_level(logging.WARNING, logger="code4me2_agent.cli"):
        cli._load_native_modules()

    assert pauses == [2.0, 4.0, 8.0]
    messages = [record.getMessage() for record in caplog.records]
    assert any("refused win32job at first; it loaded 2.0 s later" in m for m in messages)
    assert any(m.startswith("Could not load rpds.rpds (application_control_blocked)") for m in messages)
    # Not presented as an Application Control refusal: it was not recognised as one.
    assert any(m.startswith("Loading jiter.jiter failed at first (dependency_failed: ") for m in messages)
    assert not any("refused jiter.jiter" in m for m in messages)


def test_the_chat_start_preload_logs_the_modules_it_did_not_try(monkeypatch, caplog):
    import logging

    from code4me2_agent import cli, self_check

    monkeypatch.setattr(
        self_check,
        "import_modules",
        lambda leaves, **options: self_check.ImportOutcome(not_checked=["win32api", "win32job"]),
    )

    with caplog.at_level(logging.WARNING, logger="code4me2_agent.cli"):
        cli._load_native_modules()

    assert [record.getMessage() for record in caplog.records] == [
        "Stopped retrying Windows Application Control refusals; not loaded first: win32api, win32job."
    ]


def test_a_slow_chat_start_preload_logs_how_long_it_took(monkeypatch, caplog):
    import logging
    import types

    from code4me2_agent import cli, self_check

    readings = iter([100.0, 112.3])
    monkeypatch.setattr(cli, "time", types.SimpleNamespace(monotonic=lambda: next(readings)))
    monkeypatch.setattr(
        self_check,
        "import_modules",
        lambda leaves, **options: self_check.ImportOutcome(
            seconds={"_cffi_backend": 0.2, "cryptography.hazmat.bindings._rust": 10.1, "win32job": 1.5}
        ),
    )

    with caplog.at_level(logging.INFO, logger="code4me2_agent.cli"):
        cli._load_native_modules()

    assert [record.getMessage() for record in caplog.records] == [
        "Loading the native modules took 12.3 s "
        "(cryptography.hazmat.bindings._rust 10.1 s, win32job 1.5 s)."
    ]


def test_a_quick_chat_start_preload_logs_nothing(monkeypatch, caplog):
    import logging

    from code4me2_agent import cli, self_check

    monkeypatch.setattr(self_check, "import_modules", lambda leaves, **options: self_check.ImportOutcome())

    with caplog.at_level(logging.INFO, logger="code4me2_agent.cli"):
        cli._load_native_modules()

    assert caplog.records == []
