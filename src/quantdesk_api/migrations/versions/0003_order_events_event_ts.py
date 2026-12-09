"""An index on order_events (event, ts): the trades read finds fills since a time without scanning the table.

Revision ID: 0003
Revises: 0002
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None
# Read by `python -m quantdesk_api downgrade`: True only when the down step loses no rows (the down step drops an index only).
down_keeps_data = True

INDEX = "ix_order_events_event_ts"


def upgrade() -> None:
    op.create_index(INDEX, "order_events", ["event", "ts"])


def downgrade() -> None:
    op.drop_index(INDEX, table_name="order_events")
