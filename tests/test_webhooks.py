"""Stripe webhook: signature, synchronous apply, deduplication, ordering, mismatches."""

import asyncio
import time
import uuid

import pytest
from sqlalchemy import text

from app.payments.gateway import IntentSnapshot, ProviderUnavailable
from app.services.locking import set_after_wallet_lock_hook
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
from tests.support.sync import Gate, free_race, gather_all, wait_blocked_by


async def pending_confirmed(stack: Stack, customer: Customer, amount: int = 5_000) -> tuple[dict, str]:
    """A top-up whose payment succeeded at Stripe while webhooks were held back."""
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(amount)).json()
    intent_id = await customer.confirm(created, "succeed")
    return created, intent_id


@pytest.mark.parametrize("variant", ["bad_mac", "wrong_secret", "stale", "missing", "not_ascii"])
async def test_bad_signature_is_rejected_and_changes_nothing(stack: Stack, customer: Customer, variant: str) -> None:
    created, intent_id = await pending_confirmed(stack, customer)
    event = find_event(stack.stripe, intent_id, "payment_intent.succeeded")
    kwargs = {
        "bad_mac": {"signature": f"t={int(time.time())},v1={'0' * 64}"},
        "wrong_secret": {"secret": "whsec_attacker"},
        "stale": {"timestamp": int(time.time()) - 3600},
        "missing": {"signature": ""},
        "not_ascii": {"signature": f"t={int(time.time())},v1=é".encode()},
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


@pytest.mark.parametrize("closing", ["cancel", "key_window"])
@pytest.mark.parametrize("paid", [{"amount_received": 1}, {"amount": 4_000, "amount_received": 4_000}])
async def test_mispaid_unbound_topup_is_not_closed_as_failed(
    stack: Stack, customer: Customer, paid: dict, closing: str
) -> None:
    """A signed success with the wrong amount is on record for an unbound top-up. "Unbound" no longer
    means "unpaid": the customer must not be told `failed`, and the payment must stay findable."""
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    assert (await customer.create_topup(5_000)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    (intent,) = intents_for_topup(stack.stripe, topup_id)
    intent.update(status="succeeded", **paid)
    assert (await post_event(stack.http, make_event("payment_intent.succeeded", intent))).status_code == 204

    if closing == "cancel":
        r = await customer.cancel_topup(topup_id)
    else:
        async with stack.engine.begin() as conn:
            await conn.execute(
                text("UPDATE topups SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": topup_id}
            )
        r = await stack.http.post(f"/internal/topups/{topup_id}/reconcile", headers=stack.service)
    assert (r.status_code, r.json()["status"], r.json()["failure_code"]) == (200, "pending", None)
    assert await customer.balance() == 0

    # The query from docs/operations.md: the operator gets from the top-up to the payment at Stripe.
    async with stack.engine.connect() as conn:
        found = (await conn.execute(
            text("SELECT intent_id FROM stripe_events WHERE outcome = 'mismatch' AND topup_id = :id"), {"id": topup_id}
        )).scalars().all()
    assert found == [intent["id"]]


async def lost_create(stack: Stack, customer: Customer, amount: int, key: str) -> tuple[str, dict]:
    """Stripe created the PaymentIntent, but its answer and the webhook are lost: an unbound top-up."""
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    assert (await customer.create_topup(amount, key)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    (intent,) = intents_for_topup(stack.stripe, topup_id)
    return topup_id, intent


async def test_cancel_waiting_behind_a_mispaid_event_does_not_close_the_topup(stack: Stack, customer: Customer) -> None:
    """The cancel waits for the wallet lock while the event of a mispaid PaymentIntent commits. Above
    READ COMMITTED its snapshot is older than that commit, so without a conflict on the top-up row it
    would not see the event and would answer `failed` although money arrived."""
    topup_id, intent = await lost_create(stack, customer, 5_000, str(uuid.uuid4()))
    intent.update(status="succeeded", amount_received=1)

    gate = Gate("topup_apply", customer.wallet_id)
    set_after_wallet_lock_hook(gate)
    event = asyncio.create_task(post_event(stack.http, make_event("payment_intent.succeeded", intent)))
    pid = await gate.wait_locked()
    cancel = asyncio.create_task(customer.cancel_topup(topup_id))
    await wait_blocked_by(stack.engine, pid)
    gate.release.set()
    r_event, r_cancel = await gather_all(event, cancel)

    assert r_event.status_code == 204
    assert (r_cancel.status_code, r_cancel.json()["status"], r_cancel.json()["failure_code"]) == (200, "pending", None)
    assert [row[2] for row in await event_rows(stack.engine, intent["id"])] == ["mismatch"]


async def test_late_created_event_does_not_erase_the_decline_reason(stack: Stack, customer: Customer) -> None:
    """Stripe does not promise the order of events."""
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(3_000)).json()
    intent_id = await customer.confirm(created, "decline")
    for event_type in ("payment_intent.payment_failed", "payment_intent.created"):
        event = find_event(stack.stripe, intent_id, event_type)
        assert (await post_event(stack.http, event)).status_code == 204
    topup = await customer.topup(created["id"])
    assert (topup["status"], topup["failure_code"]) == ("pending", "generic_decline")


@pytest.mark.parametrize("webhook", ["delivered", "lost"])
@pytest.mark.parametrize("paid", [{"amount_received": 1}, {"amount": 4_000, "amount_received": 4_000}])
async def test_retry_of_a_mispaid_topup_never_returns_the_secret(
    stack: Stack, customer: Customer, paid: dict, webhook: str
) -> None:
    """Stripe answers a repeated create with its saved first response, so the client's retry gets the
    PaymentIntent as it was before the payment. The secret of a paid one must not be handed out."""
    key = str(uuid.uuid4())
    topup_id, intent = await lost_create(stack, customer, 5_000, key)
    intent.update(status="succeeded", **paid)
    if webhook == "delivered":
        assert (await post_event(stack.http, make_event("payment_intent.succeeded", intent))).status_code == 204

    for _ in range(2):
        r = await customer.create_topup(5_000, key)
        assert (r.status_code, r.json()["status"], r.json()["client_secret"]) == (200, "pending", None)
    assert await customer.balance() == 0
    # Money arrived, so it still must not be closed as `failed`.
    assert (await customer.cancel_topup(topup_id)).json()["status"] == "pending"


async def test_retry_of_a_paid_unbound_topup_credits_it(stack: Stack, customer: Customer) -> None:
    key = str(uuid.uuid4())
    _, intent = await lost_create(stack, customer, 5_000, key)
    intent.update(status="succeeded", amount_received=5_000)
    r = await customer.create_topup(5_000, key)
    assert (r.status_code, r.json()["status"], r.json()["client_secret"]) == (200, "succeeded", None)
    assert await customer.balance() == 5_000


async def test_retry_without_the_current_state_returns_no_secret(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stripe answers the repeated create but not the read after it: 503, and the next retry goes on."""
    key = str(uuid.uuid4())
    _, intent = await lost_create(stack, customer, 5_000, key)

    async def down(intent_id: str) -> IntentSnapshot:
        raise ProviderUnavailable("injected outage")

    monkeypatch.setattr(stack.services.topups.gateway, "retrieve_intent", down)
    r = await customer.create_topup(5_000, key)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "provider_unavailable")
    monkeypatch.undo()
    r = await customer.create_topup(5_000, key)
    assert (r.status_code, r.json()["client_secret"]) == (200, intent["client_secret"])
