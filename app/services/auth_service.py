"""Registration, login, API-key lifecycle and request authentication."""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.db import Database
from app.core.errors import (
    AuthenticationError,
    ConflictError,
    NotFoundError,
    RateLimitedError,
    ValidationFailedError,
)
from app.core.redis import FixedWindowLimiter
from app.core.security import (
    AccessToken,
    create_access_token,
    decode_access_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    looks_like_api_key,
    verify_password,
)
from app.models import ApiKey, AuditLog, User
from app.repositories.users import ApiKeyRepository, AuditRepository, UserRepository

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    email: str
    method: Literal["jwt", "api_key"]


class AuthService:
    def __init__(self, db: Database, redis: Redis, settings: Settings) -> None:
        self.db = db
        self.redis = redis
        self.settings = settings
        self.limiter = FixedWindowLimiter(redis)

    # --- validation ---------------------------------------------------------

    @staticmethod
    def normalize_email(email: str) -> str:
        email = email.strip().lower()
        if len(email) > 254 or not _EMAIL_RE.match(email):
            raise ValidationFailedError("Invalid email address", field="email")
        return email

    def _check_password(self, password: str) -> None:
        if not (self.settings.password_min_length <= len(password) <= 128):
            raise ValidationFailedError(
                f"Password must be {self.settings.password_min_length}-128 characters", field="password"
            )

    # --- accounts -----------------------------------------------------------

    async def register(self, email: str, password: str, ip: str | None = None) -> tuple[User, AccessToken]:
        email = self.normalize_email(email)
        self._check_password(password)
        user = User(email=email, password_hash=hash_password(password))
        async with self.db.session() as s:
            if await UserRepository(s).get_by_email(email):
                raise ConflictError("An account with this email already exists", code="EMAIL_TAKEN")
            UserRepository(s).add(user)
            AuditRepository(s).add(AuditLog(user_id=user.id, action="user.register", ip=ip))
            try:
                await s.commit()
            except IntegrityError:  # lost a race with a concurrent registration
                raise ConflictError("An account with this email already exists", code="EMAIL_TAKEN") from None
        return user, create_access_token(user.id, self.settings)

    async def login(self, email: str, password: str, ip: str | None = None) -> tuple[User, AccessToken]:
        email = self.normalize_email(email)
        attempts = await self.limiter.hit(f"login:{email}", self.settings.login_attempts_per_15_min, 900)
        if not attempts.allowed:
            raise RateLimitedError("Too many login attempts, try again later", retry_after=attempts.retry_after)

        async with self.db.session() as s:
            user = await UserRepository(s).get_by_email(email)
            ok = verify_password(password, user.password_hash if user else None)
            if not (user and ok and user.is_active):
                AuditRepository(s).add(AuditLog(user_id=user.id if user else None, action="user.login_failed", ip=ip))
                await s.commit()
                raise AuthenticationError("Invalid email or password")
            AuditRepository(s).add(AuditLog(user_id=user.id, action="user.login", ip=ip))
            await s.commit()
        return user, create_access_token(user.id, self.settings)

    # --- API keys -----------------------------------------------------------

    async def create_api_key(self, principal: Principal, name: str, ip: str | None = None) -> tuple[ApiKey, str]:
        name = name.strip()
        if not 1 <= len(name) <= 100:
            raise ValidationFailedError("Name must be 1-100 characters", field="name")
        generated = generate_api_key()
        key = ApiKey(user_id=principal.user_id, name=name, prefix=generated.prefix, key_hash=generated.key_hash)
        async with self.db.session() as s:
            repo = ApiKeyRepository(s)
            if await repo.count_active(principal.user_id) >= self.settings.max_api_keys_per_user:
                raise ConflictError("API key limit reached", code="API_KEY_LIMIT")
            repo.add(key)
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="api_key.create", resource=str(key.id), ip=ip))
            await s.commit()
        return key, generated.secret

    async def revoke_api_key(self, principal: Principal, key_id: uuid.UUID, ip: str | None = None) -> bool:
        async with self.db.session() as s:
            # Ownership is enforced in the query: another user's key looks like a missing key.
            key = await ApiKeyRepository(s).get_owned(principal.user_id, key_id)
            if key is None:
                raise NotFoundError("API key not found")
            if key.revoked_at is None:
                key.revoked_at = datetime.now(UTC)
                AuditRepository(s).add(
                    AuditLog(user_id=principal.user_id, action="api_key.revoke", resource=str(key.id), ip=ip)
                )
                await s.commit()
        return True

    async def list_api_keys(self, principal: Principal, offset: int, limit: int) -> tuple[list[ApiKey], int]:
        async with self.db.session() as s:
            repo = ApiKeyRepository(s)
            return await repo.list_for_user(principal.user_id, offset, limit), await repo.count(principal.user_id)

    # --- request authentication ---------------------------------------------

    async def authenticate_bearer(self, token: str) -> Principal:
        user_id = decode_access_token(token, self.settings)
        if user_id is None:
            raise AuthenticationError("Invalid or expired token")
        async with self.db.session() as s:
            user = await UserRepository(s).get(user_id)
        if user is None or not user.is_active:
            raise AuthenticationError("Invalid or expired token")
        return Principal(user.id, user.email, "jwt")

    async def authenticate_api_key(self, secret: str) -> Principal:
        if not looks_like_api_key(secret):
            raise AuthenticationError("Invalid API key")
        async with self.db.session() as s:
            key = await ApiKeyRepository(s).get_active_by_hash(hash_api_key(secret))
            user = await UserRepository(s).get(key.user_id) if key else None
            if key is None or user is None or not user.is_active:
                raise AuthenticationError("Invalid API key")
            await ApiKeyRepository(s).touch(key.id, datetime.now(UTC))
            await s.commit()
        return Principal(user.id, user.email, "api_key")
