"""The real worker command with one place where it freezes. Started by tests/support/worker.py.

    python -m tests.support.worker_process PLACE ID[,ID...] worker --every 1s ...

At the place the whole process stands still, as after SIGSTOP: the event loop, its timeouts and its connections.
It writes `paused` to stdout and goes on after a line on stdin. The code in `app` does not know about this."""

import os
import sys
from collections.abc import Callable
from typing import Any

import app.services.reversals as reversals_module
import app.services.topups as topups_module
from app.cli import main
from app.payments.stripe_gateway import StripeGateway
from app.services.locking import set_after_wallet_lock_hook
from app.services.tasks import TaskQueue
from app.services.topups import TopupService

armed = True
applying_refund = False
ids: set[str] = set()


def freeze() -> None:
    global armed
    if not armed:
        return
    armed = False
    print("paused", flush=True)
    if not sys.stdin.readline():
        os._exit(1)  # the test is gone


def mine(*args: Any) -> bool:
    """One of the arguments is, or belongs to, the top-up of the test."""
    return any(str(v) in ids for a in args for v in (a, getattr(a, "id", None), getattr(a, "topup_id", None)))


def freeze_at(owner: Any, name: str, *, before: bool = False, when: Callable[..., bool] = mine) -> None:
    original = getattr(owner, name)

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        chosen = when(*args, *kwargs.values())
        if before and chosen:
            freeze()
        result = await original(*args, **kwargs)
        if not before and chosen:
            freeze()
        return result

    setattr(owner, name, wrapper)


def anything(*_: Any) -> bool:
    return True


def wallet_locked() -> None:
    async def hook(_: Any, wallet_id: Any, operation: str) -> None:
        if operation == "topup_apply" and mine(wallet_id):
            freeze()

    set_after_wallet_lock_hook(hook)


def refund_written() -> None:
    """Only when the refund is applied: the sweep runs the same code and rolls it back."""
    original = TopupService.apply_reversal

    async def apply(*args: Any, **kwargs: Any) -> Any:
        global applying_refund
        applying_refund = True
        try:
            return await original(*args, **kwargs)
        finally:
            applying_refund = False

    TopupService.apply_reversal = apply  # type: ignore[method-assign]
    freeze_at(reversals_module, "append_entry", when=lambda *args: applying_refund and mine(*args))


PLACES: dict[str, Callable[[], None]] = {
    # The sweep has its lease, nothing is written yet; then its tasks are committed, but the sweep is not done.
    "sweep_taken": lambda: freeze_at(TaskQueue, "add_pending", before=True, when=anything),
    "sweep_committed": lambda: freeze_at(TaskQueue, "add_pending", when=anything),
    "refunds_listed": lambda: freeze_at(TaskQueue, "add_reversals", before=True, when=anything),
    # The task has its lease, Stripe is not asked yet.
    "task_taken": lambda: freeze_at(TopupService, "reconcile", before=True),
    # Stripe has made or shown the PaymentIntent, the database does not know it.
    "intent_created": lambda: freeze_at(StripeGateway, "create_intent"),
    "stripe_answered": lambda: freeze_at(StripeGateway, "retrieve_intent"),
    # Inside the transaction that moves the money.
    "wallet_locked": wallet_locked,
    "credit_written": lambda: freeze_at(topups_module, "append_entry"),
    "refund_written": refund_written,
    # The money is committed, the task is still in the queue.
    "credit_committed": lambda: freeze_at(TopupService, "apply_intent"),
    "refund_committed": lambda: freeze_at(TopupService, "apply_reversal"),
    "before_done": lambda: freeze_at(TaskQueue, "done", before=True),
}

if __name__ == "__main__":
    place, id_list, *command = sys.argv[1:]
    ids.update(id_list.split(","))
    PLACES[place]()
    sys.exit(main(command))
