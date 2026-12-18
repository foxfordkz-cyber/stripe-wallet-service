"""Main scenario against the running compose stack with the Stripe mock:
top-up -> signed webhook -> pay -> cancel with refund -> wallet and history.

    docker compose --profile mock up -d --build
    python scripts/smoke.py

Creates a fresh customer through the CLI inside the api container, so it can be re-run.
"""

import os
import subprocess
import sys
import time
import uuid

import httpx

API = os.environ.get("WALLET_API", "http://127.0.0.1:8000")
MOCK = os.environ.get("STRIPE_MOCK", "http://127.0.0.1:12111")


def cli(*args: str) -> str:
    cmd = ["docker", "compose", "exec", "-T", "api", "python", "-m", "app.cli", *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()


def step(title: str, response: httpx.Response, expect: int) -> dict:
    ok = response.status_code == expect
    print(f"{'OK  ' if ok else 'FAIL'} {response.status_code} {title}")
    if not ok:
        print("     ", response.text)
        sys.exit(1)
    return response.json() if response.content else {}


def check(condition: bool, title: str) -> None:
    print(f"{'OK  ' if condition else 'FAIL'}     {title}")
    if not condition:
        sys.exit(1)


def main() -> None:
    owner = f"smoke-{uuid.uuid4().hex[:8]}"
    cli("create-wallet", "--owner", owner)
    token = cli("issue-token", "--owner", owner)
    api = httpx.Client(base_url=API, headers={"Authorization": f"Bearer {token}"}, timeout=15)
    mock = httpx.Client(base_url=MOCK, timeout=15)
    print(f"customer {owner}")

    step("GET  /v1/wallet (empty)", api.get("/v1/wallet"), 200)

    # 1. Top-up: the API creates the PaymentIntent and returns its client secret.
    key = str(uuid.uuid4())
    topup = step("POST /v1/topups 10000", api.post("/v1/topups", json={"amount_cents": 10_000},
                                                    headers={"Idempotency-Key": key}), 201)
    check(topup["status"] == "pending" and bool(topup["client_secret"]), "pending, client_secret issued")

    # 2. What Stripe.js would do in the browser: confirm the card with the secret.
    intent_id = topup["client_secret"].split("_secret_")[0]
    step("mock: confirm card", mock.post(f"/control/payment_intents/{intent_id}/confirm",
                                         json={"client_secret": topup["client_secret"], "outcome": "succeed"}), 200)

    # 3. Stripe -> signed payment_intent.succeeded webhook -> credit in one transaction.
    for _ in range(50):
        current = api.get(f"/v1/topups/{topup['id']}").json()
        if current["status"] != "pending":
            break
        time.sleep(0.1)
    check(current["status"] == "succeeded", "webhook applied, top-up succeeded")
    check(api.get("/v1/wallet").json()["balance_cents"] == 10_000, "balance 10000")

    # 4. Pay an 8000 order, then cancel it: the refund goes back to the wallet.
    order = step("POST /v1/orders ebook-basic", api.post("/v1/orders", json={"sku": "ebook-basic"},
                                                          headers={"Idempotency-Key": str(uuid.uuid4())}), 201)
    paid = step("POST /v1/orders/{id}/pay", api.post(f"/v1/orders/{order['id']}/pay",
                                                     headers={"Idempotency-Key": str(uuid.uuid4())}), 200)
    check(paid["result_code"] == "paid" and paid["wallet"]["balance_cents"] == 2_000, "paid, balance 2000")
    refunded = step("POST /v1/orders/{id}/cancel", api.post(f"/v1/orders/{order['id']}/cancel",
                                                            headers={"Idempotency-Key": str(uuid.uuid4())}), 200)
    check(refunded["result_code"] == "refunded", "refunded")

    # 5. Final state.
    wallet = step("GET  /v1/wallet", api.get("/v1/wallet"), 200)
    check((wallet["balance_cents"], wallet["last_seq"]) == (10_000, 3), "balance 10000, last_seq 3")
    entries = step("GET  /v1/wallet/entries", api.get("/v1/wallet/entries"), 200)["items"]
    history = [(e["seq"], e["kind"], e["delta_cents"]) for e in entries]
    print("         history:", history)
    check(history == [(3, "refund", 8_000), (2, "debit", -8_000), (1, "topup", 10_000)], "refund, debit, topup")
    print("SMOKE PASSED")


if __name__ == "__main__":
    main()
