"""Order state machine (docs/architecture.md, section 2).

created --pay (enough money)--> paid --cancel--> cancelled
                                   +--fulfill--> fulfilled

A wallet with a debt cannot pay: its balance is zero, and the refusal is `wallet_in_debt`.

pay/cancel results are stored per (wallet, action, Idempotency-Key) in the same transaction as
their effect, so a repeated key replays the original HTTP status, result code and entry number.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.catalog import price_of
from app.db import Database
from app.errors import IdempotencyConflict, NotFound
from app.models import LedgerEntry, Order, OrderCommand, Wallet
from app.services.ledger import append_entry, entry_seq
from app.services.locking import (
    lock_order,
    lock_order_by_key,
    lock_wallet,
    wallet_id_of_order,
    wallet_of_owner,
)
from app.services.pages import page_by_created, utcnow


@dataclass(frozen=True)
class CommandOutcome:
    http_status: int
    result_code: str
    effect_seq: int | None
    order: Order
    wallet: Wallet


@dataclass(frozen=True)
class OrderSnapshot:
    order: Order
    entries: list[LedgerEntry]
    wallet: Wallet


Effect = tuple[int, str, int | None]  # http status, result code, ledger seq


def _advance(order: Order, status: str) -> None:
    order.status = status
    order.version += 1
    order.updated_at = utcnow()


class OrderService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # --- commands -----------------------------------------------------------------------

    async def create(self, owner_id: str, sku: str, key: str) -> tuple[bool, Order]:
        price = price_of(sku)

        async def tx(session: AsyncSession) -> tuple[bool, Order]:
            wallet = await lock_wallet(session, operation="order_create", owner_id=owner_id)
            existing = await lock_order_by_key(session, wallet.id, key)
            if existing is not None:
                if existing.sku != sku:
                    raise IdempotencyConflict()
                return False, existing
            now = utcnow()
            order = Order(
                id=uuid.uuid4(), wallet_id=wallet.id, sku=sku, amount_cents=price, status="created",
                version=1, create_key=key, created_at=now, updated_at=now,
            )
            session.add(order)
            await session.flush()
            return True, order

        return await self.db.run_transaction(tx)

    async def pay(self, owner_id: str, order_id: uuid.UUID, key: str) -> CommandOutcome:
        return await self._command(owner_id, order_id, "pay", key)

    async def cancel(self, owner_id: str, order_id: uuid.UUID, key: str) -> CommandOutcome:
        return await self._command(owner_id, order_id, "cancel", key)

    async def _command(self, owner_id: str, order_id: uuid.UUID, action: str, key: str) -> CommandOutcome:
        async def tx(session: AsyncSession) -> CommandOutcome:
            wallet = await lock_wallet(session, operation=action, owner_id=owner_id)
            order = await lock_order(session, wallet.id, order_id)  # 404 before the key check
            stored = await session.get(OrderCommand, (wallet.id, action, key))
            if stored is not None:
                if stored.order_id != order.id:
                    raise IdempotencyConflict()
                return CommandOutcome(stored.http_status, stored.result_code, stored.effect_seq, order, wallet)

            effect = await (self._pay if action == "pay" else self._cancel)(session, wallet, order)
            status, code, seq = effect
            session.add(
                OrderCommand(
                    wallet_id=wallet.id, action=action, request_key=key, order_id=order.id,
                    http_status=status, result_code=code, effect_seq=seq,
                )
            )
            return CommandOutcome(status, code, seq, order, wallet)

        return await self.db.run_transaction(tx)

    @staticmethod
    async def _pay(session: AsyncSession, wallet: Wallet, order: Order) -> Effect:
        if order.status == "created":
            if wallet.debt_cents > 0:
                return 409, "wallet_in_debt", None
            if wallet.balance_cents < order.amount_cents:
                return 409, "insufficient_funds", None
            seq = await append_entry(session, wallet, kind="debit", delta_cents=-order.amount_cents, order_id=order.id)
            _advance(order, "paid")
            return 200, "paid", seq
        if order.status in ("paid", "fulfilled"):
            return 200, "already_paid", await entry_seq(session, wallet.id, kind="debit", order_id=order.id)
        return 409, "order_cancelled", None

    @staticmethod
    async def _cancel(session: AsyncSession, wallet: Wallet, order: Order) -> Effect:
        if order.status == "paid":
            seq = await append_entry(session, wallet, kind="refund", delta_cents=order.amount_cents, order_id=order.id)
            _advance(order, "cancelled")
            return 200, "refunded", seq
        if order.status == "cancelled":
            return 200, "already_refunded", await entry_seq(session, wallet.id, kind="refund", order_id=order.id)
        if order.status == "fulfilled":
            return 409, "already_fulfilled", None
        return 409, "not_paid", None

    async def fulfill(self, order_id: uuid.UUID) -> CommandOutcome:
        async def tx(session: AsyncSession) -> CommandOutcome:
            wallet_id = await wallet_id_of_order(session, order_id)  # routing only, no lock
            if wallet_id is None:
                raise NotFound("order not found", code="order_not_found")
            wallet = await lock_wallet(session, operation="fulfill", wallet_id=wallet_id)
            order = await lock_order(session, wallet.id, order_id)
            if order.status == "paid":
                _advance(order, "fulfilled")
                return CommandOutcome(200, "fulfilled", None, order, wallet)
            if order.status == "fulfilled":
                return CommandOutcome(200, "already_fulfilled", None, order, wallet)
            code = "not_paid" if order.status == "created" else "order_cancelled"
            return CommandOutcome(409, code, None, order, wallet)

        return await self.db.run_transaction(tx)

    # --- reads --------------------------------------------------------------------------

    async def get(self, owner_id: str, order_id: uuid.UUID) -> OrderSnapshot:
        async def read(session: AsyncSession) -> OrderSnapshot:
            wallet = await wallet_of_owner(session, owner_id)
            order = (
                await session.execute(select(Order).where(Order.wallet_id == wallet.id, Order.id == order_id))
            ).scalar_one_or_none()
            if order is None:
                raise NotFound("order not found", code="order_not_found")
            entries = (
                await session.execute(
                    select(LedgerEntry)
                    .where(LedgerEntry.wallet_id == wallet.id, LedgerEntry.order_id == order.id)
                    .order_by(LedgerEntry.seq)
                )
            ).scalars()
            return OrderSnapshot(order, list(entries), wallet)

        return await self.db.read_snapshot(read)

    async def list_page(self, owner_id: str, cursor: str | None, limit: int) -> tuple[list[Order], str | None]:
        async def read(session: AsyncSession) -> tuple[list[Order], str | None]:
            wallet = await wallet_of_owner(session, owner_id)
            return await page_by_created(session, Order, wallet.id, cursor, limit)

        return await self.db.read_snapshot(read)
