"""db_connections, schema_snapshots

Revision ID: 0002
Revises: 0001
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "db_connections",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("owner_id", sa.Uuid, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("type", sa.String(16), nullable=False),
        sa.Column("host", sa.String(253), nullable=False),
        sa.Column("port", sa.Integer, nullable=False),
        sa.Column("database", sa.String(128), nullable=False),
        sa.Column("username", sa.String(128), nullable=False),
        sa.Column("ssl_mode", sa.String(16), nullable=False),
        sa.Column("auth_source", sa.String(128)),
        sa.Column("encrypted_secret", sa.LargeBinary),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("read_only_verified", sa.Boolean, nullable=False),
        sa.Column("last_tested_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(255)),
        sa.Column("schema_discovered_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("owner_id", "name", name="uq_db_connections_owner_name"),
    )
    op.create_index("ix_db_connections_owner_id", "db_connections", ["owner_id"])

    op.create_table(
        "schema_snapshots",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("connection_id", sa.Uuid, sa.ForeignKey("db_connections.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("metadata_json", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("ai_description", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_schema_snapshots_connection_id", "schema_snapshots", ["connection_id"], unique=True)


def downgrade() -> None:
    op.drop_table("schema_snapshots")
    op.drop_table("db_connections")
