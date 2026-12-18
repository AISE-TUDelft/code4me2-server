"""add hot-path composite/FK indexes and drop redundant duplicate indexes

Revision ID: e7a9c4b2d1f0
Revises: d41e7c9a2b6f
Create Date: 2026-12-18 10:45:00

Adds composite indexes matching study analytics, trace lookup, dashboard, budget
reservation, and kill-switch query shapes, plus missing foreign-key indexes,
while dropping indexes that duplicate an existing primary key, unique
constraint, or leading column of a composite index.

Uses PostgreSQL `CONCURRENTLY` inside an Alembic `autocommit_block()` so live
study telemetry ingestion is never blocked by table locks during rollout.
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = "e7a9c4b2d1f0"
down_revision = "d41e7c9a2b6f"
branch_labels = None
depends_on = None

_NEW_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "idx_research_event_study_occurred_at",
        "ON public.research_event (study_id, occurred_at)",
    ),
    (
        "idx_research_event_study_enrollment_occurred_at",
        "ON public.research_event (study_id, enrollment_id, occurred_at) "
        "WHERE retention_state <> 'DELETED'",
    ),
    (
        "idx_research_event_study_enrollment_chat_session",
        "ON public.research_event "
        "(study_id, enrollment_id, (envelope_json->'payload'->>'session_id')) "
        "WHERE retention_state <> 'DELETED' "
        "AND (envelope_json->'payload'->>'session_id') IS NOT NULL "
        "AND octet_length(envelope_json->'payload'->>'session_id') <= 256",
    ),
    (
        "idx_inference_reservation_enrollment_reserved_at",
        "ON public.inference_reservation (enrollment_id, reserved_at)",
    ),
    (
        "idx_inference_reservation_enrollment_open_deadline",
        "ON public.inference_reservation (enrollment_id, deadline_at) "
        "WHERE state = 'RESERVED'",
    ),
    (
        "idx_research_record_kind_scope",
        "ON public.research_record (kind, scope_type, scope_id)",
    ),
    (
        "idx_research_record_kind_study_occurred_at",
        "ON public.research_record (kind, study_id, occurred_at)",
    ),
    (
        "idx_research_session_study_state",
        "ON public.research_session (study_id, state)",
    ),
    (
        "idx_telemetry_batch_receipt_enrollment_id",
        "ON public.telemetry_batch_receipt (enrollment_id)",
    ),
    (
        "idx_agent_task_owner_created_at",
        "ON public.agent_task (owner_user_id, created_at)",
    ),
    (
        "idx_agent_task_created_at",
        "ON public.agent_task (created_at)",
    ),
    (
        "idx_agent_task_funding_owner_user_id",
        "ON public.agent_task (funding_owner_user_id)",
    ),
    (
        "idx_agent_profile_release_id",
        "ON public.agent_profile (release_id)",
    ),
    (
        "idx_agent_profile_connection_id",
        "ON public.agent_profile (connection_id)",
    ),
)

_DROPPED_REDUNDANT_INDEXES: tuple[tuple[str, str], ...] = (
    ("idx_research_event_session_id", "ON public.research_event (research_session_id)"),
    ("idx_research_participant_account_id", "ON public.research_participant (account_id)"),
    ("idx_research_enrollment_participant_id", "ON public.research_enrollment (participant_id)"),
    ("idx_study_assignment_enrollment_id", "ON public.study_assignment (enrollment_id)"),
    ("idx_research_retention_job_enrollment", "ON public.research_retention_job (enrollment_id)"),
    ("idx_research_record_kind", "ON public.research_record (kind)"),
    ("idx_research_session_study_id", "ON public.research_session (study_id)"),
    ("idx_user_email", 'ON public."user" (email)'),
    ("idx_project_users_project_id", "ON public.project_users (project_id)"),
    ("idx_session_projects_session_id", "ON public.session_projects (session_id)"),
    ("idx_had_generation_meta_query_model", "ON public.had_generation (meta_query_id, model_id)"),
    (
        "idx_ground_truth_completion_query_timestamp",
        "ON public.ground_truth (completion_query_id, truth_timestamp)",
    ),
    ("idx_agent_profile_owner_user_id", "ON public.agent_profile (owner_user_id)"),
    ("idx_agent_task_owner_user_id", "ON public.agent_task (owner_user_id)"),
    ("idx_agent_event_task_id", "ON public.agent_event (task_id)"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name, definition in _NEW_INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} {definition}")
        for index_name, _ in _DROPPED_REDUNDANT_INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{index_name}")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name, definition in _DROPPED_REDUNDANT_INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} {definition}")
        for index_name, _ in _NEW_INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{index_name}")
