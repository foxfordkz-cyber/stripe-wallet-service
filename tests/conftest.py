"""Test stand (docs/architecture.md, section 5).

- Real PostgreSQL: a dedicated database (TEST_DATABASE_URL, default wallet_test on the compose
  Postgres at localhost:5432), dropped, recreated and migrated with Alembic once per run, after
  tests/support/safety.py has confirmed it is disposable.
- The app runs in-process over ASGI, so tests can pause a transaction right after it locks a
  wallet. Every request still gets its own AsyncSession and pooled connection.
- The Stripe mock runs in-process too; its signed webhooks go through the real
  /webhooks/stripe route and signature check.
- After every test: drain pending webhooks, check all invariants in one snapshot, and fail if
  any transaction had to be re-run because of a deadlock, serialization failure or lock timeout.
- TEST_ISOLATION sets the default isolation level of the test database. The app never sets a level
  for its writes, so they run at this one. Above READ COMMITTED a serialization failure is how
  PostgreSQL reports a lost race, so there (and only there) its re-runs are expected.
"""

import asyncio
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import asyncpg
import httpx
import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import Services
from app.auth import issue_token
from app.config import Settings
from app.db import BUSY, SERIALIZATION_FAILURE, Database
from app.main import create_app
from app.models import Wallet
from app.services.locking import set_after_wallet_lock_hook
from stripe_mock.core import MockStripe
from stripe_mock.gateway import MockGateway
from tests.support.customer import Customer
from tests.support.invariants import assert_invariants
from tests.support.safety import UnsafeTestDatabase, check_disposable

if TYPE_CHECKING:
    from tests.support.worker import Stand

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/wallet_test"
)
WEBHOOK_SECRET = "whsec_test_only"
SERVICE_TOKEN = "test-service-token"
READ_COMMITTED = "read committed"
ISOLATION_LEVELS = (READ_COMMITTED, "repeatable read", "serializable")
ISOLATION = os.environ.get("TEST_ISOLATION", READ_COMMITTED).strip().lower()
# Above READ COMMITTED every commit on a wallet re-runs all the transactions that wait for it, so the
# burst test uses up the default 3 attempts and gets 503. TX_RETRY_ATTEMPTS=3 shows that.
TX_RETRY_ATTEMPTS = int(os.environ.get("TX_RETRY_ATTEMPTS") or (3 if ISOLATION == READ_COMMITTED else 30))


def _run_in_thread(coro_factory: Callable[[], Awaitable[None]]) -> None:
    errors: list[BaseException] = []

    def target() -> None:
        try:
            asyncio.run(coro_factory())  # type: ignore[arg-type]
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]


@pytest.fixture(scope="session")
def database_url() -> str:
    if ISOLATION not in ISOLATION_LEVELS:
        pytest.exit(f"TEST_ISOLATION must be one of {ISOLATION_LEVELS}", returncode=pytest.ExitCode.USAGE_ERROR)
    # Before any connection: the next step drops this database.
    try:
        url = check_disposable(
            TEST_DATABASE_URL,
            app_url=os.environ.get("DATABASE_URL"),
            allow_host=os.environ.get("TEST_DATABASE_ALLOW_HOST"),
        )
    except UnsafeTestDatabase as exc:
        pytest.exit(f"unsafe TEST_DATABASE_URL, nothing was touched: {exc}", returncode=pytest.ExitCode.USAGE_ERROR)

    async def recreate() -> None:
        conn = await asyncpg.connect(
            user=url.username, password=url.password, host=url.host, port=url.port or 5432, database="postgres",
            timeout=10,
        )
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)')
            await conn.execute(f'CREATE DATABASE "{url.database}"')
            await conn.execute(f"ALTER DATABASE \"{url.database}\" SET default_transaction_isolation TO '{ISOLATION}'")
        finally:
            await conn.close()

    _run_in_thread(recreate)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT, env={**os.environ, "DATABASE_URL": TEST_DATABASE_URL}, capture_output=True, text=True,
    )
    assert result.returncode == 0, f"alembic upgrade failed:\n{result.stderr}"
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def settings(database_url: str) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=database_url,
        stripe_api_key="sk_test_unused_in_process",
        stripe_webhook_secret=WEBHOOK_SECRET,
        jwt_secret="test-only-jwt-secret-0123456789abcdef",
        service_token=SERVICE_TOKEN,
        db_pool_size=20,
        db_max_overflow=50,
        db_pool_timeout_s=15,
        db_lock_timeout_ms=10_000,
        tx_retry_attempts=TX_RETRY_ATTEMPTS,
    )


@dataclass
class Stack:
    settings: Settings
    http: httpx.AsyncClient
    stripe: MockStripe
    db: Database
    engine: AsyncEngine  # separate engine for checks (pg_blocking_pids, invariants, raw SQL)
    services: Services

    @property
    def service(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {SERVICE_TOKEN}"}


@pytest.fixture(scope="session")
async def stack(settings: Settings, database_url: str) -> AsyncIterator[Stack]:
    stripe = MockStripe(webhook_secret=WEBHOOK_SECRET)
    app = create_app(settings, MockGateway(stripe))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    engine = create_async_engine(database_url, poolclass=NullPool)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://wallet.test", timeout=30) as http:

            async def deliver(payload: bytes, signature: str) -> int:
                response = await http.post(
                    "/webhooks/stripe",
                    content=payload,
                    headers={"Content-Type": "application/json", "Stripe-Signature": signature},
                )
                return response.status_code

            stripe.deliver = deliver
            async with app.state.db.sessionmaker() as session:  # the app's own connection, not the test's
                assert await session.scalar(text("SHOW transaction_isolation")) == ISOLATION
            yield Stack(settings, http, stripe, app.state.db, engine, app.state.services)
            await stripe.drain()
    await engine.dispose()


@pytest.fixture(autouse=True)
async def isolation(stack: Stack) -> AsyncIterator[None]:
    stack.stripe.webhook_mode = "deliver"
    stack.stripe.webhook_delay_s = 0.0
    stack.stripe.fail_next_create = None
    set_after_wallet_lock_hook(None)
    stack.db.retry_log.clear()
    yield
    set_after_wallet_lock_hook(None)
    stack.stripe.webhook_mode = "deliver"
    await stack.stripe.drain()
    await assert_invariants(stack.engine)
    expected = set() if ISOLATION == READ_COMMITTED else {SERIALIZATION_FAILURE}
    lock_problems = [code for code in stack.db.retry_log if code in BUSY - expected]
    assert not lock_problems, f"deadlock / serialization / lock-timeout re-runs: {lock_problems}"


MakeCustomer = Callable[[], Awaitable[Customer]]


@pytest.fixture
def make_customer(stack: Stack) -> MakeCustomer:
    async def make() -> Customer:
        owner_id = f"customer-{uuid.uuid4()}"
        async with stack.engine.begin() as conn:
            wallet_id = (await conn.execute(insert(Wallet).values(owner_id=owner_id).returning(Wallet.id))).scalar_one()
        token = issue_token(stack.settings, owner_id)
        return Customer(owner_id, wallet_id, token, stack.http, stack.stripe)

    return make


@pytest.fixture
async def customer(make_customer: MakeCustomer) -> Customer:
    return await make_customer()


@pytest.fixture
async def stand(stack: Stack, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator["Stand"]:
    """Worker processes next to the application of the test, with the same database and the same Stripe mock."""
    from tests.support.worker import worker_stand  # it imports this module

    monkeypatch.setenv("MOCK_WEBHOOK_SECRET", WEBHOOK_SECRET)
    async with worker_stand(stack, tmp_path) as ready:
        yield ready
