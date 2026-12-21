"""Persistence helpers and an in-memory test double for ingestion.

The SQLAlchemy store takes a caller-supplied ``Session`` and stages its writes:
``insert_events`` and ``record_batch_receipt`` never commit, so the ingestion
service can persist the accepted events and the immutable batch receipt in one
transaction and return the ACK only after ``commit``. ``FakeIngestionStore`` is
a pure in-memory double that mirrors the same commit/rollback semantics (and
enforces unique event ids/digest conflicts), so atomicity is machine-testable
without PostgreSQL.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Optional, Sequence

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

from database.research_schemas import (
    ResearchEvent,
    TelemetryBatchReceipt,
)

from .errors import IntegrityConflictError, ReceiptConflictError, StoreUnavailable
from .models import BatchReceipt, IngestionStore, ResearchEventRecord

logger = logging.getLogger(__name__)

__all__ = [
    "FakeIngestionStore",
    "IngestionStore",
    "SqlAlchemyIngestionStore",
    "get_receipt_by_id",
    "row_to_record",
]


class FakeIngestionStore:
    """In-memory ingestion store for deterministic tests.

    Writes are staged until :meth:`commit`, so a failed commit (or a mid-batch
    error) leaves the committed state untouched. ``fail_inserts`` simulates a
    transient failure while staging events, ``fail_receipts`` while staging the
    receipt and ``fail_commit`` at commit time.
    """

    def __init__(self) -> None:
        self._events: dict[uuid.UUID, ResearchEventRecord] = {}
        self._receipts: dict[uuid.UUID, BatchReceipt] = {}
        self._staged_events: dict[uuid.UUID, ResearchEventRecord] = {}
        self._staged_receipts: dict[uuid.UUID, BatchReceipt] = {}
        self.fail_inserts = False
        self.fail_receipts = False
        self.fail_commit = False

    # -- events -----------------------------------------------------------

    def get_stored_digests(
        self, event_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Return ``{event_id: digest}`` for event ids already committed."""
        return {
            event_id: self._events[event_id].digest
            for event_id in event_ids
            if event_id in self._events
        }

    def insert_events(self, records: Sequence[ResearchEventRecord]) -> list[uuid.UUID]:
        """Stage records, enforcing unique ids and digests.

        A same-id/same-digest insert is a no-op (idempotent); a same-id/different
        digest raises :class:`IntegrityConflictError`. Like the database, a
        reused ``(session, emitter, sequence)`` key is NOT a conflict (C-01):
        both facts are stored. ``fail_inserts`` simulates a transiently
        unavailable store.
        """
        if self.fail_inserts:
            raise StoreUnavailable("in-memory store is unavailable")

        inserted: list[uuid.UUID] = []
        for record in records:
            existing = self._events.get(record.event_id)
            if existing is not None:
                if existing.digest != record.digest:
                    raise IntegrityConflictError(
                        record.event_id, existing.digest, record.digest
                    )
                continue
            self._staged_events[record.event_id] = record
            inserted.append(record.event_id)
        return inserted

    def stored_events(self) -> list[ResearchEventRecord]:
        """Return the committed records (test introspection)."""
        return list(self._events.values())

    def event_count(self) -> int:
        """Number of committed canonical facts."""
        return len(self._events)

    # -- receipts ---------------------------------------------------------

    def record_batch_receipt(self, receipt: BatchReceipt) -> None:
        """Stage a receipt; the committed receipt for a batch is immutable."""
        if self.fail_receipts:
            raise StoreUnavailable("in-memory receipt store is unavailable")
        self._staged_receipts[receipt.batch_id] = receipt

    def get_receipt(self, batch_id: uuid.UUID) -> Optional[BatchReceipt]:
        """Fetch the committed immutable receipt for a batch, or ``None``."""
        return self._receipts.get(batch_id)

    # -- transaction boundary --------------------------------------------

    def commit(self) -> None:
        """Make every staged write durable, atomically."""
        if self.fail_commit:
            raise StoreUnavailable("in-memory commit failed")
        # The batch id is unique: a committed receipt for the same batch wins
        # and this commit must not replace it.
        for batch_id, receipt in self._staged_receipts.items():
            existing = self._receipts.get(batch_id)
            if existing is not None and existing.receipt_id != receipt.receipt_id:
                raise ReceiptConflictError(batch_id)
        for key, record in self._staged_events.items():
            self._events.setdefault(key, record)
        for batch_id, receipt in self._staged_receipts.items():
            self._receipts.setdefault(batch_id, receipt)
        self._staged_events.clear()
        self._staged_receipts.clear()

    def rollback(self) -> None:
        """Discard every staged write, leaving committed state unchanged."""
        self._staged_events.clear()
        self._staged_receipts.clear()

    # -- emitter cursors --------------------------------------------------

    def get_emitter_cursor(
        self, emitter_id: str, research_session_id: Optional[uuid.UUID]
    ) -> Optional[int]:
        """Return the max committed sequence for an emitter, or ``None``."""
        sequences = [
            record.emitter_sequence
            for record in self._events.values()
            if record.emitter_id == emitter_id
            and record.research_session_id == research_session_id
        ]
        return max(sequences) if sequences else None


def row_to_record(row: ResearchEvent) -> ResearchEventRecord:
    """Rehydrate a stored event row into the record model.

    The complete ``envelope_json`` document is the authority; the searchable
    scalar columns are read alongside it (they are derived from the same envelope
    at insert time).
    """
    data = {
        name: getattr(row, name)
        for name in ResearchEventRecord.model_fields
        if name != "envelope"
    }
    data["envelope"] = row.envelope_json or {}
    return ResearchEventRecord.model_validate(data)


class SqlAlchemyIngestionStore:
    """SQLAlchemy-backed ingestion store with an explicit transaction boundary."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def get_stored_digests(
        self, event_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, str]:
        """Return ``{event_id: digest}`` for already-stored event ids."""
        if not event_ids:
            return {}
        statement = select(ResearchEvent.event_id, ResearchEvent.digest).where(
            ResearchEvent.event_id.in_(list(event_ids))
        )
        return {row[0]: row[1] for row in self.session.execute(statement).all()}

    def insert_events(self, records: Sequence[ResearchEventRecord]) -> list[uuid.UUID]:
        """Stage insert-only event persistence (unique ``event_id``).

        ``ON CONFLICT DO NOTHING`` makes a concurrent duplicate a no-op rather
        than aborting the transaction, so the digest-identity check (performed
        inside the same transaction) remains authoritative and an existing fact
        is never overwritten. ``event_id`` is the only unique key on the table
        (C-01 dropped the emitter-sequence constraint), so any other integrity
        error is a genuine store failure and is reported retryable.
        """
        if not records:
            return []
        try:
            values = [
                {
                    "event_id": record.event_id,
                    "schema_version": record.schema_version,
                    "event_type": record.event_type,
                    "source": record.source,
                    "study_id": record.study_id,
                    "enrollment_id": record.enrollment_id,
                    "research_session_id": record.research_session_id,
                    "agent_run_id": record.agent_run_id,
                    "emitter_id": record.emitter_id,
                    "emitter_sequence": record.emitter_sequence,
                    "occurred_at": record.occurred_at,
                    "digest": record.digest,
                    "accepted_at": record.accepted_at,
                    "retention_state": record.retention_state,
                    "envelope_json": record.envelope,
                }
                for record in records
            ]
            statement = pg_insert(ResearchEvent).values(values)
            statement = statement.on_conflict_do_nothing(
                index_elements=["event_id"]
            )
            self.session.execute(statement)
        except IntegrityError as error:
            self.session.rollback()
            # A persistent violation (an FK after manual data surgery, ...) would
            # otherwise retry forever showing only STORE_UNAVAILABLE in the ack log.
            logger.warning("research_event insert hit an integrity constraint: %s", error)
            raise StoreUnavailable("event store is unavailable") from error
        except SQLAlchemyError as error:
            raise StoreUnavailable("event store is unavailable") from error
        return [record.event_id for record in records]

    def record_batch_receipt(self, receipt: BatchReceipt) -> bool:
        """Stage a receipt if the batch has none (immutable, retry-safe).

        Returns ``True`` when this call inserted the receipt and ``False`` when
        a concurrent submission already owned ``batch_id``.
        """
        try:
            statement = (
                pg_insert(TelemetryBatchReceipt)
                .values(
                    receipt_id=receipt.receipt_id,
                    batch_id=str(receipt.batch_id),
                    enrollment_id=receipt.enrollment_id,
                    research_session_id=receipt.research_session_id,
                    accepted_at=receipt.accepted_at,
                    receipt_json=receipt.ack.model_dump(mode="json"),
                )
                .on_conflict_do_nothing(index_elements=["batch_id"])
                .returning(TelemetryBatchReceipt.receipt_id)
            )
            inserted = self.session.execute(statement).scalar_one_or_none()
            return inserted is not None
        except SQLAlchemyError as error:
            raise StoreUnavailable("receipt store is unavailable") from error

    def commit(self) -> None:
        """Commit the whole batch (events + receipt) atomically."""
        try:
            self.session.commit()
        except IntegrityError as error:
            self.session.rollback()
            # A concurrent same-batch commit is handled with ON CONFLICT DO
            # NOTHING, so an integrity error here is a genuine store failure
            # (for example a globally reused event id): never a false accept.
            raise StoreUnavailable(
                "event insert hit a database integrity constraint"
            ) from error
        except SQLAlchemyError as error:
            self.session.rollback()
            raise StoreUnavailable("event store is unavailable") from error

    def rollback(self) -> None:
        """Discard the current transaction."""
        self.session.rollback()

    def get_receipt(self, batch_id: uuid.UUID) -> Optional[BatchReceipt]:
        """Fetch the immutable receipt for a batch, or ``None``."""
        statement = select(TelemetryBatchReceipt).where(
            TelemetryBatchReceipt.batch_id == str(batch_id)
        )
        row = self.session.execute(statement).scalars().first()
        if row is None:
            return None
        from .models import TelemetryBatchAckV1

        return BatchReceipt(
            receipt_id=row.receipt_id,
            batch_id=uuid.UUID(str(row.batch_id)),
            enrollment_id=row.enrollment_id,
            research_session_id=row.research_session_id,
            accepted_at=row.accepted_at,
            ack=TelemetryBatchAckV1.model_validate(row.receipt_json),
        )

    def get_emitter_cursor(
        self, emitter_id: str, research_session_id: Optional[uuid.UUID]
    ) -> Optional[int]:
        """Return the max stored sequence for an emitter, or ``None``.

        The cursor is a pure projection of the event store, so no cursor row is
        persisted: ``max(emitter_sequence)`` for the ``(emitter, session)``.
        """
        statement = select(func.max(ResearchEvent.emitter_sequence)).where(
            ResearchEvent.emitter_id == emitter_id,
            ResearchEvent.research_session_id == research_session_id,
        )
        value = self.session.execute(statement).scalar()
        return int(value) if value is not None else None


def get_receipt_by_id(
    session: Session, receipt_id: uuid.UUID
) -> Optional[BatchReceipt]:
    """Fetch an immutable receipt by its receipt id, or ``None``."""
    statement = select(TelemetryBatchReceipt).where(
        TelemetryBatchReceipt.receipt_id == receipt_id
    )
    row = session.execute(statement).scalars().first()
    if row is None:
        return None
    from .models import TelemetryBatchAckV1

    return BatchReceipt(
        receipt_id=row.receipt_id,
        batch_id=uuid.UUID(str(row.batch_id)),
        enrollment_id=row.enrollment_id,
        research_session_id=row.research_session_id,
        accepted_at=row.accepted_at,
        ack=TelemetryBatchAckV1.model_validate(row.receipt_json),
    )
