"""In-process PaymentGateway over MockStripe, for tests that need to pause or inject faults
between the service and the provider without a network hop."""

import uuid
from datetime import datetime

from app.payments.gateway import IntentSnapshot, ProviderRejected, ProviderUnavailable, ReversalSnapshot
from stripe_mock.core import LostResponse, MockError, MockStripe

_DEFINITIVE_STATUSES = frozenset({400, 402, 404})


def _translate(exc: MockError) -> Exception:
    if exc.error_type == "idempotency_error" or exc.http_status not in _DEFINITIVE_STATUSES:
        return ProviderUnavailable(str(exc))
    return ProviderRejected(exc.code, exc.message, exc.http_status)


class MockGateway:
    def __init__(self, core: MockStripe) -> None:
        self.core = core

    async def create_intent(self, *, topup_id: uuid.UUID, amount_cents: int, idempotency_key: str) -> IntentSnapshot:
        params = {
            "amount": amount_cents,
            "currency": "usd",
            "payment_method_types": ["card"],
            "capture_method": "automatic",
            "metadata": {"topup_id": str(topup_id)},
        }
        try:
            return IntentSnapshot.from_object(await self.core.create_intent(params, idempotency_key))
        except LostResponse as exc:
            raise ProviderUnavailable("lost response") from exc
        except MockError as exc:
            raise _translate(exc) from exc

    async def retrieve_intent(self, intent_id: str) -> IntentSnapshot:
        try:
            return IntentSnapshot.from_object(self.core.retrieve_intent(intent_id))
        except MockError as exc:
            raise _translate(exc) from exc

    async def cancel_intent(self, intent_id: str) -> IntentSnapshot:
        try:
            return IntentSnapshot.from_object(self.core.cancel_intent(intent_id))
        except MockError as exc:
            raise _translate(exc) from exc

    async def list_reversals(
        self, *, intent_id: str | None = None, created_since: datetime | None = None
    ) -> list[ReversalSnapshot]:
        since = int(created_since.timestamp()) if created_since else 0
        pages = [self.core.list_objects(kind, payment_intent=intent_id, created_gte=since, limit=1_000_000)
                 for kind in ("refund", "dispute")]
        return [ReversalSnapshot.from_object(obj) for page in pages for obj in page["data"]]

    async def aclose(self) -> None:
        await self.core.drain()
