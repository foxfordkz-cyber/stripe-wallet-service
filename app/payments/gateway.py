"""Provider-neutral view of a PaymentIntent, a refund and a dispute, and the gateway contract used by
the services.

Two failure kinds matter for correctness:
- ProviderUnavailable: timeout, connection error, 5xx, 429, auth/config problems. The outcome is
  unknown, so local state must not change; the call is repeated later with the same key.
- ProviderRejected: a definitive 4xx answer about this request (e.g. invalid parameters).
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

# PaymentIntent statuses in which the customer can still confirm with the client secret.
CONFIRMABLE_STATUSES = frozenset({"requires_payment_method", "requires_confirmation", "requires_action"})

# Events of an older API version do not include `refund.*` for card payments:
# https://docs.stripe.com/changelog/acacia/2024-10-28/refund-webhook-update
REFUND_EVENTS_SINCE = "2024-10-28.acacia"


def sends_refund_events(api_version: str) -> bool:
    return api_version[:10] >= REFUND_EVENTS_SINCE[:10]  # a version starts with its date


@dataclass(frozen=True)
class IntentSnapshot:
    id: str
    status: str
    amount: int
    amount_received: int
    currency: str
    livemode: bool
    metadata: Mapping[str, str] = field(default_factory=dict)
    client_secret: str | None = None
    last_payment_error_code: str | None = None
    cancellation_reason: str | None = None

    @property
    def confirmable(self) -> bool:
        return self.status in CONFIRMABLE_STATUSES

    @classmethod
    def from_object(cls, obj: Any) -> "IntentSnapshot":
        """Build from a Stripe SDK PaymentIntent or from `event.data.object` (a plain dict)."""
        data: Mapping[str, Any] = obj.to_dict() if hasattr(obj, "to_dict") else obj
        error = data.get("last_payment_error") or {}
        return cls(
            id=str(data["id"]),
            status=str(data["status"]),
            amount=int(data["amount"]),
            amount_received=int(data.get("amount_received") or 0),
            currency=str(data["currency"]),
            livemode=bool(data.get("livemode", False)),
            metadata={str(k): str(v) for k, v in (data.get("metadata") or {}).items()},
            client_secret=data.get("client_secret"),
            last_payment_error_code=error.get("decline_code") or error.get("code"),
            cancellation_reason=data.get("cancellation_reason"),
        )


@dataclass(frozen=True)
class ReversalSnapshot:
    """A refund or a dispute of a payment, as Stripe reports it."""

    id: str
    kind: str  # "refund" or "dispute"
    intent_id: str
    status: str
    amount: int
    currency: str
    livemode: bool

    @classmethod
    def from_object(cls, obj: Any) -> "ReversalSnapshot":
        """Build from a Stripe SDK Refund or Dispute or from `event.data.object` (a plain dict)."""
        data: Mapping[str, Any] = obj.to_dict() if hasattr(obj, "to_dict") else obj
        kind = str(data["object"])
        if kind not in ("refund", "dispute"):
            raise ValueError(f"not a refund or a dispute: {kind}")
        return cls(
            id=str(data["id"]),
            kind=kind,
            intent_id=str(data.get("payment_intent") or ""),  # null for a payment without a PaymentIntent
            status=str(data["status"]),
            amount=int(data["amount"]),
            currency=str(data["currency"]),
            livemode=bool(data.get("livemode", False)),  # a refund object does not have it
        )


class ProviderUnavailable(Exception):
    """No definitive answer from the provider."""


class ProviderRejected(Exception):
    def __init__(self, code: str, message: str = "", http_status: int | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.http_status = http_status


class PaymentGateway(Protocol):
    async def create_intent(self, *, topup_id: uuid.UUID, amount_cents: int, idempotency_key: str) -> IntentSnapshot: ...

    async def retrieve_intent(self, intent_id: str) -> IntentSnapshot: ...

    async def cancel_intent(self, intent_id: str) -> IntentSnapshot: ...

    async def list_reversals(
        self, *, intent_id: str | None = None, created_since: datetime | None = None
    ) -> list[ReversalSnapshot]:
        """All refunds and disputes, of one PaymentIntent or created since a moment."""
        ...

    async def aclose(self) -> None: ...
