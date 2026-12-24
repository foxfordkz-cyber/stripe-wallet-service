"""Operational commands.

python -m app.cli reconcile --older-than 15m    # settles pending top-ups, only reports refunds and disputes
python -m app.cli reconcile --older-than 15m --apply-reversals    # the line for cron: also applies them
python -m app.cli create-wallet --owner alice   # wallets are pre-created (idempotent)
python -m app.cli issue-token --owner alice     # dev helper: HS256 customer token
"""

import argparse
import asyncio
import re
import sys
from datetime import timedelta

from sqlalchemy.dialects.postgresql import insert

from app.auth import issue_token
from app.config import get_settings
from app.db import Database
from app.errors import ProviderUnavailableError
from app.models import Wallet
from app.payments.gateway import REFUND_EVENTS_SINCE, ProviderRejected, ProviderUnavailable
from app.payments.stripe_gateway import StripeGateway
from app.services.topups import TopupService

# Outcomes of something that this run could not finish.
UNFINISHED = frozenset({"provider_unavailable", "database_busy"})
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def duration(value: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([smhd])", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("use a number with s/m/h/d, e.g. 15m")
    return timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})


async def report_reversals(topups: TopupService, within: timedelta) -> list[tuple[str, str]]:
    """The same list without a change in the database. A debt cannot be written off, so somebody has to
    read this before old refunds and disputes are applied for the first time."""
    lines = []
    for p in await topups.preview_reversals(within):
        outcome = "would_apply" if p.outcome == "applied" else p.outcome
        if outcome != "ignored":
            outcome += f" {p.reversal.kind}={p.reversal.amount}"
        if p.outcome == "applied":
            outcome += f" topup={p.topup_id} wallet={p.wallet_id} balance={p.balance_cents} debt={p.debt_cents}"
        lines.append((p.reversal.id, outcome))
    return lines


async def check_webhook_endpoints(gateway: StripeGateway) -> None:
    try:
        for endpoint_id, version in await gateway.endpoints_without_refunds():
            print(f"webhook endpoint {endpoint_id} has the API version {version or 'of the account'}: Stripe sends "
                  f"refund.* events for card payments only since {REFUND_EVENTS_SINCE}", file=sys.stderr)
    except (ProviderUnavailable, ProviderRejected) as exc:
        print(f"webhook endpoints not readable: {exc}", file=sys.stderr)


async def reconcile(older_than: timedelta, reversals_within: timedelta, may_apply_reversals: bool) -> int:
    settings = get_settings()
    db, gateway = Database(settings), StripeGateway(settings)
    reversals: list[tuple[str, str]] | None = None
    try:
        topups = TopupService(db, gateway, settings)
        results = await topups.reconcile_pending(older_than)
        try:
            if may_apply_reversals:
                reversals = await topups.reconcile_reversals(reversals_within)
            else:
                reversals = await report_reversals(topups, reversals_within)
        except ProviderUnavailableError:
            print("refunds and disputes: provider_unavailable", file=sys.stderr)
        await check_webhook_endpoints(gateway)
    finally:
        await gateway.aclose()
        await db.dispose()
    for topup_id, status in results:
        print(f"{topup_id} {status}")
    for stripe_id, outcome in reversals or []:
        if outcome != "ignored":  # ignored: the wallet already has it
            print(f"{stripe_id} {outcome}")
    print(f"reconciled {len(results)} pending top-up(s), {len(reversals or [])} refund(s) and dispute(s)", file=sys.stderr)
    if not may_apply_reversals:
        print("refunds and disputes were only reported; --apply-reversals applies them", file=sys.stderr)
    outcomes = [outcome.split()[0] for _, outcome in [*results, *(reversals or [])]]
    return 1 if reversals is None or UNFINISHED.intersection(outcomes) else 0


async def create_wallet(owner_id: str) -> int:
    db = Database(get_settings())
    try:
        async def tx(session):  # type: ignore[no-untyped-def]
            await session.execute(insert(Wallet).values(owner_id=owner_id).on_conflict_do_nothing(index_elements=["owner_id"]))
            return (await session.execute(Wallet.__table__.select().where(Wallet.owner_id == owner_id))).one()

        row = await db.run_transaction(tx)
    finally:
        await db.dispose()
    print(row.id)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("reconcile", help="reconcile pending top-ups, refunds and disputes with Stripe")
    rec.add_argument("--older-than", type=duration, default=timedelta(minutes=15))
    # A dispute is usually decided 2 to 3 months after it opens, a refund can fail after 30 days.
    rec.add_argument("--reversals-within", type=duration, default=timedelta(days=120),
                     help="check refunds and disputes created at Stripe within this time")
    rec.add_argument("--apply-reversals", action="store_true",
                     help="change the wallets; without it refunds and disputes are only printed")
    cw = sub.add_parser("create-wallet", help="create the wallet of an owner (idempotent)")
    cw.add_argument("--owner", required=True)
    tok = sub.add_parser("issue-token", help="print a customer token (development)")
    tok.add_argument("--owner", required=True)
    tok.add_argument("--ttl", type=duration, default=timedelta(hours=1))
    args = parser.parse_args(argv)

    if args.command == "reconcile":
        return asyncio.run(reconcile(args.older_than, args.reversals_within, args.apply_reversals))
    if args.command == "create-wallet":
        return asyncio.run(create_wallet(args.owner))
    print(issue_token(get_settings(), args.owner, args.ttl))
    return 0


if __name__ == "__main__":
    sys.exit(main())
