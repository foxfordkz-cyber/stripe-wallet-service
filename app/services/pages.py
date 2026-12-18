"""Keyset pagination, newest first. Lists use (created_at, id); the ledger uses seq."""

import base64
import binascii
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import InvalidRequest
from app.models import LedgerEntry

_BIGINT_MAX = 2**63 - 1


def utcnow() -> datetime:
    return datetime.now(UTC)


def _encode(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise InvalidRequest("invalid cursor", code="invalid_cursor") from None


async def page_by_created(
    session: AsyncSession, model: Any, wallet_id: uuid.UUID, cursor: str | None, limit: int
) -> tuple[list[Any], str | None]:
    stmt = select(model).where(model.wallet_id == wallet_id)
    if cursor:
        try:
            created_raw, id_raw = _decode(cursor).split("|", 1)
            created = datetime.fromisoformat(created_raw)
            if created.tzinfo is None:
                raise ValueError("cursor time has no offset")
            # Normalising to UTC rejects edge values (e.g. 9999-12-31T23:59-14:00) that the
            # database driver could not encode.
            key = (created.astimezone(UTC), uuid.UUID(id_raw))
        except (ValueError, OverflowError):
            raise InvalidRequest("invalid cursor", code="invalid_cursor") from None
        stmt = stmt.where(tuple_(model.created_at, model.id) < tuple_(*key))
    stmt = stmt.order_by(model.created_at.desc(), model.id.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    if len(rows) <= limit:
        return rows, None
    last = rows[limit - 1]
    return rows[:limit], _encode(f"{last.created_at.isoformat()}|{last.id}")


async def page_entries(
    session: AsyncSession, wallet_id: uuid.UUID, cursor: str | None, limit: int
) -> tuple[list[LedgerEntry], str | None]:
    stmt = select(LedgerEntry).where(LedgerEntry.wallet_id == wallet_id)
    if cursor:
        try:
            before = int(_decode(cursor))
            if not 0 < before <= _BIGINT_MAX:
                raise ValueError("seq out of range")
        except ValueError:
            raise InvalidRequest("invalid cursor", code="invalid_cursor") from None
        stmt = stmt.where(LedgerEntry.seq < before)
    stmt = stmt.order_by(LedgerEntry.seq.desc()).limit(limit + 1)
    rows = list((await session.execute(stmt)).scalars())
    if len(rows) <= limit:
        return rows, None
    return rows[:limit], _encode(str(rows[limit - 1].seq))
