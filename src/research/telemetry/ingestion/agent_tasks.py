"""Ensure acknowledged ACP-proxied runs have one linkable ``agent_task``.

Dashboards join ``research_event.agent_run_id`` to ``agent_task.external_run_id``
and scope ownership by ``owner_user_id``. A research-telemetry event carries a
proxy-stamped run id but no task, so the run would be invisible; this module
ensures one task per acknowledged non-null run id, idempotently. Attribution and
ownership come from the stored rows, never the client payload, and the run's
unresolvable profile is stored as non-secret placeholders.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from database import crud
from database.research_schemas import ResearchEnrollment, ResearchEvent
from research.participants import identity as identity_store

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .models import TelemetryBatchAckV1, TelemetryBatchRequestV1

__all__ = ["ensure_agent_tasks_for_ack"]

logger = logging.getLogger(__name__)

ACP_TASK_SOURCE = "research-acp"

#: The plugin mirrors the end of a native agent run as this canonical event; an
#: acknowledged one means the run's task can be finalized.
RUN_COMPLETED_EVENT_TYPE = "agent.run.completed"

PLACEHOLDER_PROFILE = {
    "agent_profile": "acp-external",
    "model": "",
    "approval_policy": "unknown",
    "tools_json": "[]",
    "framework_version": "acp-external",
}


def _acknowledged_run_events(
    payload: TelemetryBatchRequestV1, ack: TelemetryBatchAckV1
) -> dict[str, list]:
    """Group the accepted/duplicate payload events by non-null run id."""
    by_id: dict = {}
    for event in payload.events:
        by_id.setdefault(event.event_id, event)
    grouped: dict[str, list] = {}
    seen: set = set()
    for entry in (*ack.accepted, *ack.duplicate):
        event = by_id.get(entry.event_id)
        if entry.event_id in seen or event is None or not event.agent_run_id:
            continue
        seen.add(entry.event_id)
        grouped.setdefault(event.agent_run_id, []).append(event)
    return grouped


def ensure_agent_tasks_for_ack(
    db: Session,
    payload: TelemetryBatchRequestV1,
    ack: TelemetryBatchAckV1,
    *,
    before_create: Callable[[uuid.UUID], None] = lambda account_id: None,
) -> list:
    """Ensure one linkable ``agent_task`` exists per acknowledged run id.

    ``before_create(account_id)`` runs before a task is created for an account;
    the router uses it to lock the account against a concurrent erasure. The
    enrollment is then read again, because an erasure that committed meanwhile
    has removed it and its run must not get a task.
    """
    grouped = _acknowledged_run_events(payload, ack)
    if not grouped:
        return []
    # Fast path ONLY for already-linked runs carrying ordinary (non-completion)
    # events. Never finalize a task from the request payload alone: receipt
    # replays echo stored ACKs without re-validating newly submitted payloads,
    # so both task creation and finalization must verify stored ResearchEvent
    # rows, retention state, enrollment, and participant ownership.
    needs_db_verify: dict[str, list] = {}
    existing_by_run: dict[str, object] = {}
    for run_id, events in grouped.items():
        existing = crud.get_agent_task_by_external_run_id(db, run_id)
        has_completion = any(
            getattr(event, "event_type", None) == RUN_COMPLETED_EVENT_TYPE
            for event in events
        )
        if existing is not None and not has_completion:
            continue
        if existing is not None:
            existing_by_run[run_id] = existing
        needs_db_verify[run_id] = events
    if not needs_db_verify:
        return []
    rows = db.execute(
        select(
            ResearchEvent.event_id,
            ResearchEvent.enrollment_id,
            ResearchEvent.research_session_id,
            ResearchEvent.event_type,
            ResearchEvent.retention_state,
            ResearchEvent.envelope_json,
        ).where(
            ResearchEvent.event_id.in_(
                [event.event_id for events in needs_db_verify.values() for event in events]
            )
        )
    ).all()
    stored = {
        row.event_id: row
        for row in rows
        if getattr(row, "retention_state", None) != "DELETED"
    }
    created: list = []
    for run_id, events in needs_db_verify.items():
        stored_events = [stored[e.event_id] for e in events if e.event_id in stored]
        row = stored_events[0] if stored_events else None
        if row is None or row.enrollment_id is None:
            continue
        enrollment = identity_store.get_enrollment(db, row.enrollment_id)
        if enrollment is None:
            continue
        participant = identity_store.get_participant(db, enrollment.participant_id)
        if participant is None or participant.account_id is None:
            continue
        existing = existing_by_run.get(run_id)
        if existing is not None:
            # Verify ownership/enrollment association before finalizing from
            # persisted completion events only.
            task_enrollment = getattr(existing, "enrollment_id", None)
            task_owner = getattr(existing, "owner_user_id", None)
            if (task_enrollment is not None and task_enrollment != enrollment.enrollment_id) or (
                task_owner is not None and task_owner != participant.account_id
            ):
                continue
            _finalize_if_completed_stored(db, existing, stored_events)
            continue
        before_create(participant.account_id)
        if db.execute(
            select(ResearchEnrollment.enrollment_id).where(
                ResearchEnrollment.enrollment_id == enrollment.enrollment_id
            )
        ).first() is None:
            continue
        # Re-check after acquiring the account lock in case a concurrent batch
        # created the task before we entered before_create.
        existing = crud.get_agent_task_by_external_run_id(db, run_id)
        if existing is not None:
            task_enrollment = getattr(existing, "enrollment_id", None)
            task_owner = getattr(existing, "owner_user_id", None)
            if (task_enrollment is None or task_enrollment == enrollment.enrollment_id) and (
                task_owner is None or task_owner == participant.account_id
            ):
                _finalize_if_completed_stored(db, existing, stored_events)
            continue
        try:
            task = crud.create_agent_task(
                db,
                **PLACEHOLDER_PROFILE,
                source=ACP_TASK_SOURCE,
                status="running",
                owner_user_id=participant.account_id,
                external_run_id=run_id,
                study_id=enrollment.study_id,
                research_session_id=row.research_session_id,
                enrollment_id=enrollment.enrollment_id,
            )
        except IntegrityError:
            # A concurrent batch won ``external_run_id`` (UNIQUE); roll back and
            # re-read the winner instead of failing the surrounding batch.
            db.rollback()
            crud.get_agent_task_by_external_run_id(db, run_id)
            continue
        created.append(task)
        logger.info(
            "linked ACP run %s to agent_task %s", run_id, getattr(task, "task_id", "?")
        )
        _finalize_if_completed_stored(db, task, stored_events)
    return created


def _finalize_if_completed_stored(db: Session, task, stored_rows: list) -> None:
    """Finalize ``task`` once a persisted non-deleted completion event is confirmed."""
    if getattr(task, "status", None) not in (None, "pending", "running"):
        return
    completed = next(
        (
            row
            for row in stored_rows
            if getattr(row, "event_type", None) == RUN_COMPLETED_EVENT_TYPE
        ),
        None,
    )
    if completed is None:
        return
    envelope = getattr(completed, "envelope_json", None) or {}
    payload = envelope.get("payload") if isinstance(envelope, dict) else {}
    payload = payload if isinstance(payload, dict) else {}
    outcome = str(payload.get("outcome") or payload.get("status") or "").lower()
    status = (
        "cancelled" if "cancel" in outcome
        else "failed" if ("fail" in outcome or "error" in outcome or "crash" in outcome)
        else "done"
    )
    try:
        from agents import lifecycle

        lifecycle.finalize_agent_task(db, task.task_id, status=status)
    except Exception as error:  # noqa: BLE001 - the ack must never fail on this
        logger.warning("could not finalize ACP run task %s: %s", getattr(task, "task_id", "?"), error)
