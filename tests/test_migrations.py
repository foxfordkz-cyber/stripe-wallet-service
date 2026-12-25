"""Migrations 0002 to 0006 on a database that already holds money: up, down and up again."""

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
        subprocess.run, [sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env, capture_output=True, text=True,
        timeout=60,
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


async def test_balance_triggers_go_up_and_down_over_existing_rows(scratch: AsyncEngine) -> None:
    forged = "UPDATE wallets SET balance_cents = 5000; SET CONSTRAINTS ALL IMMEDIATE"

    async def forge() -> str | None:
        async with scratch.connect() as conn:  # never committed
            try:
                for statement in forged.split(";"):
                    await conn.execute(text(statement))
            except DBAPIError as exc:
                return sqlstate(exc)
        return None

    await alembic(scratch, "upgrade", "0004")
    await paid_wallet(scratch)
    rows = await ledger(scratch)
    assert await forge() is None
    await alembic(scratch, "upgrade", "0005")
    assert await forge() == "23514"
    await alembic(scratch, "downgrade", "0004")
    assert await forge() is None
    await alembic(scratch, "upgrade", "0005")
    assert await forge() == "23514"
    assert await ledger(scratch) == rows


async def test_worker_queue_goes_up_and_down_and_touches_no_money(scratch: AsyncEngine) -> None:
    await alembic(scratch, "upgrade", "0005")
    ids = await paid_wallet(scratch)
    rows = await ledger(scratch)
    await alembic(scratch, "upgrade", "0006")
    async with scratch.begin() as conn:
        await conn.execute(
            text("INSERT INTO worker_tasks (key, kind, topup_id, gave_up_at) VALUES ('t', 'topup_pending', :t, now())"), ids)
    # A sweep that is given up, and a task that does not say for which top-up it is.
    for row in ("('s', 'sweep_pending', now())", "('x', 'topup_pending', NULL)"):
        assert await refusal(scratch, f"INSERT INTO worker_tasks (key, kind, gave_up_at) VALUES {row}") == "23514"
    await alembic(scratch, "downgrade", "0005")
    async with scratch.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('worker_tasks')")) is None
    await alembic(scratch, "upgrade", "0006")
    assert await ledger(scratch) == rows


async def paid_wallet(engine: AsyncEngine) -> dict[str, object]:
    async with engine.begin() as conn:
        wallet = await conn.scalar(
            text("INSERT INTO wallets (owner_id, balance_cents, last_seq) VALUES ('alice', 1000, 1) RETURNING id"))
        topup = await conn.scalar(
            text("INSERT INTO topups (wallet_id, amount_cents, status, create_key, stripe_payment_intent_id) "
                 "VALUES (:w, 1000, 'succeeded', 'k', 'pi_1') RETURNING id"), {"w": wallet})
        await conn.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) VALUES (:w, 1, 'topup', 1000, :t)"),
            {"w": wallet, "t": topup})
    return {"w": wallet, "t": topup}


async def test_reversals_migration_gives_up_when_a_table_stays_locked(scratch: AsyncEngine) -> None:
    """A long read holds `wallets`. A migration that waits without a limit would make every new request
    queue behind it."""
    await alembic(scratch, "upgrade", "0002")
    await paid_wallet(scratch)
    async with scratch.connect() as reader:
        await reader.execute(text("SELECT * FROM wallets"))
        with pytest.raises(AssertionError, match="lock timeout"):
            await alembic(scratch, "upgrade", "head")
    async with scratch.connect() as conn:
        assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "0002"
        assert await conn.scalar(text("SELECT to_regclass('topup_reversals')")) is None
    await alembic(scratch, "upgrade", "head")


async def test_reversals_migration_checks_old_rows_only_while_others_can_write(scratch: AsyncEngine) -> None:
    await alembic(scratch, "upgrade", "0002")
    ids = await paid_wallet(scratch)
    unchecked = text("SELECT conname FROM pg_constraint WHERE NOT convalidated ORDER BY conname")
    # 0003 holds exclusive locks, so it must not read whole tables: it leaves the old rows unchecked.
    await alembic(scratch, "upgrade", "0003")
    async with scratch.connect() as conn:
        assert list(await conn.scalars(unchecked)) == [
            "ck_ledger_entries_kind_source_sign", "ck_ledger_entries_reversal_source", "ck_topups_reversed_range",
            "ck_wallets_balance_or_debt", "ck_wallets_debt_non_negative", "fk_ledger_entries_reversal",
        ]
    assert await refusal(scratch, "UPDATE wallets SET debt_cents = 1") == "23514"  # new rows are checked at once
    # 0004 checks them while another transaction has written to all three tables and is still open.
    async with scratch.connect() as writer:
        await writer.execute(text("UPDATE wallets SET last_seq = 2"))
        second = await writer.scalar(
            text("INSERT INTO topups (wallet_id, amount_cents, status, create_key, stripe_payment_intent_id) "
                 "VALUES (:w, 1000, 'succeeded', 'k2', 'pi_2') RETURNING id"), ids)
        await writer.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) VALUES (:w, 2, 'topup', 1000, :t)"),
            {**ids, "t": second})
        await alembic(scratch, "upgrade", "0004")
        await writer.rollback()
    async with scratch.connect() as conn:
        assert list(await conn.scalars(unchecked)) == []


async def test_reversals_migration_keeps_rows_and_refuses_to_forget_reversals(scratch: AsyncEngine) -> None:
    await alembic(scratch, "upgrade", "0002")
    ids = await paid_wallet(scratch)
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

    # With a stored refund there is no way back that keeps the history, so the downgrade fails: first
    # one that has not moved money yet, then one in the ledger.
    await alembic(scratch, "upgrade", "head")
    async with scratch.begin() as conn:
        await conn.execute(
            text("INSERT INTO topup_reversals (id, wallet_id, topup_id, kind, amount_cents, state, taken_cents) "
                 "VALUES ('re_1', :w, :t, 'refund', 400, 'taken', 0)"), ids)
    with pytest.raises(AssertionError, match="refunds or disputes are stored"):
        await alembic(scratch, "downgrade", "0002")
    async with scratch.begin() as conn:
        await conn.execute(text("UPDATE topup_reversals SET taken_cents = 400"))
        await conn.execute(
            text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id, reversal_id) "
                 "VALUES (:w, 2, 'reversal', -400, :t, 're_1')"), ids)
    with pytest.raises(AssertionError, match="refunds or disputes are stored"):
        await alembic(scratch, "downgrade", "0002")
    assert len(await ledger(scratch)) == 2
