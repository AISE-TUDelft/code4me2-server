"""Backend-layer step ``provider_probe`` (issue 07, P5): the production probe against the model double.

The probe (``src/agents/provider_probe.py``) runs inside the stack's backend container
the way the owner runs it on the production host (``docker compose exec backend python
-m agents.provider_probe``), against this run's provider connection, which points at the
model double. Three times:

* free (no ``--allow-call``): the checks that cost no model call PASS, ``one_token_call``
  NOT_ATTEMPTED, exit 0, and the double received ``GET /v1/models`` and ``GET /v1/key`` but
  no chat request (no model call without permission);
* healthy (``--allow-call`` and a state file): the double lists the profile's model,
  answers ``GET /v1/key`` and one chat call. Every check PASS, exit 0, and the double
  received ``GET /v1/models``, ``GET /v1/key`` and one ``POST /v1/chat/completions``;
* delisted (same state file): the double no longer lists the model. ``model_listed`` FAIL,
  exit 1, and no second chat call (the 12-hour rule).

Every request must carry the connection's key and the relay's provider User-Agent. Every
output must name the build identity passed in ``CODE4ME_BUILD_SHA`` and the scope
(``--connection`` <this run's label>), carry the stored claims the checks imply, and never
the connection's key. ``GET /api/health`` must carry the ``build`` field (P3).

The run's :class:`StubProvider` serves no ``/v1/models`` or ``/v1/key``, so for this step
a fresh :class:`doubles.model.ModelDouble` listens on the stub's port; the stub is stopped
for the step and restarted on its port afterwards, its models, key document and receipts
untouched (``relay_steps._unreachable`` does the same for one call).

Step details hold metadata only: statuses, check results, receipt routes; never a key.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from doubles.model import ModelDouble

from . import stack
from .steps import Ctx, StepFailure, _expect

STEP = "provider_probe"
PROBE_MODULE = "agents.provider_probe"
CONTAINER_PYTHON = "/opt/conda/envs/myenv/bin/python"
#: How the backend container reaches the double; the probe reads ``/key`` there like on OpenRouter.
DOUBLE_HOST = "host.docker.internal"
#: ``agents.provider.OPENCODE_USER_AGENT``: the provider User-Agent the probe sends everywhere.
PROVIDER_USER_AGENT = "code4me-research/1.0"
#: What the double lists instead of the profile's model in the delisted run.
REPLACEMENT_MODEL = "e2e-probe-replacement-model"
CHECK_IDS = ("key_valid", "model_listed", "model_priced", "quota_headroom", "one_token_call")
#: The probe's stored claims and the checks each needs (``claims.py``, leg ``probe``; () = the whole leg).
CLAIM_CHECKS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("production.probe", ()),
    ("production.key_valid", ("key_valid",)),
    ("production.model_listed", ("model_listed", "model_priced")),
    ("production.quota_headroom", ("quota_headroom",)),
    ("production.one_token_call", ("one_token_call",)),
)
PRODUCTION_CLAIMS = tuple(claim_id for claim_id, _ in CLAIM_CHECKS)
EXEC_TIMEOUT_SECONDS = 240
_SHA = re.compile(r"[0-9a-f]{40}")

FREE_CHECKS = {"key_valid": "PASS", "model_listed": "PASS", "model_priced": "PASS", "quota_headroom": "PASS",
               "one_token_call": "NOT_ATTEMPTED"}
HEALTHY_CHECKS = {name: "PASS" for name in CHECK_IDS}
DELISTED_CHECKS = {"key_valid": "PASS", "model_listed": "FAIL", "model_priced": "PASS", "quota_headroom": "PASS",
                   "one_token_call": "NOT_ATTEMPTED"}
FREE_ROUTES = (("GET", "/v1/models"), ("GET", "/v1/key"))
HEALTHY_ROUTES = (("GET", "/v1/models"), ("GET", "/v1/key"), ("POST", "/v1/chat/completions"))
DELISTED_ROUTES = (("GET", "/v1/models"), ("GET", "/v1/key"))


def expected_claims(checks: Mapping[str, str], leg: str) -> Dict[str, str]:
    """The stored claim statuses a record with these checks and leg status must carry (``lanes.claim_status``)."""
    expected = {}
    for claim_id, needed in CLAIM_CHECKS:
        if not needed:
            expected[claim_id] = {"PASS": "PROVEN", "FAIL": "FAILED"}.get(leg, "NOT_RUN")
            continue
        values = [checks.get(name) for name in needed]
        expected[claim_id] = ("FAILED" if "FAIL" in values else
                              "PROVEN" if all(value == "PASS" for value in values) else "NOT_RUN")
    return expected


def build_identity(run_name: str) -> str:
    """A fake deployed commit for this run (40 hex), so the record's ``deployed`` is checked end to end."""
    return hashlib.sha1(f"code4me-e2e provider probe {run_name}".encode("utf-8")).hexdigest()


def probe_command(label: str, state_file: Optional[str], build: str) -> List[str]:
    """``docker compose exec`` arguments: the probe as the owner runs it, scoped to this run's connection.

    With a state file the probe may make its one-token call (``--allow-call``); without one it may not.
    """
    allow = ["--allow-call", "--state-file", state_file] if state_file else []
    return ["exec", "-T", "-e", f"CODE4ME_BUILD_SHA={build}", "backend", CONTAINER_PYTHON, "-m", PROBE_MODULE,
            "--json", *allow, "--connection", label, "--openrouter-host", DOUBLE_HOST]


def _pairs(mapping: Any, names: Sequence[str]) -> List[List[Any]]:
    """``[[name, value], ...]``: report details redact dict keys that contain "token"."""
    mapping = mapping if isinstance(mapping, Mapping) else {}
    return [[name, mapping.get(name)] for name in names]


def _model_entry(document: Mapping[str, Any], label: str, model: str) -> Tuple[Optional[Mapping[str, Any]], List[str]]:
    connections = document.get("connections") if isinstance(document.get("connections"), list) else []
    problems = []
    labels = [entry.get("label") for entry in connections if isinstance(entry, Mapping)]
    if labels != [label]:
        problems.append(f"the probe reported connections {labels}, expected exactly [{label!r}]")
        return None, problems
    entry = connections[0]
    models = [item.get("model") for item in entry.get("models") or [] if isinstance(item, Mapping)]
    if models != [model]:
        problems.append(f"the probe reported models {models} on {label!r}, expected [{model!r}]")
        return None, problems
    if entry.get("openrouter") is not True:
        problems.append("the probe did not read the double's /v1/key (openrouter is not true)")
    return entry["models"][0], problems


def judge(run: Mapping[str, Any], *, expected_exit: int, expected_checks: Mapping[str, str], label: str, model: str,
          build: str, chat_calls: int) -> List[str]:
    """What is wrong with one probe run's exit code and lane record (empty when nothing is)."""
    problems: List[str] = []
    if run.get("exit_code") != expected_exit:
        problems.append(f"the probe exited {run.get('exit_code')}, expected {expected_exit}")
    document = run.get("document")
    if not isinstance(document, Mapping):
        return problems + ["the probe printed no JSON lane record"]
    shape = (document.get("schema"), document.get("lane"), document.get("origin"))
    if shape != ("code4me-e2e-lane/1", "production", "production"):
        problems.append(f"the record is {shape}, expected ('code4me-e2e-lane/1', 'production', 'production')")
    deployed = document.get("deployed") if isinstance(document.get("deployed"), Mapping) else {}
    if deployed.get("code4me2-server") != build:
        problems.append(f"deployed code4me2-server is {deployed.get('code4me2-server')!r}, expected the "
                        f"CODE4ME_BUILD_SHA given ({build})")
    if document.get("scope") != {"connection_labels": [label]}:
        problems.append(f"the record's scope is {document.get('scope')!r}, expected "
                        f"{{'connection_labels': [{label!r}]}} (the probe ran with --connection)")
    legs = document.get("legs") if isinstance(document.get("legs"), list) else []
    leg = legs[0] if len(legs) == 1 and isinstance(legs[0], Mapping) else {}
    if leg.get("id") != "probe":
        problems.append("the record has no single leg 'probe'")
    expected_leg = "PASS" if all(value != "FAIL" for value in expected_checks.values()) else "FAIL"
    if leg.get("status") != expected_leg:
        problems.append(f"leg probe is {leg.get('status')}, expected {expected_leg} ({leg.get('reason')})")
    observed = leg.get("checks") if isinstance(leg.get("checks"), Mapping) else {}
    for name, expected in expected_checks.items():
        if observed.get(name) != expected:
            problems.append(f"check {name} is {observed.get(name)}, expected {expected}")
    claims = {item.get("id"): item.get("status") for item in document.get("claims") or [] if isinstance(item, Mapping)}
    if set(claims) != set(PRODUCTION_CLAIMS):
        problems.append(f"the record's claims are {sorted(claims)}, expected {list(PRODUCTION_CLAIMS)}")
    for claim_id, status in expected_claims(expected_checks, expected_leg).items():
        if claim_id in claims and claims[claim_id] != status:
            problems.append(f"stored claim {claim_id} is {claims[claim_id]}, expected {status}")
    made = (document.get("model") or {}).get("one_token_calls") if isinstance(document.get("model"), Mapping) else None
    if made != chat_calls:
        problems.append(f"the record says {made} one-token call(s), expected {chat_calls}")
    item, entry_problems = _model_entry(document, label, model)
    problems += entry_problems
    if item is not None and expected_checks.get("model_listed") == "FAIL":
        listed = item.get("listed") if isinstance(item.get("listed"), Mapping) else {}
        answers = item.get("answers") if isinstance(item.get("answers"), Mapping) else {}
        if listed.get("code") != "model_not_listed":
            problems.append(f"the delisted model's listed check says {listed.get('code')!r}, expected 'model_not_listed'")
        if answers.get("code") != "within_12_hours":
            problems.append(f"the second run's call check says {answers.get('code')!r}, expected 'within_12_hours' "
                            "(one call per 12 h)")
    return problems


def receipt_problems(receipts: Sequence[Mapping[str, Any]], expected: Sequence[Tuple[str, str]], *,
                     model: str) -> List[str]:
    """The double saw exactly the expected requests, each with the key and the provider User-Agent."""
    routes = [(item.get("method"), item.get("route")) for item in receipts]
    problems = [] if routes == list(expected) else [f"the double received {routes}, expected {list(expected)}"]
    for item in receipts:
        where = f"{item.get('method')} {item.get('route')}"
        if item.get("bearer_matches") is not True:
            problems.append(f"{where} did not carry the connection's key")
        if item.get("user_agent") != PROVIDER_USER_AGENT:
            problems.append(f"{where} sent User-Agent {item.get('user_agent')!r}, expected {PROVIDER_USER_AGENT!r}")
        if item.get("route") == "/v1/chat/completions" and (item.get("model") != model or item.get("stream")):
            problems.append(f"the one-token call asked for model {item.get('model')!r} stream={item.get('stream')}, "
                            f"expected {model!r} without streaming")
    return problems


def _summary(run: Mapping[str, Any]) -> Dict[str, Any]:
    document = run.get("document") if isinstance(run.get("document"), Mapping) else {}
    leg = (document.get("legs") or [{}])[0] if isinstance(document.get("legs"), list) else {}
    entry = next(iter(document.get("connections") or []), {}) if isinstance(document.get("connections"), list) else {}
    item = next(iter(entry.get("models") or []), {}) if isinstance(entry, Mapping) else {}
    return {
        "exit_code": run.get("exit_code"),
        "leg": leg.get("status") if isinstance(leg, Mapping) else None,
        "reason": leg.get("reason") if isinstance(leg, Mapping) else None,
        "checks": _pairs(leg.get("checks") if isinstance(leg, Mapping) else {}, CHECK_IDS),
        "claims": [[item_.get("id"), item_.get("status")] for item_ in document.get("claims") or []
                   if isinstance(item_, Mapping)],
        "deployed_server": (document.get("deployed") or {}).get("code4me2-server")
        if isinstance(document.get("deployed"), Mapping) else None,
        "model_results": [[key, (item.get(key) or {}).get("status"), (item.get(key) or {}).get("code")]
                          for key in ("listed", "priced", "allowance", "answers")] if isinstance(item, Mapping) else [],
        "stderr_tail": run.get("stderr_tail"),
    }


def _connection(ctx: Ctx, port: int) -> Mapping[str, Any]:
    """This run's connection, which must point at the double's port (no probe request can go elsewhere)."""
    listing = _expect(ctx.client("admin").get("/api/research/provider-connections"), (200,), STEP,
                      "listing the provider connections failed")
    connection = next((item for item in (listing or {}).get("connections", [])
                       if item.get("connection_id") == ctx.get("connection_id")), None) or {}
    expected = f"http://{DOUBLE_HOST}:{port}/v1"
    if connection.get("base_url") != expected or not connection.get("is_active") or not connection.get("label"):
        raise StepFailure("the run's provider connection does not point at this run's model double",
                          details={"expected_base_url": expected, "connection": {
                              key: connection.get(key) for key in ("connection_id", "label", "base_url", "is_active")}},
                          fix_hint="rerun from provider_connection so the connection names the double's port")
    return connection


def _health(ctx: Ctx) -> Dict[str, Any]:
    """P3: ``/api/health`` carries ``build`` (null unless the deployment sets CODE4ME_BUILD_SHA)."""
    response = ctx.client("anon").get("/api/health")
    payload = response.json if isinstance(response.json, dict) else {}
    build = payload.get("build", "missing")
    if response.status != 200 or "build" not in payload or not (build is None or (isinstance(build, str)
                                                                                   and _SHA.fullmatch(build))):
        raise StepFailure("/api/health does not report the build identity",
                          details={"http_status": response.status, "build": build},
                          fix_hint="backend/routers/__init__.py health(): build = CODE4ME_BUILD_SHA (40 hex) or null")
    return {"http_status": response.status, "build": build}


def run_probe(ctx: Ctx, label: str, state_file: Optional[str], build: str) -> Dict[str, Any]:
    """Run the probe once in the backend container; the record parsed, the output checked for the key."""
    secret = ctx.scenario.stack.stub_secret_value
    try:
        result = stack.compose(ctx.scenario, probe_command(label, state_file, build), timeout=EXEC_TIMEOUT_SECONDS)
    except (subprocess.SubprocessError, OSError, stack.StackError) as error:
        raise StepFailure(f"running the probe in the backend container failed: {type(error).__name__}",
                          fix_hint="the harness stack must be up (`python3 -m code4me_e2e stack up` with the "
                                   "scenario's overrides)") from None
    stdout, stderr = result.stdout or "", result.stderr or ""
    try:
        document = json.loads(stdout)
    except ValueError:
        document = None
    tail = stderr.strip().splitlines()[-5:]
    return {"exit_code": result.returncode, "document": document,
            "leaked_key": bool(secret) and (secret in stdout or secret in stderr),
            "stderr_tail": [line.replace(secret, "<redacted>") if secret else line for line in tail]}


def _remove_state(ctx: Ctx, state_file: str) -> None:
    try:
        stack.compose(ctx.scenario, ["exec", "-T", "backend", "rm", "-f", state_file, state_file + ".lock",
                                     state_file + ".tmp"], timeout=60)
    except (subprocess.SubprocessError, OSError, stack.StackError):
        pass  # the container is disposable


def provider_probe(ctx: Ctx) -> Dict[str, Any]:
    ctx.require("connection_id", "study_id")
    scenario = ctx.scenario
    model = scenario.agent.model
    port = ctx.ensure_stub()
    host = scenario.stack.stub_host
    label = str(_connection(ctx, port)["label"])
    health = _health(ctx)
    build = build_identity(ctx.run_dir.name)
    state_file = f"/tmp/code4me-provider-probe-{uuid.uuid4().hex}.json"
    assert ctx.stub is not None
    ctx.stub.stop()
    double = ModelDouble(token=f"E2E_PROBE_ANSWER_{uuid.uuid4().hex}", models=(model,),
                         expected_bearer=scenario.stack.stub_secret_value)
    runs: Dict[str, Dict[str, Any]] = {}
    receipts: Dict[str, List[Dict[str, Any]]] = {}

    def probe_once(name: str, with_state: bool) -> None:
        before = double.request_count()
        runs[name] = run_probe(ctx, label, state_file if with_state else None, build)
        receipts[name] = double.requests_since(before)

    try:
        double.start(port, host=host)
        probe_once("free", with_state=False)  # no --allow-call: no model call
        probe_once("healthy", with_state=True)
        double.set_models([REPLACEMENT_MODEL])
        probe_once("delisted", with_state=True)
    finally:
        double.stop()
        ctx.stub.start(port, host=host)
        _remove_state(ctx, state_file)

    problems: List[str] = []
    for name, expected_exit, checks, routes, calls in (
            ("free", 0, FREE_CHECKS, FREE_ROUTES, 0),
            ("healthy", 0, HEALTHY_CHECKS, HEALTHY_ROUTES, 1),
            ("delisted", 1, DELISTED_CHECKS, DELISTED_ROUTES, 0)):
        problems += [f"{name}: {text}" for text in judge(runs[name], expected_exit=expected_exit, expected_checks=checks,
                                                         label=label, model=model, build=build, chat_calls=calls)]
        problems += [f"{name}: {text}" for text in receipt_problems(receipts[name], routes, model=model)]
        if runs[name]["leaked_key"]:
            problems.append(f"{name}: the probe printed the connection's key")
    details: Dict[str, Any] = {
        "model": {"mode": "double", "provider_is_double": True},
        "connection_label": label,
        "probe_model": model,
        "health": health,
        "build": build,
    }
    for name in ("free", "healthy", "delisted"):
        details[name] = {**_summary(runs[name]), "double_received": [[item.get("method"), item.get("route")]
                                                                     for item in receipts[name]]}
    if problems:
        raise StepFailure(f"the production probe did not report the double's state correctly ({len(problems)} "
                          "problem(s))", details={**details, "problems": problems},
                          fix_hint="src/agents/provider_probe.py; the problems name the check, the record field or "
                                   "the request that differs")
    return details
