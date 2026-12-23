# Stripe Wallet Service

> **For reviewers: transaction guarantees in one command** (needs only Docker with Compose v2 and bash; ~1 min with a warm Docker cache, a few minutes on first pull)
>
> ```bash
> git clone https://github.com/foxfordkz-cyber/stripe-wallet-service && cd stripe-wallet-service
> scripts/demo.sh
> ```
>
> [`scripts/demo.sh`](scripts/demo.sh) starts a throwaway stack ([`scripts/demo/compose.yml`](scripts/demo/compose.yml)): PostgreSQL 17 and a Python 3.12 test image, under a unique Compose project with no published ports, data on tmpfs, an internal network without internet access, the in-process Stripe mock and no real keys. The host's `DATABASE_URL` / `TEST_DATABASE_URL` and `.env` are not read. It waits for a `pg_isready` healthcheck, runs `alembic upgrade head` + `alembic check`, runs the $100-vs-two-$80-orders tests, removes everything it created, and exits with pytest's code (non-zero on any failure, including a database that never becomes ready).
>
> Expected (backend PIDs vary):
>
> ```text
> test_two_80_orders_against_100_deterministic[A]
>   pg_blocking_pids: backend(s) [127] wait for the wallet row lock held by backend 126 (pay)
>   A paid 8000, the other got 409 insufficient_funds; balance 2000, one debit; invariants checked next
> PASSED
> ...[B] ... PASSED
> test_two_80_orders_against_100_free_race PASSED
> 3 passed
> ```
>
> - **Proof of waiting:** the first payment is paused right after `SELECT … FOR UPDATE` on the wallet ([`Gate`](tests/support/sync.py)); the test does not release it until `pg_blocking_pids` shows the second payment's backend blocked by the first one ([`wait_blocked_by`](tests/support/sync.py)). Without the lock the test fails with `expected 1 backend(s) blocked by pid …, got []`.
> - **Expected result:** balance $100 − $80 = **$20 (2000 cents)**, one order `paid`, the other `409 insufficient_funds` and still `created`, exactly one `debit −8000` in the ledger; in both orders (`[A]`, `[B]`) and in 15 free races.
> - **After every test** the whole database is checked in one snapshot ([`tests/support/invariants.py`](tests/support/invariants.py)): balance = sum of ledger entries and ≥ 0, gap-free sequence, entries match order/top-up states; any deadlock, serialization-failure or lock-timeout re-run fails the test ([`tests/conftest.py`](tests/conftest.py)).
> - **Code:** wallet lock [`app/services/locking.py`](app/services/locking.py), payment [`app/services/orders.py`](app/services/orders.py) (`_command`, `_pay`), test [`tests/test_orders_race.py`](tests/test_orders_race.py), guard that refuses to drop anything but a disposable `*_test` database [`tests/support/safety.py`](tests/support/safety.py).
> - `scripts/demo.sh --full` runs all 142 tests the same way. CI runs both on every pull request ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)).

## What can go wrong and what happens

| What goes wrong | What happens | Proof |
| --- | --- | --- |
| Two $80 orders paid at the same time on a $100 balance | Wallet row lock serializes them: one succeeds (`200 paid`), the other gets `409 insufficient_funds`, balance ends at $20 with one debit | [`test_two_80_orders_against_100_deterministic`](tests/test_orders_race.py), [`test_two_80_orders_against_100_free_race`](tests/test_orders_race.py) |
| Client repeats `pay` after a timeout or from a second device | Same `Idempotency-Key` replays the saved result with fresh balance; a new key gets `200 already_paid` pointing at the same debit | [`test_two_devices_same_key_pay_once`](tests/test_orders_idempotency.py), [`test_two_devices_different_keys_pay_once`](tests/test_orders_idempotency.py), [`test_lost_response_replays_result_with_fresh_snapshot`](tests/test_orders_idempotency.py) |
| Order payment with insufficient balance | Rejected with `409 insufficient_funds`, no ledger entry; same key replays the refusal, a new key succeeds after funding | [`test_pay_and_cancel_insufficient_funds`](tests/test_orders_race.py), [`test_old_refusal_is_replayed_new_key_pays_after_topup`](tests/test_orders_idempotency.py) |
| Same Stripe webhook delivered twice at once, or with a new event ID, alongside `reconcile` | Serialized on the wallet lock and deduplicated by `stripe_events.event_id` and top-up status; wallet is credited once | [`test_duplicates_new_event_id_reconcile_and_stale_failure_credit_once`](tests/test_webhooks.py) |
| Out-of-order `payment_failed`, `created`, or `processing` webhook after success | Ignored because the top-up is already terminal; balance and status do not change | [`test_stale_events_after_success_change_nothing`](tests/test_webhooks.py) |
| Webhook with unknown intent, mismatched amount/currency/livemode, altered body, or old timestamp | Altered body or old/bad signature returns `400 invalid_signature`; unknown or mismatched signed events return `204`, log `outcome = 'mismatch'`, and move no money | [`test_bad_signature_is_rejected_and_changes_nothing`](tests/test_webhooks.py), [`test_signature_covers_the_raw_bytes`](tests/test_security.py), [`test_unknown_topup_is_recorded_as_mismatch`](tests/test_webhooks.py), [`test_signed_but_mismatching_success_moves_no_money`](tests/test_webhooks.py) |
| Top-up retried after a Stripe error or a lost response, or its key reused with a different amount | Same key and amount resumes with the same Stripe idempotency key (`topup:{id}`), so there is one PaymentIntent; a different amount returns `409 idempotency_conflict` | [`test_provider_unavailable_on_create_then_retry`](tests/test_topups.py), [`test_client_retry_after_a_lost_create_response_gets_the_same_intent`](tests/test_topups.py), [`test_create_returns_secret_once_bound_and_repeat_returns_same_intent`](tests/test_topups.py) |
| Crash between creating a PaymentIntent at Stripe and saving its ID locally | Top-up stays `pending` with no ID; `payment_intent.created`, client retry, or `reconcile` binds the same intent without creating a second one, and past 24 hours it closes as `provider_unbound` | [`test_created_event_binds_intent_when_create_response_is_lost`](tests/test_webhooks.py), [`test_client_retry_after_a_lost_create_response_gets_the_same_intent`](tests/test_topups.py), [`test_lost_create_response_and_no_webhook_reconcile_recreates_with_same_key`](tests/test_reconcile.py), [`test_unbound_topup_past_the_key_window_fails_without_recreating`](tests/test_reconcile.py) |
| Stripe reports a payment with the wrong amount for a top-up that has no PaymentIntent ID yet | No money is credited and the ID is not bound. The top-up stays `pending`: neither `/cancel` nor the 24-hour limit may call it `failed`. The payment is in `stripe_events` as `mismatch` with the top-up ID, for manual review | [`test_mismatching_amount_received_on_unbound_topup_does_not_bind_intent`](tests/test_webhooks.py), [`test_mispaid_unbound_topup_is_not_closed_as_failed`](tests/test_webhooks.py) |
| Stripe answers with a PaymentIntent that does not match the top-up (amount, currency, live mode, metadata) | `client_secret` is never returned. A new top-up ends as `failed` / `provider_mismatch`, and a new key starts another one; a top-up that was already payable stays `pending` for manual review | [`test_mismatched_create_intent_never_exposes_client_secret`](tests/test_topups.py), [`test_mismatched_retrieve_intent_on_repeat_never_exposes_client_secret`](tests/test_topups.py) |
| The success webhook is lost, and many older top-ups were abandoned | `reconcile` checks every pending top-up older than the limit, page by page, so the paid one is credited; it stops early if Stripe does not answer a whole page | [`test_lost_success_webhook_is_closed_by_reconcile`](tests/test_reconcile.py), [`test_abandoned_topups_do_not_hide_a_lost_webhook`](tests/test_reconcile.py), [`test_reconcile_sweep_stops_while_stripe_is_down`](tests/test_reconcile.py) |
| Process crashes after inserting a ledger entry, before commit | PostgreSQL rolls back the entry, balance change, and idempotency/event row; redelivery or retry applies the effect once | [`test_crash_inside_payment_transaction_leaves_no_trace`](tests/test_ledger_immutability.py), [`test_crash_inside_webhook_transaction_then_redelivery_applies_once`](tests/test_ledger_immutability.py) |
| A wrong SQL `UPDATE`, `DELETE` or `TRUNCATE` on the ledger, double credit, negative balance, or bad amounts | PostgreSQL triggers reject `UPDATE`/`DELETE`/`TRUNCATE` (`23001`), but not a table owner who first drops or disables them; unique/check constraints block double credits and negative balances, API rejects floats/negatives/out-of-range amounts (`422`), and every test checks `balance_cents = SUM(delta_cents)` | [`test_ledger_rejects_update_and_delete`](tests/test_ledger_immutability.py), [`test_ledger_rejects_truncate`](tests/test_ledger_immutability.py), [`test_known_limit_table_owner_can_bypass_the_trigger`](tests/test_ledger_immutability.py), [`test_database_refuses_double_credit_and_negative_balance`](tests/test_ledger_immutability.py), [`test_topup_amount_bounds`](tests/test_security.py), [`assert_invariants`](tests/support/invariants.py) |
| One customer tries another customer's order, top-up, or hand-crafted pagination cursor | Foreign order or top-up returns `404`; for an order this comes before the idempotency key check; another wallet's cursor returns no foreign rows; malformed/out-of-range cursors return `422 invalid_cursor` | [`test_another_customer_cannot_touch_my_orders_or_topups`](tests/test_security.py), [`test_foreign_order_is_404_before_the_key_check`](tests/test_orders_idempotency.py), [`test_cursor_from_another_wallet_reveals_nothing`](tests/test_security.py), [`test_malformed_cursors_are_422_not_500`](tests/test_security.py) |

---

Цифровой кошелёк в USD: пополнение картой через Stripe PaymentIntents, оплата заказов из баланса, полный возврат при отмене. FastAPI + SQLAlchemy 2 (async) + PostgreSQL 17.

**Главная гарантия.** Изменение баланса, статус заказа или пополнения и запись в журнале фиксируются одной транзакцией PostgreSQL. Операции одного кошелька идут по очереди под блокировкой его строки, операции разных кошельков — параллельно. При балансе $100 и двух одновременных заказах по $80 проходит ровно одна оплата, вторая получает `409 insufficient_funds`, в журнале одно списание.

Полное проектирование — [docs/architecture.md](docs/architecture.md). Этот README — как запустить, проверить и сопровождать.

---

## Содержание

1. [Быстрый старт на моке Stripe](#1-быстрый-старт-на-моке-stripe)
2. [Основной сценарий вручную](#2-основной-сценарий-вручную)
3. [Запуск с реальными тестовыми ключами Stripe](#3-запуск-с-реальными-тестовыми-ключами-stripe)
4. [Тесты](#4-тесты)
5. [Показательная проверка: $100 и два заказа по $80](#5-показательная-проверка-100-и-два-заказа-по-80)
6. [Ключевые решения](#6-ключевые-решения)
7. [Допущения и известные ограничения](#7-допущения-и-известные-ограничения)
8. [Структура проекта и конфигурация](#8-структура-проекта-и-конфигурация)
9. [Эксплуатация](#9-эксплуатация)
10. [Логи сессий агентов (`agent_sessions/`)](#10-логи-сессий-агентов-agent_sessions)

---

## 1. Быстрый старт на моке Stripe

Нужно: Docker Desktop (Compose v2), Python 3.12 — только для smoke-скрипта и тестов.

```powershell
docker compose --profile mock up -d --build
```

Поднимутся `db` (PostgreSQL 17, 512 MB), `migrate` (Alembic `upgrade head`, затем завершается), `api` (порт 8000) и `stripe-mock` (порт 12111). Порты опубликованы только на `127.0.0.1`. Секреты по умолчанию — dev-заглушки из `docker-compose.yml`; чтобы поменять, скопируйте `.env.example` в `.env`.

Основной сценарий целиком одной командой — создаёт нового покупателя, пополняет, оплачивает и отменяет заказ:

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\python scripts\smoke.py
```

macOS / Linux:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/python scripts/smoke.py
```

Ожидаемый конец вывода:

```
OK   200 GET  /v1/wallet
OK       balance 10000, last_seq 3
         history: [(3, 'refund', 8000), (2, 'debit', -8000), (1, 'topup', 10000)]
SMOKE PASSED
```

Документация API (OpenAPI): http://127.0.0.1:8000/docs. Остановить: `docker compose --profile mock down` (добавьте `-v`, чтобы удалить данные).

## 2. Основной сценарий вручную

Кошельки создаются заранее, токены покупателей выпускает внешний сервис авторизации; для разработки обе операции есть в CLI:

```powershell
docker compose exec api python -m app.cli create-wallet --owner alice
$TOKEN = docker compose exec -T api python -m app.cli issue-token --owner alice
```

macOS / Linux:

```bash
docker compose exec api python -m app.cli create-wallet --owner alice
TOKEN=$(docker compose exec -T api python -m app.cli issue-token --owner alice)
```

| Шаг | Запрос | Что увидите |
| --- | --- | --- |
| 1. Пополнить | `POST /v1/topups` `{"amount_cents": 10000}` + `Idempotency-Key` | `201`, `status: pending`, `client_secret`. Повтор с тем же ключом → `200` и секрет того же PaymentIntent |
| 2. Оплатить картой | В продакшене — Stripe.js. На моке: `POST :12111/control/payment_intents/{pi}/confirm` `{"client_secret": "...", "outcome": "succeed"}` (`pi` — часть секрета до `_secret_`) | Мок шлёт подписанный `payment_intent.succeeded` на `/webhooks/stripe` |
| 3. Проверить | `GET /v1/topups/{id}`, `GET /v1/wallet` | `succeeded`, `balance_cents: 10000` |
| 4. Заказ | `POST /v1/orders` `{"sku": "ebook-basic"}` + ключ | `201`, цена 8000 из серверного каталога ([app/catalog.py](app/catalog.py)) |
| 5. Оплата | `POST /v1/orders/{id}/pay` + ключ | `200 paid`, `effect_seq`, баланс 2000 |
| 6. Отмена | `POST /v1/orders/{id}/cancel` + ключ | `200 refunded`, баланс 10000 |
| 7. История | `GET /v1/wallet/entries`, `GET /v1/orders/{id}` | `topup +10000`, `debit −8000`, `refund +8000` |

Пример на curl (Windows: `curl.exe`):

```bash
curl -s -X POST http://127.0.0.1:8000/v1/topups \
  -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $(uuidgen)" \
  -H "Content-Type: application/json" -d '{"amount_cents": 10000}'
```

Управление моком для ручных экспериментов: `POST /control/webhooks {"mode": "suppress"}` (терять вебхуки), `POST /control/faults {"fail_next_create": "lose_response" | "unavailable" | "reject"}`, `GET /control/events`, `POST /control/events/{id}/redeliver {"new_id": true}`, `POST /control/payment_intents/{pi}/finish_processing`. Потерянный вебхук закрывается сверкой: `POST /internal/topups/{id}/reconcile` с `Authorization: Bearer <SERVICE_TOKEN>`.

## 3. Запуск с реальными тестовыми ключами Stripe

> Этот путь использует тот же код шлюза ([app/payments/stripe_gateway.py](app/payments/stripe_gateway.py)), что и compose с моком (мок говорит на том же HTTP-протоколе, что Stripe SDK). Автотестами против настоящего Stripe он не прогонялся — нужны ваши `sk_test_` ключи.

1. Установите [Stripe CLI](https://docs.stripe.com/stripe-cli) и выполните `stripe login`.
2. Запустите пересылку вебхуков и скопируйте выданный `whsec_...`:
   ```powershell
   stripe listen --forward-to 127.0.0.1:8000/webhooks/stripe --events payment_intent.created,payment_intent.processing,payment_intent.succeeded,payment_intent.payment_failed,payment_intent.canceled
   ```
3. Создайте `.env` из `.env.example` и задайте:
   ```ini
   STRIPE_API_KEY=sk_test_...        # только тестовый ключ: livemode-платёж сервис считает несоответствием
   STRIPE_WEBHOOK_SECRET=whsec_...   # из stripe listen
   STRIPE_API_BASE=                  # пусто = api.stripe.com (для CLI на хосте)
   CONTAINER_STRIPE_API_BASE=        # пусто = api.stripe.com (для контейнеров)
   JWT_SECRET=<не короче 32 байт>     # например: python -c "import secrets; print(secrets.token_urlsafe(48))"
   SERVICE_TOKEN=<случайная строка>
   ```
   С реальным Stripe сервис не стартует, если какой-то из секретов остался dev-заглушкой из `docker-compose.yml`: они публичны, и с ними любой может выпустить токен покупателя или вызвать `/internal/*`.
4. Поднимите стек без профиля мока: `docker compose up -d --build`.
5. Создайте пополнение (раздел 2, шаг 1), затем подтвердите PaymentIntent тестовой картой — без фронтенда это делается со стороны сервера:
   ```powershell
   stripe payment_intents confirm pi_... --payment-method pm_card_visa
   ```
   Отказ карты: `pm_card_chargeDeclined`. Через несколько секунд `GET /v1/topups/{id}` покажет `succeeded`, баланс вырастет.

## 4. Тесты

```powershell
docker compose up -d db                      # нужен только PostgreSQL
.venv\Scripts\python -m pytest               # 142 теста
.venv\Scripts\python -m ruff check .
```

macOS / Linux:

```bash
docker compose up -d db
.venv/bin/pytest
.venv/bin/ruff check .
```

- Тесты **сами создают** отдельную БД `wallet_test` (`DROP ... WITH (FORCE)` + `CREATE`) и накатывают на неё миграции Alembic. Основная БД `wallet` не затрагивается. Другой адрес — переменная `TEST_DATABASE_URL`. До любого подключения [tests/support/safety.py](tests/support/safety.py) проверяет, что база одноразовая: PostgreSQL, имя оканчивается на `_test`, хост локальный (`127.0.0.1`, `localhost`, `::1`, сокет) или ровно тот, что указан в `TEST_DATABASE_ALLOW_HOST`, и это не та же база, что в `DATABASE_URL`. Иначе pytest останавливается с кодом 4, ничего не тронув.
- Без Docker Compose на хосте и без своей БД: `scripts/demo.sh --full` прогоняет весь набор во временном окружении (см. блок в начале README).
- Используйте `127.0.0.1`, а не `localhost`: на Windows `localhost` сначала пробует `::1`, Docker слушает только IPv4, и каждое новое соединение ждёт ~2 с.
- Приложение работает в том же процессе (ASGI), а у каждого запроса своя `AsyncSession` и своё соединение из пула — гонки идут на настоящих блокировках PostgreSQL. Мок Stripe тоже в процессе; его подписанные вебхуки проходят через реальный маршрут `/webhooks/stripe` и проверку подписи.

**После каждого теста** автоматически ([tests/conftest.py](tests/conftest.py), [tests/support/invariants.py](tests/support/invariants.py)), в одном снимке `REPEATABLE READ`:

- `balance_cents = SUM(delta_cents)` и баланс неотрицателен для каждого кошелька;
- проводки пронумерованы `1..last_seq` без пропусков;
- у `succeeded` ровно одно зачисление на сумму пополнения, у `pending`/`failed` — ни одного; проводки принадлежат своему кошельку;
- набор проводок и версия каждого заказа соответствуют автомату (`created` — пусто, `paid` — один `debit`, `cancelled` — `debit`, затем `refund`, суммы равны цене);
- сохранённые результаты команд ссылаются на проводку нужного вида;
- ни одна транзакция не перезапускалась из-за взаимоблокировки, ошибки сериализации или таймаута блокировки — даже успешный автоповтор считается провалом.

| Файл | Что проверяет |
| --- | --- |
| [test_orders_race.py](tests/test_orders_race.py) | $100 против двух заказов по $80 — детерминированно в обоих порядках и 15 свободных гонок; `pay + cancel` во всех трёх исходах таблицы и свободная гонка; повтор оплаты против первой отмены; `cancel + fulfill`; удержание одного кошелька не тормозит другой; всплеск из 64 + 32 параллельных запросов на 4 кошелька |
| [test_orders_idempotency.py](tests/test_orders_idempotency.py) | Повторы с одного и двух устройств, потеря ответа (повтор воспроизводит результат со свежим снимком), двойная отмена и трата возвращённых денег, `409 idempotency_conflict`, чужой заказ → `404` до проверки ключа, старый отказ воспроизводится, новый ключ после пополнения проходит |
| [test_topups.py](tests/test_topups.py) | Секрет только после привязки, валидация сумм без округления, закрытие страницы и три пополнения (сценарий раздела 5), отказ карты и повтор другой картой, `processing`, недоступность и окончательный отказ Stripe, отмена непривязанного пополнения, секрет несовпадающего PaymentIntent не выдаётся и пополнение завершается `provider_mismatch`, отмена в гонке с подтверждением, пагинация и владение |
| [test_webhooks.py](tests/test_webhooks.py) | Неверная/чужая/устаревшая/отсутствующая подпись → `400` без изменений; дубликаты, событие с новым ID, параллельная сверка и старое `payment_failed` — одно зачисление; устаревшие события; подписанные, но несовпадающие события (сумма, `amount_received`, валюта, `livemode`, чужой PaymentIntent) — без денег; оплаченное не той суммой непривязанное пополнение не закрывается как `failed`; `payment_intent.created` восстанавливает привязку |
| [test_reconcile.py](tests/test_reconcile.py) | Потерянный вебхук, `processing` без вебхуков, потерянный ответ создания (повтор с тем же ключом Stripe), окно 24 ч (`provider_unbound` без повторного создания), пакетная сверка как в CLI, в том числе при множестве брошенных пополнений и при недоступном Stripe |
| [test_ledger_immutability.py](tests/test_ledger_immutability.py) | Триггеры отклоняют `UPDATE`/`DELETE`/`TRUNCATE` журнала, и чем владелец таблицы может их обойти; БД отклоняет второе зачисление и отрицательный баланс; падение процесса после вставки проводки до коммита (в оплате и во вебхуке) не оставляет следов, повтор с тем же ключом или событием применяет эффект один раз |
| [test_migrations.py](tests/test_migrations.py) | Миграция `0002` на базе с проводками: вверх, вниз, снова вверх и до пустой схемы; строки не меняются |
| [test_security.py](tests/test_security.py) | Изоляция кошельков (чужие заказы и пополнения → `404`, чужой курсор пуст), подписи по сырым байтам, точный служебный токен для `/internal/*`, отсутствие `/control/*` в API, отказ стартовать с пустыми или dev-секретами при реальном Stripe, секреты не попадают в логи и тела ошибок, `no-store`, битые курсоры → `422`, граничные суммы |
| [test_db_safety.py](tests/test_db_safety.py) | Предохранитель тестовой БД: принимает только одноразовую `*_test` на локальном или явно разрешённом хосте; отказывает для `wallet`, `postgres`, имён с кавычками, удалённых хостов, не-PostgreSQL и совпадения с `DATABASE_URL` |

## 5. Показательная проверка: $100 и два заказа по $80

**Реалистичная проблема.** Покупатель с балансом $100 жмёт «Оплатить» на двух заказах по $80 с телефона и с ноутбука почти одновременно. Наивная реализация «прочитать баланс → проверить → списать» в двух параллельных транзакциях пропускает обе оплаты: обе прочитали $100.

**Тест** [`test_two_80_orders_against_100_deterministic`](tests/test_orders_race.py) воспроизводит именно эту гонку, причём детерминированно, а не «повезёт — не повезёт»:

1. Пополняет кошелёк на 10 000 центов через полный путь Stripe (PaymentIntent → подтверждение → подписанный вебхук), создаёт два заказа по 8 000.
2. Запускает оплату заказа A и **останавливает её транзакцию сразу после `SELECT … FOR UPDATE` кошелька** (тестовая точка синхронизации, [tests/support/sync.py](tests/support/sync.py)), запоминая PID её бэкенда.
3. Запускает оплату заказа B и через `pg_blocking_pids` **доказывает, что PostgreSQL держит B в ожидании блокировки, захваченной A**.
4. Отпускает A, дожидается обоих ответов и проверяет: A — `200 paid`; B — `409 insufficient_funds` с балансом 2 000 в снимке; заказ B остался `created`; в журнале ровно один `debit −8000`, и он у A; затем общая проверка инвариантов.
5. Параметр `[B]` повторяет всё в обратном порядке — побеждает B. Отдельный тест `..._free_race` 15 раз запускает обе оплаты за общим барьером без назначенного победителя.

```powershell
.venv\Scripts\python -m pytest tests/test_orders_race.py -k two_80 -v
```

macOS / Linux: `.venv/bin/pytest tests/test_orders_race.py -k two_80 -v`

```
tests/test_orders_race.py::test_two_80_orders_against_100_deterministic[A] PASSED
tests/test_orders_race.py::test_two_80_orders_against_100_deterministic[B] PASSED
tests/test_orders_race.py::test_two_80_orders_against_100_free_race PASSED
```

**Доказательство, что тест ловит ошибку.** Мутация «убрать `FOR UPDATE`» (функция `_locked` в [app/services/locking.py](app/services/locking.py) делает обычный `SELECT`) роняет оба детерминированных теста и оба детерминированных `pay + cancel`:

```
AssertionError: expected 1 backend(s) blocked by pid 8680, got []
FAILED tests/test_orders_race.py::test_two_80_orders_against_100_deterministic[A]
FAILED tests/test_orders_race.py::test_two_80_orders_against_100_deterministic[B]
```

Свободная гонка при этой мутации остаётся зелёной — и это тоже показательно: двойное списание всё равно не проходит, потому что срабатывает второй рубеж защиты. Обе транзакции пытаются вставить проводку с одним и тем же `(wallet_id, seq = last_seq + 1)`, вторая получает конфликт первичного ключа, транзакция целиком перезапускается, перечитывает баланс и отказывает. Поэтому порядок блокировок доказывается именно детерминированным тестом через `pg_blocking_pids`, а уникальные индексы журнала и `CHECK (balance_cents >= 0)` — страховка на случай ошибки в коде.

Стабильность. Прежняя строка «109/109, 40/40» расходилась с разделом 4 («110 тестов»): коммит `c5b6616` добавил 38 тестов безопасности к 71 (= 109) и ещё один тест вебхуков (`test_event_without_type_is_unhandled_not_a_crash`), так что в `main` (`9a8dbb4`) pytest собирает 110 тестов, а в трёх файлах с гонками, идемпотентностью и вебхуками — 41; по-видимому, числа в README записаны по прогону до его добавления. В PR #1 их стало 122 (+12 проверок предохранителя тестовой БД), и тогда же перепроверено во временном окружении (PostgreSQL 17.12, Python 3.12): весь набор `scripts/demo.sh --full` — несколько раз подряд, 122/122; три файла с гонками, идемпотентностью и вебхуками — 5 раз подряд, 41/41. Сейчас тестов 142: полный набор прогоняет CI на каждом pull request.

## 6. Ключевые решения

- **Один порядок блокировок для всех путей** ([app/services/locking.py](app/services/locking.py)): строка кошелька `FOR UPDATE` → одна строка заказа или пополнения → результат команды или событие. В транзакции нет второго кошелька или заказа, поэтому нет цикла ожидания. `READ COMMITTED` достаточно: после ожидания `FOR UPDATE` возвращает актуальную строку (`populate_existing` обходит кэш ORM).
- **Журнал append-only с номером проводки** ([app/services/ledger.py](app/services/ledger.py)): `seq = last_seq + 1`, баланс хранится в кошельке и меняется в той же транзакции. Частичные уникальные индексы не дают второго `topup` на пополнение и второго `debit`/`refund` на заказ. `UPDATE`, `DELETE` и `TRUNCATE` отклоняют триггеры.
- **Идемпотентность через сохранённый результат** ([app/services/orders.py](app/services/orders.py)): `order_commands` хранит HTTP-код, `result_code` и `effect_seq` команды `pay`/`cancel` в той же транзакции, что и эффект. Повтор с ключом воспроизводит результат, а снимок заказа и баланса читается заново — запоздалый ответ «оплачено» не скрывает последующий возврат.
- **Stripe только вне транзакций, результат — одной функцией** ([app/services/topups.py](app/services/topups.py)): `apply_intent` — единственное место, где пополнение выходит из `pending`. Через неё идут вебхук, `reconcile`, повтор `POST /v1/topups` и `/cancel`. Переходы только `pending → конечный`, поэтому порядок событий неважен.
- **Секрет выдаётся только для привязанного PaymentIntent.** Отсюда: покупатель не мог оплатить непривязанное пополнение, и его можно закрыть (`/cancel`, окно 24 ч ключей Stripe → `provider_unbound`, несовпадающий PaymentIntent → `provider_mismatch`). Исключение: если в `stripe_events` уже есть успешный платёж по этому пополнению, оно остаётся `pending` до ручного разбора.
- **Вебхук синхронный**: подпись проверяется по исходным байтам, состояние берётся из подписанного `data.object`, всё применяется в одной транзакции вместе с записью в `stripe_events` (дедупликация и аудит). `204` означает «зафиксировано»; ошибка БД → `5xx`, и Stripe повторит доставку.
- **Ответ Stripe делится на два вида** ([app/payments/gateway.py](app/payments/gateway.py)): точный отказ (400/402/404) меняет состояние, всё остальное (сеть, 5xx, 429, ошибки ключа) считается «исход неизвестен» — состояние не меняется, повтор с тем же ключом. Автоповторы SDK выключены.
- **Мок Stripe — одно ядро, два транспорта** ([stripe_mock/](stripe_mock)): HTTP-сервер для compose (совместим с stripe-python) и шлюз в процессе для тестов.

Упрощения относительно полной версии и чем за них платим — таблица в [docs/architecture.md](docs/architecture.md#упрощения-для-тестового-задания).

## 7. Допущения и известные ограничения

**Допущения**

- У покупателя один заранее созданный кошелёк в USD (`create-wallet`). Владелец — `sub` проверенного HS256-токена; токены выпускает внешний сервис, `issue-token` — только для разработки.
- Цена фиксируется при создании заказа из серверного каталога. Оплата и возврат всегда полные; возврат идёт в кошелёк, не на карту.
- Выдача товара — переход заказа в `fulfilled` в этой же БД (`/internal/orders/{id}/fulfill`, служебный токен).
- Только тестовый режим Stripe: PaymentIntent с `livemode: true` считается несоответствием.

**Ограничения**

- **Нет фонового планировщика.** Потерянный вебхук закрывается только сверкой: `python -m app.cli reconcile --older-than 15m` нужно повесить на cron (или вызывать `/internal/topups/{id}/reconcile`). До сверки пополнение видно как `pending`.
- **`POST /v1/topups` ждёт ответа Stripe** (таймаут 10 с). При сбое Stripe клиент получает `503` и повторяет запрос с тем же ключом.
- **Dev-секреты в `docker-compose.yml` публичны.** С моком это допустимо; с реальным Stripe (`STRIPE_API_BASE` пуст) приложение отказывается стартовать с ними, а пустые `STRIPE_WEBHOOK_SECRET`/`SERVICE_TOKEN` не принимаются никогда.
- **Нет отдельной роли БД для журнала**: приложение и Alembic работают под одним пользователем, поэтому триггеры защищают от ошибочного запроса, но не от владельца таблицы: он может сделать `DROP TRIGGER` или `DISABLE TRIGGER`, а суперпользователь (в compose это тот же `wallet`) — `session_replication_role = replica`. От `DROP TABLE` они тоже не защищают. В продакшене нужна роль только с `SELECT, INSERT` на `ledger_entries`.
- **Несоответствия требуют ручного разбора.** События с неизвестным пополнением, чужой суммой или противоречивым итогом записываются в `stripe_events` с `outcome = 'mismatch'` и логируются на уровне `ERROR`; оповещений нет. Команды, которая зачисляет или закрывает такое пополнение, тоже нет: оператор возвращает деньги в Stripe. Привязанное пополнение, чей PaymentIntent изменили в обход сервиса, остаётся `pending`.
- **Наблюдаемость минимальная**: текстовые логи `время уровень логгер сообщение` в stdout, заголовок `X-Request-ID` в ответе (в строки логов не прокидывается), нет метрик и rate limiting.
- **Мок покрывает только используемое подмножество Stripe** (PaymentIntent: create/retrieve/cancel, confirm, `processing`, отказ карты). 3-D Secure (`requires_action`) отдельно не моделируется: для сервиса это обычное незавершённое состояние.
- **Путь с реальным Stripe не покрыт автотестами** (раздел 3).
- **Возврат или спор на стороне Stripe не уменьшает кошелёк.** `charge.refunded` и `charge.dispute.*` подтверждаются `204`, но не обрабатываются и не записываются: если вернуть деньги на карту из Stripe Dashboard, баланс у покупателя останется.
- **Брошенные пополнения не закрываются сами**, и каждая сверка делает по одному запросу к Stripe на каждое `pending` старше порога. Таймаут блокировки одного кошелька (`database_busy`) прерывает весь прогон CLI, остальное доделает следующий.
- **Ключ `sk_live_` не отклоняется при старте.** Деньги он не спишет: каждое пополнение завершится `provider_mismatch` без секрета.
- **Уровень изоляции записи — `READ COMMITTED` по умолчанию сервера**, в коде он не задан. Работа при другом `default_transaction_isolation` не проверялась.
- Нет частичных возвратов, вывода денег, нескольких валют.

## 8. Структура проекта и конфигурация

```
app/
  main.py              # create_app(): lifespan, обработчики ошибок, роутеры
  config.py            # настройки из окружения (pydantic-settings)
  db.py                # пул, транзакция с перезапуском (40P01/40001/23505), снимок для чтения
  models.py            # таблицы и ограничения (раздел 1 docs/architecture.md)
  auth.py              # HS256-токены покупателей, служебный токен
  catalog.py, schemas.py, errors.py
  api/                 # wallet, topups, orders, internal, webhooks
  services/            # locking, ledger, orders, topups, wallet, pages
  payments/            # контракт шлюза и реализация на stripe-python v17
  cli.py               # reconcile, create-wallet, issue-token
stripe_mock/           # core (состояние и события), server (HTTP), gateway (в процессе)
migrations/            # Alembic; 0001_initial — схема, частичные индексы, триггер журнала; 0002 — запрет TRUNCATE
tests/                 # интеграционные и конкурентные тесты; support/ — барьеры, инварианты, клиент
scripts/smoke.py       # основной сценарий против compose-стека
docs/architecture.md   # проектирование
```

| Переменная | Назначение | По умолчанию |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://…` для приложения и Alembic | строится из `POSTGRES_*` |
| `STRIPE_API_KEY` | только `sk_test_…` | `sk_test_mock` |
| `STRIPE_WEBHOOK_SECRET` | секрет подписи вебхуков (`whsec_…`) | `whsec_dev_only` |
| `STRIPE_API_BASE` / `CONTAINER_STRIPE_API_BASE` | адрес Stripe API для хоста / контейнеров; пусто — `api.stripe.com` | мок `http://stripe-mock:12111` |
| `JWT_SECRET` | HS256, не короче 32 байт (проверяется при старте) | dev-заглушка |
| `SERVICE_TOKEN` | токен для `/internal/*` | `dev-only-service-token` |
| `DB_LOCK_TIMEOUT_MS`, `DB_STATEMENT_TIMEOUT_MS`, `DB_POOL_SIZE`, `TX_RETRY_ATTEMPTS` | ограничения очереди при всплесках | 5000, 15000, 10, 3 |
| `TEST_DATABASE_URL` | БД для тестов (пересоздаётся) | `…@127.0.0.1:5432/wallet_test` |
| `TEST_DATABASE_ALLOW_HOST` | нелокальный хост, на котором тестам разрешено пересоздавать `*_test` (временный стек ставит `db`) | не задан |

## 9. Эксплуатация

- **Миграции**: сервис `migrate` выполняет `alembic upgrade head` перед стартом `api`. Новая миграция: `alembic revision -m "..."` (шаблон в `migrations/script.py.mako`), затем `alembic check` должен сказать «No new upgrade operations detected».
- **Сверка**: `docker compose exec api python -m app.cli reconcile --older-than 15m` — обходит все `pending` старше порога, печатает `topup_id статус`, код выхода 1, если Stripe был недоступен.
- **Что смотреть при разборе**: `stripe_events` (`outcome = 'mismatch'`), `topups` в `pending` старше порога сверки, `failure_code` пополнений, логи `wallet.topups` уровня `WARNING`/`ERROR`. Секреты, токены и данные карт в логи не пишутся.
- **Найти платёж, который не зачислен** (`intent_id` — это PaymentIntent в Stripe):
  ```sql
  SELECT created_at, topup_id, intent_id, event_type, detail
  FROM stripe_events WHERE outcome = 'mismatch' ORDER BY created_at DESC;
  ```
- **Ответы `503`**: `provider_unavailable` (Stripe не ответил) и `database_busy` (таймаут блокировки или исчерпаны перезапуски) — клиент повторяет запрос с тем же `Idempotency-Key`.

## 10. Логи сессий агентов (`agent_sessions/`)

Проект сделан двумя агентами по очереди, 18 декабря 2026 (время UTC+5). Логи выгружены как есть, в формате JSONL — одно событие на строку. Сохранены весь порядок событий, рассуждения, вызовы инструментов с выводом, неудачные попытки и исправления.

| Файл | Агент | Этап | Коммиты |
| --- | --- | --- | --- |
| [`01_codex_architecture_design.jsonl`](agent_sessions/01_codex_architecture_design.jsonl) | OpenAI Codex (Codex Desktop), основной поток, 14:49–15:02 | Проектирование: первая версия [docs/architecture.md](docs/architecture.md) — модель данных, журнал, блокировки, жизненный цикл пополнения, план тестов | `dbb4b20` |
| [`01_codex_architecture_design.subagent_herschel.jsonl`](agent_sessions/01_codex_architecture_design.subagent_herschel.jsonl) | Codex, субагент «Herschel», запущен основным потоком | Задача `reader_orders`: проверка, что по одному `architecture.md` однозначно предсказываются ответы API и проводки в сценариях заказов ($100 и два заказа по $80, гонка `pay + cancel`, повтор ключа после возврата) | — |
| [`01_codex_architecture_design.subagent_newton.jsonl`](agent_sessions/01_codex_architecture_design.subagent_newton.jsonl) | Codex, субагент «Newton», запущен основным потоком | Задача `reader_stripe`: та же проверка для пополнений (отказ карты, потеря ответа Stripe, дубли вебхуков); отметил две неясности в разделах 4–5 | — |
| [`02_claude_code_implementation.jsonl`](agent_sessions/02_claude_code_implementation.jsonl) | Claude Code (Claude Opus 5.5, десктоп-приложение), 15:02–16:30 | Упрощение скоупа в `architecture.md`; этап 1 — инфраструктура, модели, миграция; этап 2 — сервисы, API, CLI, мок Stripe; этап 3 — тесты и README; аудит безопасности; выгрузка этих логов | `1e572b0`, `d0a9e4d`, `cc7ac1f`, `bb334b0`, `ce32a18`, `c5b6616` и коммит с `agent_sessions/` |

Работа шла по этапам: после каждого этапа агент показывал результат проверки (миграция на чистом PostgreSQL, сквозной сценарий в compose, прогоны `pytest`), а коммит и пуш делались только после подтверждения человеком.

**Как читать.**
- Codex: строка `session_meta`, затем `response_item` (`message` — реплики, `reasoning` — рассуждения, в логе зашифрованы самим Codex; `custom_tool_call` / `function_call` и их `*_output` — команды и вывод) и служебные `event_msg`.
- Claude Code: строки `user` / `assistant` (в `message.content` — текст, `tool_use` с входом инструмента и `tool_result` с выводом), `attachment` (контекст, который приложение подмешивает к запросу) и служебные строки приложения. Контекст сессии дважды сжимался — там, где строка `user` начинается с «This session is being continued…», лежит сводка предыдущей части; события до неё в файле сохранены полностью.
- Лог Claude Code снят во время сессии, перед коммитом с `agent_sessions/`, поэтому сам этот коммит и слияние в `main` в нём не отражены.

**Что замаскировано.** Только значения, строки не удалялись; число и порядок событий совпадают с исходными файлами.
- `<user>`, `<git-user>`, `<email>`, `<email-user>`: имя пользователя ОС в путях и выводе `ls`, имя автора git, адрес почты.
- `<timezone>`: часовой пояс из контекста окружения.
- `<redacted>`: личная настройка из памяти приложения, не относящаяся к проекту.
- `pi_…_secret_<redacted>`: client secret'ы PaymentIntent мока.
- Реальных ключей Stripe, токенов GitHub и API-ключей в логах не было. Встречающиеся `sk_test_mock`, `whsec_dev_only`, `dev-only-*` — публичные dev-заглушки из `docker-compose.yml`.
