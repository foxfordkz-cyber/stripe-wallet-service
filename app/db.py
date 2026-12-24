"""Engine, sessions and the transaction runner.

Every write runs through `run_transaction`: one fresh AsyncSession per attempt, one
transaction at the server's default isolation level (READ COMMITTED unless somebody changed
it; the tests run at all three), commit before the result is returned. A deadlock (40P01),
serialization failure (40001) or unique conflict (23505) re-runs the whole function with
jitter; lock/statement timeouts and exhausted retries surface as `DatabaseBusy` (HTTP 503).
If no connection becomes free in time, SQLAlchemy raises its own `TimeoutError`, which is not a
`DBAPIError`. It passes through here, and app/main.py turns it into the same 503.
"""

import asyncio
import collections
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings

T = TypeVar("T")

DEADLOCK = "40P01"
SERIALIZATION_FAILURE = "40001"
LOCK_NOT_AVAILABLE = "55P03"  # lock_timeout
QUERY_CANCELED = "57014"  # statement_timeout
UNIQUE_VIOLATION = "23505"

RETRYABLE = frozenset({DEADLOCK, SERIALIZATION_FAILURE})
BUSY = RETRYABLE | {LOCK_NOT_AVAILABLE, QUERY_CANCELED}
# A unique conflict (e.g. on a ledger index) means another transaction already did the work:
# roll back and re-run the whole function, which re-reads the state under locks.
RERUN = RETRYABLE | {UNIQUE_VIOLATION}


class DatabaseBusy(Exception):
    """The database could not serve the transaction in time; the client may retry with the same key."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"database busy ({sqlstate})")
        self.sqlstate = sqlstate


def sqlstate(exc: BaseException) -> str | None:
    """SQLSTATE of a DBAPIError raised through the asyncpg adapter, if any."""
    orig = getattr(exc, "orig", None)
    for candidate in (orig, getattr(orig, "__cause__", None)):
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if code:
            return str(code)
    return None


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_timeout=settings.db_pool_timeout_s,
            pool_pre_ping=True,
            connect_args={
                "server_settings": {
                    "application_name": "wallet-service",
                    "lock_timeout": str(settings.db_lock_timeout_ms),
                    "statement_timeout": str(settings.db_statement_timeout_ms),
                    "idle_in_transaction_session_timeout": str(settings.db_idle_in_transaction_timeout_ms),
                }
            },
        )
        # autoflush off: nothing is written implicitly before the explicit row locks are taken.
        self.sessionmaker = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        # SQLSTATEs that forced a re-run or a 503; tests treat any lock-related entry as a failure.
        # Bounded: lives on the Database singleton for the whole process. Read by tests.
        self.retry_log: collections.deque[str] = collections.deque(maxlen=1000)

    async def dispose(self) -> None:
        await self.engine.dispose()

    async def run_transaction(self, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
        attempts = max(1, self.settings.tx_retry_attempts)
        for attempt in range(1, attempts + 1):
            try:
                async with self.sessionmaker() as session, session.begin():
                    return await fn(session)
            except DBAPIError as exc:
                code = sqlstate(exc)
                if code in RERUN or code in BUSY:
                    self.retry_log.append(code or "")
                if code in RERUN and attempt < attempts:
                    await asyncio.sleep(random.uniform(0.005, 0.05) * attempt)
                    continue
                if code in BUSY:
                    raise DatabaseBusy(code) from exc
                raise
        raise AssertionError("unreachable")

    async def read_snapshot(self, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
        """Run several reads against one consistent snapshot (REPEATABLE READ READ ONLY)."""
        # Closing the session (not rollback()) ends the read-only transaction and detaches the
        # loaded objects without expiring them, so callers can still read their attributes.
        async with self.sessionmaker() as session:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            await session.execute(text("SET TRANSACTION READ ONLY"))
            return await fn(session)
