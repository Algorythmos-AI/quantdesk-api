"""The switch as the owner sees it: off, on, suspended, or not known.

The order service keeps a marker of its own when it has suspended automatic arming, and that marker is the control.
It tells the api what the marker says (`POST /ingest/auto_suspended`, scope word `auto_suspended`): at its start, at
every change, and every 60 s. The api holds the last report and does nothing with it but show it, as `auto.switch` of
`/control/state`:

  off        no standing yes is in force, whatever was reported; `ended_by` (`standing.ended_by`) names the stop
             that ended it, if one did
  suspended  one is in force and the last report says suspended; with the marker's own reason and time
  on         one is in force and the last report says not suspended
  not_known  one is in force and there is no report, or the last one is older than 180 s

A report's age is counted from its own `ts` or from its receipt, whichever is earlier, so one that was long on its way
is not taken for news. `reported_at` is its receipt, by this api's clock.

The last report is held in the memory of the one serving process, not in the database: it is worth 180 s, a report is
due every 60 s, and a restart that forgets it shows `not_known` until the next one, never `on`. It is no control, so it
is no row of the audit chain either.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from quantdesk_core.clock import to_utc_iso

from quantdesk_api.errors import ApiError
from quantdesk_api.state import AppState, SuspendedReport
from quantdesk_api.timeutil import is_ahead, order_instant

REPORT_MAX_AGE: Final = dt.timedelta(seconds=180)
AHEAD: Final = dt.timedelta(seconds=60)  # what every service of ours is allowed at ingest


def hold(state: AppState, data: dict[str, Any], sha256: str) -> str:
    """Keep the report `data` if it is the newest word: `stored`, `duplicate`, `older` or `conflict`. By its own `ts`,
    an older one never replaces the one held. Of two of the same instant the one that says suspended stands."""
    ts, since = order_instant(data["ts"]), order_instant(data["since"])
    if ts is None:
        raise ApiError(422, "INVALID", errors=["/ts: must be a timestamp"])
    if since is None and data["since"] is not None:
        raise ApiError(422, "INVALID", errors=["/since: must be a timestamp"])
    slot = state.suspended
    with slot.lock:
        now = state.now()  # inside the lock: receipts are in the order the reports are held
        if is_ahead(data["ts"], now, AHEAD):
            raise ApiError(422, "AHEAD_OF_CLOCK", errors=["/ts: is ahead of the server's clock"])
        held = slot.last
        if held is not None and held.ts <= now + AHEAD:  # one further ahead was held before this clock went back
            if held.sha256 == sha256:
                return "duplicate"
            if ts < held.ts:
                return "older"
            if ts == held.ts and data["suspended"] is not True:
                return "conflict"
        slot.last = SuspendedReport(data["suspended"], data["reason_code"], data["since"], ts, now, sha256)
    return "stored"


def switch(state: AppState, granted: bool, now: dt.datetime) -> dict[str, Any]:
    """`auto.switch`. `on` takes both: a standing yes in force and a fresh report that says not suspended."""
    last = state.suspended.last
    out: dict[str, Any] = {"state": "off", "reason_code": None, "since": None, "reported_at": None}
    if last is not None:
        out["reported_at"] = to_utc_iso(last.received_at)
    if not granted:
        return out
    if last is None or not -AHEAD <= now - min(last.ts, last.received_at) <= REPORT_MAX_AGE:
        return {**out, "state": "not_known"}
    if last.suspended is not False:
        return {**out, "state": "suspended", "reason_code": last.reason_code, "since": last.since}
    return {**out, "state": "on"}
