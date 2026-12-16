"""Allow confirmed charges to exceed the admission cap without changing that cap."""

from alembic import op

revision: str = "20261216_0024"
down_revision: str = "20261216_0023"
branch_labels = None
depends_on = None

UPGRADE_STATEMENTS = (
    """
    ALTER TABLE v3_budget_accounts
        DROP CONSTRAINT v3_account_cap_ck,
        ADD CONSTRAINT v3_account_reservation_cap_ck
            CHECK (reserved_units + ambiguous_hold_units <= limit_units
                   AND settled_units < 'Infinity')
    """,
)


def upgrade() -> None:
    for statement in UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE v3_budget_accounts
            DROP CONSTRAINT v3_account_reservation_cap_ck,
            ADD CONSTRAINT v3_account_cap_ck
                CHECK (settled_units + reserved_units + ambiguous_hold_units <= limit_units)
        """
    )
