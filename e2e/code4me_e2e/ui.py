"""Launch an isolated real IDE, drive its UI, then act as its ACP host."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
import socket
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import acp, process, report, runtime, stack
from .config import Scenario, ScenarioError
from .fault_proxy import PluginHop
from .paths import E2E_DIR, require_workspace
from .steps import Ctx, StepResult
from .workflow import PLUGIN_PREFIX_STEPS, _plugin_state_usable, _state_still_live, restore_accounts, run_workflow
from .workflow import _record_plugin_step as workflow_record_step

UI_TEST_STEP_ID = "ui_test"
UI_TEST_TASK = ":ui-tests:test"
UI_TEST_CLASS = "ui.Code4MeUiNavigationTest"
EXPECTED_UI_STEPS = {"plugin_loaded", "settings_navigation", "sign_in", "enrollment_activation",
                     "status_surface", "acp_registration", "prepare_agent", "model_response"}

# ---------------------------------------------------------------------------
# IDE version of the UI layer (issue 08)
# ---------------------------------------------------------------------------

#: IDE versions the UI layer can launch; the first is the default.
SUPPORTED_IDE_VERSIONS = ("2026.2.2", "2026.3.2")
DEFAULT_IDE_VERSION = SUPPORTED_IDE_VERSIONS[0]
#: Host environment variable that picks the version (``--ide-version`` wins).
IDE_VERSION_ENV = "CODE4ME_E2E_IDE_VERSION"
#: Gradle property every UI-layer Gradle invocation receives; the plugin build
#: must launch ``runIdeForUiTests`` on that IntelliJ IDEA version.
IDE_VERSION_GRADLE_PROPERTY = "code4me.uiIdeVersion"
#: Environment variable the UI test JVM receives with the same value.
IDE_VERSION_TEST_ENV = "CODE4ME_UI_IDE_VERSION"
_BUILD_LINE = re.compile(r"\(build #([A-Z]{2})-(\d{3})\.([0-9.]+)")


def resolve_ide_version(explicit: Optional[str] = None, environ: Optional[Dict[str, str]] = None) -> str:
    """``--ide-version``, else ``CODE4ME_E2E_IDE_VERSION``, else the default; validated."""
    environ = os.environ if environ is None else environ
    value = (explicit or environ.get(IDE_VERSION_ENV) or DEFAULT_IDE_VERSION).strip()
    if value not in SUPPORTED_IDE_VERSIONS:
        raise ScenarioError(f"unsupported IDE version {value!r}; choose one of {', '.join(SUPPORTED_IDE_VERSIONS)}")
    return value


def ide_version_gradle_args(version: str) -> List[str]:
    return [f"-P{IDE_VERSION_GRADLE_PROPERTY}={version}"]


def ide_config_dir_name(version: str) -> str:
    """The per-version config directory IntelliJ IDEA uses (``IntelliJIdea2026.3``)."""
    major, minor = version.split(".")[:2]
    return f"IntelliJIdea{major}.{minor}"


def ide_build_branch(version: str) -> str:
    """The build branch of a release (2026.3.x -> ``263``)."""
    major, minor = version.split(".")[:2]
    return f"{int(major) % 100}{int(minor)}"


def launched_ide_build(log_path: Path) -> Optional[str]:
    """The ``XX-263.1234.5`` build the sandbox IDE logged at start-up, if any."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    match = _BUILD_LINE.search(text)
    return f"{match.group(1)}-{match.group(2)}.{match.group(3).rstrip('.')}" if match else None


def ide_log_path(home: Path) -> Path:
    """The sandbox IDE's ``idea.log``: ``<home>/system/log`` (``runIdeForUiTests`` with ``CODE4ME_UI_HOME``: the
    log lives under the system directory), else ``<home>/log``."""
    for candidate in (home / "system" / "log" / "idea.log", home / "log" / "idea.log"):
        if candidate.is_file():
            return candidate
    return home / "system" / "log" / "idea.log"


#: Seconds without a robot-server answer after which a starting IDE's threads are dumped once (it keeps running).
STALL_DUMP_ENV = "CODE4ME_UI_STALL_DUMP_SECONDS"


def stall_dump_seconds() -> int:
    try:
        return max(30, int(os.environ.get(STALL_DUMP_ENV, "180")))
    except ValueError:
        return 180


def capture_startup_state(run_path: Path, home: Path, port: int, label: str = "ide-startup",
                          stdout_log: Optional[Path] = None) -> Dict[str, Any]:
    """Thread dump and log tail of this run's IDE when robot-server does not answer (never raises)."""
    from . import ide_diagnostics, ide_steps
    try:
        listing = subprocess.run(["ps", "-ww", "-eo", "pid=,command="], capture_output=True, text=True).stdout
        pids = ide_steps.ide_pids(listing, home, port)
    except OSError:
        pids = []
    return ide_diagnostics.capture("robot-server did not answer", run_path / "diagnostics" / label, pids=pids,
                                   ide_log=ide_log_path(home), stdout_log=stdout_log or run_path / "ui-ide.log",
                                   robot_url=None)


def check_launched_ide(version: str, home: Path) -> Dict[str, Any]:
    """Fail when the sandbox IDE is not the requested version.

    A plugin build that ignores ``code4me.uiIdeVersion`` would otherwise run the
    default IDE while the report claims another. Only the default may go
    unconfirmed (an IDE log without a build line).
    """
    build = launched_ide_build(ide_log_path(home))
    if build is None:
        if version != DEFAULT_IDE_VERSION:
            raise RuntimeError(f"cannot confirm the sandbox IDE is {version}: no build line in "
                               f"{ide_log_path(home).relative_to(home)}")
        return {"ide_version": version, "ide_build": None}
    branch = build.split("-", 1)[1].split(".", 1)[0]
    if branch != ide_build_branch(version):
        raise RuntimeError(
            f"the sandbox IDE is build {build}, not {version} (branch {ide_build_branch(version)}); "
            f"the plugin build must honour -P{IDE_VERSION_GRADLE_PROPERTY}"
        )
    return {"ide_version": version, "ide_build": build}

def parse_results_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _overall_from_results(results: Dict[str, Any]) -> Tuple[str, List[str]]:
    steps = results.get("steps") or []
    reasons: List[str] = []
    statuses = [str(step.get("status", "")).upper() for step in steps]
    for step in steps:
        status = str(step.get("status", "")).upper()
        if status in ("FAIL", "BLOCKED"):
            reasons.append(f"{step.get('id')}: {status} - {step.get('reason') or 'no reason recorded'}")
    if "FAIL" in statuses:
        return "FAIL", reasons
    if "BLOCKED" in statuses:
        return "BLOCKED", reasons
    if statuses and all(status == "PASS" for status in statuses):
        return "PASS", reasons
    return "UNKNOWN", reasons


def parse_gradle_xml(xml_path: Path) -> Dict[str, Any]:
    """Minimal JUnit XML summary (tests/failures/errors/skipped + failure text)."""
    if not xml_path.is_file():
        return {}
    try:
        import xml.etree.ElementTree as ET

        root = ET.parse(xml_path).getroot()
    except Exception:  # noqa: BLE001 - malformed output is reported as unknown
        return {}
    summary = {
        "tests": int(root.get("tests", "0") or 0),
        "failures": int(root.get("failures", "0") or 0),
        "errors": int(root.get("errors", "0") or 0),
        "skipped": int(root.get("skipped", "0") or 0),
        "failure_messages": [
            (failure.get("message") or failure.text or "").strip()
            for failure in root.iter("failure")
        ]
        + [
            (error.get("message") or error.text or "").strip()
            for error in root.iter("error")
        ],
    }
    return summary


def require_test_evidence(exit_code: int, xml: dict, results: dict | None = None, *, log_path: Path | None = None) -> None:
    if exit_code or not xml or xml.get("tests", 0) < 1 or any(
        xml.get(key, 0) for key in ("failures", "errors", "skipped")
    ):
        detail = ""
        if log_path is not None and log_path.is_file():
            # Surface the first concrete Gradle error instead of a generic hint.
            for line in log_path.read_text(errors="ignore").splitlines():
                if line.startswith(("> ", "FAILURE:", "Caused by:")) or "NoSuchFileException" in line:
                    detail = f": {line.strip()[:200]}"
                    break
        raise RuntimeError(
            "Gradle must execute passing tests with no skips; inspect the test log and JUnit XML"
            + detail
        )
    if results is not None:
        steps = results.get("steps") or []
        if {step.get("id") for step in steps} != EXPECTED_UI_STEPS or len(steps) != len(EXPECTED_UI_STEPS):
            raise RuntimeError("UI results are missing required steps")
        overall, reasons = _overall_from_results(results)
        if overall != "PASS":
            raise RuntimeError("; ".join(reasons) or "UI results did not pass")


# ---------------------------------------------------------------------------
# Post-UI registered-entry check
# ---------------------------------------------------------------------------


def verify_registered_entry(run_path: Path) -> Dict[str, Any]:
    """Post-UI check: the IDE-registered ACP entry is executable and identified.

    A registration that merely exists in ``acp.json`` is not enough (the
    Kotlin ``acp_registration``/``prepare_agent`` steps already check the file
    and the bridge). This check resolves the exact command the IDE registered,
    requires the proxy *and* the wrapped agent binary to be executable files,
    records both digests and ``--version`` outputs, verifies the declared
    ``--agent-digest``, and requires the one-time spool capability the proxy
    needs to deliver this run's telemetry.
    """
    try:
        entry = acp.entry_identity(run_path)
    except RuntimeError as error:
        raise RuntimeError(f"registered ACP entry is unusable: {error}") from error
    if "CODE4ME_RESEARCH_CAPABILITY" not in entry.get("env_keys", []):
        raise RuntimeError(
            "registered ACP entry carries no CODE4ME_RESEARCH_CAPABILITY; the proxy "
            "could not deliver this run's telemetry"
        )
    try:
        uuid.UUID(str(entry.get("research_session_id") or ""))
    except ValueError as error:
        raise RuntimeError(
            "registered ACP entry names no valid CODE4ME_RESEARCH_SESSION_ID; its telemetry "
            "cannot be attributed to this run's research session"
        ) from error
    return entry


# ---------------------------------------------------------------------------
# Report recording
# ---------------------------------------------------------------------------


def record_ui_step(run_path: Path, scenario: Scenario, result: StepResult, extra: Dict[str, Any]) -> Dict[str, Any]:
    """Append/replace the ``ui_test`` step in this run's ``report.json``."""
    report_path = run_path / "report.json"
    built: Optional[Dict[str, Any]] = None
    if report_path.is_file():
        try:
            built = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            built = None
    if not isinstance(built, dict):
        built = report.build_report(
            run_id=run_path.name,
            started_at=report.utc_now_iso(),
            finished_at=report.utc_now_iso(),
            scenario=scenario,
            steps=[],
            findings=[],
        )
    steps = [step for step in built.get("steps", []) if step.get("id") != UI_TEST_STEP_ID]
    payload = {**result.to_dict(), **extra}
    steps.append(payload)
    built["steps"] = steps
    built["finished_at"] = report.utc_now_iso()
    built["failed_step"] = next((step["id"] for step in steps if step["status"] == "FAIL"), None)
    built["blocked_by"] = next((step["id"] for step in steps if step["status"] == "BLOCKED"), None)
    built["next_actions"] = report.derive_next_actions(built)
    report.write_report(run_path, built)
    return built


def run_ui_test(scenario: Scenario, *, run_dir: Optional[str] = None,
                keep_ide: bool = False, keep_stack: bool = False,
                as_json: bool = False, ide_version: Optional[str] = None,
                ide_steps: Sequence[str] = (), ide_repeat: Optional[Dict[str, int]] = None) -> int:
    ide_version = resolve_ide_version(ide_version)
    run_path = Path(run_dir).resolve() if run_dir else report.new_run_dir(E2E_DIR)
    run_path.mkdir(parents=True, exist_ok=True)
    plugin = require_workspace() / "code4me2"
    home = run_path / "ide-home"
    # A fresh isolated home each time; keep previous diagnostics when resuming.
    if home.exists():
        home.rename(run_path / f"ide-home-previous-{time.time_ns()}")
    home.mkdir(mode=0o700)
    # Keep credentials in memory: on macOS the sandbox otherwise shares the
    # developer's login keychain (and reads their saved Code4Me account).
    security_xml = ('<application><component name="PasswordSafe">'
                    '<option name="PROVIDER" value="MEMORY_ONLY" /></component></application>\n')
    for config in (home / "config", home / "Library/Application Support/JetBrains" / ide_config_dir_name(ide_version)):
        (config / "options").mkdir(parents=True, exist_ok=True)
        (config / "options/security.xml").write_text(security_xml)
    started = time.monotonic()
    child = None
    stub = None
    status = "FAIL"
    details: dict = {}
    stage = "prepare"
    port = 0
    hop = PluginHop(scenario)
    ide_results: List[StepResult] = []
    try:
        print(f"Preparing real IDE test: {run_path}", file=__import__('sys').stderr)
        gradle_args = runtime.prepare(run_path) + ide_version_gradle_args(ide_version)
        details["ide_version"] = ide_version
        prepare_rc = process.run([str(plugin / "gradlew"), ":prepareSandbox_runIdeForUiTests",
                                  *gradle_args, "--console=plain"], cwd=plugin,
                                 log_path=run_path / "ui-prepareSandbox.log")
        if prepare_rc:
            raise RuntimeError("Sandbox preparation failed; see ui-prepareSandbox.log")
        manifest = json.loads((plugin / "build/research-runtime-staging/proxy-manifest.json").read_text())
        bundle = next(p for p in manifest["platforms"]
                      if p["os"] == scenario.platform.os and p["arch"] == scenario.platform.arch)
        if not bundle["self_contained"]:
            raise RuntimeError("The staged proxy must be self-contained")
        # The plugin bundles no agent: like a participant whose verified cache
        # already holds the study's archive, the IDE home gets the exact archive
        # the backend imports (which has no public download URL), pinned by sha256.
        _, release_archive = runtime.agent_release(run_path)
        digest = runtime.seed_agent_cache(home / "system", release_archive)
        scenario.agent.artifact_digest = digest
        scenario.agent.release_id = "e2e-ui-" + digest[:20]
        scenario.agent.profile_name = "e2e-ui-" + digest[:20]
        stage = "workflow_prefix"
        state = report.read_state(run_path)
        if not (_plugin_state_usable(state) and _state_still_live(scenario, state)):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = run_workflow(scenario, only=",".join(PLUGIN_PREFIX_STEPS),
                                  run_dir=str(run_path), keep_stack=True)
            if rc:
                raise RuntimeError("Workflow prefix failed; see report.json")
            state = report.read_state(run_path)
        restore_accounts(scenario, state)
        ctx = Ctx(scenario, state, run_path)
        ctx.ensure_stub()
        stub = ctx.stub
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        robot_url = f"http://127.0.0.1:{port}"
        results_file = run_path / "ui-test-results.json"
        xml_path = plugin / "ui-tests/build/test-results/test/TEST-ui.Code4MeUiNavigationTest.xml"
        results_file.unlink(missing_ok=True)
        xml_path.unlink(missing_ok=True)
        hop.start()  # off by default: the plugin talks to base_url directly
        env = {**os.environ, "CODE4ME_UI_TEST": "1", "CODE4ME_UI_HOME": str(home),
               IDE_VERSION_TEST_ENV: ide_version,
               "CODE4ME_E2E_BASE_URL": hop.url,
               "CODE4ME_E2E_EMAIL": scenario.participant.email,
               "CODE4ME_E2E_PASSWORD": scenario.participant.password,
               "CODE4ME_E2E_JOIN_CODE": state["join_code"],
               "CODE4ME_UI_ROBOT_URL": robot_url, "CODE4ME_UI_ROBOT_PORT": str(port),
               "CODE4ME_UI_PROJECT_DIR": str(run_path / "ui-project"),
               "CODE4ME_UI_RESULT_FILE": str(results_file),
               "CODE4ME_UI_EXPECTED_RESPONSE": scenario.message.expected_substring or state["stub_token"],
               "CODE4ME_UI_MODEL_PROMPT": scenario.message.prompt}
        stage = "ide_startup"
        with (run_path / "ui-ide.log").open("w") as log:
            child = subprocess.Popen([str(plugin / "gradlew"), ":runIdeForUiTests", *gradle_args,
                                      "--no-daemon", "--console=plain"], cwd=plugin, env=env,
                                     stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        launched_at = time.monotonic()
        deadline = launched_at + int(os.environ.get("CODE4ME_UI_IDE_TIMEOUT_SECONDS", "600"))
        stall_at, stalled = launched_at + stall_dump_seconds(), False
        while time.monotonic() < deadline:
            if child.poll() is not None:
                raise RuntimeError("IDE exited before robot-server became ready; see ui-ide.log")
            try:
                with urllib.request.urlopen(robot_url + "/hello", timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            if not stalled and time.monotonic() >= stall_at:
                # A slow start-up's threads while it is still slow (the IDE keeps running).
                stalled = True
                details["startup_stall"] = capture_startup_state(run_path, home, port, label="ide-startup-stall")
            time.sleep(1)
        else:
            # Before the IDE is stopped: what it was doing (issue 21: a 2026.2.2 sandbox sat in
            # CONFIGURATION_STORE_INITIALIZED until the timeout).
            details["startup_diagnostics"] = capture_startup_state(run_path, home, port)
            raise TimeoutError("IDE startup timed out; see ui-ide.log and diagnostics/ide-startup/")
        details.update(check_launched_ide(ide_version, home))
        stage = "ui_navigation"
        print("IDE ready; exercising login, enrollment and agent preparation", file=__import__('sys').stderr)
        rc = process.run([str(plugin / "gradlew"), UI_TEST_TASK, "--tests", UI_TEST_CLASS,
                          "--rerun", "--console=plain"], cwd=plugin, env=env,
                         log_path=run_path / "ui-test.log", timeout=900)
        results = parse_results_json(results_file)
        details["per_step"] = results.get("steps", [])
        xml = parse_gradle_xml(xml_path)
        details["junit"] = xml
        require_test_evidence(rc, xml, results, log_path=run_path / 'ui-test.log')
        stage = "registered_entry"
        # A visible registration can still be unusable: resolve the exact entry
        # command/agent argv, digest and version before launching it.
        details["registered_entry"] = verify_registered_entry(run_path)
        stage = "acp_conversation"
        print("UI passed; testing registered ACP proxy, model turn and telemetry", file=__import__('sys').stderr)
        details["acp"] = acp.exercise(scenario, run_path, state, stub)
        status = "PASS"
        if ide_steps:
            from . import ide_steps as ide_step_module
            stage = "ide_steps"
            ide_results = ide_step_module.run_steps(ide_step_module.IdeContext(
                scenario=scenario, run_path=run_path, state=state, stub=stub, hop=hop, home=home,
                plugin=plugin, gradle_args=gradle_args, env=env, robot_port=port,
            ), ide_steps, repeat=ide_repeat)
    except Exception as error:
        details.update(stage=stage, error=str(error))
        report.capture_backend_logs(scenario, run_path)
    finally:
        if not keep_ide and child is not None:
            # Gradle may use a detached single-use daemon. Match both this run's
            # unique home and robot port, never another sandbox or developer IDE.
            listing = subprocess.run(["ps", "-ww", "-eo", "pid=,command="], capture_output=True, text=True).stdout
            for line in listing.splitlines():
                if f"-Duser.home={home}" in line and f"-Drobot-server.port={port}" in line:
                    try:
                        os.kill(int(line.strip().split()[0]), signal.SIGTERM)
                    except ProcessLookupError:
                        pass
            process.stop(child)
        hop.stop()
        if stub:
            stub.stop()
    result = StepResult(UI_TEST_STEP_ID, status, int((time.monotonic() - started) * 1000),
                        details, "" if status == "PASS" else f"Inspect {run_path}/ui-test.log and ui-ide.log ({stage})")
    built = record_ui_step(run_path, scenario, result, {})
    for ide_result in ide_results:
        built = workflow_record_step(run_path, scenario, ide_result)
    steps_ok = all(item.status == "PASS" for item in ide_results)
    report.print_summary(built, as_json)
    if status == "PASS" and steps_ok and not keep_stack and not keep_ide:
        stack.down(scenario)
    return 0 if status == "PASS" and steps_ok else 1
