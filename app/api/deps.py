"""Shared FastAPI dependencies."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Query, Request

from app.config import Settings
from app.payments.gateway import PaymentGateway
from app.services.orders import OrderService
from app.services.topups import TopupService
from app.services.wallet import WalletService


@dataclass(frozen=True)
class Services:
    settings: Settings
    gateway: PaymentGateway
    wallet: WalletService
    orders: OrderService
    topups: TopupService


def get_services(request: Request) -> Services:
    return request.app.state.services


Svc = Annotated[Services, Depends(get_services)]

IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=255)]


@dataclass(frozen=True)
class PageParams:
    cursor: str | None
    limit: int


def page_params(
    request: Request,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> PageParams:
    settings: Settings = request.app.state.settings
    return PageParams(cursor, min(limit or settings.page_size_default, settings.page_size_max))


Paging = Annotated[PageParams, Depends(page_params)]
