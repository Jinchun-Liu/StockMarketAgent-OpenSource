"""Freeze acquisition scope, lab mappings and versioned finance evidence."""

from alembic import op

revision: str = "20261217_0025"
down_revision: str = "20261216_0024"
branch_labels = None
depends_on = None

_SESSION = """FOREIGN KEY(owner_actor_id,session_id)
 REFERENCES v3_research_sessions(owner_actor_id,session_id) ON DELETE CASCADE"""
_REPORT = """FOREIGN KEY(owner_actor_id,session_id,version)
 REFERENCES v3_report_versions(owner_actor_id,session_id,version) ON DELETE CASCADE"""

UPGRADE_STATEMENTS = (
    """CREATE TABLE v3_sec_cache (
 resource_kind text NOT NULL CHECK(resource_kind IN ('tickers','submissions','facts')),
 resource_key text NOT NULL, parser_version text NOT NULL, rights_ref text NOT NULL,
 payload_json jsonb NOT NULL, etag text, last_modified text,
 fetched_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 PRIMARY KEY(resource_kind,resource_key,parser_version,rights_ref))""",
    "CREATE INDEX v3_sec_expiry_idx ON v3_sec_cache(expires_at)",
    """CREATE TABLE v3_lab_bindings (
 owner_actor_id text NOT NULL, binding_id uuid NOT NULL, material_id uuid NOT NULL,
 parser_version text NOT NULL, mapping_json jsonb NOT NULL,
 created_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 PRIMARY KEY(owner_actor_id,binding_id),
 FOREIGN KEY(owner_actor_id,material_id) REFERENCES v3_user_materials(owner_actor_id,material_id) ON DELETE CASCADE)""",
    "CREATE INDEX v3_lab_material_idx ON v3_lab_bindings(owner_actor_id,material_id)",
    "CREATE INDEX v3_lab_expiry_idx ON v3_lab_bindings(expires_at)",
    f"""CREATE TABLE v3_finance_runs (
 owner_actor_id text NOT NULL, session_id uuid NOT NULL, phase text NOT NULL,
 requested_at timestamptz NOT NULL, frozen_at timestamptz, lab_binding_id uuid,
 source_plan_json jsonb NOT NULL, acquired_refs_json jsonb NOT NULL, draft_revision text NOT NULL,
 search_calls integer NOT NULL CHECK(search_calls BETWEEN 0 AND 2),
 PRIMARY KEY(owner_actor_id,session_id), {_SESSION},
 CHECK((phase='collecting' AND frozen_at IS NULL) OR (phase='frozen' AND frozen_at IS NOT NULL)),
 FOREIGN KEY(owner_actor_id,lab_binding_id) REFERENCES v3_lab_bindings(owner_actor_id,binding_id)
 ON DELETE SET NULL (lab_binding_id))""",
    f"""CREATE TABLE v3_web_citations (
 owner_actor_id text NOT NULL, session_id uuid NOT NULL,citation_id uuid NOT NULL,
 title text NOT NULL,url text NOT NULL,published_at timestamptz,retrieved_at timestamptz NOT NULL,
 known_at timestamptz NOT NULL,rights_ref text NOT NULL,provider_call_ref text NOT NULL,
 annotation_no integer NOT NULL CHECK(annotation_no>=0),PRIMARY KEY(owner_actor_id,session_id,citation_id),
 UNIQUE(owner_actor_id,session_id,provider_call_ref,annotation_no),{_SESSION})""",
    """ALTER TABLE v3_session_evidence_bindings
 ADD COLUMN citation_id uuid, ADD CONSTRAINT v3_owner_evidence_uq UNIQUE(owner_actor_id,session_id,evidence_id),
 ADD CONSTRAINT v3_binding_citation_fk FOREIGN KEY(owner_actor_id,session_id,citation_id)
 REFERENCES v3_web_citations(owner_actor_id,session_id,citation_id) ON DELETE CASCADE,
 ADD CONSTRAINT v3_binding_one_ck CHECK(num_nonnulls(chunk_id,material_id,citation_id)=1) NOT VALID""",
    "ALTER TABLE v3_session_evidence_bindings VALIDATE CONSTRAINT v3_binding_one_ck",
    "ALTER TABLE v3_session_evidence_bindings DROP CONSTRAINT v3_binding_source_ck",
    "ALTER TABLE v3_session_evidence_bindings RENAME CONSTRAINT v3_binding_one_ck TO v3_binding_source_ck",
    f"""CREATE TABLE v3_report_evidence (
 owner_actor_id text NOT NULL,session_id uuid NOT NULL,version integer NOT NULL CHECK(version>0),
 evidence_id text NOT NULL,PRIMARY KEY(owner_actor_id,session_id,version,evidence_id),{_REPORT},
 FOREIGN KEY(owner_actor_id,session_id,evidence_id) REFERENCES v3_session_evidence_bindings(owner_actor_id,session_id,evidence_id) ON DELETE CASCADE)""",
    "CREATE INDEX v3_report_leaf_idx ON v3_report_evidence(owner_actor_id,session_id,evidence_id,version)",
    f"""CREATE TABLE v3_analysis_snapshots (
 owner_actor_id text NOT NULL,session_id uuid NOT NULL,version integer NOT NULL CHECK(version>0),
 view text NOT NULL,window_key text NOT NULL,ref_key text NOT NULL,page_no integer NOT NULL CHECK(page_no>=0),
 payload_json jsonb NOT NULL,formula_version text NOT NULL,rights_json jsonb NOT NULL,
 logical_bytes bigint NOT NULL CHECK(logical_bytes>=0),
 PRIMARY KEY(owner_actor_id,session_id,version,view,window_key,ref_key,page_no),{_REPORT})""",
)

_TABLES = (
    "v3_analysis_snapshots",
    "v3_report_evidence",
    "v3_web_citations",
    "v3_finance_runs",
    "v3_lab_bindings",
    "v3_sec_cache",
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("LOCK TABLE " + ", ".join(_TABLES) + " IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN IF EXISTS(
        SELECT 1 FROM v3_analysis_snapshots UNION ALL SELECT 1 FROM v3_report_evidence
        UNION ALL SELECT 1 FROM v3_web_citations UNION ALL SELECT 1 FROM v3_finance_runs
        UNION ALL SELECT 1 FROM v3_lab_bindings UNION ALL SELECT 1 FROM v3_sec_cache
    ) THEN RAISE EXCEPTION 'finance data exists, use forward migration'; END IF; END $$""")
    for table in _TABLES[:2]:
        op.drop_table(table)
    op.execute("""ALTER TABLE v3_session_evidence_bindings
     DROP CONSTRAINT v3_binding_source_ck, DROP CONSTRAINT v3_owner_evidence_uq,
     DROP COLUMN citation_id, ADD CONSTRAINT v3_binding_source_ck CHECK(num_nonnulls(chunk_id,material_id)=1)""")
    for table in _TABLES[2:]:
        op.drop_table(table)
