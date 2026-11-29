# Ported from trading-lab-research@96b66c09 dashboard/src/lib/ingest.ts (orderInstant, earliestInstant, isAheadOfClock); changes: Python, stricter date forms, one allowance argument.
"""Instants for ordering and the future-dated refusal (#723).

`order_instant` is the instant documents are ordered by. A date alone or a wall time with no zone is read as UTC, never
in this server's zone, so the order does not depend on where it runs. A time with a zone (Z, +00:00, +0000) is exact.
`earliest_instant` is the earliest real instant an `as_of` can stand for: a zoneless value could be written in any zone,
so it counts as ahead of the clock only when even UTC+14 (the furthest ahead any wall time on Earth is) has not reached
it. `is_ahead` is true when that instant is later than `now + allowance` (exactly at the allowance is not ahead).
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Final

UTC: Final = dt.UTC
WIDEST_ZONE_AHEAD: Final = dt.timedelta(hours=14)
_DATE_ONLY: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
_ZONELESS: Final = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?", re.I)
_ZONED: Final = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})", re.I)


def _is_zoneless(as_of: str) -> bool:
    return bool(_DATE_ONLY.fullmatch(as_of) or _ZONELESS.fullmatch(as_of))


def order_instant(as_of: object) -> dt.datetime | None:
    """The aware UTC instant `as_of` orders by; None when it is not a timestamp in one of the accepted forms."""
    if not isinstance(as_of, str) or not as_of or len(as_of) > 40:
        return None
    try:
        if _DATE_ONLY.fullmatch(as_of):
            return dt.datetime.fromisoformat(f"{as_of}T00:00:00+00:00").astimezone(UTC)
        if _ZONELESS.fullmatch(as_of):
            return dt.datetime.fromisoformat(as_of.replace("t", "T") + "+00:00").astimezone(UTC)
        if _ZONED.fullmatch(as_of):
            text = as_of.replace("t", "T")
            if text[-1] in "zZ":
                text = text[:-1] + "+00:00"
            return dt.datetime.fromisoformat(text).astimezone(UTC)
    except ValueError:
        return None
    return None


def earliest_instant(as_of: object) -> dt.datetime | None:
    at = order_instant(as_of)
    if at is None or not isinstance(as_of, str):
        return at
    return at - WIDEST_ZONE_AHEAD if _is_zoneless(as_of) else at


def is_ahead(as_of: object, now: dt.datetime, allowance: dt.timedelta) -> bool:
    at = earliest_instant(as_of)
    return at is not None and at > now + allowance


def iso_utc(ts: dt.datetime) -> str:
    """The one spelling of a time in the audit chain: UTC, microseconds always present, so strings sort as times."""
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("naive time")
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "+00:00"


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)
