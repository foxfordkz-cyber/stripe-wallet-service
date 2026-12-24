"""The gateway on stripe-python against the HTTP mock: lists of refunds and disputes, page by page."""

import asyncio
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import uvicorn

import app.payments.stripe_gateway as gateway_module
from app.config import Settings
from app.payments.gateway import ProviderUnavailable
from app.payments.stripe_gateway import StripeGateway
from stripe_mock.core import MockStripe
from stripe_mock.server import app as mock_app


@pytest.fixture
async def http_mock(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[StripeGateway, MockStripe]]:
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
        gateway = StripeGateway(settings.model_copy(update={"stripe_api_base": f"http://127.0.0.1:{port}"}))
        yield gateway, core
        await gateway.aclose()
        server.should_exit = True
        await task


async def paid_intent(core: MockStripe) -> str:
    intent = await core.create_intent({"amount": 10_000, "currency": "usd"}, None)
    core.confirm(intent["id"], intent["client_secret"], "succeed")
    return intent["id"]


async def test_list_reversals_reads_every_page_and_filters(
    http_mock: tuple[StripeGateway, MockStripe], monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway, core = http_mock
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


async def test_list_reversals_without_an_answer_is_unavailable(settings: Settings) -> None:
    with socket.socket() as sock:  # bound but not listening: the connection is refused
        sock.bind(("127.0.0.1", 0))
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        gateway = StripeGateway(settings.model_copy(update={"stripe_api_base": base, "stripe_timeout_s": 2.0}))
        with pytest.raises(ProviderUnavailable):
            await gateway.list_reversals(intent_id="pi_1")
        await gateway.aclose()
