"""Refunds and disputes made at Stripe: topup_reversals, the debt of a wallet, two ledger kinds.

Additive: new table, new columns with constant defaults, and a wider CHECK on ledger_entries.
Existing rows keep their values and stay valid.

It holds exclusive locks on wallets, topups and ledger_entries, so it reads none of them: the
constraints are NOT VALID, which means that they check new rows only. 0004 checks the old rows
under a lock that lets reads and writes go on.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_0001 = (
    "(kind = 'topup' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)"
    " OR (kind = 'debit' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents < 0)"
    " OR (kind = 'refund' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents > 0)"
)
KINDS_0003 = (
    f"{KINDS_0001}"
    " OR (kind = 'reversal' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents < 0)"
    " OR (kind = 'reversal_return' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)"
)


def _cents(name: str) -> sa.Column:
    return sa.Column(name, sa.BigInteger(), server_default=sa.text("0"), nullable=False)


def _ts(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)


def _check_new_rows(name: str, table: str, condition: str) -> None:
    op.create_check_constraint(op.f(name), table, condition, postgresql_not_valid=True)


def upgrade() -> None:
    op.add_column("wallets", _cents("debt_cents"))
    _check_new_rows("ck_wallets_debt_non_negative", "wallets", "debt_cents >= 0")
    _check_new_rows("ck_wallets_balance_or_debt", "wallets", "balance_cents = 0 OR debt_cents = 0")

    op.add_column("topups", _cents("reversed_cents"))
    _check_new_rows(
        "ck_topups_reversed_range",
        "topups",
        "reversed_cents BETWEEN 0 AND amount_cents AND (reversed_cents = 0 OR status = 'succeeded')",
    )

    op.create_table(
        "topup_reversals",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("wallet_id", UUID(as_uuid=True), nullable=False),
        sa.Column("topup_id", UUID(as_uuid=True), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        _cents("taken_cents"),
        _ts("created_at"),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_topup_reversals"),
        sa.ForeignKeyConstraint(
            ["wallet_id", "topup_id"],
            ["topups.wallet_id", "topups.id"],
            name="fk_topup_reversals_wallet_id_topup_id_topups",
        ),
        sa.UniqueConstraint("wallet_id", "topup_id", "id", name="uq_topup_reversals_wallet_id_topup_id_id"),
        sa.CheckConstraint("amount_cents > 0", name=op.f("ck_topup_reversals_amount_positive")),
        sa.CheckConstraint("kind IN ('refund', 'dispute')", name=op.f("ck_topup_reversals_kind")),
        sa.CheckConstraint(
            "state IN ('watching', 'pending', 'taken', 'returned')", name=op.f("ck_topup_reversals_state")
        ),
        sa.CheckConstraint(
            "taken_cents BETWEEN 0 AND amount_cents AND (taken_cents = 0 OR state IN ('pending', 'taken'))",
            name=op.f("ck_topup_reversals_taken_range"),
        ),
    )

    op.add_column("ledger_entries", sa.Column("reversal_id", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_ledger_entries_reversal",
        "ledger_entries",
        "topup_reversals",
        ["wallet_id", "topup_id", "reversal_id"],
        ["wallet_id", "topup_id", "id"],
        postgresql_not_valid=True,
    )
    op.drop_constraint(op.f("ck_ledger_entries_kind_source_sign"), "ledger_entries", type_="check")
    _check_new_rows("ck_ledger_entries_kind_source_sign", "ledger_entries", KINDS_0003)
    _check_new_rows(
        "ck_ledger_entries_reversal_source",
        "ledger_entries",
        "(kind IN ('reversal', 'reversal_return')) = (reversal_id IS NOT NULL)",
    )


def downgrade() -> None:
    """Refused as soon as one refund or dispute is stored, also one that has not moved money yet: its event
    is in `stripe_events`, so Stripe would not repeat it and the refund would be forgotten."""
    op.execute(
        """
        DO $$
        BEGIN
            LOCK TABLE topup_reversals IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM topup_reversals) THEN
                RAISE EXCEPTION 'refunds or disputes are stored, there is no way back to 0002';
            END IF;
        END $$
        """
    )
    op.drop_constraint(op.f("ck_ledger_entries_reversal_source"), "ledger_entries", type_="check")
    op.drop_constraint(op.f("ck_ledger_entries_kind_source_sign"), "ledger_entries", type_="check")
    op.create_check_constraint(op.f("ck_ledger_entries_kind_source_sign"), "ledger_entries", KINDS_0001)
    op.drop_constraint("fk_ledger_entries_reversal", "ledger_entries", type_="foreignkey")
    op.drop_column("ledger_entries", "reversal_id")
    op.drop_table("topup_reversals")
    op.drop_constraint(op.f("ck_topups_reversed_range"), "topups", type_="check")
    op.drop_column("topups", "reversed_cents")
    op.drop_constraint(op.f("ck_wallets_balance_or_debt"), "wallets", type_="check")
    op.drop_constraint(op.f("ck_wallets_debt_non_negative"), "wallets", type_="check")
    op.drop_column("wallets", "debt_cents")
