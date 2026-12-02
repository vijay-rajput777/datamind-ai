import strawberry
from strawberry.types import Info

from app.graphql.permissions import IsAuthenticated
from app.graphql.types.auth import (
    ApiKeyCreated,
    ApiKeyType,
    AuthPayload,
    LoginInput,
    RegisterInput,
    UserType,
)
from app.graphql.types.common import parse_uuid


def _payload(user, token) -> AuthPayload:
    return AuthPayload(
        access_token=token.token, token_type="Bearer", expires_in=token.expires_in, user=UserType.from_model(user)
    )


@strawberry.type
class AuthMutation:
    @strawberry.mutation(description="Create an account and return an access token.")
    async def register(self, info: Info, input: RegisterInput) -> AuthPayload:
        ctx = info.context
        user, token = await ctx.auth.register(input.email, input.password, ctx.ip)
        return _payload(user, token)

    @strawberry.mutation(description="Exchange email and password for an access token.")
    async def login(self, info: Info, input: LoginInput) -> AuthPayload:
        ctx = info.context
        user, token = await ctx.auth.login(input.email, input.password, ctx.ip)
        return _payload(user, token)

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Create an API key for programmatic access.")
    async def create_api_key(self, info: Info, name: str) -> ApiKeyCreated:
        ctx = info.context
        principal = await ctx.require_principal()
        key, secret = await ctx.auth.create_api_key(principal, name, ctx.ip)
        return ApiKeyCreated(api_key=ApiKeyType.from_model(key), secret=secret)

    @strawberry.mutation(permission_classes=[IsAuthenticated], description="Revoke an API key you own.")
    async def revoke_api_key(self, info: Info, id: strawberry.ID) -> bool:
        ctx = info.context
        principal = await ctx.require_principal()
        return await ctx.auth.revoke_api_key(principal, parse_uuid(id), ctx.ip)
