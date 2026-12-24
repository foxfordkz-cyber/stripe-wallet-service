"""Refunds and disputes made at Stripe: the rules from docs/architecture.md, section 4."""

import asyncio
import itertools
import uuid
from functools import partial
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import app.services.reversals as reversals_module
from app.cli import duration
from app.db import sqlstate
from app.payments.gateway import ProviderUnavailable, ReversalSnapshot
from app.services.locking import set_after_wallet_lock_hook
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.events import event_rows, find_event, make_event, post_event, topup_row
from tests.support.sync import Gate, free_race, gather_all, wait_blocked_by
from tests.test_ledger_immutability import crash_after
from tests.test_webhooks import pending_confirmed

# ebook-basic costs 8000


async def paid_topup(stack: Stack, customer: Customer, amount: int = 10_000) -> tuple[str, str]:
    """(top-up id, PaymentIntent id) of a credited top-up."""
    topup_id = (await customer.fund(amount))["id"]
    return topup_id, (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"]


async def money(customer: Customer) -> tuple[int, int]:
    wallet = await customer.wallet()
    return wallet["balance_cents"], wallet["debt_cents"]


async def history(customer: Customer) -> list[tuple[str, int]]:
    return [(e["kind"], e["delta_cents"]) for e in reversed(await customer.entries())]


def events_of(stack: Stack, *object_ids: str) -> list[dict[str, Any]]:
    """Events about these Stripe objects in the order in which Stripe made them."""
    return [e for e in stack.stripe.events.values() if e["data"]["object"]["id"] in object_ids]


async def deliver(stack: Stack, *events: dict[str, Any]) -> None:
    for event in events:
        r = await post_event(stack.http, event)
        assert r.status_code == 204, r.text


async def reconcile(stack: Stack, topup_id: str) -> dict[str, Any]:
    r = await stack.http.post(f"/internal/topups/{topup_id}/reconcile", headers=stack.service)
    assert r.status_code == 200, r.text
    return r.json()


# --- one rule at a time ---------------------------------------------------------------------


async def test_partial_refunds_add_up_to_the_whole_topup(stack: Stack, customer: Customer) -> None:
    topup_id, intent_id = await paid_topup(stack, customer)
    first = stack.stripe.refund(intent_id, 3_000)
    await stack.stripe.drain()
    assert await money(customer) == (7_000, 0)
    assert (await customer.topup(topup_id))["reversed_cents"] == 3_000

    stack.stripe.refund(intent_id)  # the rest
    await stack.stripe.drain()
    assert await money(customer) == (0, 0)
    topup = await customer.topup(topup_id)
    assert (topup["status"], topup["reversed_cents"]) == ("succeeded", 10_000)
    assert await history(customer) == [("topup", 10_000), ("reversal", -3_000), ("reversal", -7_000)]
    entry = (await customer.entries())[1]
    assert (entry["topup_id"], entry["reversal_id"], entry["order_id"]) == (topup_id, first["id"], None)


@pytest.mark.parametrize(("outcome", "balance"), [("lost", 0), ("won", 10_000)])
async def test_dispute_takes_the_money_when_it_opens(stack: Stack, customer: Customer, outcome: str, balance: int) -> None:
    _, intent_id = await paid_topup(stack, customer)
    dispute = stack.stripe.dispute(intent_id)
    await stack.stripe.drain()
    assert await money(customer) == (0, 0)  # `created` and `funds_withdrawn` are two events, one debit

    stack.stripe.update_dispute(dispute["id"], "under_review")
    stack.stripe.update_dispute(dispute["id"], outcome)
    await stack.stripe.drain()
    assert await money(customer) == (balance, 0)
    returned = [("reversal_return", 10_000)] if outcome == "won" else []
    assert await history(customer) == [("topup", 10_000), ("reversal", -10_000), *returned]


async def test_late_win_after_a_loss_returns_the_money(stack: Stack, customer: Customer) -> None:
    _, intent_id = await paid_topup(stack, customer)
    dispute = stack.stripe.dispute(intent_id, status="lost")  # some disputes open as lost
    await stack.stripe.drain()
    assert await money(customer) == (0, 0)
    stack.stripe.update_dispute(dispute["id"], "won")
    await stack.stripe.drain()
    assert await money(customer) == (10_000, 0)


@pytest.mark.parametrize(("then", "balance"), [("warning_closed", 10_000), ("needs_response", 6_000)])
async def test_inquiry_moves_no_money_until_it_is_a_dispute(stack: Stack, customer: Customer, then: str, balance: int) -> None:
    _, intent_id = await paid_topup(stack, customer)
    dispute = stack.stripe.dispute(intent_id, 4_000, "warning_needs_response")
    await stack.stripe.drain()
    assert await money(customer) == (10_000, 0)
    stack.stripe.update_dispute(dispute["id"], then)
    await stack.stripe.drain()
    assert await money(customer) == (balance, 0)


@pytest.mark.parametrize("before", ["pending", "succeeded"])
@pytest.mark.parametrize("end", ["failed", "canceled"])
async def test_refund_that_did_not_reach_the_customer_is_given_back(
    stack: Stack, customer: Customer, before: str, end: str
) -> None:
    topup_id, intent_id = await paid_topup(stack, customer)
    refund = stack.stripe.refund(intent_id, 4_000, before)
    await stack.stripe.drain()
    assert await money(customer) == (6_000, 0)
    stack.stripe.update_refund(refund["id"], end)
    await stack.stripe.drain()
    assert await money(customer) == (10_000, 0)
    assert (await customer.topup(topup_id))["reversed_cents"] == 0
    assert await history(customer) == [("topup", 10_000), ("reversal", -4_000), ("reversal_return", 4_000)]


async def test_refunds_and_disputes_take_at_most_the_topup(stack: Stack, customer: Customer) -> None:
    """The bank disputes the full payment, and more, although a part was refunded before."""
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.refund(intent_id, 3_000)
    await stack.stripe.drain()  # otherwise the two webhooks race, and the dispute may take everything first
    dispute = stack.stripe.dispute(intent_id, 12_000)
    await stack.stripe.drain()
    assert await money(customer) == (0, 0)
    assert (await customer.topup(topup_id))["reversed_cents"] == 10_000
    assert await history(customer) == [("topup", 10_000), ("reversal", -3_000), ("reversal", -7_000)]

    stack.stripe.update_dispute(dispute["id"], "won")
    await stack.stripe.drain()
    assert await money(customer) == (7_000, 0)  # the refund stays


async def test_won_dispute_leaves_the_refund_that_had_no_room(stack: Stack, customer: Customer) -> None:
    """The dispute has taken the whole top-up, so a refund that was already on its way takes nothing.
    When the dispute is won, the refund takes its part."""
    _, intent_id = await paid_topup(stack, customer)
    dispute = stack.stripe.dispute(intent_id)
    await stack.stripe.drain()
    stack.stripe.refund(intent_id, 3_000)
    await stack.stripe.drain()
    assert await history(customer) == [("topup", 10_000), ("reversal", -10_000)]
    stack.stripe.update_dispute(dispute["id"], "won")
    await stack.stripe.drain()
    assert (await history(customer))[2:] == [("reversal_return", 10_000), ("reversal", -3_000)]
    assert await money(customer) == (7_000, 0)


# --- the money is already spent ---------------------------------------------------------------


async def spent_and_disputed(stack: Stack, customer: Customer) -> tuple[dict[str, Any], dict[str, Any]]:
    """10000 credited, 8000 paid for an order, then the whole payment disputed: a debt of 8000."""
    _, intent_id = await paid_topup(stack, customer)
    order = await customer.create_order()
    assert (await customer.pay(order["id"])).status_code == 200
    dispute = stack.stripe.dispute(intent_id)
    await stack.stripe.drain()
    assert await money(customer) == (0, 8_000)
    assert (await customer.order(order["id"]))["order"]["status"] == "paid"
    return order, dispute


async def test_debt_blocks_payments_until_new_money_covers_it(stack: Stack, customer: Customer) -> None:
    await spent_and_disputed(stack, customer)
    order, key = await customer.create_order(), str(uuid.uuid4())
    refused = await customer.pay(order["id"], key)
    assert (refused.status_code, refused.json()["result_code"]) == (409, "wallet_in_debt")
    assert refused.json()["wallet"]["debt_cents"] == 8_000

    await customer.fund(5_000)
    assert await money(customer) == (0, 3_000)
    assert (await customer.pay(order["id"])).json()["result_code"] == "wallet_in_debt"
    await customer.fund(11_000)
    assert await money(customer) == (8_000, 0)
    assert (await customer.pay(order["id"], key)).json()["result_code"] == "wallet_in_debt"  # a stored refusal
    assert (await customer.pay(order["id"])).json()["result_code"] == "paid"
    assert await money(customer) == (0, 0)


async def test_cancelled_order_pays_the_debt_first(stack: Stack, customer: Customer) -> None:
    order, _ = await spent_and_disputed(stack, customer)
    r = await customer.cancel(order["id"])
    assert (r.status_code, r.json()["result_code"]) == (200, "refunded")
    assert await money(customer) == (0, 0)


async def test_won_dispute_removes_the_debt(stack: Stack, customer: Customer) -> None:
    _, dispute = await spent_and_disputed(stack, customer)
    stack.stripe.update_dispute(dispute["id"], "won")
    await stack.stripe.drain()
    assert await money(customer) == (2_000, 0)


# --- repeated, late, reordered and simultaneous events ------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "balance"),
    [("refund_fails_then_dispute", 6_000), ("refund_then_dispute_won", 7_000)],
)
async def test_every_order_of_events_ends_in_the_same_place(
    stack: Stack, make_customer: MakeCustomer, scenario: str, balance: int
) -> None:
    """All 24 orders of four events, the success of the payment among them, then all of them again."""
    for order in itertools.permutations(range(4)):
        customer = await make_customer()
        _, intent_id = await pending_confirmed(stack, customer, 10_000)
        if scenario == "refund_fails_then_dispute":
            refund = stack.stripe.refund(intent_id, 3_000, "pending")
            stack.stripe.update_refund(refund["id"], "failed")
            dispute = stack.stripe.dispute(intent_id, 4_000, "warning_needs_response")
            stack.stripe.update_dispute(dispute["id"], "needs_response")
            changes = [*events_of(stack, refund["id"]), events_of(stack, dispute["id"])[-1]]
        else:
            refund = stack.stripe.refund(intent_id, 3_000)
            dispute = stack.stripe.dispute(intent_id, 10_000)
            stack.stripe.update_dispute(dispute["id"], "won")
            changes = [
                *events_of(stack, refund["id"]),
                find_event(stack.stripe, dispute["id"], "charge.dispute.created"),
                find_event(stack.stripe, dispute["id"], "charge.dispute.closed"),
            ]
        events = [find_event(stack.stripe, intent_id, "payment_intent.succeeded"), *changes]
        assert len(events) == 4
        await deliver(stack, *[events[i] for i in order])
        assert await money(customer) == (balance, 0), order
        entries = await history(customer)
        await deliver(stack, *[events[i] for i in order])
        assert await history(customer) == entries, order


async def test_repeated_refund_events_and_reconcile_take_once(stack: Stack, customer: Customer) -> None:
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 4_000)
    (created,) = events_of(stack, refund["id"])
    copy_with_new_id = {**created, "id": f"evt_copy_{uuid.uuid4().hex[:12]}"}
    updated = make_event("refund.updated", refund)
    responses = await free_race(
        *[lambda: post_event(stack.http, created)] * 4,
        lambda: post_event(stack.http, copy_with_new_id),
        lambda: post_event(stack.http, updated),
        lambda: stack.http.post(f"/internal/topups/{topup_id}/reconcile", headers=stack.service),
    )
    assert all(r.status_code in (200, 204) for r in responses), [r.text for r in responses]
    assert await history(customer) == [("topup", 10_000), ("reversal", -4_000)]
    rows = {r[0]: r[2] for r in await event_rows(stack.engine, intent_id)}
    assert {created["id"], copy_with_new_id["id"], updated["id"]} <= set(rows)
    assert list(rows.values()).count("applied") <= 3  # the binding, the credit, at most one refund event


async def test_two_reversals_at_the_same_time_share_the_topup(stack: Stack, customer: Customer) -> None:
    """A refund of 6000 holds the wallet, a dispute of 7000 waits for it and gets only the rest."""
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    refund, dispute = stack.stripe.refund(intent_id, 6_000), stack.stripe.dispute(intent_id, 7_000)
    gate = Gate("topup_reversal", customer.wallet_id)
    set_after_wallet_lock_hook(gate)
    first = asyncio.create_task(post_event(stack.http, find_event(stack.stripe, refund["id"], "refund.created")))
    pid = await gate.wait_locked()
    second = asyncio.create_task(
        post_event(stack.http, find_event(stack.stripe, dispute["id"], "charge.dispute.created")))
    await wait_blocked_by(stack.engine, pid)
    gate.release.set()
    assert [r.status_code for r in await gather_all(first, second)] == [204, 204]
    assert await history(customer) == [("topup", 10_000), ("reversal", -6_000), ("reversal", -4_000)]
    assert (await customer.topup(topup_id))["reversed_cents"] == 10_000


@pytest.mark.parametrize("first", ["pay", "refund"])
async def test_refund_during_a_payment(stack: Stack, customer: Customer, first: str) -> None:
    """10000 on the wallet, an order of 8000 and a refund of 5000. Both orders are possible: the payment
    wins and the refund leaves a debt, or the refund wins and the payment is refused."""
    _, intent_id = await paid_topup(stack, customer)
    order = await customer.create_order()
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 5_000)
    calls = {
        "pay": lambda: customer.pay(order["id"]),
        "refund": lambda: post_event(stack.http, find_event(stack.stripe, refund["id"], "refund.created")),
    }
    gate = Gate("pay" if first == "pay" else "topup_reversal", customer.wallet_id)
    set_after_wallet_lock_hook(gate)
    holder = asyncio.create_task(calls.pop(first)())
    pid = await gate.wait_locked()
    ((_, other),) = calls.items()
    waiter = asyncio.create_task(other())
    await wait_blocked_by(stack.engine, pid)
    gate.release.set()
    r_holder, r_waiter = await gather_all(holder, waiter)

    paid = r_holder if first == "pay" else r_waiter
    if first == "pay":
        assert (paid.status_code, paid.json()["result_code"]) == (200, "paid")
        assert await money(customer) == (0, 3_000)
    else:
        assert (paid.status_code, paid.json()["result_code"]) == (409, "insufficient_funds")
        assert await money(customer) == (5_000, 0)


async def test_refund_races_with_payments_without_a_chosen_winner(stack: Stack, make_customer: MakeCustomer) -> None:
    for _ in range(10):
        customer = await make_customer()
        stack.stripe.webhook_mode = "deliver"
        _, intent_id = await paid_topup(stack, customer)
        orders = [await customer.create_order() for _ in range(2)]
        stack.stripe.webhook_mode = "suppress"
        refund = stack.stripe.refund(intent_id)
        event = find_event(stack.stripe, refund["id"], "refund.created")
        r_refund, *payments = await free_race(
            partial(post_event, stack.http, event), *[partial(customer.pay, o["id"]) for o in orders])
        assert r_refund.status_code == 204
        paid = [r for r in payments if r.status_code == 200]
        assert len(paid) <= 1
        assert await money(customer) == ((0, 8_000) if paid else (0, 0))


async def test_credit_that_waits_behind_a_refund_event_sees_it(stack: Stack, customer: Customer) -> None:
    """The refund event is first and only stores the refund, because the top-up is still pending. The
    success waits for its locks. Above READ COMMITTED its snapshot is older than the stored refund, so
    without a conflict on the top-up row it would credit the full amount."""
    created, intent_id = await pending_confirmed(stack, customer, 10_000)
    refund = stack.stripe.refund(intent_id, 3_000)
    gate = Gate("topup_reversal", customer.wallet_id)
    set_after_wallet_lock_hook(gate)
    refund_event = asyncio.create_task(
        post_event(stack.http, find_event(stack.stripe, refund["id"], "refund.created")))
    pid = await gate.wait_locked()
    success = asyncio.create_task(
        post_event(stack.http, find_event(stack.stripe, intent_id, "payment_intent.succeeded")))
    await wait_blocked_by(stack.engine, pid)
    gate.release.set()
    assert [r.status_code for r in await gather_all(refund_event, success)] == [204, 204]
    assert await history(customer) == [("topup", 10_000), ("reversal", -3_000)]
    assert (await customer.topup(created["id"]))["reversed_cents"] == 3_000


# --- lost events -------------------------------------------------------------------------------


async def test_reconcile_finds_a_lost_refund_and_a_lost_win(stack: Stack, customer: Customer) -> None:
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 3_000)
    dispute = stack.stripe.dispute(intent_id, 7_000)
    assert await money(customer) == (10_000, 0)
    for _ in range(2):  # the second run changes nothing
        assert (await reconcile(stack, topup_id))["reversed_cents"] == 10_000
        assert await money(customer) == (0, 0)
    stack.stripe.update_dispute(dispute["id"], "won")
    assert (await reconcile(stack, topup_id))["reversed_cents"] == 3_000
    entries = await history(customer)

    late = events_of(stack, refund["id"], dispute["id"])
    await deliver(stack, *late)
    assert await history(customer) == entries
    stored = {r[0]: r[2] for r in await event_rows(stack.engine, intent_id)}
    assert {stored[e["id"]] for e in late} == {"ignored"}


async def test_reconcile_after_the_success_and_the_refund_are_both_lost(stack: Stack, customer: Customer) -> None:
    created, intent_id = await pending_confirmed(stack, customer, 10_000)
    stack.stripe.refund(intent_id, 4_000)
    topup = await reconcile(stack, created["id"])
    assert (topup["status"], topup["reversed_cents"]) == ("succeeded", 4_000)
    assert await money(customer) == (6_000, 0)


async def test_sweep_applies_lost_refunds_of_the_account(stack: Stack, customer: Customer) -> None:
    """The CLI asks for the refunds and disputes of the account, not for every paid top-up."""
    _, intent_id = await paid_topup(stack, customer)
    foreign = await stack.stripe.create_intent({"amount": 2_000, "currency": "usd"}, None)
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.confirm(foreign["id"], foreign["client_secret"], "succeed")
    mine, other = stack.stripe.refund(intent_id, 3_000), stack.stripe.refund(foreign["id"])
    old = stack.stripe.refund(intent_id, 1_000)
    stack.stripe.refunds[old["id"]]["created"] -= 3 * 3600

    results = dict(await stack.services.topups.reconcile_reversals(duration("1h")))
    assert (results[mine["id"]], results[other["id"]], old["id"] in results) == ("applied", "unknown", False)
    assert await money(customer) == (7_000, 0)
    again = dict(await stack.services.topups.reconcile_reversals(duration("4h")))
    assert (again[mine["id"]], again[old["id"]]) == ("ignored", "applied")
    assert await money(customer) == (6_000, 0)


async def test_reconcile_takes_the_money_that_an_older_version_missed(stack: Stack, customer: Customer) -> None:
    """The refund is stored, but the credit was made by a version that does not look at refunds."""
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 3_000)
    async with stack.engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO topup_reversals (id, wallet_id, topup_id, kind, amount_cents, state, taken_cents) "
                 "VALUES (:id, :w, :t, 'refund', 3000, 'taken', 0)"),
            {"id": refund["id"], "w": customer.wallet_id, "t": topup_id})
    results = dict(await stack.services.topups.reconcile_reversals(duration("1h")))
    assert results[refund["id"]] == "applied"
    assert await money(customer) == (7_000, 0)
    assert dict(await stack.services.topups.reconcile_reversals(duration("1h")))[refund["id"]] == "ignored"
    assert (await history(customer))[1:] == [("reversal", -3_000)]


async def test_reconcile_reports_a_dispute_that_is_lost_after_it_was_won(
    stack: Stack, customer: Customer, caplog: pytest.LogCaptureFixture
) -> None:
    _, intent_id = await paid_topup(stack, customer)
    dispute = stack.stripe.dispute(intent_id)
    await stack.stripe.drain()
    stack.stripe.update_dispute(dispute["id"], "won")
    await stack.stripe.drain()
    stack.stripe.update_dispute(dispute["id"], "lost")
    await stack.stripe.drain()
    # An event can be late, so it changes nothing. Reconcile reads the present state.
    assert await money(customer) == (10_000, 0)
    assert "lost" not in caplog.text
    for _ in range(2):  # as long as Stripe says so
        assert dict(await stack.services.topups.reconcile_reversals(duration("1h")))[dispute["id"]] == "mismatch"
    assert f"{dispute['id']} lost" in caplog.text and "returned" in caplog.text
    assert await money(customer) == (10_000, 0)


async def test_event_of_an_old_api_version_is_reported(
    stack: Stack, customer: Customer, caplog: pytest.LogCaptureFixture
) -> None:
    """Before 2024-10-28 Stripe sends no `refund.*` event for a card payment. The service sees the version
    in every event, so it can say so before the first refund is missed."""
    _, intent_id = await paid_topup(stack, customer)
    event = find_event(stack.stripe, intent_id, "payment_intent.succeeded")
    await deliver(stack, {**event, "api_version": "2024-10-28.acacia"}, {**event, "api_version": None})
    assert "API version" not in caplog.text
    await deliver(stack, {**event, "api_version": "2024-06-20"})
    assert "API version 2024-06-20" in caplog.text


async def test_reconcile_of_a_paid_topup_while_stripe_is_down(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    topup_id, _ = await paid_topup(stack, customer)

    async def down(**_: Any) -> list[ReversalSnapshot]:
        raise ProviderUnavailable("injected outage")

    monkeypatch.setattr(stack.services.topups.gateway, "list_reversals", down)
    r = await stack.http.post(f"/internal/topups/{topup_id}/reconcile", headers=stack.service)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "provider_unavailable")


# --- events that do not fit ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ({"currency": "eur"}, "mismatch"),
        ({"amount": 0}, "mismatch"),
        ({"status": "prevented"}, "mismatch"),      # Stripe does not say where the money is
        ({"status": "a_new_status"}, "mismatch"),
        ({"livemode": True}, "mismatch"),
        ({"amount": None}, "mismatch"),             # malformed
        ({"payment_intent": "pi_not_ours"}, "mismatch"),
        ({"payment_intent": None}, "mismatch"),     # a payment without a PaymentIntent
    ],
)
async def test_signed_event_that_does_not_fit_moves_no_money(
    stack: Stack, customer: Customer, change: dict[str, Any], outcome: str
) -> None:
    _, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    event = make_event("charge.dispute.created", {**stack.stripe.dispute(intent_id), **change})
    await deliver(stack, event)
    async with stack.engine.connect() as conn:
        stored = await conn.scalar(text("SELECT outcome FROM stripe_events WHERE event_id = :e"), {"e": event["id"]})
    assert stored == outcome
    assert await money(customer) == (10_000, 0)


async def test_live_refund_event_is_a_mismatch(stack: Stack, customer: Customer) -> None:
    """A refund object has no `livemode`, only the event around it."""
    _, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    event = {**make_event("refund.created", stack.stripe.refund(intent_id)), "livemode": True}
    await deliver(stack, event)
    assert (event["id"], "refund.created", "mismatch") in await event_rows(stack.engine, intent_id)
    assert await money(customer) == (10_000, 0)


async def test_same_refund_with_another_amount_is_a_mismatch(stack: Stack, customer: Customer) -> None:
    _, intent_id = await paid_topup(stack, customer)
    refund = stack.stripe.refund(intent_id, 3_000)
    await stack.stripe.drain()
    event = make_event("refund.updated", {**refund, "amount": 5_000})
    await deliver(stack, event)
    assert (event["id"], "refund.updated", "mismatch") in await event_rows(stack.engine, intent_id)
    assert await money(customer) == (7_000, 0)


async def test_refund_of_a_topup_that_was_never_paid_is_a_mismatch(stack: Stack, customer: Customer) -> None:
    created = (await customer.create_topup(2_000)).json()
    intent_id = (await topup_row(stack.engine, created["id"]))["stripe_payment_intent_id"]
    stack.stripe.cancel_intent(intent_id)
    await stack.stripe.drain()
    event = make_event("refund.created", {"id": f"re_{uuid.uuid4().hex}", "object": "refund", "amount": 2_000,
                                          "currency": "usd", "payment_intent": intent_id, "status": "succeeded"})
    await deliver(stack, event)
    assert (event["id"], "refund.created", "mismatch") in await event_rows(stack.engine, intent_id)
    assert (await customer.topup(created["id"]))["status"] == "failed"
    assert await money(customer) == (0, 0)


async def test_unsigned_refund_and_the_older_event_types_change_nothing(stack: Stack, customer: Customer) -> None:
    _, intent_id = await paid_topup(stack, customer)
    before = await event_rows(stack.engine, intent_id)
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id)
    r = await post_event(stack.http, events_of(stack, refund["id"])[0], secret="whsec_attacker")
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_signature")
    # Stripe reports the same refund in two older event types: 204, and refund.created does the work.
    await deliver(stack, make_event("charge.refunded", {"id": refund["charge"], "object": "charge"}),
                  make_event("charge.refund.updated", refund))
    assert await event_rows(stack.engine, intent_id) == before
    assert await money(customer) == (10_000, 0)


# --- all or nothing, and the constraints of the database -------------------------------------------


async def test_crash_inside_a_refund_transaction_then_redelivery_applies_once(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    topup_id, intent_id = await paid_topup(stack, customer)
    stack.stripe.webhook_mode = "suppress"
    event = events_of(stack, stack.stripe.refund(intent_id, 4_000)["id"])[0]
    monkeypatch.setattr(reversals_module, "append_entry", crash_after(reversals_module.append_entry))
    assert (await post_event(stack.http, event)).status_code == 500  # Stripe will deliver again
    assert await money(customer) == (10_000, 0)
    assert (await customer.topup(topup_id))["reversed_cents"] == 0
    async with stack.engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM topup_reversals WHERE topup_id = :t"), {"t": topup_id}) == 0

    monkeypatch.undo()
    await deliver(stack, event, event)
    assert await history(customer) == [("topup", 10_000), ("reversal", -4_000)]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE wallets SET debt_cents = 1 WHERE id = :w",   # a balance and a debt at the same time
        "UPDATE wallets SET balance_cents = 0, debt_cents = -1 WHERE id = :w",
        "UPDATE topups SET reversed_cents = amount_cents + 1 WHERE wallet_id = :w",
        "UPDATE topup_reversals SET taken_cents = amount_cents + 1 WHERE wallet_id = :w",
        "UPDATE topup_reversals SET state = 'returned' WHERE wallet_id = :w",  # but the money is still taken
        "INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) "  # without its refund
        "SELECT :w, 99, 'reversal', -1, id FROM topups WHERE wallet_id = :w",
    ],
)
async def test_database_refuses_an_impossible_reversal(stack: Stack, customer: Customer, statement: str) -> None:
    _, intent_id = await paid_topup(stack, customer)
    stack.stripe.refund(intent_id, 4_000)
    await stack.stripe.drain()
    with pytest.raises(DBAPIError) as info:
        async with stack.engine.begin() as conn:
            await conn.execute(text(statement), {"w": customer.wallet_id})
    assert sqlstate(info.value) == "23514"
