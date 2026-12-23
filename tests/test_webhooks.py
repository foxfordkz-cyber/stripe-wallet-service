"""Stripe webhook: signature, synchronous apply, deduplication, ordering, mismatches."""

import time
import uuid

import pytest

from tests.conftest import Stack
from tests.support.customer import Customer
from tests.support.events import (
    event_rows,
    find_event,
    intents_for_topup,
    make_event,
    post_event,
    topup_row,
)
from tests.support.sync import free_race


async def pending_confirmed(stack: Stack, customer: Customer, amount: int = 5_000) -> tuple[dict, str]:
    """A top-up whose payment succeeded at Stripe while webhooks were held back."""
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(amount)).json()
    intent_id = await customer.confirm(created, "succeed")
    return created, intent_id


@pytest.mark.parametrize("variant", ["bad_mac", "wrong_secret", "stale", "missing"])
async def test_bad_signature_is_rejected_and_changes_nothing(stack: Stack, customer: Customer, variant: str) -> None:
    created, intent_id = await pending_confirmed(stack, customer)
    event = find_event(stack.stripe, intent_id, "payment_intent.succeeded")
    kwargs = {
        "bad_mac": {"signature": f"t={int(time.time())},v1={'0' * 64}"},
        "wrong_secret": {"secret": "whsec_attacker"},
        "stale": {"timestamp": int(time.time()) - 3600},
        "missing": {"signature": ""},
    }[variant]
    r = await post_event(stack.http, event, **kwargs)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_signature")
    assert (await customer.topup(created["id"]))["status"] == "pending"
    assert await event_rows(stack.engine, intent_id) == []
    assert await customer.balance() == 0


async def test_unhandled_event_type_is_acknowledged_without_effect(stack: Stack, customer: Customer) -> None:
    created, intent_id = await pending_confirmed(stack, customer)
    intent = stack.stripe.retrieve_intent(intent_id)
    r = await post_event(stack.http, make_event("charge.succeeded", intent))
    assert r.status_code == 204
    assert await event_rows(stack.engine, intent_id) == []
    assert (await customer.topup(created["id"]))["status"] == "pending"


async def test_duplicates_new_event_id_reconcile_and_stale_failure_credit_once(stack: Stack, customer: Customer) -> None:
    """Section 5: one event in parallel several times, another event id for the same payment,
    a concurrent reconcile and a late, older payment_failed event."""
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(7_000)).json()
    intent_id = await customer.confirm(created, "decline")
    await customer.confirm(created, "succeed")
    old_failure = find_event(stack.stripe, intent_id, "payment_intent.payment_failed")
    succeeded = find_event(stack.stripe, intent_id, "payment_intent.succeeded")
    copy_with_new_id = {**succeeded, "id": f"evt_copy_{uuid.uuid4().hex[:12]}"}

    responses = await free_race(
        *[lambda: post_event(stack.http, succeeded)] * 5,
        lambda: post_event(stack.http, copy_with_new_id),
        lambda: stack.http.post(f"/internal/topups/{created['id']}/reconcile", headers=stack.service),
        lambda: post_event(stack.http, old_failure),
    )
    assert all(r.status_code in (200, 204) for r in responses), [r.text for r in responses]

    topup = await customer.topup(created["id"])
    assert (topup["status"], topup["failure_code"]) == ("succeeded", None)
    assert await customer.balance() == 7_000
    assert [e["kind"] for e in await customer.entries()] == ["topup"]
    rows = await event_rows(stack.engine, intent_id)
    assert sorted(r[0] for r in rows) == sorted({succeeded["id"], copy_with_new_id["id"], old_failure["id"]})
    assert [r for r in rows if r[0] == copy_with_new_id["id"]] != []


async def test_stale_events_after_success_change_nothing(stack: Stack, customer: Customer) -> None:
    created = (await customer.create_topup(2_000)).json()
    intent_id = await customer.confirm(created, "succeed")
    await stack.stripe.drain()
    assert (await customer.topup(created["id"]))["status"] == "succeeded"
    for event_type in ("payment_intent.created", "payment_intent.payment_failed", "payment_intent.processing"):
        stale = make_event(event_type, {**stack.stripe.retrieve_intent(intent_id), "status": "requires_payment_method"})
        assert (await post_event(stack.http, stale)).status_code == 204
    assert (await customer.topup(created["id"]))["status"] == "succeeded"
    assert {r[2] for r in await event_rows(stack.engine, intent_id) if r[0].startswith("evt_test_")} == {"ignored"}
    assert await customer.balance() == 2_000


async def test_canceled_event_fails_the_topup(stack: Stack, customer: Customer) -> None:
    created = (await customer.create_topup(2_000)).json()
    stack.stripe.cancel_intent((await topup_row(stack.engine, created["id"]))["stripe_payment_intent_id"])
    await stack.stripe.drain()
    topup = await customer.topup(created["id"])
    assert (topup["status"], topup["failure_code"]) == ("failed", "requested_by_customer")


async def test_unknown_topup_is_recorded_as_mismatch(stack: Stack, customer: Customer) -> None:
    intent = {
        "id": f"pi_unknown_{uuid.uuid4().hex[:10]}", "object": "payment_intent", "amount": 5_000,
        "amount_received": 5_000, "currency": "usd", "status": "succeeded", "livemode": False,
        "metadata": {"topup_id": str(uuid.uuid4())},
    }
    r = await post_event(stack.http, make_event("payment_intent.succeeded", intent))
    assert r.status_code == 204
    assert [row[2] for row in await event_rows(stack.engine, intent["id"])] == ["mismatch"]


@pytest.mark.parametrize(
    "forgery",
    [
        {"amount": 9_999_999, "amount_received": 9_999_999},  # amount differs from the top-up
        {"amount_received": 1},                                # less money received than requested
        {"currency": "eur"},
        {"livemode": True},
        {"id": "pi_someone_else"},                             # not the bound PaymentIntent
    ],
)
async def test_signed_but_mismatching_success_moves_no_money(stack: Stack, customer: Customer, forgery: dict) -> None:
    created, intent_id = await pending_confirmed(stack, customer, 5_000)
    intent = {**stack.stripe.retrieve_intent(intent_id), **forgery}
    r = await post_event(stack.http, make_event("payment_intent.succeeded", intent))
    assert r.status_code == 204
    assert (await customer.topup(created["id"]))["status"] == "pending"
    assert await customer.balance() == 0
    assert [row[2] for row in await event_rows(stack.engine, intent["id"])] == ["mismatch"]


async def test_created_event_binds_intent_when_create_response_is_lost(stack: Stack, customer: Customer) -> None:
    key = str(uuid.uuid4())
    stack.stripe.fail_next_create = "lose_response"
    assert (await customer.create_topup(4_000, key)).status_code == 503
    await stack.stripe.drain()  # payment_intent.created arrives after the lost response
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    (intent,) = intents_for_topup(stack.stripe, topup_id)
    assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] == intent["id"]

    resumed = await customer.create_topup(4_000, key)
    assert resumed.status_code == 200 and resumed.json()["client_secret"] == intent["client_secret"]
    await customer.confirm(resumed.json())
    await stack.stripe.drain()
    assert (await customer.topup(topup_id))["status"] == "succeeded"
    assert len(intents_for_topup(stack.stripe, topup_id)) == 1


async def test_event_without_type_is_unhandled_not_a_crash(stack: Stack) -> None:
    assert await stack.services.topups.handle_event({"id": "evt_no_type", "data": {}}) == "unhandled"
    r = await post_event(stack.http, {"id": "evt_no_type", "data": {}})  # signed, but not an event
    assert (r.status_code, r.json()["error"]["code"]) == (400, "invalid_signature")


async def test_mismatching_amount_received_on_unbound_topup_does_not_bind_intent(
    stack: Stack, customer: Customer
) -> None:
    """A mismatching payment_intent.succeeded arriving before the top-up is bound must not
    persist stripe_payment_intent_id and block the legitimate PaymentIntent."""
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    key = str(uuid.uuid4())
    assert (await customer.create_topup(5_000, key)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] is None

    bogus_intent = {
        "id": f"pi_short_{uuid.uuid4().hex[:10]}",
        "object": "payment_intent",
        "amount": 5_000,
        "amount_received": 1,
        "currency": "usd",
        "status": "succeeded",
        "livemode": False,
        "metadata": {"topup_id": topup_id},
    }
    r = await post_event(stack.http, make_event("payment_intent.succeeded", bogus_intent))
    assert r.status_code == 204
    assert [row[2] for row in await event_rows(stack.engine, bogus_intent["id"])] == ["mismatch"]
    assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] is None
    assert (await customer.topup(topup_id))["status"] == "pending"
    assert await customer.balance() == 0

    # Retrying with the original key must still bind and credit the real PaymentIntent.
    stack.stripe.webhook_mode = "deliver"
    resumed = await customer.create_topup(5_000, key)
    assert resumed.status_code == 200 and resumed.json()["client_secret"]
    await customer.confirm(resumed.json(), "succeed")
    await stack.stripe.drain()
    assert (await customer.topup(topup_id))["status"] == "succeeded"
    assert await customer.balance() == 5_000
