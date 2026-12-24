"""The queue of the worker: a table in PostgreSQL. docs/decision-queue.md says why it is not a broker.

A worker takes a task in one short transaction (`FOR UPDATE SKIP LOCKED`). Then the task belongs to it until the
lease ends, and no transaction is open while it asks Stripe. A worker that was killed cannot say so: its lease
ends, and the next worker takes the task.

The queue only saves work, it does not protect the money. If a lease ends too early and two workers have the same
top-up, the wallet lock and the status of the top-up let one of them credit it (services/topups.py).

These transactions lock rows of `worker_tasks` only, never a wallet or a top-up. All times are those of PostgreSQL.
"""

import random
import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, Text, and_, any_, cast, delete, func, literal, select, update
from sqlalchemy.dialects.postgresql import ARRAY, UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.db import Database
from app.models import SWEEP_KINDS, Topup, WorkerTask

KILLED = "the worker stopped in the middle of the last attempt"


class TaskQueue:
    def __init__(self, db: Database, settings: Settings, every: timedelta = timedelta(minutes=15)) -> None:
        self.db = db
        self.settings = settings
        self.every = every  # the pause between two sweeps

    def lease_of(self, task: WorkerTask) -> timedelta:
        lease = timedelta(seconds=self.settings.worker_lease_s)
        return lease if task.topup_id is not None else max(lease, self.every)

    def pause_after(self, attempts: int) -> timedelta:
        """Doubles with every attempt. The random part only adds, so the sum of all pauses is never shorter."""
        doubled = self.settings.worker_retry_base_s * 2 ** min(attempts - 1, 30)
        pause = min(doubled, self.settings.worker_retry_max_s)
        return timedelta(seconds=pause * random.uniform(1.0, 1.1))

    # --- filling ------------------------------------------------------------------------

    async def add_sweeps(self) -> None:
        """At the start of a worker. A sweep that is already planned stays, so restarts do not repeat it, but it
        is not later than the present `every`."""
        new = insert(WorkerTask).values([{"key": kind, "kind": kind} for kind in SWEEP_KINDS])
        await self._execute(new.on_conflict_do_update(
            index_elements=["key"],
            set_={"run_at": func.least(WorkerTask.run_at, func.now() + self.every)},
            where=WorkerTask.lease.is_(None),
        ))

    async def add_pending(self, older_than: timedelta) -> int:
        """One task for every pending top-up older than `older_than`. The top-up itself is the record of the work:
        it was committed before Stripe was asked, so there is no message that can be lost on the way here."""

        async def tx(session: AsyncSession) -> int:
            # Given up, but settled by a webhook, a customer or `cli reconcile` in the meantime.
            await session.execute(delete(WorkerTask).where(
                WorkerTask.kind == "topup_pending", WorkerTask.gave_up_at.is_not(None),
                WorkerTask.topup_id == Topup.id, Topup.status != "pending",
            ).execution_options(synchronize_session=False))
            stuck = and_(Topup.status == "pending", Topup.created_at <= func.now() - older_than)
            return (await session.execute(self._new("topup_pending", stuck))).rowcount  # type: ignore[attr-defined]

        return await self.db.run_transaction(tx)

    async def add_reversals(self, topup_ids: Iterable[uuid.UUID]) -> int:
        chosen = Topup.id == any_(literal(list(topup_ids), ARRAY(UUID(as_uuid=True))))
        return await self._execute(self._new("topup_reversal", chosen))

    # --- working ------------------------------------------------------------------------

    async def claim(self) -> WorkerTask | None:
        """The task that has waited longest, now leased to the caller. Other workers skip a row that is being
        taken, so they never wait for each other. A task with `gave_up_at` was given up here and is not leased."""

        async def tx(session: AsyncSession) -> WorkerTask | None:
            due = (
                select(WorkerTask, func.now())
                .where(WorkerTask.gave_up_at.is_(None), WorkerTask.run_at <= func.now())
                .order_by(WorkerTask.run_at, WorkerTask.key)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            row = (await session.execute(due)).one_or_none()
            if row is None:
                return None
            task, now = row
            if task.topup_id is not None and task.attempts >= self.settings.worker_max_attempts:
                task.lease, task.gave_up_at, task.last_error = None, now, KILLED
                return task
            task.attempts += 1
            task.lease = uuid.uuid4()
            task.run_at = now + self.lease_of(task)
            return task

        return await self.db.run_transaction(tx)

    async def done(self, task: WorkerTask) -> bool:
        """False: the lease had ended and the task is not ours any more."""
        if task.topup_id is not None:
            return await self._execute(delete(WorkerTask).where(self._mine(task))) == 1
        return await self._return(task, attempts=0, last_error=None, run_at=func.now() + self.every)

    async def failed(self, task: WorkerTask, error: str) -> bool:
        """Plan the next attempt, or give the task up after the last one. A sweep is never given up: without it
        nobody would find new work."""
        pause = self.pause_after(task.attempts)
        if task.topup_id is None:
            return await self._return(task, last_error=error, run_at=func.now() + min(pause, self.every))
        last = task.attempts >= self.settings.worker_max_attempts
        return await self._return(
            task, last_error=error, run_at=func.now() + pause, gave_up_at=func.now() if last else None
        )

    async def hand_back(self, task: WorkerTask) -> bool:
        """The worker was asked to stop. The attempt does not count, and the next worker can start at once."""
        return await self._return(task, attempts=task.attempts - 1, run_at=func.now())

    # --- for a person -------------------------------------------------------------------

    async def failing(self) -> list[WorkerTask]:
        """Tasks that were given up, then those that failed and will be tried again."""
        stmt = select(WorkerTask).where(WorkerTask.last_error.is_not(None))
        async with self.db.sessionmaker() as session:
            return list(await session.scalars(stmt.order_by(WorkerTask.gave_up_at.nulls_last(), WorkerTask.run_at)))

    async def retry(self, topup_id: uuid.UUID | None = None) -> int:
        """Start again with one task that was given up, or with all of them."""
        chosen = WorkerTask.gave_up_at.is_not(None)
        if topup_id is not None:
            chosen = and_(chosen, WorkerTask.topup_id == topup_id)
        return await self._execute(
            update(WorkerTask).where(chosen).values(gave_up_at=None, attempts=0, run_at=func.now())
        )

    # --- helpers ------------------------------------------------------------------------

    @staticmethod
    def _new(kind: str, which: ColumnElement[bool]) -> Any:
        """A task for each chosen top-up. One that has a task already keeps it, with its attempts and its pause."""
        found = select(cast(Topup.id, Text), literal(kind), Topup.id).where(which)
        return insert(WorkerTask).from_select(["key", "kind", "topup_id"], found).on_conflict_do_nothing()

    @staticmethod
    def _mine(task: WorkerTask) -> ColumnElement[bool]:
        return and_(WorkerTask.key == task.key, WorkerTask.lease == task.lease)

    async def _return(self, task: WorkerTask, **values: Any) -> bool:
        return await self._execute(update(WorkerTask).where(self._mine(task)).values(lease=None, **values)) == 1

    async def _execute(self, stmt: Any) -> int:
        async def tx(session: AsyncSession) -> int:
            # Rows of a bulk statement are not in the session, so there is nothing to synchronise.
            result = await session.execute(stmt, execution_options={"synchronize_session": False})
            return result.rowcount  # type: ignore[attr-defined]

        return await self.db.run_transaction(tx)
