"""The pre-market keep: the newest pre-market check per session.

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
# Read by `python -m quantdesk_api downgrade`: True only when the down step loses no rows (no down step: it would drop the pre-market keep).
down_keeps_data = False


def upgrade() -> None:
    op.create_table(
        "premarket_checks",
        sa.Column("session", sa.String(10), primary_key=True),
        sa.Column("as_of", sa.DateTime(timezone=True), nullable=False),
        sa.Column("check", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
    )
