"""Structured GraphQL errors. Anything not derived from DataMindError is masked."""

from graphql import GraphQLError


class DataMindError(GraphQLError):
    """Client-safe error with a stable machine-readable code."""

    code = "INTERNAL"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None, **extra) -> None:
        ext = {"code": code or self.code, "retryable": self.retryable, **extra}
        super().__init__(message, extensions=ext)


class AuthenticationError(DataMindError):
    code = "UNAUTHENTICATED"


class PermissionDeniedError(DataMindError):
    code = "FORBIDDEN"


class NotFoundError(DataMindError):
    code = "NOT_FOUND"


class ValidationFailedError(DataMindError):
    code = "VALIDATION_FAILED"


class ConflictError(DataMindError):
    code = "CONFLICT"


class RateLimitedError(DataMindError):
    code = "RATE_LIMITED"
    retryable = True
