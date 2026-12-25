# Tests

The numbers here come from commands that are given next to them.

## The demo script

[`scripts/demo.sh`](../scripts/demo.sh) needs Docker with Compose v2 and bash. It starts a throwaway stack ([`scripts/demo/compose.yml`](../scripts/demo/compose.yml)): PostgreSQL 17 and a Python 3.12 test image, under a unique Compose project. It has no published ports, keeps its data in memory (tmpfs), and uses an internal network without internet access, the in-process Stripe mock and no real keys. It does not read `DATABASE_URL`, `TEST_DATABASE_URL` or `.env` of the host.

It waits for a `pg_isready` health check, runs `alembic upgrade head` and `alembic check`, runs pytest, removes everything it created, and exits with the code of pytest. A database that never becomes ready is also a failure.

| Command | What it runs |
| --- | --- |
| `scripts/demo.sh` | $100 against two orders of $80: 3 tests |
| `scripts/demo.sh --full` | All 272 tests at READ COMMITTED |
| `scripts/demo.sh --isolation "repeatable read"` | All 272 tests at another isolation level (also `serializable`) |
| `scripts/demo.sh -- ARGS` | pytest with your arguments |

[CI](../.github/workflows/ci.yml) runs `ruff check .`, the first two commands, and the third one for both levels. It runs on every pull request and on every push to `main`.

The first two commands together took 69 seconds in CI with the image download (job `transaction-guarantees` of [this run](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/runs/51393349742)).

## Without the demo script

```bash
docker compose up -d db     # only PostgreSQL is needed
.venv/bin/pytest            # Windows: .venv\Scripts\python -m pytest
.venv/bin/ruff check .
```

- The tests create their own database `wallet_test` (`DROP ... WITH (FORCE)`, then `CREATE`) and run the Alembic migrations on it. The main database `wallet` is not touched. `TEST_DATABASE_URL` sets another address.
- Before the first connection [`tests/support/safety.py`](../tests/support/safety.py) checks that the database may be dropped: it is PostgreSQL, the name ends in `_test`, the host is local (`127.0.0.1`, `localhost`, `::1`, a socket) or exactly the one in `TEST_DATABASE_ALLOW_HOST`, and it is not the database from `DATABASE_URL`. Otherwise pytest stops with code 4 and nothing is touched.
- Use `127.0.0.1`, not `localhost`. On Windows `localhost` tries `::1` first, Docker listens on IPv4 only, and every new connection waits about 2 seconds.
- The application runs in the same process (ASGI), so a test can pause a transaction in the middle. Every request still has its own `AsyncSession` and its own connection from the pool, so the races use real PostgreSQL locks. The Stripe mock is in the process too. Its signed webhooks go through the real `/webhooks/stripe` route and the signature check.

## What is checked after every test

[`tests/conftest.py`](../tests/conftest.py) and [`tests/support/invariants.py`](../tests/support/invariants.py) check the whole database in one REPEATABLE READ snapshot:

- `balance_cents - debt_cents = SUM(delta_cents)`, neither is negative and one is zero, for every wallet, and only a `reversal` pushes the sum below zero;
- the entries are numbered `1..last_seq` without gaps;
- a `succeeded` top-up has exactly one credit of its amount, a `pending` or `failed` one has none, and every entry belongs to its own wallet;
- `reversed_cents` of a top-up is the sum of its open and lost refunds and disputes, at most its amount, and every refund and dispute has taken what its ledger entries say;
- the entries and the version of every order match its status: `created` has none, `paid` and `fulfilled` have one `debit`, `cancelled` has a `debit` and then a `refund`, and the amounts equal the price;
- every stored command result points at an entry of the right kind;
- no transaction was re-run because of a deadlock or a lock timeout, and at READ COMMITTED also not because of a serialization failure. A re-run fails the test even if it helped.

## $100 against two orders of $80

A customer with $100 presses "Pay" on two orders of $80 from a phone and a laptop almost at the same time. Code that reads the balance, checks it and then subtracts lets both payments through, because both transactions read $100.

[`test_two_80_orders_against_100_deterministic`](../tests/test_orders_race.py) builds exactly this race, without relying on luck:

1. It tops up the wallet with 10,000 cents through the full Stripe path (PaymentIntent, confirmation, signed webhook) and creates two orders of 8,000.
2. It starts the payment of order A and stops that transaction right after `SELECT ... FOR UPDATE` on the wallet (`Gate` in [`tests/support/sync.py`](../tests/support/sync.py)). It remembers the PID of its backend.
3. It starts the payment of order B and waits until `pg_blocking_pids` shows that PostgreSQL holds B behind the lock of A (`wait_blocked_by` in the same file).
4. It lets A go and checks both answers: A is `200 paid`, B is `409 insufficient_funds` with a balance of 2,000 in its snapshot, order B is still `created`, and the ledger has one `debit` of -8,000, which belongs to A.
5. The parameter `[B]` repeats this in the other order. `test_two_80_orders_against_100_free_race` starts both payments behind a barrier 15 times without a chosen winner.

```bash
scripts/demo.sh
.venv/bin/pytest tests/test_orders_race.py -k two_80 -v     # with your own PostgreSQL
```

**Does the test catch the mistake?** Remove the lock: in `_locked` in [`app/services/locking.py`](../app/services/locking.py) replace `stmt.with_for_update().execution_options` by `stmt.execution_options` and run `pytest tests/test_orders_race.py`. Then 11 of the 14 tests fail: all ten that wait for a blocked backend, with `expected 1 backend(s) blocked by pid ..., got []`, and the burst of parallel requests. Each of the ten waits 10 seconds for the block, so this takes about two minutes.

The free races stay green without the lock, and this is expected: a second line of defence still stops the double payment. Both transactions try to insert an entry with the same `(wallet_id, seq = last_seq + 1)`, the second one gets a primary key conflict, runs again, reads the new balance and refuses. So the lock order is proved by the deterministic tests, and the unique indexes with `CHECK (balance_cents >= 0)` are insurance against a mistake in the code.

## A worker that is killed

The tests of [`test_worker_crash.py`](../tests/test_worker_crash.py) start `python -m app.cli worker` as a process of its own, with its own connections, against the same database and the same Stripe mock, now over HTTP.

1. A payment succeeds at the mock, and its webhooks are lost.
2. The worker is started through [`tests/support/worker_process.py`](../tests/support/worker_process.py). It wraps one function, so that the whole process stands still at one place, for example after the insert of the ledger entry and before the commit. Nothing in `app` knows about it.
3. The test checks the balance at this moment, so it is clear on which side of the commit the place is. Then it sends SIGKILL.
4. A normal worker starts. When the task is gone, the ledger must have exactly one credit, and the balance must match it.

`DatabaseProxy` in [`tests/support/worker.py`](../tests/support/worker.py) is a small TCP proxy between one worker and PostgreSQL. Closing it takes the database away from this worker only. The tests that send SIGTERM are skipped on Windows, which has no such signal for another process; CI runs them.

**Do the tests catch a mistake?** In [run 51646708304](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/runs/51646708304) each job broke one line of the worker and ran the 35 tests of the two files. It is red on purpose, and its workflow is not in the repository any more.

| The worker | Failed tests |
| --- | --- |
| Confirms a task before the work is done, as Celery does by default | 14. In two of them the worker without `--apply-reversals` lost a refund: the wallet had 5,000 instead of 3,000 |
| Takes a task without a lease | 2 |
| Does not check whose lease it is when it finishes a task | 2 |
| Does not count the attempt when it takes a task | 11 |
| Ignores SIGTERM | 8 |
| Ends when the database is away | 2 |

## Isolation levels

The service does not set an isolation level for its writes, so they run at the server default, `default_transaction_isolation`. The design relies on READ COMMITTED: after waiting for `FOR UPDATE`, the next statement sees what the other transaction committed. At REPEATABLE READ and SERIALIZABLE the snapshot is taken by the first statement and can be [older than the lock](https://www.postgresql.org/docs/17/applevel-consistency.html#NON-SERIALIZABLE-CONSISTENCY).

`TEST_ISOLATION` sets the level of the test database, and the test stand checks that the connections of the application really have it. At the two stricter levels the tests showed two things.

1. **A real fault, fixed.** A `/cancel` waited for the wallet lock while a webhook recorded a payment with a wrong amount for the same top-up. The webhook only locked the wallet and top-up rows and did not change them, so PostgreSQL let the cancel go on with its old snapshot. It did not see the payment and answered `failed`. At SERIALIZABLE PostgreSQL found the conflict itself, at REPEATABLE READ it did not. Now the webhook changes the top-up row (`updated_at`), so the waiting transaction is re-run and sees the payment. Test: [`test_cancel_waiting_behind_a_mispaid_event_does_not_close_the_topup`](../tests/test_webhooks.py).
2. **More retries are needed.** When a transaction changes a wallet, all transactions that wait for this wallet get `40001` and run again. With the default 3 attempts the burst test ends with `503 database_busy` for some requests. No money is lost or doubled, and the client may repeat with the same key. The test stand uses 30 attempts at these levels. The first line below shows the `503`, the second one passes:

```bash
TEST_ISOLATION="repeatable read" TX_RETRY_ATTEMPTS=3 .venv/bin/pytest tests/test_orders_race.py -k burst
TEST_ISOLATION="repeatable read" .venv/bin/pytest tests/test_orders_race.py -k burst
```

The run before the fixes is [51392518065](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/runs/51392518065), the first one after them is [51393349742](https://github.com/foxfordkz-cyber/stripe-wallet-service/actions/runs/51393349742). READ COMMITTED stays the recommended level.

Not tested: at SERIALIZABLE PostgreSQL may also cancel one of the short reads without a lock that find the wallet of a webhook. They are not retried. The webhook would get a `5xx`, and Stripe would send it again.

## What each file checks

`pytest --collect-only -q` lists all tests.

| File | Tests | What it checks |
| --- | --- | --- |
| [test_orders_race.py](../tests/test_orders_race.py) | 14 | $100 against two orders of $80, in both orders and in 15 free races. `pay` with `cancel` in all three outcomes and in a free race. A repeated payment against the first cancel. `cancel` with `fulfill`. A held wallet does not slow another one. A burst of 64 and then 32 parallel requests on 4 wallets |
| [test_orders_idempotency.py](../tests/test_orders_idempotency.py) | 11 | Repeats from one and two devices, a lost answer (the repeat returns the result with a fresh snapshot), a double cancel and spending the refund, `409 idempotency_conflict`, a foreign order is `404` before the key check, an old refusal is replayed, a new key works after a top-up |
| [test_topups.py](../tests/test_topups.py) | 23 | The secret comes only after binding, amounts are checked without rounding, a closed page and three top-ups, a declined card and a second card, `processing`, Stripe unavailable and a final refusal, cancel of an unbound top-up, no secret for a PaymentIntent that does not match, cancel against a confirmation, pages and ownership |
| [test_webhooks.py](../tests/test_webhooks.py) | 30 | A wrong, foreign, old, missing or not ASCII signature gives `400` and changes nothing. Repeats, a new event ID, a parallel reconcile and an old `payment_failed` give one credit. Late events. Signed events that do not match (amount, `amount_received`, currency, `livemode`, another PaymentIntent) move no money. A mispaid top-up is not closed as `failed`, and its retry returns no secret. `payment_intent.created` restores the binding |
| [test_reconcile.py](../tests/test_reconcile.py) | 13 | A lost webhook, `processing` without webhooks, a lost create answer (repeat with the same Stripe key), the 24-hour window (`provider_unbound` without a second create), the batch run of the CLI, also with many abandoned top-ups, with Stripe down and with a wallet that stays locked |
| [test_reversals.py](../tests/test_reversals.py) | 49 | Refunds and disputes made at Stripe: every rule of [architecture.md, section 4](architecture.md#refunds-and-disputes-made-at-stripe), the debt, all 24 orders of four events in two scenarios, repeats, a refund against a payment in both orders and in 10 free races, a refund against a dispute, lost events, events that do not fit, a crash before the commit, the constraints of the database |
| [test_reversal_rules.py](../tests/test_reversal_rules.py) | 9 | The main rules for refunds and disputes on plain rows without a database: the amount, the state that only goes forward, the debt, a refund before the success, and `FOR UPDATE` in every query of the lock order |
| [test_stripe_gateway.py](../tests/test_stripe_gateway.py) | 8 | stripe-python against the HTTP mock on a local port: lists of refunds and disputes page by page, no answer from Stripe, the control routes, the `reconcile` command: it only reports refunds and disputes until it may apply them, it names endpoints with an old API version, and it ends with exit code 1 if a wallet was busy. `pyproject.toml` allows one major version of stripe-python |
| [test_worker_crash.py](../tests/test_worker_crash.py) | 15 | The worker is killed with SIGKILL at 12 places of a reconcile, 14 combinations of a place and a problem, and the next one ends the work: one credit, one refund, one PaymentIntent. A task that kills its worker every time is given up |
| [test_worker.py](../tests/test_worker.py) | 20 | Two workers with a chosen and a free order, a worker that is frozen longer than its lease, cron and a worker together, a database and a Stripe that go away, a task that always fails and its list, the pauses, lost refunds with and without `--apply-reversals`, SIGTERM for the worker and for uvicorn |
| [test_ledger_immutability.py](../tests/test_ledger_immutability.py) | 18 | Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE`, and how the table owner can bypass them. The database refuses a second credit, a negative balance, and at the commit a balance and entries that do not change together. A crash after the ledger insert and before the commit (in a payment and in a webhook) leaves no trace, and a retry applies the effect once |
| [test_migrations.py](../tests/test_migrations.py) | 6 | Migration `0002` on a database with entries: up, down, up again and down to an empty schema. Migration `0003`: up, down and up again. Its downgrade is refused if a refund or dispute is stored. It gives up when a table stays locked, and the old rows are checked only by `0004`, while another transaction writes. Migrations `0005` and `0006`: up, down and up again. The rows do not change |
| [test_security.py](../tests/test_security.py) | 38 | Wallets are separated (foreign orders and top-ups are `404`, a foreign cursor is empty), signatures cover the raw bytes, `/internal/*` needs the exact service token, `/control/*` is not in the API, no start with empty or placeholder secrets and real Stripe, no secrets in logs and error bodies, `no-store`, broken cursors give `422`, amount limits |
| [test_limits.py](../tests/test_limits.py) | 6 | No free connection is `503` with `Retry-After` for a read, a write and a webhook, and the lock timeout frees the connections of a hot wallet. PostgreSQL ends a stuck transaction and frees its wallet. A webhook of exactly 1 MiB is accepted, one byte more is `413`, also without or with a false `Content-Length` |
| [test_db_safety.py](../tests/test_db_safety.py) | 12 | The guard of the test database accepts only a disposable `*_test` on a local or named host, and refuses `wallet`, `postgres`, names with quotes, remote hosts, other databases than PostgreSQL and the address from `DATABASE_URL` |

The number of tests over time, from `pytest --collect-only -q` on each commit: 71 at `ce32a18`, 110 at `c5b6616` and `9a8dbb4`, 122 after pull request #1 (`82db4fa`), 142 after #6 (`754bed2`), 150 after #7 (`5fe4a0f`), 222 after #9 (`0fa8488`), 236 after #11 (`77039f2`), 272 now. Older versions of the README also said 109; that number was one too low.
