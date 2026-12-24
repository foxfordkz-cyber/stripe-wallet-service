"""In-memory PaymentIntents, refunds and disputes with Stripe-like behaviour and signed webhook events.

The same core runs behind HTTP (stripe_mock/server.py, compose profile `mock`) and in-process
(stripe_mock/gateway.py, tests). Fault injection covers the cases in docs/architecture.md:
lost create responses, declined cards, `processing`, suppressed / delayed / repeated webhooks.
"""

import asyncio
import copy
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

# deliver(payload bytes, Stripe-Signature header) -> HTTP status of the receiver
Deliver = Callable[[bytes, str], Awaitable[int]]
WebhookMode = Literal["deliver", "suppress"]


class MockError(Exception):
    """A Stripe API error response."""

    def __init__(self, http_status: int, error_type: str, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.http_status = http_status
        self.error_type = error_type
        self.code = code
        self.message = message

    def body(self) -> dict[str, Any]:
        return {"error": {"type": self.error_type, "code": self.code, "message": self.message}}


class LostResponse(Exception):
    """The request took effect, but its response never reached the caller."""


def sign(payload: bytes, secret: str, timestamp: int | None = None) -> str:
    """Stripe-Signature header: t=<unix>,v1=HMAC_SHA256(secret, "<t>.<payload>")."""
    ts = int(time.time()) if timestamp is None else timestamp
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def _id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(12)}"


@dataclass
class MockStripe:
    webhook_secret: str
    deliver: Deliver | None = None
    webhook_mode: WebhookMode = "deliver"
    webhook_delay_s: float = 0.0
    intents: dict[str, dict[str, Any]] = field(default_factory=dict)
    refunds: dict[str, dict[str, Any]] = field(default_factory=dict)
    disputes: dict[str, dict[str, Any]] = field(default_factory=dict)
    webhook_endpoints: list[dict[str, Any]] = field(default_factory=list)
    events: dict[str, dict[str, Any]] = field(default_factory=dict)
    # idempotency key -> (request fingerprint, response snapshot)
    _idempotency: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    # Fault injection for the next create call.
    fail_next_create: Literal["lose_response", "unavailable", "reject"] | None = None
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    # --- API ----------------------------------------------------------------------------

    async def create_intent(self, params: dict[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        fault, self.fail_next_create = self.fail_next_create, None
        if fault == "reject":
            raise MockError(400, "invalid_request_error", "parameter_invalid_integer", "injected rejection")
        if fault == "unavailable":
            raise MockError(503, "api_error", "service_unavailable", "injected outage")

        fingerprint = json.dumps(params, sort_keys=True)
        if idempotency_key and idempotency_key in self._idempotency:
            seen, response = self._idempotency[idempotency_key]
            if seen != fingerprint:
                raise MockError(400, "idempotency_error", "idempotency_key_in_use",
                                "Keys for idempotent requests can only be used with the same parameters.")
            return copy.deepcopy(response)

        amount = params.get("amount")
        if not isinstance(amount, int) or amount < 50:
            raise MockError(400, "invalid_request_error", "amount_too_small", "Amount must be at least 50 cents")
        intent_id = _id("pi")
        intent = {
            "id": intent_id,
            "object": "payment_intent",
            "amount": amount,
            "amount_received": 0,
            "currency": params.get("currency", "usd"),
            "capture_method": params.get("capture_method", "automatic"),
            "payment_method_types": params.get("payment_method_types", ["card"]),
            "metadata": dict(params.get("metadata") or {}),
            "status": "requires_payment_method",
            "client_secret": f"{intent_id}_secret_{secrets.token_hex(12)}",
            "last_payment_error": None,
            "cancellation_reason": None,
            "livemode": False,
            "created": int(time.time()),
        }
        self.intents[intent_id] = intent
        response = copy.deepcopy(intent)
        if idempotency_key:
            self._idempotency[idempotency_key] = (fingerprint, response)
        self._emit("payment_intent.created", intent)
        if fault == "lose_response":
            raise LostResponse(intent_id)
        return copy.deepcopy(response)

    def retrieve_intent(self, intent_id: str) -> dict[str, Any]:
        return copy.deepcopy(self._get(intent_id))

    def cancel_intent(self, intent_id: str) -> dict[str, Any]:
        intent = self._get(intent_id)
        if intent["status"] in ("succeeded", "canceled"):
            raise MockError(400, "invalid_request_error", "payment_intent_unexpected_state",
                            f"You cannot cancel this PaymentIntent because it has a status of {intent['status']}.")
        intent.update(status="canceled", cancellation_reason="requested_by_customer")
        self._emit("payment_intent.canceled", intent)
        return copy.deepcopy(intent)

    def list_objects(
        self, kind: Literal["refund", "dispute"], *, payment_intent: str | None = None, created_gte: int = 0,
        limit: int = 10, starting_after: str | None = None,
    ) -> dict[str, Any]:
        """GET /v1/refunds and /v1/disputes: newest first, in pages."""
        store = self.refunds if kind == "refund" else self.disputes
        rows = [o for o in reversed(store.values())
                if payment_intent in (None, o["payment_intent"]) and o["created"] >= created_gte]
        if starting_after is not None:
            rows = rows[[o["id"] for o in rows].index(starting_after) + 1:]
        return {"object": "list", "url": f"/v1/{kind}s", "has_more": len(rows) > limit,
                "data": copy.deepcopy(rows[:limit])}

    # --- what the Stripe Dashboard and the bank of the customer would do -----------------

    def refund(self, intent_id: str, amount: int | None = None, status: str = "succeeded") -> dict[str, Any]:
        intent = self._paid(intent_id)
        live = sum(r["amount"] for r in self.refunds.values()
                   if r["payment_intent"] == intent_id and r["status"] not in ("failed", "canceled"))
        amount = intent["amount_received"] - live if amount is None else amount
        if not 0 < amount <= intent["amount_received"] - live:
            raise MockError(400, "invalid_request_error", "charge_already_refunded", "more than the rest of the charge")
        refund = {
            "id": _id("re"), "object": "refund", "amount": amount, "charge": f"ch_{intent_id[3:]}",
            "created": int(time.time()), "currency": intent["currency"], "metadata": {}, "payment_intent": intent_id,
            "reason": None, "status": status,
        }
        self.refunds[refund["id"]] = refund
        self._emit("refund.created", refund)
        return copy.deepcopy(refund)

    def update_refund(self, refund_id: str, status: str) -> dict[str, Any]:
        """A pending refund succeeds, or a refund fails, possibly weeks after it succeeded."""
        refund = self._find(self.refunds, refund_id)
        refund["status"] = status
        if status == "failed":
            refund["failure_reason"] = "expired_or_canceled_card"
        self._emit("refund.failed" if status == "failed" else "refund.updated", refund)
        return copy.deepcopy(refund)

    def dispute(self, intent_id: str, amount: int | None = None, status: str = "needs_response") -> dict[str, Any]:
        """The amount can differ from the payment, also upwards."""
        intent = self._paid(intent_id)
        dispute = {
            "id": _id("du"), "object": "dispute", "amount": intent["amount_received"] if amount is None else amount,
            "charge": f"ch_{intent_id[3:]}", "created": int(time.time()), "currency": intent["currency"],
            "is_charge_refundable": status.startswith("warning_"), "livemode": False, "metadata": {},
            "payment_intent": intent_id, "reason": "fraudulent", "status": status,
        }
        self.disputes[dispute["id"]] = dispute
        self._emit("charge.dispute.created", dispute)
        if not status.startswith("warning_"):
            self._emit("charge.dispute.funds_withdrawn", dispute)
        return copy.deepcopy(dispute)

    def update_dispute(self, dispute_id: str, status: str) -> dict[str, Any]:
        dispute = self._find(self.disputes, dispute_id)
        dispute["status"] = status
        closed = status in ("won", "lost", "warning_closed")
        self._emit("charge.dispute.closed" if closed else "charge.dispute.updated", dispute)
        if status == "won":
            self._emit("charge.dispute.funds_reinstated", dispute)
        return copy.deepcopy(dispute)

    def _paid(self, intent_id: str) -> dict[str, Any]:
        intent = self._get(intent_id)
        if intent["status"] != "succeeded":
            raise MockError(400, "invalid_request_error", "payment_intent_unexpected_state",
                            f"PaymentIntent has a status of {intent['status']}: it has no charge")
        return intent

    # --- what Stripe.js and the card network would do -----------------------------------

    def confirm(self, intent_id: str, client_secret: str, outcome: Literal["succeed", "decline", "processing"]) -> dict[str, Any]:
        intent = self._get(intent_id)
        if not hmac.compare_digest(client_secret, intent["client_secret"]):
            raise MockError(400, "invalid_request_error", "client_secret_mismatch", "client_secret does not match")
        if intent["status"] not in ("requires_payment_method", "requires_confirmation", "requires_action"):
            raise MockError(400, "invalid_request_error", "payment_intent_unexpected_state",
                            f"PaymentIntent has a status of {intent['status']}")
        if outcome == "processing":
            intent.update(status="processing", last_payment_error=None)
            self._emit("payment_intent.processing", intent)
        else:
            self._finish(intent, outcome)
        return copy.deepcopy(intent)

    def finish_processing(self, intent_id: str, outcome: Literal["succeed", "decline"]) -> dict[str, Any]:
        intent = self._get(intent_id)
        if intent["status"] != "processing":
            raise MockError(400, "invalid_request_error", "payment_intent_unexpected_state", "not processing")
        self._finish(intent, outcome)
        return copy.deepcopy(intent)

    def _finish(self, intent: dict[str, Any], outcome: str) -> None:
        if outcome == "succeed":
            intent.update(status="succeeded", amount_received=intent["amount"], last_payment_error=None)
            self._emit("payment_intent.succeeded", intent)
        else:
            intent.update(
                status="requires_payment_method",
                last_payment_error={"type": "card_error", "code": "card_declined", "decline_code": "generic_decline",
                                    "message": "Your card was declined."},
            )
            self._emit("payment_intent.payment_failed", intent)

    # --- events -------------------------------------------------------------------------

    def _emit(self, event_type: str, obj: dict[str, Any]) -> dict[str, Any]:
        event = {
            "id": _id("evt"),
            "object": "event",
            "type": event_type,
            "created": int(time.time()),
            "livemode": False,
            "data": {"object": copy.deepcopy(obj)},
            "delivered": False,
        }
        self.events[event["id"]] = event
        if self.webhook_mode == "deliver":
            self._schedule(event)
        return event

    def redeliver(self, event_id: str, *, new_id: bool = False) -> dict[str, Any]:
        """Send a stored event again: the same event, or a copy under a new event id."""
        event = self.events[event_id]
        if new_id:
            event = {**copy.deepcopy(event), "id": _id("evt"), "delivered": False}
            self.events[event["id"]] = event
        self._schedule(event)
        return event

    def _schedule(self, event: dict[str, Any]) -> None:
        if self.deliver is None:
            return
        task = asyncio.get_running_loop().create_task(self._send(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send(self, event: dict[str, Any], attempts: int = 3) -> None:
        assert self.deliver is not None
        if self.webhook_delay_s:
            await asyncio.sleep(self.webhook_delay_s)
        payload = json.dumps({k: v for k, v in event.items() if k != "delivered"}).encode()
        for attempt in range(attempts):
            try:
                status = await self.deliver(payload, sign(payload, self.webhook_secret))
            except Exception:  # noqa: BLE001 - the receiver being down is a normal case here
                status = 0
            if 200 <= status < 300:
                event["delivered"] = True
                return
            await asyncio.sleep(0.2 * (attempt + 1))

    async def drain(self) -> None:
        """Wait until every scheduled delivery has finished (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def _get(self, intent_id: str) -> dict[str, Any]:
        return self._find(self.intents, intent_id)

    @staticmethod
    def _find(store: dict[str, dict[str, Any]], object_id: str) -> dict[str, Any]:
        try:
            return store[object_id]
        except KeyError:
            raise MockError(404, "invalid_request_error", "resource_missing", f"No such object: '{object_id}'") from None
