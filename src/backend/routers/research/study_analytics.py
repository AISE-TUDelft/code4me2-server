"""Study analytics read models (study owner or administrator only).

Mounted under ``/api/research/studies``:

* ``GET /{study_id}/analytics/participants`` - participants table: each
  enrollment's frozen arm, session and activity summary and health.
* ``GET /{study_id}/analytics/participants/{enrollment_id}`` - one
  participant's telemetry dashboard (metric set, daily activity, tools, turns,
  sessions, metadata-only timeline).
* ``GET /{study_id}/analytics/summary`` - study totals and the arm comparison on
  participant-level values; optional inclusive UTC ``start``/``end`` dates.

Everything is read-only, study-scoped and metadata-only: no content fields and
no login identity are ever read or returned.
"""

from __future__ import annotations

import re
import uuid  # noqa: TC003 - FastAPI resolves the path-parameter annotations at runtime
from datetime import date, datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from App import App
from backend.Responses import JsonResponseWithStatus
from backend.routers.analytics.auth_utils import AuthenticatedUser, get_current_user
from database.db_schemas import ResearchStudyStatus
from database.db_schemas import Study as StudyRow
from research.analysis.study_analytics import metrics as analytics
from research.analysis.study_analytics import store as analytics_store
from research.analysis.study_analytics.models import DateWindow
from research.budget import ledger as budget_ledger
from research.runtime.assignment.hashing import manual_override_enabled
from research.study.lifecycle import enrollments_with_activity
from research.study.protocol import store as study_store

router = APIRouter()

_DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _authorize(db: Any, current_user: AuthenticatedUser, study_id: uuid.UUID) -> Any:
    """404 for an unknown study, 403 ``FORBIDDEN_STUDY`` for a non-owner.

    Ownership (owner or administrator) is the whole gate: a participant is never
    an owner, so ``require_researcher`` would only change the error code the
    authorization matrix pins."""
    from backend.routers.research.access import require_study_owner

    study = study_store.get_study(db, study_id)
    if study is None:
        raise HTTPException(status_code=404, detail="Study not found")
    require_study_owner(current_user, study)
    return study


def _enrollment_not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "code": "ENROLLMENT_NOT_FOUND",
            "message": "no such enrollment in this study",
        },
    )


def _parse_day(value: Optional[str], name: str) -> Optional[date]:
    if value is None or value == "":
        return None
    if not _DAY_PATTERN.fullmatch(value):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_DATE",
                "message": f"{name} must be a YYYY-MM-DD date",
            },
        )
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_DATE",
                "message": f"{name} is not a valid calendar date",
            },
        ) from error


def _window(start: Optional[str], end: Optional[str]) -> DateWindow:
    window = DateWindow(start=_parse_day(start, "start"), end=_parse_day(end, "end"))
    if window.start is not None and window.end is not None and window.start > window.end:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_WINDOW",
                "message": "start must not be after end",
            },
        )
    return window


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mark_reassignable(db: Any, study_id: uuid.UUID, body: dict[str, Any]) -> None:
    """Flag the rows whose arm the owner may still set by hand.

    Only studies whose frozen policy allows manual assignment, only active
    enrollments, and only before any activity (the same guard the override
    route enforces, computed with one study-wide query).
    """
    row = db.get(StudyRow, study_id)
    config = getattr(row, "research_config_json", None)
    allowed = (
        row is not None
        and manual_override_enabled(config)
        and getattr(row, "research_status", None) != ResearchStudyStatus.STUDY_STOPPED.value
    )
    used = {str(item) for item in enrollments_with_activity(db, study_id)} if allowed else set()
    for participant in body.get("participants") or []:
        participant["reassignable"] = bool(
            allowed
            and participant.get("status") == "ACTIVE"
            and participant.get("arm") is not None
            and participant.get("enrollment_id") not in used
        )


@router.get(
    "/{study_id}/analytics/participants",
    summary="Participants table with arm and activity (study owner/admin only)",
)
def study_participants_analytics(
    study_id: uuid.UUID,
    current_user: AuthenticatedUser = Depends(get_current_user),
    app: App = Depends(App.get_instance),
):
    db = app.get_db_session()
    try:
        _authorize(db, current_user, study_id)
        body = analytics.build_participants(
            analytics_store.load_study_frame(db, study_id),
            (),
            analytics_store.load_daily_event_counts(db, study_id),
            study_id=str(study_id),
            now=_now(),
            budgets={
                str(view.enrollment_id): budget_ledger.balance_summary(view)
                for view in budget_ledger.list_study_balances(db, study_id)
            },
            events_by_enrollment=analytics_store.iter_events_by_enrollment(db, study_id),
        )
        _mark_reassignable(db, study_id, body)
        return JsonResponseWithStatus(status_code=200, content=body)
    finally:
        db.close()


@router.get(
    "/{study_id}/analytics/participants/{enrollment_id}",
    summary="One participant's telemetry dashboard (study owner/admin only)",
)
def study_participant_dashboard(
    study_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    current_user: AuthenticatedUser = Depends(get_current_user),
    app: App = Depends(App.get_instance),
):
    db = app.get_db_session()
    try:
        _authorize(db, current_user, study_id)
        if analytics_store.enrollment_study_id(db, enrollment_id) != study_id:
            raise _enrollment_not_found()
        body = analytics.build_participant_detail(
            analytics_store.load_study_frame(db, study_id, enrollment_id=enrollment_id),
            str(enrollment_id),
            analytics_store.load_events(db, study_id, enrollment_id=enrollment_id),
            analytics_store.load_daily_event_counts(
                db, study_id, enrollment_id=enrollment_id
            ),
            # The metrics layer drops permission rows nobody answered before it
            # cuts to MAX_TIMELINE, so read a margin or the page shows fewer.
            analytics_store.load_timeline(db, study_id, enrollment_id, limit=analytics.MAX_TIMELINE * 2),
            study_id=str(study_id),
            now=_now(),
        )
        if body is None:
            raise _enrollment_not_found()
        return JsonResponseWithStatus(status_code=200, content=body)
    finally:
        db.close()


@router.get(
    "/{study_id}/analytics/summary",
    summary="Study totals and arm comparison (study owner/admin only)",
)
def study_analytics_summary(
    study_id: uuid.UUID,
    start: Optional[str] = Query(None, description="Inclusive UTC start date (YYYY-MM-DD)"),
    end: Optional[str] = Query(None, description="Inclusive UTC end date (YYYY-MM-DD)"),
    arm: Optional[list[uuid.UUID]] = Query(None, description="Only these arms (profile ids); repeatable"),
    participant: Optional[list[uuid.UUID]] = Query(
        None, description="Only these participants (enrollment ids); repeatable"
    ),
    current_user: AuthenticatedUser = Depends(get_current_user),
    app: App = Depends(App.get_instance),
):
    db = app.get_db_session()
    try:
        _authorize(db, current_user, study_id)
        window = _window(start, end)
        full_frame = analytics_store.load_study_frame(db, study_id)
        try:
            frame, enrollment_ids, applied = analytics.resolve_filters(full_frame, arm, participant)
        except analytics.FilterError as error:
            raise HTTPException(
                status_code=422, detail={"code": error.code, "message": str(error)}
            ) from error
        # A filter that matches nobody needs no event scan.
        scan = enrollment_ids is None or bool(enrollment_ids)
        scoped = [uuid.UUID(item) for item in enrollment_ids] if enrollment_ids is not None else None
        body = analytics.build_study_summary(
            frame,
            (),
            (
                analytics_store.load_daily_event_counts(
                    db, study_id, enrollment_ids=scoped, window=window
                )
                if scan
                else []
            ),
            study_id=str(study_id),
            now=_now(),
            window=window,
            spend=budget_ledger.study_spend_summary(db, study_id, enrollment_ids=scoped),
            events_by_enrollment=(
                analytics_store.iter_events_by_enrollment(
                    db, study_id, enrollment_ids=scoped, window=window
                )
                if scan
                else ()
            ),
        )
        body["filters"] = applied
        body["filter_options"] = analytics.filter_options(full_frame)
        return JsonResponseWithStatus(status_code=200, content=body)
    finally:
        db.close()
