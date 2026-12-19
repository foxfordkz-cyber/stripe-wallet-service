"""Concurrency of order payments (docs/architecture.md, sections 2, 3 and 5).

Deterministic tests pause the first transaction right after it locks the wallet, prove with
pg_blocking_pids that the second request waits on that lock, then release. Free races start
all requests behind a barrier with no predetermined winner.
"""

import asyncio
import random
from collections import Counter

import pytest

from app.services.locking import set_after_wallet_lock_hook
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.sync import Gate, free_race, gather_all, wait_blocked_by


async def ordered(stack: Stack, customer: Customer, operation: str, first, second):  # type: ignore[no-untyped-def]
    """Run `first` until it holds the wallet lock, start `second`, wait until it is blocked
    by the first transaction, release. Returns both responses (first, second)."""
    gate = Gate(operation, customer.wallet_id)
    set_after_wallet_lock_hook(gate)
    first_task = asyncio.create_task(first())
    pid = await gate.wait_locked()
    second_task = asyncio.create_task(second())
    waiting = await wait_blocked_by(stack.engine, pid)
    print(f"\n  pg_blocking_pids: backend(s) {waiting} wait for the wallet row lock held by backend {pid} ({operation})")
    gate.release.set()
    return await gather_all(first_task, second_task)


def kinds(entries: list[dict]) -> list[tuple[str, int]]:
    return [(e["kind"], e["delta_cents"]) for e in entries]


# --- $100 against two $80 orders ------------------------------------------------------------


@pytest.mark.parametrize("winner", ["A", "B"])
async def test_two_80_orders_against_100_deterministic(stack: Stack, customer: Customer, winner: str) -> None:
    await customer.fund(10_000)
    order_a = await customer.create_order("ebook-basic")
    order_b = await customer.create_order("ebook-basic")
    first, second = (order_a, order_b) if winner == "A" else (order_b, order_a)

    r_first, r_second = await ordered(
        stack, customer, "pay", lambda: customer.pay(first["id"]), lambda: customer.pay(second["id"])
    )

    assert (r_first.status_code, r_first.json()["result_code"]) == (200, "paid")
    assert (r_second.status_code, r_second.json()["result_code"]) == (409, "insufficient_funds")
    assert r_second.json()["wallet"]["balance_cents"] == 2_000
    assert (await customer.order(first["id"]))["order"]["status"] == "paid"
    assert (await customer.order(second["id"]))["order"]["status"] == "created"
    assert await customer.balance() == 2_000
    debits = [e for e in await customer.entries() if e["kind"] == "debit"]
    assert [(d["order_id"], d["delta_cents"]) for d in debits] == [(first["id"], -8_000)]
    print(f"  {winner} paid 8000, the other got 409 insufficient_funds; balance 2000, one debit; invariants checked next")


async def test_two_80_orders_against_100_free_race(stack: Stack, make_customer: MakeCustomer) -> None:
    winners: Counter[str] = Counter()
    for _ in range(15):
        customer = await make_customer()
        await customer.fund(10_000)
        order_a = await customer.create_order("ebook-basic")
        order_b = await customer.create_order("ebook-basic")

        r_a, r_b = await free_race(lambda c=customer, o=order_a: c.pay(o["id"]), lambda c=customer, o=order_b: c.pay(o["id"]))

        outcomes = sorted([(r_a.status_code, r_a.json()["result_code"]), (r_b.status_code, r_b.json()["result_code"])])
        assert outcomes == [(200, "paid"), (409, "insufficient_funds")]
        assert await customer.balance() == 2_000
        assert len([e for e in await customer.entries() if e["kind"] == "debit"]) == 1
        winners["A" if r_a.status_code == 200 else "B"] += 1
    assert sum(winners.values()) == 15


# --- pay and cancel at the same time --------------------------------------------------------


@pytest.mark.parametrize("first_op", ["pay", "cancel"])
async def test_pay_and_cancel_enough_funds(stack: Stack, customer: Customer, first_op: str) -> None:
    await customer.fund(10_000)
    order = await customer.create_order("ebook-basic")
    pay = lambda: customer.pay(order["id"])  # noqa: E731
    cancel = lambda: customer.cancel(order["id"])  # noqa: E731

    if first_op == "pay":
        r_pay, r_cancel = await ordered(stack, customer, "pay", pay, cancel)
        expected = ((200, "paid"), (200, "refunded"), "cancelled", 10_000, [("debit", -8_000), ("refund", 8_000)])
    else:
        r_cancel, r_pay = await ordered(stack, customer, "cancel", cancel, pay)
        expected = ((200, "paid"), (409, "not_paid"), "paid", 2_000, [("debit", -8_000)])

    pay_out, cancel_out, status, balance, history = expected
    assert (r_pay.status_code, r_pay.json()["result_code"]) == pay_out
    assert (r_cancel.status_code, r_cancel.json()["result_code"]) == cancel_out
    detail = await customer.order(order["id"])
    assert detail["order"]["status"] == status
    assert detail["wallet"]["balance_cents"] == balance
    assert kinds(detail["entries"]) == history
    # The later response always shows the newer order version.
    assert max(r_pay.json()["order"]["version"], r_cancel.json()["order"]["version"]) == detail["order"]["version"]


@pytest.mark.parametrize("first_op", ["pay", "cancel"])
async def test_pay_and_cancel_insufficient_funds(stack: Stack, customer: Customer, first_op: str) -> None:
    await customer.fund(5_000)
    order = await customer.create_order("ebook-basic")
    pay = lambda: customer.pay(order["id"])  # noqa: E731
    cancel = lambda: customer.cancel(order["id"])  # noqa: E731

    if first_op == "pay":
        r_pay, r_cancel = await ordered(stack, customer, "pay", pay, cancel)
    else:
        r_cancel, r_pay = await ordered(stack, customer, "cancel", cancel, pay)

    assert (r_pay.status_code, r_pay.json()["result_code"]) == (409, "insufficient_funds")
    assert (r_cancel.status_code, r_cancel.json()["result_code"]) == (409, "not_paid")
    detail = await customer.order(order["id"])
    assert (detail["order"]["status"], detail["wallet"]["balance_cents"], detail["entries"]) == ("created", 5_000, [])


async def test_pay_and_cancel_free_race_matches_a_table_row(stack: Stack, make_customer: MakeCustomer) -> None:
    for _ in range(10):
        customer = await make_customer()
        await customer.fund(10_000)
        order = await customer.create_order("ebook-basic")
        r_pay, r_cancel = await free_race(lambda c=customer, o=order: c.pay(o["id"]),
                                          lambda c=customer, o=order: c.cancel(o["id"]))
        detail = await customer.order(order["id"])
        observed = (r_pay.json()["result_code"], r_cancel.json()["result_code"], detail["order"]["status"],
                    detail["wallet"]["balance_cents"], kinds(detail["entries"]))
        assert observed in [
            ("paid", "refunded", "cancelled", 10_000, [("debit", -8_000), ("refund", 8_000)]),
            ("paid", "not_paid", "paid", 2_000, [("debit", -8_000)]),
        ]


@pytest.mark.parametrize("first_op", ["pay", "cancel"])
async def test_repeat_pay_and_first_cancel_of_paid_order(stack: Stack, customer: Customer, first_op: str) -> None:
    await customer.fund(10_000)
    order = await customer.create_order("ebook-basic")
    assert (await customer.pay(order["id"])).status_code == 200
    pay = lambda: customer.pay(order["id"])  # noqa: E731
    cancel = lambda: customer.cancel(order["id"])  # noqa: E731

    if first_op == "pay":
        r_pay, r_cancel = await ordered(stack, customer, "pay", pay, cancel)
        assert r_pay.json()["result_code"] == "already_paid"
    else:
        r_cancel, r_pay = await ordered(stack, customer, "cancel", cancel, pay)
        assert (r_pay.status_code, r_pay.json()["result_code"]) == (409, "order_cancelled")
    assert r_cancel.json()["result_code"] == "refunded"
    detail = await customer.order(order["id"])
    assert detail["order"]["status"] == "cancelled"
    assert kinds(detail["entries"]) == [("debit", -8_000), ("refund", 8_000)]


# --- cancel and fulfill ---------------------------------------------------------------------


@pytest.mark.parametrize("first_op", ["cancel", "fulfill"])
async def test_cancel_and_fulfill(stack: Stack, customer: Customer, first_op: str) -> None:
    await customer.fund(10_000)
    order = await customer.create_order("ebook-basic")
    assert (await customer.pay(order["id"])).status_code == 200
    cancel = lambda: customer.cancel(order["id"])  # noqa: E731
    fulfill = lambda: stack.http.post(f"/internal/orders/{order['id']}/fulfill", headers=stack.service)  # noqa: E731

    if first_op == "cancel":
        r_cancel, r_fulfill = await ordered(stack, customer, "cancel", cancel, fulfill)
        assert (r_cancel.status_code, r_cancel.json()["result_code"]) == (200, "refunded")
        assert (r_fulfill.status_code, r_fulfill.json()["result_code"]) == (409, "order_cancelled")
        expected = ("cancelled", 10_000, [("debit", -8_000), ("refund", 8_000)])
    else:
        r_fulfill, r_cancel = await ordered(stack, customer, "fulfill", fulfill, cancel)
        assert (r_fulfill.status_code, r_fulfill.json()["result_code"]) == (200, "fulfilled")
        assert (r_cancel.status_code, r_cancel.json()["result_code"]) == (409, "already_fulfilled")
        expected = ("fulfilled", 2_000, [("debit", -8_000)])
    detail = await customer.order(order["id"])
    assert (detail["order"]["status"], detail["wallet"]["balance_cents"], kinds(detail["entries"])) == expected


# --- isolation between wallets --------------------------------------------------------------


async def test_held_wallet_does_not_block_another_wallet(stack: Stack, make_customer: MakeCustomer) -> None:
    alice, bob = await make_customer(), await make_customer()
    await alice.fund(10_000)
    await bob.fund(10_000)
    order_a = await alice.create_order("ebook-basic")
    order_b = await bob.create_order("ebook-basic")

    gate = Gate("pay", alice.wallet_id)
    set_after_wallet_lock_hook(gate)
    held = asyncio.create_task(alice.pay(order_a["id"]))
    await gate.wait_locked()

    r_bob = await asyncio.wait_for(bob.pay(order_b["id"]), timeout=3)  # must not wait for Alice
    assert r_bob.status_code == 200
    assert not held.done()

    gate.release.set()
    assert (await held).status_code == 200
    assert await alice.balance() == 2_000 and await bob.balance() == 2_000


# --- load: a burst of parallel requests over several wallets --------------------------------


async def test_parallel_burst_over_several_wallets(stack: Stack, make_customer: MakeCustomer) -> None:
    customers = [await make_customer() for _ in range(4)]
    for c in customers:
        await c.fund(10_000)
    orders = {c.owner_id: [await c.create_order("course-mini") for _ in range(8)] for c in customers}  # 8 x 2_500

    # Phase 1: every order is paid from two devices at once (different keys). 10_000 covers 4.
    calls = [
        (lambda c=c, o=o: c.pay(o["id"]))
        for c in customers for o in orders[c.owner_id] for _ in range(2)
    ]
    random.shuffle(calls)
    responses = await free_race(*calls)
    assert {r.status_code for r in responses} <= {200, 409}, [r.text for r in responses if r.status_code >= 500]
    for c in customers:
        statuses = Counter([(await c.order(o["id"]))["order"]["status"] for o in orders[c.owner_id]])
        assert statuses == {"paid": 4, "created": 4}
        assert await c.balance() == 0

    # Phase 2: cancel every paid order while paying every unpaid one, all at once.
    calls = []
    for c in customers:
        for o in orders[c.owner_id]:
            status = (await c.order(o["id"]))["order"]["status"]
            calls.append((lambda c=c, o=o: c.cancel(o["id"])) if status == "paid" else (lambda c=c, o=o: c.pay(o["id"])))
    random.shuffle(calls)
    responses = await free_race(*calls)
    assert {r.status_code for r in responses} <= {200, 409}
    for c in customers:
        statuses = [(await c.order(o["id"]))["order"]["status"] for o in orders[c.owner_id]]
        assert await c.balance() == 10_000 - 2_500 * statuses.count("paid")
