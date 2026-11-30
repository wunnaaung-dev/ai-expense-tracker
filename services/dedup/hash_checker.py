import asyncio
import hashlib
from decimal import Decimal

from sqlalchemy import delete, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from models.storage import ExpensesDedup


class DuplicateChecker:
    def __init__(self, db: AsyncSession, user_id: int):
        self.db = db
        self.user_id = user_id

    @staticmethod
    def compute_hash_sync(file_bytes: bytes) -> str:
        return hashlib.sha256(file_bytes).hexdigest()

    async def compute_hash(self, file_bytes: bytes) -> str:
        return await asyncio.to_thread(self.compute_hash_sync, file_bytes)

    @staticmethod
    def compute_row_hash(entry, occurrence: int) -> str:
        """The hash of one imported spreadsheet row.

        Namespaced with `row:v1` so it can't collide with slip image hashes in
        the same table, and keyed on `occurrence` so legitimately identical rows
        in one file (two coffees, same day, same price) keep distinct hashes
        while re-importing the same file reproduces them and is detected.
        """
        key = "|".join(
            [
                "row:v1",
                entry.type,
                entry.date.isoformat(),
                f"{Decimal(str(entry.amount)).normalize()}",
                entry.currency,
                " ".join(entry.description.lower().split()),
                str(occurrence),
            ]
        )
        return hashlib.sha256(key.encode()).hexdigest()

    async def exists(self, file_hash: str) -> bool:
        result = await self.db.execute(
            select(ExpensesDedup.id).where(
                ExpensesDedup.user_id == self.user_id,
                ExpensesDedup.hash == file_hash,
                # A pending claim may not have landed: save checks storage for it.
                ExpensesDedup.pending.is_(False),
            )
        )
        return result.scalar_one_or_none() is not None

    async def exists_many(self, file_hashes: list[str]) -> set[str]:
        """The subset of these hashes this user already has, in one query.

        The preview checks a whole sheet at once instead of one round trip per
        row; an empty list is a valid answer (nothing to look up).
        """
        if not file_hashes:
            return set()
        result = await self.db.execute(
            select(ExpensesDedup.hash).where(
                ExpensesDedup.user_id == self.user_id,
                ExpensesDedup.hash.in_(file_hashes),
                ExpensesDedup.pending.is_(False),
            )
        )
        return set(result.scalars().all())

    async def claim(self, file_hash: str) -> bool:
        """Reserve one slip before saving it. False if it was already saved (or is being saved)."""
        return file_hash in await self.claim_many([file_hash])

    async def claim_many(self, file_hashes: list[str]) -> set[str]:
        """Reserve these hashes in one statement; returns the ones this call claimed.

        `ON CONFLICT DO NOTHING` skips a hash that is already taken instead of
        failing, so there is never a rollback (which would expire every loaded
        object, the signed-in user included). The (user_id, hash) unique
        constraint keeps it safe when two tabs save at once: Postgres makes the
        second insert wait for the first and then skip it.
        """
        if not file_hashes:
            return set()
        dialect = postgresql if self.db.bind.dialect.name == "postgresql" else sqlite
        statement = (
            dialect.insert(ExpensesDedup)
            .values([{"user_id": self.user_id, "hash": file_hash} for file_hash in file_hashes])
            .on_conflict_do_nothing(index_elements=["user_id", "hash"])
            .returning(ExpensesDedup.hash)
        )
        claimed = set((await self.db.execute(statement)).scalars().all())
        await self.db.commit()
        return claimed

    async def release(self, file_hash: str) -> None:
        """Undo claim() when the save failed, so the slip can be saved again."""
        await self.release_many([file_hash])

    async def release_many(self, file_hashes: list[str]) -> None:
        """Undo claim_many() for these hashes in one statement."""
        if not file_hashes:
            return
        await self.db.execute(
            delete(ExpensesDedup).where(
                ExpensesDedup.user_id == self.user_id,
                ExpensesDedup.hash.in_(file_hashes),
            )
        )
        await self.db.commit()

    async def mark_pending(self, record_ids: dict[str, str]) -> None:
        """Keep these claims after a write that may have landed, with the id each record was sent with.

        The next claim of one of these hashes looks the id up in storage
        (see services/dedup/pending.py) instead of trusting or dropping the claim.
        """
        if not record_ids:
            return
        for file_hash, record_id in record_ids.items():
            await self.db.execute(
                update(ExpensesDedup)
                .where(ExpensesDedup.user_id == self.user_id, ExpensesDedup.hash == file_hash)
                .values(pending=True, record_id=record_id)
            )
        await self.db.commit()

    async def pending_for(self, file_hashes: list[str]) -> dict[str, str]:
        """Which of these (already taken) hashes are pending claims, with their record ids."""
        if not file_hashes:
            return {}
        result = await self.db.execute(
            select(ExpensesDedup.hash, ExpensesDedup.record_id).where(
                ExpensesDedup.user_id == self.user_id,
                ExpensesDedup.hash.in_(file_hashes),
                ExpensesDedup.pending.is_(True),
            )
        )
        return {file_hash: record_id for file_hash, record_id in result.all()}

    async def confirm(self, file_hashes: list[str]) -> None:
        """The pending records were found in storage: these claims are ordinary duplicates now."""
        if not file_hashes:
            return
        await self.db.execute(
            update(ExpensesDedup)
            .where(ExpensesDedup.user_id == self.user_id, ExpensesDedup.hash.in_(file_hashes))
            .values(pending=False, record_id=None)
        )
        await self.db.commit()

    async def take_over(self, file_hash: str, record_id: str) -> bool:
        """Claim a pending hash whose record never landed. False if another request got it first.

        Compare-and-set on (pending, record_id): of two requests resolving the
        same pending claim, only one sees its update match.
        """
        result = await self.db.execute(
            update(ExpensesDedup)
            .where(
                ExpensesDedup.user_id == self.user_id,
                ExpensesDedup.hash == file_hash,
                ExpensesDedup.pending.is_(True),
                ExpensesDedup.record_id == record_id,
            )
            .values(pending=False, record_id=None)
            .returning(ExpensesDedup.hash)
        )
        taken = result.scalar_one_or_none() is not None
        await self.db.commit()
        return taken
