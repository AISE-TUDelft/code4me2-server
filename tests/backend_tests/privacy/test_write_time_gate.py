"""An opt-out discards the request rows a writer stored just before it.

The decision lives in ``privacy.collection.discard_if_opted_out`` and is tested
here in-process against PostgreSQL. The classic storage tasks that called it at
write time were removed together with the classic completion and chat.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from privacy import collection

from ..research._ui_overhaul_seed import seed_account


@pytest.fixture
def request_rows(session_factory):
    ids = {name: uuid.uuid4() for name in ("session", "project", "context", "contextual", "behavioral", "chat")}
    with session_factory() as db:
        user_id = seed_account(db, "writer@example.org")
        params = {**ids, "user_id": user_id}
        for statement in (
            "INSERT INTO public.session (session_id, user_id, start_time) VALUES (:session, :user_id, now())",
            "INSERT INTO public.project (project_id, project_name, created_at) VALUES (:project, 'demo', now())",
            "INSERT INTO public.context (context_id, prefix) VALUES (:context, 'secret = ')",
            "INSERT INTO public.contextual_telemetry (contextual_telemetry_id, version_id, trigger_type_id, "
            "language_id) VALUES (:contextual, 1, 1, 1)",
            "INSERT INTO public.behavioral_telemetry (behavioral_telemetry_id) VALUES (:behavioral)",
        ):
            db.execute(text(statement), params)
        db.commit()
    return session_factory, user_id, ids


def _counts(session_factory, ids):
    tables = (
        ("context", "context_id", "context"),
        ("contextual_telemetry", "contextual_telemetry_id", "contextual"),
        ("behavioral_telemetry", "behavioral_telemetry_id", "behavioral"),
        ("chat", "chat_id", "chat"),
        ("meta_query", "session_id", "session"),
    )
    with session_factory() as db:
        return {
            table: db.execute(
                text(f"SELECT count(*) FROM public.{table} WHERE {column} = :id"), {"id": ids[key]}
            ).scalar_one()
            for table, column, key in tables
        }


def _opt_out(session_factory, user_id):
    with session_factory() as db:
        collection.opt_out(db, user_id)
        db.commit()


def _discard(session_factory, user_id, ids):
    with session_factory() as db:
        discarded = collection.discard_if_opted_out(
            db,
            user_id,
            context_id=ids["context"],
            contextual_telemetry_id=ids["contextual"],
            behavioral_telemetry_id=ids["behavioral"],
        )
        db.commit()
    return discarded


def test_a_collecting_account_keeps_its_request_rows(request_rows):
    session_factory, user_id, ids = request_rows

    assert _discard(session_factory, user_id, ids) is False
    assert _counts(session_factory, ids) == {
        "context": 1, "contextual_telemetry": 1, "behavioral_telemetry": 1, "chat": 0, "meta_query": 0,
    }


def test_a_request_accepted_before_the_opt_out_is_discarded(request_rows):
    session_factory, user_id, ids = request_rows
    _opt_out(session_factory, user_id)

    assert _discard(session_factory, user_id, ids) is True
    assert set(_counts(session_factory, ids).values()) == {0}
