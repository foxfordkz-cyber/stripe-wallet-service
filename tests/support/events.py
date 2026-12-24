"""Building and posting Stripe events by hand: replays, forgeries, bad signatures."""

import copy
import json
import time
import uuid
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from stripe_mock.core import MockStripe, sign

WEBHOOK_SECRET = "whsec_test_only"  # same as tests/conftest.py


def find_event(stripe: MockStripe, intent_id: str, event_type: str) -> dict[str, Any]:
    matches = [e for e in stripe.events.values()
               if e["type"] == event_type and e["data"]["object"]["id"] == intent_id]
    assert matches, f"no {event_type} for {intent_id}"
    return matches[0]


def make_event(event_type: str, intent: dict[str, Any], event_id: str | None = None) -> dict[str, Any]:
    return {
        "id": event_id or f"evt_test_{uuid.uuid4().hex[:20]}",
        "object": "event",
        "type": event_type,
        "created": int(time.time()),
        "livemode": False,
        "data": {"object": copy.deepcopy(intent)},
    }


async def post_event(
    http: httpx.AsyncClient,
    event: dict[str, Any],
    *,
    secret: str = WEBHOOK_SECRET,
    timestamp: int | None = None,
    signature: str | bytes | None = None,
) -> httpx.Response:
    payload = json.dumps({k: v for k, v in event.items() if k != "delivered"}).encode()
    header = signature if signature is not None else sign(payload, secret, timestamp)
    headers = {"Content-Type": "application/json"}
    if header:
        headers["Stripe-Signature"] = header
    return await http.post("/webhooks/stripe", content=payload, headers=headers)


async def event_rows(engine: AsyncEngine, intent_id: str) -> list[tuple[str, str, str]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT event_id, event_type, outcome FROM stripe_events WHERE intent_id = :i ORDER BY created_at"),
            {"i": intent_id},
        )
        return [tuple(r) for r in rows]  # type: ignore[misc]


async def topup_row(engine: AsyncEngine, topup_id: str) -> dict[str, Any]:
    async with engine.connect() as conn:
        row = (await conn.execute(text("SELECT * FROM topups WHERE id = :id"), {"id": topup_id})).mappings().one()
        return dict(row)


def intents_for_topup(stripe: MockStripe, topup_id: str) -> list[dict[str, Any]]:
    return [i for i in stripe.intents.values() if i["metadata"].get("topup_id") == str(topup_id)]
