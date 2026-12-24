"""Refunds and disputes made at Stripe (docs/architecture.md, section 4).

A refund or dispute is one row in `topup_reversals`. Its state only moves to the right in
REVERSAL_STATES, and the amount to take from the wallet is computed from all rows of the top-up, so
repeated, late and reordered events end in the same place. Must be called with the wallet and the
top-up locked.
"""

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import REVERSAL_STATES, Topup, TopupReversal, Wallet
from app.payments.gateway import ReversalSnapshot
from app.services.ledger import append_entry
from app.services.locking import lock_reversals
from app.services.pages import utcnow

# `prevented` is left out on purpose: Stripe does not document where the money of such a dispute is.
# It ends as a mismatch, like every status that Stripe may add later.
STATE_BY_STATUS = {
    "refund": {
        "pending": "pending",
        "requires_action": "pending",
        "succeeded": "taken",
        "failed": "returned",
        "canceled": "returned",
    },
    "dispute": {
        "warning_needs_response": "watching",
        "warning_under_review": "watching",
        "warning_closed": "watching",
        "needs_response": "pending",
        "under_review": "pending",
        "appeal_needs_response": "pending",
        "appeal_under_review": "pending",
        "lost": "taken",
        "won": "returned",
    },
}


async def record_reversal(
    session: AsyncSession, wallet: Wallet, topup: Topup, reversal: ReversalSnapshot, *, current: bool = False
) -> tuple[str, str]:
    """Store the refund or dispute and move the money. Returns (outcome, detail).

    `current`: the state was just read from Stripe. The state in an event can be late."""
    seen = f"{reversal.kind} {reversal.id} {reversal.status} {reversal.amount} {reversal.currency}"
    state = STATE_BY_STATUS[reversal.kind].get(reversal.status)
    if state is None:
        return "mismatch", f"{seen}: unknown status"
    if reversal.livemode:
        return "mismatch", f"{seen}: livemode in a test-mode service"
    if reversal.currency != "usd" or reversal.amount <= 0:
        return "mismatch", f"{seen}: not an amount in usd"
    if topup.status == "failed":
        return "mismatch", f"{seen}: the top-up failed and was never credited"

    rows = await lock_reversals(session, topup)
    row = next((r for r in rows if r.id == reversal.id), None)
    now = utcnow()
    if row is None:
        row = TopupReversal(
            id=reversal.id, wallet_id=topup.wallet_id, topup_id=topup.id, kind=reversal.kind,
            amount_cents=reversal.amount, state=state, taken_cents=0, created_at=now, updated_at=now,
        )
        session.add(row)
        await session.flush()  # ledger entries refer to it
        rows.append(row)
    else:
        step = REVERSAL_STATES.index(state) - REVERSAL_STATES.index(row.state)
        if step == 0 and reversal.amount != row.amount_cents:
            return "mismatch", f"{seen}: recorded with {row.amount_cents}"
        if step < 0 and current and row.state == "returned":
            # For example a dispute that is lost after it was won. The money is not taken a second time
            # without a person: the read may also be older than an event that arrived in the meantime.
            return "mismatch", f"{seen}: recorded as returned, the wallet has the money"
        if step <= 0:
            # Nothing new, but the money can still be missing: an older version of the service credits a
            # top-up without looking at its refunds.
            return ("applied" if await settle(session, wallet, topup, rows) else "ignored"), seen
        row.state, row.amount_cents, row.updated_at = state, reversal.amount, now
    # Always change the top-up row, also when no money moves. Above READ COMMITTED a transaction that
    # waited for our locks keeps its older snapshot and would credit the top-up without seeing this
    # reversal; a changed row makes PostgreSQL re-run it.
    topup.updated_at = now
    await settle(session, wallet, topup, rows)
    return "applied", seen


async def settle(session: AsyncSession, wallet: Wallet, topup: Topup, rows: list[TopupReversal]) -> bool:
    """Bring the ledger in line with the rows: together they take at most the amount of the top-up,
    older rows first. A top-up that is not credited yet has nothing to take. True if money moved."""
    if topup.status != "succeeded":
        return False
    left = topup.amount_cents
    changes: list[tuple[int, str]] = []
    for row in rows:
        due = min(row.amount_cents, left) if row.state in ("pending", "taken") else 0
        left -= due
        if due != row.taken_cents:
            changes.append((row.taken_cents - due, row.id))
            row.taken_cents = due
    topup.reversed_cents = topup.amount_cents - left
    # Returns first, so that one reversal replacing another does not pass through a debt.
    for delta, reversal_id in sorted(changes, reverse=True):
        await append_entry(
            session, wallet, kind="reversal" if delta < 0 else "reversal_return", delta_cents=delta,
            topup_id=topup.id, reversal_id=reversal_id,
        )
    return bool(changes)
