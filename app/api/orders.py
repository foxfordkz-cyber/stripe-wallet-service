import uuid

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from app.api.deps import IdempotencyKey, Paging, Svc
from app.auth import Owner
from app.schemas import CommandResult, EntryOut, OrderCreate, OrderDetail, OrderOut, Page, WalletOut
from app.services.orders import CommandOutcome

router = APIRouter(prefix="/v1/orders", tags=["orders"])


def command_response(outcome: CommandOutcome) -> JSONResponse:
    body = CommandResult(
        result_code=outcome.result_code,
        effect_seq=outcome.effect_seq,
        order=OrderOut.model_validate(outcome.order),
        wallet=WalletOut.model_validate(outcome.wallet),
    )
    return JSONResponse(status_code=outcome.http_status, content=body.model_dump(mode="json"))


@router.post("", response_model=OrderOut, status_code=201)
async def create_order(body: OrderCreate, key: IdempotencyKey, owner: Owner, svc: Svc, response: Response) -> OrderOut:
    created, order = await svc.orders.create(owner, body.sku, key)
    response.status_code = 201 if created else 200
    return OrderOut.model_validate(order)


@router.get("", response_model=Page[OrderOut])
async def list_orders(owner: Owner, svc: Svc, paging: Paging) -> Page[OrderOut]:
    rows, cursor = await svc.orders.list_page(owner, paging.cursor, paging.limit)
    return Page[OrderOut](items=[OrderOut.model_validate(r) for r in rows], next_cursor=cursor)


@router.get("/{order_id}", response_model=OrderDetail)
async def get_order(order_id: uuid.UUID, owner: Owner, svc: Svc) -> OrderDetail:
    snap = await svc.orders.get(owner, order_id)
    return OrderDetail(
        order=OrderOut.model_validate(snap.order),
        entries=[EntryOut.model_validate(e) for e in snap.entries],
        wallet=WalletOut.model_validate(snap.wallet),
    )


@router.post("/{order_id}/pay", response_model=CommandResult, responses={409: {"model": CommandResult}})
async def pay_order(order_id: uuid.UUID, key: IdempotencyKey, owner: Owner, svc: Svc) -> JSONResponse:
    return command_response(await svc.orders.pay(owner, order_id, key))


@router.post("/{order_id}/cancel", response_model=CommandResult, responses={409: {"model": CommandResult}})
async def cancel_order(order_id: uuid.UUID, key: IdempotencyKey, owner: Owner, svc: Svc) -> JSONResponse:
    return command_response(await svc.orders.cancel(owner, order_id, key))
