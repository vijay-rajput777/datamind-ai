"""AI schema descriptions

Revision ID: 0004
Revises: 0003
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_json = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("schema_snapshots") as b:
        b.add_column(sa.Column("table_descriptions", _json, nullable=True))
        b.add_column(sa.Column("description_status", sa.String(16), nullable=False, server_default="NONE"))
        b.add_column(sa.Column("description_model", sa.String(100), nullable=True))
        b.add_column(sa.Column("described_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("schema_snapshots") as b:
        b.drop_column("described_at")
        b.drop_column("description_model")
        b.drop_column("description_status")
        b.drop_column("table_descriptions")
