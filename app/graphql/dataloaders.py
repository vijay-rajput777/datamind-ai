"""DataLoaders batch per-request lookups to avoid N+1 queries."""

import uuid

from strawberry.dataloader import DataLoader

from app.core.db import Database
from app.models import SchemaSnapshot, User
from app.repositories.connections import ConnectionRepository
from app.repositories.users import UserRepository


class Loaders:
    def __init__(self, db: Database) -> None:
        self._db = db
        self.users: DataLoader[uuid.UUID, User | None] = DataLoader(load_fn=self._load_users)
        self.snapshots: DataLoader[uuid.UUID, SchemaSnapshot | None] = DataLoader(load_fn=self._load_snapshots)

    async def _load_users(self, ids: list[uuid.UUID]) -> list[User | None]:
        async with self._db.session() as s:
            found = {u.id: u for u in await UserRepository(s).get_many(ids)}
        return [found.get(i) for i in ids]

    async def _load_snapshots(self, conn_ids: list[uuid.UUID]) -> list[SchemaSnapshot | None]:
        async with self._db.session() as s:
            found = {x.connection_id: x for x in await ConnectionRepository(s).get_snapshots(conn_ids)}
        return [found.get(i) for i in conn_ids]
