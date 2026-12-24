"""The single lock order (docs/architecture.md, section 3):

1. the wallet row, 2. one order or one top-up row of that wallet, 3. the reversals of that top-up,
4. the command/event row.

Every write path takes its locks through these helpers. `populate_existing` makes the ORM
return the row as it is after the lock wait, not a version cached earlier in the session.
"""

import uuid
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import NotFound
from app.models import Order, Topup, TopupReversal, Wallet

# Test-only synchronisation point, called right after the wallet lock is taken.
# Arguments: the session holding the lock, wallet id and the operation name ("pay", "cancel", ...).
WalletLockHook = Callable[[AsyncSession, uuid.UUID, str], Awaitable[None]]
_after_wallet_lock: WalletLockHook | None = None


def set_after_wallet_lock_hook(hook: WalletLockHook | None) -> None:
    global _after_wallet_lock
    _after_wallet_lock = hook


async def _locked(session: AsyncSession, stmt):  # type: ignore[no-untyped-def]
    result = await session.execute(stmt.with_for_update().execution_options(populate_existing=True))
    return result.scalar_one_or_none()


async def lock_wallet(session: AsyncSession, *, operation: str, wallet_id: uuid.UUID | None = None,
                      owner_id: str | None = None) -> Wallet:
    stmt = select(Wallet)
    stmt = stmt.where(Wallet.id == wallet_id) if wallet_id is not None else stmt.where(Wallet.owner_id == owner_id)
    wallet = await _locked(session, stmt)
    if wallet is None:
        raise NotFound("wallet not found", code="wallet_not_found")
    if _after_wallet_lock is not None:
        await _after_wallet_lock(session, wallet.id, operation)
    return wallet


async def lock_order(session: AsyncSession, wallet_id: uuid.UUID, order_id: uuid.UUID) -> Order:
    order = await _locked(session, select(Order).where(Order.wallet_id == wallet_id, Order.id == order_id))
    if order is None:
        raise NotFound("order not found", code="order_not_found")
    return order


async def lock_order_by_key(session: AsyncSession, wallet_id: uuid.UUID, create_key: str) -> Order | None:
    return await _locked(session, select(Order).where(Order.wallet_id == wallet_id, Order.create_key == create_key))


async def lock_topup(session: AsyncSession, wallet_id: uuid.UUID, topup_id: uuid.UUID) -> Topup:
    topup = await _locked(session, select(Topup).where(Topup.wallet_id == wallet_id, Topup.id == topup_id))
    if topup is None:
        raise NotFound("top-up not found", code="topup_not_found")
    return topup


async def lock_topup_by_key(session: AsyncSession, wallet_id: uuid.UUID, create_key: str) -> Topup | None:
    return await _locked(session, select(Topup).where(Topup.wallet_id == wallet_id, Topup.create_key == create_key))


async def lock_reversals(session: AsyncSession, topup: Topup) -> list[TopupReversal]:
    """Refunds and disputes of a locked top-up, oldest first."""
    stmt = (
        select(TopupReversal)
        .where(TopupReversal.wallet_id == topup.wallet_id, TopupReversal.topup_id == topup.id)
        .order_by(TopupReversal.created_at, TopupReversal.id)
    )
    result = await session.execute(stmt.with_for_update().execution_options(populate_existing=True))
    return list(result.scalars())


# --- unlocked lookups, used only to route to the right wallet before locking ------------


async def wallet_of_owner(session: AsyncSession, owner_id: str) -> Wallet:
    wallet = (await session.execute(select(Wallet).where(Wallet.owner_id == owner_id))).scalar_one_or_none()
    if wallet is None:
        raise NotFound("wallet not found", code="wallet_not_found")
    return wallet


async def wallet_id_of_order(session: AsyncSession, order_id: uuid.UUID) -> uuid.UUID | None:
    return (await session.execute(select(Order.wallet_id).where(Order.id == order_id))).scalar_one_or_none()


async def wallet_id_of_topup(session: AsyncSession, topup_id: uuid.UUID) -> uuid.UUID | None:
    return (await session.execute(select(Topup.wallet_id).where(Topup.id == topup_id))).scalar_one_or_none()


async def topup_of_intent(session: AsyncSession, intent_id: str) -> tuple[uuid.UUID, uuid.UUID] | None:
    """(wallet id, top-up id) of a bound PaymentIntent."""
    stmt = select(Topup.wallet_id, Topup.id).where(Topup.stripe_payment_intent_id == intent_id)
    row = (await session.execute(stmt)).one_or_none()
    return (row[0], row[1]) if row is not None else None
