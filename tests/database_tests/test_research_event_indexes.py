"""TSCH-06: the research_event supporting indexes exist in the model and the
migrations (no database required)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from database.research_schemas import ResearchEvent

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS = PROJECT_ROOT / "src" / "database" / "migration" / "versions"
MIGRATION_PATH = VERSIONS / "8a0084080b46_consolidated_schema.py"
INDEX_MIGRATION_PATH = VERSIONS / "e7a9c4b2d1f0_optimize_indexes.py"

SUPPORTING_INDEXES = (
    ("idx_research_event_agent_run_id", "agent_run_id"),
    ("idx_research_event_retention_state", "retention_state"),
)
# Study lookups: since e7a9c4b2d1f0 the composite index leads with study_id and
# replaces the single-column idx_research_event_study_id.
STUDY_INDEX = ("idx_research_event_study_occurred_at", ["study_id", "occurred_at"])
REPLACED_STUDY_INDEX = ("idx_research_event_study_id", "study_id")


def _index_migration():
    spec = importlib.util.spec_from_file_location("optimize_indexes", INDEX_MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_research_event_supporting_indexes_are_declared_on_the_model():
    indexes = {
        index.name: [column.name for column in index.columns]
        for index in ResearchEvent.__table__.indexes
    }
    missing = sorted(name for name, _ in SUPPORTING_INDEXES if name not in indexes)
    assert missing == [], f"missing research_event indexes: {missing}"
    name, columns = STUDY_INDEX
    assert indexes.get(name) == columns, f"{name} must index {columns}"
    assert REPLACED_STUDY_INDEX[0] not in indexes


def test_consolidated_migration_creates_and_drops_the_supporting_indexes():
    migration = MIGRATION_PATH.read_text()
    for name, column in (*SUPPORTING_INDEXES, REPLACED_STUDY_INDEX):
        assert (
            f"op.create_index('{name}', 'research_event', ['{column}']" in migration
        ), f"{name} is not created by the consolidated migration"
        assert (
            f"op.drop_index('{name}', table_name='research_event'" in migration
        ), f"{name} is not dropped by the consolidated migration"


def test_the_study_index_is_replaced_by_the_composite_one_not_dropped_alone():
    module = _index_migration()
    created = dict(module._NEW_INDEXES)
    dropped = dict(module._DROPPED_REDUNDANT_INDEXES)
    name, columns = STUDY_INDEX
    assert created[name] == f"ON public.research_event ({', '.join(columns)})"
    replaced, column = REPLACED_STUDY_INDEX
    # The downgrade rebuilds it from this definition.
    assert dropped[replaced] == f"ON public.research_event ({column})"
