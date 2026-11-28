# Ported from trading-lab-research@96b66c09 dashboard/src/lib/premarket.ts (focusFrozen, sameApartFromPremarket, withPremarket, premarketIsNewer); changes: Python, rows instead of side files.
"""The 09:25 focus freeze and the pre-market keep for options editions.

From 09:25 New York on its session (and every day after), a session's names and levels no longer change: an edition may
replace the session's held edition only when nothing but its run, its time and its pre-market check differ. Every
pre-market check that arrives is also kept apart (newest by its own `as_of` wins) and put back on an edition of the same
session that lacks it or holds an older one, provided the check names only the edition's focus names.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from quantdesk_core.clock import ET, et

from quantdesk_api.timeutil import order_instant

FREEZE_HHMM: Final = "09:25"
IGNORED_TOP: Final = frozenset({"run_id", "as_of"})


def focus_frozen(session: str, now: dt.datetime) -> bool:
    local = now.astimezone(ET)
    try:
        day = dt.date.fromisoformat(session)
    except ValueError:
        return False
    return local.date() > day or (local.date() == day and local >= et(day, FREEZE_HHMM))


def _strip(doc: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in doc.items() if k not in IGNORED_TOP}
    if isinstance(out.get("focus"), dict):
        out["focus"] = {k: v for k, v in out["focus"].items() if k != "premarket"}
    return out


def same_apart_from_premarket(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return _strip(a) == _strip(b)


def premarket_of(doc: dict[str, Any]) -> dict[str, Any] | None:
    p = (doc.get("focus") or {}).get("premarket")
    return p if isinstance(p, dict) and order_instant(p.get("as_of")) is not None else None


def with_premarket(doc: dict[str, Any], kept: dict[str, Any] | None) -> dict[str, Any]:
    """`doc` with the kept check put back when it is for the same session, names only the edition's focus names, and is
    later than the check the edition carries; otherwise `doc` unchanged."""
    focus = doc.get("focus")
    if not kept or not isinstance(focus, dict) or not isinstance(focus.get("items"), list):
        return doc
    names = {i.get("symbol") for i in focus["items"]}
    if not all(i.get("symbol") in names for i in kept.get("items", [])):
        return doc
    own = focus.get("premarket")
    own_t, kept_t = order_instant((own or {}).get("as_of")), order_instant(kept.get("as_of"))
    if kept_t is None or (own_t is not None and own_t >= kept_t):
        return doc
    return {**doc, "focus": {**focus, "premarket": {"as_of": kept["as_of"], "items": kept["items"]}}}
