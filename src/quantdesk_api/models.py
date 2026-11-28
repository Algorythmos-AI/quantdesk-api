"""The read models. Postgres is a read model and the audit chain; the journals on the host stay the record of truth."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from quantdesk_api.db import Base, BigInt, JsonDoc, UTCDateTime


class OrderEvent(Base):
    """One step of an order's life, idempotent on (engine, intent_id, seq)."""

    __tablename__ = "order_events"
    __table_args__ = (
        UniqueConstraint("engine", "intent_id", "seq", name="uq_order_events_engine_intent_seq"),
        Index("ix_order_events_engine_id", "engine", "id"),
        Index("ix_order_events_intent", "intent_id"),
    )
    id: Mapped[int] = mapped_column(BigInt, primary_key=True, autoincrement=True)
    engine: Mapped[str] = mapped_column(String(24))
    intent_id: Mapped[str] = mapped_column(String(60))
    seq: Mapped[int] = mapped_column(BigInt)
    account_ref: Mapped[str] = mapped_column(String(32))
    event: Mapped[str] = mapped_column(String(32))
    client_order_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    broker_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    qty_filled: Mapped[float | None] = mapped_column(Float, nullable=True)
    avg_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ts: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    key_id: Mapped[str] = mapped_column(String(40))
    sha256: Mapped[str] = mapped_column(String(64))
    doc: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class Snapshot(Base):
    """The desk snapshot history (per account); the newest row per account is the latest."""

    __tablename__ = "snapshots"
    __table_args__ = (Index("ix_snapshots_account_id", "account_ref", "id"),)
    id: Mapped[int] = mapped_column(BigInt, primary_key=True, autoincrement=True)
    account_ref: Mapped[str] = mapped_column(String(32))
    as_of: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    sha256: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    key_id: Mapped[str] = mapped_column(String(40))
    doc: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class SnapshotEngine(Base):
    """The latest state of each engine, taken from the newest snapshot that listed it."""

    __tablename__ = "snapshot_engines"
    account_ref: Mapped[str] = mapped_column(String(32), primary_key=True)
    engine: Mapped[str] = mapped_column(String(24), primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(BigInt, ForeignKey("snapshots.id"))
    as_of: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    state: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class RoutineDocument(Base):
    """Radar editions, options editions and journals, as accepted (the newest row per doc is the latest)."""

    __tablename__ = "routine_documents"
    __table_args__ = (
        UniqueConstraint("doc", "run_id", name="uq_routine_documents_doc_run"),
        Index("ix_routine_documents_doc_session", "doc", "session", "id"),
    )
    id: Mapped[int] = mapped_column(BigInt, primary_key=True, autoincrement=True)
    doc: Mapped[str] = mapped_column(String(16))
    run_id: Mapped[str] = mapped_column(String(200))
    as_of: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    session: Mapped[str] = mapped_column(String(10))
    sha256: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    key_id: Mapped[str] = mapped_column(String(40))
    body: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class ResearchReport(Base):
    """Numbers and codes from quantdesk-research: TCA, drift, attribution, replays, gates."""

    __tablename__ = "research_reports"
    __table_args__ = (
        UniqueConstraint("kind", "run_id", name="uq_research_reports_kind_run"),
        Index("ix_research_reports_kind_id", "kind", "id"),
    )
    id: Mapped[int] = mapped_column(BigInt, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16))
    run_id: Mapped[str] = mapped_column(String(200))
    as_of: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    engine: Mapped[str | None] = mapped_column(String(24), nullable=True)
    session: Mapped[str] = mapped_column(String(10))
    sha256: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    key_id: Mapped[str] = mapped_column(String(40))
    body: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class HealthBeat(Base):
    """The latest heartbeat of each service."""

    __tablename__ = "health_beats"
    service: Mapped[str] = mapped_column(String(40), primary_key=True)
    status: Mapped[str] = mapped_column(String(8))
    version: Mapped[str] = mapped_column(String(40))
    contracts_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    received_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    sha256: Mapped[str] = mapped_column(String(64))
    doc: Mapped[dict[str, Any]] = mapped_column(JsonDoc)


class AuditRow(Base):
    """The control audit chain. `hash` covers every other column; `prev_hash` is unique so the chain cannot fork."""

    __tablename__ = "audit"
    __table_args__ = (Index("ix_audit_action_seq", "action", "seq"),)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ts: Mapped[str] = mapped_column(String(40))
    actor: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(24))
    account_ref: Mapped[str | None] = mapped_column(String(32), nullable=True)
    scope: Mapped[str | None] = mapped_column(String(8), nullable=True)
    engine: Mapped[str | None] = mapped_column(String(24), nullable=True)
    payload: Mapped[str] = mapped_column(Text)
    prev_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hash: Mapped[str] = mapped_column(String(64), unique=True)


class AuditAnchor(Base):
    """The chain's head as the daily anchor job saw it."""

    __tablename__ = "audit_anchors"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    anchored_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    seq: Mapped[int] = mapped_column(Integer)
    hash: Mapped[str] = mapped_column(String(64))
    chain_ok: Mapped[bool] = mapped_column()


class Lease(Base):
    """One lease per account_ref. The token only ever increases: it is never reset by a release or an expiry."""

    __tablename__ = "leases"
    account_ref: Mapped[str] = mapped_column(String(32), primary_key=True)
    holder: Mapped[str] = mapped_column(String(64))
    token: Mapped[int] = mapped_column(BigInt)
    expires_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime)


class ReplaySeen(Base):
    """Signatures already accepted inside the replay window (a captured request cannot be sent twice)."""

    __tablename__ = "replay_seen"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    seen_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, index=True)


class StepUpState(Base):
    """The newest TOTP time step ever accepted (one row): a code is good once, and never an older one after it."""

    __tablename__ = "step_up_state"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    last_counter: Mapped[int] = mapped_column(BigInt)
    used_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime, nullable=True)


class PremarketCheck(Base):
    """The newest pre-market check seen for a session, kept apart from the editions (production's premarket keep): a
    later edition that lacks the check, or carries an older one, is served with this one put back."""

    __tablename__ = "premarket_checks"
    session: Mapped[str] = mapped_column(String(10), primary_key=True)
    as_of: Mapped[dt.datetime] = mapped_column(UTCDateTime)
    check: Mapped[dict[str, Any]] = mapped_column(JsonDoc)
