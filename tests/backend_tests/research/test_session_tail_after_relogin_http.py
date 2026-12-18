"""The server behaviour the plugin's quarantine restore after a re-sign-in relies on.

When the participant's login expires the plugin can no longer refresh its session
capability; it keeps recording into its spool under the old research session S1 and,
after the same account signs in again, imports those events into the new spool and
uploads them under the next capability. That is only sound if, over real HTTP against
PostgreSQL:

1. a heartbeat or activity report with an expired capability is refused (403
   ``CAPABILITY_INVALID``) and leaves the S1 row untouched;
2. nothing closes S1 in the background while only refused calls arrive, even long
   after the idle timeout;
3. the next bootstrap for the same enrollment and context ends S1 ``idle_timeout``
   with ``closed_at`` = that bootstrap's time (not the last heartbeat) and opens S2;
4. S1 events from the blocked gap, uploaded with S2's capability, are accepted, and
   events later than ``closed_at`` + the late grace are rejected ``SESSION_TERMINAL``;
5. inside the idle timeout the bootstrap hands S1 back and the gap is accepted;
6. another account's bootstrap for the enrollment is 404 and changes nothing;
7. S1's analytics interval still ends at its last heartbeat after the gap is ingested;
8. one participant per account, and an enrollment's participant never changes.

A controllable clock replaces ``_now`` in the bootstrap, session and telemetry routers,
so "time passes" without rewriting rows; every capability is a real signed one.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.routers.research import telemetry as telemetry_router
from research.analysis.study_analytics.metrics import session_interval
from research.analysis.study_analytics.store import load_study_frame
from research.participants import identity as identity_store

from .test_study_lifecycle_bootstrap_session_telemetry_http import (  # noqa: F401 - fixture import
    _owner,
    _participant,
    _qualified_packaged_release,
    _release_profile,
    _seed_user,
    _telemetry_event,
    http_runtime,
)

CONTEXT = "relogin-restore-context"
IDLE_TIMEOUT = timedelta(seconds=600)
GRACE = timedelta(seconds=telemetry_router.LATE_EVENT_GRACE_SECONDS)

_SESSION_COLUMNS = (
    "state, close_reason, opened_at, last_heartbeat_at, last_activity_at, closed_at, "
    "jsonb_array_length(COALESCE(transitions_json, '[]'::jsonb)) AS transitions"
)


class _Clock:
    """The server's notion of "now" for the bootstrap, session and telemetry routers."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture()
def server_clock():
    # A minute ahead of the wall clock so the study, the join and the consent (all
    # stamped with real time) lie before every clocked request.
    clock = _Clock(datetime.now(timezone.utc).replace(microsecond=0) + timedelta(minutes=1))
    with (
        patch("backend.routers.research.bootstrap._now", clock),
        patch("backend.routers.research.sessions._now", clock),
        patch("backend.routers.research.telemetry._now", clock),
    ):
        yield clock


def _enrolled_participant(client, session_factory, current_user, label: str):
    session = session_factory()
    try:
        owner_id = _seed_user(session, f"{label}-owner@example.com", can_research=True)
        participant_id = _seed_user(session, f"{label}-participant@example.com")
        release_id = _qualified_packaged_release(session)
        profile_id, _connection_id = _release_profile(session, owner_id, release_id)
    finally:
        session.close()

    current_user["value"] = _owner(owner_id)
    created = client.post(
        "/api/research/studies",
        json={
            "name": f"{label} study",
            "default_budget_usd": "10",
            "session_policy": {
                "idle_timeout_seconds": int(IDLE_TIMEOUT.total_seconds()),
                "resume_grace_seconds": 120,
                "heartbeat_seconds": 30,
            },
            "profile_ids": [str(profile_id)],
        },
    )
    assert created.status_code == 201, created.text
    study = created.json()["study"]

    current_user["value"] = _participant(participant_id)
    joined = client.post(
        "/api/research/join",
        json={"join_code": study["join_code"], "accept_consent": True},
    )
    assert joined.status_code == 201, joined.text
    return study, joined.json()["enrollment_id"], participant_id


def _bootstrap(client, enrollment_id: str):
    return client.post(
        "/api/research/bootstrap/research-sessions",
        json={
            "enrollment_id": enrollment_id,
            "context_id": CONTEXT,
            "environment": {
                "os": "macos",
                "arch": "arm64",
                "ai_assistant_version": "262.8665.344",
            },
        },
    )


def _bootstrapped(client, enrollment_id: str) -> dict:
    response = _bootstrap(client, enrollment_id)
    assert response.status_code == 201, response.text
    return response.json()["manifest"]


def _signal(client, path: str, capability: dict, session_id: str):
    return client.post(
        f"/api/research/sessions/{path}",
        json={"capability": capability, "research_session_id": session_id},
    )


def _assert_expired_capability_refused(response) -> None:
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "CAPABILITY_INVALID"
    assert detail["capability_reason"] == "EXPIRED"


def _session_snapshot(session_factory, session_id: str) -> dict:
    db = session_factory()
    try:
        row = db.execute(
            text(f"SELECT {_SESSION_COLUMNS} FROM public.research_session WHERE session_id = :id"),
            {"id": session_id},
        ).one()
        return dict(row._mapping)
    finally:
        db.close()


def _enrollment_snapshot(session_factory, enrollment_id: str) -> dict:
    db = session_factory()
    try:
        row = db.execute(
            text(
                "SELECT participant_id, status, revocation_epoch, updated_at "
                "FROM public.research_enrollment WHERE enrollment_id = :id"
            ),
            {"id": enrollment_id},
        ).one()
        return dict(row._mapping)
    finally:
        db.close()


def _session_ids(session_factory, enrollment_id: str) -> set[str]:
    db = session_factory()
    try:
        rows = db.execute(
            text("SELECT session_id::text FROM public.research_session WHERE enrollment_id = :id"),
            {"id": enrollment_id},
        ).all()
        return {row[0] for row in rows}
    finally:
        db.close()


def _stored_sessions(session_factory, event_ids: list[str]) -> dict[str, str]:
    db = session_factory()
    try:
        rows = db.execute(
            text(
                "SELECT event_id::text, research_session_id::text FROM public.research_event "
                "WHERE event_id = ANY(CAST(:ids AS uuid[]))"
            ),
            {"ids": event_ids},
        ).all()
        return {row[0]: row[1] for row in rows}
    finally:
        db.close()


def _events(study_id: str, enrollment_id: str, session_id: str, moments: list[datetime]):
    events = []
    for sequence, moment in enumerate(moments, start=1):
        event = _telemetry_event(
            study_id=study_id,
            enrollment_id=enrollment_id,
            research_session_id=session_id,
            event_id=str(uuid.uuid4()),
        )
        event["occurred_at"] = moment.isoformat()
        event["emitter_id"] = "relogin-ide-emitter"
        event["emitter_sequence"] = sequence
        events.append(event)
    return events


def _upload(client, capability: dict, events: list[dict], batch_id: str | None = None):
    response = client.post(
        "/api/research/telemetry/batches",
        json={
            "batch_id": batch_id or str(uuid.uuid4()),
            "session_capability": capability,
            "client_instance_id": "relogin-client",
            "events": events,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _ids(entries: list[dict]) -> list[str]:
    return sorted(entry["event_id"] for entry in entries)


def test_the_late_grace_default_is_the_900_seconds_the_plugin_restore_assumes():
    assert telemetry_router.LATE_EVENT_GRACE_SECONDS == 900


def test_http_expired_login_gap_is_closed_at_the_next_bootstrap_and_its_events_are_accepted(
    http_runtime, server_clock
):
    """Items 1-4 and 7: the idle-expired case (the common one after a 24 h login)."""
    client, session_factory, current_user = http_runtime
    study, enrollment_id, participant_id = _enrolled_participant(
        client, session_factory, current_user, "relogin-idle"
    )
    study_id = study["study_id"]
    t0 = server_clock.now

    first = _bootstrapped(client, enrollment_id)
    s1 = first["research_session"]["research_session_id"]
    c1 = first["session_capability"]
    c1_expires = datetime.fromisoformat(c1["expires_at"])

    server_clock.now = t0 + timedelta(seconds=10)
    assert _signal(client, "activity", c1, s1).status_code == 200
    last_heartbeat = t0 + timedelta(seconds=60)
    server_clock.now = last_heartbeat
    beat = _signal(client, "heartbeat", c1, s1)
    assert beat.status_code == 200, beat.text
    before = _session_snapshot(session_factory, s1)
    assert before["state"] == "running"
    assert before["last_heartbeat_at"] == last_heartbeat
    assert before["closed_at"] is None

    # 1. The login is gone, so the capability is never refreshed: at its expiry the
    #    heartbeat and the activity report are refused and the row does not move.
    server_clock.now = c1_expires
    _assert_expired_capability_refused(_signal(client, "heartbeat", c1, s1))
    _assert_expired_capability_refused(_signal(client, "activity", c1, s1))
    assert _session_snapshot(session_factory, s1) == before

    # The plugin's own upload attempt in the gap is retryable and leaves no receipt.
    gap_moments = [
        last_heartbeat + timedelta(seconds=1),
        c1_expires + timedelta(seconds=1),
        t0 + timedelta(hours=1),
    ]
    blocked_batch_id = str(uuid.uuid4())
    server_clock.now = c1_expires + timedelta(seconds=5)
    gap_events = _events(study_id, enrollment_id, s1, gap_moments)
    refused = _upload(client, c1, gap_events, blocked_batch_id)
    assert refused["accepted"] == [] and refused["rejected"] == []
    assert {entry["reason"] for entry in refused["retryable"]} == {"CAPABILITY_INVALID"}
    assert _stored_sessions(session_factory, [event["event_id"] for event in gap_events]) == {}

    # 2. Long past the idle timeout, with only refused calls, nothing has closed S1.
    server_clock.now = t0 + timedelta(hours=2)
    _assert_expired_capability_refused(_signal(client, "heartbeat", c1, s1))
    _assert_expired_capability_refused(_signal(client, "activity", c1, s1))
    assert server_clock.now - before["last_activity_at"] > IDLE_TIMEOUT
    assert _session_snapshot(session_factory, s1) == before
    assert _session_ids(session_factory, enrollment_id) == {s1}

    # 3. The same account signs in again: its bootstrap for the same enrollment and
    #    context ends S1 at the bootstrap time and opens S2.
    bootstrap_at = t0 + timedelta(hours=2, seconds=30)
    server_clock.now = bootstrap_at
    second = _bootstrapped(client, enrollment_id)
    s2 = second["research_session"]["research_session_id"]
    c2 = second["session_capability"]
    assert s2 != s1
    assert c2["research_session_id"] == s2
    ended = _session_snapshot(session_factory, s1)
    assert ended["state"] == "ended"
    assert ended["close_reason"] == "idle_timeout"
    assert ended["closed_at"] == bootstrap_at
    assert ended["closed_at"] != last_heartbeat
    assert ended["last_heartbeat_at"] == last_heartbeat
    assert ended["transitions"] == before["transitions"] + 1
    opened = _session_snapshot(session_factory, s2)
    assert opened["state"] == "not_started" and opened["opened_at"] == bootstrap_at
    verified = client.post(
        "/api/research/bootstrap/verify",
        json={"manifest": second, "enrollment_id": enrollment_id, "context_id": CONTEXT},
    )
    assert verified.status_code == 200, verified.text

    # 4. The gap (after S1's last accepted heartbeat, before the bootstrap), still
    #    tagged S1, is accepted under S2's capability: the very batch refused above
    #    (same batch id) and the events recorded after it, up to the bootstrap.
    server_clock.now = bootstrap_at + timedelta(seconds=5)
    restored = _upload(client, c2, gap_events, blocked_batch_id)
    assert _ids(restored["accepted"]) == _ids(gap_events)
    assert restored["rejected"] == [] and restored["retryable"] == []
    tail = _events(study_id, enrollment_id, s1, [bootstrap_at - timedelta(seconds=1)])
    tail[0]["emitter_sequence"] = len(gap_events) + 1
    restored_tail = _upload(client, c2, tail)
    assert _ids(restored_tail["accepted"]) == _ids(tail)
    assert restored_tail["rejected"] == [] and restored_tail["retryable"] == []
    gap_events.extend(tail)
    stored = _stored_sessions(session_factory, [event["event_id"] for event in gap_events])
    assert set(stored.values()) == {s1} and len(stored) == len(gap_events)

    # Events later than closed_at + grace are terminal. Keep S2 alive and refresh the
    # capability past the deadline so neither event lies in the server's future.
    server_clock.now = bootstrap_at + timedelta(seconds=500)
    assert _signal(client, "activity", c2, s2).status_code == 200
    server_clock.now = bootstrap_at + GRACE + timedelta(seconds=5)
    third = _bootstrapped(client, enrollment_id)
    assert third["research_session"]["research_session_id"] == s2
    at_deadline, past_deadline = _events(
        study_id,
        enrollment_id,
        s1,
        [bootstrap_at + GRACE, bootstrap_at + GRACE + timedelta(seconds=1)],
    )
    boundary = _upload(client, third["session_capability"], [at_deadline, past_deadline])
    assert _ids(boundary["accepted"]) == [at_deadline["event_id"]]
    assert [(entry["event_id"], entry["reason"]) for entry in boundary["rejected"]] == [
        (past_deadline["event_id"], "SESSION_TERMINAL")
    ]
    assert boundary["retryable"] == []

    # Ingestion never moves the ended session's row ...
    assert _session_snapshot(session_factory, s1) == ended

    # 7. ... and its analytics interval still ends at the last accepted heartbeat,
    #    not at the lazy close (the gap adds events, not session time).
    db = session_factory()
    try:
        frame = load_study_frame(db, uuid.UUID(study_id))
    finally:
        db.close()
    s1_row = next(row for row in frame.sessions if row.session_id == s1)
    assert s1_row.closed_at == bootstrap_at
    assert session_interval(s1_row) == (t0, last_heartbeat)


def test_http_bootstrap_inside_the_idle_timeout_hands_back_s1_and_accepts_the_gap(
    http_runtime, server_clock
):
    """Item 5: the participant signs in again before the idle timeout ran out."""
    client, session_factory, current_user = http_runtime
    study, enrollment_id, _participant_id = _enrolled_participant(
        client, session_factory, current_user, "relogin-resume"
    )
    t0 = server_clock.now

    first = _bootstrapped(client, enrollment_id)
    s1 = first["research_session"]["research_session_id"]
    c1 = first["session_capability"]
    c1_expires = datetime.fromisoformat(c1["expires_at"])

    # Activity more often than the idle timeout keeps S1 running up to the expiry.
    last_activity = c1_expires - timedelta(seconds=50)
    for moment in (t0 + timedelta(seconds=10), t0 + timedelta(seconds=400), last_activity):
        server_clock.now = moment
        activity = _signal(client, "activity", c1, s1)
        assert activity.status_code == 200, activity.text
        assert activity.json()["session"]["state"] == "running"
    last_heartbeat = c1_expires - timedelta(seconds=20)
    server_clock.now = last_heartbeat
    assert _signal(client, "heartbeat", c1, s1).status_code == 200
    before = _session_snapshot(session_factory, s1)

    server_clock.now = c1_expires + timedelta(seconds=100)
    _assert_expired_capability_refused(_signal(client, "heartbeat", c1, s1))
    assert _session_snapshot(session_factory, s1) == before

    bootstrap_at = last_activity + IDLE_TIMEOUT - timedelta(seconds=150)
    assert bootstrap_at > c1_expires
    server_clock.now = bootstrap_at
    second = _bootstrapped(client, enrollment_id)
    assert second["research_session"]["research_session_id"] == s1
    c2 = second["session_capability"]
    assert c2["research_session_id"] == s1
    assert datetime.fromisoformat(c2["issued_at"]) == bootstrap_at
    assert _session_snapshot(session_factory, s1) == before
    assert _session_ids(session_factory, enrollment_id) == {s1}

    gap_events = _events(
        study["study_id"],
        enrollment_id,
        s1,
        [
            last_heartbeat + timedelta(seconds=1),
            c1_expires + timedelta(seconds=1),
            bootstrap_at - timedelta(seconds=1),
        ],
    )
    server_clock.now = bootstrap_at + timedelta(seconds=5)
    restored = _upload(client, c2, gap_events)
    assert _ids(restored["accepted"]) == _ids(gap_events)
    assert restored["rejected"] == [] and restored["retryable"] == []
    stored = _stored_sessions(session_factory, [event["event_id"] for event in gap_events])
    assert set(stored.values()) == {s1} and len(stored) == len(gap_events)
    assert _session_snapshot(session_factory, s1)["state"] == "running"


def test_http_another_accounts_bootstrap_for_the_enrollment_is_404_and_changes_nothing(
    http_runtime, server_clock
):
    """Item 6: even with S1 idle-expired, a foreign bootstrap must not close it."""
    client, session_factory, current_user = http_runtime
    study, enrollment_id, participant_id = _enrolled_participant(
        client, session_factory, current_user, "relogin-foreign"
    )
    session = session_factory()
    try:
        enrolled_elsewhere_id = _seed_user(session, "relogin-foreign-other@example.com")
        no_participant_id = _seed_user(session, "relogin-foreign-none@example.com")
    finally:
        session.close()
    current_user["value"] = _participant(enrolled_elsewhere_id)
    joined = client.post(
        "/api/research/join",
        json={"join_code": study["join_code"], "accept_consent": True},
    )
    assert joined.status_code == 201, joined.text
    other_enrollment_id = joined.json()["enrollment_id"]
    t0 = server_clock.now

    current_user["value"] = _participant(participant_id)
    first = _bootstrapped(client, enrollment_id)
    s1 = first["research_session"]["research_session_id"]
    c1 = first["session_capability"]
    server_clock.now = t0 + timedelta(seconds=10)
    assert _signal(client, "activity", c1, s1).status_code == 200
    server_clock.now = t0 + timedelta(seconds=60)
    assert _signal(client, "heartbeat", c1, s1).status_code == 200
    session_before = _session_snapshot(session_factory, s1)
    enrollment_before = _enrollment_snapshot(session_factory, enrollment_id)

    server_clock.now = t0 + timedelta(hours=2)
    for account_id in (enrolled_elsewhere_id, no_participant_id):
        current_user["value"] = _participant(account_id)
        refused = _bootstrap(client, enrollment_id)
        assert refused.status_code == 404, refused.text
        foreign_verify = client.post(
            "/api/research/bootstrap/verify",
            json={"manifest": first, "enrollment_id": enrollment_id, "context_id": CONTEXT},
        )
        assert foreign_verify.status_code == 404, foreign_verify.text

    assert _session_snapshot(session_factory, s1) == session_before
    assert session_before["state"] == "running" and session_before["closed_at"] is None
    assert _enrollment_snapshot(session_factory, enrollment_id) == enrollment_before
    assert _session_ids(session_factory, enrollment_id) == {s1}
    assert _session_ids(session_factory, other_enrollment_id) == set()

    # The owner's own bootstrap still closes S1 at its own time.
    bootstrap_at = t0 + timedelta(hours=2, seconds=30)
    server_clock.now = bootstrap_at
    current_user["value"] = _participant(participant_id)
    second = _bootstrapped(client, enrollment_id)
    assert second["research_session"]["research_session_id"] != s1
    ended = _session_snapshot(session_factory, s1)
    assert (ended["state"], ended["close_reason"], ended["closed_at"]) == (
        "ended",
        "idle_timeout",
        bootstrap_at,
    )


def test_one_participant_per_account_and_the_enrollment_owner_never_changes(http_runtime):
    """Item 8: the ownership invariants the restore's proof depends on."""
    client, session_factory, current_user = http_runtime
    _study, enrollment_id, participant_id = _enrolled_participant(
        client, session_factory, current_user, "relogin-owner"
    )
    db = session_factory()
    try:
        owner_row = identity_store.get_participant_by_account(db, participant_id)
        assert owner_row is not None
        again = identity_store.get_or_create_participant_row(db, participant_id)
        assert again.participant_id == owner_row.participant_id

        # The schema refuses a second participant for the same account.
        with pytest.raises(IntegrityError):
            db.execute(
                text(
                    "INSERT INTO public.research_participant "
                    "(participant_id, account_id, created_at) VALUES (:pid, :account, now())"
                ),
                {"pid": uuid.uuid4(), "account": participant_id},
            )
            db.flush()
        db.rollback()

        # The enrollment update path persists its fields but never the owner.
        other_account = _seed_user(db, "relogin-owner-other@example.com")
        other_row = identity_store.get_or_create_participant_row(db, other_account)
        assert other_row.participant_id != owner_row.participant_id
        enrollment = identity_store.row_to_enrollment(
            identity_store.get_enrollment(db, uuid.UUID(enrollment_id))
        )
        moved_at = enrollment.updated_at + timedelta(minutes=5)
        identity_store.update_enrollment(
            db,
            enrollment.model_copy(
                update={"participant_id": other_row.participant_id, "updated_at": moved_at}
            ),
        )
    finally:
        db.close()

    after = _enrollment_snapshot(session_factory, enrollment_id)
    assert after["updated_at"] == moved_at
    assert after["participant_id"] == owner_row.participant_id
