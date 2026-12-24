"""stripe-python against the HTTP mock: lists of refunds and disputes, the control routes, the CLI."""

import asyncio
import socket
import tomllib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import stripe
import uvicorn
from packaging.requirements import Requirement
from sqlalchemy import text

import app.cli as cli
import app.payments.stripe_gateway as gateway_module
from app.config import Settings
from app.payments.gateway import ProviderUnavailable
from app.payments.stripe_gateway import StripeGateway
from stripe_mock.core import MockStripe
from stripe_mock.server import app as mock_app
from tests.conftest import ROOT, Stack
from tests.support.customer import Customer
from tests.support.events import topup_row
from tests.support.sync import held_wallet

EVENTS = ["payment_intent.succeeded", "refund.created"]


@pytest.fixture
async def http_mock(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Settings, MockStripe]]:
    """Settings that point at a mock on a free port of this machine, and the state behind it."""
    monkeypatch.setenv("MOCK_WEBHOOK_SECRET", "whsec_test_only")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(mock_app, log_level="warning"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            assert not task.done(), "the mock did not start"
            await asyncio.sleep(0.01)
        core: MockStripe = mock_app.state.mock
        core.webhook_mode = "suppress"
        yield settings.model_copy(update={"stripe_api_base": f"http://127.0.0.1:{port}"}), core
        server.should_exit = True
        await task


async def paid_intent(core: MockStripe) -> str:
    intent = await core.create_intent({"amount": 10_000, "currency": "usd"}, None)
    core.confirm(intent["id"], intent["client_secret"], "succeed")
    return intent["id"]


async def test_list_reversals_reads_every_page_and_filters(
    http_mock: tuple[Settings, MockStripe], monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_settings, core = http_mock
    gateway = StripeGateway(mock_settings)
    monkeypatch.setattr(gateway_module, "_PAGE", 2)
    intent_id, other_id = await paid_intent(core), await paid_intent(core)
    refunds = [core.refund(intent_id, 1_000 + i)["id"] for i in range(5)]
    dispute = core.dispute(intent_id, 500, "warning_needs_response")["id"]
    foreign = core.refund(other_id)["id"]
    core.refunds[refunds[0]]["created"] -= 7200

    mine = await gateway.list_reversals(intent_id=intent_id)
    assert [r.id for r in mine] == [*reversed(refunds), dispute]
    assert (mine[0].kind, mine[0].intent_id, mine[0].status, mine[0].amount, mine[0].currency, mine[0].livemode) == (
        "refund", intent_id, "succeeded", 1_004, "usd", False)
    assert (mine[-1].kind, mine[-1].status, mine[-1].amount) == ("dispute", "warning_needs_response", 500)

    recent = await gateway.list_reversals(created_since=datetime.now(UTC) - timedelta(hours=1))
    assert {r.id for r in recent} == {*refunds[1:], dispute, foreign}
    await gateway.aclose()


async def test_control_routes_make_refunds_and_disputes(http_mock: tuple[Settings, MockStripe]) -> None:
    mock_settings, core = http_mock
    intent_id = await paid_intent(core)
    async with httpx.AsyncClient(base_url=str(mock_settings.stripe_api_base)) as http:

        async def control(path: str, body: dict) -> dict:
            r = await http.post(f"/control/{path}", json=body)
            assert r.status_code == 200, r.text
            return r.json()

        refund = await control(f"payment_intents/{intent_id}/refund", {"amount": 3_000, "status": "pending"})
        assert (await control(f"refunds/{refund['id']}", {"status": "failed"}))["status"] == "failed"
        dispute = await control(f"payment_intents/{intent_id}/dispute", {})
        assert (dispute["amount"], dispute["status"]) == (10_000, "needs_response")
        assert (await control(f"disputes/{dispute['id']}", {"status": "won"}))["status"] == "won"
        too_much = await http.post(f"/control/payment_intents/{intent_id}/refund", json={"amount": 10_001})
        assert too_much.status_code == 400
        events = (await http.get("/control/events", params={"intent_id": intent_id})).json()
    assert [e["type"] for e in events][2:] == [
        "refund.created", "refund.failed", "charge.dispute.created", "charge.dispute.funds_withdrawn",
        "charge.dispute.closed", "charge.dispute.funds_reinstated",
    ]


async def reconcile_command(*args: str) -> int:
    """The command from cron in a thread with its own event loop, without old pending top-ups."""
    return await asyncio.to_thread(cli.main, ["reconcile", "--older-than", "3650d", "--reversals-within", "1h", *args])


async def rows_of(stack: Stack, customer: Customer) -> list[list[tuple]]:
    async with stack.engine.connect() as conn:
        return [
            [tuple(r) for r in await conn.execute(text(f"SELECT * FROM {table} WHERE {key} = :w ORDER BY 1, 2"),
                                                  {"w": customer.wallet_id})]
            for table, key in [("wallets", "id"), ("topups", "wallet_id"), ("topup_reversals", "wallet_id"),
                               ("ledger_entries", "wallet_id")]
        ]


async def test_cli_reconcile_only_reports_refunds_and_disputes_until_it_may_apply_them(
    stack: Stack, customer: Customer, http_mock: tuple[Settings, MockStripe],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The first run after the release: old refunds of money that the customer has already spent."""
    mock_settings, core = http_mock
    topup_id = (await customer.fund(10_000))["id"]
    assert (await customer.pay((await customer.create_order())["id"])).status_code == 200
    intent_id = (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"]
    stack.stripe.webhook_mode = "suppress"
    refund, dispute = stack.stripe.refund(intent_id, 4_000), stack.stripe.dispute(intent_id, 3_000)
    foreign = core.refund(await paid_intent(core), 500)
    core.refunds[refund["id"]], core.disputes[dispute["id"]] = refund, dispute
    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings)

    before = await rows_of(stack, customer)
    assert await reconcile_command() == 0
    printed = capsys.readouterr()
    # The two add up to one debt, as they do when they are applied.
    assert sorted(printed.out.splitlines()) == sorted([
        f"{refund['id']} would_apply refund=4000 topup={topup_id} wallet={customer.wallet_id} balance=0 debt=2000",
        f"{dispute['id']} would_apply dispute=3000 topup={topup_id} wallet={customer.wallet_id} balance=0 debt=5000",
        f"{foreign['id']} unknown refund=500",
    ])
    assert "--apply-reversals" in printed.err
    assert await rows_of(stack, customer) == before

    assert await reconcile_command("--apply-reversals") == 0
    assert set(capsys.readouterr().out.splitlines()) == {
        f"{refund['id']} applied", f"{dispute['id']} applied", f"{foreign['id']} unknown"}
    wallet = await customer.wallet()
    assert (wallet["balance_cents"], wallet["debt_cents"]) == (0, 5_000)


async def test_cli_reconcile_names_a_webhook_endpoint_that_gets_no_refund_events(
    http_mock: tuple[Settings, MockStripe], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mock_settings, core = http_mock

    def endpoint(id: str, version: str | None, events: list[str], status: str = "enabled") -> dict:
        return {"id": id, "object": "webhook_endpoint", "api_version": version, "enabled_events": events,
                "status": status, "url": "https://wallet.test/webhooks/stripe"}

    core.webhook_endpoints = [
        endpoint("we_old", "2024-06-20", EVENTS), endpoint("we_all", "2020-08-27", ["*"]),
        endpoint("we_first_good", "2024-10-28.acacia", EVENTS), endpoint("we_new", "2025-08-27.basil", ["*"]),
        endpoint("we_unknown", None, EVENTS), endpoint("we_off", "2020-08-27", EVENTS, "disabled"),
        endpoint("we_other", "2020-08-27", ["customer.created"]),
    ]
    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings)
    assert await reconcile_command() == 0
    lines = [line for line in capsys.readouterr().err.splitlines() if "we_" in line]
    assert [next(word for word in line.split() if word.startswith("we_")) for line in lines] == ["we_old", "we_all", "we_unknown"]
    assert "2024-06-20" in lines[0] and "2024-10-28.acacia" in lines[0]


async def test_cli_reconcile_applies_a_lost_refund(
    stack: Stack, customer: Customer, http_mock: tuple[Settings, MockStripe],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The command from cron, with its own connection pool and the gateway of production."""
    mock_settings, core = http_mock
    topup_id = (await customer.fund(10_000))["id"]
    intent_id = (await topup_row(stack.engine, topup_id))["stripe_payment_intent_id"]
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 4_000)
    core.refunds[refund["id"]] = refund  # the HTTP mock is another instance: it has only this refund
    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings)

    assert await reconcile_command("--apply-reversals") == 0
    assert capsys.readouterr().out.splitlines() == [f"{refund['id']} applied"]
    assert await customer.balance() == 6_000
    for args in ([], ["--apply-reversals"]):
        assert await reconcile_command(*args) == 0
        assert capsys.readouterr().out == ""

    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings.model_copy(update={"stripe_api_base": "http://127.0.0.1:9"}))
    assert await reconcile_command("--apply-reversals") == 1
    assert await reconcile_command() == 1


async def test_cli_reconcile_reports_a_busy_wallet_and_fails(
    stack: Stack, customer: Customer, http_mock: tuple[Settings, MockStripe],
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Cron sees the exit code, so a run that left something out must not look complete."""
    mock_settings, core = http_mock
    intent_id = (await topup_row(stack.engine, (await customer.fund(10_000))["id"]))["stripe_payment_intent_id"]
    stack.stripe.webhook_mode = "suppress"
    refund = stack.stripe.refund(intent_id, 4_000)
    core.refunds[refund["id"]] = refund
    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings.model_copy(update={"db_lock_timeout_ms": 300}))
    async with held_wallet(stack.engine, customer.wallet_id):
        assert await reconcile_command() == 1
        assert capsys.readouterr().out.splitlines() == [f"{refund['id']} database_busy refund=4000"]
        assert await reconcile_command("--apply-reversals") == 1
        assert capsys.readouterr().out.splitlines() == [f"{refund['id']} database_busy"]
    assert await reconcile_command("--apply-reversals") == 0
    assert await customer.balance() == 6_000


def test_another_major_version_of_stripe_is_not_installed_by_itself() -> None:
    """Each major version of the library speaks another version of the Stripe API, and before 12.5 it has no
    `StripeClient.v1`. An image is built from this range, so the range decides what a rebuild talks to."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    [allowed] = [r.specifier for r in map(Requirement, project["dependencies"]) if r.name == "stripe"]
    major = int(stripe.VERSION.split(".")[0])
    assert stripe.VERSION in allowed
    assert f"{major + 1}.0.0" not in allowed and f"{major - 1}.0.0" not in allowed


async def test_list_reversals_without_an_answer_is_unavailable(settings: Settings) -> None:
    with socket.socket() as sock:  # bound but not listening: the connection is refused
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        gateway = StripeGateway(settings.model_copy(update={"stripe_api_base": base, "stripe_timeout_s": 2.0}))
        with pytest.raises(ProviderUnavailable):
            await gateway.list_reversals(intent_id="pi_1")
        await gateway.aclose()
