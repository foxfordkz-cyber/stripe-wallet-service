from fastapi import APIRouter

from app.api.deps import Paging, Svc
from app.auth import Owner
from app.schemas import EntryOut, Page, WalletOut

router = APIRouter(prefix="/v1/wallet", tags=["wallet"])


@router.get("", response_model=WalletOut)
async def get_wallet(owner: Owner, svc: Svc) -> WalletOut:
    return WalletOut.model_validate(await svc.wallet.get(owner))


@router.get("/entries", response_model=Page[EntryOut])
async def list_entries(owner: Owner, svc: Svc, paging: Paging) -> Page[EntryOut]:
    rows, cursor = await svc.wallet.entries(owner, paging.cursor, paging.limit)
    return Page[EntryOut](items=[EntryOut.model_validate(r) for r in rows], next_cursor=cursor)
