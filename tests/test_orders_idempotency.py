"""Idempotency of order commands (docs/architecture.md, section 3 "What counts as a repeat")."""

import uuid
from collections import Counter

from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.sync import free_race


def code(response) -> tuple[int, str]:  # type: ignore[no-untyped-def]
    body = response.json()
    return response.status_code, body.get("result_code") or body["error"]["code"]


# --- create ------------------------------------------------------------------------------


async def test_create_order_repeat_returns_same_order_and_conflicts_on_other_sku(customer: Customer) -> None:
    key = str(uuid.uuid4())
    first = await customer.http.post("/v1/orders", json={"sku": "ebook-basic"}, headers=customer._headers(key))
    again = await customer.http.post("/v1/orders", json={"sku": "ebook-basic"}, headers=customer._headers(key))
    other = await customer.http.post("/v1/orders", json={"sku": "ebook-pro"}, headers=customer._headers(key))
    unknown = await customer.http.post("/v1/orders", json={"sku": "nope"}, headers=customer._headers(None))

    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["id"] == first.json()["id"] and again.json()["amount_cents"] == 8_000
    assert (other.status_code, other.json()["error"]["code"]) == (409, "idempotency_conflict")
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (422, "unknown_sku")


async def test_parallel_create_with_one_key_makes_one_order(customer: Customer) -> None:
    key = str(uuid.uuid4())
    responses = await free_race(
        *[lambda: customer.http.post("/v1/orders", json={"sku": "ebook-basic"}, headers=customer._headers(key))] * 5
    )
    assert Counter(r.status_code for r in responses) == {201: 1, 200: 4}
    assert len({r.json()["id"] for r in responses}) == 1


async def test_missing_idempotency_key_is_rejected(customer: Customer) -> None:
    order = await customer.create_order()
    r = await customer.http.post(f"/v1/orders/{order['id']}/pay", headers=customer.auth)
    assert (r.status_code, r.json()["error"]["code"]) == (422, "idempotency_key_required")


# --- pay from one or two devices --------------------------------------------------------------


async def test_two_devices_same_key_pay_once(customer: Customer) -> None:
    await customer.fund(10_000)
    order = await customer.create_order()
    key = str(uuid.uuid4())
    r1, r2 = await free_race(lambda: customer.pay(order["id"], key), lambda: customer.pay(order["id"], key))
    assert code(r1) == code(r2) == (200, "paid")
    assert r1.json()["effect_seq"] == r2.json()["effect_seq"]
    assert await customer.balance() == 2_000


async def test_two_devices_different_keys_pay_once(customer: Customer) -> None:
    await customer.fund(10_000)
    order = await customer.create_order()
    r1, r2 = await free_race(lambda: customer.pay(order["id"]), lambda: customer.pay(order["id"]))
    assert sorted([code(r1), code(r2)]) == [(200, "already_paid"), (200, "paid")]
    assert r1.json()["effect_seq"] == r2.json()["effect_seq"]  # both point at the one debit
    assert await customer.balance() == 2_000


async def test_lost_response_replays_result_with_fresh_snapshot(customer: Customer) -> None:
    await customer.fund(10_000)
    order = await customer.create_order()
    key = str(uuid.uuid4())
    lost = await customer.pay(order["id"], key)  # committed, but pretend the client never saw it
    retry = await customer.pay(order["id"], key)
    assert code(retry) == (200, "paid") and retry.json()["effect_seq"] == lost.json()["effect_seq"]
    assert retry.json()["order"]["version"] == 2  # a repeat does not advance the order

    assert code(await customer.cancel(order["id"])) == (200, "refunded")
    late = await customer.pay(order["id"], key)
    # Same stored result, but the snapshot is read now: the refund is not hidden.
    assert code(late) == (200, "paid")
    assert late.json()["order"]["status"] == "cancelled"
    assert late.json()["wallet"]["balance_cents"] == 10_000


# --- cancel twice, then spend the refund ------------------------------------------------------


async def test_double_cancel_from_two_devices_then_spend_the_refund(customer: Customer) -> None:
    await customer.fund(10_000)
    first = await customer.create_order("ebook-basic")
    assert code(await customer.pay(first["id"])) == (200, "paid")

    c1, c2 = await free_race(lambda: customer.cancel(first["id"]), lambda: customer.cancel(first["id"]))
    assert sorted([code(c1), code(c2)]) == [(200, "already_refunded"), (200, "refunded")]
    assert c1.json()["effect_seq"] == c2.json()["effect_seq"]
    assert await customer.balance() == 10_000

    # Paying the cancelled order again with a new key is refused ...
    assert code(await customer.pay(first["id"])) == (409, "order_cancelled")
    # ... but the refunded money is immediately spendable on another order.
    second = await customer.create_order("ebook-pro")
    assert code(await customer.pay(second["id"])) == (200, "paid")
    assert await customer.balance() == 1_000


async def test_cancel_before_pay_is_not_queued(customer: Customer) -> None:
    await customer.fund(10_000)
    order = await customer.create_order()
    assert code(await customer.cancel(order["id"])) == (409, "not_paid")
    assert code(await customer.pay(order["id"])) == (200, "paid")
    detail = await customer.order(order["id"])
    assert detail["order"]["status"] == "paid"


# --- key reuse --------------------------------------------------------------------------------


async def test_key_reused_for_another_order_conflicts(customer: Customer) -> None:
    await customer.fund(20_000)
    order_a = await customer.create_order()
    order_b = await customer.create_order()
    key = str(uuid.uuid4())
    assert code(await customer.pay(order_a["id"], key)) == (200, "paid")
    assert code(await customer.pay(order_b["id"], key)) == (409, "idempotency_conflict")
    assert (await customer.order(order_b["id"]))["order"]["status"] == "created"
    # The key scope is (wallet, action): the same key may be used for a cancel.
    assert code(await customer.cancel(order_a["id"], key)) == (200, "refunded")


async def test_foreign_order_is_404_before_the_key_check(make_customer: MakeCustomer) -> None:
    alice, mallory = await make_customer(), await make_customer()
    await alice.fund(10_000)
    await mallory.fund(10_000)
    alices_order = await alice.create_order()
    key = str(uuid.uuid4())
    r = await mallory.pay(alices_order["id"], key)
    assert (r.status_code, r.json()["error"]["code"]) == (404, "order_not_found")
    # Nothing was stored for that key: Mallory can still use it on her own order.
    own = await mallory.create_order()
    assert code(await mallory.pay(own["id"], key)) == (200, "paid")
    assert await alice.balance() == 10_000


async def test_old_refusal_is_replayed_new_key_pays_after_topup(stack: Stack, customer: Customer) -> None:
    await customer.fund(5_000)
    order = await customer.create_order("ebook-basic")
    key = str(uuid.uuid4())
    assert code(await customer.pay(order["id"], key)) == (409, "insufficient_funds")

    await customer.fund(5_000)
    replay = await customer.pay(order["id"], key)
    assert code(replay) == (409, "insufficient_funds")
    assert replay.json()["wallet"]["balance_cents"] == 10_000  # fresh snapshot, stored result

    fresh = await customer.pay(order["id"], str(uuid.uuid4()))
    assert code(fresh) == (200, "paid")
    assert await customer.balance() == 2_000
