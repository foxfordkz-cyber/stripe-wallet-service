# Stripe Wallet Service

[![CI](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/workflows/ci.yml)

A backend for a digital wallet in USD. A customer tops up the wallet by card through Stripe, pays for orders from the balance, and gets a full refund to the wallet when an order is cancelled. If the payment is later refunded or disputed at Stripe, the wallet gives the money back. Every balance change is a row in an append-only ledger, written in the same PostgreSQL transaction as the change itself.

Python 3.12, FastAPI, SQLAlchemy 2 (async), PostgreSQL 17, Alembic, stripe-python.

It is a test assignment, not a running product. Stripe is replaced by a local mock in all automatic tests.

## Check it in one command

You need Docker with Compose v2 and bash.

```bash
git clone https://github.com/foxfordkz-cyber/stripe-wallet-service && cd stripe-wallet-service
scripts/demo.sh          # $100 on the wallet, two orders of $80 paid at the same time
scripts/demo.sh --full   # all 236 tests
```

The script starts PostgreSQL 17 and a test container, runs the migrations and the tests, and removes everything it created. It publishes no ports and does not read your `.env` or `DATABASE_URL`. The exit code is the one of pytest.

The first command prints this (the process numbers differ):

```text
test_two_80_orders_against_100_deterministic[A]
  pg_blocking_pids: backend(s) [127] wait for the wallet row lock held by backend 126 (pay)
  A paid 8000, the other got 409 insufficient_funds; balance 2000, one debit; invariants checked next
PASSED
...
3 passed
```

So the second payment really waited for the first one inside PostgreSQL, then saw $20 and was refused.

## How the money moves

```mermaid
sequenceDiagram
    autonumber
    participant A as Customer app
    participant W as Wallet service
    participant D as PostgreSQL
    participant S as Stripe
    A->>W: top up 10000
    W->>D: top-up is pending
    W->>S: create PaymentIntent
    W->>D: save its ID
    W-->>A: client_secret
    A->>S: pay by card
    S->>W: signed webhook, or reconcile asks Stripe
    W->>D: topup +10000, top-up succeeded
    A->>W: pay an order of 8000
    W->>D: debit -8000, order paid
    A->>W: cancel the order
    W->>D: refund +8000, order cancelled
```

- Steps 8, 10 and 12 are one transaction each: the ledger entry, the balance and the new status are committed together or not at all.
- Each of these transactions first locks the wallet row with `SELECT ... FOR UPDATE`. Operations on one wallet go one after another, different wallets do not wait for each other.
- Stripe is never called inside a transaction, so a slow answer from Stripe does not hold a lock.
- `pay` and `cancel` store their result under the client's `Idempotency-Key`. A repeat returns the stored result and moves no money.

## Guarantees and their tests

| Guarantee | Test |
| --- | --- |
| Two payments cannot spend the same money | [`test_two_80_orders_against_100_deterministic`](tests/test_orders_race.py), [`test_two_80_orders_against_100_free_race`](tests/test_orders_race.py) |
| One order is charged once and refunded once, also from two devices | [`test_two_devices_same_key_pay_once`](tests/test_orders_idempotency.py), [`test_two_devices_different_keys_pay_once`](tests/test_orders_idempotency.py), [`test_double_cancel_from_two_devices_then_spend_the_refund`](tests/test_orders_idempotency.py) |
| A top-up is credited once, whatever webhooks are repeated or late | [`test_duplicates_new_event_id_reconcile_and_stale_failure_credit_once`](tests/test_webhooks.py), [`test_stale_events_after_success_change_nothing`](tests/test_webhooks.py) |
| Only a signed event with the right amount, currency and PaymentIntent adds money | [`test_bad_signature_is_rejected_and_changes_nothing`](tests/test_webhooks.py), [`test_signed_but_mismatching_success_moves_no_money`](tests/test_webhooks.py) |
| A lost webhook does not lose the payment: `reconcile` finds it | [`test_lost_success_webhook_is_closed_by_reconcile`](tests/test_reconcile.py), [`test_abandoned_topups_do_not_hide_a_lost_webhook`](tests/test_reconcile.py) |
| A refund or dispute at Stripe reduces the wallet, a failed refund or a won dispute gives the money back | [`test_partial_refunds_add_up_to_the_whole_topup`](tests/test_reversals.py), [`test_dispute_takes_the_money_when_it_opens`](tests/test_reversals.py), [`test_refund_that_did_not_reach_the_customer_is_given_back`](tests/test_reversals.py) |
| If that money is already spent, the rest is a debt and the wallet cannot pay until it is covered | [`test_debt_blocks_payments_until_new_money_covers_it`](tests/test_reversals.py), [`test_refund_during_a_payment`](tests/test_reversals.py) |
| Repeated, late or reordered refund and dispute events end with the same balance | [`test_every_order_of_events_ends_in_the_same_place`](tests/test_reversals.py), [`test_repeated_refund_events_and_reconcile_take_once`](tests/test_reversals.py) |
| `reconcile` also finds a lost refund or dispute | [`test_reconcile_finds_a_lost_refund_and_a_lost_win`](tests/test_reversals.py), [`test_cli_reconcile_applies_a_lost_refund`](tests/test_stripe_gateway.py) |
| A lost answer from Stripe does not create a second PaymentIntent | [`test_client_retry_after_a_lost_create_response_gets_the_same_intent`](tests/test_topups.py) |
| `client_secret` is returned only for a PaymentIntent that matches the top-up and is not paid | [`test_mismatched_create_intent_never_exposes_client_secret`](tests/test_topups.py), [`test_retry_of_a_mispaid_topup_never_returns_the_secret`](tests/test_webhooks.py) |
| A top-up with a payment on record is not closed as `failed` | [`test_mispaid_unbound_topup_is_not_closed_as_failed`](tests/test_webhooks.py), [`test_cancel_waiting_behind_a_mispaid_event_does_not_close_the_topup`](tests/test_webhooks.py) |
| A crash before the commit leaves nothing behind, and a retry works | [`test_crash_inside_payment_transaction_leaves_no_trace`](tests/test_ledger_immutability.py), [`test_crash_inside_webhook_transaction_then_redelivery_applies_once`](tests/test_ledger_immutability.py) |
| A worker that is killed while it looks for lost payments credits them once after the restart, also if two workers run | [`test_worker_crash.py`](tests/test_worker_crash.py), [`test_two_workers_never_take_the_same_topup`](tests/test_worker.py) |
| `UPDATE`, `DELETE` and `TRUNCATE` on the ledger are refused by the database | [`test_ledger_rejects_update_and_delete`](tests/test_ledger_immutability.py), [`test_ledger_rejects_truncate`](tests/test_ledger_immutability.py) |
| A balance cannot change without a ledger entry for the same amount, also not by hand in SQL | [`test_database_refuses_a_balance_that_the_ledger_does_not_explain`](tests/test_ledger_immutability.py) |
| A customer cannot see or change another customer's orders and top-ups | [`test_another_customer_cannot_touch_my_orders_or_topups`](tests/test_security.py) |
| A held wallet does not block another wallet | [`test_held_wallet_does_not_block_another_wallet`](tests/test_orders_race.py) |

After every test the whole database is checked in one snapshot ([`invariants.py`](tests/support/invariants.py)): each balance minus debt equals the sum of its ledger entries, no balance is negative, the entries are numbered without gaps, and they match the orders, the top-ups, and the refunds and disputes at Stripe.

[CI](.github/workflows/ci.yml) runs all tests on every pull request and every push to `main`, at three isolation levels: READ COMMITTED (the PostgreSQL default), REPEATABLE READ and SERIALIZABLE. For what each failure looks like to the client, see [docs/failure-modes.md](docs/failure-modes.md).

## Run the service

```bash
docker compose --profile mock up -d --build   # PostgreSQL, migrations, API on :8000, worker, Stripe mock on :12111
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/smoke.py             # top up, pay, cancel, check the history
docker compose --profile mock down            # add -v to delete the data
```

On Windows use `python -m venv .venv` and `.venv\Scripts\python` instead. The API description is at http://127.0.0.1:8000/docs. The secrets in `docker-compose.yml` are public placeholders; with the real Stripe address the service refuses to start with them.

Requests by hand, real Stripe test keys, settings, `reconcile` and searching for a lost payment: [docs/operations.md](docs/operations.md).

To run the tests without the demo script:

```bash
docker compose up -d db
.venv/bin/pytest        # creates and drops its own database, wallet_test
.venv/bin/ruff check .
```

## What is not covered

- **Real Stripe.** The code uses the official library, but no automatic test talks to Stripe, and the mock covers only the part of PaymentIntents, refunds and disputes used here. Test mode only: a live PaymentIntent is treated as a mismatch.
- **What to do about a debt.** It blocks payments and is paid by the next money that comes in. Only a line in the log reports it. There is no write-off, an order that is paid but not delivered is not stopped, and the dispute fee of Stripe is not counted.
- **Payments with a wrong amount.** They are recorded and logged as errors, but there is no alert and no command to credit or close them. A person has to look.
- **A lost webhook is found late.** The worker (or `reconcile` from cron) looks every 15 minutes at top-ups that are older than 15 minutes. Lost refunds and disputes are only reported until `--apply-reversals` is set. Nobody gets an alert when the worker gives a task up.
- **The owner of the tables can bypass the ledger triggers.** They stop a wrong query, not an administrator. Production needs a separate database role.
- **Stricter isolation levels need more retries.** The results stay correct, but with the default 3 attempts a burst on one wallet gives some clients `503`, and they have to repeat the request.
- **No partial refunds of an order, withdrawals, other currencies, metrics or rate limits.** Load was not measured.

The full list with reasons: [docs/architecture.md, section 7](docs/architecture.md#7-assumptions-and-known-limits).

## Where things are

| Path | What is there |
| --- | --- |
| [app/services/locking.py](app/services/locking.py) | The one lock order used by every write |
| [app/services/orders.py](app/services/orders.py), [topups.py](app/services/topups.py), [reversals.py](app/services/reversals.py), [ledger.py](app/services/ledger.py) | Order states, top-ups and Stripe results, refunds and disputes at Stripe, ledger entries |
| [app/worker.py](app/worker.py), [app/services/tasks.py](app/services/tasks.py) | The worker that runs `reconcile` without cron, and its queue in PostgreSQL. [Why not Celery](docs/decision-queue.md) |
| [app/db.py](app/db.py) | Transactions and their retries |
| [stripe_mock/](stripe_mock) | The Stripe mock: signed webhooks, lost answers, declined cards, refunds, disputes |
| [docs/architecture.md](docs/architecture.md) | Design: tables, states, locks, API, decisions, limits |
| [docs/testing.md](docs/testing.md) | How the race tests work, isolation levels, what each test file checks |
| [docs/failure-modes.md](docs/failure-modes.md) | What can go wrong, what happens, which test shows it |
| [docs/operations.md](docs/operations.md) | Running, settings, real Stripe keys, reconcile |
| [docs/agent-sessions.md](docs/agent-sessions.md) | The project was built with AI agents; what the logs in `agent_sessions/` contain |
