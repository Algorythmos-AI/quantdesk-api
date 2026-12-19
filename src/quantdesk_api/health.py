"""`GET /health`: every service's heartbeat, with staleness, and the api's own checks.

Nothing is "ok" because nothing was heard: a service in the policy file's `expected_services` that has never reported
is `down` (NEVER_REPORTED), one whose newest heartbeat was received longer ago than its `stale_after_s` is `down`
(STALE), and one that reports a different contract bundle than this api is `down` (CONTRACT_MISMATCH). Age is measured
from when the api received the heartbeat, not from the sender's own timestamp. The overall status is the worst of all.
Codes only, never free text.

Clocks: `now` is this api's clock when it answered. Each service that has reported carries `clock_skew_s`, the time the
api received its newest heartbeat (its clock, taken in `ingest` after the signature, JSON and contract checks) minus the
`ts` the service stamped on that heartbeat (the sender's clock, when it built the document). Nothing is subtracted or
averaged:

    clock_skew_s = (api clock - sender clock) + d,   d >= 0

where d is everything between the stamp and the api's reading: the rest of the sender's tick (execution posts its
snapshot first), its retries (core's publisher backs off 2 s, then 4 s), the network and the api's own checks. So the true
offset (api clock minus sender clock) is at most `clock_skew_s`, and at least `clock_skew_s - d`. The bound is one-sided:
a sender whose clock is behind reads high by d, one whose clock is ahead reads closer to zero by d. The value is to the
millisecond, and it is the newest stored heartbeat's, so it is as old as `age_s`. A sender more than `SERVICE_AHEAD`
(60 s) ahead is refused at ingest and goes STALE instead of showing a skew.

`clock_skew_warn` is a flag for a reader to show and never changes a status. The api keeps only the newest heartbeat of a
service (`health_beats` is keyed on the service and ingest overwrites the row), so there is no window of beats to take a
minimum over, and the bounds are asymmetric instead, because d only ever adds:

- ahead: `clock_skew_s < -CLOCK_SKEW_WARN_S` (0.5 s, the answer's `clock_skew_warn_s`). A negative reading means the
  sender stamped a time later than the api's, which no delay can cause; the sender's clock is ahead by at least
  `-clock_skew_s`. This side is tight.
- behind: `clock_skew_s > CLOCK_SKEW_BEHIND_WARN_S` (10 s, the answer's `clock_skew_warn_behind_s`). Retries are invisible
  here: the heartbeat's `ts` is fixed when the document is built and a re-send carries the same document. The bound
  covers core's publisher's 2 s + 4 s backoff after fast failures and a few seconds of transit and the sender's tick
  (execution posts its snapshot first, on a 3 s client timeout). The trade-off: a sender whose clock is behind by
  0.5 s to 10 s is not flagged, and a send whose attempts each hang to a timeout before retrying can still raise the flag
  for one beat. A clock that is off raises it beat after beat.

The flag is false whenever the service's status is `down` (STALE, CONTRACT_MISMATCH, or a heartbeat that says so): the
skew of a beat that is no longer current, or of a service already shown as down, is not a live warning. `clock_skew_s`
itself is still shown, like `version` and `checks`. A service that never reported has neither key.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from quantdesk_core.config import ConfigError
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from quantdesk_api import audit, page_lost
from quantdesk_api.cfaccess import cached_jwks
from quantdesk_api.control import ROOT_PROBE, kill_files
from quantdesk_api.errors import ApiError
from quantdesk_api.models import HealthBeat
from quantdesk_api.security import ingest_keys, load_scopes
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

RANK: Final = {"ok": 0, "degraded": 1, "down": 2}
AUDIT_TAIL: Final = 100
AUDIT_TTL_S: Final = 5.0
CLOCK_SKEW_WARN_S: Final = 0.5  # the sender's clock ahead by more than this: a flag only, never a status
CLOCK_SKEW_BEHIND_WARN_S: Final = 10.0  # behind by more than this: over core's 2 s + 4 s retry waits and transit


def _skew_warn(skew: float, status: str) -> bool:
    """Ahead past 0.5 s, or behind past what delay and retries explain; never on a service shown as down."""
    return status != "down" and (skew < -CLOCK_SKEW_WARN_S or skew > CLOCK_SKEW_BEHIND_WARN_S)


def _worst(statuses: list[str]) -> str:
    return max(statuses, key=lambda x: RANK[x], default="ok")


def _check(name: str, ok: bool, code: str | None, now: dt.datetime) -> dict[str, Any]:
    return {"name": name, "status": "ok" if ok else "down", "code": None if ok else code, "observed_at": iso_utc(now)}


def _audit_tail_ok(state: AppState, s: Session, now: dt.datetime) -> bool:
    """Whether the newest `AUDIT_TAIL` rows of the chain verify. The verdict is reused for `AUDIT_TTL_S` while the
    chain's head is the same row; a new head, or a clock that went backwards, verifies again at once. The full check is
    `GET /audit/verify` and the daily anchor, which never use this."""
    seq, head = audit.head(s)
    if not seq:
        return True
    kept = state.verdicts.get("audit_tail")
    if kept is not None and kept[0] == (seq, head) and 0 <= (now - kept[1]).total_seconds() < AUDIT_TTL_S:
        return bool(kept[2])
    ok = not audit.verify(s, start=max(1, seq - AUDIT_TAIL + 1))
    state.verdicts["audit_tail"] = ((seq, head), now, ok)
    return ok


def api_checks(state: AppState, s: Session, now: dt.datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        s.execute(text("SELECT 1"))
        out.append(_check("database", True, None, now))
    except Exception:  # noqa: BLE001 — any failure is "down"
        s.rollback()
        out.append(_check("database", False, "DB_UNREACHABLE", now))
        return out
    out.append(_check("audit_chain", _audit_tail_ok(state, s, now), "AUDIT_CHAIN_BROKEN", now))
    out.append(_check("contracts", True, None, now))  # the bundle was checked against its lock at startup
    out.append(_check("scopes", load_scopes(state).ok, "SCOPES_UNAVAILABLE", now))
    try:
        ingest_keys(state)
        keys_ok = True
    except ConfigError:
        keys_ok = False
    out.append(_check("ingest_keys", keys_ok, "KEYS_UNAVAILABLE", now))
    try:
        cached_jwks(state)
        jwks_ok = True
    except ApiError:
        jwks_ok = False
    out.append(_check("access_jwks", jwks_ok, "ACCESS_JWKS_UNAVAILABLE", now))
    kill_ok = not kill_files(state, ROOT_PROBE).read().unreadable
    out.append(_check("control_dir", kill_ok, "CONTROL_DIR_UNREADABLE", now))
    journals = [state.runtime.data_dir / n for n in ("control-fallback.jsonl", "audit-anchors.jsonl")]
    present = all(p.is_file() and p.stat().st_size > 0 for p in journals)
    out.append(_check("journals", present, "FALLBACK_JOURNAL_MISSING", now))
    # A priority-5 page lost (on record, or held unwritten by this process, or a data folder that cannot take the
    # record): every serve process says so on its own /health, not only the desk watch's leader.
    out.append(_check("page_record", not page_lost.held(state.runtime.data_dir), "PAGE_LOST", now))
    return out


def aggregate(state: AppState, s: Session) -> dict[str, Any]:
    now = state.now()
    beats = {b.service: b for b in s.execute(select(HealthBeat)).scalars()}
    names = sorted(set(state.config.expected_services) | set(beats))
    services: list[dict[str, Any]] = []
    for name in names:
        exp = state.config.expected_services.get(name)
        b = beats.get(name)
        if b is None:
            services.append(
                {
                    "service": name,
                    "status": "down",
                    "code": "NEVER_REPORTED",
                    "expected": True,
                    "age_s": None,
                    "version": None,
                }
            )
            continue
        age = (now - b.received_at).total_seconds()
        skew = round((b.received_at - b.ts).total_seconds(), 3)
        status, code = b.status, None
        for c in b.doc.get("checks", []):
            if c["status"] != "ok":
                code = c.get("code")
                break
        if exp is not None and age > exp.stale_after_s:
            status, code = "down", "STALE"
        elif b.contracts_sha256 is not None and b.contracts_sha256 != state.contracts_digest:
            status, code = "down", "CONTRACT_MISMATCH"
        services.append(
            {
                "service": name,
                "status": status,
                "code": code,
                "expected": exp is not None,
                "age_s": round(age, 1),
                "version": b.version,
                "reported_at": iso_utc(b.ts),
                "clock_skew_s": skew,
                "clock_skew_warn": _skew_warn(skew, status),
                "checks": [{k: c[k] for k in ("name", "status", "code")} for c in b.doc.get("checks", [])],
            }
        )
    api = api_checks(state, s, now)
    api_status = _worst([c["status"] for c in api])
    return {
        "as_of": iso_utc(now),
        "now": iso_utc(
            now
        ),  # this api's own clock when it answered, to the microsecond: what a reader measures skew against
        "clock_skew_warn_s": CLOCK_SKEW_WARN_S,
        "clock_skew_warn_behind_s": CLOCK_SKEW_BEHIND_WARN_S,
        "status": _worst([x["status"] for x in services] + [api_status]),
        "api": {"status": api_status, "contracts_sha256": state.contracts_digest, "checks": api},
        "services": services,
    }
