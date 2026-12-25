"""SIGKILL in the middle of a reconcile, at every place where a restart could lose money or add it twice.

The worker is a real process with its own connections. It freezes at the place (tests/support/worker_process.py),
the test looks at the balance, kills it and starts a normal worker. Afterwards the money is there exactly once.
The invariants of the whole database are checked after every test, as everywhere (tests/conftest.py)."""

import uuid

import pytest

from tests.conftest import Stack
from tests.support.customer import Customer, intent_id_of
from tests.support.events import intents_for_topup, topup_row
from tests.support.worker import Stand, eventually

SHORT_LEASE = {"WORKER_LEASE_S": "1"}  # of the worker that dies: the next one waits this long


async def history(customer: Customer) -> list[tuple[str, int]]:
    return [(e["kind"], e["delta_cents"]) for e in reversed(await customer.entries())]


@pytest.mark.parametrize(("place", "at_the_kill"), [
    ("sweep_taken", 0),
    ("sweep_committed", 0),
    ("task_taken", 0),
    ("stripe_answered", 0),
    ("wallet_locked", 0),
    ("credit_written", 0),  # the entry is in the open transaction, nobody else can see it
    ("credit_committed", 5_000),
    ("before_done", 5_000),
])
async def test_killed_while_it_credits_a_lost_payment(
    stand: Stand, customer: Customer, place: str, at_the_kill: int
) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    async with stand.worker(freeze=place, ids=[topup_id, intent_id, customer.wallet_id], **SHORT_LEASE) as worker:
        await worker.paused()
        assert await customer.balance() == at_the_kill
        await worker.kill()
    # The task is still there. Without this check the next sweep would hide a queue that loses tasks.
    task = await stand.task(topup_id)
    assert (task and task["attempts"]) == {"sweep_taken": None, "sweep_committed": 0}.get(place, 1)

    async with stand.worker() as worker:
        await stand.settled(topup_id, by=worker)
    assert (await customer.topup(topup_id))["status"] == "succeeded"
    assert await history(customer) == [("topup", 5_000)]
    assert await customer.balance() == 5_000


@pytest.mark.parametrize(("place", "at_the_kill"), [
    ("credit_committed", 5_000),  # the wallet has money that Stripe has already given back
    ("refund_written", 5_000),
    ("refund_committed", 3_000),
])
async def test_killed_between_a_credit_and_its_refund(
    stand: Stand, customer: Customer, place: str, at_the_kill: int
) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    stand.stack.stripe.refund(intent_id, 2_000)
    async with stand.worker(freeze=place, ids=[topup_id, intent_id], **SHORT_LEASE) as worker:
        await worker.paused()
        assert await customer.balance() == at_the_kill
        await worker.kill()

    async with stand.worker() as worker:
        await stand.settled(topup_id, by=worker)
    assert await history(customer) == [("topup", 5_000), ("reversal", -2_000)]
    assert await customer.balance() == 3_000


@pytest.mark.parametrize("place", ["refunds_listed", "refund_written"])
async def test_killed_while_it_takes_a_lost_refund(stand: Stand, customer: Customer, place: str) -> None:
    topup_id = (await customer.fund(10_000))["id"]
    stand.stack.stripe.webhook_mode = "suppress"
    intent_id = (await topup_row(stand.stack.engine, topup_id))["stripe_payment_intent_id"]
    stand.stack.stripe.refund(intent_id, 4_000)
    options = ("--every", "1s", "--apply-reversals")
    async with stand.worker(*options, freeze=place, ids=[topup_id], **SHORT_LEASE) as worker:
        await worker.paused()
        assert await customer.balance() == 10_000
        await worker.kill()

    async with stand.worker(*options) as worker:
        async def taken() -> bool:
            return await customer.balance() == 6_000

        await eventually(taken, "the refund is taken", lambda: worker.log)
        await stand.settled(topup_id, by=worker)
    assert await history(customer) == [("topup", 10_000), ("reversal", -4_000)]


async def test_killed_after_stripe_made_the_payment_intent(stand: Stand, customer: Customer) -> None:
    """The next worker asks with the same Stripe key, so the customer can pay only once."""
    stack: Stack = stand.stack
    stack.stripe.webhook_mode, stack.stripe.fail_next_create = "suppress", "unavailable"
    key = str(uuid.uuid4())
    assert (await customer.create_topup(3_000, key)).status_code == 503
    topup_id = (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"][0]["id"]
    await stand.age(topup_id)
    async with stand.worker(freeze="intent_created", ids=[topup_id], **SHORT_LEASE) as worker:
        await worker.paused()
        [intent] = intents_for_topup(stack.stripe, topup_id)
        assert (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] is None
        await worker.kill()

    async with stand.worker() as worker:
        async def bound() -> bool:
            return (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"] is not None

        await eventually(bound, "the PaymentIntent is saved", lambda: worker.log)
        again = (await customer.create_topup(3_000, key)).json()
        assert intent_id_of(again["client_secret"]) == intent["id"]
        await customer.confirm(again)
        await stand.settled(topup_id, by=worker)
    assert len(intents_for_topup(stack.stripe, topup_id)) == 1
    assert await history(customer) == [("topup", 3_000)]


async def test_a_task_that_kills_its_worker_every_time_is_given_up(stand: Stand, customer: Customer) -> None:
    """No worker can report such a failure, so the attempts are counted when the task is taken."""
    topup_id, _ = await stand.lost_payment(customer, 5_000)
    limits = {"WORKER_MAX_ATTEMPTS": "2"}
    for _ in range(2):
        async with stand.worker(freeze="task_taken", ids=[topup_id], **SHORT_LEASE, **limits) as worker:
            await worker.paused()
            await worker.kill()

    async with stand.worker(**limits) as worker:
        await worker.says(f"gave up {topup_id} after 2 attempts")
    task = await stand.task(topup_id)
    assert task is not None and task["gave_up_at"] is not None
    assert task["last_error"] == "the worker stopped in the middle of the last attempt"
    assert await customer.balance() == 0
