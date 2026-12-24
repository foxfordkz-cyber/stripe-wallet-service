"""HTTP face of the mock: the subset of the Stripe API the service uses (form-encoded, as sent by
stripe-python) plus /control routes for tests and manual runs. Webhooks are signed with
MOCK_WEBHOOK_SECRET and POSTed to MOCK_WEBHOOK_URL. Reachable only inside the compose network
(the published port is bound to 127.0.0.1)."""

import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from stripe_mock.core import LostResponse, MockError, MockStripe

_BRACKET = re.compile(r"(\w+)\[(\w*)\]")


def decode_form(body: bytes) -> dict[str, Any]:
    """`amount=100&metadata[topup_id]=x&payment_method_types[0]=card` -> nested dict."""
    out: dict[str, Any] = {}
    for key, value in parse_qsl(body.decode(), keep_blank_values=True):
        match = _BRACKET.fullmatch(key)
        if match is None:
            out[key] = value
            continue
        name, sub = match.groups()
        if sub == "" or sub.isdigit():
            out.setdefault(name, []).append(value)
        else:
            out.setdefault(name, {})[sub] = value
    if "amount" in out:
        try:
            out["amount"] = int(out["amount"])
        except ValueError:
            pass
    return out


def _stripe_error(exc: MockError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content=exc.body())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    url = os.environ.get("MOCK_WEBHOOK_URL", "http://api:8000/webhooks/stripe")
    async with httpx.AsyncClient(timeout=10) as client:

        async def deliver(payload: bytes, signature: str) -> int:
            response = await client.post(
                url, content=payload, headers={"Content-Type": "application/json", "Stripe-Signature": signature}
            )
            return response.status_code

        app.state.mock = MockStripe(webhook_secret=os.environ["MOCK_WEBHOOK_SECRET"], deliver=deliver)
        yield
        await app.state.mock.drain()


app = FastAPI(title="Stripe mock", lifespan=lifespan)


def mock(request: Request) -> MockStripe:
    return request.app.state.mock


@app.middleware("http")
async def require_api_key(request: Request, call_next):  # type: ignore[no-untyped-def]
    if request.url.path.startswith("/v1/"):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer sk_test_"):
            return JSONResponse(status_code=401, content={"error": {"type": "invalid_request_error",
                                                                     "message": "Invalid API Key provided"}})
    return await call_next(request)


# --- Stripe API subset ------------------------------------------------------------------


@app.post("/v1/payment_intents")
async def create_payment_intent(request: Request) -> JSONResponse:
    params = decode_form(await request.body())
    try:
        intent = await mock(request).create_intent(params, request.headers.get("Idempotency-Key"))
    except MockError as exc:
        return _stripe_error(exc)
    except LostResponse:
        # The intent exists, but the caller only sees a server error.
        return JSONResponse(status_code=500, content={"error": {"type": "api_error", "message": "injected lost response"}})
    return JSONResponse(intent)


@app.get("/v1/payment_intents/{intent_id}")
async def retrieve_payment_intent(intent_id: str, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).retrieve_intent(intent_id))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/v1/payment_intents/{intent_id}/cancel")
async def cancel_payment_intent(intent_id: str, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).cancel_intent(intent_id))
    except MockError as exc:
        return _stripe_error(exc)


def _list(kind: Literal["refund", "dispute"], request: Request) -> JSONResponse:
    query = request.query_params
    return JSONResponse(mock(request).list_objects(
        kind, payment_intent=query.get("payment_intent"), created_gte=int(query.get("created[gte]", 0)),
        limit=int(query.get("limit", 10)), starting_after=query.get("starting_after"),
    ))


@app.get("/v1/refunds")
async def list_refunds(request: Request) -> JSONResponse:
    return _list("refund", request)


@app.get("/v1/disputes")
async def list_disputes(request: Request) -> JSONResponse:
    return _list("dispute", request)


@app.get("/v1/webhook_endpoints")
async def list_webhook_endpoints(request: Request) -> JSONResponse:
    return JSONResponse({"object": "list", "url": "/v1/webhook_endpoints", "has_more": False,
                         "data": mock(request).webhook_endpoints})


# --- control ------------------------------------------------------------------------------


class ConfirmBody(BaseModel):
    client_secret: str
    outcome: Literal["succeed", "decline", "processing"] = "succeed"


class FinishBody(BaseModel):
    outcome: Literal["succeed", "decline"] = "succeed"


class WebhookConfig(BaseModel):
    mode: Literal["deliver", "suppress"] = "deliver"
    delay_s: float = 0.0


class FaultBody(BaseModel):
    fail_next_create: Literal["lose_response", "unavailable", "reject"] | None = None


class RedeliverBody(BaseModel):
    new_id: bool = False


class RefundBody(BaseModel):
    amount: int | None = None  # the rest of the payment
    status: Literal["pending", "succeeded"] = "succeeded"


class RefundStatus(BaseModel):
    status: Literal["succeeded", "failed", "canceled"]


class DisputeBody(BaseModel):
    amount: int | None = None  # the whole payment
    status: Literal["warning_needs_response", "needs_response"] = "needs_response"


class DisputeStatus(BaseModel):
    status: Literal["warning_closed", "needs_response", "under_review", "won", "lost"]


@app.post("/control/payment_intents/{intent_id}/confirm")
async def control_confirm(intent_id: str, body: ConfirmBody, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).confirm(intent_id, body.client_secret, body.outcome))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/payment_intents/{intent_id}/finish_processing")
async def control_finish(intent_id: str, body: FinishBody, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).finish_processing(intent_id, body.outcome))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/payment_intents/{intent_id}/refund")
async def control_refund(intent_id: str, body: RefundBody, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).refund(intent_id, body.amount, body.status))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/refunds/{refund_id}")
async def control_refund_status(refund_id: str, body: RefundStatus, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).update_refund(refund_id, body.status))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/payment_intents/{intent_id}/dispute")
async def control_dispute(intent_id: str, body: DisputeBody, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).dispute(intent_id, body.amount, body.status))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/disputes/{dispute_id}")
async def control_dispute_status(dispute_id: str, body: DisputeStatus, request: Request) -> JSONResponse:
    try:
        return JSONResponse(mock(request).update_dispute(dispute_id, body.status))
    except MockError as exc:
        return _stripe_error(exc)


@app.post("/control/webhooks")
async def control_webhooks(body: WebhookConfig, request: Request) -> dict[str, Any]:
    m = mock(request)
    m.webhook_mode, m.webhook_delay_s = body.mode, body.delay_s
    return {"mode": m.webhook_mode, "delay_s": m.webhook_delay_s}


@app.post("/control/faults")
async def control_faults(body: FaultBody, request: Request) -> dict[str, Any]:
    mock(request).fail_next_create = body.fail_next_create
    return {"fail_next_create": body.fail_next_create}


@app.get("/control/events")
async def control_events(request: Request, intent_id: str | None = None) -> list[dict[str, Any]]:
    def intent_of(event: dict[str, Any]) -> str:
        obj = event["data"]["object"]
        return obj["id"] if obj["object"] == "payment_intent" else obj["payment_intent"]

    return [
        {"id": e["id"], "type": e["type"], "intent_id": intent_of(e), "delivered": e["delivered"]}
        for e in mock(request).events.values()
        if intent_id is None or intent_of(e) == intent_id
    ]


@app.post("/control/events/{event_id}/redeliver")
async def control_redeliver(event_id: str, body: RedeliverBody, request: Request) -> dict[str, Any]:
    event = mock(request).redeliver(event_id, new_id=body.new_id)
    return {"id": event["id"], "type": event["type"]}


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}
