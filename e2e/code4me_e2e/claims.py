"""The claims catalogue: what the lanes prove, as plain data (read it top to bottom).

A claim is one plain sentence that a lane run either proves or does not:

* ``id``: stable, unique;
* ``statement``: one sentence;
* ``lane``: the lane the claim belongs to (``pr``, ``nightly``, ``candidate`` or
  ``production``); its leg runs in that lane (and in every wider one);
* ``leg``: whose report proves it (see ``lanes.LEGS``);
* ``checks``: the check ids of that leg's report that must ALL be ``PASS``: the chain
  report's assertion names, the workflow's step ids (backend and the other layers, plus
  ``layer.<name>``), the release-train lint's check ids, the production probe's check
  ids. ``WHOLE_LEG`` (empty) means the leg's own status must be ``PASS``: every leg has
  one such claim, so a failing check that no other claim names still fails a level;
* ``ttl_hours``: ``None`` means valid only for the exact tree that was tested; a number
  means the proof also expires that many hours after the run finished;
* ``levels``: the verdict levels whose own check needs the claim. Levels are nested
  (``CANDIDATE_READY`` needs ``LOCAL_GREEN``, ``PRODUCTION_VERIFIED`` needs
  ``CANDIDATE_READY``); a claim lists every level that must prove it with that
  level's evidence rule, so a commit-gate claim lists ``local`` AND ``candidate``
  (``candidate`` accepts only CI evidence for the exact commits);
* ``requires_step`` / ``arrives_with``: a claim on a workflow step that this checkout
  does not register yet is pending: listed under not proven with ``arrives_with`` and
  required by no level until the step exists. A leg that is not in this checkout yet
  (``lanes.Leg.arrives_with``) makes all its claims pending the same way;
* ``ide_version``: a claim on a leg that runs the IDE (:data:`IDE_LEGS`) exists once per
  IDE version the UI layer launches (``<id>@<version>``, :func:`per_ide_version`), and only
  a lane record of that version (its ``ide_version``) speaks about it: a run on 2026.2.2
  never proves, fails or blocks a 2026.3.2 claim, and the reverse.

Only the candidate lane's record counts for the candidate level, and its ``gates`` leg
records the candidate workflow's jobs that run before it (the Windows chain, the online
release-train check): a candidate record without them, or with one failed, proves no
``candidate.*`` claim.

Every check id named here is one a leg really emits: ``tests/test_claims.py`` reads the
real reports under ``tests/fixtures/reports/`` and fails on a check none of them contains
(the production probe's ids are issue 07's, read from its module; the IDE-layer steps'
fixture is reduced from issue 21's real step runs by ``lanes.ide_step_checks``). What no automated check
proves is listed in :data:`MANUAL` and :data:`NO_LANE_PROVES` and printed with every verdict.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Optional, Tuple

#: Lanes a claim can belong to.
CLAIM_LANES: Tuple[str, ...] = ("pr", "nightly", "candidate", "production")

#: Verdict levels, lowest first.
LEVELS: Tuple[str, ...] = ("local", "candidate", "production")

#: ``checks`` value meaning "the leg as a whole must PASS".
WHOLE_LEG: Tuple[str, ...] = ()

COMMIT_GATE = ("local", "candidate")
CANDIDATE = ("candidate",)
PRODUCTION = ("production",)

#: The IDE versions the UI layer launches (``ui.SUPPORTED_IDE_VERSIONS``; tests/test_claims.py keeps them equal).
IDE_VERSIONS: Tuple[str, ...] = ("2026.2.2", "2026.3.2")
#: The legs that run the real IDE: their claims are made per IDE version.
IDE_LEGS: Tuple[str, ...] = ("ui", "ide_steps")


@dataclass(frozen=True)
class Claim:
    id: str
    statement: str
    lane: str
    leg: str
    checks: Tuple[str, ...]
    ttl_hours: Optional[float]
    levels: Tuple[str, ...]
    #: A workflow step (``steps.STEP_ORDER``) the claim needs; while it is not registered the claim is pending.
    requires_step: Optional[str] = None
    #: Why a pending claim cannot be proven yet (shown under not proven).
    arrives_with: str = ""
    #: The IDE version a claim on an IDE leg is about (None: any run of its leg proves it).
    ide_version: Optional[str] = None


def per_ide_version(*claims: Claim) -> Tuple[Claim, ...]:
    """Each claim once per IDE version: ``<id>@<version>``, its statement naming the version."""
    return tuple(replace(claim, id=f"{claim.id}@{version}", ide_version=version,
                         statement=f"{claim.statement.rstrip('.')} on IntelliJ IDEA {version}.")
                 for claim in claims for version in IDE_VERSIONS)


def scenario_checks(scenarios: Tuple[str, ...], names: Tuple[str, ...]) -> Tuple[str, ...]:
    """The chain's ``scenario.<id>.<check>`` names (``chain/scenarios.py``), scenario by scenario."""
    return tuple(f"scenario.{scenario}.{name}" for scenario in scenarios for name in names)


#: The chain's scenario chats (``chain/scenarios.py`` EXPECTATIONS), by what they exercise.
TOOL_LOOP_SCENARIOS = ("verify-first-single-answer", "malformed-tool-arguments", "parallel-tool-calls")
PROVIDER_ERROR_SCENARIOS = ("provider-429-then-ok", "provider-5xx-burst", "provider-402-quota", "provider-403-refused",
                            "provider-404-model-gone", "provider-malformed-body")
MODEL_OUTPUT_SCENARIOS = ("truncated-length", "reasoning-fields")
EDGE_SCENARIOS = ("edge-524-timeout", "edge-502-burst", "edge-drop-response")
ALL_SCENARIOS = ("verify-first-single-answer", "provider-429-then-ok", "provider-5xx-burst", "provider-402-quota",
                 "provider-403-refused", "provider-404-model-gone", "truncated-length", "reasoning-fields",
                 "malformed-tool-arguments", "parallel-tool-calls", "provider-malformed-body", "edge-524-timeout",
                 "edge-502-burst", "edge-drop-response")
#: What every chat gets (``chain/scenarios.py`` invariants, plus the proxy's drop counter).
CHAT_INVARIANTS = ("single_answer", "tool_results", "bound", "no_raw_markup", "spool_events_bind", "nothing_dropped")


CLAIMS: Tuple[Claim, ...] = (
    # --- pr lane: the commit gate -------------------------------------------------------

    # harness_tests: the harness's own unit tests.
    Claim("harness.unit_tests",
          "The harness's own unit tests pass without Docker, an IDE or a network provider.",
          lane="pr", leg="harness_tests", checks=WHOLE_LEG, ttl_hours=None, levels=COMMIT_GATE),

    # release_train: the release-train lint (code4me_e2e/release_train.py CHECKS, offline).
    Claim("release_train.pins",
          "Every source that repeats a pin of release-train.json (the runtime tag, the minimum plugin version, the "
          "managed and spool protocol versions, the runtime release repository, the IDE, Goose and Python versions) "
          "agrees with it.",
          lane="pr", leg="release_train", checks=WHOLE_LEG, ttl_hours=None, levels=COMMIT_GATE),
    Claim("release_train.versions",
          "The release-train file is valid, and the published runtime tag and the minimum plugin version agree with "
          "every source that repeats them.",
          lane="pr", leg="release_train", checks=("train_file", "runtime_tag", "min_plugin_version"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("release_train.protocols",
          "Server and plugin agree on the managed and spool protocol versions and on the runtime release repository.",
          lane="pr", leg="release_train",
          checks=("managed_protocol.server", "managed_protocol.plugin", "spool_protocol.server",
                  "spool_protocol.plugin", "runtime_repository.server", "runtime_repository.plugin"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("release_train.toolchain",
          "The IDE, Goose and Python versions the builds and tests use agree with the release-train file.",
          lane="pr", leg="release_train",
          checks=("goose", "ide.names_agree", "ide.system_name", "ide.platform_version", "python.runtime",
                  "python.proxy"),
          ttl_hours=None, levels=COMMIT_GATE),

    # chain: the packaged proxy and the managed runtime built from this tree (chain/driver.py assertions).
    Claim("chain.passes",
          "Every chat through the packaged proxy and the managed runtime built from this tree passes every chain "
          "assertion on this host.",
          lane="pr", leg="chain", checks=WHOLE_LEG, ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.acp_session",
          "The packaged proxy starts the managed runtime and answers ACP initialize and session/new.",
          lane="pr", leg="chain", checks=("initialize.ok", "session.created"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.tools",
          "The agent lists, reads, edits and writes files and runs git through the proxy.",
          lane="pr", leg="chain",
          checks=("tool.list_files", "tool.read_file", "tool.edit_file", "tool.write_file", "tool.git_version"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.answer",
          "The model double's final answer reaches the ACP client and the turn ends normally.",
          lane="pr", leg="chain", checks=("answer.stop_reason", "answer.token"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.telemetry",
          "Every telemetry event of the chat reaches the IDE spool, including the required ACP events.",
          lane="pr", leg="chain",
          checks=("telemetry.capability_header", "telemetry.spool_accepts_every_event",
                  "telemetry.agent_run_id", "telemetry.required_events"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.shutdown",
          "Closing stdin ends the proxy and the agent, and killing the proxy leaves no agent or tool process.",
          lane="pr", leg="chain", checks=("end.graceful_exit", "end.graceful_telemetry", "end.hard_kill"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.install_untouched",
          "Neither the runtime nor the proxy install directory is written to during the chats.",
          lane="pr", leg="chain", checks=("roots.runtime_unchanged", "roots.proxy_unchanged"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.tool_loop",
          "Scripted tool loops from the model double (the tools chat, two parallel calls, a call with broken "
          "arguments, a verify-first note) end with exactly one answer and every tool call answered.",
          lane="pr", leg="chain",
          checks=("chat.tools.single_answer", "chat.tools.tool_results", "chat.tools.bound", "chat.tools.no_raw_markup")
          + scenario_checks(("verify-first-single-answer",), ("outcome", "single_answer", "tool_verdicts"))
          + scenario_checks(("malformed-tool-arguments",), ("outcome", "tool_results", "model_requests"))
          + scenario_checks(("parallel-tool-calls",), ("outcome", "tool_results", "tool_verdicts")),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.provider_errors",
          "Provider errors reach the participant as the runtime's own pinned message, retried only where the runtime "
          "retries them, never as a raw provider body, and a refused request or a model that is gone never asks to be "
          "resent.",
          lane="pr", leg="chain",
          # Since issue 20 the 404 and the unreadable body pin the fixed behaviour (F4, F6 closed): their outcome
          # checks and their hard no_futile_resend_advice / no_rejected_wording checks.
          checks=scenario_checks(PROVIDER_ERROR_SCENARIOS, ("model_requests", "outcome", "stop_reason", "no_raw_markup"))
          + scenario_checks(("provider-402-quota", "provider-403-refused", "provider-404-model-gone"),
                            ("no_futile_resend_advice",))
          + ("scenario.provider-malformed-body.no_rejected_wording",),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.model_output",
          "An answer cut at the token limit is shown as it came with stop reason max_tokens, and the model's reasoning "
          "never appears in the answer.",
          lane="pr", leg="chain",
          checks=scenario_checks(("truncated-length",), ("outcome", "stop_reason"))
          + scenario_checks(("reasoning-fields",), ("outcome", "reasoning_hidden")),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.edge_faults",
          "Behind a Cloudflare-like edge the runtime is never refused for its User-Agent, every model call passes the "
          "edge, a 524 is shown and not retried, the edge's own 502s are retried, and a response lost on the way back "
          "is retried and its answer shown once.",
          lane="pr", leg="chain",
          # F5 closed by issue 20: edge-drop-response's outcome, model_requests and edge_path pin the retry, and its
          # hard lost_response_handled check that no raw exception text is shown.
          checks=("edge.ua_block_armed", "edge.runtime_not_blocked", "chat.tools.edge_path")
          + scenario_checks(EDGE_SCENARIOS, ("model_requests", "outcome", "edge_path"))
          + ("scenario.edge-524-timeout.origin_completed", "scenario.edge-drop-response.lost_response_handled"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("chain.scenario_invariants",
          "Every scenario chat ends with exactly one answer or error inside its bound, answers every tool call, shows "
          "no raw page or provider body, and loses no telemetry event.",
          lane="pr", leg="chain",
          checks=scenario_checks(ALL_SCENARIOS, CHAT_INVARIANTS)
          + ("telemetry.nothing_dropped_scenarios", "scenarios.session3.graceful_exit"),
          ttl_hours=None, levels=COMMIT_GATE),

    # backend: the HTTP workflow on a disposable stack (step ids of code4me_e2e/steps.py STEP_ORDER).
    Claim("backend.workflow",
          "Every HTTP workflow step from doctor to revoke passes against a disposable stack built from this tree.",
          lane="pr", leg="backend", checks=WHOLE_LEG, ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.release_import",
          "The producer-built agent release imports, qualifies and can be pinned in a profile.",
          lane="pr", leg="backend", checks=("register_release", "qualify_release", "create_profile"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.enrollment",
          "A participant joins a study through the website consent API and verifies the signed bootstrap.",
          lane="pr", leg="backend", checks=("join_code", "plugin_join", "bootstrap"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.relay",
          "The managed relay mints an ACP grant and relays one inference turn to the model double.",
          lane="pr", leg="backend", checks=("acp_prepare", "send_message"), ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.relay_tool_loop",
          "The real relay, policy, metering and Postgres carry a multi-step tool loop with parallel calls, settle each "
          "turn at the connection's price and refuse a tool outside the run policy before the provider.",
          lane="pr", leg="backend", checks=("relay_tool_loop",), ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.relay_provider_errors",
          "The real relay answers and charges every provider error body and a dead provider exactly as the pinned "
          "table says, and never shows the provider key or address or leaves a hold open.",
          lane="pr", leg="backend", checks=("relay_provider_errors",), ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.model_mode",
          "Every relay call of the backend workflow reached this run's local model double (the run's provider "
          "connection names it and each call left exactly one receipt there), so no model request left the machine.",
          lane="pr", leg="backend", checks=("provider_connection", "relay_tool_loop", "relay_provider_errors"),
          ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.provider_probe",
          "The production probe, run in the backend container against the model double, detects a delisted model "
          "and makes no model call without permission.",
          lane="pr", leg="backend", checks=("provider_probe",), ttl_hours=None, levels=COMMIT_GATE,
          requires_step="provider_probe",
          arrives_with="arrives with the production probe's harness step (issue 07)"),
    Claim("backend.telemetry",
          "A canonical telemetry batch is accepted and stored in Postgres.",
          lane="pr", leg="backend", checks=("telemetry", "verify"), ttl_hours=None, levels=COMMIT_GATE),
    Claim("backend.revocation",
          "Revoking the enrollment refuses further bootstrap access.",
          lane="pr", leg="backend", checks=("revoke",), ttl_hours=None, levels=COMMIT_GATE),

    # --- nightly lane: needed for a candidate (one full gate, suite.run layer all) ---------
    Claim("plugin.fixture",
          "The plugin's own Kotlin code passes its live IntelliJ fixture against this backend.",
          lane="nightly", leg="plugin", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
    Claim("browser.suite",
          "The website suite runs its exact browser check inventory and the persisted read models match.",
          lane="nightly", leg="browser", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
    Claim("agents.real",
          "Real Goose and Codex agents complete an ACP turn against the local provider.",
          lane="nightly", leg="agents", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
    *per_ide_version(Claim(
        "ui.ide",
        "A real IntelliJ sandbox signs in, discovers the enrollment, registers ACP and gets one model answer.",
        lane="nightly", leg="ui", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE)),
    # faults: exactly-once telemetry delivery under injected faults, against the real backend with no IDE
    # (code4me_e2e/faults.py, `--layer faults`: the workflow up to bootstrap, then the three steps below; the
    # uploads replay the plugin's SpoolUploader wire protocol through the fault proxy). Its own leg in the long
    # lanes, after the full gate (the faults layer is not part of `all`).
    Claim("faults.telemetry",
          "Every step of the faults layer passes against a disposable stack built from this tree.",
          lane="nightly", leg="faults", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
    Claim("faults.lost_response",
          "A telemetry batch the backend committed whose response was lost on the way back is retried with the same "
          "batch id and stored exactly once, with one receipt.",
          lane="nightly", leg="faults", checks=("fault_lost_ack",), ttl_hours=None, levels=CANDIDATE),
    Claim("faults.gateway_errors",
          "Telemetry uploads answered 524, 524, 502 and 503 in front of the backend are retried until it answers, and "
          "every event is stored exactly once with one receipt per batch.",
          lane="nightly", leg="faults", checks=("fault_gateway_errors",), ttl_hours=None, levels=CANDIDATE),
    Claim("faults.offline_then_online",
          "Telemetry recorded while the network is offline is uploaded once it is back, and every event is stored "
          "exactly once with one receipt per batch.",
          lane="nightly", leg="faults", checks=("fault_offline_then_online",), ttl_hours=None, levels=CANDIDATE),

    # ide_steps: the IDE-layer steps (code4me_e2e/ide_steps.py, recorded as `ide:<name>`), run by the long lanes'
    # ide_steps leg (lanes.run_ide_steps: one sandbox IDE per group of steps, the plugin's UI-test switches set).
    # A BLOCKED step (parallel_chats without a Goose/Codex research entry) fails no claim and proves none.
    *per_ide_version(
        Claim("ide_steps.all",
              "Every IDE-layer telemetry fault and parallel-chat step passes in the real IntelliJ sandbox.",
              lane="nightly", leg="ide_steps", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
        Claim("ide_steps.parallel_chats",
              "Two managed chats and one Goose or Codex chat prompted at the same moment each store their own complete "
              "telemetry, nothing mixed between chats and no event stored twice.",
              lane="nightly", leg="ide_steps", checks=("ide:parallel_chats",), ttl_hours=None, levels=CANDIDATE),
        Claim("ide_steps.parallel_chats_managed",
              "Two managed chats prompted at the same moment store their own complete telemetry, nothing mixed and "
              "nothing stored twice, twenty times in a row.",
              lane="nightly", leg="ide_steps", checks=("ide:parallel_chats.managed",), ttl_hours=None,
              levels=CANDIDATE),
        Claim("ide_steps.sigkill_upload",
              "Killing the IDE while a telemetry upload is in flight loses and duplicates no spooled event once the IDE "
              "is restarted and signed in again.",
              lane="nightly", leg="ide_steps", checks=("ide:fault_sigkill_upload",), ttl_hours=None, levels=CANDIDATE),
        Claim("ide_steps.sigkill_compaction",
              "Killing the IDE during a spool compaction loses and duplicates no spooled event once the IDE is restarted "
              "and signed in again.",
              lane="nightly", leg="ide_steps", checks=("ide:fault_sigkill_compaction",), ttl_hours=None,
              levels=CANDIDATE),
        Claim("ide_steps.capability_expiry",
              "Telemetry spooled while the IDE slept past its session capability is uploaded exactly once after the "
              "capability rotates.",
              lane="nightly", leg="ide_steps", checks=("ide:fault_capability_expiry",), ttl_hours=None,
              levels=CANDIDATE),
        Claim("ide_steps.login_expiry",
              "Telemetry recorded after the login expired waits in the spool and is uploaded exactly once after the "
              "participant signs in again.",
              lane="nightly", leg="ide_steps", checks=("ide:fault_login_expiry",), ttl_hours=None, levels=CANDIDATE),
        Claim("ide_steps.spool_quota",
              "A spool that passes its quota while offline shows the quota indicator and drops nothing that no proxy "
              "drop counter accounts for.",
              lane="nightly", leg="ide_steps", checks=("ide:fault_spool_quota",), ttl_hours=None, levels=CANDIDATE),
    ),

    # --- candidate lane: the candidate workflow's gates (lanes.run_gates, from --gate) ---------
    Claim("candidate.gates",
          "Every job the candidate workflow runs before the candidate lane passed for exactly this commit pair.",
          lane="candidate", leg="gates", checks=WHOLE_LEG, ttl_hours=None, levels=CANDIDATE),
    Claim("candidate.windows_chain",
          "The Windows chain (windows-chain.yml: real Smart App Control or the pinned-wheels policy, arm64 and x64) "
          "passed for exactly this commit pair.",
          lane="candidate", leg="gates", checks=("windows_chain",), ttl_hours=None, levels=CANDIDATE),
    Claim("candidate.release_train_online",
          "The online release-train check found the pinned runtime tag published with its manifest.",
          lane="candidate", leg="gates", checks=("release_train_online",), ttl_hours=None, levels=CANDIDATE),

    # --- production: the probe output of issue 07 (src/agents/provider_probe.py; the owner runs it against
    # production). Its record carries a stored claim for each id below, computed from the checks it names;
    # readiness counts a claim only when that stored status and the recomputation from these checks agree, so
    # model_priced (the probe stores no claim of its own for it) is required through production.model_listed.
    Claim("production.probe",
          "The production probe passed against the deployed commit pair.",
          lane="production", leg="probe", checks=WHOLE_LEG, ttl_hours=12, levels=PRODUCTION),
    Claim("production.key_valid",
          "Every production provider connection's key is valid.",
          lane="production", leg="probe", checks=("key_valid",), ttl_hours=12, levels=PRODUCTION),
    Claim("production.model_listed",
          "Every production model the studies pin is still listed by its provider and has a price row.",
          lane="production", leg="probe", checks=("model_listed", "model_priced"), ttl_hours=12, levels=PRODUCTION),
    Claim("production.quota_headroom",
          "Every production connection has quota headroom.",
          lane="production", leg="probe", checks=("quota_headroom",), ttl_hours=12, levels=PRODUCTION),
    Claim("production.one_token_call",
          "One one-token model call per production connection succeeded.",
          lane="production", leg="probe", checks=("one_token_call",), ttl_hours=12, levels=PRODUCTION),
    # Pending until a released runtime carries --probe-backend and readiness reads its output (lanes.LEGS).
    Claim("production.runtime_through_edge",
          "The released runtime gets through the production edge.",
          lane="production", leg="edge_probe", checks=WHOLE_LEG, ttl_hours=12, levels=PRODUCTION),
)


#: Checked by hand only, required by no level, printed under not proven with every verdict:
#: ``(slug, statement, why)``. The owner accepts a dated manual check before a plugin release (issue 11, G10).
MANUAL: Tuple[Tuple[str, str, str], ...] = (
    ("ai_assistant_chat", "A chat started by the real AI Assistant works.",
     "no automated proof yet (issue 08: captured AI Assistant frames replayed in the chain test); the owner "
     "accepts a dated manual check, required only before a plugin release"),
)

#: What no lane proves, whatever the verdict (printed with every verdict).
NO_LANE_PROVES: Tuple[Tuple[str, str], ...] = (
    ("production_model_behaviour", "The production model's behaviour beyond one token."),
    ("study_scale_load", "Load at study scale."),
    ("cloudflare_residential_networks", "Cloudflare's behaviour toward residential networks."),
    ("real_laptop_sleep", "Real laptop sleep and wake."),
    ("participant_machines", "Participant machines beyond Smart App Control."),
)
