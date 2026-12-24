"""The only write path to ledger_entries. Must be called with the wallet row locked."""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import LedgerEntry, Wallet


async def append_entry(
    session: AsyncSession,
    wallet: Wallet,
    *,
    kind: str,
    delta_cents: int,
    order_id: uuid.UUID | None = None,
    topup_id: uuid.UUID | None = None,
    reversal_id: str | None = None,
) -> int:
    """Number the entry last_seq + 1, insert it and apply its delta to the stored balance.

    The sum of all entries is balance - debt, and one of the two is always zero. Only a `reversal`
    (money that Stripe has already taken back) may go below zero; anything that comes in pays the
    debt first.

    Flushed immediately: rows that reference the entry (order_commands.effect_seq) come later,
    and a unique-index conflict surfaces here, aborting the whole transaction."""
    total = wallet.balance_cents - wallet.debt_cents + delta_cents
    if total < 0 and delta_cents < 0 and kind != "reversal":
        raise AssertionError("ledger entry would make the balance negative")
    seq = wallet.last_seq + 1
    session.add(
        LedgerEntry(
            wallet_id=wallet.id, seq=seq, kind=kind, delta_cents=delta_cents,
            order_id=order_id, topup_id=topup_id, reversal_id=reversal_id,
        )
    )
    wallet.last_seq = seq
    wallet.balance_cents = max(total, 0)
    wallet.debt_cents = max(-total, 0)
    await session.flush()
    return seq


async def entry_seq(session: AsyncSession, wallet_id: uuid.UUID, *, kind: str, order_id: uuid.UUID) -> int | None:
    stmt = select(LedgerEntry.seq).where(
        LedgerEntry.wallet_id == wallet_id, LedgerEntry.kind == kind, LedgerEntry.order_id == order_id
    )
    return (await session.execute(stmt)).scalar_one_or_none()
