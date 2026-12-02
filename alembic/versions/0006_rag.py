"""analyses: document scope and citations; connection optional

Revision ID: 0006
Revises: 0005
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_json = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("analyses") as b:
        b.alter_column("connection_id", existing_type=sa.Uuid(), nullable=True)
        b.add_column(sa.Column("document_ids", _json, nullable=True))
        b.add_column(sa.Column("citations", _json, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("analyses") as b:
        b.drop_column("citations")
        b.drop_column("document_ids")
