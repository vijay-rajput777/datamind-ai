from datetime import datetime

import strawberry
from strawberry.types import Info

from app.graphql.types.common import PageInfo
from app.models import ApiKey, User


@strawberry.type(description="An account. Never exposes credentials.")
class UserType:
    id: strawberry.ID
    email: str
    created_at: datetime

    @classmethod
    def from_model(cls, u: User) -> "UserType":
        return cls(id=strawberry.ID(str(u.id)), email=u.email, created_at=u.created_at)


@strawberry.type
class AuthPayload:
    access_token: str
    token_type: str
    expires_in: int = strawberry.field(description="Token lifetime in seconds.")
    user: UserType


@strawberry.type(description="API key metadata. The secret is only ever returned once, at creation.")
class ApiKeyType:
    id: strawberry.ID
    name: str
    prefix: str = strawberry.field(description="First characters of the key, for identification.")
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    _user_id: strawberry.Private[str]

    @strawberry.field(description="The account that owns this key (batched via DataLoader).")
    async def owner(self, info: Info) -> UserType | None:
        import uuid

        user = await info.context.loaders.users.load(uuid.UUID(self._user_id))
        return UserType.from_model(user) if user else None

    @classmethod
    def from_model(cls, k: ApiKey) -> "ApiKeyType":
        return cls(
            id=strawberry.ID(str(k.id)),
            name=k.name,
            prefix=k.prefix,
            created_at=k.created_at,
            last_used_at=k.last_used_at,
            revoked_at=k.revoked_at,
            _user_id=str(k.user_id),
        )


@strawberry.type
class ApiKeyCreated:
    api_key: ApiKeyType
    secret: str = strawberry.field(description="Shown once. Store it securely; it cannot be retrieved later.")


@strawberry.type
class ApiKeyPage:
    items: list[ApiKeyType]
    page_info: PageInfo
    total_count: int


@strawberry.input
class RegisterInput:
    email: str
    password: str


@strawberry.input
class LoginInput:
    email: str
    password: str
