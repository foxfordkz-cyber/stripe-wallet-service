"""Migrations 0002 and 0003 on a database that already holds money: up, down and up again."""

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.db import sqlstate
from tests.conftest import ROOT
from tests.support.safety import check_disposable


@pytest.fixture
async def scratch(database_url: str) -> AsyncIterator[AsyncEngine]:
    """A second disposable database, next to the main test one, without any migration applied."""
    main = make_url(database_url)
    name = (main.database or "").removesuffix("_test") + "_migrations_test"
    url = check_disposable(
        main.set(database=name).render_as_string(hide_password=False),
        app_url=os.environ.get("DATABASE_URL"),
        allow_host=os.environ.get("TEST_DATABASE_ALLOW_HOST"),
    )
    admin = create_async_engine(main.set(database="postgres"), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    engine = create_async_engine(url, poolclass=NullPool)
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    yield engine
    await engine.dispose()
    async with admin.connect() as conn:
        await conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
    await admin.dispose()


async def alembic(engine: AsyncEngine, *args: str) -> None:
    env = {**os.environ, "DATABASE_URL": engine.url.render_as_string(hide_password=False)}
    result = await asyncio.to_thread(
        subprocess.run, [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, f"alembic {args} failed:\n{result.stderr}"


async def refusal(engine: AsyncEngine, statement: str) -> str | None:
    """SQLSTATE that refused the statement, or None if it was allowed. Always rolled back."""
    async with engine.connect() as conn:
        try:
            await conn.execute(text(statement))
        except DBAPIError as exc:
            return sqlstate(exc)
    return None


async def ledger(engine: AsyncEngine) -> list[tuple]:
    async with engine.connect() as conn:
        return [tuple(r) for r in await conn.execute(text("SELECT * FROM ledger_entries ORDER BY wallet_id, seq"))]


async def test_truncate_trigger_goes_up_and_down_over_existing_rows(scratch: AsyncEngine) -> None:
    truncate, update = "TRUNCATE ledger_entries CASCADE", "UPDATE ledger_entries SET delta_cents = 1"
    await alembic(scratch, "upgrade", "0001")
    async with scratch.begin() as conn:
        wallet = await conn.scalar(
            text("INSERT INTO wallets (owner_id, balance_cents, last_seq) VALUES ('alice', 1000, 1) RETURNING id"))
        topup = await conn.scalar(
            text("INSERT INTO topups (wallet_id, amount_cents, status, create_key, stripe_payment_intent_id) "
                 "VALUES (:w, 1000, 'succeeded', 'k', 'pi_1') RETURNING id"), {"w": wallet})
        await conn.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) VALUES (:w, 1, 'topup', 1000, :t)"),
            {"w": wallet, "t": topup})
    rows = await ledger(scratch)
    assert len(rows) == 1
    assert (await refusal(scratch, truncate), await refusal(scratch, update)) == (None, "23001")

    await alembic(scratch, "upgrade", "0002")
    assert (await refusal(scratch, truncate), await refusal(scratch, update)) == ("23001", "23001")
    assert await ledger(scratch) == rows

    await alembic(scratch, "downgrade", "0001")  # removes its own trigger only
    assert (await refusal(scratch, truncate), await refusal(scratch, update)) == (None, "23001")
    assert await ledger(scratch) == rows

    await alembic(scratch, "upgrade", "0002")
    assert await refusal(scratch, truncate) == "23001"
    assert await ledger(scratch) == rows

    await alembic(scratch, "downgrade", "base")
    async with scratch.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('ledger_entries')")) is None


async def test_reversals_migration_keeps_rows_and_refuses_to_forget_reversals(scratch: AsyncEngine) -> None:
    await alembic(scratch, "upgrade", "0002")
    async with scratch.begin() as conn:
        wallet = await conn.scalar(
            text("INSERT INTO wallets (owner_id, balance_cents, last_seq) VALUES ('alice', 1000, 1) RETURNING id"))
        topup = await conn.scalar(
            text("INSERT INTO topups (wallet_id, amount_cents, status, create_key, stripe_payment_intent_id) "
                 "VALUES (:w, 1000, 'succeeded', 'k', 'pi_1') RETURNING id"), {"w": wallet})
        await conn.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) VALUES (:w, 1, 'topup', 1000, :t)"),
            {"w": wallet, "t": topup})
    rows = await ledger(scratch)

    await alembic(scratch, "upgrade", "0003")
    assert await ledger(scratch) == [(*row, None) for row in rows]
    async with scratch.connect() as conn:
        assert (await conn.execute(text("SELECT balance_cents, debt_cents FROM wallets"))).one() == (1000, 0)
        assert await conn.scalar(text("SELECT reversed_cents FROM topups")) == 0
    await alembic(scratch, "downgrade", "0002")
    assert await ledger(scratch) == rows
    await alembic(scratch, "upgrade", "0003")
    assert await refusal(scratch, "TRUNCATE ledger_entries CASCADE") == "23001"  # the triggers are still there

    # With a refund in the ledger there is no way back that keeps the history, so the downgrade fails.
    async with scratch.begin() as conn:
        await conn.execute(
            text("INSERT INTO topup_reversals (id, wallet_id, topup_id, kind, amount_cents, state, taken_cents) "
                 "VALUES ('re_1', :w, :t, 'refund', 400, 'taken', 400)"), {"w": wallet, "t": topup})
        await conn.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id, reversal_id) "
                 "VALUES (:w, 2, 'reversal', -400, :t, 're_1')"), {"w": wallet, "t": topup})
    with pytest.raises(AssertionError, match="ck_ledger_entries_kind_source_sign"):
        await alembic(scratch, "downgrade", "0002")
    assert len(await ledger(scratch)) == 2
