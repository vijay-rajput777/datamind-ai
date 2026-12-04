"""analyses: guardrail findings

Revision ID: 0007
Revises: 0006
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

_json = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("analyses") as b:
        b.add_column(sa.Column("guardrails", _json, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("analyses") as b:
        b.drop_column("guardrails")
