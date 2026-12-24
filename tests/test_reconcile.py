"""reconcile: closing lost webhooks and lost create responses without a background worker."""

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.cli import duration
from app.db import Database
from app.payments.gateway import IntentSnapshot, ProviderUnavailable
from app.services.topups import TopupService
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.events import event_rows, find_event, intents_for_topup, post_event, topup_row
from tests.support.sync import held_wallet


async def reconcile(stack: Stack, topup_id: str) -> dict:
    r = await stack.http.post(f"/internal/topups/{topup_id}/reconcile", headers=stack.service)
    assert r.status_code == 200, r.text
    return r.json()


async def test_lost_success_webhook_is_closed_by_reconcile(stack: Stack, customer: Customer) -> None:
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(6_000)).json()
    intent_id = await customer.confirm(created, "succeed")
    assert (await customer.topup(created["id"]))["status"] == "pending"

    assert (await reconcile(stack, created["id"]))["status"] == "succeeded"
    assert await customer.balance() == 6_000

    # The webhook shows up late: acknowledged, no second credit.
    late = find_event(stack.stripe, intent_id, "payment_intent.succeeded")
    assert (await post_event(stack.http, late)).status_code == 204
    assert [r[2] for r in await event_rows(stack.engine, intent_id) if r[0] == late["id"]] == ["ignored"]
    assert await customer.balance() == 6_000
    assert (await reconcile(stack, created["id"]))["status"] == "succeeded"  # terminal: unchanged


async def test_reconcile_after_processing_with_lost_webhooks(stack: Stack, customer: Customer) -> None:
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(2_500)).json()
    intent_id = await customer.confirm(created, "processing")
    assert (await reconcile(stack, created["id"]))["status"] == "pending"
    stack.stripe.finish_processing(intent_id, "succeed")
    assert (await reconcile(stack, created["id"]))["status"] == "succeeded"
    assert await customer.balance() == 2_500


async def test_lost_create_response_and_no_webhook_reconcile_recreates_with_same_key(stack: Stack, customer: Customer) -> None:
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    assert (await customer.create_topup(3_000)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] is None

    assert (await reconcile(stack, topup_id))["status"] == "pending"
    (intent,) = intents_for_topup(stack.stripe, topup_id)  # same Stripe key: still one intent
    assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] == intent["id"]


async def test_unbound_topup_past_the_key_window_fails_without_recreating(stack: Stack, customer: Customer) -> None:
    stack.stripe.webhook_mode = "suppress"
    stack.stripe.fail_next_create = "lose_response"
    key = str(uuid.uuid4())
    assert (await customer.create_topup(3_000, key)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    async with stack.engine.begin() as conn:
        await conn.execute(text("UPDATE topups SET created_at = now() - interval '25 hours' WHERE id = :id"), {"id": topup_id})

    result = await reconcile(stack, topup_id)
    assert (result["status"], result["failure_code"]) == ("failed", "provider_unbound")
    assert len(intents_for_topup(stack.stripe, topup_id)) == 1  # the lost one only, no blind re-create
    repeat = await customer.create_topup(3_000, key)
    assert (repeat.status_code, repeat.json()["status"], repeat.json()["client_secret"]) == (200, "failed", None)


async def test_reconcile_pending_batch_like_the_cli(stack: Stack, make_customer: MakeCustomer) -> None:
    customer = await make_customer()
    stack.stripe.webhook_mode = "suppress"
    paid = (await customer.create_topup(1_000)).json()
    await customer.confirm(paid, "succeed")
    declined = (await customer.create_topup(1_100)).json()
    await customer.confirm(declined, "decline")
    untouched = (await customer.create_topup(1_200)).json()
    fresh = (await customer.create_topup(1_300)).json()
    async with stack.engine.begin() as conn:
        await conn.execute(
            text("UPDATE topups SET created_at = now() - interval '20 minutes' WHERE id = ANY(:ids)"),
            {"ids": [uuid.UUID(t["id"]) for t in (paid, declined, untouched)]},
        )

    results = dict(await stack.services.topups.reconcile_pending(duration("15m")))
    mine = {str(k): v for k, v in results.items() if str(k) in {paid["id"], declined["id"], untouched["id"], fresh["id"]}}
    assert mine == {paid["id"]: "succeeded", declined["id"]: "pending", untouched["id"]: "pending"}
    assert (await customer.topup(declined["id"]))["failure_code"] == "generic_decline"
    assert await customer.balance() == 1_000


async def age(stack: Stack, topup_ids: list[str], interval: str) -> None:
    async with stack.engine.begin() as conn:
        await conn.execute(
            text("UPDATE topups SET created_at = now() - CAST(:age AS text)::interval WHERE id = ANY(:ids)"),
            {"age": interval, "ids": [uuid.UUID(t) for t in topup_ids]},
        )


async def test_abandoned_topups_do_not_hide_a_lost_webhook(stack: Stack, customer: Customer) -> None:
    """A top-up whose customer left stays `pending` forever. A sweep that reads only the oldest page
    would check the same abandoned rows on every run and never reach a newer, paid one."""
    stack.stripe.webhook_mode = "suppress"
    abandoned = [(await customer.create_topup(1_000 + i)).json()["id"] for i in range(3)]
    paid = (await customer.create_topup(5_000)).json()
    await customer.confirm(paid, "succeed")
    await age(stack, abandoned, "3 hours")  # one created_at for all: pages must split ties by id
    await age(stack, [paid["id"]], "2 hours")

    results = await stack.services.topups.reconcile_pending(duration("1h"), batch=2)
    assert dict(results).get(uuid.UUID(paid["id"])) == "succeeded"
    assert await customer.balance() == 5_000
    assert len(results) == len(dict(results))  # nobody is checked twice
    assert {str(k) for k in dict(results)} >= set(abandoned)


async def test_reconcile_sweep_stops_while_stripe_is_down(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each call may wait for a timeout: after a whole page without an answer the run gives up."""
    stack.stripe.webhook_mode = "suppress"
    await age(stack, [(await customer.create_topup(1_000)).json()["id"] for _ in range(3)], "400 days")

    async def down(intent_id: str) -> IntentSnapshot:
        raise ProviderUnavailable("injected outage")

    monkeypatch.setattr(stack.services.topups.gateway, "retrieve_intent", down)
    results = await stack.services.topups.reconcile_pending(duration("300d"), batch=2)
    assert [status for _, status in results] == ["provider_unavailable"] * 2


@asynccontextmanager
async def impatient(stack: Stack) -> AsyncIterator[TopupService]:
    """The service of the CLI with its own connections and a short wait for a lock."""
    db = Database(stack.settings.model_copy(update={"db_lock_timeout_ms": 300}))
    try:
        yield TopupService(db, stack.services.gateway, stack.settings)
    finally:
        await db.dispose()


async def test_a_busy_wallet_does_not_stop_the_sweep(stack: Stack, make_customer: MakeCustomer) -> None:
    """The sweep starts with the oldest top-up. If the wallet of that one is always busy, a sweep that stops
    there would never credit the money of anybody else."""
    busy, other = await make_customer(), await make_customer()
    stack.stripe.webhook_mode = "suppress"
    first, second = (await busy.create_topup(3_000)).json(), (await other.create_topup(5_000)).json()
    await busy.confirm(first, "succeed")
    await other.confirm(second, "succeed")
    await age(stack, [first["id"]], "3 hours")
    await age(stack, [second["id"]], "2 hours")

    async with impatient(stack) as topups:
        async with held_wallet(stack.engine, busy.wallet_id):
            results = dict(await topups.reconcile_pending(duration("1h")))
        assert (results[uuid.UUID(first["id"])], results[uuid.UUID(second["id"])]) == ("database_busy", "succeeded")
        assert (await busy.balance(), await other.balance()) == (0, 5_000)
        assert dict(await topups.reconcile_pending(duration("1h")))[uuid.UUID(first["id"])] == "succeeded"
    assert await busy.balance() == 3_000


async def test_a_busy_wallet_does_not_stop_the_refunds_of_others(stack: Stack, make_customer: MakeCustomer) -> None:
    busy, other = await make_customer(), await make_customer()
    refunds = {}
    for customer in (other, busy):  # Stripe lists the newest first, so the busy one is in front
        topup = await topup_row(stack.engine, (await customer.fund(10_000))["id"])
        stack.stripe.webhook_mode = "suppress"
        refunds[customer.owner_id] = stack.stripe.refund(topup["stripe_payment_intent_id"], 4_000)["id"]
        stack.stripe.webhook_mode = "deliver"

    async with impatient(stack) as topups:
        async with held_wallet(stack.engine, busy.wallet_id):
            preview = {p.reversal.id: p.outcome for p in await topups.preview_reversals(duration("1h"))}
            applied = dict(await topups.reconcile_reversals(duration("1h")))
        for outcomes in (preview, applied):
            assert (outcomes[refunds[busy.owner_id]], outcomes[refunds[other.owner_id]]) == ("database_busy", "applied")
        assert (await busy.balance(), await other.balance()) == (10_000, 6_000)
        assert dict(await topups.reconcile_reversals(duration("1h")))[refunds[busy.owner_id]] == "applied"
    assert await busy.balance() == 6_000


async def test_reconcile_unknown_topup_is_404(stack: Stack) -> None:
    r = await stack.http.post(f"/internal/topups/{uuid.uuid4()}/reconcile", headers=stack.service)
    assert (r.status_code, r.json()["error"]["code"]) == (404, "topup_not_found")


@pytest.mark.parametrize(("raw", "expected"), [("15m", timedelta(minutes=15)), ("2h", timedelta(hours=2)), ("0s", timedelta())])
def test_cli_duration_parser(raw: str, expected: timedelta) -> None:
    assert duration(raw) == expected
