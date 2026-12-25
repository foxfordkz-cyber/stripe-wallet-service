"""Top-ups through Stripe PaymentIntents (docs/architecture.md, section 4).

Stripe is only ever called outside a database transaction. Its answer is then applied by
`apply_intent`; the webhook, reconcile, a repeated POST and cancel all go through it, under the
wallet -> top-up -> event lock order. Only a top-up without a PaymentIntent is closed elsewhere,
in `_fail_if_unbound`. Refunds and disputes of a paid top-up go through `apply_reversal`
(services/reversals.py has their rules).
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import Database, DatabaseBusy
from app.errors import IdempotencyConflict, NotFound, ProviderUnavailableError
from app.models import StripeEvent, Topup, Wallet
from app.payments.gateway import (
    REFUND_EVENTS_SINCE,
    IntentSnapshot,
    PaymentGateway,
    ProviderRejected,
    ProviderUnavailable,
    ReversalSnapshot,
    sends_refund_events,
)
from app.services.ledger import append_entry
from app.services.locking import (
    lock_reversals,
    lock_topup,
    lock_topup_by_key,
    lock_wallet,
    topup_of_intent,
    wallet_id_of_topup,
    wallet_of_owner,
)
from app.services.pages import page_by_created, utcnow
from app.services.reversals import record_reversal, settle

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
# Each carries the whole refund or dispute, so any of them can replace a lost one. `charge.refunded` and
# `charge.refund.updated` report the same refunds in an older form. They are not needed if the API version of
# the endpoint is at least REFUND_EVENTS_SINCE; an older one sends no `refund.*` for a card payment.
REVERSAL_EVENTS = frozenset(
    {
        "refund.created",
        "refund.updated",
        "refund.failed",
        "charge.dispute.created",
        "charge.dispute.updated",
        "charge.dispute.closed",
        "charge.dispute.funds_withdrawn",
        "charge.dispute.funds_reinstated",
    }
)

# Locked session, wallet and top-up -> (outcome, detail)
Transition = Callable[[AsyncSession, Wallet, Topup], Awaitable[tuple[str, str | None]]]


@dataclass(frozen=True)
class EventRef:
    id: str
    type: str


@dataclass(frozen=True)
class ReversalPreview:
    """What applying a refund or dispute would do, and the wallet after it."""

    reversal: ReversalSnapshot
    outcome: str
    topup_id: uuid.UUID | None = None
    wallet_id: uuid.UUID | None = None
    balance_cents: int = 0
    debt_cents: int = 0


def reversal_line(p: ReversalPreview) -> tuple[str, str]:
    """(Stripe ID, what would happen) for a person to read."""
    outcome = "would_apply" if p.outcome == "applied" else p.outcome
    if outcome != "ignored":
        outcome += f" {p.reversal.kind}={p.reversal.amount}"
    if p.outcome == "applied":
        outcome += f" topup={p.topup_id} wallet={p.wallet_id} balance={p.balance_cents} debt={p.debt_cents}"
    return p.reversal.id, outcome


class _Undo(Exception):
    """Ends a transaction that must not be committed."""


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
        topup, intent = await self._sync(topup, first_attempt=created)
        secret = intent.client_secret if intent and topup.status == "pending" and intent.confirmable else None
        return created, topup, secret

    async def cancel(self, owner_id: str, topup_id: uuid.UUID) -> Topup:
        topup = await self.get(owner_id, topup_id)
        if topup.status != "pending":
            return topup
        if topup.stripe_payment_intent_id is None:
            # No secret was ever issued for an unbound top-up, so the customer cannot pay it: close it locally.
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
        if topup.status == "pending":
            topup, _ = await self._sync(topup)
        if topup.status == "succeeded":
            topup = await self._sync_reversals(topup)
        return topup

    async def _sync_reversals(self, topup: Topup) -> Topup:
        """Apply the refunds and disputes that Stripe has for a paid top-up."""
        try:
            found = await self.gateway.list_reversals(intent_id=topup.stripe_payment_intent_id)
        except ProviderUnavailable as exc:
            raise ProviderUnavailableError() from exc
        except ProviderRejected as exc:
            log.error("refunds and disputes not readable topup_id=%s intent_id=%s code=%s",
                      topup.id, topup.stripe_payment_intent_id, exc.code)
            return topup
        for reversal in found:
            topup, _ = await self.apply_reversal(topup.wallet_id, topup.id, reversal)
        return topup

    async def reconcile_reversals(self, created_within: timedelta) -> list[tuple[str, str]]:
        """Apply every refund and dispute created at Stripe within `created_within`.
        Returns (Stripe ID, outcome); `unknown` is a payment that is not a top-up, `database_busy` a wallet
        that was locked for too long and is left to the next run."""
        results: list[tuple[str, str]] = []
        for reversal, target in await self._recent_reversals(created_within):
            outcome = "unknown"
            if target is not None:
                try:
                    _, outcome = await self.apply_reversal(*target, reversal)
                except DatabaseBusy:
                    outcome = "database_busy"
            results.append((reversal.id, outcome))
        return results

    async def preview_reversals(self, created_within: timedelta) -> list[ReversalPreview]:
        """What `reconcile_reversals` would do now. It runs the same code and rolls it back. One transaction
        for each wallet, because refunds of several top-ups add up to one debt; the wallet lock comes first
        as everywhere, so holding several top-ups of this wallet cannot make a waiting cycle. A wallet that
        fails is reported as `error`, and the others are still read."""
        previews: list[ReversalPreview] = []
        by_wallet: dict[uuid.UUID, list[tuple[uuid.UUID, ReversalSnapshot]]] = {}
        for reversal, target in await self._recent_reversals(created_within):
            if target is None:
                previews.append(ReversalPreview(reversal, "unknown"))
            else:
                by_wallet.setdefault(target[0], []).append((target[1], reversal))
        for wallet_id, found in by_wallet.items():
            try:
                previews += await self._preview_wallet(wallet_id, found)
            except DatabaseBusy:
                previews += [ReversalPreview(reversal, "database_busy", topup_id, wallet_id) for topup_id, reversal in found]
            except Exception:
                log.exception("refunds and disputes not checked wallet_id=%s", wallet_id)
                previews += [ReversalPreview(reversal, "error", topup_id, wallet_id) for topup_id, reversal in found]
        return previews

    async def _preview_wallet(
        self, wallet_id: uuid.UUID, found: list[tuple[uuid.UUID, ReversalSnapshot]]
    ) -> list[ReversalPreview]:
        previews: list[ReversalPreview] = []

        async def tx(session: AsyncSession) -> None:
            previews.clear()  # a re-run starts again
            wallet = await lock_wallet(session, operation="reversal_preview", wallet_id=wallet_id)
            for topup_id, reversal in found:
                topup = await lock_topup(session, wallet_id, topup_id)
                outcome, _ = await record_reversal(session, wallet, topup, reversal, current=True)
                await session.flush()  # the next one reads the rows again
                previews.append(ReversalPreview(
                    reversal, outcome, topup_id, wallet_id, wallet.balance_cents, wallet.debt_cents
                ))
            raise _Undo

        try:
            await self.db.run_transaction(tx)
        except _Undo:
            pass
        return previews

    async def _recent_reversals(
        self, created_within: timedelta
    ) -> list[tuple[ReversalSnapshot, tuple[uuid.UUID, uuid.UUID] | None]]:
        """Refunds and disputes with their (wallet ID, top-up ID). It reads the lists of the account, one
        request for 100 objects, instead of asking for each paid top-up."""
        try:
            found = await self.gateway.list_reversals(created_since=utcnow() - created_within)
        except (ProviderUnavailable, ProviderRejected) as exc:
            log.warning("refunds and disputes not readable: %s", exc)
            raise ProviderUnavailableError() from exc
        async with self.db.sessionmaker() as session:  # routing only, no locks
            return [(reversal, await topup_of_intent(session, reversal.intent_id)) for reversal in found]

    async def reconcile_pending(self, older_than: timedelta, batch: int = 100) -> list[tuple[uuid.UUID, str]]:
        """Check every pending top-up older than `older_than`, oldest first, in pages of `batch`.

        All pages, not only the first: an abandoned top-up stays pending forever, so the oldest page
        never empties and would hide newer top-ups whose success webhook was lost. For the same reason
        a wallet that is locked for too long is skipped: the next run starts with the same top-up."""
        stmt = (
            select(Topup.created_at, Topup.id)
            .where(Topup.status == "pending", Topup.created_at <= utcnow() - older_than)
            .order_by(Topup.created_at, Topup.id)
            .limit(batch)
        )
        results: list[tuple[uuid.UUID, str]] = []
        page_stmt = stmt
        while True:
            async with self.db.sessionmaker() as session:
                page = (await session.execute(page_stmt)).all()
            answered = False
            for _, topup_id in page:
                try:
                    results.append((topup_id, (await self.reconcile(topup_id)).status))
                    answered = True
                except ProviderUnavailableError:
                    results.append((topup_id, "provider_unavailable"))
                except DatabaseBusy as exc:
                    log.warning("reconcile skipped topup_id=%s: %s", topup_id, exc)
                    results.append((topup_id, "database_busy"))
                    answered = True  # Stripe did answer, its answer could not be stored
            # A page without a single answer means Stripe is down: leave the rest to the next run.
            if len(page) < batch or not answered:
                return results
            page_stmt = stmt.where(tuple_(Topup.created_at, Topup.id) > tuple_(*page[-1]))

    async def _sync(self, topup: Topup, *, first_attempt: bool = False) -> tuple[Topup, IntentSnapshot | None]:
        """Bring a pending top-up in line with Stripe: create (same key) or fetch its
        PaymentIntent outside any transaction, then apply the state."""
        unbound = topup.stripe_payment_intent_id is None
        if unbound:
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
        if outcome == "mismatch":
            # Not the payment we asked for: its secret must never reach the client. If the top-up is
            # unbound, the customer has no way to pay it, so it ends here instead of staying `pending`
            # until the key window closes. A bound one stays pending for manual review.
            return await self._fail_if_unbound(topup, "provider_mismatch"), None
        if unbound and not first_attempt and topup.status == "pending":
            # Stripe answers a repeated create with its saved first response, so `intent` may be older
            # than a payment. It was good enough to bind the ID; now read the current state by that ID.
            return await self._sync(topup)
        return topup, intent

    async def _fail_if_unbound(self, topup: Topup, failure_code: str) -> Topup:
        """Close a top-up that has no PaymentIntent. "Unbound" normally proves "unpaid", because the
        secret is issued only after binding. A recorded success event (always a mismatch here: a
        matching one would have bound the top-up) disproves it, so the top-up stays pending."""

        async def tx(session: AsyncSession) -> Topup:
            await lock_wallet(session, operation="topup_fail", wallet_id=topup.wallet_id)
            locked = await lock_topup(session, topup.wallet_id, topup.id)
            if locked.status != "pending" or locked.stripe_payment_intent_id is not None:
                return locked
            stmt = select(StripeEvent.intent_id).where(
                StripeEvent.topup_id == locked.id, StripeEvent.event_type == "payment_intent.succeeded"
            )
            paid_intent = (await session.execute(stmt.limit(1))).scalar_one_or_none()
            if paid_intent is not None:
                log.error("top-up needs manual review, not closed as %s: topup_id=%s was paid through intent_id=%s",
                          failure_code, locked.id, paid_intent)
                return locked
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
        if event_type not in HANDLED_EVENTS and event_type not in REVERSAL_EVENTS:
            return "unhandled"
        version = event.get("api_version")
        if version and not sends_refund_events(str(version)):
            log.error("event_id=%s has the API version %s: Stripe sends no refund.* events for card payments before %s, "
                      "so refunds are found only by reconcile", event.get("id"), version, REFUND_EVENTS_SINCE)
        ref = EventRef(id=str(event.get("id", "")), type=event_type)
        obj = (event.get("data") or {}).get("object") or {}
        if event_type in REVERSAL_EVENTS:
            return await self._handle_reversal(ref, obj, livemode=bool(event.get("livemode")))
        try:
            intent = IntentSnapshot.from_object(obj)
        except (KeyError, TypeError, ValueError):
            await self._record_unroutable(ref, str(obj.get("id", "")), None, "malformed payment_intent object")
            return "mismatch"

        topup_id = _uuid(intent.metadata.get("topup_id"))
        async with self.db.sessionmaker() as session:  # routing only, no locks
            wallet_id = await wallet_id_of_topup(session, topup_id) if topup_id else None
            if wallet_id is None:
                target = await topup_of_intent(session, intent.id)
                if target is not None:
                    wallet_id, topup_id = target
        if wallet_id is None or topup_id is None:
            await self._record_unroutable(ref, intent.id, topup_id, "unknown top-up")
            return "mismatch"
        _, outcome = await self.apply_intent(wallet_id, topup_id, intent, ref)
        return outcome

    async def _handle_reversal(self, ref: EventRef, obj: dict[str, Any], *, livemode: bool) -> str:
        """The top-up is found by the PaymentIntent only: `metadata` of a refund or dispute is its own.
        A paid top-up always has the ID, because the secret is issued only after binding."""
        try:
            reversal = ReversalSnapshot.from_object({**obj, "livemode": livemode or bool(obj.get("livemode"))})
        except (KeyError, TypeError, ValueError):
            await self._record_unroutable(ref, str(obj.get("payment_intent") or ""), None, "malformed refund or dispute")
            return "mismatch"
        async with self.db.sessionmaker() as session:  # routing only, no locks
            target = await topup_of_intent(session, reversal.intent_id)
        if target is None:
            await self._record_unroutable(ref, reversal.intent_id, None, f"{reversal.kind} {reversal.id} of an unknown payment")
            return "mismatch"
        _, outcome = await self.apply_reversal(*target, reversal, ref)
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

    # --- the one transition function for each kind of object ------------------------------

    async def apply_intent(
        self, wallet_id: uuid.UUID, topup_id: uuid.UUID, intent: IntentSnapshot, event: EventRef | None = None
    ) -> tuple[Topup, str]:
        async def transition(session: AsyncSession, wallet: Wallet, topup: Topup) -> tuple[str, str | None]:
            return await self._transition(session, wallet, topup, intent, event)

        return await self._apply("topup_apply", wallet_id, topup_id, intent.id, transition, event)

    async def apply_reversal(
        self, wallet_id: uuid.UUID, topup_id: uuid.UUID, reversal: ReversalSnapshot, event: EventRef | None = None
    ) -> tuple[Topup, str]:
        async def transition(session: AsyncSession, wallet: Wallet, topup: Topup) -> tuple[str, str | None]:
            return await record_reversal(session, wallet, topup, reversal, current=event is None)

        return await self._apply("topup_reversal", wallet_id, topup_id, reversal.intent_id, transition, event)

    async def _apply(
        self, operation: str, wallet_id: uuid.UUID, topup_id: uuid.UUID, intent_id: str,
        transition: Transition, event: EventRef | None,
    ) -> tuple[Topup, str]:
        async def tx(session: AsyncSession) -> tuple[Topup, str]:
            wallet = await lock_wallet(session, operation=operation, wallet_id=wallet_id)
            topup = await lock_topup(session, wallet_id, topup_id)
            if event is not None and await session.get(StripeEvent, event.id) is not None:
                return topup, "duplicate"
            debt = wallet.debt_cents
            outcome, detail = await transition(session, wallet, topup)
            if wallet.debt_cents > debt:
                log.warning("wallet in debt wallet_id=%s debt_cents=%s after refunds and disputes of topup_id=%s",
                            wallet.id, wallet.debt_cents, topup.id)
            if event is not None:
                session.add(
                    StripeEvent(event_id=event.id, event_type=event.type, intent_id=intent_id, topup_id=topup.id,
                                outcome=outcome, detail=detail)
                )
            if outcome == "mismatch":
                if event is not None and topup.status == "pending":
                    # Change the row, not only lock it. Above READ COMMITTED a transaction that waited for
                    # our locks keeps its older snapshot and would miss the event; a changed row makes
                    # PostgreSQL re-run it (`_fail_if_unbound` decides by the recorded events).
                    _touch(topup)
                log.error("stripe mismatch topup_id=%s intent_id=%s event_id=%s: %s",
                          topup.id, intent_id, event.id if event else None, detail)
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
        self, session: AsyncSession, wallet: Wallet, topup: Topup, intent: IntentSnapshot, event: EventRef | None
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
            # A refund or dispute may have arrived before the success.
            await settle(session, wallet, topup, await lock_reversals(session, topup))
            return "applied", None

        if intent.status == "canceled":
            topup.status = "failed"
            topup.failure_code = intent.cancellation_reason or "canceled"
            _touch(topup)
            return "applied", None

        # Still in progress: waiting for a card, 3-D Secure, confirmation or `processing`.
        # `created` describes the intent before any payment attempt; arriving late, it must not erase
        # the reason of a decline.
        is_created_event = event is not None and event.type == "payment_intent.created"
        if not is_created_event and intent.last_payment_error_code != topup.failure_code:
            topup.failure_code = intent.last_payment_error_code
            changed = True
        if changed:
            _touch(topup)
            return "applied", None
        return "ignored", None
