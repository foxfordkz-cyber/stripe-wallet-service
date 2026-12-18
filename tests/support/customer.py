"""A test customer: own wallet, own token, thin wrappers over the HTTP API."""

import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from stripe_mock.core import MockStripe


def intent_id_of(client_secret: str) -> str:
    return client_secret.split("_secret_")[0]


@dataclass
class Customer:
    owner_id: str
    wallet_id: uuid.UUID
    token: str
    http: httpx.AsyncClient
    stripe: MockStripe

    @property
    def auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def _headers(self, key: str | None) -> dict[str, str]:
        return {**self.auth, "Idempotency-Key": key or str(uuid.uuid4())}

    # --- wallet ---------------------------------------------------------------------------

    async def wallet(self) -> dict[str, Any]:
        r = await self.http.get("/v1/wallet", headers=self.auth)
        assert r.status_code == 200, r.text
        return r.json()

    async def balance(self) -> int:
        return (await self.wallet())["balance_cents"]

    async def entries(self, limit: int = 200) -> list[dict[str, Any]]:
        r = await self.http.get("/v1/wallet/entries", headers=self.auth, params={"limit": limit})
        assert r.status_code == 200, r.text
        return r.json()["items"]

    # --- orders ---------------------------------------------------------------------------

    async def create_order(self, sku: str = "ebook-basic", key: str | None = None) -> dict[str, Any]:
        r = await self.http.post("/v1/orders", json={"sku": sku}, headers=self._headers(key))
        assert r.status_code in (200, 201), r.text
        return r.json()

    async def pay(self, order_id: str, key: str | None = None) -> httpx.Response:
        return await self.http.post(f"/v1/orders/{order_id}/pay", headers=self._headers(key))

    async def cancel(self, order_id: str, key: str | None = None) -> httpx.Response:
        return await self.http.post(f"/v1/orders/{order_id}/cancel", headers=self._headers(key))

    async def order(self, order_id: str) -> dict[str, Any]:
        r = await self.http.get(f"/v1/orders/{order_id}", headers=self.auth)
        assert r.status_code == 200, r.text
        return r.json()

    # --- top-ups --------------------------------------------------------------------------

    async def create_topup(self, amount_cents: int, key: str | None = None) -> httpx.Response:
        return await self.http.post("/v1/topups", json={"amount_cents": amount_cents}, headers=self._headers(key))

    async def topup(self, topup_id: str) -> dict[str, Any]:
        r = await self.http.get(f"/v1/topups/{topup_id}", headers=self.auth)
        assert r.status_code == 200, r.text
        return r.json()

    async def cancel_topup(self, topup_id: str) -> httpx.Response:
        return await self.http.post(f"/v1/topups/{topup_id}/cancel", headers=self.auth)

    async def confirm(self, created: dict[str, Any], outcome: str = "succeed") -> str:
        """What Stripe.js does with the client secret. Returns the PaymentIntent id."""
        intent_id = intent_id_of(created["client_secret"])
        self.stripe.confirm(intent_id, created["client_secret"], outcome)  # type: ignore[arg-type]
        return intent_id

    async def fund(self, amount_cents: int) -> dict[str, Any]:
        """A completed top-up through the full path: PaymentIntent, confirm, signed webhook."""
        r = await self.create_topup(amount_cents)
        assert r.status_code == 201, r.text
        await self.confirm(r.json())
        await self.stripe.drain()
        topup = await self.topup(r.json()["id"])
        assert topup["status"] == "succeeded", topup
        return topup
