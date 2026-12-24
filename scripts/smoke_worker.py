"""The worker of the running compose stack finds a payment whose webhook was lost.

    WORKER_ARGS="--every 2s --older-than 0s" docker compose --profile mock up -d --build
    python scripts/smoke_worker.py

The default waits 15 minutes before it asks Stripe about a top-up, hence WORKER_ARGS.
"""

import time
import uuid

import httpx
from smoke import API, MOCK, check, cli, step


def wait_ready(client: httpx.Client) -> None:
    for _ in range(60):
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    check(False, f"{client.base_url} answers")


def main() -> None:
    owner = f"smoke-worker-{uuid.uuid4().hex[:8]}"
    cli("create-wallet", "--owner", owner)
    token = cli("issue-token", "--owner", owner)
    api = httpx.Client(base_url=API, headers={"Authorization": f"Bearer {token}"}, timeout=15)
    mock = httpx.Client(base_url=MOCK, timeout=15)
    for client in (api, mock):
        wait_ready(client)

    step("mock: lose all webhooks", mock.post("/control/webhooks", json={"mode": "suppress"}), 200)
    try:
        topup = step("POST /v1/topups 5000", api.post("/v1/topups", json={"amount_cents": 5_000},
                                                       headers={"Idempotency-Key": str(uuid.uuid4())}), 201)
        intent_id = topup["client_secret"].split("_secret_")[0]
        step("mock: confirm card", mock.post(f"/control/payment_intents/{intent_id}/confirm",
                                             json={"client_secret": topup["client_secret"], "outcome": "succeed"}), 200)
        for _ in range(60):
            wallet = api.get("/v1/wallet").json()
            if wallet["balance_cents"]:
                break
            time.sleep(0.5)
    finally:
        mock.post("/control/webhooks", json={"mode": "deliver"})
    check((wallet["balance_cents"], wallet["last_seq"]) == (5_000, 1), "the worker credited 5000 once")
    events = step("mock: events", mock.get("/control/events", params={"intent_id": intent_id}), 200)
    check(bool(events) and not any(event["delivered"] for event in events), "no webhook was delivered")
    print("WORKER SMOKE PASSED")


if __name__ == "__main__":
    main()
