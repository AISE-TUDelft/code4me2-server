"""Exactly-once delivery under faults, at the layers that need no IDE (issue 11).

Each step drives the real backend of the e2e stack through a
:class:`~code4me_e2e.fault_proxy.FaultProxy`, with
:class:`~code4me_e2e.spool_replay.ReplayUploader` sending batches exactly the
way the IDE's spool uploader does. The research session, enrollment and
session capability come from the workflow's ``bootstrap`` step. Every step ends
the same way: the ``research_event`` rows of the step's own emitter are exactly
the events it sent (count equal, no duplicate event id) and every batch id has
at most one receipt.

The steps are opt-in: they run in ``--layer faults`` (bootstrap prefix + these
steps) or with ``run --only``; the default gate never runs them.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from . import stack
from .fault_proxy import FaultProxy, Rule
from .spool_replay import BATCHES_PATH, ReplayUploader
from .steps import STEP_ORDER, Ctx, StepFailure

#: Fault steps in the order ``--layer faults`` runs them.
FAULT_STEP_ORDER: List[str] = [
    "fault_lost_ack",
    "fault_gateway_errors",
    "fault_offline_then_online",
]

FAULT_STEP_DESCRIPTIONS = {
    "fault_lost_ack": "issue 11 scenario 1: the server commits a batch, the response is lost, the same batch is retried",
    "fault_gateway_errors": "issue 11 scenario 2: 524, 524, 502, 503 for the uploads, then recovery",
    "fault_offline_then_online": "issue 11 scenario 7: offline while activity continues, then online and drained",
}

#: What ``--layer faults`` runs: the workflow up to ``bootstrap``, then the faults.
FAULT_LAYER_STEPS: List[str] = STEP_ORDER[: STEP_ORDER.index("bootstrap") + 1] + FAULT_STEP_ORDER


def _events(ctx: Ctx, emitter: str, count: int, *, start: int = 1) -> List[Dict[str, Any]]:
    """Metadata-only IDE events as the plugin's collector puts them in the spool."""
    base = datetime.now(timezone.utc)
    return [{
        "event_id": str(uuid.uuid4()),
        "schema_version": "1",
        "event_type": "ide.document.changed",
        "source": "ide",
        "study_id": ctx.get("study_id"),
        "enrollment_id": ctx.get("enrollment_id"),
        "research_session_id": ctx.get("research_session_id"),
        "agent_run_id": None,
        "occurred_at": (base + timedelta(milliseconds=sequence)).isoformat(),
        "monotonic_ns": None,
        "emitter_id": emitter,
        "emitter_sequence": sequence,
        "correlations": {},
        "lifecycle_state": None,
        # SYSTEM-class only: the e2e study allows STRUCTURAL/METRICS, so the
        # plugin would hash (and the server reject unhashed) code metadata.
        "payload": {"count": 1},
        "metrics": {},
        "privacy": {},
        "provenance": {"source": "ide", "normalizer_version": "e2e-fault-v1", "fidelity": "normalized"},
        "coverage": {"state": "AVAILABLE"},
        "unknown_event_type": None,
        "unknown_source": None,
        "unknown_lifecycle_state": None,
    } for sequence in range(start, start + count)]


def _uploader(ctx: Ctx, proxy: FaultProxy, label: str) -> ReplayUploader:
    return ReplayUploader(base_url=proxy.url, capability=ctx.get("session_capability"),
                          client_instance_id=f"code4me-e2e-{label}",
                          timeout_seconds=float(ctx.scenario.timeouts.step_seconds))


def _emitter(label: str) -> str:
    return f"ide:e2e-fault-{label}-{uuid.uuid4().hex[:12]}"


def _stored_ids(ctx: Ctx, emitter: str) -> List[str]:
    rows = stack.psql(ctx.scenario, "SELECT event_id FROM research_event WHERE emitter_id = '"
                      + emitter.replace("'", "''") + "' ORDER BY event_id;")
    return [line.strip() for line in rows.splitlines() if line.strip()]


def _receipts(ctx: Ctx, batch_ids: List[str]) -> Dict[str, int]:
    if not batch_ids:
        return {}
    quoted = ",".join("'" + item.replace("'", "''") + "'" for item in sorted(set(batch_ids)))
    rows = stack.psql(ctx.scenario, "SELECT batch_id, count(*) FROM telemetry_batch_receipt "
                      f"WHERE batch_id IN ({quoted}) GROUP BY batch_id ORDER BY batch_id;")
    return {line.split("|")[0]: int(line.split("|")[1]) for line in rows.splitlines() if "|" in line}


def exactly_once(stored_ids: List[str], sent_ids: List[str]) -> Dict[str, Any]:
    """The pass rule every fault step ends with (pure, unit-tested)."""
    duplicates = sorted({item for item in stored_ids if stored_ids.count(item) > 1})
    missing = sorted(set(sent_ids) - set(stored_ids))
    unexpected = sorted(set(stored_ids) - set(sent_ids))
    return {
        "sent": len(sent_ids),
        "stored": len(stored_ids),
        "duplicates": duplicates,
        "missing": missing,
        "unexpected": unexpected,
        "exactly_once": len(stored_ids) == len(sent_ids) and not (duplicates or missing or unexpected),
    }


def _finish(ctx: Ctx, uploader: ReplayUploader, proxy: FaultProxy, emitter: str,
            sent: List[Dict[str, Any]], extra: Dict[str, Any]) -> Dict[str, Any]:
    sent_ids = [event["event_id"] for event in sent]
    check = exactly_once(_stored_ids(ctx, emitter), sent_ids)
    batch_ids = [item.batch_id for item in uploader.passes if item.batch_id]
    receipts = _receipts(ctx, batch_ids)
    details = {
        **extra,
        **check,
        "pending_after": len(uploader.pending),
        "rejected": len(uploader.rejected_ids),
        "passes": [item.to_dict() for item in uploader.passes],
        "proxy": proxy.counts(path_prefix=BATCHES_PATH),
        "receipts_per_batch": receipts,
    }
    if uploader.pending or uploader.rejected_ids or uploader.revoked:
        raise StepFailure("the uploader did not drain cleanly", details=details)
    if not check["exactly_once"]:
        raise StepFailure("research_event does not hold every sent event exactly once", details=details)
    if any(count != 1 for count in receipts.values()):
        raise StepFailure("a batch id has more than one receipt", details=details)
    return details


def step_fault_lost_ack(ctx: Ctx) -> Dict[str, Any]:
    """Scenario 1: committed, response lost, the identical batch is retried."""
    ctx.require("study_id", "enrollment_id", "research_session_id", "session_capability")
    emitter = _emitter("lost-ack")
    sent = _events(ctx, emitter, 12)
    with FaultProxy(ctx.scenario.base_url).start() as proxy:
        proxy.add(Rule("drop_response", path_prefix=BATCHES_PATH, count=1))
        uploader = _uploader(ctx, proxy, "lost-ack")
        for event in sent:
            uploader.append(event)
        uploader.drain()
        first, retry = (uploader.passes + [None, None])[:2]
        if first is None or retry is None or first.batch_id != retry.batch_id:
            raise StepFailure("the retry after a lost acknowledgement must reuse the batch id",
                              details={"passes": [item.to_dict() for item in uploader.passes]})
        return _finish(ctx, uploader, proxy, emitter, sent,
                       {"committed_before_loss": proxy.log[0].upstream_status,
                        "retry_batch_id_reused": True})


def step_fault_gateway_errors(ctx: Ctx) -> Dict[str, Any]:
    """Scenario 2: 524/524/502/503 for four uploads, then the backend answers."""
    ctx.require("study_id", "enrollment_id", "research_session_id", "session_capability")
    emitter = _emitter("gateway")
    sent = _events(ctx, emitter, 150)  # two batches (100 + 50)
    with FaultProxy(ctx.scenario.base_url).start() as proxy:
        for status in (524, 524, 502, 503):
            proxy.add(Rule("status", status=status, path_prefix=BATCHES_PATH, count=1))
        uploader = _uploader(ctx, proxy, "gateway")
        for event in sent:
            uploader.append(event)
        uploader.drain()
        statuses = [item.http_status for item in uploader.passes]
        if statuses[:4] != [524, 524, 502, 503]:
            raise StepFailure("the gateway errors did not reach the uploader in order",
                              details={"statuses": statuses})
        return _finish(ctx, uploader, proxy, emitter, sent, {"statuses": statuses})


def step_fault_offline_then_online(ctx: Ctx) -> Dict[str, Any]:
    """Scenario 7: offline while activity continues, then online; everything drains."""
    ctx.require("study_id", "enrollment_id", "research_session_id", "session_capability")
    emitter = _emitter("offline")
    offline_seconds = 3.0
    sent: List[Dict[str, Any]] = []
    with FaultProxy(ctx.scenario.base_url).start() as proxy:
        uploader = _uploader(ctx, proxy, "offline")
        proxy.add(Rule("offline", for_seconds=offline_seconds))
        started = time.monotonic()
        # "An hour of activity", compressed: a burst of edits every 0.2 s while
        # the uploader keeps trying (and failing) on its own schedule.
        while time.monotonic() - started < offline_seconds:
            burst = _events(ctx, emitter, 25, start=len(sent) + 1)
            sent.extend(burst)
            for event in burst:
                uploader.append(event)
            uploader.upload_once()
            time.sleep(0.2)
        offline_passes = len(uploader.passes)
        if any(item.acknowledged for item in uploader.passes):
            raise StepFailure("an upload succeeded while the network was offline",
                              details={"passes": [item.to_dict() for item in uploader.passes]})
        time.sleep(max(0.0, offline_seconds - (time.monotonic() - started)) + 0.1)
        uploader.drain(max_passes=50)
        return _finish(ctx, uploader, proxy, emitter, sent,
                       {"offline_seconds": offline_seconds, "offline_passes": offline_passes})


FAULT_STEPS = {
    "fault_lost_ack": step_fault_lost_ack,
    "fault_gateway_errors": step_fault_gateway_errors,
    "fault_offline_then_online": step_fault_offline_then_online,
}
