"""Add isolated v3 research workbench storage.

Revision ID: 20261215_0022
Revises: 20260908_0021
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261215_0022"
down_revision: str | None = "20260908_0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Public disclosures and vectors have no user owner. Only the bindings below
# convey access. Removing a binding never cascades to a shared canonical copy.
UPGRADE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE v3_canonical_disclosures (
        disclosure_id uuid CONSTRAINT v3_disclosure_pk PRIMARY KEY,
        source_id text NOT NULL,
        document_key text NOT NULL,
        revision_no integer NOT NULL CHECK (revision_no >= 1),
        parser_version text NOT NULL,
        disclosed_at timestamptz NOT NULL,
        known_at timestamptz NOT NULL,
        period_start date NOT NULL,
        period_end date NOT NULL,
        object_ref text NOT NULL,
        rights_ref text NOT NULL,
        logical_bytes bigint NOT NULL CHECK (logical_bytes >= 0),
        CONSTRAINT v3_disclosure_period_ck CHECK (period_start <= period_end),
        CONSTRAINT v3_disclosure_revision_uq
            UNIQUE (source_id, document_key, revision_no, parser_version)
    )
    """,
    """
    CREATE INDEX v3_disclosure_pit_idx
        ON v3_canonical_disclosures (source_id, document_key, known_at DESC, disclosed_at)
    """,
    """
    CREATE TABLE v3_canonical_disclosure_chunks (
        chunk_id uuid CONSTRAINT v3_chunk_pk PRIMARY KEY,
        disclosure_id uuid NOT NULL CONSTRAINT v3_chunk_disclosure_fk
            REFERENCES v3_canonical_disclosures (disclosure_id) ON DELETE CASCADE,
        chunk_no integer NOT NULL CHECK (chunk_no >= 0),
        location_json jsonb NOT NULL,
        text_content text NOT NULL,
        CONSTRAINT v3_disclosure_chunk_uq UNIQUE (disclosure_id, chunk_no)
    )
    """,
    """
    CREATE TABLE v3_canonical_vectors (
        chunk_id uuid NOT NULL CONSTRAINT v3_vector_chunk_fk
            REFERENCES v3_canonical_disclosure_chunks (chunk_id) ON DELETE CASCADE,
        encoder_version text NOT NULL,
        embedding vector NOT NULL,
        CONSTRAINT v3_vector_pk PRIMARY KEY (chunk_id, encoder_version)
    )
    """,
    """
    CREATE TABLE v3_user_materials (
        material_id uuid CONSTRAINT v3_material_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        kind text NOT NULL CHECK (kind IN ('pdf', 'xlsx', 'csv', 'png', 'jpeg', 'public_url')),
        name text NOT NULL,
        object_ref text NOT NULL,
        logical_bytes bigint NOT NULL CHECK (logical_bytes BETWEEN 0 AND 20971520),
        selected_pages integer[] NOT NULL DEFAULT '{}',
        selected_sheets text[] NOT NULL DEFAULT '{}',
        parse_cache_ref text,
        parse_result_json jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL DEFAULT now() + interval '168 hours',
        deleted_at timestamptz,
        purge_status text NOT NULL DEFAULT 'active'
            CHECK (purge_status IN ('active', 'pending', 'failed', 'purged')),
        CONSTRAINT v3_material_owner_uq UNIQUE (owner_actor_id, material_id)
    )
    """,
    """
    CREATE INDEX v3_material_expiry_idx ON v3_user_materials (expires_at)
        WHERE purge_status <> 'purged'
    """,
    """
    CREATE TABLE v3_research_templates (
        template_id uuid CONSTRAINT v3_template_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        name text NOT NULL,
        preferences_json jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE INDEX v3_template_owner_idx ON v3_research_templates (owner_actor_id, updated_at DESC)
    """,
    """
    CREATE TABLE v3_research_sessions (
        session_id uuid CONSTRAINT v3_session_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        idempotency_key text NOT NULL,
        request_hash text NOT NULL,
        request_json jsonb NOT NULL,
        permission_snapshot_json jsonb NOT NULL,
        parent_session_id uuid,
        parent_report_version integer CHECK (parent_report_version >= 1),
        as_of timestamptz NOT NULL,
        model_mode text NOT NULL CHECK (model_mode IN ('live_astra', 'offline_deterministic')),
        data_authenticity text NOT NULL
            CHECK (data_authenticity IN ('licensed_real', 'synthetic_demo', 'dev_only_unverified')),
        execution_status text NOT NULL DEFAULT 'queued'
            CHECK (execution_status IN ('queued', 'running', 'paused', 'succeeded', 'cancelled', 'failed')),
        completeness_status text NOT NULL DEFAULT 'pending'
            CHECK (completeness_status IN ('pending', 'full', 'partial', 'insufficient_evidence')),
        directive_version bigint NOT NULL DEFAULT 1 CHECK (directive_version >= 1),
        lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        last_seq bigint NOT NULL DEFAULT 0 CHECK (last_seq >= 0),
        created_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL DEFAULT now() + interval '168 hours',
        deleted_at timestamptz,
        CONSTRAINT v3_session_owner_uq UNIQUE (owner_actor_id, session_id),
        CONSTRAINT v3_session_replay_uq UNIQUE (owner_actor_id, idempotency_key),
        CONSTRAINT v3_session_parent_fk FOREIGN KEY (owner_actor_id, parent_session_id)
            REFERENCES v3_research_sessions (owner_actor_id, session_id)
            ON DELETE SET NULL (parent_session_id)
    )
    """,
    """
    CREATE INDEX v3_session_history_idx
        ON v3_research_sessions (owner_actor_id, created_at DESC, session_id)
        WHERE deleted_at IS NULL
    """,
    """
    CREATE INDEX v3_session_expiry_idx ON v3_research_sessions (expires_at)
        WHERE deleted_at IS NULL
    """,
    """
    CREATE TABLE v3_session_evidence_bindings (
        owner_actor_id text NOT NULL,
        session_id uuid NOT NULL,
        evidence_id text NOT NULL,
        chunk_id uuid CONSTRAINT v3_binding_chunk_fk
            REFERENCES v3_canonical_disclosure_chunks (chunk_id),
        material_id uuid,
        locator_json jsonb NOT NULL,
        permissions_json jsonb NOT NULL,
        CONSTRAINT v3_binding_pk PRIMARY KEY (session_id, evidence_id),
        CONSTRAINT v3_binding_source_ck CHECK (num_nonnulls(chunk_id, material_id) = 1),
        CONSTRAINT v3_binding_session_fk FOREIGN KEY (owner_actor_id, session_id)
            REFERENCES v3_research_sessions (owner_actor_id, session_id) ON DELETE CASCADE,
        CONSTRAINT v3_binding_material_fk FOREIGN KEY (owner_actor_id, material_id)
            REFERENCES v3_user_materials (owner_actor_id, material_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX v3_binding_material_idx
        ON v3_session_evidence_bindings (owner_actor_id, material_id)
    """,
    """
    CREATE INDEX v3_binding_chunk_idx ON v3_session_evidence_bindings (chunk_id)
        WHERE chunk_id IS NOT NULL
    """,
    """
    CREATE TABLE v3_run_records (
        run_id uuid CONSTRAINT v3_run_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        session_id uuid NOT NULL,
        job_id uuid NOT NULL CONSTRAINT v3_run_job_uq UNIQUE,
        attempt integer NOT NULL DEFAULT 1 CHECK (attempt >= 1),
        lease_epoch bigint NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
        lease_expires_at timestamptz,
        directive_version bigint NOT NULL DEFAULT 1 CHECK (directive_version >= 1),
        checkpoint_json jsonb,
        created_at timestamptz NOT NULL DEFAULT now(),
        completed_at timestamptz,
        expires_at timestamptz NOT NULL DEFAULT now() + interval '168 hours',
        CONSTRAINT v3_run_session_fk FOREIGN KEY (owner_actor_id, session_id)
            REFERENCES v3_research_sessions (owner_actor_id, session_id) ON DELETE CASCADE,
        CONSTRAINT v3_run_owner_uq UNIQUE (owner_actor_id, session_id, run_id)
    )
    """,
    """
    CREATE TABLE v3_run_events (
        owner_actor_id text NOT NULL,
        session_id uuid NOT NULL,
        run_id uuid NOT NULL,
        seq bigint NOT NULL CHECK (seq >= 1),
        event_kind text NOT NULL,
        event_json jsonb NOT NULL,
        occurred_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT v3_event_pk PRIMARY KEY (session_id, seq),
        CONSTRAINT v3_event_run_fk FOREIGN KEY (owner_actor_id, session_id, run_id)
            REFERENCES v3_run_records (owner_actor_id, session_id, run_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX v3_event_owner_idx ON v3_run_events (owner_actor_id, session_id, run_id)
    """,
    # A unique key alone permits a late writer to fill old gaps. Advance the
    # snapshot cursor in the inserting transaction, only for a new event.
    """
    CREATE FUNCTION v3_advance_event_cursor() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE v3_research_sessions SET last_seq = NEW.seq
        WHERE session_id = NEW.session_id AND owner_actor_id = NEW.owner_actor_id
          AND last_seq = NEW.seq - 1 AND deleted_at IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'v3 event does not follow the visible session cursor'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE TRIGGER v3_event_cursor AFTER INSERT ON v3_run_events
        FOR EACH ROW EXECUTE FUNCTION v3_advance_event_cursor()
    """,
    """
    CREATE TABLE v3_outbox_messages (
        message_id uuid CONSTRAINT v3_outbox_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        session_id uuid,
        task_name text NOT NULL,
        idempotency_key text NOT NULL,
        payload_json jsonb NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        available_at timestamptz NOT NULL DEFAULT now(),
        attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
        dispatched_at timestamptz,
        CONSTRAINT v3_outbox_session_fk FOREIGN KEY (owner_actor_id, session_id)
            REFERENCES v3_research_sessions (owner_actor_id, session_id) ON DELETE CASCADE,
        CONSTRAINT v3_outbox_delivery_uq UNIQUE (owner_actor_id, task_name, idempotency_key)
    )
    """,
    """
    CREATE INDEX v3_outbox_pending_idx ON v3_outbox_messages (available_at, message_id)
        WHERE dispatched_at IS NULL
    """,
    """
    CREATE TABLE v3_report_versions (
        owner_actor_id text NOT NULL,
        session_id uuid NOT NULL,
        run_id uuid NOT NULL,
        version integer NOT NULL CHECK (version >= 1),
        parent_version integer CHECK (parent_version >= 1 AND parent_version < version),
        as_of timestamptz NOT NULL,
        published_at timestamptz NOT NULL DEFAULT now(),
        report_json jsonb NOT NULL,
        CONSTRAINT v3_report_pk PRIMARY KEY (session_id, version),
        CONSTRAINT v3_report_owner_uq UNIQUE (owner_actor_id, session_id, version),
        CONSTRAINT v3_report_run_fk FOREIGN KEY (owner_actor_id, session_id, run_id)
            REFERENCES v3_run_records (owner_actor_id, session_id, run_id) ON DELETE CASCADE,
        CONSTRAINT v3_report_parent_fk FOREIGN KEY (session_id, parent_version)
            REFERENCES v3_report_versions (session_id, version)
    )
    """,
    """
    CREATE FUNCTION v3_reject_report_update() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'published reports are immutable, publish a new version'
            USING ERRCODE = '23514';
    END
    $$
    """,
    """
    CREATE TRIGGER v3_report_immutable BEFORE UPDATE ON v3_report_versions
        FOR EACH ROW EXECUTE FUNCTION v3_reject_report_update()
    """,
    # Lock all applicable account rows in stable order before reserving.
    # A bucket identifies the task, UTC day, month or tracking period.
    """
    CREATE TABLE v3_budget_accounts (
        account_id uuid CONSTRAINT v3_account_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        tier text NOT NULL CHECK (tier IN ('per_task', 'daily', 'monthly', 'tracking')),
        bucket_key text NOT NULL,
        limit_units numeric NOT NULL CHECK (limit_units >= 0 AND limit_units < 'Infinity'),
        settled_units numeric NOT NULL DEFAULT 0 CHECK (settled_units >= 0),
        reserved_units numeric NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
        ambiguous_hold_units numeric NOT NULL DEFAULT 0 CHECK (ambiguous_hold_units >= 0),
        CONSTRAINT v3_account_cap_ck
            CHECK (settled_units + reserved_units + ambiguous_hold_units <= limit_units),
        CONSTRAINT v3_account_owner_uq UNIQUE (owner_actor_id, account_id),
        CONSTRAINT v3_account_bucket_uq UNIQUE (owner_actor_id, tier, bucket_key)
    )
    """,
    """
    CREATE TABLE v3_budget_ledger_entries (
        entry_id uuid CONSTRAINT v3_ledger_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        account_id uuid NOT NULL,
        session_id uuid,
        call_id text NOT NULL,
        entry_kind text NOT NULL
            CHECK (entry_kind IN ('RESERVE', 'SETTLE', 'RELEASE', 'AMBIGUOUS_HOLD')),
        amount_units numeric NOT NULL CHECK (amount_units >= 0 AND amount_units < 'Infinity'),
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT v3_ledger_account_fk FOREIGN KEY (owner_actor_id, account_id)
            REFERENCES v3_budget_accounts (owner_actor_id, account_id),
        CONSTRAINT v3_ledger_session_fk FOREIGN KEY (owner_actor_id, session_id)
            REFERENCES v3_research_sessions (owner_actor_id, session_id)
            ON DELETE SET NULL (session_id),
        CONSTRAINT v3_ledger_call_uq UNIQUE (owner_actor_id, account_id, call_id, entry_kind)
    )
    """,
    # A session may expire while its saved hypothesis remains active. The
    # frozen basis and version survive without retaining the private report.
    """
    CREATE TABLE v3_hypotheses (
        hypothesis_id uuid CONSTRAINT v3_hypothesis_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        source_session_id uuid NOT NULL,
        linked_session_id uuid,
        source_report_version integer NOT NULL CHECK (source_report_version >= 1),
        previous_hypothesis_id uuid,
        rule_version integer NOT NULL CHECK (rule_version >= 1),
        proposition text NOT NULL,
        metric_expression text NOT NULL,
        comparison_operator text NOT NULL CHECK (comparison_operator IN ('>=', '<=', '>', '<', '==')),
        threshold_value numeric NOT NULL CHECK (threshold_value > '-Infinity' AND threshold_value < 'Infinity'),
        applicability_condition text NOT NULL,
        trigger_kind text NOT NULL CHECK (trigger_kind IN ('disclosure_event', 'scheduled_date', 'manual')),
        scheduled_at timestamptz,
        target_period text NOT NULL,
        ruling_sources text[] NOT NULL,
        prior_probability numeric CHECK (prior_probability BETWEEN 0 AND 1),
        evidence_ids text[] NOT NULL,
        established_at timestamptz NOT NULL,
        next_review_at timestamptz,
        status text NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'needs_supplement', 'verified', 'stopped')),
        CONSTRAINT v3_hypothesis_owner_uq UNIQUE (owner_actor_id, hypothesis_id),
        CONSTRAINT v3_hypothesis_schedule_ck
            CHECK ((trigger_kind = 'scheduled_date') = (scheduled_at IS NOT NULL)),
        CONSTRAINT v3_hypothesis_link_ck CHECK (linked_session_id = source_session_id),
        CONSTRAINT v3_hypothesis_report_fk
            FOREIGN KEY (owner_actor_id, linked_session_id, source_report_version)
            REFERENCES v3_report_versions (owner_actor_id, session_id, version)
            ON DELETE SET NULL (linked_session_id),
        CONSTRAINT v3_hypothesis_previous_fk FOREIGN KEY (owner_actor_id, previous_hypothesis_id)
            REFERENCES v3_hypotheses (owner_actor_id, hypothesis_id)
            ON DELETE SET NULL (previous_hypothesis_id)
    )
    """,
    """
    CREATE FUNCTION v3_bind_hypothesis_source() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP = 'INSERT' THEN
            NEW.linked_session_id := NEW.source_session_id;
        ELSIF NEW.source_session_id IS DISTINCT FROM OLD.source_session_id
           OR NEW.source_report_version IS DISTINCT FROM OLD.source_report_version
           OR NEW.scheduled_at IS DISTINCT FROM OLD.scheduled_at THEN
            RAISE EXCEPTION 'saved hypothesis source and original schedule are immutable'
                USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE TRIGGER v3_hypothesis_source BEFORE INSERT OR UPDATE ON v3_hypotheses
        FOR EACH ROW EXECUTE FUNCTION v3_bind_hypothesis_source()
    """,
    """
    CREATE INDEX v3_hypothesis_source_idx
        ON v3_hypotheses (owner_actor_id, linked_session_id, source_report_version)
    """,
    """
    CREATE INDEX v3_hypothesis_due_idx ON v3_hypotheses (next_review_at)
        WHERE status IN ('pending', 'needs_supplement')
    """,
    """
    CREATE TABLE v3_hypothesis_reviews (
        review_id uuid CONSTRAINT v3_review_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        hypothesis_id uuid NOT NULL,
        rule_version integer NOT NULL CHECK (rule_version >= 1),
        source_revision_hash text NOT NULL,
        reviewed_at timestamptz NOT NULL DEFAULT now(),
        ruling text NOT NULL
            CHECK (ruling IN ('satisfied', 'unsatisfied', 'needs_supplement', 'not_applicable')),
        review_json jsonb NOT NULL,
        brier_error numeric CHECK (brier_error BETWEEN 0 AND 1),
        error_attribution text CHECK (error_attribution IN ('data_omission', 'scope_misread',
            'logic_flaw', 'regime_change', 'calibration_drift', 'unattributable')),
        CONSTRAINT v3_review_binary_ck
            CHECK (brier_error IS NULL OR ruling IN ('satisfied', 'unsatisfied')),
        CONSTRAINT v3_review_hypothesis_fk FOREIGN KEY (owner_actor_id, hypothesis_id)
            REFERENCES v3_hypotheses (owner_actor_id, hypothesis_id) ON DELETE CASCADE,
        CONSTRAINT v3_review_revision_uq UNIQUE (hypothesis_id, rule_version, source_revision_hash)
    )
    """,
    """
    CREATE INDEX v3_review_owner_idx
        ON v3_hypothesis_reviews (owner_actor_id, hypothesis_id, reviewed_at DESC)
    """,
    """
    CREATE TABLE v3_lesson_candidates (
        lesson_id uuid CONSTRAINT v3_lesson_pk PRIMARY KEY,
        owner_actor_id text NOT NULL,
        hypothesis_id uuid NOT NULL,
        lesson_json jsonb NOT NULL,
        evaluation_receipt_json jsonb,
        status text NOT NULL DEFAULT 'candidate'
            CHECK (status IN ('candidate', 'verified_disabled', 'enabled', 'revoked')),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT v3_lesson_verified_ck
            CHECK (status NOT IN ('verified_disabled', 'enabled')
                OR (evaluation_receipt_json IS NOT NULL
                    AND evaluation_receipt_json @> '{"passed": true}'::jsonb)),
        CONSTRAINT v3_lesson_hypothesis_fk FOREIGN KEY (owner_actor_id, hypothesis_id)
            REFERENCES v3_hypotheses (owner_actor_id, hypothesis_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX v3_lesson_owner_idx ON v3_lesson_candidates (owner_actor_id, status, hypothesis_id)
    """,
    # Tombstones intentionally have no foreign key to the purged object.
    """
    CREATE TABLE v3_deletion_tombstones (
        owner_actor_id text NOT NULL,
        resource_kind text NOT NULL,
        resource_id uuid NOT NULL,
        deleted_at timestamptz NOT NULL DEFAULT now(),
        delete_hypotheses boolean NOT NULL DEFAULT false,
        purge_status text NOT NULL DEFAULT 'pending'
            CHECK (purge_status IN ('pending', 'failed', 'purged')),
        purge_attempts integer NOT NULL DEFAULT 0 CHECK (purge_attempts >= 0),
        purged_at timestamptz,
        CONSTRAINT v3_tombstone_pk PRIMARY KEY (owner_actor_id, resource_kind, resource_id),
        CONSTRAINT v3_tombstone_completion_ck CHECK ((purge_status = 'purged') = (purged_at IS NOT NULL))
    )
    """,
    """
    CREATE INDEX v3_tombstone_pending_idx ON v3_deletion_tombstones (deleted_at)
        WHERE purge_status <> 'purged'
    """,
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for table in (
        "v3_deletion_tombstones",
        "v3_lesson_candidates",
        "v3_hypothesis_reviews",
        "v3_hypotheses",
        "v3_budget_ledger_entries",
        "v3_budget_accounts",
        "v3_report_versions",
        "v3_outbox_messages",
        "v3_run_events",
        "v3_run_records",
        "v3_session_evidence_bindings",
        "v3_research_sessions",
        "v3_research_templates",
        "v3_user_materials",
        "v3_canonical_vectors",
        "v3_canonical_disclosure_chunks",
        "v3_canonical_disclosures",
    ):
        op.drop_table(table)
    op.execute("DROP FUNCTION v3_bind_hypothesis_source()")
    op.execute("DROP FUNCTION v3_reject_report_update()")
    op.execute("DROP FUNCTION v3_advance_event_cursor()")
