"""Persist v3 access keys and revocable device sessions.

Revision ID: 20261216_0023
Revises: 20261215_0022
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261216_0023"
down_revision: str | None = "20261215_0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE v3_access_keys (
        key_id uuid CONSTRAINT v3_access_keys_pk PRIMARY KEY,
        key_prefix text NOT NULL,
        key_hash text NOT NULL CONSTRAINT v3_access_keys_hash_uq UNIQUE,
        label text NOT NULL,
        actor_id text NOT NULL CONSTRAINT v3_access_keys_actor_uq UNIQUE,
        permissions_json jsonb NOT NULL DEFAULT '{
            "schema_version": "3.0",
            "allow_raw_disclosure_text": true,
            "allow_external_model_export": true,
            "allow_governed_web": true,
            "enabled_plugin_ids": [
                "instrument-directory", "filings-disclosures", "financials-market",
                "material-reader", "governed-web", "calc-visualization",
                "history-hypotheses", "report-delivery"
            ]
        }'::jsonb,
        max_devices integer NOT NULL DEFAULT 1,
        device_policy text NOT NULL DEFAULT 'rebind_on_key',
        status text NOT NULL DEFAULT 'active',
        expires_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT now(),
        last_used_at timestamptz,
        CONSTRAINT v3_access_keys_max_devices_ck CHECK (max_devices BETWEEN 1 AND 10),
        CONSTRAINT v3_access_keys_policy_ck CHECK (device_policy IN ('rebind_on_key', 'strict_lock')),
        CONSTRAINT v3_access_keys_status_ck CHECK (status IN ('active', 'revoked'))
    )
    """,
    """
    CREATE TABLE v3_access_key_devices (
        device_session_id uuid CONSTRAINT v3_access_key_devices_pk PRIMARY KEY,
        key_id uuid NOT NULL CONSTRAINT v3_access_key_devices_key_fk
            REFERENCES v3_access_keys (key_id) ON DELETE CASCADE,
        device_id_hash text NOT NULL,
        session_token_hash text NOT NULL CONSTRAINT v3_access_key_devices_token_uq UNIQUE,
        device_name text NOT NULL,
        bound_at timestamptz NOT NULL DEFAULT now(),
        last_seen_at timestamptz NOT NULL DEFAULT now(),
        expires_at timestamptz NOT NULL DEFAULT (now() + interval '90 days'),
        revoked_at timestamptz
    )
    """,
    """
    CREATE INDEX v3_access_key_devices_key_bound_idx
        ON v3_access_key_devices (key_id, bound_at)
    """,
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("v3_access_key_devices")
    op.drop_table("v3_access_keys")
