"""Who made an IDE event: the one read rule for the plugin's actor mark.

The IDE plugin marks every ``ide.*`` event from source ``ide`` with four payload
keys (design: ``decisions/09-actor-attribution-design.md`` of the study-hardening
run): ``actor_kind`` (participant, study_agent, other_agent or unknown),
``actor_reason``, ``actor_run_id`` (study agent only) and ``actor_session_id``
(the chat, when exactly one matches). A wrong mark must fail towards
``unknown``, never towards the participant or a study agent, so every reader
goes through this module:

* a missing, mistyped or unrecognised ``actor_kind`` reads as ``unknown``. That
  includes every IDE event stored before the plugin marked them;
* the run and chat ids are read only for a ``study_agent`` mark, and only when
  they are short strings.

Counts keep the difference, though: an edit with no valid mark at all is
``unmarked`` (an older plugin), one the plugin marked ``unknown`` is ``unknown``.
When every IDE edit of a participant, a day or a study is unmarked, its
participant edit count is not attributable: ``None``, never ``0``
(:func:`participant_edits`).

The keys are deliberately not called ``actor``: both privacy filters classify
``actor_kind``/``actor_reason``/``actor_run_id``/``actor_session_id`` as
BEHAVIORAL, while a bare ``actor`` would be CONTENT and be dropped or rejected.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from sqlalchemy import case

__all__ = [
    "ACTOR_KINDS",
    "EDIT_BUCKETS",
    "ACTOR_KIND_KEY",
    "ACTOR_REASON_KEY",
    "ACTOR_RUN_ID_KEY",
    "ACTOR_SESSION_ID_KEY",
    "IdeActor",
    "OTHER_AGENT",
    "PARTICIPANT",
    "STUDY_AGENT",
    "UNKNOWN",
    "UNMARKED",
    "actor_breakdown",
    "actor_bucket",
    "actor_bucket_sql",
    "actor_kind",
    "ide_actor",
    "is_ide_event",
    "participant_edits",
]

PARTICIPANT = "participant"
STUDY_AGENT = "study_agent"
OTHER_AGENT = "other_agent"
UNKNOWN = "unknown"
#: The values a mark can carry, in display order.
ACTOR_KINDS: tuple[str, ...] = (PARTICIPANT, STUDY_AGENT, OTHER_AGENT, UNKNOWN)
#: Count bucket for an edit without a valid mark (it still *reads* as ``unknown``).
UNMARKED = "unmarked"
#: Breakdown keys, in display order.
EDIT_BUCKETS: tuple[str, ...] = (*ACTOR_KINDS, UNMARKED)

ACTOR_KIND_KEY = "actor_kind"
ACTOR_REASON_KEY = "actor_reason"
ACTOR_RUN_ID_KEY = "actor_run_id"
ACTOR_SESSION_ID_KEY = "actor_session_id"

IDE_SOURCE = "ide"
_MAX_ID_LENGTH = 256


def is_ide_event(event_type: Any, source: Any) -> bool:
    """Whether the actor mark applies: an ``ide.*`` event from the IDE collector."""
    return source == IDE_SOURCE and isinstance(event_type, str) and event_type.startswith("ide.")


def actor_kind(value: Any) -> str:
    """The actor a stored ``actor_kind`` value reads as; anything unrecognised is ``unknown``."""
    return value if isinstance(value, str) and value in ACTOR_KINDS else UNKNOWN


def _short_id(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if 0 < len(value) <= _MAX_ID_LENGTH else None


@dataclass(frozen=True, slots=True)
class IdeActor:
    """The actor of one IDE event, as every reader sees it."""

    kind: str = UNKNOWN
    run_id: Optional[str] = None
    chat_id: Optional[str] = None


def ide_actor(payload: Any) -> IdeActor:
    """Read the mark from an IDE event's payload (missing or invalid: ``unknown``)."""
    if not isinstance(payload, Mapping):
        return IdeActor()
    kind = actor_kind(payload.get(ACTOR_KIND_KEY))
    if kind != STUDY_AGENT:
        return IdeActor(kind=kind)
    return IdeActor(
        kind=kind,
        run_id=_short_id(payload.get(ACTOR_RUN_ID_KEY)),
        chat_id=_short_id(payload.get(ACTOR_SESSION_ID_KEY)),
    )


def actor_bucket(value: Any) -> str:
    """The count bucket of a stored ``actor_kind``: the mark, or ``unmarked`` when not valid."""
    return value if isinstance(value, str) and value in ACTOR_KINDS else UNMARKED


def actor_breakdown(counts: Optional[Mapping[str, int]] = None) -> dict[str, int]:
    """Counts per bucket in display order, every bucket present (0 when absent)."""
    counts = counts or {}
    return {bucket: int(counts.get(bucket, 0) or 0) for bucket in EDIT_BUCKETS}


def participant_edits(counts: Optional[Mapping[str, int]]) -> Optional[int]:
    """The participant's own edits in a breakdown, or ``None`` when not attributable.

    Not attributable means at least one IDE edit in the scope (a participant, a
    day, the study) carries no valid mark: it came from a plugin that did not mark
    edits, and may well have been the participant's own, so any count would be too
    low (a plugin upgraded mid-study leaves the days before it unmarked). No edits
    at all is ``0``; the by-actor breakdown keeps every count either way.
    """
    breakdown = actor_breakdown(counts)
    if breakdown[UNMARKED]:
        return None
    return breakdown[PARTICIPANT]


def actor_bucket_sql(stored_kind: Any) -> Any:
    """The SQL form of :func:`actor_bucket` for a text expression of ``payload.actor_kind``."""
    return case((stored_kind.in_(list(ACTOR_KINDS)), stored_kind), else_=UNMARKED)
