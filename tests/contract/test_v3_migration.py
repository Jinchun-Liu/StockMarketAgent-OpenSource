"""Compile both directions with the PostgreSQL dialect, without a live database."""

import re
from io import StringIO

import pytest
from alembic import command
from alembic.config import Config

pytestmark = pytest.mark.contract


def _workbench_sql(*, downgrade: bool = False) -> str:
    output = StringIO()
    config = Config(output_buffer=output)
    config.set_main_option("script_location", "infra/migrations")
    config.attributes["database_url"] = "postgresql+asyncpg://localhost/offline"
    if downgrade:
        command.downgrade(config, "20261215_0022:20260908_0021", sql=True)
    else:
        command.upgrade(config, "20260908_0021:20261215_0022", sql=True)
    return " ".join(output.getvalue().split())


def test_v3_migration_is_isolated_and_reversible() -> None:
    upgrade = _workbench_sql()
    tables = re.findall(r"CREATE TABLE (\w+)", upgrade)
    assert set(tables) == {
        "v3_canonical_disclosures",
        "v3_canonical_disclosure_chunks",
        "v3_canonical_vectors",
        "v3_user_materials",
        "v3_research_templates",
        "v3_research_sessions",
        "v3_session_evidence_bindings",
        "v3_run_records",
        "v3_run_events",
        "v3_outbox_messages",
        "v3_report_versions",
        "v3_budget_accounts",
        "v3_budget_ledger_entries",
        "v3_hypotheses",
        "v3_hypothesis_reviews",
        "v3_lesson_candidates",
        "v3_deletion_tombstones",
    }
    assert not re.search(r"(ALTER|DROP) TABLE ", upgrade)
    downgrade = _workbench_sql(downgrade=True)
    assert re.findall(r"DROP TABLE (\w+)", downgrade) == tables[::-1]
    assert sorted(re.findall(r"DROP FUNCTION (\w+)", downgrade)) == sorted(
        re.findall(r"CREATE FUNCTION (\w+)", upgrade)
    )
    assert "CASCADE" not in downgrade


def test_v3_migration_preserves_owner_and_accounting_boundaries() -> None:
    sql = _workbench_sql()
    for invariant in (
        "UNIQUE (source_id, document_key, revision_no, parser_version)",
        "PRIMARY KEY (chunk_id, encoder_version)",
        "PRIMARY KEY (session_id, seq)",
        "last_seq = NEW.seq - 1 AND deleted_at IS NULL",
        "UNIQUE (hypothesis_id, rule_version, source_revision_hash)",
        "FOREIGN KEY (owner_actor_id, material_id)",
        "FOREIGN KEY (owner_actor_id, session_id, run_id)",
        "source_session_id uuid NOT NULL",
        "NEW.linked_session_id := NEW.source_session_id",
        "NEW.source_session_id IS DISTINCT FROM OLD.source_session_id",
        "FOREIGN KEY (owner_actor_id, linked_session_id, source_report_version)",
        "ON DELETE SET NULL (linked_session_id)",
        "CHECK ((trigger_kind = 'scheduled_date') = (scheduled_at IS NOT NULL))",
        "NEW.scheduled_at IS DISTINCT FROM OLD.scheduled_at",
        "next_review_at timestamptz",
        "BEFORE UPDATE ON v3_report_versions",
        "expires_at timestamptz NOT NULL DEFAULT now() + interval '168 hours'",
        "UNIQUE (owner_actor_id, account_id, call_id, entry_kind)",
        "settled_units + reserved_units + ambiguous_hold_units <= limit_units",
    ):
        assert invariant in sql
    assert set(re.findall(r"(\w+_units) numeric NOT NULL", sql)) == {
        "limit_units",
        "settled_units",
        "reserved_units",
        "ambiguous_hold_units",
        "amount_units",
    }
