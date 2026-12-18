"""Service-only routes, authenticated with SERVICE_TOKEN."""

import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import Svc
from app.api.orders import command_response
from app.auth import Service
from app.schemas import CommandResult, TopupOut

router = APIRouter(prefix="/internal", tags=["internal"], dependencies=[Service])


@router.post("/orders/{order_id}/fulfill", response_model=CommandResult, responses={409: {"model": CommandResult}})
async def fulfill_order(order_id: uuid.UUID, svc: Svc) -> JSONResponse:
    return command_response(await svc.orders.fulfill(order_id))


@router.post("/topups/{topup_id}/reconcile", response_model=TopupOut)
async def reconcile_topup(topup_id: uuid.UUID, svc: Svc) -> TopupOut:
    return TopupOut.model_validate(await svc.topups.reconcile(topup_id))
