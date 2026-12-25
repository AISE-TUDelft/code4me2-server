"""Lanes: ordered legs of the existing harness, one evidence record per run.

``./test --lane <fast|pr|nightly|candidate> [--json]`` runs the legs of a lane in order and
writes ``runs/<run id>/lane.json`` (see :data:`SCHEMA` and README "Lanes and readiness").

* A leg runs one existing piece of the harness and produces one report: the harness unit
  tests in a subprocess, the release-train lint, the chain test (``chain/run_chain.py``) or
  one harness layer through ``suite.run``. Its status is ``PASS``, ``FAIL``, ``BLOCKED`` or
  ``NOT_ATTEMPTED`` with the layers' meaning (``suite.layer_outcome``); only ``PASS`` proves
  anything.
* ``nightly`` and ``candidate`` run the existing full gate once (``suite.run`` layer
  ``all``: IDE, plugin, backend, agents, browser) and read each of its layers as its own leg
  (:class:`FullGate`); ``pr`` runs the backend layer alone. The ``faults`` layer (exactly-once
  telemetry under injected faults, no IDE) is not part of ``all``: the long lanes run it as
  its own leg after the full gate.
* A leg that declares ``arrives_with`` and cannot run in this checkout yet (the IDE-layer
  steps until the plugin's test switches exist; the edge probe until the next runtime
  release; a layer leg whose module ``suite.plan_layers`` does not know) is part of no lane
  until it can; its claims are pending (:func:`pending_reason`): listed under not proven,
  required by no level. Any other leg that cannot run is ``NOT_ATTEMPTED`` with the reason,
  never ``PASS``.
* Recorded findings (wrong behaviour pinned as observed: the relay step's details and the
  chain report's ``findings``) are copied into the record's ``findings`` with the leg that
  reported them. They never change a leg's status or the lane's exit code; ``readiness``
  makes them block ``CANDIDATE_READY`` until the owner decides (``known-findings.json``).
* A lane stops early only for a leg that others depend on (the harness's own unit tests:
  when they fail the harness cannot judge anything else); every other leg runs so one
  run shows everything that is wrong.
* The tree (both repositories, :mod:`treestate`) is read before the first leg and after
  the last. If it changed, the record says ``tree_changed_during_run: true`` and no claim
  of it counts.
* ``candidate`` refuses to start (exit 2, ``dirty_tree`` / ``tree_unreadable``) unless
  both repositories are clean.
* ``decisions_changed_in_tree`` says whether ``e2e/known-findings.json`` differs from
  ``HEAD`` (modified, staged, new or deleted), so a decision added by whoever runs the
  gate is visible in the record.

The whole lane runs under the workspace lock that ``cli`` takes once per command; the
legs run in this process, so the lock is never taken per leg.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, TextIO, Tuple

from datetime import date

from . import claims as claims_catalogue
from . import paths, process, report, treestate

SCHEMA = "code4me-e2e-lane/1"

PASS, FAIL, BLOCKED, NOT_ATTEMPTED = "PASS", "FAIL", "BLOCKED", "NOT_ATTEMPTED"
LEG_STATUSES = (PASS, FAIL, BLOCKED, NOT_ATTEMPTED)

PROVEN, FAILED, NOT_RUN = "PROVEN", "FAILED", "NOT_RUN"
CLAIM_STATUSES = (PROVEN, FAILED, BLOCKED, NOT_RUN)

#: The model every lane uses: the local double (the harness has no code path to a non-loopback provider).
#: Nothing counts requests here; the claim named in ``checked_by`` checks it (each relay call reached
#: this run's double, one receipt per call). Readiness refuses a lane record whose mode is not ``double``.
MODEL = {"mode": "double", "checked_by": "backend.model_mode"}

#: The candidate workflow's gates (``test --lane candidate --gate NAME=PASS|FAIL``): jobs that run before
#: the candidate lane and whose results the lane records in its ``gates`` leg (issue 12, A1).
GATE_NAMES: Tuple[str, ...] = ("windows_chain", "release_train_online")
GATE_RESULTS: Tuple[str, ...] = ("PASS", "FAIL")

#: The legs everything else depends on.
GATE: Tuple[str, ...] = ("harness_tests",)


@dataclass(frozen=True)
class Leg:
    id: str
    runs: str
    #: The report it produces, relative to the leg's directory ``runs/<run id>/<leg id>/``.
    report: str
    depends_on: Tuple[str, ...] = ()
    available: bool = True
    unavailable_reason: str = ""
    #: A layer leg whose module is not in this checkout yet: why (it is then part of no lane).
    arrives_with: str = ""
    #: Each check is its own run inside the leg (the IDE-layer steps): when the leg is BLOCKED because one check is,
    #: a check that passed still proves its own claim. A BLOCKED or missing check never proves.
    independent_checks: bool = False


LEGS: Dict[str, Leg] = {leg.id: leg for leg in (
    Leg("harness_tests", "the harness unit tests (`python -m unittest discover -s tests`) in a subprocess",
        "report.json"),
    Leg("release_train", "the release-train lint (`python3 -m code4me_e2e.release_train`, offline)",
        "report.json", depends_on=GATE),
    Leg("chain", "build or reuse the packaged proxy and managed runtime for this host, stage them like "
                 "the plugin, then chain/run_chain.py", "chain-report/report.json", depends_on=GATE),
    Leg("backend", "suite.run layer backend: the HTTP workflow on a disposable stack", "report.json",
        depends_on=GATE),
    Leg("plugin", "suite.run layer plugin: the live Kotlin fixture plus the HTTP workflow", "report.json",
        depends_on=GATE),
    Leg("browser", "suite.run layer browser: the website suite", "report.json", depends_on=GATE),
    Leg("agents", "suite.run layer agents: real Goose and Codex over ACP", "report.json", depends_on=GATE),
    Leg("ui", "suite.run layer ui: the real IntelliJ sandbox (only inside the full gate)", "report.json",
        depends_on=GATE),
    Leg("faults", "suite.run layer faults: the workflow up to bootstrap, then exactly-once telemetry delivery "
                  "through the fault proxy against the real backend (lost response, 524/502/503, offline; no IDE)",
        "report.json", depends_on=GATE),
    Leg("ide_steps", "the IDE-layer steps (ide_steps.py: parallel chats twenty times, spool quota, SIGKILL during an "
                     "upload and during compaction, login and capability expiry), one sandbox IDE per group of steps "
                     "with the plugin's UI-test switches set (:data:`IDE_STEP_GROUPS`)",
        "report.json", depends_on=GATE + ("ui",), independent_checks=True),
    Leg("gates", "the candidate workflow's gates, recorded from --gate (the Windows chain and the online "
                 "release-train check run before the candidate lane)", "report.json"),
    Leg("probe", "the production probe (src/agents/provider_probe.py), run by the owner where the backend runs",
        "report.json", available=False,
        unavailable_reason="no lane runs it: the owner runs the production probe against production"),
    Leg("edge_probe", "the released runtime's `code4me2-agent --probe-backend <production URL>`", "report.json",
        available=False, unavailable_reason="no lane runs it, and readiness does not read its output yet",
        arrives_with="arrives with the next runtime release (`--probe-backend`)"),
)}

#: Legs that are one harness layer each, run through ``suite.run``.
LAYER_LEGS: Tuple[str, ...] = ("backend", "plugin", "browser", "agents", "ui", "faults")

#: The legs each lane declares; :func:`lane_legs` drops a leg that is not in this checkout yet.
LANES: Dict[str, Tuple[str, ...]] = {
    "fast": ("harness_tests", "release_train"),
    "pr": ("harness_tests", "release_train", "chain", "backend"),
}
LANES["nightly"] = LANES["pr"] + ("ui", "plugin", "agents", "browser", "faults", "ide_steps")
#: The candidate lane also records the candidate workflow's gates; only its record makes a candidate.
LANES["candidate"] = ("gates",) + LANES["nightly"]

#: Lanes that refuse to start unless both repositories are clean.
CLEAN_TREE_LANES = frozenset({"candidate"})

#: Lanes whose layer legs come from one full gate (``suite.run`` layer ``all``) when the gate runs them.
FULL_GATE_LANES = frozenset({"nightly", "candidate"})

_REASON_LIMIT = 500


def smallest_lane(leg_id: str) -> Optional[str]:
    """The narrowest runnable lane that contains ``leg_id``."""
    return next((lane for lane, legs in LANES.items() if leg_id in legs), None)


def full_gate_layers() -> Tuple[str, ...]:
    """The layers one full gate runs (``suite.ALL_LAYERS``)."""
    from . import suite
    return tuple(suite.ALL_LAYERS)


def _layer_known(layer: str) -> bool:
    from . import suite
    try:
        suite.plan_layers(layer)
    except ValueError:
        return layer in full_gate_layers()
    return True


def unavailable_reason(leg: Leg) -> str:
    """Why ``leg`` cannot run in this checkout ("" when it can).

    A layer leg can run when ``suite.plan_layers`` knows it or the full gate runs it (the IDE
    layer runs only inside the full gate, which the long lanes use).
    """
    if not leg.available:
        return leg.unavailable_reason or "not available in this checkout"
    if leg.id in LAYER_LEGS and not _layer_known(leg.id):
        return leg.arrives_with or f"suite.plan_layers has no {leg.id!r} layer in this checkout"
    return ""


def leg_pending(leg: Leg) -> str:
    """Why a leg that is not in this checkout yet is part of no lane ("" when it is, or runs)."""
    if leg.arrives_with and leg.id in LAYER_LEGS and not _layer_known(leg.id):
        return leg.arrives_with
    if leg.arrives_with and not leg.available:
        return leg.arrives_with
    return ""


def lane_legs(lane: str) -> Tuple[str, ...]:
    """The legs ``lane`` runs in this checkout: its declared legs without the pending ones."""
    return tuple(leg_id for leg_id in LANES[lane] if not leg_pending(LEGS[leg_id]))


def pending_reason(claim: claims_catalogue.Claim) -> str:
    """Why ``claim`` cannot be proven in this checkout yet ("" when it can): required by no level until then."""
    leg = LEGS.get(claim.leg)
    if leg is not None and leg_pending(leg):
        return leg_pending(leg)
    if claim.requires_step:
        from . import steps
        if claim.requires_step not in steps.STEP_ORDER:
            return claim.arrives_with or f"the {claim.requires_step} step is not registered in this checkout"
    return ""


# ---------------------------------------------------------------------------
# Leg results and claims
# ---------------------------------------------------------------------------


@dataclass
class LegResult:
    id: str
    status: str
    reason: str = ""
    seconds: float = 0.0
    report: Optional[str] = None
    checks: Dict[str, str] = field(default_factory=dict)
    #: Recorded findings the leg's report carries (copied into the record's ``findings``, never into its status).
    findings: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "status": self.status, "reason": self.reason, "seconds": self.seconds,
                "report": self.report, "checks": dict(self.checks)}


# ---------------------------------------------------------------------------
# Findings and the owner's decisions
# ---------------------------------------------------------------------------

#: The keys a finding record carries (issue 11 G1); anything else in a report is dropped (metadata only).
FINDING_KEYS = ("id", "title", "severity", "where", "code", "cases")
#: The owner's decisions on findings, beside the harness (README "Lanes and readiness"). Only the owner adds one.
FINDINGS_REGISTRY = "known-findings.json"
REGISTRY_SCHEMA = 1
DECISIONS = ("accepted", "wont_fix")
DECISION_KEYS = ("id", "decision", "by", "date", "reason")


def clean_findings(items: Any) -> List[Dict[str, Any]]:
    """The finding records of a report, reduced to :data:`FINDING_KEYS` (a malformed entry keeps what it has)."""
    found = []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, Mapping):
            found.append({key: item.get(key) for key in FINDING_KEYS})
    return found


def step_findings(steps: Any, step_ids: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """The findings in the ``details`` of a workflow report's steps (of ``step_ids`` only, when given)."""
    found: List[Dict[str, Any]] = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, Mapping) or (step_ids is not None and step.get("id") not in step_ids):
            continue
        details = step.get("details")
        found += clean_findings(details.get("findings") if isinstance(details, Mapping) else None)
    return found


#: The registry's path inside the server repository.
REGISTRY_IN_REPOSITORY = f"e2e/{FINDINGS_REGISTRY}"


def server_repository() -> Path:
    """The workspace's server repository (``CODE4ME_E2E_WORKSPACE`` honoured, as for the tree), else this harness's."""
    return treestate.repository_paths().get("code4me2-server") or paths.E2E_DIR.parent


def registry_path() -> Path:
    return server_repository() / REGISTRY_IN_REPOSITORY


def git_show_head(repo: Path, relative: str) -> bytes:
    """``git show HEAD:<relative>`` (read-only); raises :class:`treestate.GitError`."""
    command = ["git", "-C", str(repo), "--no-optional-locks", "show", f"HEAD:{relative}"]
    try:
        completed = subprocess.run(command, capture_output=True, timeout=treestate.GIT_TIMEOUT_SECONDS,
                                   env=treestate.git_environment(), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise treestate.GitError(f"git show could not run: {error}") from error
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        raise treestate.GitError(f"git show exited {completed.returncode}: {detail[-1] if detail else 'no output'}")
    return completed.stdout


def load_head_registry(show: Callable[[Path, str], bytes] = git_show_head
                       ) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """The decisions committed at ``HEAD`` of the server repository: the only ones a candidate or production
    level counts (a decision that exists only in the working tree, or that the index hides, counts nowhere)."""
    try:
        text = show(server_repository(), REGISTRY_IN_REPOSITORY).decode("utf-8")
    except (treestate.GitError, UnicodeDecodeError) as error:
        return {}, [f"{REGISTRY_IN_REPOSITORY} is not readable at HEAD ({error}): no finding is decided"]
    return parse_registry(text, f"{REGISTRY_IN_REPOSITORY} at HEAD")


def load_registry(path: Optional[Path] = None) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """The valid decisions of a registry file by finding id, and every problem of it (an invalid entry never
    counts). Readiness counts only :func:`load_head_registry`; this reads the working-tree file."""
    path = registry_path() if path is None else Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, [f"{path.name} does not exist: no finding is decided"]
    except OSError as error:
        return {}, [f"{path.name} is unreadable ({type(error).__name__}): no finding is decided"]
    return parse_registry(text, path.name)


def parse_registry(text: str, label: str) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    try:
        document = json.loads(text)
    except ValueError as error:
        return {}, [f"{label} is unreadable ({type(error).__name__}): no finding is decided"]
    if not isinstance(document, Mapping) or document.get("schema") != REGISTRY_SCHEMA \
            or not isinstance(document.get("decisions"), list) or set(document) != {"schema", "decisions"}:
        return {}, [f"{label} is not {{\"schema\": {REGISTRY_SCHEMA}, \"decisions\": [...]}}: no finding is decided"]
    decisions: Dict[str, Dict[str, Any]] = {}
    problems: List[str] = []
    for index, entry in enumerate(document["decisions"]):
        problem = decision_problem(entry)
        if problem is None and entry["id"] in decisions:
            problem = f"a second decision for {entry['id']}"
        if problem is not None:
            problems.append(f"decisions[{index}] ignored: {problem}")
            continue
        decisions[entry["id"]] = dict(entry)
    return decisions, problems


def decision_problem(entry: Any) -> Optional[str]:
    """Why a registry entry is not a valid decision (``None`` when it is)."""
    if not isinstance(entry, Mapping) or set(entry) != set(DECISION_KEYS):
        return f"an entry has exactly the keys {', '.join(DECISION_KEYS)}"
    for key in ("id", "by", "reason"):
        if not isinstance(entry[key], str) or not entry[key].strip():
            return f"{key} must be a non-empty string"
    if entry["decision"] not in DECISIONS:
        return f"decision must be one of {', '.join(DECISIONS)}"
    try:
        date.fromisoformat(str(entry["date"]))
    except ValueError:
        return "date must be YYYY-MM-DD"
    if not isinstance(entry["date"], str) or len(entry["date"]) != 10:
        return "date must be YYYY-MM-DD"
    return None


def registry_changed_in_tree(git: treestate.GitRunner = treestate.run_git) -> bool:
    """True when ``e2e/known-findings.json`` differs from HEAD in the working tree (or Git cannot say)."""
    server = server_repository()
    try:
        status = git(server, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--",
                              REGISTRY_IN_REPOSITORY])
    except treestate.GitError:
        return True
    return bool(status.strip(b"\0"))


def claim_status(claim: claims_catalogue.Claim, leg: Optional[Mapping[str, Any]]) -> str:
    """``PROVEN``, ``FAILED``, ``BLOCKED`` or ``NOT_RUN`` for one claim from one leg record.

    Only ``PASS`` checks prove, and only in a leg that ran (``PASS`` or ``FAIL``): a
    missing, skipped or informational check, and anything of a BLOCKED or NOT_ATTEMPTED
    leg, are never proof. Checks that passed in a FAIL leg stay proven; the leg's
    whole-leg claim fails. In a leg of independent checks (``Leg.independent_checks``) a
    BLOCKED or NOT_ATTEMPTED leg is read check by check: a claim whose checks all passed is
    proven, one with a BLOCKED check is BLOCKED, one with a check that never ran is NOT_RUN
    (issue 21, final8: one group's IDE never started, and the other groups' passed steps were
    reported as not run).
    """
    if not isinstance(leg, Mapping):
        return NOT_RUN
    status = leg.get("status")
    if not claim.checks:
        return {PASS: PROVEN, FAIL: FAILED, BLOCKED: BLOCKED}.get(status, NOT_RUN)
    declared = LEGS.get(claim.leg)
    independent = declared is not None and declared.independent_checks
    if status not in (PASS, FAIL, BLOCKED) and not (independent and status == NOT_ATTEMPTED):
        return NOT_RUN
    checks = leg.get("checks") if isinstance(leg.get("checks"), Mapping) else {}
    observed = [checks.get(name) for name in claim.checks]
    if FAIL in observed:
        return FAILED
    if BLOCKED in observed or (status == BLOCKED and not independent):
        return BLOCKED
    if all(value == PASS for value in observed):
        return PROVEN
    return NOT_RUN


def claims_for(lane_legs: Sequence[str], results: Mapping[str, LegResult],
               catalogue: Iterable[claims_catalogue.Claim] = claims_catalogue.CLAIMS,
               ide_version: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every claim whose leg is in the lane, with the leg and checks it was read from.

    A claim about one IDE version (``Claim.ide_version``) belongs only to a run of that version.
    """
    entries = []
    for claim in catalogue:
        if claim.leg not in lane_legs:
            continue
        if claim.ide_version is not None and claim.ide_version != ide_version:
            continue
        result = results.get(claim.leg)
        leg = result.to_dict() if result is not None else None
        entry = {
            "id": claim.id,
            "status": claim_status(claim, leg),
            "leg": claim.leg,
            "leg_status": leg["status"] if leg else NOT_ATTEMPTED,
            "checks": {name: (leg["checks"].get(name) if leg else None) for name in claim.checks},
        }
        pending = pending_reason(claim)
        if pending:
            entry["pending"] = pending
        entries.append(entry)
    return entries


# ---------------------------------------------------------------------------
# Leg runners (each returns a LegResult; tests replace the commands with stubs)
# ---------------------------------------------------------------------------


@dataclass
class LegContext:
    scenario: Any
    leg_dir: Path
    provision: bool = True
    keep_stack: bool = False
    #: The candidate workflow's gate results (``--gate``), read by the ``gates`` leg only.
    gates: Mapping[str, str] = field(default_factory=dict)
    #: ``--ide-version`` for the full gate's UI layer (None: the UI layer's own default or env).
    ide_version: Optional[str] = None


Runner = Callable[[LegContext], LegResult]

HARNESS_TIMEOUT_SECONDS = 1200
CHAIN_TIMEOUT_SECONDS = 1800
CHAIN_BUILD_TIMEOUT_SECONDS = 1800
#: The IDE system directory name the chain workflow stages under (realistic install depth).
CHAIN_IDE_SYSTEM_NAME = "IntelliJIdea2026.2"


def _short(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= _REASON_LIMIT else text[: _REASON_LIMIT - 1] + "…"


def _write_json(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(document, indent=2, default=str) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def harness_command() -> List[str]:
    """The harness unit tests, exactly as CI runs them (from ``e2e/``)."""
    return [sys.executable, "-m", "unittest", "discover", "-s", "tests"]


_RAN = re.compile(r"^Ran (\d+) tests? in ", re.M)
_RESULT = re.compile(r"^(OK|FAILED)(?: \((.*)\))?\s*$", re.M)
_FAILED_TEST = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)]*)\)", re.M)


def parse_unittest_output(text: str) -> Dict[str, Any]:
    """Counts and failing tests from unittest's text output (the last summary wins)."""
    ran = _RAN.findall(text)
    results = _RESULT.findall(text)
    counts: Dict[str, int] = {}
    if results and results[-1][1]:
        for part in results[-1][1].split(","):
            key, _, value = part.strip().partition("=")
            if value.strip().isdigit():
                counts[key.strip().replace(" ", "_")] = int(value)
    failed = []
    for name, where in _FAILED_TEST.findall(text):
        label = where if where.endswith(name) else f"{where}.{name}"
        if label not in failed:
            failed.append(label)
    return {"tests_run": int(ran[-1]) if ran else 0, "result": results[-1][0] if results else None,
            "skipped": counts.get("skipped", 0), "counts": counts, "failed_tests": failed}


def run_harness_tests(ctx: LegContext) -> LegResult:
    command = harness_command()
    log_path = ctx.leg_dir / "harness-tests.log"
    report_path = ctx.leg_dir / LEGS["harness_tests"].report
    try:
        rc = process.run(command, cwd=paths.E2E_DIR, log_path=log_path, timeout=HARNESS_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        rc = None
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    summary = parse_unittest_output(text)
    passed = rc == 0 and summary["result"] == "OK" and summary["tests_run"] > summary["skipped"]
    if passed:
        reason = f"{summary['tests_run']} tests, {summary['skipped']} skipped"
    elif rc == 0 and summary["result"] == "OK" and summary["tests_run"] > 0:
        reason = f"all {summary['tests_run']} tests were skipped"
    elif rc is None:
        reason = f"timed out after {HARNESS_TIMEOUT_SECONDS} s"
    elif summary["failed_tests"]:
        names = summary["failed_tests"]
        reason = f"{len(names)} failing: " + ", ".join(names[:5]) + (" …" if len(names) > 5 else "")
    elif summary["tests_run"] == 0:
        reason = "no tests ran"
    else:
        reason = f"unittest exited {rc}"
    status = PASS if passed else FAIL
    _write_json(report_path, {"leg": "harness_tests", "command": command, "exit_code": rc,
                              "log": str(log_path), **summary, "checks": {"unittest": status}})
    return LegResult("harness_tests", status, reason, report=str(report_path), checks={"unittest": status})


def proxy_platform() -> str:
    """This host's proxy platform id (``-PresearchProxyPlatforms``)."""
    from .runtime import _platform_tag
    os_name, arch = _platform_tag()
    return f"{os_name}-{'aarch64' if arch == 'arm64' else arch}"


def chain_prerequisites(provision: bool) -> List[Any]:
    """The prerequisite checks the chain leg needs, from ``prereqs`` (never re-derived)."""
    from . import prereqs
    return [prereqs.check_native_python(provision), prereqs.check_java(provision)]


def chain_inputs(leg_dir: Path) -> Tuple[Path, Path]:
    """Build or reuse the runtime and the proxy for this host, then stage them like the plugin.

    The same steps as the ``chain-posix`` job of ``.github/workflows/windows-chain.yml``:
    the runtime archive and its producer manifest (``runtime.agent_release``, cached by
    source fingerprint), the proxy bundle (``runtime.prepare``, cached) staged by the
    plugin's ``stageResearchProxy``, then ``chain/stage.py stage``.
    """
    from . import prereqs, runtime
    root = paths.require_workspace()
    plugin = root / "code4me2"
    manifest, archive = runtime.agent_release(leg_dir)
    runtime.prepare(leg_dir)
    chosen = prereqs.resolve_native_python()
    env = {**os.environ, **({"PYTHON": chosen[0]} if chosen else {})}
    rc = process.run([str(plugin / "gradlew"), "--no-configuration-cache", "--console=plain", "stageResearchProxy",
                      f"-PresearchProxyPlatforms={proxy_platform()}", "-PrequireResearchProxyBundles=true"],
                     cwd=plugin, env=env, log_path=leg_dir / "proxy-stage.log",
                     timeout=CHAIN_BUILD_TIMEOUT_SECONDS)
    if rc:
        raise RuntimeError(f"stageResearchProxy exited {rc}; see {leg_dir / 'proxy-stage.log'}")
    staged = plugin / "build" / "research-runtime-staging"
    completed = subprocess.run(
        [sys.executable, str(paths.E2E_DIR / "chain" / "stage.py"), "stage", "--runtime-zip", str(archive),
         "--runtime-manifest", str(manifest), "--proxy-root", str(staged),
         "--system-dir", str(leg_dir / "ide-system" / CHAIN_IDE_SYSTEM_NAME)],
        capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    (leg_dir / "stage.log").write_text(completed.stdout + completed.stderr, encoding="utf-8")
    if completed.returncode:
        raise RuntimeError(f"chain/stage.py exited {completed.returncode}; see {leg_dir / 'stage.log'}")
    roots = dict(line.split("=", 1) for line in completed.stdout.splitlines() if "=" in line)
    if "CHAIN_RUNTIME_ROOT" not in roots or "CHAIN_PROXY_ROOT" not in roots:
        raise RuntimeError(f"chain/stage.py named no staged roots; see {leg_dir / 'stage.log'}")
    return Path(roots["CHAIN_RUNTIME_ROOT"]), Path(roots["CHAIN_PROXY_ROOT"])


def chain_command(runtime_root: Path, proxy_root: Path, report_path: Path) -> List[str]:
    return [sys.executable, str(paths.E2E_DIR / "chain" / "run_chain.py"), "--runtime-root", str(runtime_root),
            "--proxy-root", str(proxy_root), "--report", str(report_path)]


def chain_checks(assertions: Any) -> Dict[str, str]:
    """``name -> status``; a name recorded more than once is PASS only when every record is."""
    checks: Dict[str, str] = {}
    for item in assertions if isinstance(assertions, list) else []:
        if not isinstance(item, Mapping) or not item.get("name"):
            continue
        name, status = str(item["name"]), str(item.get("status"))
        previous = checks.get(name)
        if previous is None or previous == PASS:
            checks[name] = status
        elif status == FAIL:
            checks[name] = FAIL
    return checks


def run_chain(ctx: LegContext) -> LegResult:
    if paths.WORKSPACE_ROOT is None:
        return LegResult("chain", BLOCKED, "workspace: could not locate <workspace>/code4me2 next to "
                                           "code4me2-server; set CODE4ME_E2E_WORKSPACE")
    unusable = [check for check in chain_prerequisites(ctx.provision) if not check.usable]
    if unusable:
        return LegResult("chain", BLOCKED, _short("; ".join(
            f"{check.id}: {check.remediation or check.detail}" for check in unusable)))
    try:
        runtime_root, proxy_root = chain_inputs(ctx.leg_dir)
    except Exception as error:  # noqa: BLE001 - a failed build is a failed leg with its reason
        return LegResult("chain", FAIL, _short(f"building or staging the chain inputs failed: {error}"))
    report_path = ctx.leg_dir / LEGS["chain"].report
    report_path.unlink(missing_ok=True)  # only this run's report may be read below
    try:
        rc: Optional[int] = process.run(chain_command(runtime_root, proxy_root, report_path), cwd=paths.E2E_DIR,
                                        log_path=ctx.leg_dir / "chain.log", timeout=CHAIN_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        rc = None
    document = _read_json(report_path)
    checks = chain_checks(document.get("assertions"))
    passed = rc == 0 and document.get("result") == PASS and PASS in checks.values()
    if passed:
        reason = ""
    elif rc is None:
        reason = f"run_chain.py timed out after {CHAIN_TIMEOUT_SECONDS} s"
    elif not document:
        reason = f"run_chain.py exited {rc} without a readable report"
    else:
        failed = [name for name, status in checks.items() if status == FAIL]
        reason = (f"{len(failed)} failed: " + ", ".join(failed[:6])) if failed else f"run_chain.py exited {rc}"
    return LegResult("chain", PASS if passed else FAIL, _short(reason),
                     report=str(report_path) if report_path.is_file() else None, checks=checks,
                     findings=clean_findings(document.get("findings")))


def layers_outcome(layers: Any, rc: int) -> Tuple[str, str]:
    """One status for a ``suite.run`` invocation: PASS only on exit 0 with every layer PASS."""
    if not isinstance(layers, list) or not layers:
        return FAIL, f"suite.run exited {rc} without layer results"
    entries = [item for item in layers if isinstance(item, Mapping)]
    if rc == 0 and entries and all(item.get("status") == PASS for item in entries):
        return PASS, ""
    for wanted in (FAIL, BLOCKED):
        hit = next((item for item in entries if item.get("status") == wanted), None)
        if hit is not None:
            return wanted, f"{hit.get('layer')}: {hit.get('reason') or wanted.lower()}"
    return FAIL, f"suite.run exited {rc}; see report.json (failed_step)"


def layer_checks(built: Mapping[str, Any], step_ids: Optional[Sequence[str]] = None,
                 layers: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """``step id -> status`` of a suite report plus ``layer.<name> -> status`` (restricted when given)."""
    checks: Dict[str, str] = {}
    for step in built.get("steps") or []:
        if isinstance(step, Mapping) and step.get("id") and (step_ids is None or step["id"] in step_ids):
            checks[str(step["id"])] = str(step.get("status"))
    for item in built.get("layers") or []:
        if isinstance(item, Mapping) and item.get("layer") and (layers is None or item["layer"] in layers):
            checks[f"layer.{item['layer']}"] = str(item.get("status"))
    return checks


def layer_runner(layer: str) -> Runner:
    def run(ctx: LegContext) -> LegResult:
        from . import suite
        path = ctx.leg_dir / LEGS[layer].report
        path.unlink(missing_ok=True)  # only this run's report may be read below
        rc = suite.run(ctx.scenario, run_dir=str(ctx.leg_dir), keep_stack=ctx.keep_stack, as_json=False,
                       layer=layer, provision=ctx.provision)
        built = _read_json(path)
        status, reason = layers_outcome(built.get("layers"), rc)
        return LegResult(layer, status, _short(reason), report=str(path) if path.is_file() else None,
                         checks=layer_checks(built), findings=step_findings(built.get("steps")))
    run.__name__ = f"run_{layer}_layer"
    return run


def layer_step_ids(layer: str) -> Tuple[str, ...]:
    """The report steps that belong to one layer of the full gate."""
    from . import steps, suite
    if layer == "backend":
        return tuple(steps.STEP_ORDER)
    step_id = suite.LAYER_STEP_IDS.get(layer)
    return (step_id,) if step_id else ()


class FullGate:
    """One ``suite.run(layer="all")`` per lane run; each of its layers is read as its own leg.

    The first layer leg the lane reaches runs the gate in ``runs/<run id>/gate/`` (its time
    is that leg's time); the others read the same report. A layer's leg status is the
    gate's own status for it; a gate that exits non-zero although every layer passed (its
    cleanup failed) fails every layer leg.
    """

    def __init__(self) -> None:
        self.outcome: Optional[Tuple[int, Path, Dict[str, Any]]] = None

    def runner(self, layer: str) -> Runner:
        def run(ctx: LegContext) -> LegResult:
            if self.outcome is None:
                from . import suite
                gate_dir = ctx.leg_dir.parent / "gate"
                gate_dir.mkdir(parents=True, exist_ok=True)
                print(f"full gate (suite.run layer all) for the lane's layer legs; artifacts in {gate_dir}",
                      file=sys.stderr)
                path = gate_dir / "report.json"
                path.unlink(missing_ok=True)  # only this run's report may be read below
                # The IDE version reaches the UI layer only when chosen, so the gate is otherwise called as before.
                chosen = {"ide_version": ctx.ide_version} if ctx.ide_version else {}
                rc = suite.run(ctx.scenario, run_dir=str(gate_dir), keep_stack=ctx.keep_stack, as_json=False,
                               layer="all", provision=ctx.provision, **chosen)
                self.outcome = (rc, path, _read_json(path))
            rc, path, built = self.outcome
            return gate_leg_result(layer, built, rc, path)
        run.__name__ = f"run_{layer}_from_the_full_gate"
        return run


def gate_leg_result(layer: str, built: Mapping[str, Any], rc: int, path: Path) -> LegResult:
    """One layer of a full-gate report as a leg result."""
    entries = [item for item in built.get("layers") or [] if isinstance(item, Mapping)]
    entry = next((item for item in entries if item.get("layer") == layer), None)
    report_path = str(path) if path.is_file() else None
    if entry is None:
        return LegResult(layer, FAIL, _short(f"the full gate exited {rc} without a {layer!r} layer result"),
                         report=report_path)
    status = str(entry.get("status"))
    reason = str(entry.get("reason") or "")
    if status not in LEG_STATUSES:
        status, reason = FAIL, f"the full gate reported {status!r} for {layer}"
    elif status == PASS and rc != 0 and all(item.get("status") == PASS for item in entries):
        status, reason = FAIL, f"suite.run exited {rc} although every layer passed; see report.json"
    step_ids = layer_step_ids(layer)
    return LegResult(layer, status, _short(reason), report=report_path,
                     checks=layer_checks(built, step_ids, (layer,)), findings=step_findings(built.get("steps"), step_ids))


def lane_runners(lane: str, base: Optional[Mapping[str, Runner]] = None) -> Dict[str, Runner]:
    """The runners of one lane run: ``base`` (default :data:`RUNNERS`), and in the long lanes one full gate
    for every leg it covers."""
    runners = dict(RUNNERS if base is None else base)
    if lane in FULL_GATE_LANES:
        gate = FullGate()
        for leg_id in lane_legs(lane):
            if leg_id in full_gate_layers():
                runners[leg_id] = gate.runner(leg_id)
    return runners


def run_release_train(ctx: LegContext) -> LegResult:
    from . import release_train
    return release_train.run_leg(ctx)


def parse_gates(values: Sequence[str]) -> Dict[str, str]:
    """``["windows_chain=PASS", ...]`` -> ``{"windows_chain": "PASS"}``; raises ValueError on anything else."""
    gates: Dict[str, str] = {}
    for value in values:
        name, separator, result = str(value).partition("=")
        if not separator or name not in GATE_NAMES or result not in GATE_RESULTS:
            raise ValueError(f"--gate {value!r}: expected NAME=PASS|FAIL with NAME one of {', '.join(GATE_NAMES)}")
        if name in gates:
            raise ValueError(f"--gate {name} given twice")
        gates[name] = result
    return gates


def run_gates(ctx: LegContext) -> LegResult:
    """The ``gates`` leg: what the candidate workflow's earlier jobs reported; a gate not given is not a pass."""
    checks = {name: ctx.gates.get(name, NOT_ATTEMPTED) for name in GATE_NAMES}
    failed = [name for name, status in checks.items() if status == FAIL]
    missing = [name for name, status in checks.items() if status == NOT_ATTEMPTED]
    if failed:
        status, reason = FAIL, "failed: " + ", ".join(failed)
    elif missing:
        status, reason = NOT_ATTEMPTED, ("not given: " + ", ".join(missing)
                                         + " (the candidate workflow passes each with --gate NAME=PASS|FAIL)")
    else:
        status, reason = PASS, ""
    report_path = ctx.leg_dir / LEGS["gates"].report
    _write_json(report_path, {"leg": "gates", "given": dict(ctx.gates), "checks": checks})
    return LegResult("gates", status, reason, report=str(report_path), checks=checks)


# ---------------------------------------------------------------------------
# The IDE-layer steps (issues 10 and 11 of the study-hardening run)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IdeStepGroup:
    """IDE-layer steps that share one sandbox IDE and its plugin UI-test switches."""

    name: str
    steps: Tuple[str, ...]
    #: Plugin UI-test switches for the sandbox IDE besides the spool journal (``ide_steps.*_ENV``).
    switches: Tuple[Tuple[str, str], ...] = ()
    #: Put the fault-proxy hop between the plugin and the backend (a free port of this host).
    hop: bool = False
    #: The stack's login lifetime for this group (None: the scenario's).
    auth_token_seconds: Optional[int] = None
    #: Steps run several times in a row (``ide_steps.run_steps``).
    repeat: Tuple[Tuple[str, int], ...] = ()


#: Twenty in a row (study-hardening issue 10's acceptance).
PARALLEL_CHATS_REPEAT = 20
#: A spool quota small enough that every acknowledged upload compacts the spool, and the compaction pause that lets a
#: kill land inside one (study-hardening evidence 11-plugin-hooks.md; issue 21's real runs).
IDE_SPOOL_MAX_BYTES = "8192"
IDE_COMPACTION_PAUSE_MS = "10000"
#: The short login of the login-expiry step (<= 600 s, ``ide_steps.step_fault_login_expiry``).
IDE_SHORT_LOGIN_SECONDS = 600


def _ide_step_groups() -> Tuple[IdeStepGroup, ...]:
    from .ide_steps import COMPACTION_PAUSE_ENV, SPOOL_MAX_BYTES_ENV
    return (
        IdeStepGroup("concurrency", ("parallel_chats", "fault_sigkill_upload"), hop=True,
                     repeat=(("parallel_chats", PARALLEL_CHATS_REPEAT),)),
        # No compaction pause here: the append that crosses the quota compacts while it holds the spool, and a 10 s
        # pause there is as long as a proxy waits at a chat's end (2 x 5 s): on a slower runner it then gave up on
        # the chat's last batches.
        IdeStepGroup("spool-quota", ("fault_spool_quota",), hop=True,
                     switches=((SPOOL_MAX_BYTES_ENV, IDE_SPOOL_MAX_BYTES),)),
        IdeStepGroup("spool-compaction", ("fault_sigkill_compaction",), hop=True,
                     switches=((SPOOL_MAX_BYTES_ENV, IDE_SPOOL_MAX_BYTES), (COMPACTION_PAUSE_ENV, IDE_COMPACTION_PAUSE_MS))),
        IdeStepGroup("login-expiry", ("fault_login_expiry",), auth_token_seconds=IDE_SHORT_LOGIN_SECONDS),
        IdeStepGroup("capability-expiry", ("fault_capability_expiry",)),
    )


#: The groups in the order the leg runs them: each group's destructive step last, and the slowest, most
#: destructive groups (a 10-minute login expiry, a 16-minute IDE stop) after the others.
IDE_STEP_GROUPS: Tuple[IdeStepGroup, ...] = _ide_step_groups()
#: The derived check of ``parallel_chats``: its managed chats passed every iteration, whatever the Goose/Codex part.
PARALLEL_MANAGED_CHECK = "ide:parallel_chats.managed"


def ide_step_checks(steps: Iterable[Mapping[str, Any]]) -> Dict[str, str]:
    """``ide:<name> -> status`` for every IDE step of ``ide_steps.IDE_STEP_ORDER`` (NOT_ATTEMPTED when absent),
    plus :data:`PARALLEL_MANAGED_CHECK`. A BLOCKED step stays BLOCKED: it never proves anything."""
    from .ide_steps import IDE_STEP_ORDER, managed_part_ok
    by_id = {str(item.get("id")): item for item in steps if isinstance(item, Mapping)}
    checks = {f"ide:{name}": str((by_id.get(f"ide:{name}") or {}).get("status") or NOT_ATTEMPTED)
              for name in IDE_STEP_ORDER}
    parallel = by_id.get("ide:parallel_chats") or {}
    details = parallel.get("details") if isinstance(parallel.get("details"), Mapping) else {}
    status = checks["ide:parallel_chats"]
    if status in (PASS, FAIL, NOT_ATTEMPTED):
        managed = status
    elif "repeat" in details:
        managed = PASS if details.get("managed_passes") == details.get("repeat") else BLOCKED
    else:
        managed = PASS if managed_part_ok(dict(details)) else BLOCKED
    checks[PARALLEL_MANAGED_CHECK] = managed
    return checks


def ide_leg_status(checks: Mapping[str, str]) -> Tuple[str, str]:
    """PASS only when every IDE step passed; FAIL before BLOCKED before NOT_ATTEMPTED."""
    from .ide_steps import IDE_STEP_ORDER
    statuses = {name: checks.get(f"ide:{name}", NOT_ATTEMPTED) for name in IDE_STEP_ORDER}
    for wanted in (FAIL, BLOCKED, NOT_ATTEMPTED):
        hit = [name for name, status in statuses.items() if status == wanted]
        if hit:
            return wanted, f"{wanted.lower().replace('_', ' ')}: " + ", ".join(hit)
    return PASS, ""


def _free_port() -> int:
    import socket
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _environment(values: Mapping[str, str]):
    """Set ``values`` in this process's environment (the sandbox IDE inherits it), then restore it."""
    saved = {name: os.environ.get(name) for name in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def run_ide_steps(ctx: LegContext, *, run_ui: Optional[Callable[..., int]] = None,
                  stack_down: Optional[Callable[[Any], Any]] = None,
                  free_port: Optional[Callable[[], int]] = None) -> LegResult:
    """The ``ide_steps`` leg: each :data:`IDE_STEP_GROUPS` group in its own ``ui.run_ui_test`` (one sandbox IDE, on
    the lane's IDE version), its switches, journal, hop and login lifetime set; ``ide:<name>`` checks from the
    groups' reports. A step whose group's IDE never got to it is NOT_ATTEMPTED; BLOCKED and NOT_ATTEMPTED never pass.

    Every group starts on a fresh stack: the backend allows one active enrollment per account, and each group's UI
    layer enrolls the scenario's participant in a study of its own (and the login-expiry group needs its short login).
    """
    import copy
    from . import ide_steps as ide_step_module
    from . import stack, ui
    run_ui = ui.run_ui_test if run_ui is None else run_ui
    stack_down = stack.down if stack_down is None else stack_down
    free_port = _free_port if free_port is None else free_port
    collected: List[Dict[str, Any]] = []
    groups: List[Dict[str, Any]] = []
    for group in IDE_STEP_GROUPS:
        group_dir = ctx.leg_dir / group.name
        group_dir.mkdir(parents=True, exist_ok=True)
        scenario = copy.deepcopy(ctx.scenario)
        if group.hop:
            scenario.stack.fault_proxy_port = int(free_port())
        if group.auth_token_seconds is not None:
            scenario.stack.auth_token_seconds = int(group.auth_token_seconds)
        stack_down(scenario)  # a fresh stack per group (its own enrollment, its own login lifetime)
        switches = {ide_step_module.SPOOL_JOURNAL_ENV: str(group_dir / "spool-journal.txt"), **dict(group.switches)}
        run_dir = group_dir / "run"
        report_path = run_dir / "report.json"
        report_path.unlink(missing_ok=True)  # only this run's report may be read below
        print(f"ide_steps: group {group.name} ({', '.join(group.steps)})", file=sys.stderr)
        try:
            with _environment(switches):
                options = {"ide_repeat": dict(group.repeat)} if group.repeat else {}
                rc: Optional[int] = run_ui(scenario, run_dir=str(run_dir), keep_stack=True,
                                           ide_version=ctx.ide_version, ide_steps=list(group.steps), **options)
        except Exception as error:  # noqa: BLE001 - a crashed group is that group's steps not attempted
            rc = None
            groups.append({"group": group.name, "error": f"{type(error).__name__}: {error}"})
        built = _read_json(report_path)
        ui_step = next((item for item in built.get("steps") or [] if isinstance(item, Mapping)
                        and item.get("id") == "ui_test"), {})
        steps = [item for item in built.get("steps") or [] if isinstance(item, Mapping)
                 and str(item.get("id", "")).startswith("ide:")]
        collected += steps
        groups.append({"group": group.name, "exit_code": rc, "ui_test": ui_step.get("status"),
                       "steps": {str(item.get("id")): item.get("status") for item in steps},
                       "report": str(report_path) if report_path.is_file() else None})
    if not ctx.keep_stack:
        stack_down(ctx.scenario)
    checks = ide_step_checks(collected)
    status, reason = ide_leg_status(checks)
    leg_report = ctx.leg_dir / LEGS["ide_steps"].report
    _write_json(leg_report, {"leg": "ide_steps", "ide_version": ctx.ide_version, "groups": groups,
                             "checks": [{"id": name, "status": value} for name, value in checks.items()]})
    return LegResult("ide_steps", status, _short(reason), report=str(leg_report), checks=checks)


RUNNERS: Dict[str, Runner] = {"harness_tests": run_harness_tests, "release_train": run_release_train,
                              "chain": run_chain, "gates": run_gates, "ide_steps": run_ide_steps,
                              **{name: layer_runner(name) for name in LAYER_LEGS}}


# ---------------------------------------------------------------------------
# Running a lane
# ---------------------------------------------------------------------------


def detect_origin(environ: Mapping[str, str]) -> Tuple[str, Optional[str]]:
    """``("ci", run url)`` on GitHub Actions (url None when its variables are missing), else local."""
    if environ.get("GITHUB_ACTIONS") != "true":
        return "local", None
    server, repository, run_id = (environ.get(name, "").strip() for name in
                                  ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    if not (server and repository and run_id):
        return "ci", None
    url = f"{server.rstrip('/')}/{repository}/actions/runs/{run_id}"
    attempt = environ.get("GITHUB_RUN_ATTEMPT", "").strip()
    return "ci", (f"{url}/attempts/{attempt}" if attempt else url)


class _InterruptWatch:
    """Remember SIGINT/SIGTERM while a lane runs, then behave exactly as before.

    ``suite.run`` turns an interrupt into a failed layer and returns; without this the lane
    would go on to the next leg after Ctrl-C or an agent's tool timeout.
    """

    def __init__(self) -> None:
        self.signum: Optional[int] = None
        self._previous: Dict[int, Any] = {}

    def _handler(self, signum, frame):
        previous = self._previous.get(signum)
        if previous == signal.SIG_IGN:
            return
        self.signum = signum
        if callable(previous):
            previous(signum, frame)
        raise KeyboardInterrupt(f"signal {signum}")

    def __enter__(self) -> "_InterruptWatch":
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    self._previous[signum] = signal.signal(signum, self._handler)
                except (ValueError, OSError):
                    pass
        return self

    def __exit__(self, *exc) -> None:
        for signum, previous in self._previous.items():
            try:
                signal.signal(signum, previous)
            except (ValueError, OSError, TypeError):
                pass

    @property
    def exit_code(self) -> int:
        return 143 if self.signum == signal.SIGTERM else 130


def _run_leg(leg_id: str, *, lane: str, run_path: Path, results: Mapping[str, LegResult],
             runners: Mapping[str, Runner], scenario: Any, provision: bool, keep_stack: bool,
             watch: _InterruptWatch, gates: Optional[Mapping[str, str]] = None,
             ide_version: Optional[str] = None) -> LegResult:
    leg = LEGS[leg_id]
    unavailable = unavailable_reason(leg)
    if unavailable:
        return LegResult(leg_id, NOT_ATTEMPTED, _short(f"not available: {unavailable}"))
    if watch.signum is not None:
        return LegResult(leg_id, NOT_ATTEMPTED, "not attempted: the lane was interrupted")
    failed = [dep for dep in leg.depends_on if dep in results and results[dep].status != PASS]
    if failed:
        return LegResult(leg_id, NOT_ATTEMPTED, f"not attempted: {', '.join(failed)} did not pass")
    runner = runners.get(leg_id)
    if runner is None:
        return LegResult(leg_id, NOT_ATTEMPTED, "not attempted: no runner for this leg")
    leg_dir = run_path / leg_id
    leg_dir.mkdir(parents=True, exist_ok=True)
    print(f"lane {lane}: leg {leg_id} ({leg.runs})", file=sys.stderr)
    started = time.monotonic()
    try:
        with contextlib.redirect_stdout(sys.stderr):
            result = runner(LegContext(scenario=scenario, leg_dir=leg_dir, provision=provision,
                                       keep_stack=keep_stack, gates=dict(gates or {}), ide_version=ide_version))
    except KeyboardInterrupt:
        result = LegResult(leg_id, NOT_ATTEMPTED, "interrupted before the leg finished")
    except Exception as error:  # noqa: BLE001 - a crashing leg is a failed leg, never a lost lane
        result = LegResult(leg_id, FAIL, f"the leg crashed: {type(error).__name__}: {error}")
    if not isinstance(result, LegResult) or result.status not in LEG_STATUSES:
        result = LegResult(leg_id, FAIL, f"the leg returned no valid status: {result!r}")
    if watch.signum is not None:
        # An interrupted leg proves nothing and is no regression either.
        result = LegResult(leg_id, NOT_ATTEMPTED, "interrupted before the leg finished",
                           report=result.report, checks=result.checks)
    result.id = leg_id
    result.reason = _short(result.reason)
    result.seconds = round(time.monotonic() - started, 1)
    print(f"lane {lane}: leg {leg_id} {result.status}" + (f" ({result.reason})" if result.reason else ""),
          file=sys.stderr)
    return result


def _print_summary(record: Mapping[str, Any], stream: TextIO) -> None:
    print(f"lane {record['lane']}  run {record['run_id']}  origin {record['origin']}", file=stream)
    width = max(len(leg["id"]) for leg in record["legs"])
    for leg in record["legs"]:
        reason = f"  ({leg['reason']})" if leg["reason"] else ""
        print(f"  {leg['id']:<{width}}  {leg['status']:<13} {leg['seconds']:>7.1f}s{reason}", file=stream)
    if record["tree_changed_during_run"]:
        print("the tree changed during the run: no claim of this record counts", file=stream)
    for finding in record["findings"]:
        print(f"  finding ({finding['leg']}, {finding.get('severity')}): {finding.get('id')}: {finding.get('title')} "
              f"[{', '.join(str(case) for case in finding.get('cases') or [])}]", file=stream)
    if record["findings"]:
        print(f"{len(record['findings'])} recorded finding(s): they do not fail the lane; each blocks "
              "CANDIDATE_READY until the owner decides it or it is fixed", file=stream)
    if record["decisions_changed_in_tree"]:
        print(f"{FINDINGS_REGISTRY} differs from HEAD in this working tree (decisions_changed_in_tree)", file=stream)
    print(f"lane.json: {record['lane_json']}", file=stream)
    print(f"result: {'PASS' if record['ok'] else 'NOT PASSED'}; "
          "`python3 -m code4me_e2e readiness` says what this allows", file=stream)


def run_lane(lane: str, scenario: Any = None, *, run_dir: Optional[str] = None, keep_stack: bool = False,
             as_json: bool = False, provision: bool = True, runners: Optional[Mapping[str, Runner]] = None,
             read_tree: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
             environ: Optional[Mapping[str, str]] = None, stdout: Optional[TextIO] = None,
             decisions_changed: Optional[Callable[[], bool]] = None,
             gates: Optional[Mapping[str, str]] = None, ide_version: Optional[str] = None) -> int:
    """Run every leg of ``lane``; write ``lane.json``; exit 0 only when every leg passed.

    A tree that changed during the run also exits 1: the record then proves nothing.
    Findings never change the exit code. ``gates`` (``--gate``) belong to the candidate lane only;
    ``ide_version`` (``--ide-version``) to the lanes that run the full gate's UI layer, whose record
    names the IDE version that layer launches.
    """
    if lane not in LANES:
        raise ValueError(f"unknown lane {lane!r}")
    gates = dict(gates or {})
    if gates and "gates" not in LANES[lane]:
        raise ValueError(f"--gate belongs to the candidate lane, not {lane!r}")
    if ide_version and lane not in FULL_GATE_LANES:
        raise ValueError(f"--ide-version belongs to the lanes that run the IDE layer, not {lane!r}")
    ui_version: Optional[str] = None
    if lane in FULL_GATE_LANES:
        from . import ui
        ui_version = ui.resolve_ide_version(ide_version)  # flag, else CODE4ME_E2E_IDE_VERSION, else the default
    runners = lane_runners(lane) if runners is None else runners
    read_tree = treestate.read if read_tree is None else read_tree
    decisions_changed = registry_changed_in_tree if decisions_changed is None else decisions_changed
    environ = os.environ if environ is None else environ
    stream = sys.stdout if stdout is None else stdout
    legs = lane_legs(lane)

    def refuse(typed: str, detail: str, **extra: Any) -> int:
        refusal = {"schema": SCHEMA, "lane": lane, "refused": True, "reason": typed, "detail": detail, **extra}
        if as_json:
            print(json.dumps(refusal, indent=2), file=stream)
        else:
            print(f"lane {lane} refused ({typed}): {detail}", file=stream)
        return 2

    tree = read_tree()
    if lane in CLEAN_TREE_LANES:
        unclean = treestate.unclean_repositories(tree)
        if unclean:
            typed = "dirty_tree" if all(why == "dirty" for why in unclean.values()) else "tree_unreadable"
            return refuse(typed, f"the {lane} lane runs only on clean repositories: "
                                 + ", ".join(f"{name} is {why}" for name, why in unclean.items()),
                          repositories=unclean, tree=tree)
    if run_dir and Path(run_dir).exists() and any(Path(run_dir).iterdir()):
        # An earlier run's reports there could be read as this run's results.
        return refuse("run_dir_not_empty", f"{Path(run_dir).resolve()} already holds files; use a new --run-dir")

    run_path = Path(run_dir).resolve() if run_dir else report.new_run_dir(paths.E2E_DIR)
    run_path.mkdir(parents=True, exist_ok=True)
    origin, run_url = detect_origin(environ)
    registry_changed = bool(decisions_changed())
    started_at = report.utc_now_iso()
    print(f"lane {lane}: {', '.join(legs)}; artifacts in {run_path}", file=sys.stderr)
    results: Dict[str, LegResult] = {}
    with _InterruptWatch() as watch:
        for leg_id in legs:
            try:
                results[leg_id] = _run_leg(leg_id, lane=lane, run_path=run_path, results=results,
                                           runners=runners, scenario=scenario, provision=provision,
                                           keep_stack=keep_stack, watch=watch, gates=gates,
                                           ide_version=ide_version)
            except KeyboardInterrupt:
                results[leg_id] = LegResult(leg_id, NOT_ATTEMPTED, "interrupted before the leg finished")
        tree_after = read_tree()
    changed = not treestate.identical(tree, tree_after)
    ok = all(results[leg_id].status == PASS for leg_id in legs) and not changed and watch.signum is None
    lane_json = run_path / "lane.json"
    record: Dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": run_path.name,
        "lane": lane,
        "origin": origin,
        "run_url": run_url,
        "started_at": started_at,
        "finished_at": report.utc_now_iso(),
        "tree": tree,
        "tree_after": tree_after,
        "tree_changed_during_run": changed,
        "model": dict(MODEL),
        **({"gates": dict(gates)} if "gates" in legs else {}),
        **({"ide_version": ui_version} if ui_version else {}),
        "legs": [results[leg_id].to_dict() for leg_id in legs],
        "claims": claims_for(legs, results, ide_version=ui_version),
        "findings": [{**finding, "leg": leg_id} for leg_id in legs for finding in results[leg_id].findings],
        "decisions_changed_in_tree": registry_changed,
        "ok": ok,
        "lane_json": str(lane_json),
    }
    _write_json(lane_json, record)
    if as_json:
        print(json.dumps(record, indent=2), file=stream)
    else:
        _print_summary(record, stream)
    if watch.signum is not None:
        return watch.exit_code
    return 0 if ok else 1
