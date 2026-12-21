"""IDE actor marks (decision 09): the facts the design rests on, and the one read rule.

* The four payload keys read as BEHAVIORAL, so an IDE event carrying them is
  stored unchanged under the default study policy (no schema bump needed).
* A key named just ``actor`` would be CONTENT and the event rejected: these tests
  keep anyone from renaming the keys later.
* Readers: a missing or invalid mark reads as ``unknown``, never as the
  participant or a study agent; the run and chat ids only count for a study
  agent mark.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from research.analysis import ide_actor
from research.participants.enums import EnrollmentStatus
from research.participants.models import Enrollment
from research.runtime.sessions.enums import SessionState
from research.runtime.sessions.models import ResearchSessionV1
from research.telemetry.enums import FieldClass
from research.telemetry.ingestion.enums import IngestionReasonCode
from research.telemetry.ingestion.models import IngestionContext
from research.telemetry.ingestion.service import ingest_events_for_context
from research.telemetry.ingestion.store import FakeIngestionStore
from research.telemetry.models import CanonicalEventV1
from research.telemetry.privacy.classify import classify_event_payload, classify_field
from research.telemetry.privacy.engine import PrivacyPolicy

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
RUN_ID = "4f2c9a51e0b84d7f9c1a2b3c4d5e6f70"
CHAT_ID = "0b7e6c1a-3f2d-4c5b-9a8e-7d6c5b4a3f21"
MARK = {
    "actor_kind": "study_agent",
    "actor_reason": "agent_write",
    "actor_run_id": RUN_ID,
    "actor_session_id": CHAT_ID,
}


@pytest.mark.parametrize("key, value", sorted(MARK.items()))
def test_the_mark_keys_are_behavioral(key, value):
    assert classify_field(key, value) == FieldClass.BEHAVIORAL


def test_a_key_named_actor_would_be_content():
    assert classify_field("actor", "study_agent") == FieldClass.CONTENT


def _ingest(payload: dict, policy: PrivacyPolicy):
    enrollment = Enrollment(
        enrollment_id=uuid.uuid4(),
        participant_id=uuid.uuid4(),
        study_id=uuid.uuid4(),
        participant_code="participant-code",
        status=EnrollmentStatus.ACTIVE,
        eligibility={"eligible": True, "reasons": [], "evaluated_at": NOW},
        enrolled_at=NOW - timedelta(days=1),
        consent_accepted_at=NOW - timedelta(days=1),
        updated_at=NOW - timedelta(days=1),
    )
    session = ResearchSessionV1(
        research_session_id=uuid.uuid4(),
        enrollment_id=enrollment.enrollment_id,
        study_id=enrollment.study_id,
        context_id="ctx-1",
        state=SessionState.RUNNING,
        opened_at=NOW - timedelta(hours=1),
        last_activity_at=NOW - timedelta(minutes=1),
    )
    event = CanonicalEventV1.model_validate(
        {
            "event_id": str(uuid.uuid4()),
            "schema_version": "1",
            "event_type": "ide.document.changed",
            "source": "ide",
            "study_id": str(enrollment.study_id),
            "enrollment_id": str(enrollment.enrollment_id),
            "research_session_id": str(session.research_session_id),
            "occurred_at": (NOW - timedelta(seconds=5)).isoformat(),
            "emitter_id": "ide:ctx-1:abcd1234",
            "emitter_sequence": 1,
            "payload": payload,
            "provenance": {"source": "ide", "normalizer_version": "1", "fidelity": "normalized"},
        }
    )
    store = FakeIngestionStore()
    ack = ingest_events_for_context(
        context=IngestionContext(
            study_id=enrollment.study_id,
            enrollment_id=enrollment.enrollment_id,
            research_session_id=session.research_session_id,
        ),
        enrollment=enrollment,
        session=session,
        events=[event],
        store=store,
        now=NOW,
        privacy_policy=policy,
    )
    return ack, store


# The study default: no declared field classes (SYSTEM, BEHAVIORAL, CODE_METADATA).
DEFAULT_STUDY_POLICY = PrivacyPolicy.from_study_policy({}, consent_active=True)
IDE_PAYLOAD = {"file_extension": "py", "language": "python", "count": 12}


def test_an_ide_event_with_the_mark_is_stored_unchanged_under_the_default_study_policy():
    payload = {**IDE_PAYLOAD, **MARK}
    assert set(classify_event_payload(payload).values()) <= {
        FieldClass.BEHAVIORAL, FieldClass.SYSTEM, FieldClass.CODE_METADATA
    }

    ack, store = _ingest(payload, DEFAULT_STUDY_POLICY)

    assert [entry.disposition.value for entry in ack.accepted] == ["ACCEPTED"]
    assert ack.rejected == []
    [stored] = store._events.values()
    assert stored.envelope["payload"] == payload


def test_an_ide_event_with_a_key_named_actor_is_rejected():
    ack, store = _ingest({**IDE_PAYLOAD, "actor": "study_agent"}, DEFAULT_STUDY_POLICY)

    assert [entry.reason for entry in ack.rejected] == [IngestionReasonCode.PRIVACY_BLOCKED]
    assert store._events == {}


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"actor_kind": "participant"}, ide_actor.IdeActor("participant")),
        ({"actor_kind": "other_agent", "actor_run_id": RUN_ID}, ide_actor.IdeActor("other_agent")),
        (MARK, ide_actor.IdeActor("study_agent", RUN_ID, CHAT_ID)),
        ({"actor_kind": "study_agent", "actor_run_id": 7, "actor_session_id": "x" * 300},
         ide_actor.IdeActor("study_agent")),
        ({"actor_kind": "unknown", "actor_reason": "conflict"}, ide_actor.IdeActor("unknown")),
        ({}, ide_actor.IdeActor("unknown")),  # stored before the plugin marked events
        ({"actor_kind": "Participant"}, ide_actor.IdeActor("unknown")),
        ({"actor_kind": "user"}, ide_actor.IdeActor("unknown")),
        ({"actor_kind": ["participant"]}, ide_actor.IdeActor("unknown")),
        (None, ide_actor.IdeActor("unknown")),
    ],
)
def test_a_missing_or_invalid_mark_reads_as_unknown(payload, expected):
    assert ide_actor.ide_actor(payload) == expected


def test_the_mark_applies_to_ide_events_from_the_ide_only():
    assert ide_actor.is_ide_event("ide.document.changed", "ide")
    assert not ide_actor.is_ide_event("ide.file.saved", "acp")  # an agent fs/write_text_file
    assert not ide_actor.is_ide_event("agent.tool.completed", "ide")


@pytest.mark.parametrize(
    "counts, expected",
    [
        ({}, 0),  # no IDE edits
        ({"unmarked": 3}, None),  # all unmarked: not attributable
        # Mixed (review M3): the unmarked ones may be the participant's too, so any
        # count would be too low; not attributable either.
        ({"unmarked": 3, "participant": 2}, None),
        ({"unmarked": 1, "participant": 20}, None),
        ({"unmarked": 3, "unknown": 1}, None),
        ({"participant": 2, "study_agent": 1, "other_agent": 1, "unknown": 1}, 2),  # all marked
        ({"study_agent": 2, "unknown": 1}, 0),  # all marked, none the participant's
        ({"participant": 2, "unmarked": 0}, 2),
    ],
)
def test_participant_edits_are_none_when_any_edit_is_unmarked(counts, expected):
    assert ide_actor.participant_edits(counts) == expected


def test_an_invalid_mark_reads_as_unknown_but_counts_as_unmarked():
    assert ide_actor.actor_kind("Participant") == "unknown"
    assert ide_actor.actor_bucket("Participant") == "unmarked"
    assert ide_actor.actor_bucket(None) == "unmarked"
    assert ide_actor.actor_bucket("unknown") == "unknown"
