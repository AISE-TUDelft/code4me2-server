"""Session-supplied read queries for the researcher control plane (Issue 12).

These helpers are thin wrappers over the canonical stores: they return domain
records (never raw ORM/JSON) and never join login identity into a read model.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Optional, Sequence

from sqlalchemy import case, func, select

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from research.participants.models import Enrollment
    from research.runtime.assignment.models import AssignmentV1
    from research.runtime.sessions.models import AgentRunV1, ResearchSessionV1
    from research.telemetry.ingestion.models import ResearchEventRecord

from database.research_schemas import (
    ResearchAgentRun,
    ResearchEnrollment,
    ResearchEvent,
    StudyAssignment,
)
from database.research_schemas import (
    ResearchSessionV1 as ResearchSessionRow,
)
from research.participants import identity as identity_store
from research.runtime.assignment import store as assignment_store
from research.runtime.sessions import store as session_store
from research.telemetry.ingestion import store as ingestion_store

__all__ = [
    "StudyCoverageInputs",
    "list_agent_runs",
    "list_assignments",
    "list_coverage_inputs",
    "list_enrollments",
    "list_events",
    "list_sessions",
    "load_enrollment_status_counts",
    "load_participant_event_aggregates",
    "load_participant_session_aggregates",
    "load_telemetry_coverage_counts",
]


@dataclass(frozen=True)
class StudyCoverageInputs:
    """One study's coverage inputs as domain records (no login identity)."""

    enrollments: Sequence[Enrollment]
    assignments: Sequence[AssignmentV1]
    sessions: Sequence[ResearchSessionV1]
    events: Sequence[ResearchEventRecord]


def list_enrollments(session: Session, study_id: uuid.UUID) -> Sequence[Enrollment]:
    """List a study's enrollments as domain records (no login identity)."""
    statement = select(ResearchEnrollment).where(ResearchEnrollment.study_id == study_id)
    return [
        identity_store.row_to_enrollment(row)
        for row in session.execute(statement).scalars().all()
    ]


def list_assignments(session: Session, study_id: uuid.UUID) -> Sequence[AssignmentV1]:
    """List a study's assignments as domain records."""
    statement = select(StudyAssignment).where(StudyAssignment.study_id == study_id)
    return [
        assignment_store.row_to_assignment(row)
        for row in session.execute(statement).scalars().all()
    ]


def list_sessions(
    session: Session, study_id: uuid.UUID
) -> Sequence[ResearchSessionV1]:
    """List a study's research sessions as domain records."""
    statement = (
        select(ResearchSessionRow)
        .where(ResearchSessionRow.study_id == study_id)
        .order_by(ResearchSessionRow.created_at.asc())
    )
    return [
        session_store.row_to_session(row)
        for row in session.execute(statement).scalars().all()
    ]


def list_agent_runs(
    session: Session, research_session_id: uuid.UUID
) -> Sequence[AgentRunV1]:
    """List the agent runs of one session as domain records."""
    statement = (
        select(ResearchAgentRun)
        .where(ResearchAgentRun.research_session_id == research_session_id)
        .order_by(ResearchAgentRun.started_at.asc())
    )
    return [
        session_store.row_to_agent_run(row)
        for row in session.execute(statement).scalars().all()
    ]


def list_events(
    session: Session,
    study_id: uuid.UUID,
    *,
    research_session_ids: Optional[Sequence[uuid.UUID]] = None,
) -> Sequence[ResearchEventRecord]:
    """List a study's canonical events as records (sorted deterministically).

    Retention tombstones (``retention_state == "DELETED"``) are excluded so a
    post-withdrawal export never reads deleted data.
    """
    statement = select(ResearchEvent).where(
        ResearchEvent.study_id == study_id,
        ResearchEvent.retention_state != "DELETED",
    )
    if research_session_ids is not None:
        statement = statement.where(
            ResearchEvent.research_session_id.in_(list(research_session_ids))
        )
    statement = statement.order_by(
        ResearchEvent.research_session_id.asc(),
        ResearchEvent.emitter_id.asc(),
        ResearchEvent.emitter_sequence.asc(),
    )
    return [
        ingestion_store.row_to_record(row)
        for row in session.execute(statement).scalars().all()
    ]


def list_coverage_inputs(session: Session, study_id: uuid.UUID) -> StudyCoverageInputs:
    """Load every study-scoped input the participant coverage model needs.

    One call composes the existing study-scoped helpers so the per-table row
    mapping stays in one place. The events query reuses ``list_events`` and
    therefore excludes retention tombstones (``retention_state == "DELETED"``).
    """
    return StudyCoverageInputs(
        enrollments=list_enrollments(session, study_id),
        assignments=list_assignments(session, study_id),
        sessions=list_sessions(session, study_id),
        events=list_events(session, study_id),
    )


def load_enrollment_status_counts(
    session: Session, study_id: uuid.UUID
) -> dict[str, int]:
    """Aggregate enrollment counts by status in SQL without loading ORM rows."""
    statement = (
        select(ResearchEnrollment.status, func.count())
        .where(ResearchEnrollment.study_id == study_id)
        .group_by(ResearchEnrollment.status)
    )
    return {
        str(status): int(count)
        for status, count in session.execute(statement).all()
    }


def load_telemetry_coverage_counts(
    session: Session, study_id: uuid.UUID
) -> list[tuple[str, str, int]]:
    """Aggregate ``(family, coverage_state, count)`` in SQL without hydrating JSONB."""
    family_expr = func.coalesce(
        func.nullif(func.split_part(ResearchEvent.event_type, ".", 1), ""),
        "unknown",
    )
    state_expr = func.coalesce(
        ResearchEvent.envelope_json["coverage"]["state"].astext,
        "available",
    )
    statement = (
        select(family_expr, state_expr, func.count())
        .where(
            ResearchEvent.study_id == study_id,
            ResearchEvent.retention_state != "DELETED",
        )
        .group_by(family_expr, state_expr)
    )
    return [
        (str(family), str(state), int(count))
        for family, state, count in session.execute(statement).all()
    ]


def load_participant_session_aggregates(
    session: Session, study_id: uuid.UUID
) -> dict[uuid.UUID, dict[str, Any]]:
    """Aggregate per-enrollment session stats in SQL."""
    terminal_expr = func.sum(
        case((ResearchSessionRow.state.in_(("ended", "revoked")), 1), else_=0)
    )
    statement = (
        select(
            ResearchSessionRow.enrollment_id,
            func.count().label("total"),
            terminal_expr.label("terminal"),
            func.max(ResearchSessionRow.last_activity_at).label("last_activity_at"),
            func.max(ResearchSessionRow.last_heartbeat_at).label("last_heartbeat_at"),
        )
        .where(ResearchSessionRow.study_id == study_id)
        .group_by(ResearchSessionRow.enrollment_id)
    )
    result: dict[uuid.UUID, dict[str, Any]] = {}
    for row in session.execute(statement).all():
        total = int(row.total or 0)
        terminal = int(row.terminal or 0)
        result[row.enrollment_id] = {
            "total": total,
            "active": total - terminal,
            "terminal": terminal,
            "last_activity_at": row.last_activity_at,
            "last_heartbeat_at": row.last_heartbeat_at,
        }
    return result


def load_participant_event_aggregates(
    session: Session, study_id: uuid.UUID
) -> dict[uuid.UUID, dict[str, Any]]:
    """Aggregate per-enrollment event counts by type/source + last timestamp in SQL."""
    statement = (
        select(
            ResearchEvent.enrollment_id,
            ResearchEvent.event_type,
            ResearchEvent.source,
            func.count().label("cnt"),
            func.max(ResearchEvent.occurred_at).label("last_occurred_at"),
        )
        .where(
            ResearchEvent.study_id == study_id,
            ResearchEvent.retention_state != "DELETED",
            ResearchEvent.enrollment_id.is_not(None),
        )
        .group_by(
            ResearchEvent.enrollment_id,
            ResearchEvent.event_type,
            ResearchEvent.source,
        )
    )
    stats: dict[uuid.UUID, dict[str, Any]] = {}
    for enrollment_id, event_type, source, cnt, last_at in session.execute(statement).all():
        if enrollment_id is None:
            continue
        bucket = stats.setdefault(
            enrollment_id,
            {
                "total": 0,
                "by_event_type": defaultdict(int),
                "by_source": defaultdict(int),
                "last_occurred_at": None,
            },
        )
        count = int(cnt or 0)
        bucket["total"] += count
        bucket["by_event_type"][event_type] += count
        bucket["by_source"][source] += count
        cur_last: Optional[datetime] = bucket["last_occurred_at"]
        if last_at is not None and (cur_last is None or last_at > cur_last):
            bucket["last_occurred_at"] = last_at
    return stats
