"""Top-ups through Stripe PaymentIntents (docs/architecture.md, section 4).

Stripe is only ever called outside a database transaction. Its answer is then applied by
`apply_intent`, the single function that moves a top-up out of `pending`; the webhook, reconcile,
a repeated POST and cancel all go through it, under the wallet -> top-up -> event lock order.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import Database
from app.errors import IdempotencyConflict, NotFound, ProviderUnavailableError
from app.models import StripeEvent, Topup, Wallet
from app.payments.gateway import IntentSnapshot, PaymentGateway, ProviderRejected, ProviderUnavailable
from app.services.ledger import append_entry
from app.services.locking import (
    lock_topup,
    lock_topup_by_key,
    lock_wallet,
    wallet_id_of_topup,
    wallet_of_owner,
)
from app.services.pages import page_by_created, utcnow

log = logging.getLogger("wallet.topups")

HANDLED_EVENTS = frozenset(
    {
        "payment_intent.created",
        "payment_intent.processing",
        "payment_intent.succeeded",
        "payment_intent.payment_failed",
        "payment_intent.canceled",
    }
)


@dataclass(frozen=True)
class EventRef:
    id: str
    type: str


def _uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _touch(topup: Topup) -> None:
    topup.updated_at = utcnow()


class TopupService:
    def __init__(self, db: Database, gateway: PaymentGateway, settings: Settings) -> None:
        self.db = db
        self.gateway = gateway
        self.settings = settings

    # --- customer API -------------------------------------------------------------------

    async def create(self, owner_id: str, amount_cents: int, key: str) -> tuple[bool, Topup, str | None]:
        """Returns (created, top-up, client_secret). The secret is returned only for a pending
        top-up whose PaymentIntent is bound (committed) and still confirmable."""

        async def tx(session: AsyncSession) -> tuple[bool, Topup]:
            wallet = await lock_wallet(session, operation="topup_create", owner_id=owner_id)
            existing = await lock_topup_by_key(session, wallet.id, key)
            if existing is not None:
                if existing.amount_cents != amount_cents:
                    raise IdempotencyConflict()
                return False, existing
            now = utcnow()
            topup = Topup(
                id=uuid.uuid4(), wallet_id=wallet.id, amount_cents=amount_cents, status="pending",
                create_key=key, created_at=now, updated_at=now,
            )
            session.add(topup)
            await session.flush()
            return True, topup

        created, topup = await self.db.run_transaction(tx)
        if topup.status != "pending":
            return created, topup, None
        topup, intent = await self._sync(topup)
        secret = (
            intent.client_secret
            if intent and topup.status == "pending" and topup.stripe_payment_intent_id == intent.id and intent.confirmable
            else None
        )
        return created, topup, secret

    async def cancel(self, owner_id: str, topup_id: uuid.UUID) -> Topup:
        topup = await self.get(owner_id, topup_id)
        if topup.status != "pending":
            return topup
        if topup.stripe_payment_intent_id is None:
            # No secret was ever issued for an unbound top-up, so nobody can pay it: close it locally.
            topup = await self._fail_if_unbound(topup, "canceled")
            if topup.status != "pending" or topup.stripe_payment_intent_id is None:
                return topup
        assert topup.stripe_payment_intent_id is not None
        try:
            await self.gateway.cancel_intent(topup.stripe_payment_intent_id)
        except ProviderUnavailable as exc:
            raise ProviderUnavailableError() from exc
        except ProviderRejected as exc:
            # Typically the payment already went through; the reconcile below shows the truth.
            log.info("cancel rejected topup_id=%s intent_id=%s code=%s", topup.id, topup.stripe_payment_intent_id, exc.code)
        topup, _ = await self._sync(topup)
        return topup

    async def get(self, owner_id: str, topup_id: uuid.UUID) -> Topup:
        async def read(session: AsyncSession) -> Topup:
            wallet = await wallet_of_owner(session, owner_id)
            stmt = select(Topup).where(Topup.wallet_id == wallet.id, Topup.id == topup_id)
            topup = (await session.execute(stmt)).scalar_one_or_none()
            if topup is None:
                raise NotFound("top-up not found", code="topup_not_found")
            return topup

        return await self.db.read_snapshot(read)

    async def list_page(self, owner_id: str, cursor: str | None, limit: int) -> tuple[list[Topup], str | None]:
        async def read(session: AsyncSession) -> tuple[list[Topup], str | None]:
            wallet = await wallet_of_owner(session, owner_id)
            return await page_by_created(session, Topup, wallet.id, cursor, limit)

        return await self.db.read_snapshot(read)

    # --- reconcile ----------------------------------------------------------------------

    async def reconcile(self, topup_id: uuid.UUID) -> Topup:
        async with self.db.sessionmaker() as session:
            topup = await session.get(Topup, topup_id)
        if topup is None:
            raise NotFound("top-up not found", code="topup_not_found")
        if topup.status != "pending":
            return topup
        topup, _ = await self._sync(topup)
        return topup

    async def reconcile_pending(self, older_than: timedelta, batch: int = 100) -> list[tuple[uuid.UUID, str]]:
        cutoff = utcnow() - older_than
        async with self.db.sessionmaker() as session:
            stmt = (
                select(Topup.id)
                .where(Topup.status == "pending", Topup.created_at <= cutoff)
                .order_by(Topup.created_at)
                .limit(batch)
            )
            ids = list((await session.execute(stmt)).scalars())
        results: list[tuple[uuid.UUID, str]] = []
        for topup_id in ids:
            try:
                results.append((topup_id, (await self.reconcile(topup_id)).status))
            except ProviderUnavailableError:
                results.append((topup_id, "provider_unavailable"))
        return results

    async def _sync(self, topup: Topup) -> tuple[Topup, IntentSnapshot | None]:
        """Bring a pending top-up in line with Stripe: create (same key) or fetch its
        PaymentIntent outside any transaction, then apply the state."""
        if topup.stripe_payment_intent_id is None:
            if utcnow() - topup.created_at >= self.settings.stripe_idempotency_window:
                # Stripe may have forgotten the key: never create blindly after the window.
                return await self._fail_if_unbound(topup, "provider_unbound"), None
            try:
                intent = await self.gateway.create_intent(
                    topup_id=topup.id, amount_cents=topup.amount_cents, idempotency_key=f"topup:{topup.id}"
                )
            except ProviderUnavailable as exc:
                log.warning("create intent unavailable topup_id=%s: %s", topup.id, exc)
                raise ProviderUnavailableError() from exc
            except ProviderRejected as exc:
                log.warning("create intent rejected topup_id=%s code=%s", topup.id, exc.code)
                return await self._fail_if_unbound(topup, exc.code), None
        else:
            try:
                intent = await self.gateway.retrieve_intent(topup.stripe_payment_intent_id)
            except ProviderUnavailable as exc:
                raise ProviderUnavailableError() from exc
            except ProviderRejected as exc:
                log.error(
                    "bound intent not retrievable topup_id=%s intent_id=%s code=%s",
                    topup.id, topup.stripe_payment_intent_id, exc.code,
                )
                return topup, None
        topup, outcome = await self.apply_intent(topup.wallet_id, topup.id, intent)
        if outcome == "mismatch" or topup.stripe_payment_intent_id != intent.id:
            return topup, None
        return topup, intent

    async def _fail_if_unbound(self, topup: Topup, failure_code: str) -> Topup:
        async def tx(session: AsyncSession) -> Topup:
            await lock_wallet(session, operation="topup_fail", wallet_id=topup.wallet_id)
            locked = await lock_topup(session, topup.wallet_id, topup.id)
            if locked.status == "pending" and locked.stripe_payment_intent_id is None:
                locked.status = "failed"
                locked.failure_code = failure_code
                _touch(locked)
            return locked

        return await self.db.run_transaction(tx)

    # --- webhook ------------------------------------------------------------------------

    async def handle_event(self, event: dict[str, Any]) -> str:
        """Apply a verified Stripe event synchronously. Returns the outcome
        (applied / ignored / mismatch / duplicate / unhandled)."""
        event_type = event.get("type")
        if event_type not in HANDLED_EVENTS:
            return "unhandled"
        ref = EventRef(id=str(event.get("id", "")), type=event_type)
        obj = (event.get("data") or {}).get("object") or {}
        try:
            intent = IntentSnapshot.from_object(obj)
        except (KeyError, TypeError, ValueError):
            await self._record_unroutable(ref, str(obj.get("id", "")), None, "malformed payment_intent object")
            return "mismatch"

        topup_id = _uuid(intent.metadata.get("topup_id"))
        async with self.db.sessionmaker() as session:  # routing only, no locks
            wallet_id = await wallet_id_of_topup(session, topup_id) if topup_id else None
            if wallet_id is None:
                row = (
                    await session.execute(
                        select(Topup.wallet_id, Topup.id).where(Topup.stripe_payment_intent_id == intent.id)
                    )
                ).one_or_none()
                if row is not None:
                    wallet_id, topup_id = row
        if wallet_id is None or topup_id is None:
            await self._record_unroutable(ref, intent.id, topup_id, "unknown top-up")
            return "mismatch"
        _, outcome = await self.apply_intent(wallet_id, topup_id, intent, ref)
        return outcome

    async def _record_unroutable(self, ref: EventRef, intent_id: str, topup_id: uuid.UUID | None, detail: str) -> None:
        log.error("stripe event mismatch event_id=%s intent_id=%s: %s", ref.id, intent_id, detail)

        async def tx(session: AsyncSession) -> None:
            if await session.get(StripeEvent, ref.id) is None:
                session.add(
                    StripeEvent(event_id=ref.id, event_type=ref.type, intent_id=intent_id, topup_id=topup_id,
                                outcome="mismatch", detail=detail)
                )

        await self.db.run_transaction(tx)

    # --- the one transition function ------------------------------------------------------

    async def apply_intent(
        self, wallet_id: uuid.UUID, topup_id: uuid.UUID, intent: IntentSnapshot, event: EventRef | None = None
    ) -> tuple[Topup, str]:
        async def tx(session: AsyncSession) -> tuple[Topup, str]:
            wallet = await lock_wallet(session, operation="topup_apply", wallet_id=wallet_id)
            topup = await lock_topup(session, wallet_id, topup_id)
            if event is not None and await session.get(StripeEvent, event.id) is not None:
                return topup, "duplicate"
            outcome, detail = await self._transition(session, wallet, topup, intent)
            if event is not None:
                session.add(
                    StripeEvent(event_id=event.id, event_type=event.type, intent_id=intent.id, topup_id=topup.id,
                                outcome=outcome, detail=detail)
                )
            if outcome == "mismatch":
                log.error("intent mismatch topup_id=%s intent_id=%s event_id=%s: %s",
                          topup.id, intent.id, event.id if event else None, detail)
            return topup, outcome

        return await self.db.run_transaction(tx)

    @staticmethod
    def _mismatch(topup: Topup, intent: IntentSnapshot) -> str | None:
        if intent.livemode:
            return "livemode intent in a test-mode service"
        if intent.metadata.get("topup_id") != str(topup.id):
            return f"metadata.topup_id={intent.metadata.get('topup_id')!r} does not match"
        if topup.stripe_payment_intent_id not in (None, intent.id):
            return f"top-up is bound to {topup.stripe_payment_intent_id}"
        if intent.currency != "usd" or intent.amount != topup.amount_cents:
            return f"intent is {intent.amount} {intent.currency}, top-up is {topup.amount_cents} usd"
        if intent.status == "succeeded" and intent.amount_received != topup.amount_cents:
            return f"amount_received={intent.amount_received}"
        return None

    async def _transition(
        self, session: AsyncSession, wallet: Wallet, topup: Topup, intent: IntentSnapshot
    ) -> tuple[str, str | None]:
        problem = self._mismatch(topup, intent)
        if problem:
            return "mismatch", problem

        if topup.status != "pending":
            # Terminal top-ups never change. Stripe's terminal states are final too, so only a
            # bug or manual intervention can produce a contradiction here.
            if (topup.status, intent.status) in {("failed", "succeeded"), ("succeeded", "canceled")}:
                return "mismatch", f"top-up is {topup.status} but intent is {intent.status}"
            return "ignored", None

        changed = topup.stripe_payment_intent_id is None
        topup.stripe_payment_intent_id = intent.id

        if intent.status == "succeeded":
            await append_entry(session, wallet, kind="topup", delta_cents=topup.amount_cents, topup_id=topup.id)
            topup.status = "succeeded"
            topup.failure_code = None
            _touch(topup)
            return "applied", None

        if intent.status == "canceled":
            topup.status = "failed"
            topup.failure_code = intent.cancellation_reason or "canceled"
            _touch(topup)
            return "applied", None

        # Still in progress: waiting for a card, 3-D Secure, confirmation or `processing`.
        if intent.last_payment_error_code != topup.failure_code:
            topup.failure_code = intent.last_payment_error_code
            changed = True
        if changed:
            _touch(topup)
            return "applied", None
        return "ignored", None
