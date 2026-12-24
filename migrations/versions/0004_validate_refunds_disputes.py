"""Check the old rows against the constraints that 0003 added as NOT VALID.

VALIDATE CONSTRAINT reads the whole table, but under SHARE UPDATE EXCLUSIVE: other transactions can read
and write at the same time. Alembic commits every migration on its own (`transaction_per_migration`), so
the exclusive locks of 0003 are gone here.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADDED_BY_0003 = (
    ("wallets", "ck_wallets_debt_non_negative"),
    ("wallets", "ck_wallets_balance_or_debt"),
    ("topups", "ck_topups_reversed_range"),
    ("ledger_entries", "fk_ledger_entries_reversal"),
    ("ledger_entries", "ck_ledger_entries_kind_source_sign"),
    ("ledger_entries", "ck_ledger_entries_reversal_source"),
)


def upgrade() -> None:
    for table, constraint in ADDED_BY_0003:
        op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {constraint}")


def downgrade() -> None:
    """Nothing to undo: 0003 removes its constraints itself."""
