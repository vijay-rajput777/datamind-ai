import typing

from strawberry.permission import BasePermission
from strawberry.types import Info

from app.core.errors import AuthenticationError


class IsAuthenticated(BasePermission):
    message = "Authentication required"

    async def has_permission(self, source: typing.Any, info: Info, **kwargs) -> bool:
        # Raises AuthenticationError itself for invalid credentials.
        return await info.context.principal() is not None

    def on_unauthorized(self) -> None:
        raise AuthenticationError(self.message)
