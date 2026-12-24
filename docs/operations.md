# Running and operating the service

The commands are for bash. On Windows use `.venv\Scripts\python` instead of `.venv/bin/python`, `curl.exe` instead of `curl`, and `$TOKEN = docker compose exec -T api ...` to save the token.

## Start with the Stripe mock

You need Docker with Compose v2. Python 3.12 is needed only for the smoke script and the tests.

```bash
docker compose --profile mock up -d --build
```

This starts `db` (PostgreSQL 17, 512 MB), `migrate` (runs `alembic upgrade head` and exits), `api` (port 8000), `worker` (no port) and `stripe-mock` (port 12111). The ports are open on `127.0.0.1` only. The secrets are placeholders from `docker-compose.yml`; to change them, copy `.env.example` to `.env`.

The main scenario in one command. It creates a new customer, tops up, pays and cancels an order:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/smoke.py
```

The end of the output:

```text
OK   200 GET  /v1/wallet
OK       balance 10000, last_seq 3
OK   200 GET  /v1/wallet/entries
         history: [(3, 'refund', 8000), (2, 'debit', -8000), (1, 'topup', 10000)]
OK       refund, debit, topup
SMOKE PASSED
```

The API description (OpenAPI) is at http://127.0.0.1:8000/docs. To stop: `docker compose --profile mock down`, with `-v` to delete the data.

## The main scenario by hand

Wallets are created in advance, and customer tokens come from an external auth service. For development the CLI does both:

```bash
docker compose exec api python -m app.cli create-wallet --owner alice
TOKEN=$(docker compose exec -T api python -m app.cli issue-token --owner alice)
```

| Step | Request | What you see |
| --- | --- | --- |
| 1. Top up | `POST /v1/topups` `{"amount_cents": 10000}` with `Idempotency-Key` | `201`, `status: pending`, `client_secret`. A repeat with the same key gives `200` and the secret of the same PaymentIntent |
| 2. Pay by card | In production Stripe.js does it. On the mock: `POST :12111/control/payment_intents/{pi}/confirm` `{"client_secret": "...", "outcome": "succeed"}`, where `pi` is the part of the secret before `_secret_` | The mock sends a signed `payment_intent.succeeded` to `/webhooks/stripe` |
| 3. Check | `GET /v1/topups/{id}`, `GET /v1/wallet` | `succeeded`, `balance_cents: 10000` |
| 4. Order | `POST /v1/orders` `{"sku": "ebook-basic"}` with a key | `201`, price 8000 from the server catalogue ([app/catalog.py](../app/catalog.py)) |
| 5. Pay | `POST /v1/orders/{id}/pay` with a key | `200 paid`, `effect_seq`, balance 2000 |
| 6. Cancel | `POST /v1/orders/{id}/cancel` with a key | `200 refunded`, balance 10000 |
| 7. History | `GET /v1/wallet/entries`, `GET /v1/orders/{id}` | `topup +10000`, `debit -8000`, `refund +8000` |

```bash
curl -s -X POST http://127.0.0.1:8000/v1/topups \
  -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" -d '{"amount_cents": 10000}'
```

The mock can also break things on purpose:

| Request to `:12111` | Effect |
| --- | --- |
| `POST /control/webhooks {"mode": "suppress"}` | Webhooks are lost. `"deliver"` turns them on again, `"delay_s"` delays them |
| `POST /control/faults {"fail_next_create": "lose_response"}` | The next create works but its answer is lost. Also `"unavailable"` and `"reject"` |
| `POST /control/payment_intents/{pi}/confirm` with `"outcome": "decline"` or `"processing"` | The card is declined, or the payment stays in progress |
| `POST /control/payment_intents/{pi}/finish_processing` | Ends a payment in progress |
| `POST /control/payment_intents/{pi}/refund {"amount": 3000}` | Refunds a payment, here partly. With `"status": "pending"` it can be ended later by `POST /control/refunds/{re} {"status": "succeeded"}`, `"failed"` or `"canceled"` |
| `POST /control/payment_intents/{pi}/dispute {}` | Opens a dispute of the full payment. `POST /control/disputes/{du} {"status": "won"}` or `"lost"` ends it |
| `GET /control/events` | All events and whether they were delivered |
| `POST /control/events/{id}/redeliver {"new_id": true}` | Sends an event again, here under a new ID |

A lost webhook, also of a refund or dispute, is repaired by `POST /internal/topups/{id}/reconcile` with `Authorization: Bearer <SERVICE_TOKEN>`.

## Real Stripe test keys

This way uses the same gateway code ([app/payments/stripe_gateway.py](../app/payments/stripe_gateway.py)) as Compose with the mock, because the mock speaks the HTTP protocol of the Stripe SDK. It was not run against the real Stripe in automatic tests. You need your own `sk_test_` key.

1. Install the [Stripe CLI](https://docs.stripe.com/stripe-cli) and run `stripe login`.
2. Forward the webhooks and copy the `whsec_...` that it prints:
   ```bash
   stripe listen --latest --forward-to 127.0.0.1:8000/webhooks/stripe --events payment_intent.created,payment_intent.processing,payment_intent.succeeded,payment_intent.payment_failed,payment_intent.canceled,refund.created,refund.updated,refund.failed,charge.dispute.created,charge.dispute.updated,charge.dispute.closed,charge.dispute.funds_withdrawn,charge.dispute.funds_reinstated
   ```
   `--latest` is needed: without it the events have the default API version of the account, and before `2024-10-28.acacia` Stripe sends no `refund.*` events for card payments ([changelog](https://docs.stripe.com/changelog/acacia/2024-10-28/refund-webhook-update)). A webhook endpoint in the Dashboard needs the same event types and also an API version of `2024-10-28.acacia` or newer. The version is [chosen when the endpoint is created](https://docs.stripe.com/api/webhook_endpoints/object) and cannot be changed later.
3. Copy `.env.example` to `.env` and set:
   ```ini
   # A test key only: the service treats a livemode payment as a mismatch.
   STRIPE_API_KEY=sk_test_...
   # From stripe listen.
   STRIPE_WEBHOOK_SECRET=whsec_...
   # Empty means api.stripe.com: the first one for the CLI on the host, the second one for the containers.
   STRIPE_API_BASE=
   CONTAINER_STRIPE_API_BASE=
   # At least 32 bytes, for example: python -c "import secrets; print(secrets.token_urlsafe(48))"
   JWT_SECRET=
   # Any random string.
   SERVICE_TOKEN=
   ```
   With the real Stripe the service does not start if the webhook secret, `JWT_SECRET` or `SERVICE_TOKEN` is still a placeholder from `docker-compose.yml`. They are public, and with them anybody could issue a customer token or call `/internal/*`.
4. Start the stack without the mock profile: `docker compose up -d --build`.
5. Create a top-up (step 1 above). Without a frontend, confirm the PaymentIntent with a test card from the server side:
   ```bash
   stripe payment_intents confirm pi_... --payment-method pm_card_visa
   ```
   For a declined card use `pm_card_chargeDeclined`. After the webhook arrives, `GET /v1/topups/{id}` shows `succeeded` and the balance grows.

## Settings

The code has no defaults for `DATABASE_URL`, `STRIPE_API_KEY`, `STRIPE_WEBHOOK_SECRET`, `JWT_SECRET` and `SERVICE_TOKEN`. The values below for them come from `docker-compose.yml`.

| Variable | Meaning | Default |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://...` for the application and Alembic | Compose builds it from `POSTGRES_*` |
| `STRIPE_API_KEY` | `sk_test_...` only | `sk_test_mock` |
| `STRIPE_WEBHOOK_SECRET` | Secret of the webhook signature (`whsec_...`) | `whsec_dev_only` |
| `STRIPE_API_BASE`, `CONTAINER_STRIPE_API_BASE` | Address of the Stripe API for the host and for the containers; empty means `api.stripe.com` | In Compose the mock, `http://stripe-mock:12111` |
| `JWT_SECRET` | HS256, at least 32 bytes, checked at the start | A placeholder |
| `SERVICE_TOKEN` | Token for `/internal/*` | `dev-only-service-token` |
| `DB_LOCK_TIMEOUT_MS`, `DB_STATEMENT_TIMEOUT_MS`, `TX_RETRY_ATTEMPTS` | Limits for a burst of requests | 5000, 15000, 3 |
| `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS` | After this time without a statement PostgreSQL ends an open transaction and frees its locks | 10000 |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_S` | Connections of one process: always kept, extra in a burst, and how many seconds a request waits for a free one | 10, 5, 5 |
| `WORKER_LEASE_S` | How long a task belongs to one worker, and so how long it waits after this worker was killed. One attempt has 80% of it | 120 |
| `WORKER_MAX_ATTEMPTS`, `WORKER_RETRY_BASE_S`, `WORKER_RETRY_MAX_S` | When a task is given up, the first pause, and the longest pause. The pause doubles | 30, 60, 3600: a little more than 24 hours |
| `WORKER_POLL_S`, `WORKER_STOP_TIMEOUT_S` | How often an idle worker looks into the queue, and how long it may finish its task after SIGTERM | 2, 15 |
| `WORKER_ARGS` | Compose only: options of the `worker` command, for example `--apply-reversals` | Empty |
| `API_PORT`, `POSTGRES_PORT`, `STRIPE_MOCK_PORT` | Ports on `127.0.0.1` | 8000, 5432, 12111 |
| `TEST_DATABASE_URL` | Database of the tests, dropped and created again | `...@127.0.0.1:5432/wallet_test` |
| `TEST_DATABASE_ALLOW_HOST` | A host that is not local on which the tests may drop a `*_test` database; the demo stack sets `db` | Not set |
| `TEST_ISOLATION` | Isolation level of the test database | `read committed` |

`docker-compose.yml` does not pass the `DB_*`, `TX_*` and `WORKER_*` limits to the containers, except `WORKER_ARGS`. To change them there, add them to `x-app-env`. If the database runs at REPEATABLE READ or SERIALIZABLE, raise `TX_RETRY_ATTEMPTS`; see [testing.md](testing.md#isolation-levels).

## Release with refunds and disputes (migrations 0003 and 0004)

**The version before this one cannot run next to the new one.** On the new schema it has three faults:

- It answers `204` to events about refunds and disputes and does not store them, so Stripe does not send them again.
- `GET /v1/wallet/entries` gives `500` for a wallet that has a `reversal` entry.
- For a wallet with a debt, a top-up or a cancelled order gives `500`, because it changes the balance and leaves the debt.

So this release has a short pause. Stripe repeats the webhooks that it could not deliver.

1. Build the new image (`docker compose build`). Then stop the cron job with `reconcile` and every old process: `docker compose stop api`.
2. Migrate: `docker compose run --rm migrate`. `0003` takes exclusive locks for a moment and reads no table, `0004` reads the tables while others can read and write. A migration waits at most 5 seconds for a table lock. Then it fails with `lock timeout`, and that migration changes nothing: end the long query or backup and start it again.
3. Start the new version: `docker compose up -d api`.
4. At Stripe, turn on the eight event types about refunds and disputes for the endpoint (list in [Real Stripe test keys](#real-stripe-test-keys)). The API version of the endpoint must be `2024-10-28.acacia` or newer. If it is older, create a new endpoint.
5. Run `reconcile` once **without** `--apply-reversals` and read the report. Refunds and disputes of the last 120 days that the old version ignored are in it as `would_apply`, with the balance and the debt that the wallet would have after it:
   ```text
   re_1 would_apply refund=4000 topup=91d2... wallet=6f1c... balance=0 debt=2000
   ```
   A debt cannot be undone: the ledger is append-only, and there is no command to write a debt off. The wallet gets `409 wallet_in_debt` until new money covers it.
6. Decide. To apply everything in the report, run it with `--apply-reversals`. To apply only some of it, call `POST /internal/topups/{id}/reconcile` for these top-ups; it applies all refunds and disputes of that top-up.
7. Put `reconcile` with `--apply-reversals` on cron. If old refunds must stay as they are, give it a `--reversals-within` that is shorter than the time since the release, and make it longer later, up to 120 days.

**The way back.** Until the first refund or dispute is stored: stop the new version, run `alembic downgrade 0002` with the new image, start the old version. After that there is only a fix forward. The downgrade is refused, because it would delete the history, and the old image does not start on the new schema, because its `migrate` step does not know the revision. A refused downgrade has already undone the migrations after `0003`, also the triggers that compare balances with the ledger: run `alembic upgrade head` before the new version starts again.

## Release with the worker (migration 0006)

`0006` only adds the table `worker_tasks`, so the version before it can go on working. Then choose one way:

- **The worker.** `docker compose up -d worker`, and remove `reconcile` from cron. If the [first report of refunds and disputes](#release-with-refunds-and-disputes-migrations-0003-and-0004) is read and applied, set `WORKER_ARGS=--apply-reversals` in `.env`. Without it the worker writes them to the log and changes nothing for them.
- **Cron.** Nothing changes. Do not start the worker: `docker compose up -d --scale worker=0`.

Both at the same time are safe for the money, but Stripe is asked twice.

## Daily work

- **Migrations.** The `migrate` service runs `alembic upgrade head` before `api` starts. For a new migration run `alembic revision -m "..."` (the template is `migrations/script.py.mako`), then `alembic check` must say "No new upgrade operations detected".
- **Reconcile.** `docker compose exec api python -m app.cli reconcile --older-than 15m` goes through all `pending` top-ups older than the limit and prints `topup_id status` for each. Then it reads the refunds and disputes created at Stripe in the last 120 days (`--reversals-within 120d`).
  - **Without `--apply-reversals` it only reports them** and changes no row for them. `would_apply` is a refund or dispute that is not in the wallet yet, with the balance and the debt after it.
  - With `--apply-reversals` it applies them and prints those that changed something or did not fit. This is the line for cron, after the [first run](#release-with-refunds-and-disputes-migrations-0003-and-0004): `reconcile --older-than 15m --apply-reversals`. The worker does the same without cron.
  - `unknown` is a payment that is not a top-up. `mismatch` needs a person, for example a dispute that is `lost` at Stripe after it was won and given back. If it is gone in the next run, an event arrived during the first one.
  - A pending top-up that turns out to be paid gets its credit and its refunds together, with or without the option.
  - It also names the webhook endpoints whose API version is older than `2024-10-28.acacia` or not known.
  - `database_busy` is a wallet that stayed locked for longer than the lock timeout. The run goes on without it.
  - The exit code is 1 if Stripe was not available or a wallet was busy, so something is left for the next run.
- **The worker.** `docker compose logs -f worker` shows every sweep and every top-up. `docker compose up -d --scale worker=2` starts a second one.
  - `docker compose exec api python -m app.cli tasks` prints the tasks that were given up and those that failed and will be tried again, with the last error. The exit code is 1 if something was given up, so a monitor can call it.
  - When the reason is repaired: `python -m app.cli tasks --retry TOPUP_ID`, or `--retry all`. This is always safe, because the state is read from Stripe again.
  - A task that was given up disappears by itself if the top-up is settled in another way.
  - `no answer from the queue` in the log: the database is away. The worker waits, at most 30 seconds between two tries, and goes on without a restart.
  - The worker does not look at the API version of the webhook endpoints. Run `reconcile` once after a change at Stripe.
- **The Stripe library.** `pyproject.toml` allows one major version. The library sends its own [API version](https://docs.stripe.com/sdks/versioning) with every request, so a new major version can change the answers of Stripe. Raise it by hand, read its changelog and run the tests. The API version of the webhook endpoint is separate.
- **What to look at when something is wrong.** `stripe_events` with `outcome = 'mismatch'`, `topups` that are `pending` for longer than the reconcile limit, `failure_code` of top-ups, and the `WARNING` and `ERROR` lines of the `wallet.topups` logger. Secrets, tokens and card data are not written to the logs.
- **Find a payment that was not credited.** `intent_id` is the PaymentIntent at Stripe:
  ```sql
  SELECT created_at, topup_id, intent_id, event_type, detail
  FROM stripe_events WHERE outcome = 'mismatch' ORDER BY created_at DESC;
  ```
- **Refunds, disputes and debts.** Every refund and dispute of a top-up with its state, and the wallets that owe money:
  ```sql
  SELECT id, kind, state, amount_cents, taken_cents, topup_id FROM topup_reversals ORDER BY updated_at DESC;
  SELECT owner_id, debt_cents FROM wallets WHERE debt_cents > 0 ORDER BY debt_cents DESC;
  ```
- **Compare the balances with the ledger.** The triggers of migration `0005` watch every change since that migration. A difference that is older, or that was made while they were disabled, is found by this query. It must return no rows; run it once before `0005`:
  ```sql
  SELECT w.id, w.balance_cents, w.debt_cents, w.last_seq, count(e.seq) AS entries, coalesce(sum(e.delta_cents), 0) AS ledger
  FROM wallets w LEFT JOIN ledger_entries e ON e.wallet_id = w.id
  GROUP BY w.id
  HAVING w.balance_cents - w.debt_cents <> coalesce(sum(e.delta_cents), 0) OR w.last_seq <> count(e.seq);
  ```
- **`503` answers.** `provider_unavailable` means that Stripe did not answer. `database_busy` means a lock timeout, no retries left or no free connection; it has `Retry-After: 1`, and the `WARNING` line of the `wallet` logger names the reason. In all cases the client repeats the request with the same `Idempotency-Key`. Many lines with `no free connection` mean that the pool is too small or that one wallet holds it.
