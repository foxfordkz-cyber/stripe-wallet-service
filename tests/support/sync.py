"""Deterministic race control.

`Gate` plugs into the after-wallet-lock hook: the first matching transaction records its
backend pid, signals `locked` and waits for `release` while still holding the wallet lock.
`wait_blocked_by` then proves through pg_blocking_pids that the competing request really
waits on that lock before the test lets the first one go.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Iterable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

TIMEOUT_S = 10.0


class Gate:
    def __init__(self, operation: str, wallet_id: uuid.UUID | None = None) -> None:
        self.operation = operation
        self.wallet_id = wallet_id
        self.locked = asyncio.Event()
        self.release = asyncio.Event()
        self.pid: int | None = None
        self._armed = True

    async def __call__(self, session: AsyncSession, wallet_id: uuid.UUID, operation: str) -> None:
        if not self._armed or operation != self.operation:
            return
        if self.wallet_id is not None and wallet_id != self.wallet_id:
            return
        self._armed = False  # pause exactly one transaction (re-runs pass through)
        self.pid = int(await session.scalar(text("SELECT pg_backend_pid()")))
        self.locked.set()
        await asyncio.wait_for(self.release.wait(), TIMEOUT_S)

    async def wait_locked(self) -> int:
        await asyncio.wait_for(self.locked.wait(), TIMEOUT_S)
        assert self.pid is not None
        return self.pid


async def wait_blocked_by(engine: AsyncEngine, blocker_pid: int, count: int = 1) -> list[int]:
    """Wait until `count` backends are blocked by `blocker_pid`; return their pids."""
    deadline = asyncio.get_running_loop().time() + TIMEOUT_S
    async with engine.connect() as conn:
        while True:
            rows = await conn.execute(
                text("SELECT pid FROM pg_stat_activity WHERE :blocker = ANY(pg_blocking_pids(pid))"),
                {"blocker": blocker_pid},
            )
            pids = [r.pid for r in rows]
            if len(pids) >= count:
                return pids
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"expected {count} backend(s) blocked by pid {blocker_pid}, got {pids}")
            await asyncio.sleep(0.01)


@asynccontextmanager
async def held_wallet(engine: AsyncEngine, wallet_id: uuid.UUID) -> AsyncIterator[None]:
    """Another connection holds the wallet row, as a slow or stuck transaction does."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1 FROM wallets WHERE id = :w FOR UPDATE"), {"w": wallet_id})
        yield


async def gather_all(*aws: Awaitable[Any] | Iterable[Awaitable[Any]]) -> list[Any]:
    flat: list[Awaitable[Any]] = []
    for item in aws:
        flat.extend(item if isinstance(item, list | tuple) else [item])  # type: ignore[arg-type]
    return await asyncio.wait_for(asyncio.gather(*flat), TIMEOUT_S * 3)


async def free_race(*calls: Any) -> list[Any]:
    """Start all calls together behind a barrier, with no predetermined winner."""
    barrier = asyncio.Barrier(len(calls))

    async def run(call: Any) -> Any:
        await barrier.wait()
        return await call()

    return await gather_all([run(c) for c in calls])
