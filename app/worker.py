"""The worker: `reconcile` on a schedule, without cron. Started by `python -m app.cli worker`.

It takes one task after another from the queue (services/tasks.py). A sweep looks for work and only writes tasks.
The task of a top-up calls `TopupService.reconcile`, the same function as the service route and the CLI, so
everything that protects the money there protects it here. For more speed start more workers.

It can be killed at any moment: tests/test_worker_crash.py does it at each place where that could cost money.
"""

import asyncio
import logging
import signal
from dataclasses import dataclass
from datetime import timedelta

from app.config import Settings
from app.db import Database, DatabaseBusy
from app.errors import ProviderUnavailableError
from app.models import WorkerTask
from app.payments.gateway import PaymentGateway
from app.services.tasks import TaskQueue
from app.services.topups import TopupService, reversal_line

log = logging.getLogger("wallet.worker")

# One attempt ends before its lease does, so that a slow worker stops before another one starts.
SHARE_OF_LEASE = 0.8
DATABASE_PAUSE_MAX_S = 30.0


@dataclass(frozen=True)
class Schedule:
    """The options of the command, the same words as those of `cli reconcile`."""

    every: timedelta = timedelta(minutes=15)
    older_than: timedelta = timedelta(minutes=15)
    reversals_within: timedelta = timedelta(days=120)
    apply_reversals: bool = False


def describe(exc: Exception) -> str:
    cause = f" ({exc.__cause__})" if isinstance(exc, ProviderUnavailableError) and exc.__cause__ else ""
    return f"{type(exc).__name__}: {exc}{cause}".removesuffix(": ")[:500]


class Worker:
    def __init__(self, topups: TopupService, queue: TaskQueue, settings: Settings, schedule: Schedule) -> None:
        self.topups = topups
        self.queue = queue
        self.settings = settings
        self.schedule = schedule
        self.stop = asyncio.Event()

    async def run(self) -> None:
        """Work until `stop` is set. The queue is in the database, so if the database is away there is nothing to
        do but wait: the process stays, with a growing pause, and goes on by itself."""
        planned, failures = False, 0
        while not self.stop.is_set():
            try:
                if not planned:
                    await self.queue.add_sweeps()
                    planned = True
                found = await self._next()
            except Exception as exc:
                failures += 1
                pause = min(0.5 * 2 ** min(failures, 10), DATABASE_PAUSE_MAX_S)
                log.warning("no answer from the queue, next try in %.0f s: %s", pause, describe(exc))
                await self._sleep(pause)
                continue
            failures = 0
            if not found:
                await self._sleep(self.settings.worker_poll_s)

    async def _sleep(self, seconds: float) -> None:
        try:
            async with asyncio.timeout(seconds):
                await self.stop.wait()
        except TimeoutError:
            pass

    async def _next(self) -> bool:
        task = await self.queue.claim()
        if task is None:
            return False
        if task.gave_up_at is not None:
            log.error("gave up %s after %s attempts: %s", task.key, task.attempts, task.last_error)
            return True
        try:
            async with asyncio.timeout(self.queue.lease_of(task).total_seconds() * SHARE_OF_LEASE):
                await self._attempt(task)
        except asyncio.CancelledError:  # stop_after_signal: there was no time left to finish
            await self.queue.hand_back(task)
            log.info("handed back %s", task.key)
            raise
        except Exception as exc:
            await self._failed(task, exc)
        else:
            if not await self.queue.done(task):
                log.warning("the lease of %s ended before the attempt did", task.key)
        return True

    async def _failed(self, task: WorkerTask, exc: Exception) -> None:
        # The first two are known and pass by themselves. Anything else is a fault, and the trace helps to find it.
        known = isinstance(exc, ProviderUnavailableError | DatabaseBusy | TimeoutError)
        log.warning("attempt %s of %s failed: %s", task.attempts, task.key, describe(exc), exc_info=None if known else exc)
        if not await self.queue.failed(task, describe(exc)):
            log.warning("the lease of %s ended before the attempt did", task.key)
        elif task.topup_id is not None and task.attempts >= self.settings.worker_max_attempts:
            log.error("gave up %s after %s attempts: %s", task.key, task.attempts, describe(exc))

    async def _attempt(self, task: WorkerTask) -> None:
        if task.topup_id is not None:
            topup = await self.topups.reconcile(task.topup_id)
            log.info("reconciled topup_id=%s status=%s attempt=%s", topup.id, topup.status, task.attempts)
        elif task.kind == "sweep_pending":
            added = await self.queue.add_pending(self.schedule.older_than)
            log.info("sweep of pending top-ups: %s new task(s)", added)
        else:
            await self._sweep_reversals()

    async def _sweep_reversals(self) -> None:
        """Refunds and disputes that the wallet does not have yet. Each top-up gets its own task, so one that
        always fails does not stop the others. Without `apply_reversals` they are only written to the log: a debt
        cannot be undone, so a person reads this before old refunds are applied for the first time."""
        missing = set()
        for preview in await self.topups.preview_reversals(self.schedule.reversals_within):
            if preview.outcome in ("applied", "error") and preview.topup_id is not None:
                missing.add(preview.topup_id)
            if preview.outcome == "mismatch":
                log.error("refund or dispute needs a person: %s", " ".join(reversal_line(preview)))
            elif preview.outcome != "ignored":
                log.info("refund or dispute: %s", " ".join(reversal_line(preview)))
        if self.schedule.apply_reversals:
            added = await self.queue.add_reversals(missing)
            log.info("sweep of refunds and disputes: %s new task(s)", added)
        elif missing:
            log.warning("refunds and disputes of %s top-up(s) were only reported; --apply-reversals applies them", len(missing))


def stop_after_signal(worker: Worker, timeout_s: float) -> None:
    """SIGTERM and SIGINT: take no new task, finish the present one. If it needs longer than `timeout_s`, it is
    cancelled, its transaction is rolled back and the task goes back to the queue."""
    loop, running = asyncio.get_running_loop(), asyncio.current_task()
    assert running is not None

    def stop() -> None:
        if not worker.stop.is_set():
            log.info("stopping")
            worker.stop.set()
            loop.call_later(timeout_s, running.cancel)

    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: loop.call_soon_threadsafe(stop))


async def run_worker(settings: Settings, gateway: PaymentGateway, schedule: Schedule) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db = Database(settings)
    worker = Worker(TopupService(db, gateway, settings), TaskQueue(db, settings, schedule.every), settings, schedule)
    stop_after_signal(worker, settings.worker_stop_timeout_s)
    log.info("started: every %s, top-ups older than %s", schedule.every, schedule.older_than)
    try:
        await worker.run()
    except asyncio.CancelledError:
        pass  # only stop_after_signal cancels this task
    finally:
        await gateway.aclose()
        await db.dispose()
    log.info("stopped")
    return 0
