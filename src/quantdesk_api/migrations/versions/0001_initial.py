"""The first schema: read models, the audit chain, leases, the replay guard and the step-up counter.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "order_events",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("engine", sa.String(24), nullable=False),
        sa.Column("intent_id", sa.String(60), nullable=False),
        sa.Column("seq", BIGINT, nullable=False),
        sa.Column("account_ref", sa.String(32), nullable=False),
        sa.Column("event", sa.String(32), nullable=False),
        sa.Column("client_order_id", sa.String(80)),
        sa.Column("broker_order_id", sa.String(64)),
        sa.Column("broker_status", sa.String(32)),
        sa.Column("qty_filled", sa.Float()),
        sa.Column("avg_price", sa.Float()),
        sa.Column("reason_code", sa.String(32)),
        sa.Column("ts", TS, nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("key_id", sa.String(40), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("doc", JSON, nullable=False),
        sa.UniqueConstraint("engine", "intent_id", "seq", name="uq_order_events_engine_intent_seq"),
    )
    op.create_index("ix_order_events_engine_id", "order_events", ["engine", "id"])
    op.create_index("ix_order_events_intent", "order_events", ["intent_id"])

    op.create_table(
        "snapshots",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("account_ref", sa.String(32), nullable=False),
        sa.Column("as_of", TS, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("key_id", sa.String(40), nullable=False),
        sa.Column("doc", JSON, nullable=False),
    )
    op.create_index("ix_snapshots_account_id", "snapshots", ["account_ref", "id"])

    op.create_table(
        "snapshot_engines",
        sa.Column("account_ref", sa.String(32), primary_key=True),
        sa.Column("engine", sa.String(24), primary_key=True),
        sa.Column("snapshot_id", BIGINT, sa.ForeignKey("snapshots.id"), nullable=False),
        sa.Column("as_of", TS, nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("state", JSON, nullable=False),
    )

    op.create_table(
        "routine_documents",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("doc", sa.String(16), nullable=False),
        sa.Column("run_id", sa.String(200), nullable=False),
        sa.Column("as_of", TS, nullable=False),
        sa.Column("session", sa.String(10), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("key_id", sa.String(40), nullable=False),
        sa.Column("body", JSON, nullable=False),
        sa.UniqueConstraint("doc", "run_id", name="uq_routine_documents_doc_run"),
    )
    op.create_index("ix_routine_documents_doc_session", "routine_documents", ["doc", "session", "id"])

    op.create_table(
        "research_reports",
        sa.Column("id", BIGINT, primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("run_id", sa.String(200), nullable=False),
        sa.Column("as_of", TS, nullable=False),
        sa.Column("engine", sa.String(24)),
        sa.Column("session", sa.String(10), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("key_id", sa.String(40), nullable=False),
        sa.Column("body", JSON, nullable=False),
        sa.UniqueConstraint("kind", "run_id", name="uq_research_reports_kind_run"),
    )
    op.create_index("ix_research_reports_kind_id", "research_reports", ["kind", "id"])

    op.create_table(
        "health_beats",
        sa.Column("service", sa.String(40), primary_key=True),
        sa.Column("status", sa.String(8), nullable=False),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("contracts_sha256", sa.String(64)),
        sa.Column("ts", TS, nullable=False),
        sa.Column("received_at", TS, nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("doc", JSON, nullable=False),
    )

    op.create_table(
        "audit",
        sa.Column("seq", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("ts", sa.String(40), nullable=False),
        sa.Column("actor", sa.String(40), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("account_ref", sa.String(32)),
        sa.Column("scope", sa.String(8)),
        sa.Column("engine", sa.String(24)),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("hash", sa.String(64), nullable=False, unique=True),
    )
    op.create_index("ix_audit_action_seq", "audit", ["action", "seq"])

    op.create_table(
        "audit_anchors",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("anchored_at", TS, nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
        sa.Column("chain_ok", sa.Boolean(), nullable=False),
    )

    op.create_table(
        "leases",
        sa.Column("account_ref", sa.String(32), primary_key=True),
        sa.Column("holder", sa.String(64), nullable=False),
        sa.Column("token", BIGINT, nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )

    op.create_table(
        "replay_seen",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("seen_at", TS, nullable=False),
    )
    op.create_index("ix_replay_seen_seen_at", "replay_seen", ["seen_at"])

    step_up = op.create_table(
        "step_up_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("last_counter", BIGINT, nullable=False),
        sa.Column("used_at", TS),
    )
    op.bulk_insert(step_up, [{"id": 1, "last_counter": 0, "used_at": None}])
