import uuid

from fastapi import APIRouter, Response

from app.api.deps import IdempotencyKey, Paging, Svc
from app.auth import Owner
from app.schemas import Page, TopupCreate, TopupOut, TopupWithSecret

router = APIRouter(prefix="/v1/topups", tags=["topups"])


@router.post("", response_model=TopupWithSecret, status_code=201)
async def create_topup(body: TopupCreate, key: IdempotencyKey, owner: Owner, svc: Svc, response: Response) -> TopupWithSecret:
    created, topup, secret = await svc.topups.create(owner, body.amount_cents, key)
    response.status_code = 201 if created else 200
    # The client secret must not be cached by any intermediary.
    response.headers["Cache-Control"] = "no-store"
    return TopupWithSecret.model_validate(topup).model_copy(update={"client_secret": secret})


@router.get("", response_model=Page[TopupOut])
async def list_topups(owner: Owner, svc: Svc, paging: Paging) -> Page[TopupOut]:
    rows, cursor = await svc.topups.list_page(owner, paging.cursor, paging.limit)
    return Page[TopupOut](items=[TopupOut.model_validate(r) for r in rows], next_cursor=cursor)


@router.get("/{topup_id}", response_model=TopupOut)
async def get_topup(topup_id: uuid.UUID, owner: Owner, svc: Svc) -> TopupOut:
    return TopupOut.model_validate(await svc.topups.get(owner, topup_id))


@router.post("/{topup_id}/cancel", response_model=TopupOut)
async def cancel_topup(topup_id: uuid.UUID, owner: Owner, svc: Svc) -> TopupOut:
    return TopupOut.model_validate(await svc.topups.cancel(owner, topup_id))
