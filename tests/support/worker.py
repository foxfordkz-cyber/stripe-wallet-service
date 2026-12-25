"""The stand of the worker tests: worker processes, the Stripe mock over HTTP, a database that can go away."""

import asyncio
import os
import signal
import socket
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from sqlalchemy import text
from sqlalchemy.engine import make_url

from stripe_mock.server import app as mock_app
from tests.conftest import ROOT, Stack
from tests.support.customer import Customer, intent_id_of

TIMEOUT_S = 30.0
KILLED = -signal.SIGKILL if sys.platform != "win32" else 1


async def eventually(check: Callable[[], Awaitable[Any]], what: str, details: Callable[[], str] = str) -> Any:
    deadline = asyncio.get_running_loop().time() + TIMEOUT_S
    while not (result := await check()):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"not in {TIMEOUT_S:.0f} s: {what}\n{details()}")
        await asyncio.sleep(0.05)
    return result


class Process:
    """A process of the service. Its output is read all the time, so it never waits for the test."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.lines: list[str] = []
        self._readers = [asyncio.create_task(self._read(stream)) for stream in (process.stdout, process.stderr)]

    async def _read(self, stream: asyncio.StreamReader | None) -> None:
        assert stream is not None
        while line := await stream.readline():
            self.lines.append(line.decode(errors="replace").rstrip())

    @property
    def log(self) -> str:
        return "\n".join(self.lines[-60:])

    async def says(self, part: str, times: int = 1) -> None:
        async def said() -> bool:
            assert self.process.returncode is None or self.count(part) >= times, f"it ended without {part!r}\n{self.log}"
            return self.count(part) >= times

        await eventually(said, f"{part!r} in the output", lambda: self.log)

    def count(self, part: str) -> int:
        return sum(part in line for line in self.lines)

    async def paused(self) -> None:
        await self.says("paused")

    def resume(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(b"\n")

    async def kill(self) -> None:
        self.process.kill()
        assert await self.ended() == KILLED

    def terminate(self) -> None:
        self.process.send_signal(signal.SIGTERM)

    async def ended(self) -> int:
        async with asyncio.timeout(TIMEOUT_S):
            code = await self.process.wait()
            await asyncio.gather(*self._readers)
        return code


@dataclass
class StripeOverHttp:
    """The mock of the stack behind a real port. It counts the requests and can keep one of them waiting."""

    base: str = ""
    requests: list[str] = field(default_factory=list)
    hold: str | None = None  # "METHOD /path" of the requests that wait
    held: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            request = f"{scope['method']} {scope['path']}"
            self.requests.append(request)
            if request == self.hold:
                self.held.set()
                await self.release.wait()
        await mock_app(scope, receive, send)


class DatabaseProxy:
    """Between a worker and PostgreSQL, to take the database away from this worker only."""

    def __init__(self, url: str) -> None:
        self._target = make_url(url)
        self._port = 0
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None

    @property
    def url(self) -> str:
        return self._target.set(host="127.0.0.1", port=self._port).render_as_string(hide_password=False)

    async def up(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self._port)
        self._port = self._server.sockets[0].getsockname()[1]

    def down(self) -> None:
        """Open connections break, new ones are refused."""
        if self._server is not None:
            self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        self._writers.clear()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        to_reader, to_writer = await asyncio.open_connection(self._target.host, self._target.port or 5432)
        self._writers |= {writer, to_writer}

        async def pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
            try:
                while data := await source.read(65536):
                    target.write(data)
                    await target.drain()
            except OSError:
                pass
            finally:
                target.close()

        await asyncio.gather(pump(reader, to_writer), pump(to_reader, writer))


@dataclass
class Stand:
    stack: Stack
    stripe: StripeOverHttp
    folder: Path  # an empty working directory, so that no process reads the .env of the developer

    # --- processes ------------------------------------------------------------------------

    @asynccontextmanager
    async def _process(self, *command: str, env: dict[str, str]) -> AsyncIterator[Process]:
        settings = self.stack.settings
        started = Process(await asyncio.create_subprocess_exec(
            sys.executable, "-m", *command, cwd=self.folder,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={
                **os.environ, "PYTHONPATH": str(ROOT), "PYTHONUNBUFFERED": "1",
                "DATABASE_URL": settings.database_url, "TX_RETRY_ATTEMPTS": str(settings.tx_retry_attempts),
                "STRIPE_API_KEY": "sk_test_worker", "STRIPE_API_BASE": self.stripe.base,
                "STRIPE_WEBHOOK_SECRET": settings.stripe_webhook_secret.get_secret_value(),
                "JWT_SECRET": settings.jwt_secret.get_secret_value(),
                "SERVICE_TOKEN": settings.service_token.get_secret_value(), **env,
            },
        ))
        try:
            yield started
        finally:
            if started.process.returncode is None:
                started.process.kill()
                await started.ended()

    def worker(self, *options: str, freeze: str | None = None, ids: Iterable[object] = (), **env: str):  # type: ignore[no-untyped-def]
        """`python -m app.cli worker`, checking top-ups older than an hour every second. With `freeze` it stops at
        this place of tests/support/worker_process.py for one of `ids`."""
        command = ["worker", "--older-than", "1h", *(options or ("--every", "1s"))]
        entry = ["app.cli"] if freeze is None else [
            "tests.support.worker_process", freeze, ",".join(str(i) for i in ids) or "-"]
        defaults = {"WORKER_POLL_S": "0.1", "WORKER_LEASE_S": "30", "WORKER_RETRY_BASE_S": "0.1", "WORKER_RETRY_MAX_S": "0.4"}
        return self._process(*entry, *command, env={**defaults, **env})

    def api(self, port: int):  # type: ignore[no-untyped-def]
        """The command of the Dockerfile on another port."""
        return self._process("uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), env={})

    # --- top-ups with a problem -----------------------------------------------------------

    async def age(self, *topup_ids: str, hours: int = 2) -> None:
        async with self.stack.engine.begin() as conn:
            await conn.execute(
                text("UPDATE topups SET created_at = now() - make_interval(hours => :h) WHERE id = ANY(:ids)"),
                {"h": hours, "ids": [uuid.UUID(t) for t in topup_ids]},
            )

    async def lost_payment(self, customer: Customer, amount_cents: int, hours: int = 2) -> tuple[str, str]:
        """A paid top-up whose webhooks never came. Returns its ID and the PaymentIntent."""
        self.stack.stripe.webhook_mode = "suppress"
        created = (await customer.create_topup(amount_cents)).json()
        await customer.confirm(created)
        await self.age(created["id"], hours=hours)
        return created["id"], intent_id_of(created["client_secret"])

    # --- the queue ------------------------------------------------------------------------

    async def task(self, topup_id: str) -> dict[str, Any] | None:
        async with self.stack.engine.connect() as conn:
            row = (await conn.execute(text("SELECT * FROM worker_tasks WHERE key = :k"), {"k": topup_id})).mappings()
            found = row.one_or_none()
            return dict(found) if found else None

    async def settled(self, *topup_ids: str, by: Process) -> None:
        """The top-ups have their final status and nobody has to do anything for them."""

        async def check() -> bool:
            async with self.stack.engine.connect() as conn:
                left = await conn.scalar(text(
                    "SELECT count(*) FROM topups t WHERE t.id = ANY(:ids) AND (t.status = 'pending' "
                    "OR EXISTS (SELECT 1 FROM worker_tasks w WHERE w.topup_id = t.id))"
                ), {"ids": [uuid.UUID(t) for t in topup_ids]})
                return left == 0

        await eventually(check, f"settled {topup_ids}", lambda: by.log)


@asynccontextmanager
async def worker_stand(stack: Stack, folder: Path) -> AsyncIterator[Stand]:
    """An empty queue. Top-ups and refunds that other tests left behind become too new or too old for a sweep."""
    async with stack.engine.begin() as conn:
        await conn.execute(text("DELETE FROM worker_tasks"))
        await conn.execute(text("UPDATE topups SET created_at = now() WHERE status = 'pending'"))
    for left in (*stack.stripe.refunds.values(), *stack.stripe.disputes.values()):
        left["created"] = 0
    stripe = StripeOverHttp()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        stripe.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(stripe, log_level="warning"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        while not server.started:
            assert not serving.done(), "the mock did not start"
            await asyncio.sleep(0.01)
        mock_app.state.mock = stack.stripe  # the same payments as in the application of the test
        try:
            yield Stand(stack, stripe, folder)
        finally:
            stripe.release.set()
            server.should_exit = True
            await serving
