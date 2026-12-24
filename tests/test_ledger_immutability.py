"""Append-only ledger, database backstops and all-or-nothing transactions."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import app.services.orders as orders_module
import app.services.topups as topups_module
from app.db import sqlstate
from tests.conftest import Stack
from tests.support.customer import Customer
from tests.support.events import event_rows, find_event, post_event


class Crash(RuntimeError):
    pass


def crash_after(real):  # type: ignore[no-untyped-def]
    """Wrap append_entry: write the entry, then die before the transaction commits."""

    async def wrapper(*args, **kwargs):  # type: ignore[no-untyped-def]
        await real(*args, **kwargs)
        raise Crash("process died after the ledger insert, before commit")

    return wrapper


@pytest.mark.parametrize(
    ("statement", "label"),
    [
        ("UPDATE ledger_entries SET delta_cents = delta_cents + 1 WHERE wallet_id = :w", "update"),
        ("DELETE FROM ledger_entries WHERE wallet_id = :w", "delete"),
    ],
)
async def test_ledger_rejects_update_and_delete(stack: Stack, customer: Customer, statement: str, label: str) -> None:
    await customer.fund(1_000)
    with pytest.raises(DBAPIError) as info:
        async with stack.engine.begin() as conn:
            await conn.execute(text(statement), {"w": customer.wallet_id})
    assert sqlstate(info.value) == "23001", label
    assert "append-only" in str(info.value)
    assert [e["delta_cents"] for e in await customer.entries()] == [1_000]


@pytest.mark.parametrize(
    "statement",
    [
        "TRUNCATE ledger_entries CASCADE",
        "TRUNCATE ledger_entries, order_commands",
        "TRUNCATE wallets CASCADE",  # reaches the journal through its foreign key
    ],
)
async def test_ledger_rejects_truncate(stack: Stack, customer: Customer, statement: str) -> None:
    await customer.fund(1_000)
    with pytest.raises(DBAPIError) as info:
        async with stack.engine.connect() as conn:  # never committed: without the trigger only this test fails
            await conn.execute(text(statement))
    assert sqlstate(info.value) == "23001"
    assert "append-only" in str(info.value)
    assert [e["delta_cents"] for e in await customer.entries()] == [1_000]


@pytest.mark.parametrize(
    "bypass",
    [
        "ALTER TABLE ledger_entries DISABLE TRIGGER ledger_entries_append_only",
        "DROP TRIGGER ledger_entries_append_only ON ledger_entries",
        "SET LOCAL session_replication_role = replica",  # needs a superuser, which the compose user is
    ],
)
async def test_known_limit_table_owner_can_bypass_the_trigger(stack: Stack, customer: Customer, bypass: str) -> None:
    """The triggers stop a wrong query, not the role that owns the table (docs/architecture.md, section 7)."""
    await customer.fund(1_000)
    async with stack.engine.connect() as conn:  # never committed
        await conn.execute(text(bypass))
        changed = await conn.execute(
            text("UPDATE ledger_entries SET delta_cents = 1 WHERE wallet_id = :w"), {"w": customer.wallet_id}
        )
        assert changed.rowcount == 1
    assert [e["delta_cents"] for e in await customer.entries()] == [1_000]


async def test_database_refuses_double_credit_and_negative_balance(stack: Stack, customer: Customer) -> None:
    topup = await customer.fund(1_000)
    with pytest.raises(DBAPIError) as dup:
        async with stack.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, topup_id) "
                     "VALUES (:w, 2, 'topup', 1000, :t)"),
                {"w": customer.wallet_id, "t": uuid.UUID(topup["id"])},
            )
    assert sqlstate(dup.value) == "23505"
    with pytest.raises(DBAPIError) as neg:
        async with stack.engine.begin() as conn:
            await conn.execute(text("UPDATE wallets SET balance_cents = -1 WHERE id = :w"), {"w": customer.wallet_id})
    assert sqlstate(neg.value) == "23514"


ENTRY = ("INSERT INTO ledger_entries (wallet_id, seq, kind, delta_cents, order_id) "
         "SELECT wallet_id, 2, 'debit', -amount_cents, id FROM orders WHERE wallet_id = :w")


async def at_commit(stack: Stack, customer: Customer, *statements: str) -> str | None:
    """SQLSTATE of the checks that PostgreSQL makes at the commit, or None if it would accept it."""
    async with stack.engine.connect() as conn:  # never committed: without the triggers only this test fails
        for statement in statements:
            await conn.execute(text(statement), {"w": customer.wallet_id})
        try:
            await conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        except DBAPIError as exc:
            return sqlstate(exc)
    return None


@pytest.mark.parametrize(
    "statements",
    [
        ["UPDATE wallets SET balance_cents = balance_cents + 5000 WHERE id = :w"],
        ["UPDATE wallets SET balance_cents = 0 WHERE id = :w"],
        ["UPDATE wallets SET last_seq = 2 WHERE id = :w"],
        [ENTRY],
        [ENTRY, "UPDATE wallets SET balance_cents = 9000, last_seq = 2 WHERE id = :w"],
        ["INSERT INTO wallets (owner_id, balance_cents) SELECT owner_id || '-rich', 5000 FROM wallets WHERE id = :w"],
    ],
    ids=["money from nowhere", "money gone", "number without entry", "entry without money", "another amount", "born rich"],
)
async def test_database_refuses_a_balance_that_the_ledger_does_not_explain(
    stack: Stack, customer: Customer, statements: list[str]
) -> None:
    await customer.fund(10_000)
    await customer.create_order("ebook-basic")
    assert await at_commit(stack, customer, *statements) == "23514"


async def test_database_accepts_an_entry_with_its_balance_in_any_order(stack: Stack, customer: Customer) -> None:
    await customer.fund(10_000)
    await customer.create_order("ebook-basic")
    wallet = "UPDATE wallets SET balance_cents = 2000, last_seq = 2 WHERE id = :w"
    assert await at_commit(stack, customer, ENTRY, wallet) is None
    assert await at_commit(stack, customer, wallet, ENTRY) is None


async def test_crash_inside_payment_transaction_leaves_no_trace(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    await customer.fund(10_000)
    order = await customer.create_order("ebook-basic")
    key = str(uuid.uuid4())

    monkeypatch.setattr(orders_module, "append_entry", crash_after(orders_module.append_entry))
    crashed = await customer.pay(order["id"], key)
    assert crashed.status_code == 500

    detail = await customer.order(order["id"])
    assert (detail["order"]["status"], detail["order"]["version"], detail["entries"]) == ("created", 1, [])
    wallet = await customer.wallet()
    assert (wallet["balance_cents"], wallet["last_seq"]) == (10_000, 1)
    async with stack.engine.connect() as conn:
        stored = await conn.scalar(text("SELECT count(*) FROM order_commands WHERE request_key = :k"), {"k": key})
    assert stored == 0  # the command result was rolled back with the entry

    monkeypatch.undo()
    retried = await customer.pay(order["id"], key)  # same key after the crash
    again = await customer.pay(order["id"], key)
    assert (retried.status_code, retried.json()["result_code"]) == (200, "paid")
    assert again.json()["effect_seq"] == retried.json()["effect_seq"] == 2
    assert await customer.balance() == 2_000


async def test_crash_inside_webhook_transaction_then_redelivery_applies_once(
    stack: Stack, customer: Customer, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack.stripe.webhook_mode = "suppress"
    created = (await customer.create_topup(5_000)).json()
    intent_id = await customer.confirm(created, "succeed")
    event = find_event(stack.stripe, intent_id, "payment_intent.succeeded")

    monkeypatch.setattr(topups_module, "append_entry", crash_after(topups_module.append_entry))
    crashed = await post_event(stack.http, event)
    assert crashed.status_code == 500  # Stripe will redeliver
    assert (await customer.topup(created["id"]))["status"] == "pending"
    assert await event_rows(stack.engine, intent_id) == []  # dedup row rolled back too
    assert await customer.balance() == 0

    monkeypatch.undo()
    assert (await post_event(stack.http, event)).status_code == 204
    assert (await post_event(stack.http, event)).status_code == 204
    assert (await customer.topup(created["id"]))["status"] == "succeeded"
    assert await customer.balance() == 5_000
    assert [r[2] for r in await event_rows(stack.engine, intent_id)] == ["applied"]
