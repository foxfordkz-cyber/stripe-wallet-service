"""Tables from docs/architecture.md, section 1.

Money is BIGINT cents, currency is fixed to usd. The constraints here are the last line of
defence for the invariants; the service code keeps them, the database refuses to break them.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    MetaData,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

TOPUP_MIN_CENTS = 50
TOPUP_MAX_CENTS = 99_999_999

ORDER_STATUSES = ("created", "paid", "cancelled", "fulfilled")
TOPUP_STATUSES = ("pending", "succeeded", "failed")
LEDGER_KINDS = ("topup", "debit", "refund")
ORDER_ACTIONS = ("pay", "cancel")
EVENT_OUTCOMES = ("applied", "ignored", "mismatch")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid())


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Wallet(Base):
    __tablename__ = "wallets"

    id: Mapped[uuid.UUID] = _id()
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("owner_id"),
        CheckConstraint("balance_cents >= 0", name="balance_non_negative"),
        CheckConstraint("last_seq >= 0", name="last_seq_non_negative"),
    )


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = _id()
    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sku: Mapped[str] = mapped_column(Text, nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'created'"))
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("1"))
    create_key: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        UniqueConstraint("wallet_id", "id"),
        UniqueConstraint("wallet_id", "create_key"),
        CheckConstraint("amount_cents > 0", name="amount_positive"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(_in("status", ORDER_STATUSES), name="status"),
        Index(None, "wallet_id", "created_at", "id"),
    )


class Topup(Base):
    __tablename__ = "topups"

    id: Mapped[uuid.UUID] = _id()
    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    create_key: Mapped[str] = mapped_column(Text, nullable=False)
    stripe_payment_intent_id: Mapped[str | None] = mapped_column(Text)
    failure_code: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        UniqueConstraint("wallet_id", "id"),
        UniqueConstraint("wallet_id", "create_key"),
        UniqueConstraint("stripe_payment_intent_id"),
        CheckConstraint(
            f"amount_cents BETWEEN {TOPUP_MIN_CENTS} AND {TOPUP_MAX_CENTS}", name="amount_range"
        ),
        CheckConstraint(_in("status", TOPUP_STATUSES), name="status"),
        CheckConstraint(
            "status <> 'succeeded' OR stripe_payment_intent_id IS NOT NULL", name="succeeded_has_intent"
        ),
        Index(None, "wallet_id", "created_at", "id"),
        Index("ix_topups_pending_created_at", "created_at", postgresql_where=text("status = 'pending'")),
    )


class LedgerEntry(Base):
    """Append-only: triggers reject UPDATE and DELETE (migration 0001) and TRUNCATE (0002).

    They stop a wrong query, not the table owner, who can drop or disable them."""

    __tablename__ = "ledger_entries"

    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    delta_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    topup_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        ForeignKeyConstraint(["wallet_id", "order_id"], ["orders.wallet_id", "orders.id"]),
        ForeignKeyConstraint(["wallet_id", "topup_id"], ["topups.wallet_id", "topups.id"]),
        CheckConstraint("seq > 0", name="seq_positive"),
        CheckConstraint(
            "(kind = 'topup' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)"
            " OR (kind = 'debit' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents < 0)"
            " OR (kind = 'refund' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents > 0)",
            name="kind_source_sign",
        ),
        Index("uq_ledger_entries_topup", "topup_id", unique=True, postgresql_where=text("kind = 'topup'")),
        Index("uq_ledger_entries_debit", "order_id", unique=True, postgresql_where=text("kind = 'debit'")),
        Index("uq_ledger_entries_refund", "order_id", unique=True, postgresql_where=text("kind = 'refund'")),
    )


class OrderCommand(Base):
    """Stored result of a pay/cancel command, replayed for a repeated Idempotency-Key."""

    __tablename__ = "order_commands"

    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    action: Mapped[str] = mapped_column(Text, primary_key=True)
    request_key: Mapped[str] = mapped_column(Text, primary_key=True)
    order_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    http_status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    result_code: Mapped[str] = mapped_column(Text, nullable=False)
    effect_seq: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id", "order_id"], ["orders.wallet_id", "orders.id"]),
        ForeignKeyConstraint(["wallet_id", "effect_seq"], ["ledger_entries.wallet_id", "ledger_entries.seq"]),
        CheckConstraint(_in("action", ORDER_ACTIONS), name="action"),
        CheckConstraint("http_status BETWEEN 200 AND 599", name="http_status"),
    )


class StripeEvent(Base):
    """Deduplication and audit of webhook deliveries; written in the transaction that applies the event."""

    __tablename__ = "stripe_events"

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    intent_id: Mapped[str] = mapped_column(Text, nullable=False)
    # No foreign keys: a mismatching event is recorded too.
    topup_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (CheckConstraint(_in("outcome", EVENT_OUTCOMES), name="outcome"),)
