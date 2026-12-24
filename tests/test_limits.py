"""Limits that protect the service from a burst: the connection pool and the size of a webhook."""

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import httpx
import pytest

from app.main import create_app
from app.services.locking import set_after_wallet_lock_hook
from stripe_mock.core import sign
from stripe_mock.gateway import MockGateway
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.events import WEBHOOK_SECRET, find_event, make_event, post_event
from tests.support.sync import Gate, wait_blocked_by

LIMIT = 1024 * 1024  # the limit in app/api/webhooks.py, written again so that a change of it is seen here


@asynccontextmanager
async def small_app(stack: Stack, **limits: Any) -> AsyncIterator[httpx.AsyncClient]:
    """A second application on the same database, with its own small connection pool."""
    app = create_app(stack.settings.model_copy(update={"db_max_overflow": 0, **limits}), MockGateway(stack.stripe))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://wallet.test", timeout=30) as http:
            yield http


def assert_busy(response: httpx.Response) -> None:
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "database_busy"
    assert response.headers["Retry-After"] == "1"


# --- 1. connection pool -----------------------------------------------------------------------


async def test_no_free_connection_is_503_with_retry_after(stack: Stack, make_customer: MakeCustomer) -> None:
    """One payment holds the only connection. A read, a write and a webhook of another customer wait for
    it in vain; each of them takes its connection in another way."""
    first, second = await make_customer(), await make_customer()
    await first.fund(10_000)
    order = await first.create_order()
    stack.stripe.webhook_mode = "suppress"
    topup = (await second.create_topup(3_000)).json()
    paid = find_event(stack.stripe, await second.confirm(topup, "succeed"), "payment_intent.succeeded")

    async with small_app(stack, db_pool_size=1, db_pool_timeout_s=0.2) as http:
        first, second = replace(first, http=http), replace(second, http=http)
        gate = Gate("pay", first.wallet_id)
        set_after_wallet_lock_hook(gate)
        payment = asyncio.create_task(first.pay(order["id"]))
        await gate.wait_locked()
        try:
            refused = [
                await http.get("/v1/wallet", headers=second.auth),
                await http.post("/v1/orders", json={"sku": "ebook-basic"}, headers=second._headers(None)),
                await post_event(http, paid),
            ]
        finally:
            gate.release.set()
        assert (await payment).status_code == 200
        for response in refused:
            assert_busy(response)

        # The connection is back, and nothing of the refused requests is left.
        assert await second.balance() == 0
        assert (await post_event(http, paid)).status_code == 204
        assert await second.balance() == 3_000


async def test_lock_timeout_gives_the_connections_of_a_hot_wallet_back(stack: Stack, make_customer: MakeCustomer) -> None:
    """Two requests for one wallet hold both connections, so another customer is refused. The lock timeout
    ends the one that waits, and its connection serves the other customer while the wallet is still held."""
    hot, other = await make_customer(), await make_customer()
    await hot.fund(20_000)
    orders = [await hot.create_order(), await hot.create_order()]

    async with small_app(stack, db_pool_size=2, db_pool_timeout_s=0.2, db_lock_timeout_ms=3_000) as http:
        hot, other = replace(hot, http=http), replace(other, http=http)
        gate = Gate("pay", hot.wallet_id)
        set_after_wallet_lock_hook(gate)
        holder = asyncio.create_task(hot.pay(orders[0]["id"]))
        blocker = await gate.wait_locked()
        waiter = asyncio.create_task(hot.pay(orders[1]["id"]))
        try:
            await wait_blocked_by(stack.engine, blocker)
            assert_busy(await http.get("/v1/wallet", headers=other.auth))
            assert_busy(await waiter)
            assert await other.balance() == 0  # 200 although the hot wallet is still locked
            assert not holder.done()
        finally:
            gate.release.set()
        assert (await holder).status_code == 200
        assert await hot.balance() == 12_000


async def test_a_stuck_transaction_does_not_hold_the_wallet_forever(stack: Stack, customer: Customer) -> None:
    """The process freezes or its network is lost between the lock and the commit. PostgreSQL still sees an
    open connection, so only its own timeout can end the transaction and free the wallet."""
    await customer.fund(20_000)
    first, second = await customer.create_order(), await customer.create_order()
    key = str(uuid.uuid4())

    async with small_app(stack, db_pool_size=2, db_idle_in_transaction_timeout_ms=500, db_lock_timeout_ms=5_000) as http:
        device = replace(customer, http=http)
        gate = Gate("pay", customer.wallet_id)
        set_after_wallet_lock_hook(gate)
        stuck = asyncio.create_task(device.pay(first["id"], key))
        await gate.wait_locked()
        try:
            paid = await device.pay(second["id"])
            assert (paid.status_code, paid.json().get("result_code")) == (200, "paid")
            assert not stuck.done()
        finally:
            gate.release.set()
            answer = await stuck
        assert answer.status_code >= 500  # it woke up without its transaction and has written nothing
        assert (await customer.order(first["id"]))["order"]["status"] == "created"
        assert await customer.balance() == 12_000
        assert (await device.pay(first["id"], key)).json()["result_code"] == "paid"
        assert await customer.balance() == 4_000


# --- 2. size of a webhook ---------------------------------------------------------------------


def padded_event(size: int) -> bytes:
    """A signed event type that the service ignores, as JSON of exactly `size` bytes."""
    event = make_event("customer.created", {"id": "cus_test", "object": "customer", "description": ""})
    event["data"]["object"]["description"] = "x" * (size - len(json.dumps(event).encode()))
    payload = json.dumps(event).encode()
    assert len(payload) == size
    return payload


async def test_webhook_of_the_largest_size_is_accepted_and_one_byte_more_is_413(stack: Stack) -> None:
    answers = []
    for size in (LIMIT, LIMIT + 1):
        payload = padded_event(size)
        answers.append(await stack.http.post(
            "/webhooks/stripe", content=payload, headers={"Stripe-Signature": sign(payload, WEBHOOK_SECRET, int(time.time()))}
        ))
    assert [int(a.request.headers["Content-Length"]) for a in answers] == [LIMIT, LIMIT + 1]
    assert [a.status_code for a in answers] == [204, 413]
    assert answers[1].json()["error"]["code"] == "payload_too_large"


@pytest.mark.parametrize("headers", [{}, {"Content-Length": "10"}], ids=["no length", "false length"])
async def test_webhook_size_is_counted_while_reading(stack: Stack, headers: dict[str, str]) -> None:
    chunk = b"x" * 64 * 1024
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):  # 4 MiB
            sent += len(chunk)
            yield chunk

    r = await stack.http.post("/webhooks/stripe", content=body(), headers=headers)
    assert r.request.headers.get("Content-Length") == headers.get("Content-Length")
    assert (r.status_code, r.json()["error"]["code"]) == (413, "payload_too_large")
    assert r.headers["Connection"] == "close"
    assert sent == LIMIT + len(chunk)  # the rest was never read
