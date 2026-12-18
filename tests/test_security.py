"""Targeted security checks: wallet isolation, webhook/internal auth, secret hygiene, amount bounds."""

import base64
import json
import logging
import time
import uuid

import pytest
from pydantic import ValidationError

from app.config import Settings
from stripe_mock.core import sign
from tests.conftest import MakeCustomer, Stack
from tests.support.customer import Customer
from tests.support.events import WEBHOOK_SECRET, find_event, post_event


def cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


# --- 1. wallet isolation (IDOR) --------------------------------------------------------------


async def test_another_customer_cannot_touch_my_orders_or_topups(make_customer: MakeCustomer) -> None:
    alice, mallory = await make_customer(), await make_customer()
    await alice.fund(10_000)
    await mallory.fund(10_000)
    paid = await alice.create_order("ebook-basic")
    assert (await alice.pay(paid["id"])).status_code == 200
    unpaid = await alice.create_order("course-mini")
    topup = (await alice.create_topup(1_000)).json()

    m = mallory.auth
    for response in [
        await mallory.http.get(f"/v1/orders/{paid['id']}", headers=m),
        await mallory.pay(unpaid["id"]),
        await mallory.cancel(paid["id"]),
        await mallory.http.get(f"/v1/topups/{topup['id']}", headers=m),
        await mallory.cancel_topup(topup["id"]),
    ]:
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] in ("order_not_found", "topup_not_found")
    lists = [(await mallory.http.get(path, headers=m)).json()["items"] for path in ("/v1/orders", "/v1/topups")]
    assert {o["id"] for o in lists[0]}.isdisjoint({paid["id"], unpaid["id"]})
    assert topup["id"] not in {t["id"] for t in lists[1]}

    assert (await alice.order(paid["id"]))["order"]["status"] == "paid"
    assert (await alice.order(unpaid["id"]))["order"]["status"] == "created"
    assert (await alice.topup(topup["id"]))["status"] == "pending"
    assert await alice.balance() == 2_000 and await mallory.balance() == 10_000


async def test_cursor_from_another_wallet_reveals_nothing(make_customer: MakeCustomer) -> None:
    alice, mallory = await make_customer(), await make_customer()
    for _ in range(3):
        await alice.create_order()
    page = (await alice.http.get("/v1/orders", headers=alice.auth, params={"limit": 1})).json()
    stolen = await mallory.http.get("/v1/orders", headers=mallory.auth, params={"cursor": page["next_cursor"]})
    assert stolen.status_code == 200 and stolen.json()["items"] == []


@pytest.mark.parametrize(
    ("path", "raw"),
    [
        ("/v1/wallet/entries", "100000000000000000000"),           # > BIGINT
        ("/v1/wallet/entries", "-5"),
        ("/v1/wallet/entries", "abc"),
        ("/v1/topups", "9999-12-31T23:59:59-14:00|00000000-0000-0000-0000-000000000000"),  # > year 9999 in UTC
        ("/v1/topups", "0001-01-01T00:00:00+14:00|00000000-0000-0000-0000-000000000000"),  # < year 1 in UTC
        ("/v1/orders", "2030-01-01T00:00:00|00000000-0000-0000-0000-000000000000"),        # no offset
        ("/v1/orders", "2030-01-01T00:00:00+00:00|not-a-uuid"),
        ("/v1/orders", "no-separator"),
    ],
)
async def test_malformed_cursors_are_422_not_500(customer: Customer, path: str, raw: str) -> None:
    r = await customer.http.get(path, headers=customer.auth, params={"cursor": cursor(raw)})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "invalid_cursor")


@pytest.mark.parametrize(
    "token",
    [
        # alg=none with a valid-looking payload
        cursor('{"alg":"none","typ":"JWT"}') + "." + cursor('{"sub":"x","aud":"wallet","exp":9999999999}') + ".",
        "not-a-jwt",
        "test-service-token",  # the service token is not a customer token
    ],
)
async def test_forged_customer_tokens_are_rejected(stack: Stack, token: str) -> None:
    assert (await stack.http.get("/v1/wallet", headers={"Authorization": f"Bearer {token}"})).status_code == 401


# --- 2. webhook signature, /internal, mock control routes -----------------------------------------


async def test_signature_covers_the_raw_bytes(stack: Stack, customer: Customer) -> None:
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(3_000)).json()
    intent_id = await customer.confirm(created, "succeed")
    event = {k: v for k, v in find_event(stack.stripe, intent_id, "payment_intent.succeeded").items() if k != "delivered"}

    original = json.dumps(event).encode()
    header = sign(original, WEBHOOK_SECRET)
    # Same JSON value, different bytes: re-serialised without spaces.
    reserialised = json.dumps(event, separators=(",", ":")).encode()
    r = await stack.http.post("/webhooks/stripe", content=reserialised,
                              headers={"Stripe-Signature": header, "Content-Type": "application/json"})
    assert r.status_code == 400
    # An old signature over the right bytes is refused too (replay outside the tolerance window).
    assert (await post_event(stack.http, event, timestamp=int(time.time()) - 3600)).status_code == 400
    assert await customer.balance() == 0

    ok = await stack.http.post("/webhooks/stripe", content=original,
                               headers={"Stripe-Signature": header, "Content-Type": "application/json"})
    assert ok.status_code == 204 and await customer.balance() == 3_000


@pytest.mark.parametrize("auth", [None, "Bearer ", "Bearer wrong", "Bearer test-service-tokeN", "Basic test-service-token"])
async def test_internal_routes_need_the_exact_service_token(stack: Stack, customer: Customer, auth: str | None) -> None:
    order = await customer.create_order()
    headers = {"Authorization": auth} if auth else {}
    assert (await stack.http.post(f"/internal/orders/{order['id']}/fulfill", headers=headers)).status_code == 401
    assert (await stack.http.post(f"/internal/topups/{uuid.uuid4()}/reconcile", headers=headers)).status_code == 401
    # A valid customer token does not open /internal either.
    assert (await stack.http.post(f"/internal/orders/{order['id']}/fulfill", headers=customer.auth)).status_code == 401


async def test_mock_control_routes_are_not_part_of_the_api(stack: Stack) -> None:
    paths = set(stack.http._transport.app.openapi()["paths"])  # type: ignore[attr-defined]
    assert not any(p.startswith(("/control", "/v1/payment_intents")) for p in paths)
    for path in ("/control/events", "/control/faults", "/control/webhooks", "/v1/payment_intents"):
        assert (await stack.http.post(path, json={})).status_code in (404, 405)


def test_settings_refuse_empty_and_public_secrets_with_real_stripe() -> None:
    base = {
        "_env_file": None, "database_url": "postgresql+asyncpg://u:p@h/db", "stripe_api_key": "sk_test_x",
        "stripe_webhook_secret": "whsec_real", "jwt_secret": "x" * 40, "service_token": "s" * 24,
    }
    Settings(**base)  # type: ignore[arg-type]
    for override in (
        {"stripe_webhook_secret": ""}, {"service_token": "  "}, {"jwt_secret": "short"},
        {"stripe_webhook_secret": "whsec_dev_only"},
        {"jwt_secret": "dev-only-jwt-secret-change-me-0123456789"},
        {"service_token": "dev-only-service-token"},
    ):
        with pytest.raises(ValidationError) as info:
            Settings(**{**base, **override})  # type: ignore[arg-type]
        # The startup error names the setting but never prints any secret value.
        assert not any(v in str(info.value) for v in ("sk_test_x", "x" * 40, "s" * 24, "whsec_real"))
    # The same placeholders are allowed against the local mock.
    Settings(**{**base, "stripe_api_base": "http://stripe-mock:12111", "stripe_webhook_secret": "whsec_dev_only",
                "jwt_secret": "dev-only-jwt-secret-change-me-0123456789", "service_token": "dev-only-service-token"})  # type: ignore[arg-type]


# --- 3. secrets stay out of logs and caches ---------------------------------------------------


async def test_no_secret_in_logs_or_error_bodies(
    stack: Stack, customer: Customer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    key = str(uuid.uuid4())
    created = await customer.create_topup(2_000, key)
    again = await customer.create_topup(2_000, key)
    secret = created.json()["client_secret"]
    for response in (created, again):
        assert response.headers["cache-control"] == "no-store"
    assert again.json()["client_secret"] == secret

    await customer.confirm(created.json(), "decline")
    await stack.stripe.drain()
    await customer.cancel_topup(created.json()["id"])
    stack.stripe.fail_next_create = "unavailable"
    unavailable = await customer.create_topup(1_000)
    bad_sig = await post_event(stack.http, {"id": "evt_x", "type": "payment_intent.succeeded", "data": {}}, secret="whsec_bad")

    token = customer.auth["Authorization"].removeprefix("Bearer ")
    forbidden = [secret, token, WEBHOOK_SECRET, stack.settings.service_token.get_secret_value(),
                 stack.settings.jwt_secret.get_secret_value(), stack.settings.stripe_api_key.get_secret_value()]
    logged = "\n".join(r.getMessage() + (r.exc_text or "") for r in caplog.records)
    bodies = unavailable.text + bad_sig.text
    for value in forbidden:
        assert value not in logged
        assert value not in bodies
    assert "client_secret" not in (await customer.topup(created.json()["id"]))
    assert all("client_secret" not in t for t in (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"])


# --- 4. amount bounds -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    ['0', '-1', '-5000', '49', '100000000', '9223372036854775808', '1' + '0' * 40, '100.0', '1e2', '"5000"',
     'true', 'null', '[5000]'],
)
async def test_topup_amount_bounds(customer: Customer, raw: str) -> None:
    r = await customer.http.post("/v1/topups", content=f'{{"amount_cents": {raw}}}',
                                 headers={**customer._headers(None), "Content-Type": "application/json"})
    assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error"), raw
    assert (await customer.http.get("/v1/topups", headers=customer.auth)).json()["items"] == []


@pytest.mark.parametrize("amount", [50, 99_999_999])
async def test_topup_amount_edges_are_accepted(customer: Customer, amount: int) -> None:
    r = await customer.create_topup(amount)
    assert r.status_code == 201 and r.json()["amount_cents"] == amount


async def test_client_cannot_set_order_price_or_extra_fields(customer: Customer) -> None:
    r = await customer.http.post("/v1/orders", json={"sku": "ebook-basic", "amount_cents": -8_000},
                                 headers=customer._headers(None))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error")
    r = await customer.http.post("/v1/topups", json={"amount_cents": 5_000, "currency": "eur"},
                                 headers=customer._headers(None))
    assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error")
