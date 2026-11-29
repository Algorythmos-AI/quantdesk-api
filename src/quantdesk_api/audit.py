"""The control audit: a hash chain in Postgres over every arm, disarm, kill and kill_clear (and every refusal).

Each row holds the previous row's hash and its own, `sha256(canonical_json(row without hash))` with the payload as the
canonical JSON text. An edit or a deletion in the middle breaks the chain at the next row; `verify` reports where. The
unique constraints on `seq` and `prev_hash` mean two writers cannot both extend the same head: the second fails and
retries on the new head, so the chain cannot fork. A cut of the tail is what the daily anchor (`jobs.py`) is for.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from quantdesk_core import ledger
from quantdesk_core.ids import canonical_json
from quantdesk_core.ledger import GENESIS
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from quantdesk_api.db import lock
from quantdesk_api.models import AuditRow
from quantdesk_api.timeutil import iso_utc

RETRIES: Final = 5
BATCH: Final = 500


class AuditError(RuntimeError):
    """The chain could not be extended (the caller decides whether that blocks its action)."""


def row_hash(
    seq: int,
    ts: str,
    actor: str,
    action: str,
    account_ref: str | None,
    scope: str | None,
    engine: str | None,
    payload: str,
    prev_hash: str,
) -> str:
    body = {
        "seq": seq,
        "ts": ts,
        "actor": actor,
        "action": action,
        "account_ref": account_ref,
        "scope": scope,
        "engine": engine,
        "payload": payload,
        "prev_hash": prev_hash,
    }
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def head(session: Session) -> tuple[int, str]:
    """(seq, hash) of the newest row, or (0, GENESIS) for an empty chain."""
    row = session.execute(select(AuditRow.seq, AuditRow.hash).order_by(AuditRow.seq.desc()).limit(1)).first()
    return (int(row[0]), str(row[1])) if row else (0, GENESIS)


def append(
    session: Session,
    *,
    now: dt.datetime,
    actor: str,
    action: str,
    payload: Mapping[str, Any],
    account_ref: str | None = None,
    scope: str | None = None,
    engine: str | None = None,
) -> AuditRow:
    """Add one row to the chain inside the caller's transaction (the caller commits). Raises AuditError after RETRIES
    lost races or any other failure, never a partial row."""
    text = canonical_json(payload)
    ts = iso_utc(now)
    last: Exception | None = None
    for _ in range(RETRIES):
        lock(session, "audit")
        seq, prev = head(session)
        row = AuditRow(
            seq=seq + 1,
            ts=ts,
            actor=actor,
            action=action,
            account_ref=account_ref,
            scope=scope,
            engine=engine,
            payload=text,
            prev_hash=prev,
            hash=row_hash(seq + 1, ts, actor, action, account_ref, scope, engine, text, prev),
        )
        try:
            with session.begin_nested():
                session.add(row)
                session.flush()
        except IntegrityError as e:  # another writer took this seq: look at the new head and go again
            last = e
            continue
        return row
    raise AuditError("the audit chain could not be extended") from last


def verify(session: Session, *, start: int = 1, stop: int | None = None) -> list[str]:
    """Breaks in rows `start..stop` (the whole chain by default), as short fixed-form lines; empty when intact. Rows
    before `start` are not read except for the hash `start` must link to."""
    breaks: list[str] = []
    expect_prev = GENESIS
    if start > 1:
        prior = session.execute(select(AuditRow.hash).where(AuditRow.seq == start - 1)).scalar_one_or_none()
        if prior is None:
            return [f"row {start - 1}: missing"]
        expect_prev = prior
    seq = start
    while stop is None or seq <= stop:
        q = select(AuditRow).where(AuditRow.seq >= seq).order_by(AuditRow.seq).limit(BATCH)
        if stop is not None:
            q = q.where(AuditRow.seq <= stop)
        rows = list(session.execute(q).scalars())
        if not rows:
            break
        for r in rows:
            if r.seq != seq:
                breaks.append(f"row {seq}: missing")
                seq = r.seq
            if r.prev_hash != expect_prev:
                breaks.append(f"row {r.seq}: prev_hash does not match row {r.seq - 1}")
            want = row_hash(r.seq, r.ts, r.actor, r.action, r.account_ref, r.scope, r.engine, r.payload, r.prev_hash)
            if r.hash != want:
                breaks.append(f"row {r.seq}: hash does not match its content")
            expect_prev = r.hash
            seq = r.seq + 1
            if len(breaks) >= 10:
                return breaks
    return breaks


class JournalMissingError(ledger.LedgerWriteError):
    """The journal file is not there (or is empty). It is never recreated on the way: `serve --init` creates it."""


def chained_write(path: Path, rec: Mapping[str, Any]) -> None:
    """Append `rec` to a core hash-chained journal that already exists. A missing or empty file is refused
    (JournalMissingError): a journal that vanished must not quietly start again, the owner has to look."""
    if not path.exists() or path.stat().st_size == 0:
        raise JournalMissingError("the journal file is missing or empty")
    ledger.append(path, rec)


def init_journal(path: Path, rec: Mapping[str, Any]) -> bool:
    """Create the journal with `rec` as its genesis line when it is absent. True when created, False when it exists."""
    if path.exists():
        return False
    ledger.create(path, rec)
    return True
