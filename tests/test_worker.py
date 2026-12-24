"""The worker: two at once, frozen, without a database or Stripe, with a task that always fails, and its end."""

import asyncio
import signal
import socket
import sys
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import text

import app.cli as cli
from app.config import Settings
from app.models import WorkerTask
from app.services.tasks import TaskQueue
from app.services.topups import TopupService
from app.worker import Schedule, Worker
from stripe_mock.core import MockError
from tests.conftest import MakeCustomer
from tests.support.customer import Customer
from tests.support.events import find_event, post_event, topup_row
from tests.support.worker import DatabaseProxy, Stand, eventually

needs_signals = pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot send SIGTERM to a process")


def asked(stand: Stand, intent_id: str) -> int:
    return stand.stripe.requests.count(f"GET /v1/payment_intents/{intent_id}")


async def stopped(*workers) -> None:  # type: ignore[no-untyped-def]
    if sys.platform != "win32":
        for worker in workers:
            worker.terminate()
        assert [await worker.ended() for worker in workers] == [0] * len(workers)


# --- two workers ----------------------------------------------------------------------------


async def test_two_workers_never_take_the_same_topup(stand: Stand, make_customer: MakeCustomer) -> None:
    """The first worker stands still with a task in its hands. The second one does all the others and leaves this
    one alone. Stripe is asked exactly once for every top-up."""
    customers = [await make_customer() for _ in range(4)]
    paid = dict([await stand.lost_payment(customer, 1_000 + i) for i in range(3) for customer in customers])
    held = min(paid)  # tasks of one sweep are taken in this order
    once = ("--every", "1h")
    async with stand.worker(*once, freeze="task_taken", ids=[held]) as first:
        await first.paused()
        async with stand.worker(*once) as second:
            await stand.settled(*(set(paid) - {held}), by=second)
            assert (await topup_row(stand.stack.engine, held))["status"] == "pending"
            first.resume()
            await stand.settled(held, by=first)
            await stopped(first, second)
    assert {topup: asked(stand, intent) for topup, intent in paid.items()} == dict.fromkeys(paid, 1)
    assert [await customer.balance() for customer in customers] == [3_003] * 4


async def test_two_workers_without_a_chosen_order(stand: Stand, make_customer: MakeCustomer) -> None:
    customers = [await make_customer() for _ in range(5)]
    paid = dict([await stand.lost_payment(customer, 1_000) for _ in range(4) for customer in customers])
    async with stand.worker("--every", "1h") as first, stand.worker("--every", "1h") as second:
        await stand.settled(*paid, by=first)
        await stopped(first, second)
    assert {topup: asked(stand, intent) for topup, intent in paid.items()} == dict.fromkeys(paid, 1)
    assert [await customer.balance() for customer in customers] == [4_000] * 5


@pytest.mark.parametrize("place", ["stripe_answered", "credit_written"])
async def test_a_frozen_worker_comes_back_after_its_lease(stand: Stand, customer: Customer, place: str) -> None:
    """Now two workers do have the same top-up. The queue cannot prevent this, the wallet lock has to."""
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    async with stand.worker(freeze=place, ids=[topup_id, intent_id], WORKER_LEASE_S="1") as frozen:
        await frozen.paused()
        async with stand.worker() as other:
            async def taken_by_the_other() -> bool:
                task = await stand.task(topup_id)
                return task is None or task["attempts"] > 1

            await eventually(taken_by_the_other, "the second worker has the task", lambda: other.log)
            frozen.resume()
            await stand.settled(topup_id, by=other)
            await frozen.says(f"the lease of {topup_id} ended before the attempt did")
            await stopped(frozen, other)
    assert [(e["kind"], e["delta_cents"]) for e in await customer.entries()] == [("topup", 5_000)]


async def test_cron_and_a_worker_at_the_same_time(stand: Stand, customer: Customer) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    async with stand.worker(freeze="stripe_answered", ids=[intent_id]) as worker:
        await worker.paused()
        results = await stand.stack.services.topups.reconcile_pending(timedelta(hours=1))
        assert [(str(t), status) for t, status in results] == [(topup_id, "succeeded")]
        worker.resume()
        await stand.settled(topup_id, by=worker)
    assert [(e["kind"], e["delta_cents"]) for e in await customer.entries()] == [("topup", 5_000)]


# --- something is away ------------------------------------------------------------------------


async def test_the_database_goes_away_in_the_middle(stand: Stand, customer: Customer) -> None:
    """The queue is in the same database as the money. If it is away, nothing can be credited and nothing is lost."""
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    proxy = DatabaseProxy(stand.stack.settings.database_url)
    await proxy.up()
    try:
        url = {"DATABASE_URL": proxy.url, "WORKER_LEASE_S": "2"}
        async with stand.worker(freeze="stripe_answered", ids=[intent_id], **url) as worker:
            await worker.paused()
            proxy.down()
            worker.resume()
            await worker.says("no answer from the queue", times=2)
            assert await customer.balance() == 0
            await proxy.up()
            await stand.settled(topup_id, by=worker)  # the same process, without a restart
            await stopped(worker)
    finally:
        proxy.down()
    assert [(e["kind"], e["delta_cents"]) for e in await customer.entries()] == [("topup", 5_000)]


async def test_the_database_is_away_at_the_start(stand: Stand, customer: Customer) -> None:
    topup_id, _ = await stand.lost_payment(customer, 5_000)
    proxy = DatabaseProxy(stand.stack.settings.database_url)
    await proxy.up()
    proxy.down()
    try:
        async with stand.worker(DATABASE_URL=proxy.url) as worker:
            await worker.says("no answer from the queue", times=2)
            await proxy.up()
            await stand.settled(topup_id, by=worker)
    finally:
        proxy.down()
    assert await customer.balance() == 5_000


async def test_stripe_is_away(stand: Stand, customer: Customer, monkeypatch: pytest.MonkeyPatch) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    stripe = stand.stack.stripe
    answers, attempts = stripe.retrieve_intent, []

    def flaky(wanted: str) -> dict:
        attempts.append(wanted)
        if len(attempts) <= 3:
            raise MockError(503, "api_error", "service_unavailable", "injected outage")
        return answers(wanted)

    monkeypatch.setattr(stripe, "retrieve_intent", flaky)
    async with stand.worker("--every", "1h") as worker:
        await stand.settled(topup_id, by=worker)
    assert attempts == [intent_id] * 4  # one sweep: the task itself came back
    assert "ProviderUnavailableError" in worker.log and "injected outage" in worker.log
    assert await customer.balance() == 5_000


# --- a task that always fails -------------------------------------------------------------------


async def test_a_poisoned_task_is_given_up_and_stops_nobody(
    stand: Stand, make_customer: MakeCustomer, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    unlucky, other = await make_customer(), await make_customer()
    poison, intent_id = await stand.lost_payment(unlucky, 3_000, hours=3)
    healthy, _ = await stand.lost_payment(other, 5_000)
    intent = stand.stack.stripe.intents[intent_id]
    intent["amount"] = "not a number"  # an answer that the code cannot read
    monkeypatch.setattr(cli, "get_settings", lambda: stand.stack.settings)

    async def command(*args: str) -> tuple[int, list[str]]:
        code = await asyncio.to_thread(cli.main, ["tasks", *args])
        return code, capsys.readouterr().out.splitlines()

    async with stand.worker(WORKER_MAX_ATTEMPTS="3") as worker:
        await worker.says(f"gave up {poison} after 3 attempts: ValueError")
        await stand.settled(healthy, by=worker)
        assert (await other.balance(), await unlucky.balance()) == (5_000, 0)

        code, [line] = await command()
        assert code == 1
        assert line.startswith(f"{poison} topup_pending attempts=3 gave_up=") and "ValueError" in line
        sweeps = worker.count("sweep of pending top-ups")
        await worker.says("sweep of pending top-ups", times=sweeps + 2)
        assert asked(stand, intent_id) == 3  # later sweeps do not start it again

        intent["amount"] = 3_000
        assert (await command("--retry", poison))[0] == 0
        await stand.settled(poison, by=worker)
        assert await command() == (0, [])
    assert [(e["kind"], e["delta_cents"]) for e in await unlucky.entries()] == [("topup", 3_000)]


async def test_a_task_that_was_given_up_leaves_the_list_when_its_webhook_comes(stand: Stand, customer: Customer) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    queue = TaskQueue(stand.stack.db, stand.stack.settings.model_copy(update={"worker_max_attempts": 1}))
    assert await queue.add_pending(timedelta(hours=1)) == 1
    task = await queue.claim()
    assert task is not None and await queue.failed(task, "injected")
    assert [t.key for t in await queue.failing()] == [topup_id]
    assert await queue.claim() is None
    await queue.add_pending(timedelta(hours=1))
    assert [t.key for t in await queue.failing()] == [topup_id]  # still pending: it stays for a person

    late = find_event(stand.stack.stripe, intent_id, "payment_intent.succeeded")
    assert (await post_event(stand.stack.http, late)).status_code == 204
    await queue.add_pending(timedelta(hours=1))
    assert await queue.failing() == []


def test_pauses_grow_and_the_defaults_outlast_a_day(settings: Settings) -> None:
    """A top-up without a PaymentIntent closes itself after 24 hours, but only if somebody still looks at it."""
    queue = TaskQueue(None, settings)  # type: ignore[arg-type]
    pauses = [queue.pause_after(attempt).total_seconds() for attempt in range(1, settings.worker_max_attempts)]
    for number, expected in enumerate([60, 120, 240, 480, 960, 1920, 3600, 3600]):
        assert expected <= pauses[number] <= expected * 1.1
    assert sum(pauses) >= settings.stripe_idempotency_window.total_seconds()
    assert queue.pause_after(100_000).total_seconds() <= 3600 * 1.1


# --- refunds and disputes -----------------------------------------------------------------------


async def test_lost_refunds_are_only_reported_until_the_worker_may_apply_them(stand: Stand, customer: Customer) -> None:
    topup_id = (await customer.fund(10_000))["id"]
    stand.stack.stripe.webhook_mode = "suppress"
    refund = stand.stack.stripe.refund((await topup_row(stand.stack.engine, topup_id))["stripe_payment_intent_id"], 4_000)
    async with stand.worker() as worker:
        await worker.says(f"{refund['id']} would_apply refund=4000 topup={topup_id}")
        await worker.says("--apply-reversals applies them", times=2)
        assert await stand.task(topup_id) is None
    assert await customer.balance() == 10_000

    async with stand.worker("--every", "1s", "--apply-reversals") as worker:
        await worker.says(f"reconciled topup_id={topup_id} status=succeeded")
        await stand.settled(topup_id, by=worker)
    assert await customer.balance() == 6_000


async def test_a_wallet_that_fails_does_not_hide_the_refunds_of_others(
    stand: Stand, make_customer: MakeCustomer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The broken one gets a task too. It fails there, alone, and ends in the list that a person reads."""
    broken, other = await make_customer(), await make_customer()
    ids = {}
    for customer in (other, broken):
        ids[customer.owner_id] = (await customer.fund(10_000))["id"]
        row = await topup_row(stand.stack.engine, ids[customer.owner_id])
        stand.stack.stripe.webhook_mode = "suppress"
        stand.stack.stripe.refund(row["stripe_payment_intent_id"], 4_000)
        stand.stack.stripe.webhook_mode = "deliver"
    preview = TopupService._preview_wallet

    async def fails_for_one(self, wallet_id, found):  # type: ignore[no-untyped-def]
        if wallet_id == broken.wallet_id:
            raise ValueError("injected")
        return await preview(self, wallet_id, found)

    monkeypatch.setattr(TopupService, "_preview_wallet", fails_for_one)
    stack = stand.stack
    queue = TaskQueue(stack.db, stack.settings)
    await Worker(stack.services.topups, queue, stack.settings, Schedule(apply_reversals=True))._sweep_reversals()
    for topup_id in ids.values():
        task = await stand.task(topup_id)
        assert task is not None and task["kind"] == "topup_reversal"


# --- the queue ------------------------------------------------------------------------------------


async def test_a_new_worker_does_not_repeat_a_planned_sweep_and_may_move_it_forward(stand: Stand) -> None:
    """A worker that restarts all the time must not send a sweep to Stripe every time."""
    db, settings = stand.stack.db, stand.stack.settings
    hourly = TaskQueue(db, settings, timedelta(hours=1))
    await hourly.add_sweeps()
    first, second = await hourly.claim(), await hourly.claim()
    assert first is not None and second is not None and {first.key, second.key} == {"sweep_pending", "sweep_reversals"}
    assert await hourly.done(first) and await hourly.failed(second, "injected")
    await hourly.add_sweeps()
    assert await hourly.claim() is None

    async def minutes_until(key: str) -> float:
        async with stand.stack.engine.connect() as conn:
            stmt = text("SELECT extract(epoch FROM run_at - now()) / 60 FROM worker_tasks WHERE key = :k")
            return float(await conn.scalar(stmt, {"k": key}))

    assert 59 < await minutes_until(first.key) <= 60
    await TaskQueue(db, settings, timedelta(minutes=5)).add_sweeps()
    assert 4 < await minutes_until(first.key) <= 5


async def test_an_old_lease_cannot_finish_the_task_of_another_worker(stand: Stand, customer: Customer) -> None:
    topup_id, _ = await stand.lost_payment(customer, 5_000)
    impatient = TaskQueue(stand.stack.db, stand.stack.settings.model_copy(update={"worker_lease_s": 0.01}))
    patient = TaskQueue(stand.stack.db, stand.stack.settings)
    await patient.add_pending(timedelta(hours=1))
    old = await impatient.claim()
    await asyncio.sleep(0.05)
    new = await patient.claim()
    assert old is not None and new is not None and old.key == new.key == topup_id
    assert [await patient.done(old), await patient.failed(old, "late"), await patient.hand_back(old)] == [False] * 3
    row = await stand.task(topup_id)
    assert row is not None and (row["lease"], row["attempts"], row["last_error"]) == (new.lease, 2, None)
    assert await patient.done(new)
    assert await stand.task(topup_id) is None


async def test_a_locked_wallet_does_not_stop_the_sweep(stand: Stand, customer: Customer) -> None:
    """The reason why `worker_tasks.topup_id` has no foreign key: its check would wait for this lock."""
    topup_id, _ = await stand.lost_payment(customer, 5_000)
    async with stand.stack.engine.connect() as busy:
        await busy.execute(text("SELECT 1 FROM wallets WHERE id = :w FOR UPDATE"), {"w": customer.wallet_id})
        await busy.execute(text("SELECT 1 FROM topups WHERE id = :t FOR UPDATE"), {"t": topup_id})
        async with asyncio.timeout(3):
            assert await TaskQueue(stand.stack.db, stand.stack.settings).add_pending(timedelta(hours=1)) == 1
    assert WorkerTask.__table__.foreign_keys == set()


# --- the end of a process ---------------------------------------------------------------------------


@needs_signals
async def test_sigterm_ends_an_idle_worker_at_once(stand: Stand) -> None:
    async with stand.worker("--every", "1h", WORKER_POLL_S="60") as worker:
        await worker.says("sweep of pending top-ups")
        worker.terminate()
        async with asyncio.timeout(5):
            assert await worker.ended() == 0
    assert worker.lines[-1].endswith("stopped")


@needs_signals
async def test_sigterm_lets_the_present_task_finish(stand: Stand, make_customer: MakeCustomer) -> None:
    one, two = await make_customer(), await make_customer()
    paid = dict([await stand.lost_payment(one, 5_000), await stand.lost_payment(two, 5_000)])
    present, waiting = sorted(paid)
    stand.stripe.hold = f"GET /v1/payment_intents/{paid[present]}"
    async with stand.worker() as worker:
        await stand.stripe.held.wait()
        worker.terminate()
        await worker.says("stopping")
        stand.stripe.release.set()
        assert await worker.ended() == 0
    engine = stand.stack.engine
    assert [(await topup_row(engine, t))["status"] for t in (present, waiting)] == ["succeeded", "pending"]
    assert await stand.task(present) is None
    assert (await stand.task(waiting) or {})["attempts"] == 0


@needs_signals
async def test_sigterm_does_not_wait_forever_and_hands_the_task_back(stand: Stand, customer: Customer) -> None:
    topup_id, intent_id = await stand.lost_payment(customer, 5_000)
    stand.stripe.hold = f"GET /v1/payment_intents/{intent_id}"
    async with stand.worker(WORKER_STOP_TIMEOUT_S="0.5") as worker:
        await stand.stripe.held.wait()
        worker.terminate()
        assert await worker.ended() == 0
    task = await stand.task(topup_id)
    assert task is not None and (task["attempts"], task["lease"], task["last_error"]) == (0, None, None)
    stand.stripe.hold = None
    stand.stripe.release.set()
    async with stand.worker() as worker:
        await stand.settled(topup_id, by=worker)
    assert await customer.balance() == 5_000


@needs_signals
async def test_sigterm_lets_the_api_answer_the_present_request(stand: Stand, customer: Customer) -> None:
    """The web process: uvicorn with the command of the Dockerfile."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    stand.stripe.hold = "POST /v1/payment_intents"
    async with stand.api(port) as api, httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=20) as http:
        await api.says("Application startup complete")
        headers = {**customer.auth, "Idempotency-Key": "k"}
        request = asyncio.create_task(http.post("/v1/topups", json={"amount_cents": 5_000}, headers=headers))
        await stand.stripe.held.wait()
        api.terminate()
        await api.says("Shutting down")
        with pytest.raises(httpx.ConnectError):
            async with httpx.AsyncClient() as late:
                await late.get(f"http://127.0.0.1:{port}/healthz")
        stand.stripe.release.set()
        response = await request
        assert (response.status_code, bool(response.json()["client_secret"])) == (201, True)
        assert await api.ended() in (0, -signal.SIGTERM)  # uvicorn cleans up and then repeats the signal
        await api.says("Application shutdown complete")
