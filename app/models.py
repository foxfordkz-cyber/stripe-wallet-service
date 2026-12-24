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
LEDGER_KINDS = ("topup", "debit", "refund", "reversal", "reversal_return")
ORDER_ACTIONS = ("pay", "cancel")
EVENT_OUTCOMES = ("applied", "ignored", "mismatch")
REVERSAL_KINDS = ("refund", "dispute")
# In this order: a reversal only moves to the right (docs/architecture.md, section 4).
REVERSAL_STATES = ("watching", "pending", "taken", "returned")
# What the worker does. The two sweeps are one row each and repeat; the others are one row for a top-up.
SWEEP_KINDS = ("sweep_pending", "sweep_reversals")
TOPUP_TASK_KINDS = ("topup_pending", "topup_reversal")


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
    # Money taken back by Stripe after the customer had spent it. The ledger sum is balance - debt.
    debt_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        UniqueConstraint("owner_id"),
        CheckConstraint("balance_cents >= 0", name="balance_non_negative"),
        CheckConstraint("debt_cents >= 0", name="debt_non_negative"),
        CheckConstraint("balance_cents = 0 OR debt_cents = 0", name="balance_or_debt"),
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
    # How much of the credit refunds and disputes at Stripe have taken back.
    reversed_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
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
        CheckConstraint(
            "reversed_cents BETWEEN 0 AND amount_cents AND (reversed_cents = 0 OR status = 'succeeded')",
            name="reversed_range",
        ),
        Index(None, "wallet_id", "created_at", "id"),
        Index("ix_topups_pending_created_at", "created_at", postgresql_where=text("status = 'pending'")),
    )


class TopupReversal(Base):
    """A refund or a dispute of a top-up made at Stripe, in its latest known state."""

    __tablename__ = "topup_reversals"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # the Stripe ID, re_... or du_...
    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    topup_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(Text, nullable=False)
    # What the ledger has taken for this row now; less than the amount if the top-up is used up.
    taken_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id", "topup_id"], ["topups.wallet_id", "topups.id"]),
        UniqueConstraint("wallet_id", "topup_id", "id"),
        CheckConstraint("amount_cents > 0", name="amount_positive"),
        CheckConstraint(_in("kind", REVERSAL_KINDS), name="kind"),
        CheckConstraint(_in("state", REVERSAL_STATES), name="state"),
        CheckConstraint(
            "taken_cents BETWEEN 0 AND amount_cents AND (taken_cents = 0 OR state IN ('pending', 'taken'))",
            name="taken_range",
        ),
    )


class LedgerEntry(Base):
    """Append-only: triggers reject UPDATE and DELETE (migration 0001) and TRUNCATE (0002). Two more (0005)
    reject a commit in which the balance of a wallet and its entries do not change together.

    They stop a wrong query, not the table owner, who can drop or disable them."""

    __tablename__ = "ledger_entries"

    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    delta_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    topup_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    reversal_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(["wallet_id"], ["wallets.id"]),
        ForeignKeyConstraint(["wallet_id", "order_id"], ["orders.wallet_id", "orders.id"]),
        ForeignKeyConstraint(["wallet_id", "topup_id"], ["topups.wallet_id", "topups.id"]),
        ForeignKeyConstraint(
            ["wallet_id", "topup_id", "reversal_id"],
            ["topup_reversals.wallet_id", "topup_reversals.topup_id", "topup_reversals.id"],
            name="fk_ledger_entries_reversal",
        ),
        CheckConstraint("seq > 0", name="seq_positive"),
        CheckConstraint(
            "(kind = 'topup' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)"
            " OR (kind = 'debit' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents < 0)"
            " OR (kind = 'refund' AND order_id IS NOT NULL AND topup_id IS NULL AND delta_cents > 0)"
            " OR (kind = 'reversal' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents < 0)"
            " OR (kind = 'reversal_return' AND topup_id IS NOT NULL AND order_id IS NULL AND delta_cents > 0)",
            name="kind_source_sign",
        ),
        CheckConstraint(
            "(kind IN ('reversal', 'reversal_return')) = (reversal_id IS NOT NULL)", name="reversal_source"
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


class WorkerTask(Base):
    """The queue of the worker (services/tasks.py). It says who asks Stripe about a top-up and when, never whether
    money moves. If the table is lost, the next sweep fills it again from `topups` and from Stripe.

    `topup_id` has no foreign key on purpose. Its check would lock the row in `topups`, so one busy wallet would
    stop the sweep for everybody, and a sweep would hold rows of many top-ups against the one lock order."""

    __tablename__ = "worker_tasks"

    key: Mapped[str] = mapped_column(Text, primary_key=True)  # the kind of a sweep, or the top-up ID
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    topup_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # When the task may be taken. While a worker has it, this is the end of the lease.
    run_at: Mapped[datetime] = _created_at()
    # Counted when the task is taken, so a task that kills its worker is counted too.
    attempts: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    # New for every attempt. A worker that was frozen for longer than its lease cannot finish the task of another.
    lease: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    gave_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint(_in("kind", (*SWEEP_KINDS, *TOPUP_TASK_KINDS)), name="kind"),
        CheckConstraint(f"(topup_id IS NULL) = ({_in('kind', SWEEP_KINDS)})", name="topup"),
        CheckConstraint("gave_up_at IS NULL OR topup_id IS NOT NULL", name="sweeps_go_on"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_worker_tasks_due", "run_at", postgresql_where=text("gave_up_at IS NULL")),
    )
