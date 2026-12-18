"""Initial schema: wallets, orders, topups, append-only ledger, order commands, Stripe events.

Revision ID: 0001
Revises:
Create Date: 2026-12-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column:
    return sa.Column("id", UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False)


def _ts(name: str = "created_at") -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False)


def upgrade() -> None:
    op.create_table(
        "wallets",
        _id(),
        sa.Column("owner_id", sa.Text(), nullable=False),
        sa.Column("balance_cents", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_seq", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        _ts(),
        sa.PrimaryKeyConstraint("id", name="pk_wallets"),
        sa.UniqueConstraint("owner_id", name="uq_wallets_owner_id"),
        sa.CheckConstraint("balance_cents >= 0", name=op.f("ck_wallets_balance_non_negative")),
        sa.CheckConstraint("last_seq >= 0", name=op.f("ck_wallets_last_seq_non_negative")),
    )

    op.create_table(
        "orders",
        _id(),
        sa.Column("wallet_id", UUID(as_uuid=True), nullable=False),
        sa.Column("sku", sa.Text(), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'created'"), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("create_key", sa.Text(), nullable=False),
        _ts(),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_orders"),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"], name="fk_orders_wallet_id_wallets"),
        sa.UniqueConstraint("wallet_id", "id", name="uq_orders_wallet_id_id"),
        sa.UniqueConstraint("wallet_id", "create_key", name="uq_orders_wallet_id_create_key"),
        sa.CheckConstraint("amount_cents > 0", name=op.f("ck_orders_amount_positive")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_orders_version_positive")),
        sa.CheckConstraint(
            "status IN ('created', 'paid', 'cancelled', 'fulfilled')", name=op.f("ck_orders_status")
        ),
    )
    op.create_index("ix_orders_wallet_id_created_at_id", "orders", ["wallet_id", "created_at", "id"])

    op.create_table(
        "topups",
        _id(),
        sa.Column("wallet_id", UUID(as_uuid=True), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("create_key", sa.Text(), nullable=False),
        sa.Column("stripe_payment_intent_id", sa.Text(), nullable=True),
        sa.Column("failure_code", sa.Text(), nullable=True),
        _ts(),
        _ts("updated_at"),
        sa.PrimaryKeyConstraint("id", name="pk_topups"),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"], name="fk_topups_wallet_id_wallets"),
        sa.UniqueConstraint("wallet_id", "id", name="uq_topups_wallet_id_id"),
        sa.UniqueConstraint("wallet_id", "create_key", name="uq_topups_wallet_id_create_key"),
        sa.UniqueConstraint("stripe_payment_intent_id", name="uq_topups_stripe_payment_intent_id"),
        sa.CheckConstraint("amount_cents BETWEEN 50 AND 99999999", name=op.f("ck_topups_amount_range")),
        sa.CheckConstraint("status IN ('pending', 'succeeded', 'failed')", name=op.f("ck_topups_status")),
        sa.CheckConstraint(
            "status <> 'succeeded' OR stripe_payment_intent_id IS NOT NULL",
            name=op.f("ck_topups_succeeded_has_intent"),
        ),
    )
    op.create_index("ix_topups_wallet_id_created_at_id", "topups", ["wallet_id", "created_at", "id"])
    op.create_index(
        "ix_topups_pending_created_at", "topups", ["created_at"], postgresql_where=sa.text("status = 'pending'")
    )

    op.create_table(
        "ledger_entries",
        sa.Column("wallet_id", UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("delta_cents", sa.BigInteger(), nullable=False),
        sa.Column("order_id", UUID(as_uuid=True), nullable=True),
        sa.Column("topup_id", UUID(as_uuid=True), nullable=True),
        _ts(),
        sa.PrimaryKeyConstraint("wallet_id", "seq", name="pk_ledger_entries"),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"], name="fk_ledger_entries_wallet_id_wallets"),
        sa.ForeignKeyConstraint(
            ["wallet_id", "order_id"],
            ["orders.wallet_id", "orders.id"],
            name="fk_ledger_entries_wallet_id_order_id_orders",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id", "topup_id"],
            ["topups.wallet_id", "topups.id"],
            name="fk_ledger_entries_wallet_id_topup_id_topups",
        ),
        sa.CheckConstraint("seq > 0", name=op.f("ck_ledger_entries_seq_positive")),
        sa.CheckConstraint(
            "(kind = 'topup' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)"
            " OR (kind = 'debit' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents < 0)"
            " OR (kind = 'refund' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents > 0)",
            name=op.f("ck_ledger_entries_kind_source_sign"),
        ),
    )
    for kind, column in (("topup", "topup_id"), ("debit", "order_id"), ("refund", "order_id")):
        op.create_index(
            f"uq_ledger_entries_{kind}",
            "ledger_entries",
            [column],
            unique=True,
            postgresql_where=sa.text(f"kind = '{kind}'"),
        )

    # Append-only journal without a separate DB role: reject every UPDATE and DELETE.
    op.execute(
        """
        CREATE FUNCTION ledger_entries_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'ledger_entries is append-only: % is not allowed', TG_OP
                USING ERRCODE = 'restrict_violation';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER ledger_entries_append_only
        BEFORE UPDATE OR DELETE ON ledger_entries
        FOR EACH ROW EXECUTE FUNCTION ledger_entries_append_only()
        """
    )

    op.create_table(
        "order_commands",
        sa.Column("wallet_id", UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("request_key", sa.Text(), nullable=False),
        sa.Column("order_id", UUID(as_uuid=True), nullable=False),
        sa.Column("http_status", sa.SmallInteger(), nullable=False),
        sa.Column("result_code", sa.Text(), nullable=False),
        sa.Column("effect_seq", sa.BigInteger(), nullable=True),
        _ts(),
        sa.PrimaryKeyConstraint("wallet_id", "action", "request_key", name="pk_order_commands"),
        sa.ForeignKeyConstraint(
            ["wallet_id", "order_id"],
            ["orders.wallet_id", "orders.id"],
            name="fk_order_commands_wallet_id_order_id_orders",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_id", "effect_seq"],
            ["ledger_entries.wallet_id", "ledger_entries.seq"],
            name="fk_order_commands_wallet_id_effect_seq_ledger_entries",
        ),
        sa.CheckConstraint("action IN ('pay', 'cancel')", name=op.f("ck_order_commands_action")),
        sa.CheckConstraint("http_status BETWEEN 200 AND 599", name=op.f("ck_order_commands_http_status")),
    )

    op.create_table(
        "stripe_events",
        sa.Column("event_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("intent_id", sa.Text(), nullable=False),
        sa.Column("topup_id", UUID(as_uuid=True), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        _ts(),
        sa.PrimaryKeyConstraint("event_id", name="pk_stripe_events"),
        sa.CheckConstraint(
            "outcome IN ('applied', 'ignored', 'mismatch')", name=op.f("ck_stripe_events_outcome")
        ),
    )


def downgrade() -> None:
    op.drop_table("stripe_events")
    op.drop_table("order_commands")
    op.execute("DROP TRIGGER ledger_entries_append_only ON ledger_entries")
    op.execute("DROP FUNCTION ledger_entries_append_only()")
    op.drop_table("ledger_entries")
    op.drop_table("topups")
    op.drop_table("orders")
    op.drop_table("wallets")
