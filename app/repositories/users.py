import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, AuditLog, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self.s.get(User, user_id)

    async def get_many(self, ids: Sequence[uuid.UUID]) -> list[User]:
        rows = await self.s.scalars(select(User).where(User.id.in_(ids)))
        return list(rows)

    async def get_by_email(self, email: str) -> User | None:
        return await self.s.scalar(select(User).where(User.email == email))

    def add(self, user: User) -> None:
        self.s.add(user)


class ApiKeyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    def add(self, key: ApiKey) -> None:
        self.s.add(key)

    async def get_active_by_hash(self, key_hash: str) -> ApiKey | None:
        return await self.s.scalar(select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None)))

    async def get_owned(self, user_id: uuid.UUID, key_id: uuid.UUID) -> ApiKey | None:
        return await self.s.scalar(select(ApiKey).where(ApiKey.id == key_id, ApiKey.user_id == user_id))

    async def count_active(self, user_id: uuid.UUID) -> int:
        return await self.s.scalar(
            select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None))
        ) or 0

    async def count(self, user_id: uuid.UUID) -> int:
        return await self.s.scalar(select(func.count()).select_from(ApiKey).where(ApiKey.user_id == user_id)) or 0

    async def list_for_user(self, user_id: uuid.UUID, offset: int, limit: int) -> list[ApiKey]:
        rows = await self.s.scalars(
            select(ApiKey)
            .where(ApiKey.user_id == user_id)
            .order_by(ApiKey.created_at.desc(), ApiKey.id)
            .offset(offset)
            .limit(limit)
        )
        return list(rows)

    async def touch(self, key_id: uuid.UUID, when: datetime) -> None:
        await self.s.execute(update(ApiKey).where(ApiKey.id == key_id).values(last_used_at=when))


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    def add(self, entry: AuditLog) -> None:
        self.s.add(entry)
