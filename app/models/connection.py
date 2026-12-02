import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin

JsonType = JSON().with_variant(JSONB(), "postgresql")


class DbConnection(IdMixin, CreatedAtMixin, Base):
    """An external database a user connected. Credentials only ever live in `encrypted_secret`."""

    __tablename__ = "db_connections"
    __table_args__ = (UniqueConstraint("owner_id", "name", name="uq_db_connections_owner_name"),)

    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    host: Mapped[str] = mapped_column(String(253), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    database: Mapped[str] = mapped_column(String(128), nullable=False)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    ssl_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    auth_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    encrypted_secret: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # NULL once revoked
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ACTIVE | FAILED | REVOKED
    read_only_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    schema_discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SchemaSnapshot(IdMixin, CreatedAtMixin, Base):
    """Metadata only (tables, columns, relationships). Never row data."""

    __tablename__ = "schema_snapshots"

    connection_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("db_connections.id", ondelete="CASCADE"), unique=True, index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    metadata_json: Mapped[dict] = mapped_column(JsonType, nullable=False)
    ai_description: Mapped[str | None] = mapped_column(Text, nullable=True)  # Groq-written overview
    table_descriptions: Mapped[dict | None] = mapped_column(JsonType, nullable=True)  # {table: description}
    description_status: Mapped[str] = mapped_column(String(16), default="NONE", nullable=False)  # NONE|PENDING|READY|FAILED|DISABLED
    description_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    described_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
