"""Operational commands.

python -m app.cli reconcile --older-than 15m    # reconcile pending top-ups (cron-friendly)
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
from app.models import Wallet
from app.payments.stripe_gateway import StripeGateway
from app.services.topups import TopupService

_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def duration(value: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([smhd])", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("use a number with s/m/h/d, e.g. 15m")
    return timedelta(**{_UNITS[match.group(2)]: int(match.group(1))})


async def reconcile(older_than: timedelta) -> int:
    settings = get_settings()
    db, gateway = Database(settings), StripeGateway(settings)
    try:
        results = await TopupService(db, gateway, settings).reconcile_pending(older_than)
    finally:
        await gateway.aclose()
        await db.dispose()
    for topup_id, status in results:
        print(f"{topup_id} {status}")
    print(f"reconciled {len(results)} pending top-up(s)", file=sys.stderr)
    return 1 if any(status == "provider_unavailable" for _, status in results) else 0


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
    rec = sub.add_parser("reconcile", help="reconcile pending top-ups with Stripe")
    rec.add_argument("--older-than", type=duration, default=timedelta(minutes=15))
    cw = sub.add_parser("create-wallet", help="create the wallet of an owner (idempotent)")
    cw.add_argument("--owner", required=True)
    tok = sub.add_parser("issue-token", help="print a customer token (development)")
    tok.add_argument("--owner", required=True)
    tok.add_argument("--ttl", type=duration, default=timedelta(hours=1))
    args = parser.parse_args(argv)

    if args.command == "reconcile":
        return asyncio.run(reconcile(args.older_than))
    if args.command == "create-wallet":
        return asyncio.run(create_wallet(args.owner))
    print(issue_token(get_settings(), args.owner, args.ttl))
    return 0


if __name__ == "__main__":
    sys.exit(main())
