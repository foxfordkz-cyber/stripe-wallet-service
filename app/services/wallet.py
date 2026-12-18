"""Read side of the wallet: balance and ledger history."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import Database
from app.models import LedgerEntry, Wallet
from app.services.locking import wallet_of_owner
from app.services.pages import page_entries


class WalletService:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def get(self, owner_id: str) -> Wallet:
        async def read(session: AsyncSession) -> Wallet:
            return await wallet_of_owner(session, owner_id)

        return await self.db.read_snapshot(read)

    async def entries(self, owner_id: str, cursor: str | None, limit: int) -> tuple[list[LedgerEntry], str | None]:
        async def read(session: AsyncSession) -> tuple[list[LedgerEntry], str | None]:
            wallet = await wallet_of_owner(session, owner_id)
            return await page_entries(session, wallet.id, cursor, limit)

        return await self.db.read_snapshot(read)
