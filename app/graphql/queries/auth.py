import strawberry
from strawberry.types import Info

from app.core.errors import NotFoundError
from app.graphql.permissions import IsAuthenticated
from app.graphql.types.auth import ApiKeyPage, ApiKeyType, UserType
from app.graphql.types.common import clamp_page_size, decode_cursor, page_info


@strawberry.type
class AuthQuery:
    @strawberry.field(permission_classes=[IsAuthenticated], description="The authenticated account.")
    async def me(self, info: Info) -> UserType:
        principal = await info.context.require_principal()
        user = await info.context.loaders.users.load(principal.user_id)
        if user is None:
            raise NotFoundError("User not found")
        return UserType.from_model(user)

    @strawberry.field(permission_classes=[IsAuthenticated], description="Your API keys, newest first.")
    async def api_keys(self, info: Info, first: int = 20, after: str | None = None) -> ApiKeyPage:
        ctx = info.context
        principal = await ctx.require_principal()
        limit = clamp_page_size(first, ctx.settings.graphql_max_page_size)
        offset = decode_cursor(after)
        keys, total = await ctx.auth.list_api_keys(principal, offset, limit)
        return ApiKeyPage(
            items=[ApiKeyType.from_model(k) for k in keys],
            page_info=page_info(offset, len(keys), total),
            total_count=total,
        )
