# Architecture: a digital wallet with top-ups through Stripe

**Main guarantee.** PostgreSQL commits the balance change, the status of the order or top-up and the ledger entry in one transaction. Operations of one customer lock the wallet row one after another. Operations of different customers can run in parallel.

With a balance of 10,000 cents and two orders of 8,000, the first transaction takes 8,000. The second one waits for the lock, sees 2,000 and refuses. The ledger gets exactly one debit.

Contents: [scope](#scope), [1. Data](#1-data-and-constraints), [2. Order states](#2-order-states), [3. Transactions](#3-transactions-and-idempotency), [4. API and top-ups](#4-http-api-and-top-ups), [5. Tests](#5-integration-tests), [6. Decisions](#6-key-decisions), [7. Limits](#7-assumptions-and-known-limits), [8. Layout](#8-project-layout).

## Scope

- One customer has one wallet in USD, created in advance with a zero balance. The owner is taken from a verified token. A phone and a laptop work with the same wallet.
- The price comes from the server catalogue by `sku` and is fixed when the order is created. Payment and refund are always for the full amount. The refund goes to the wallet and can be spent as soon as the transaction is committed. Stripe takes part only in top-ups and in what happens to them later: refunds and disputes.
- Delivery of the digital product means that access is open when the order is `fulfilled` in the same database. If an external system delivers, it needs its own protocol. Partial refunds of an order and withdrawals are out of scope.
- Docker Compose runs PostgreSQL, the Alembic migrations and FastAPI, and a Stripe mock for local work. The API and the worker start after the migrations succeed. Customers and webhooks are served inside their HTTP request; only [the worker](#the-worker) runs in the background, to find what a lost webhook left behind.

### Simplifications for the test assignment

The scope was planned for 8 to 16 hours. The guarantees of section 1 and the order states are complete. Only the Stripe integration and the protection in operation are simpler.

| Simplification | Price | How to get the full version |
| --- | --- | --- |
| `POST /v1/topups` creates the PaymentIntent inside the request | The request waits for Stripe. If Stripe is not available, the client gets `503` and repeats with the same key | Create it in a background worker, the client polls the status |
| A webhook applies its result at once, in one transaction. A lost webhook is closed by `reconcile` | Until the next sweep of the worker or of cron the top-up is `pending`, by default for up to 30 minutes | A queue of `stripe_events` with states, so that a webhook only stores the event |
| No separate database role for `ledger_entries` | The code and the triggers keep the ledger unchanged. They stop a wrong query, but the table owner can disable or drop them | An application role with only `SELECT` and `INSERT` on the ledger, Alembic under the schema owner |

## 1. Data and constraints

All money fields are **`BIGINT` in cents**. HTTP carries integers, and fractions are refused without rounding. The currency is always `usd`. IDs of domain objects are `UUID`, request keys and Stripe IDs are `TEXT`, times are `TIMESTAMPTZ`. Every table has `created_at`; `orders` and `topups` also have `updated_at`. Fields are required unless marked with `?`. `CHECK` limits the values of statuses and kinds.

| Table | Main fields | Keys and constraints |
| --- | --- | --- |
| `wallets` | `id`, `owner_id`, `balance_cents`, `debt_cents`, `last_seq BIGINT` | `PK(id)`, `UNIQUE(owner_id)`, `CHECK(balance_cents >= 0)`, `CHECK(debt_cents >= 0)`, `CHECK(balance_cents = 0 OR debt_cents = 0)`, `CHECK(last_seq >= 0)`. All three numbers start at zero |
| `orders` | `id`, `wallet_id`, `sku`, `amount_cents`, `status`, `version BIGINT`, `create_key` | `PK(id)`, `UNIQUE(wallet_id, id)`, `UNIQUE(wallet_id, create_key)`. The price is above 0. The version starts at 1 and grows with every transition |
| `topups` | `id`, `wallet_id`, `amount_cents`, `status`, `create_key`, `stripe_payment_intent_id?`, `failure_code?`, `reversed_cents` | `PK(id)`, `UNIQUE(wallet_id, id)`, `UNIQUE(wallet_id, create_key)`, `UNIQUE(stripe_payment_intent_id)`. The amount is from 50 to 99,999,999 cents, the limits for [payments in USD](https://docs.stripe.com/api/payment_intents/create). `succeeded` needs a bound PaymentIntent. `reversed_cents` is what refunds and disputes have taken back, from 0 to the amount, and above 0 only for `succeeded` |
| `topup_reversals` | `id TEXT` (the Stripe ID of the refund or dispute), `wallet_id`, `topup_id`, `kind` (`refund` or `dispute`), `amount_cents`, `state`, `taken_cents` | `PK(id)`, `UNIQUE(wallet_id, topup_id, id)`. States are described in [section 4](#refunds-and-disputes-made-at-stripe). `taken_cents` is what the ledger holds for this row now: from 0 to the amount, and above 0 only in the states `pending` and `taken` |
| `ledger_entries` | `wallet_id`, `seq BIGINT`, `kind`, `delta_cents`, `order_id?`, `topup_id?`, `reversal_id?` | `PK(wallet_id, seq)`, `seq > 0`. Sign, source and uniqueness of each entry are described below |
| `order_commands` | `wallet_id`, `action` (`pay` or `cancel`), `request_key`, `order_id`, `http_status`, `result_code`, `effect_seq?` | `PK(wallet_id, action, request_key)`. Stores the result of a command, also a refusal. On success `(wallet_id, effect_seq)` points at the ledger entry. Several keys may point at one entry |
| `stripe_events` | `event_id TEXT`, `event_type`, `intent_id`, `topup_id?`, `outcome`, `detail?` | `PK(event_id)` removes repeated deliveries. Outcomes are `applied`, `ignored`, `mismatch`. The row is inserted in the transaction that applies the event. One PaymentIntent may have several events, also those of its refunds and disputes: then `detail` has the Stripe ID, status and amount |
| `worker_tasks` | `key TEXT`, `kind`, `topup_id?`, `run_at`, `attempts`, `lease?`, `last_error?`, `gave_up_at?` | `PK(key)`, where the key is the top-up ID or the name of a sweep, so a top-up has at most one task. Holds no money and can be deleted at any time: [the worker](#the-worker) fills it again. No foreign key to `topups`, because its check would wait for the lock of a busy top-up |

`wallet_id` in the domain tables points at `wallets.id`. The composite foreign keys `(wallet_id, order_id)` and `(wallet_id, topup_id)` point at the pairs `(wallet_id, id)`, so an entry cannot belong to an order or top-up of another wallet. In the same way `(wallet_id, topup_id, reversal_id)` points at `topup_reversals`. Nothing is deleted by cascade. `stripe_events` keeps the IDs of Stripe without foreign keys, because an event that does not match is stored too.

### The append-only ledger

`ledger_entries` is **append-only**. There is no separate database role: the application and Alembic use one user. Two things keep the ledger unchanged. In the code, the ledger is reachable only through the function that adds an entry and through reads. The migrations create two triggers on `ledger_entries`, `BEFORE UPDATE OR DELETE` for rows and `BEFORE TRUNCATE` for the statement (a row trigger does not fire on `TRUNCATE`), and both stop the operation with an error. This protects from a mistake, not from the table owner or a superuser. Two more triggers (migration `0005`) run at every commit and tie the balance to the ledger: a change of `wallets` must be exactly the sum of the entries that it numbers, and a new entry must be included in `last_seq` of its wallet. So a wrong `UPDATE wallets` cannot make or lose money without an entry (`23514`). The check reads only the new entries, not the whole history. A refund adds a new row, and the original debit stays. Unfinished top-ups are visible in the list of top-ups, and refused payments in the answers to the commands. They do not appear in the money history.

| `kind` | Source and sign, checked by one `CHECK` | [Partial unique index](https://www.postgresql.org/docs/17/indexes-partial.html) |
| --- | --- | --- |
| `topup` | Only `topup_id` is set, `delta_cents > 0` | `UNIQUE(topup_id) WHERE kind = 'topup'` |
| `debit` | Only `order_id` is set, `delta_cents < 0` | `UNIQUE(order_id) WHERE kind = 'debit'` |
| `refund` | Only `order_id` is set, `delta_cents > 0`. A cancelled order, not a refund at Stripe | `UNIQUE(order_id) WHERE kind = 'refund'` |
| `reversal` | `topup_id` and `reversal_id` are set, `delta_cents < 0`. Stripe took money back | None: `taken_cents` of the reversal says what is already taken |
| `reversal_return` | `topup_id` and `reversal_id` are set, `delta_cents > 0`. A refund failed or a dispute was won | None, the same |

**Invariants after every commit**

1. For every wallet `balance_cents - debt_cents = COALESCE(SUM(delta_cents), 0)`, neither of the two is negative, and one of them is zero. Only a `reversal` may push the sum below zero. The stored balance lets a payment check the money without adding up the whole history. The entries are numbered from 1 to `last_seq` without gaps.
2. A `succeeded` top-up has exactly one credit of its amount. A `pending` or `failed` one has none.
3. The entries of an order match the table of transitions below. The debit and the refund equal the fixed price of the order.
4. For a `succeeded` top-up `reversed_cents` is the sum of its refunds and disputes in the states `pending` and `taken`, but at most its amount. For any other top-up it is zero. For every refund and dispute `taken_cents` is the opposite of the sum of its entries.

PostgreSQL checks the first invariant at the commit (migration `0005`), except that only a `reversal` may make a debt. The indexes limit the number of entries. That amounts and statuses agree between tables is the work of the common transaction code, and an independent check in the tests compares them in one snapshot. Lists of orders and top-ups use indexes on `(wallet_id, created_at, id)`. Reconcile uses a partial index on `topups(created_at) WHERE status = 'pending'`.

## 2. Order states

| Current status | Command and condition | Next status | Wallet change | All entries of this order afterwards |
| --- | --- | --- | --- | --- |
| No order yet | Create by `sku` | `created` | 0 | None |
| `created` | `pay`, enough money | `paid` | -price | One `debit` |
| `created` | `pay`, not enough money | `created` | 0 | None, refusal `409 insufficient_funds`, or `409 wallet_in_debt` if Stripe took back money that was already spent |
| `paid` | `cancel` | `cancelled` | +price | One `debit`, then one `refund` |
| `paid` | `fulfill` | `fulfilled` | 0 | One `debit` |

`cancelled` and `fulfilled` are final. Repeats do not raise the version of the order. For a command with a **new key** the current state decides:

- `pay` on `paid` or `fulfilled` returns `200 already_paid` and points at the first debit, even with a zero balance. `pay` on `cancelled` gets `409 order_cancelled`.
- `cancel` on `created` gets `409 not_paid`. The cancel is not queued. `cancel` on `fulfilled` gets `409 already_fulfilled`. `cancel` on `cancelled` returns `200 already_refunded` and points at the first refund.
- `fulfill` on `fulfilled` returns `200` and changes nothing. `fulfill` on `created` or `cancelled` gets `409`. There are no other transitions.

### Pay and cancel at almost the same time

The order is `created`, its price is `P`, the balance is `B`. Two new commands arrive and nothing else happens. The order is set by who gets the locks first. The HTTP answers may arrive in another order.

| Condition and order | Answer to pay | Answer to cancel | Order at the end | Balance | Entries of the order |
| --- | --- | --- | --- | --- | --- |
| `B >= P`, pay first | `200 paid` | `200 refunded` | `cancelled` | `B` | `debit -P`, `refund +P` |
| `B >= P`, cancel first | `200 paid` | `409 not_paid` | `paid` | `B - P` | `debit -P` |
| `B < P`, any order | `409 insufficient_funds` | `409 not_paid` | `created` | `B` | None |

If the order is already `paid`, a repeated pay and the first cancel end in `cancelled` with exactly one pair of entries, in any order. When cancel and fulfill race on a `paid` order, one of them wins. If fulfill wins, there is one debit. If cancel wins, there is one refund and the order can no longer be fulfilled.

**What the customer sees.** The answer to pay or cancel has `result_code`, on success the entry number `effect_seq`, and a snapshot with the order `version`, the balance and `last_seq`. The client compares order versions and wallet entry numbers separately. If two answers disagree, it asks `GET /v1/orders/{id}`, which returns the order, its entries and the balance from one snapshot. So a late "paid" answer does not hide a later refund.

## 3. Transactions and idempotency

Every concurrent task uses [its own SQLAlchemy AsyncSession](https://docs.sqlalchemy.org/en/20/orm/extensions/asyncio.html#using-asyncsession-with-concurrent-tasks). The design is made for PostgreSQL [READ COMMITTED](https://www.postgresql.org/docs/17/transaction-iso.html): after waiting, `SELECT ... FOR UPDATE` returns the current version of the row, and the following statements see everything committed before them. Locks are held until the end of the transaction. The code does not set the level, so a changed server default applies. The tests run at all three levels; what changes above READ COMMITTED is in [testing.md](testing.md#isolation-levels).

### One lock order

1. **Wallet.** Start a short transaction and read the `wallets` row by owner or by a checked `wallet_id` with `SELECT ... FOR UPDATE`. Webhook, reconcile and fulfill may first look up the wallet ID without locks. That lookup only finds the way.
2. **One order or one top-up.** Find the row by `(wallet_id, id)` with a separate `SELECT ... FOR UPDATE`. A missing own resource gives `404` before the command key is checked. For a create, check `(wallet_id, create_key)` and the parameters **before the insert**, and insert only if there is no such key. The ORM uses a fresh session and [refreshes loaded objects](https://docs.sqlalchemy.org/en/20/orm/queryguide/api.html#populate-existing). There must be no pending changes to flush before the locks are taken.
3. **Command or event.** For pay and cancel, look for a stored result under the key. If there is one, return it without a new transition. For a webhook, look for `event_id` in `stripe_events`. If the row exists, this is a repeated delivery: finish without changes. Reconcile has no event and skips this step. An event about a refund or dispute then locks the rows of `topup_reversals` of this top-up.
4. **Money.** Check the state transition, and for a new payment check the balance. To move money, raise `last_seq` by one, add an entry with this number and apply its `delta_cents` to the balance. Update the status and version of the order, or the status of the top-up. Store the command result, or the event with its outcome, in the same transaction.
5. **Commit.** Answer only after the commit. A refusal stores only the command result. A technical error rolls back everything, including the entry and the event row. A conflict on a unique index also rolls back the transaction, and the operation is checked again in a new one. The balance is never updated after a skipped insert.

All write paths, including refund, fulfill, create, webhook and reconcile, follow this [lock order](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-DEADLOCKS). There is one exception: an event for an unknown top-up has no wallet, so it is only stored. One transaction never holds a second wallet or a second order. A competitor for the same wallet waits at the first step, before it holds any other row, so these operations cannot form a waiting cycle. Two deliveries of one event also wait for each other at the wallet: the second one sees the row in `stripe_events` and changes nothing.

**Stripe outside transactions.** Creating, reading and cancelling a PaymentIntent happens without an open transaction, and no locks are held during the network call. The result is applied in a separate short transaction, which checks the status again under the locks. So a webhook, reconcile and a repeated `POST /v1/topups` at the same time do not move the money twice.

A deadlock (`40P01`), for example with a foreign transaction, a serialization failure (`40001`) or a unique conflict (`23505`) re-runs the whole transaction after a small random delay, up to `TX_RETRY_ATTEMPTS` times. If a deadlock or serialization failure is still there after the last attempt, the client gets `503`. A lock or statement timeout gives `503` at once, and so does a request that finds no free connection within `DB_POOL_TIMEOUT_S`. PostgreSQL ends a transaction that holds its locks and sends nothing for `DB_IDLE_IN_TRANSACTION_TIMEOUT_MS`, so a frozen process or a lost network does not keep a wallet locked. If the connection is lost during the commit, the client repeats the request with the same key. Limits on the connection pool and on the lock wait keep the queue short in a burst.

### What counts as a repeat

- The client makes an `Idempotency-Key` for every new create, pay or cancel, and keeps it until it has the final result. For a create the key is unique per wallet and resource type. A repeat with the same `sku` or amount returns the original resource. Other parameters give `409 idempotency_conflict`.
- For `pay` and `cancel` the key is unique per wallet and action. A repeat with another available `order_id` gives `409 idempotency_conflict`. For the same order the stored HTTP code, result and entry number are returned, and the state is read again. For example, if the answer to a payment was lost and the order is already cancelled, the repeat returns `result_code = paid` and `status = cancelled`.
- If there was not enough money, a new attempt after a top-up needs a **new key**. The old key returns the old refusal. Different keys on two devices do not get around the order state and the unique indexes of the ledger.

## 4. HTTP API and top-ups

Customer routes work only with resources of the owner. No authentication gives `401`, a foreign or unknown resource `404`, a wrong amount or a missing required key `422`. Lists have a page limit and a cursor. The ledger cursor uses `seq` in descending order, the other lists use the pair `(created_at, id)`.

| Method and path | Purpose and answer |
| --- | --- |
| `GET /v1/wallet` | `200` with `balance_cents`, `debt_cents`, `currency`, `last_seq` |
| `GET /v1/wallet/entries` | `200` with the money history: signed amount, time, number and the ID of the order or top-up, and of the refund or dispute at Stripe |
| `POST /v1/topups` | `amount_cents` and a key. Creates a top-up and a PaymentIntent inside the request. `201` with the local ID, `pending` and `client_secret`, or with `failed` if Stripe finally refused. A repeat with the same key returns `200` and the current state, and for `pending` the secret of the same PaymentIntent while it can still be paid. `503 provider_unavailable` if Stripe did not answer: the top-up stays `pending`, and a repeat with the same key goes on |
| `GET /v1/topups`, `GET /v1/topups/{id}` | All attempts, and the details of one. They show the amount, the status, a safe code of the failure and `reversed_cents`, the part that was taken back. The secret is not returned |
| `POST /v1/topups/{id}/cancel` | Gives up an unfinished top-up. Cancels the PaymentIntent at Stripe and applies the result through reconcile. `200` with `failed`, or with `succeeded` if the payment was faster. `200` with `pending` if a payment that does not match is on record. For a finished top-up `200` with its status |
| `POST /v1/orders` | `sku` and a key. `201` with the price and `created`. A repeat returns `200` and the same order |
| `GET /v1/orders`, `GET /v1/orders/{id}` | Order statuses, and the details of one order, read in one `REPEATABLE READ READ ONLY` transaction |
| `POST /v1/orders/{id}/pay`, `POST /v1/orders/{id}/cancel` | A key is required. The order sets the amount. The `200` and `409` results are in section 2 |
| `POST /internal/orders/{id}/fulfill` | Service token only. Opens the access or refuses a wrong transition, in one transaction |
| `POST /internal/topups/{id}/reconcile` | Service token only. Compares one top-up with Stripe, `200` with its status. A paid one is compared with its refunds and disputes. For all stuck top-ups, and for all refunds and disputes of the last 120 days, there is the CLI `python -m app.cli reconcile --older-than 15m --apply-reversals` |
| `POST /webhooks/stripe` | The Stripe signature is the authentication. `204` after the commit, also for a repeat, an event type that is not handled and data that does not match. `400` for a bad signature. `413` for a body over 1 MiB, before the signature check. `5xx` on a database error, and then Stripe delivers again |

### Life cycle of a payment

1. **Create the top-up.** The first transaction locks the wallet, checks the key and stores `pending`. Outside a transaction the API creates a [PaymentIntent](https://docs.stripe.com/payments/payment-intents) with the amount from the database, `usd`, card payment, automatic capture and `metadata.topup_id`. The Stripe idempotency key is `topup:{id}`. A second short transaction binds the Stripe ID if the field is empty. The same ID means a repeat, and a binding never changes. The client gets `client_secret` only after this commit: **the secret is returned only for a bound PaymentIntent.** A timeout or `5xx` of Stripe leaves the top-up `pending` without an ID and gives `503`. A final refusal of Stripe (`400`, `402`, `404`) turns it into `failed` with the code of the reason.
2. **Repeat the create.** Stripe [answers a repeated key with its saved first response](https://docs.stripe.com/api/idempotent_requests), so this response can be older than a payment. It is used only to bind the ID. Then the service reads the PaymentIntent by its ID and applies its current state, and only after that may it return the secret. This costs one more request to Stripe, only for a retry of a top-up without an ID.
3. **Confirm.** The secret goes over TLS with `Cache-Control: no-store` and is not written to logs, URLs or the database. Card data is entered in Stripe.js. The client may close the page, find the top-up in the list and continue with a repeat of `POST /v1/topups` and the saved key. A browser redirect or an answer of the client SDK does not credit money.
4. **Receive and apply an event.** FastAPI checks the [Stripe signature and time over the raw body](https://docs.stripe.com/webhooks) with the `Stripe-Signature` header and the webhook secret. These [events](https://docs.stripe.com/api/events/types) are handled: `payment_intent.created`, `payment_intent.processing`, `payment_intent.succeeded`, `payment_intent.payment_failed` and `payment_intent.canceled`, and the [events of refunds and disputes](#refunds-and-disputes-made-at-stripe). Other signed events are confirmed and ignored. The state comes from `data.object` of the event. The signed payload is authentic, so no extra request to Stripe is needed. Everything happens in one transaction in the lock order: the wallet by `metadata.topup_id` (or by the PaymentIntent ID if the metadata does not help), the top-up, the event, the check, the transition. The check covers test mode, `metadata.topup_id`, currency and amount, and for a success also the [received amount](https://docs.stripe.com/api/payment_intents/object), `amount_received = amount_cents`. An empty binding is filled with the ID from a matching event, so `payment_intent.created` restores the binding if the answer to the create was lost. An unknown top-up, a foreign ID or a wrong amount is stored as `mismatch`, logged as an error, and moves no money. `204` means that the result is already committed.
5. **Reconcile without a webhook.** `reconcile(topup_id)` is for lost events. For a `pending` top-up, outside a transaction, it gets the current PaymentIntent from Stripe. If there is no ID yet and the top-up is younger than 24 hours, it repeats the create with the same Stripe key and goes on as in step 2. Stripe [may remove a key after 24 hours](https://docs.stripe.com/api/idempotent_requests), so later a repeated create is forbidden. Such a top-up becomes `failed` with the code `provider_unbound`: no secret was issued, so the customer could not pay this PaymentIntent. If `stripe_events` has a successful payment for this top-up with a wrong amount or currency, it is not closed and stays `pending` until a person looks at it. The same rule holds for `/cancel`. The state from Stripe is applied by the same function as an event, only without storing an event. Reconcile is started by the service route, by the CLI and by a repeat of `POST /v1/topups`. The CLI goes through all `pending` top-ups older than the limit page by page: abandoned top-ups stay `pending`, and a check of the oldest page only would never reach the newer ones.
6. **Apply the result.** Webhook, reconcile and cancel use one function, `apply_intent`, and follow the table below. Transitions go only from `pending` to a final status, and the final states of a PaymentIntent at Stripe are final too. So the order of events does not matter for the money and the status. A finished top-up does not change, and a final result that contradicts it is stored as `mismatch` for a person to look at. `failure_code` of a pending top-up is only information. It follows the last event or reconcile. A late `created` does not erase it, a late `processing` can.

| [State of the PaymentIntent](https://docs.stripe.com/payments/paymentintents/lifecycle) | Action and visible status of the top-up | Entries |
| --- | --- | --- |
| Waits for a card, a confirmation or 3-D Secure, or is `processing` | `pending`. After `payment_intent.payment_failed` the `failure_code` from `last_payment_error` is stored. The customer can try another card with the same secret or give up | None |
| `succeeded` with the right amount | `pending -> succeeded`, and the balance grows by the amount of the top-up in the same transaction | One `topup` |
| `canceled`, or a final refusal of the create | `pending -> failed` with the reason. A new top-up needs a new key | None |
| The PaymentIntent does not match the top-up (amount, currency, `livemode`, `metadata`) | No secret. A top-up without an ID: `pending -> failed` with the code `provider_mismatch`. A bound one stays `pending` until a person looks at it | None |

**Giving up a top-up.** `POST /v1/topups/{id}/cancel` calls the [cancel of the PaymentIntent](https://docs.stripe.com/api/payment_intents/cancel) outside a transaction and then reconciles. A device that already has the secret may confirm the payment first. Then Stripe refuses the cancel, reconcile sees `succeeded` and credits the money. The service shows the final state of Stripe and does not decide for it. If the network breaks during the cancel, the top-up stays `pending` until the next reconcile.

**The local mock.** The mock can create a PaymentIntent with an idempotency key, read, confirm and cancel it, and list refunds and disputes. Its control routes can hold a payment in `processing`, finish it, decline a card, create a PaymentIntent and lose the answer, refund or dispute a payment and change the status of the refund or dispute, and suppress, delay or repeat a signed webhook with the same or another `event_id`. The mock signs events with its secret by the algorithm of Stripe. The service checks the signature and credits the money in the usual way. The logic is one module: in Compose it runs as a separate HTTP service in the `mock` profile, in the tests it is connected to the application directly. The control routes are not part of the API of the service, and Compose publishes the mock on `127.0.0.1` only.

### Refunds and disputes made at Stripe

Money can leave a finished top-up without the wallet service: somebody refunds the payment in the Stripe Dashboard, or the customer disputes it at the bank. The wallet then has to take the credit back. These are the rules; the code is in [app/services/reversals.py](../app/services/reversals.py).

**What is stored.** Every refund and every dispute of a top-up is one row in `topup_reversals` under its Stripe ID, with its amount and one of four states. A state is a step on a ladder and only goes up:

| State | [Refund](https://docs.stripe.com/api/refunds/object) status | [Dispute](https://docs.stripe.com/api/disputes/object) status | The amount is taken from the wallet |
| --- | --- | --- | --- |
| 1. `watching` | | `warning_needs_response`, `warning_under_review`, `warning_closed`: an [inquiry](https://docs.stripe.com/disputes/how-disputes-work), Stripe has not withdrawn anything | No |
| 2. `pending` | `pending`, `requires_action` | `needs_response`, `under_review`, `appeal_needs_response`, `appeal_under_review` | Yes |
| 3. `taken` | `succeeded` | `lost` | Yes |
| 4. `returned` | `failed`, `canceled` | `won` | No, it is given back |

**Rules**

1. **Partial or full refund.** The wallet loses the refunded amount. Several partial refunds add up.
2. **Dispute opened.** The wallet loses the disputed amount at once, because Stripe withdraws it from the account [when the dispute opens](https://docs.stripe.com/disputes/how-disputes-work), not when it ends. The fee of Stripe is not charged to the customer.
3. **Dispute lost.** Nothing more happens, the money is already taken. **Dispute won,** also late after a loss, or a **refund that failed:** the amount goes back to the wallet.
4. **Never more than the top-up.** All refunds and disputes of one top-up together take at most its amount. A dispute of the full payment after a partial refund takes only the rest.
5. **The money is already spent.** The balance goes to zero and the missing part becomes `debt_cents` of the wallet. While there is a debt the balance is zero, and `pay` answers `409 wallet_in_debt`. Money that comes in (a top-up, a cancelled order, a won dispute) pays the debt first, the rest is balance. Paid and delivered orders do not change.
6. **The same event twice, or a second event about the same step.** The event ID is stored as for a top-up, and a state that is already reached moves nothing. If its money is missing, for example because an older version of the service credited the top-up, the difference is taken now.
7. **Late or in the wrong order.** Stripe [does not promise an order](https://docs.stripe.com/webhooks#event-ordering). The state only goes up, so an old `refund.created` after `refund.failed` changes nothing. The amount that has to be taken is always computed from all rows of the top-up, not from the event, so any order gives the same result. A refund that arrives before the success of the payment is stored and waits: when the top-up is credited, the same transaction takes the money back.
8. **A lost event.** `reconcile` asks Stripe for refunds and disputes and applies them with the same function. The service route asks for one top-up. The CLI reads the two lists of the account, by default everything created in the last 120 days, because one request for 100 objects is cheaper than two requests for every paid top-up. Without `--apply-reversals` the CLI runs the same code, prints the result and rolls it back, so that a person can read it before old refunds become debts.
9. **An event that does not fit** (unknown PaymentIntent, another currency, `livemode`, a top-up that was never paid, another amount for the same step, a status that is not in the table) is stored as `mismatch`, logged as an error and moves no money. `reconcile` also reports a refund or dispute that was given back and has an earlier state at Stripe now, for example `lost` after `won`. An event cannot show this, because it can be late; `reconcile` reads the present state.

**Which events.** `refund.created`, `refund.updated`, `refund.failed`, `charge.dispute.created`, `charge.dispute.updated`, `charge.dispute.closed`, `charge.dispute.funds_withdrawn` and `charge.dispute.funds_reinstated` ([list of Stripe](https://docs.stripe.com/api/events/types)). Each carries the whole refund or dispute, so any of them can replace a lost one. `charge.refunded` and `charge.refund.updated` report the same refunds again; they get `204` and are not stored. This needs an endpoint with the API version `2024-10-28.acacia` or newer: before it Stripe sends no `refund.*` event [for a card payment](https://docs.stripe.com/changelog/acacia/2024-10-28/refund-webhook-update). The service logs an error for every handled event with an older version, and the CLI checks the endpoints of the account. The top-up is found by the PaymentIntent ID, and a paid top-up always has it, because the secret is issued only after binding.

**Why a debt and not a negative balance.** `CHECK (balance_cents >= 0)` is the last defence against spending the same money twice. If a balance could be negative after a dispute, a bug in `pay` would look like a normal dispute. A separate debt keeps the check, and clients that show or compare `balance_cents` stay right. The other ways are worse: to refuse the event would make the ledger differ from the bank, to take only what is left would hide the loss, and to cancel orders would choose for the customer and cannot undo a delivery. The ledger does not split the amount: one entry has the full sum, and `balance_cents - debt_cents` is the sum of all entries.

### The worker

`python -m app.cli worker` repeats what `reconcile` does, without cron. Why its queue is a table and not a broker: [decision-queue.md](decision-queue.md). The code is in [app/worker.py](../app/worker.py) and [app/services/tasks.py](../app/services/tasks.py).

1. **Sweep.** Every `--every` (15 minutes) one of the workers writes a task for each `pending` top-up older than `--older-than`. A second sweep reads the refunds and disputes of the account and, with `--apply-reversals`, writes a task for each top-up whose wallet does not have them yet. A sweep moves no money.
2. **Take a task.** One short transaction takes the oldest due row with `FOR UPDATE SKIP LOCKED`, counts the attempt and sets a lease of 2 minutes. Another worker skips this row. No transaction is open while Stripe is asked, for the same reason as everywhere in section 3.
3. **Do it.** The task calls `reconcile(topup_id)`, the function of the service route and of the CLI. An attempt is stopped after 80% of its lease.
4. **Finish.** The row is deleted. If the top-up is still `pending` because the customer has not paid, the next sweep writes a new task. After an error the row waits for 1 minute, then 2, 4 and so on up to 1 hour. After 30 attempts, a little more than 24 hours, the task is given up: an `ERROR` line and a row in `python -m app.cli tasks` until a person starts it again. A sweep is never given up.

**Killed in the middle.** Nobody has to notice it. PostgreSQL rolls back the open transaction, the lease ends, and the next worker starts the task from the beginning. This is safe at every place:

| Killed | What is stored | What the next attempt does |
| --- | --- | --- |
| Before Stripe is asked, or after its answer | Nothing | Asks again. A PaymentIntent that was already made comes back under the same Stripe key |
| Inside the transaction that credits | Nothing, it is rolled back | Credits |
| After the credit, before the refund of the same payment | The credit | Sees `succeeded` and takes only the refund |
| After the money, before the task is deleted | Everything | Finds nothing to do and deletes the task |

**Two workers with one task.** The lease prevents it as long as a worker is not frozen for longer than its lease. If it is, both ask Stripe, and the wallet lock with the status check lets only one of them credit. Each attempt has its own lease ID, so the late worker cannot delete or change the task of the other one. So the queue saves work, and the transaction of section 3 protects the money.

**The end of a process.** After SIGTERM the worker takes no new task and finishes the present one. If that needs more than 15 seconds, it rolls back and hands the task back without counting the attempt. The API answers the requests that are running and then ends. Compose gives both 20 seconds.

## 5. Integration tests

**Test stand.** pytest with `httpx.AsyncClient` over the ASGI application in the same process, a real PostgreSQL, Alembic migrations from an empty database and the Stripe mock. The application is in the process because the tests need synchronisation points inside transactions. Every test has its own customer and data. The starting balance comes from completed top-ups, and fixtures are committed before the race starts. Every task has its own connection and `AsyncSession`, and the check of the result uses one more connection. One shared transaction with a rollback for all requests would hide the concurrency.

**How to repeat a race.** For a given order, a test-only synchronisation point pauses the first transaction right after it locks the wallet. The test starts the second request and checks with [`pg_blocking_pids`](https://www.postgresql.org/docs/17/functions-info.html) that it waits for the first one. Then it releases the first transaction and waits for both with a timeout. The same is done in the other order. A free race uses a common barrier before the lock, without a chosen winner. A webhook is handled inside its request, so the result can be checked right after the answer.

| Scenario | What the test checks after the commit |
| --- | --- |
| **Two orders of 8,000 on a balance of 10,000**, different keys | Exactly one `200 paid` and one `409 insufficient_funds`. One order is `paid`, the other `created`, 2,000 are left, and the winner has one `debit` of -8,000. In the other order the other one wins |
| Two devices pay one order, then both cancel it | Same and different keys, a lost answer after the commit, and a repeated payment after the refund. The order has exactly one `debit` and one `refund` and ends as `cancelled` |
| `pay` and `cancel` at the same time | Both orders are forced with enough money, and the refusal is checked with too little. Both HTTP answers, the final GET, the balance and the entries match the table in section 2 |
| `cancel` and `fulfill` at the same time | Either `cancelled` with a refund and no access, or `fulfilled` with access and no refund. The loser gets `409` |
| A closed page and several top-ups | After a restart of the client the top-up is visible as `pending`, and a repeated `POST` with the same key returns the secret of the same PaymentIntent. 6,000 and 4,000 are paid, the third card is declined and the top-up given up: two `succeeded`, one `failed`, 10,000 in total. Pay 8,000, cancel, and pay another order of 9,000: 1,000 is left |
| Repeated Stripe events and a reconcile at the same time | One event is sent several times in parallel, once more with a new ID, together with a reconcile and an old failure event. The top-up is `succeeded`, with one entry, and the balance grew once |
| The answer to the create is lost | The mock creates a PaymentIntent and loses the answer. The client gets `503`, and the top-up is `pending` without an ID. Then `payment_intent.created` binds the ID, or a repeated `POST` gets the same PaymentIntent, or a reconcile after 24 hours (the time is changed) gives `failed` without a new create. There is never more than one PaymentIntent, and the balance does not change |
| The success webhook is lost | Get the secret, confirm in the mock, suppress `payment_intent.succeeded`. The top-up is `pending` before `reconcile`, and `succeeded` with one credit after it |
| A cancel races with a confirmation | Confirm in the mock, suppress the webhook, call `/cancel`. Stripe refuses the cancel, and the result is `succeeded` with one credit. In the second branch the cancel is first: `failed`, no money, and a later confirmation is refused |
| A crash inside a transaction | Stop the operation after the ledger insert and before the commit. There are no partial changes, not even a row in `stripe_events`. Repeat with the same key or `event_id`: the effect is applied once |
| A refund or dispute at Stripe | Every rule of [section 4](#refunds-and-disputes-made-at-stripe). All 24 orders of four events end with the same balance. A refund and a payment at the same time, in both orders: either the payment wins and a debt is left, or the refund wins and the payment gets `409`. A refund and a dispute at the same time take together at most the top-up. A lost refund is found by `reconcile` |
| The worker is killed, frozen, or without its database | The worker is a separate process. It freezes at a chosen place, the test checks the balance there, kills it with SIGKILL and starts another one: one credit, and the ledger matches the balance. Two workers with a chosen and with a free order: Stripe is asked once for each top-up. A database that goes away and comes back, and a task that always fails |
| A repeated key and changed data | A parallel create with one key makes one resource. Another amount, `sku` or order for the same key gives `409`. An old refusal is replayed after a top-up, a new key can pay. A foreign order, a bad signature and a wrong amount do not change the balance |

After every test an independent check reads the database in one snapshot and checks the four invariants of section 1, with sign, amount, order and owner of the entries. Other tests check that `UPDATE`, `DELETE` and `TRUNCATE` on `ledger_entries` are refused and that a held wallet does not block a payment from another one. Timeouts and deadlocks fail the test even if an automatic retry helped. What each file covers and how to run it: [testing.md](testing.md).

**Logs.** The service writes plain text lines with `topup_id`, `event_id`, the PaymentIntent ID and the outcome. Order commands are not logged. To investigate a failure faster, the logs should be structured and also have `request_id`, `wallet_id`, `order_id` and the entry number. Useful signals would be the number of `pending` top-ups older than the reconcile limit, the sum of all debts, events with the outcome `mismatch`, the time spent waiting for locks, and differences between ledger and balance. These are not implemented. Secrets, tokens and card data are not logged.

## 6. Key decisions

- **One lock order for all paths** ([app/services/locking.py](../app/services/locking.py)): the wallet row `FOR UPDATE`, then one order or top-up, then the command result or event. A transaction has no second wallet or order, so there is no waiting cycle. `populate_existing` makes the ORM return the row as it is after the wait, not a cached one.
- **An append-only ledger with entry numbers** ([app/services/ledger.py](../app/services/ledger.py)): `seq = last_seq + 1`. The balance is stored in the wallet and changes in the same transaction. Partial unique indexes refuse a second `topup` for a top-up and a second `debit` or `refund` for an order. Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE`.
- **Idempotency through a stored result** ([app/services/orders.py](../app/services/orders.py)): `order_commands` keeps the HTTP code, `result_code` and `effect_seq` of `pay` and `cancel` in the same transaction as the effect. A repeat returns the result, and the snapshot of the order and balance is read again, so a late "paid" does not hide a later refund.
- **Stripe only outside transactions, the result through one function** ([app/services/topups.py](../app/services/topups.py)): `apply_intent` applies every state that comes from Stripe. Webhook, `reconcile`, a repeated `POST /v1/topups` and `/cancel` go through it. Refunds and disputes have their own one, `apply_reversal`. A top-up without a PaymentIntent ID is closed by a second small function, `_fail_if_unbound`.
- **The secret only for a bound PaymentIntent.** So a customer cannot pay a top-up without an ID, and it may be closed: by `/cancel`, after the 24 hours of the Stripe key (`provider_unbound`), or because the PaymentIntent does not match (`provider_mismatch`). The exception: if `stripe_events` already has a successful payment for this top-up, it stays `pending` until a person looks at it.
- **Money that was already spent becomes a debt** ([app/services/reversals.py](../app/services/reversals.py)): the balance stays at zero or above, and a wallet with a debt cannot pay. The reasons are in [section 4](#refunds-and-disputes-made-at-stripe).
- **The webhook is synchronous.** The signature is checked over the raw bytes, the state comes from the signed `data.object`, and everything is applied in one transaction together with the row in `stripe_events`, which removes repeats and serves as an audit. `204` means "committed". A database error gives `5xx`, and Stripe delivers again.
- **Two kinds of Stripe errors** ([app/payments/gateway.py](../app/payments/gateway.py)): a definite refusal (400, 402, 404) changes the state. Everything else (network, 5xx, 429, key errors) means "outcome unknown": the state does not change, and the call is repeated with the same key. The automatic retries of the SDK are off.
- **The mock has one core and two transports** ([stripe_mock/](../stripe_mock)): an HTTP server for Compose, compatible with stripe-python, and a gateway inside the process for the tests.

## 7. Assumptions and known limits

**Assumptions**

- A customer has one wallet in USD, created in advance (`create-wallet`). The owner is `sub` of a verified HS256 token. An external service issues the tokens, and `issue-token` is for development only.
- The price is fixed when the order is created, from the server catalogue. Payment and refund are for the full amount, and the refund goes to the wallet, not to the card.
- Delivery is the transition of the order to `fulfilled` in the same database (`/internal/orders/{id}/fulfill`, service token).
- Stripe test mode only: a PaymentIntent with `livemode: true` is a mismatch.

**Limits**

- **A lost webhook is found late.** Only reconcile closes it: [the worker](#the-worker), `python -m app.cli reconcile --older-than 15m --apply-reversals` on cron, or a call of `/internal/topups/{id}/reconcile`. Until then the top-up is `pending`, and a refund or dispute is not in the balance. The worker and the CLI look at refunds and disputes created in the last 120 days; for an older one use `--reversals-within` or the service route.
- **The worker does its tasks one after another** and tells nobody when it gives one up, except by an `ERROR` line and the exit code of `cli tasks`. After a kill a task waits until its lease ends, up to 2 minutes, a sweep up to `--every`. The load that one worker can carry was not measured.
- **`POST /v1/topups` waits for Stripe** (timeout 10 seconds per request to Stripe). If Stripe fails, the client gets `503` and repeats with the same key.
- **Stripe also saves a `500` under the key.** Then every repeat gets the same `500`, and the top-up stays `pending` until the 24 hours are over. A new top-up with a new key works.
- **The placeholders in `docker-compose.yml` are public.** With the mock this is fine. With the real Stripe (`STRIPE_API_BASE` is empty) the application refuses to start with them. An empty `STRIPE_WEBHOOK_SECRET` or `SERVICE_TOKEN` is never accepted.
- **One hot wallet can slow down everybody.** A request that waits for a wallet lock keeps its connection. One process has 15 (`DB_POOL_SIZE` 10 and `DB_MAX_OVERFLOW` 5), so 15 requests for one wallet at the same time can hold them all. Requests of other customers, and webhooks, then wait up to 5 seconds for a connection and get `503`. The lock timeout (5 seconds) limits this only in part: it ends each wait and gives the connection back, but it does not limit how many requests of one wallet wait, so a steady stream of them can take the free connections again. Normally a lock is held for a few short statements, never during a request to Stripe. A real limit would be a small number of waiting requests per wallet, for example with `NOWAIT` or a counter in front of the pool. It is not built.
- **Only the webhook route limits the size of a body.** The customer routes read the whole body before they check the token, so production needs a limit in the proxy in front of the service.
- **No separate database role for the ledger.** The application and Alembic use one user, so the triggers protect from a wrong query but not from the table owner, who can run `DROP TRIGGER` or `DISABLE TRIGGER`. A superuser, which `wallet` is in Compose, can also set `session_replication_role = replica`. They do not protect from `DROP TABLE` either. Production needs a role with only `SELECT, INSERT` on `ledger_entries`.
- **Mismatches need a person.** Events with an unknown top-up, a wrong amount or a contradicting result are stored in `stripe_events` with `outcome = 'mismatch'` and logged as `ERROR`. There are no alerts, and no command to credit or close such a top-up: the operator returns the money at Stripe. A bound top-up whose PaymentIntent was changed outside the service stays `pending`.
- **If a payment does not match and its webhook is lost too**, only the log and the `pending` top-up show it, because `stripe_events` stores webhooks only. If the top-up has no PaymentIntent ID and nothing asks Stripe within 24 hours, it even closes as `provider_unbound`.
- **`stripe_events.topup_id` has no index.** The table is scanned when a top-up without a PaymentIntent ID is closed. This is rare, but the scan grows with the table.
- **Little to observe.** Text logs `time level logger message` on stdout, and an `X-Request-ID` header in the answer, which is not in the log lines. No metrics, no rate limits.
- **The mock covers only the used part of Stripe** (PaymentIntent create, read, cancel, confirm, `processing`, a declined card, refunds, disputes). 3-D Secure (`requires_action`) is not modelled separately: for the service it is one more unfinished state.
- **The path with the real Stripe has no automatic tests** ([operations.md](operations.md#real-stripe-test-keys)).
- **A debt is only recorded.** It blocks payments of this wallet and is paid by the next money that comes in. Nobody is told about it except by a `WARNING` line in the log, and there is no command to write it off.
- **An order that is paid but not delivered can still be fulfilled** while the wallet has a debt. The service does not cancel or hold it.
- **The dispute fee of Stripe is not in the ledger.** The service takes the disputed amount from the customer, not the fee.
- **A dispute with the status `prevented` needs a person.** The Stripe documentation does not say whether its money was withdrawn, so it is stored as `mismatch`.
- **A dispute that is lost after it was won stays `returned`.** An event about it looks like a late one and is ignored. `reconcile` reports it as `mismatch` on every run, and a person has to decide: the money is not taken a second time.
- **The version before refunds and disputes cannot run next to this one**, and after the first stored refund there is no way back to it. The order of the release is in [operations.md](operations.md#release-with-refunds-and-disputes-migrations-0003-and-0004).
- **Refunds and disputes of other payments** in the same Stripe account are stored as `mismatch`, because the service does not know their PaymentIntent.
- **Abandoned top-ups do not close by themselves**, and every reconcile makes a request to Stripe for each `pending` top-up older than the limit. A wallet that stays locked is skipped with `database_busy`, and the next run tries it again. An unexpected error in one top-up still ends a run of the CLI, also for the top-ups after it; the worker goes on.
- **An `sk_live_` key is not refused at the start.** It cannot take money: every top-up ends as `provider_mismatch` without a secret.
- **Above READ COMMITTED more transactions are re-run**, and with the default 3 attempts a burst on one wallet gives `503` ([testing.md](testing.md#isolation-levels)).
- No partial refunds of an order, no withdrawals, no other currencies.

## 8. Project layout

```text
app/
  main.py              create_app(): lifespan, error handlers, routers
  config.py            settings from the environment (pydantic-settings)
  db.py                pool, transaction with re-runs (40P01, 40001, 23505), read snapshot
  models.py            tables and constraints (section 1)
  auth.py              HS256 customer tokens, service token
  catalog.py, schemas.py, errors.py
  api/                 wallet, topups, orders, internal, webhooks
  services/            locking, ledger, orders, topups, reversals, wallet, pages, tasks (the queue of the worker)
  payments/            gateway contract and its implementation with stripe-python
  worker.py            the loop of the worker and its end after SIGTERM
  cli.py               reconcile, worker, tasks, create-wallet, issue-token
stripe_mock/           core (state and events), server (HTTP), gateway (in the process)
migrations/            Alembic: 0001 has the schema, partial indexes and the ledger trigger, 0002 refuses TRUNCATE,
                       0003 adds refunds and disputes, 0004 checks the old rows against its constraints,
                       0005 ties the balances to the ledger, 0006 adds the queue of the worker
tests/                 integration and concurrency tests; support/ has barriers, invariants, a client
scripts/demo.sh        the tests in a throwaway Docker stack
scripts/smoke.py       the main scenario against the Compose stack, smoke_worker.py: a lost webhook
```
