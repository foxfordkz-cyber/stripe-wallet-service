"""ASGI application. `app` is resolved lazily: settings, database and gateway are created in
the lifespan, so tests can build their own app with `create_app(settings, gateway)`."""

import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.api import internal, orders, topups, wallet, webhooks
from app.api.deps import Services
from app.config import Settings, get_settings
from app.db import Database, DatabaseBusy
from app.errors import AppError
from app.payments.gateway import PaymentGateway
from app.payments.stripe_gateway import StripeGateway
from app.services.orders import OrderService
from app.services.topups import TopupService
from app.services.wallet import WalletService

log = logging.getLogger("wallet")


def _error(status: int, code: str, message: str, **extra: object) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, **extra}})


def _busy() -> JSONResponse:
    response = _error(503, "database_busy", "try again with the same Idempotency-Key")
    response.headers["Retry-After"] = "1"
    return response


def create_app(settings: Settings | None = None, gateway: PaymentGateway | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
        cfg = settings or get_settings()
        db = Database(cfg)
        gw = gateway or StripeGateway(cfg)
        app.state.settings = cfg
        app.state.db = db
        app.state.services = Services(
            settings=cfg,
            gateway=gw,
            wallet=WalletService(db),
            orders=OrderService(db),
            topups=TopupService(db, gw, cfg),
        )
        try:
            yield
        finally:
            if gateway is None:
                await gw.aclose()
            await db.dispose()

    app = FastAPI(title="Stripe wallet service", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def request_id(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response

    @app.exception_handler(AppError)
    async def app_error(_: Request, exc: AppError) -> JSONResponse:
        return _error(exc.status_code, exc.code, exc.message)

    @app.exception_handler(DatabaseBusy)
    async def db_busy(_: Request, exc: DatabaseBusy) -> JSONResponse:
        log.warning("database busy: %s", exc.sqlstate)
        return _busy()

    # Not a DBAPIError: the pool gives up before a statement is sent. Handled here and not in db.py,
    # because reads without a transaction runner take a connection too.
    @app.exception_handler(PoolTimeout)
    async def no_free_connection(_: Request, exc: PoolTimeout) -> JSONResponse:
        log.warning("database busy: no free connection: %s", exc)
        return _busy()

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        missing_key = any(
            err.get("loc", ())[:2] == ("header", "Idempotency-Key") for err in exc.errors()
        )
        if missing_key:
            return _error(422, "idempotency_key_required", "Idempotency-Key header is required")
        details = [{"loc": list(e.get("loc", ())), "msg": e.get("msg")} for e in exc.errors()]
        return _error(422, "validation_error", "request validation failed", details=details)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    for module in (wallet, topups, orders, internal, webhooks):
        app.include_router(module.router)
    return app


app = create_app()
