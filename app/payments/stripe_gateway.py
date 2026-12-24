"""Stripe implementation of PaymentGateway (stripe-python v17, async StripeClient over httpx),
plus webhook signature verification on the raw request body."""

import json
import uuid
from datetime import datetime
from typing import Any

import stripe

from app.config import Settings
from app.payments.gateway import (
    IntentSnapshot,
    ProviderRejected,
    ProviderUnavailable,
    ReversalSnapshot,
    sends_refund_events,
)

# Only these answers are definitive statements about the request itself.
_DEFINITIVE_STATUSES = frozenset({400, 402, 404})
_PAGE = 100  # the maximum of the Stripe list endpoints


def _translate(exc: stripe.StripeError) -> Exception:
    status = exc.http_status
    if isinstance(exc, stripe.IdempotencyError) or status not in _DEFINITIVE_STATUSES:
        # Network errors, 5xx, 429, auth/config errors and key reuse: outcome unknown, retry later.
        return ProviderUnavailable(f"{type(exc).__name__}: {exc.user_message or exc}")
    return ProviderRejected(exc.code or "provider_rejected", str(exc.user_message or exc), status)


class StripeGateway:
    def __init__(self, settings: Settings) -> None:
        base_addresses = {"api": settings.stripe_api_base} if settings.stripe_api_base else None
        self._http = stripe.HTTPXClient(timeout=settings.stripe_timeout_s)
        # No SDK-level retries: a lost response must surface as ProviderUnavailable, and the
        # repeat (same idempotency key) is driven by the client or by reconcile.
        self._client = stripe.StripeClient(
            settings.stripe_api_key.get_secret_value(),
            base_addresses=base_addresses,
            http_client=self._http,
            max_network_retries=0,
        )

    async def create_intent(self, *, topup_id: uuid.UUID, amount_cents: int, idempotency_key: str) -> IntentSnapshot:
        params: Any = {
            "amount": amount_cents,
            "currency": "usd",
            "payment_method_types": ["card"],
            "capture_method": "automatic",
            "metadata": {"topup_id": str(topup_id)},
        }
        try:
            intent = await self._client.v1.payment_intents.create_async(
                params, {"idempotency_key": idempotency_key}
            )
        except stripe.StripeError as exc:
            raise _translate(exc) from exc
        return IntentSnapshot.from_object(intent)

    async def retrieve_intent(self, intent_id: str) -> IntentSnapshot:
        try:
            intent = await self._client.v1.payment_intents.retrieve_async(intent_id)
        except stripe.StripeError as exc:
            raise _translate(exc) from exc
        return IntentSnapshot.from_object(intent)

    async def cancel_intent(self, intent_id: str) -> IntentSnapshot:
        try:
            intent = await self._client.v1.payment_intents.cancel_async(intent_id)
        except stripe.StripeError as exc:
            raise _translate(exc) from exc
        return IntentSnapshot.from_object(intent)

    async def list_reversals(
        self, *, intent_id: str | None = None, created_since: datetime | None = None
    ) -> list[ReversalSnapshot]:
        params: dict[str, Any] = {"limit": _PAGE}
        if intent_id is not None:
            params["payment_intent"] = intent_id
        if created_since is not None:
            params["created"] = {"gte": int(created_since.timestamp())}
        found: list[ReversalSnapshot] = []
        endpoints: tuple[Any, ...] = (self._client.v1.refunds, self._client.v1.disputes)
        try:
            for endpoint in endpoints:
                page = await endpoint.list_async(params)
                while True:
                    found += [ReversalSnapshot.from_object(obj) for obj in page.data]
                    if not page.has_more:
                        break
                    page = await endpoint.list_async({**params, "starting_after": page.data[-1].id})
        except stripe.StripeError as exc:
            raise _translate(exc) from exc
        return found

    async def endpoints_without_refunds(self) -> list[tuple[str, str | None]]:
        """(ID, API version) of the enabled webhook endpoints that receive payments and whose version is too
        old for refund events. None: the endpoint uses the default version of the account."""
        try:
            page = await self._client.v1.webhook_endpoints.list_async({"limit": _PAGE})
        except stripe.StripeError as exc:
            raise _translate(exc) from exc
        return [
            (endpoint.id, endpoint.api_version) for endpoint in page.data
            if endpoint.status == "enabled"
            and {"*", "payment_intent.succeeded"} & set(endpoint.enabled_events)
            and not (endpoint.api_version and sends_refund_events(endpoint.api_version))
        ]

    async def aclose(self) -> None:
        await self._http.close_async()


class InvalidSignature(Exception):
    pass


def verify_webhook(payload: bytes, signature_header: str | None, secret: str, tolerance_s: int = 300) -> dict[str, Any]:
    """Check `Stripe-Signature` (HMAC-SHA256 over "t.payload", timestamp tolerance) on the
    exact received bytes, then parse the event. Raises InvalidSignature."""
    if signature_header is not None and not signature_header.isascii():
        raise InvalidSignature("the header is not ASCII")  # the library would fail with a TypeError
    try:
        stripe.WebhookSignature.verify_header(payload.decode("utf-8"), signature_header, secret, tolerance_s)
        event = json.loads(payload)
    except (stripe.SignatureVerificationError, UnicodeDecodeError, ValueError) as exc:
        raise InvalidSignature(str(exc)) from exc
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        raise InvalidSignature("payload is not an event")
    return event
