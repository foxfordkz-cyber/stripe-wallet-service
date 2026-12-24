"""HTTP request and response bodies. Money is an integer number of cents; fractional or
non-integer amounts are rejected (strict mode), never rounded."""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models import TOPUP_MAX_CENTS, TOPUP_MIN_CENTS

Currency = Literal["usd"]


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- requests ---------------------------------------------------------------------------


class TopupCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_cents: Annotated[int, Field(strict=True, ge=TOPUP_MIN_CENTS, le=TOPUP_MAX_CENTS)]


class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: Annotated[str, Field(min_length=1, max_length=64)]


# --- responses --------------------------------------------------------------------------


class WalletOut(_Out):
    balance_cents: int
    # Above zero only if Stripe took back money that was already spent; the balance is zero then.
    debt_cents: int
    currency: Currency = "usd"
    last_seq: int


class EntryOut(_Out):
    seq: int
    kind: Literal["topup", "debit", "refund", "reversal", "reversal_return"]
    delta_cents: int
    order_id: uuid.UUID | None
    topup_id: uuid.UUID | None
    reversal_id: str | None  # the refund or dispute at Stripe
    created_at: datetime


class TopupOut(_Out):
    id: uuid.UUID
    amount_cents: int
    currency: Currency = "usd"
    status: Literal["pending", "succeeded", "failed"]
    failure_code: str | None
    reversed_cents: int  # taken back by refunds and disputes at Stripe
    created_at: datetime
    updated_at: datetime


class TopupWithSecret(TopupOut):
    # Present only while the PaymentIntent can still be confirmed. Never logged or stored.
    client_secret: str | None = None


class OrderOut(_Out):
    id: uuid.UUID
    sku: str
    amount_cents: int
    currency: Currency = "usd"
    status: Literal["created", "paid", "cancelled", "fulfilled"]
    version: int
    created_at: datetime
    updated_at: datetime


class OrderDetail(BaseModel):
    """Order, its ledger entries and the wallet, read from one snapshot."""

    order: OrderOut
    entries: list[EntryOut]
    wallet: WalletOut


class CommandResult(BaseModel):
    """Result of pay / cancel / fulfill. `result_code` and `effect_seq` are replayed for a
    repeated key; `order` and `wallet` are always read fresh."""

    result_code: str
    effect_seq: int | None
    order: OrderOut
    wallet: WalletOut


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None


class ErrorBody(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorBody
