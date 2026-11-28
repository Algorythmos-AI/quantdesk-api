# Ported from trading-lab-research@96b66c09 dashboard/src/lib/ingest.ts (storeEdition's duplicate / older / superseded-ahead rules); changes: Python, a pure function, a same run id with different content is a conflict.
"""The ordering rule for documents that replace one another, as a pure function (property-tested).

An incoming document carries an `identity` (its `run_id`, or its content hash when it has none), a content hash and
the instant it orders by. Against the document currently stored (the newest one accepted), the verdict is:

  INVALID    the incoming instant is not a timestamp
  AHEAD      dated later than `now + allowance` (#723): stored, it would refuse every true document until time caught up
  STORE      nothing is stored, or the incoming instant is later than the stored one
  DUPLICATE  same identity and same content: a retry; answered 200, nothing written
  CONFLICT   same identity, different content: refused (409), never overwritten
  OLDER      not later than the stored instant: refused (409; senders count a 409 as delivered)
  SUPERSEDE  not later than the stored instant, but the stored one is itself ahead of the clock beyond the allowance
             (stored before the guard, or the clock stepped back): the incoming one replaces it
"""

from __future__ import annotations

import datetime as dt
import enum
from dataclasses import dataclass

from quantdesk_api.timeutil import is_ahead


class Verdict(enum.StrEnum):
    INVALID = "invalid"
    AHEAD = "ahead-of-clock"
    STORE = "stored"
    SUPERSEDE = "superseded-ahead"
    DUPLICATE = "duplicate"
    CONFLICT = "conflict"
    OLDER = "older"


@dataclass(frozen=True)
class Incoming:
    identity: str
    sha256: str
    as_of: str
    instant: dt.datetime | None


@dataclass(frozen=True)
class Stored:
    identity: str
    sha256: str
    instant: dt.datetime | None


def decide(incoming: Incoming, stored: Stored | None, now: dt.datetime, allowance: dt.timedelta) -> Verdict:
    if incoming.instant is None:
        return Verdict.INVALID
    if is_ahead(incoming.as_of, now, allowance):
        return Verdict.AHEAD
    if stored is None:
        return Verdict.STORE
    if stored.identity == incoming.identity:
        return Verdict.DUPLICATE if stored.sha256 == incoming.sha256 else Verdict.CONFLICT
    if stored.instant is not None and incoming.instant <= stored.instant:
        return Verdict.SUPERSEDE if stored.instant > now + allowance else Verdict.OLDER
    return Verdict.STORE
