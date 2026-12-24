"""The rules for refunds and disputes without a database: plain rows and a session that only remembers.

They repeat the main cases of test_reversals.py, and each one fails for one mistake in the service
code. The real locks and races are in test_reversals.py.
"""

import uuid
from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from app.models import LedgerEntry, Order, Topup, TopupReversal, Wallet
from app.payments.gateway import IntentSnapshot, ReversalSnapshot
from app.services.locking import lock_order, lock_reversals, lock_topup, lock_wallet
from app.services.orders import OrderService
from app.services.reversals import record_reversal
from app.services.topups import TopupService


class MemorySession:
    """Returns the stored reversals, or `row` for every other SELECT."""

    def __init__(self, row: Any = None) -> None:
        self.row = row
        self.added: list[Any] = []
        self.statements: list[str] = []

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        pass

    async def execute(self, stmt: Any) -> "MemorySession":
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return self

    def scalars(self) -> list[TopupReversal]:
        return [o for o in self.added if isinstance(o, TopupReversal)]

    def scalar_one_or_none(self) -> Any:
        return self.row

    @property
    def entries(self) -> list[tuple[str, int]]:
        return [(o.kind, o.delta_cents) for o in self.added if isinstance(o, LedgerEntry)]


def rows(balance: int, status: str = "succeeded") -> tuple[MemorySession, Wallet, Topup]:
    wallet = Wallet(id=uuid.uuid4(), owner_id="a", balance_cents=balance, debt_cents=0, last_seq=1)
    topup = Topup(id=uuid.uuid4(), wallet_id=wallet.id, amount_cents=10_000, reversed_cents=0, status=status,
                  stripe_payment_intent_id="pi_1")
    return MemorySession(), wallet, topup


def refund(status: str, amount: int = 10_000, id: str = "re_1") -> ReversalSnapshot:
    return ReversalSnapshot(id=id, kind="refund", intent_id="pi_1", status=status, amount=amount, currency="usd",
                            livemode=False)


async def test_refunds_take_their_amount_and_at_most_the_topup() -> None:
    session, wallet, topup = rows(balance=15_000)
    await record_reversal(session, wallet, topup, refund("succeeded", 6_000))
    assert (wallet.balance_cents, topup.reversed_cents) == (9_000, 6_000)
    await record_reversal(session, wallet, topup, refund("succeeded", 7_000, id="re_2"))
    assert (wallet.balance_cents, topup.reversed_cents) == (5_000, 10_000)
    assert session.entries == [("reversal", -6_000), ("reversal", -4_000)]


async def test_a_late_event_does_not_move_the_state_back() -> None:
    session, wallet, topup = rows(balance=10_000)
    for status, outcome in (("pending", "applied"), ("failed", "applied"), ("succeeded", "ignored"), ("pending", "ignored")):
        assert (await record_reversal(session, wallet, topup, refund(status)))[0] == outcome
    assert wallet.balance_cents == 10_000
    assert session.entries == [("reversal", -10_000), ("reversal_return", 10_000)]


async def test_refund_of_spent_money_is_a_debt_that_blocks_payments() -> None:
    session, wallet, topup = rows(balance=2_000)
    await record_reversal(session, wallet, topup, refund("succeeded"))
    assert (wallet.balance_cents, wallet.debt_cents) == (0, 8_000)
    order = Order(id=uuid.uuid4(), wallet_id=wallet.id, amount_cents=1_000, status="created", version=1)
    assert await OrderService._pay(session, wallet, order) == (409, "wallet_in_debt", None)


async def test_refund_before_the_success_is_taken_with_the_credit() -> None:
    session, wallet, topup = rows(balance=0, status="pending")
    await record_reversal(session, wallet, topup, refund("succeeded", 4_000))
    assert session.entries == []
    paid = IntentSnapshot(id="pi_1", status="succeeded", amount=10_000, currency="usd", amount_received=10_000,
                          livemode=False, metadata={"topup_id": str(topup.id)})
    service = TopupService(None, None, None)  # type: ignore[arg-type]  # only the transition is used
    assert await service._transition(session, wallet, topup, paid, None) == ("applied", None)
    assert session.entries == [("topup", 10_000), ("reversal", -4_000)]
    assert (wallet.balance_cents, topup.reversed_cents) == (6_000, 4_000)


async def test_missing_money_of_a_known_refund_is_taken_later() -> None:
    session, wallet, topup = rows(balance=0, status="pending")
    await record_reversal(session, wallet, topup, refund("succeeded", 4_000))
    # An older version of the service credits the top-up and does not know the row of the refund.
    wallet.balance_cents, topup.status = 10_000, "succeeded"
    assert (await record_reversal(session, wallet, topup, refund("succeeded", 4_000)))[0] == "applied"
    assert (await record_reversal(session, wallet, topup, refund("succeeded", 4_000)))[0] == "ignored"
    assert session.entries == [("reversal", -4_000)]
    assert (wallet.balance_cents, topup.reversed_cents) == (6_000, 4_000)


@pytest.mark.parametrize("name", ["wallets", "orders", "topups", "topup_reversals"])
async def test_every_row_of_the_lock_order_is_read_for_update(name: str) -> None:
    _, wallet, topup = rows(balance=0)
    session = MemorySession(row=wallet)
    await {
        "wallets": lambda: lock_wallet(session, operation="pay", wallet_id=wallet.id),
        "orders": lambda: lock_order(session, wallet.id, uuid.uuid4()),
        "topups": lambda: lock_topup(session, wallet.id, topup.id),
        "topup_reversals": lambda: lock_reversals(session, topup),
    }[name]()
    [sql] = session.statements
    assert f"FROM {name}" in sql and sql.endswith("FOR UPDATE")
