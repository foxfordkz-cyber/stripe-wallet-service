"""Top-up lifecycle through the API (docs/architecture.md, section 4)."""

import uuid
from dataclasses import replace
from typing import Any

import pytest

from app.payments.gateway import IntentSnapshot
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.events import intents_for_topup, topup_row


async def test_create_returns_secret_once_bound_and_repeat_returns_same_intent(customer: Customer) -> None:
    key = str(uuid.uuid4())
    first = await customer.create_topup(2_500, key)
    assert first.status_code == 201
    body = first.json()
    assert (body["status"], body["amount_cents"], body["currency"]) == ("pending", 2_500, "usd")
    assert body["client_secret"] and first.headers["cache-control"] == "no-store"

    again = await customer.create_topup(2_500, key)
    assert again.status_code == 200
    assert again.json()["id"] == body["id"] and again.json()["client_secret"] == body["client_secret"]

    conflict = await customer.create_topup(3_000, key)
    assert (conflict.status_code, conflict.json()["error"]["code"]) == (409, "idempotency_conflict")
    # The read API never exposes the secret.
    assert "client_secret" not in await customer.topup(body["id"])


@pytest.mark.parametrize("amount", [49, 100_000_000, 10.5, "100", True, None])
async def test_invalid_amounts_are_rejected_without_rounding(customer: Customer, amount: object) -> None:
    r = await customer.http.post("/v1/topups", json={"amount_cents": amount}, headers=customer._headers(None))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error")


async def test_page_close_and_several_topups_then_spend(stack: Stack, customer: Customer) -> None:
    """Scenario from section 5: closing the page, two successful top-ups, a declined one."""
    key = str(uuid.uuid4())
    first = (await customer.create_topup(6_000, key)).json()
    # The client restarts: the top-up is visible in the list and the same key resumes payment.
    listed = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"]
    assert [(t["id"], t["status"]) for t in listed] == [(first["id"], "pending")]
    resumed = (await customer.create_topup(6_000, key)).json()
    assert resumed["client_secret"] == first["client_secret"]
    await customer.confirm(resumed)

    second = (await customer.create_topup(4_000)).json()
    await customer.confirm(second)

    third = (await customer.create_topup(3_000)).json()
    await customer.confirm(third, "decline")
    await stack.stripe.drain()
    declined = await customer.topup(third["id"])
    assert (declined["status"], declined["failure_code"]) == ("pending", "generic_decline")
    cancelled = await customer.cancel_topup(third["id"])
    assert (cancelled.status_code, cancelled.json()["status"]) == (200, "failed")

    statuses = sorted(t["status"] for t in (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"])
    assert statuses == ["failed", "succeeded", "succeeded"]
    assert await customer.balance() == 10_000

    order = await customer.create_order("ebook-basic")
    assert (await customer.pay(order["id"])).status_code == 200
    assert (await customer.cancel(order["id"])).status_code == 200
    other = await customer.create_order("ebook-pro")
    assert (await customer.pay(other["id"])).status_code == 200
    assert await customer.balance() == 1_000


async def test_declined_card_then_another_card_succeeds(stack: Stack, customer: Customer) -> None:
    created = (await customer.create_topup(1_500)).json()
    await customer.confirm(created, "decline")
    await stack.stripe.drain()
    assert (await customer.topup(created["id"]))["failure_code"] == "generic_decline"
    await customer.confirm(created, "succeed")  # same client secret, another card
    await stack.stripe.drain()
    topup = await customer.topup(created["id"])
    assert (topup["status"], topup["failure_code"]) == ("succeeded", None)
    assert await customer.balance() == 1_500


async def test_processing_stays_pending_until_final_state(stack: Stack, customer: Customer) -> None:
    created = (await customer.create_topup(2_000)).json()
    intent_id = await customer.confirm(created, "processing")
    await stack.stripe.drain()
    assert (await customer.topup(created["id"]))["status"] == "pending"
    assert (await customer.create_topup(2_000)).status_code == 201  # unrelated new top-up still works
    stack.stripe.finish_processing(intent_id, "succeed")
    await stack.stripe.drain()
    assert (await customer.topup(created["id"]))["status"] == "succeeded"
    assert await customer.balance() == 2_000


async def test_provider_unavailable_on_create_then_retry(stack: Stack, customer: Customer) -> None:
    key = str(uuid.uuid4())
    stack.stripe.fail_next_create = "unavailable"
    r = await customer.create_topup(2_000, key)
    assert (r.status_code, r.json()["error"]["code"]) == (503, "provider_unavailable")
    row = await topup_row(stack.engine, (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"])
    assert (row["status"], row["stripe_payment_intent_id"]) == ("pending", None)

    retry = await customer.create_topup(2_000, key)
    assert retry.status_code == 200 and retry.json()["client_secret"]
    assert len(intents_for_topup(stack.stripe, retry.json()["id"])) == 1


async def test_definitive_provider_rejection_fails_the_topup(stack: Stack, customer: Customer) -> None:
    stack.stripe.fail_next_create = "reject"
    r = await customer.create_topup(2_000)
    assert r.status_code == 201
    assert (r.json()["status"], r.json()["failure_code"], r.json()["client_secret"]) == (
        "failed", "parameter_invalid_integer", None)


async def test_cancel_unbound_topup_closes_it_locally(stack: Stack, customer: Customer) -> None:
    """Create response lost and no webhook: no secret was ever issued, so cancel is local."""
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    key = str(uuid.uuid4())
    assert (await customer.create_topup(2_000, key)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]

    cancelled = await customer.cancel_topup(topup_id)
    assert (cancelled.json()["status"], cancelled.json()["failure_code"]) == ("failed", "canceled")
    repeat = await customer.create_topup(2_000, key)
    assert (repeat.status_code, repeat.json()["status"], repeat.json()["client_secret"]) == (200, "failed", None)


async def test_client_retry_after_a_lost_create_response_gets_the_same_intent(stack: Stack, customer: Customer) -> None:
    """Stripe created the PaymentIntent, the response and the webhook are both lost: the client's own
    retry binds that intent through the same Stripe key instead of creating a second one."""
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    key = str(uuid.uuid4())
    assert (await customer.create_topup(2_000, key)).status_code == 503
    retry = await customer.create_topup(2_000, key)
    assert retry.status_code == 200
    (intent,) = intents_for_topup(stack.stripe, retry.json()["id"])
    assert retry.json()["client_secret"] == intent["client_secret"]
    assert (await topup_row(stack.engine, retry.json()["id"]))["stripe_payment_intent_id"] == intent["id"]


@pytest.mark.parametrize("winner", ["confirm", "cancel"])
async def test_cancel_racing_a_confirmation(stack: Stack, customer: Customer, winner: str) -> None:
    """Another device confirms with an earlier secret while the customer cancels.
    Stripe's final state decides; the webhook for it is lost and the cancel's reconcile sees it."""
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(3_000)).json()
    if winner == "confirm":
        await customer.confirm(created, "succeed")
        result = (await customer.cancel_topup(created["id"])).json()
        assert result["status"] == "succeeded"
        assert await customer.balance() == 3_000
    else:
        result = (await customer.cancel_topup(created["id"])).json()
        assert (result["status"], result["failure_code"]) == ("failed", "requested_by_customer")
        with pytest.raises(Exception, match="unexpected_state"):
            await customer.confirm(created, "succeed")
        assert await customer.balance() == 0


async def test_list_pagination_and_ownership(make_customer: MakeCustomer) -> None:
    alice, bob = await make_customer(), await make_customer()
    ids = [(await alice.create_topup(100 + i)).json()["id"] for i in range(3)]
    page1 = (await alice.http.get("/v1/topups", headers=alice.auth, params={"limit": 2})).json()
    page2 = (await alice.http.get("/v1/topups", headers=alice.auth,
                                  params={"limit": 2, "cursor": page1["next_cursor"]})).json()
    assert [t["id"] for t in page1["items"] + page2["items"]] == ids[::-1]
    assert page2["next_cursor"] is None

    assert (await bob.http.get(f"/v1/topups/{ids[0]}", headers=bob.auth)).status_code == 404
    assert (await bob.cancel_topup(ids[0])).status_code == 404
    assert (await bob.http.get("/v1/topups", headers=bob.auth)).json()["items"] == []
    bad = await alice.http.get("/v1/topups", headers=alice.auth, params={"cursor": "!!!"})
    assert (bad.status_code, bad.json()["error"]["code"]) == (422, "invalid_cursor")


async def test_auth_is_required(stack: Stack) -> None:
    assert (await stack.http.get("/v1/wallet")).status_code == 401
    assert (await stack.http.get("/v1/wallet", headers={"Authorization": "Bearer not-a-jwt"})).status_code == 401
    assert (await stack.http.post("/internal/topups/00000000-0000-0000-0000-000000000000/reconcile")).status_code == 401


@pytest.mark.parametrize(
    "override",
    [
        {"livemode": True},
        {"amount": 9_999},
        {"currency": "eur"},
        {"metadata": {"topup_id": str(uuid.uuid4())}},
    ],
)
async def test_mismatched_create_intent_never_exposes_client_secret(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch, override: dict[str, Any]
) -> None:
    """POST /v1/topups must never return client_secret for an unbound or mismatched PaymentIntent."""
    stack.stripe.webhook_mode = "suppress"
    real_create = stack.services.topups.gateway.create_intent

    async def mismatched_create(*, topup_id: uuid.UUID, amount_cents: int, idempotency_key: str) -> IntentSnapshot:
        intent = await real_create(topup_id=topup_id, amount_cents=amount_cents, idempotency_key=idempotency_key)
        return replace(intent, **override)

    monkeypatch.setattr(stack.services.topups.gateway, "create_intent", mismatched_create)
    key = str(uuid.uuid4())
    r = await customer.create_topup(2_500, key)
    assert r.status_code == 201
    body = r.json()
    assert body["client_secret"] is None
    assert (await topup_row(stack.engine, body["id"]))["stripe_payment_intent_id"] is None
    # Nobody holds the secret, so nobody can pay: a final answer, not `pending` until the 24 h window ends.
    assert (body["status"], body["failure_code"]) == ("failed", "provider_mismatch")

    monkeypatch.undo()
    repeat = await customer.create_topup(2_500, key)
    assert (repeat.status_code, repeat.json()["status"], repeat.json()["client_secret"]) == (200, "failed", None)
    fresh = await customer.create_topup(2_500)  # a new key starts a top-up that can be paid
    assert fresh.json()["status"] == "pending" and fresh.json()["client_secret"]


async def test_mismatched_retrieve_intent_on_repeat_never_exposes_client_secret(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeating POST /v1/topups must not return client_secret if retrieve_intent mismatches."""
    key = str(uuid.uuid4())
    created = await customer.create_topup(2_500, key)
    assert created.status_code == 201 and created.json()["client_secret"]

    real_retrieve = stack.services.topups.gateway.retrieve_intent

    async def mismatched_retrieve(intent_id: str) -> IntentSnapshot:
        return replace(await real_retrieve(intent_id), amount=9_999)

    monkeypatch.setattr(stack.services.topups.gateway, "retrieve_intent", mismatched_retrieve)
    again = await customer.create_topup(2_500, key)
    assert again.status_code == 200
    assert again.json()["status"] == "pending"
    assert again.json()["client_secret"] is None
