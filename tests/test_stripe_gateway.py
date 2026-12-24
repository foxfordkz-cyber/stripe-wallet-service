"""stripe-python against the HTTP mock: lists of refunds and disputes, the control routes, the CLI."""

import asyncio
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import uvicorn

import app.cli as cli
import app.payments.stripe_gateway as gateway_module
from app.config import Settings
from app.payments.gateway import ProviderUnavailable
from app.payments.stripe_gateway import StripeGateway
from stripe_mock.core import MockStripe
from stripe_mock.server import app as mock_app
from tests.conftest import Stack
from tests.support.customer import Customer
from tests.support.events import topup_row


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

    assert await cli.reconcile(timedelta(days=3650), timedelta(hours=1)) == 0
    assert capsys.readouterr().out.splitlines() == [f"{refund['id']} applied"]
    assert await customer.balance() == 6_000
    assert await cli.reconcile(timedelta(days=3650), timedelta(hours=1)) == 0
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(cli, "get_settings", lambda: mock_settings.model_copy(update={"stripe_api_base": "http://127.0.0.1:9"}))
    assert await cli.reconcile(timedelta(days=3650), timedelta(hours=1)) == 1


async def test_list_reversals_without_an_answer_is_unavailable(settings: Settings) -> None:
    with socket.socket() as sock:  # bound but not listening: the connection is refused
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        gateway = StripeGateway(settings.model_copy(update={"stripe_api_base": base, "stripe_timeout_s": 2.0}))
        with pytest.raises(ProviderUnavailable):
            await gateway.list_reversals(intent_id="pi_1")
        await gateway.aclose()
