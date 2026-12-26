"""`POST /internal/alerts`: the engines have no internet, so they page through the api.

Body `{key, priority, title, message, at}` (core's relay client). Title and message go through core's sanitiser again
(an engine's own scrub is not trusted) and the key is scrubbed too; then the channels core routes the priority to:
Pushover and Telegram for 4 and 5, Telegram alone for 1-3 (core 0.3.0, decision D-031). A channel that cannot be
reached spools the page in its own folder (`spool/<channel>/`); the next page and the 30 s flush (`alerts_flush`) retry
it. Only a machine key with the `alerts` scope may call it.

Dedupe (core's latches, one per channel). The latch names the engine (the signing key id), the priority and a short
digest of the engine's raw key, so two engines, two priorities or two keys that scrub alike never hold back each
other's page. The digest lives in the latch only (core's `state.json` and the spool files on this host): never in a
page, a log line or an answer. Priorities 4 and 5 repage every 30 minutes, core's own rule for a key that keeps firing
(`REPAGE_S`, as `Alerts.fire` and `Pager.fire`); 1-3 page once per New York day.

The answer is `{status, channels}`. `status`: `sent` when some channel delivered the page, `spooled` when none did and
it waits in a spool, `suppressed` when the same latch already paged. `channels` names each channel the priority goes
to: `sent`, `spooled`, `suppressed` (it took this latch earlier), `failed` (it refused the page or could not spool it)
or `not_configured` (no usable Pushover pair). Core's relay client counts any 2xx as sent, so a priority-5 page is 2xx
only when a channel delivered this page, or delivered the same latch (a priority-5 page of the same key and engine in
the same 30 minutes). Otherwise it is the 503 `PAGE_LOST` the client reads as a loss: codes `PAGE_NOT_SENT` (it waits in
a spool; the api keeps that copy and retries it) or `PAGE_NOT_SPOOLED`. A call that finds an earlier priority-5 page
unsent past its deadline (core raises it to the next caller) is also 503 `PAGE_LOST`, with `EARLIER_PAGE_LOST`.
Priorities 1-4 keep `200 spooled`.

Roles (core 0.3.1 `owner`). Every `Alerts` on `<data>/alerts` names its role: `ROLE` (`api`) for the relay and the
flush thread, `jobs.ROLE` (`api-jobs`) for the anchor and digest jobs. Core writes the role and a random id of the
raising `Alerts` into a priority-5 page's 60 s marker; the raising instance claims it at 60 s, any other instance only
at 120 s (`P5_SEND_WITHIN_S + P5_FALLBACK_GRACE_S`), and core holds a repeat of a waiting priority-5 page only behind a
copy its own instance raised. So the api keeps one `Alerts` per process (`alerts_for`, built on first use), shared by
every request and every flush round: a relayed page's loss is claimed at 60 s, normally by the flush thread (which logs
`page_lost`) or by a request that runs first (`EARLIER_PAGE_LOST`), and an engine that posts the same priority-5 page
again while it waits is held behind the first copy (one copy, one marker, one emergency when a channel is back), still
answered 503. A request never calls `flush_and_check(exiting=True)`: that would count its spooled copy lost at once,
which the 503 already says, while the copy and its marker stay for the flush thread. Without an owner core claims every
marker at 60 s (0.3.0's rule), so a job would take a relayed page's marker inside the grace; every construction site
passes its role. The shared `Alerts` keeps the channels it was built with: restart the api after rotating a pager
secret (a pair that could not be built, or a missing Pushover pair, is retried without a restart: `alerts_for`).

In the owner's quiet hours no page makes a sound, whatever its priority (`quiet.py`); its route, its latch, its spool,
its loss and the answer above are the same.

The whole send runs under the pager lock (`pager_lock`), shared with the flush thread and the jobs.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from quantdesk_core import pushover
from quantdesk_core.alerts import REPAGE_S, Alerts, PageLostError
from quantdesk_core.clock import ET
from quantdesk_core.config import ConfigError
from quantdesk_core.sanitise import scrub

from quantdesk_api import page_lost, pager_lock, quiet
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.state import AppState

REPAGE_FROM: Final = 4  # priorities 4 and 5 page again every 30 minutes (core's REPAGE_S); 1-3 once per day
ROLE: Final = "api"  # core 0.3.1 `owner` of the relay's requests and the flush thread (`jobs.ROLE` for the jobs)


class AlertIn(BaseModel):
    """Exactly what core's relay client posts: `{key, priority, title, message, at}`."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(min_length=1, max_length=200)
    priority: int = Field(ge=1, le=5)
    title: str = Field(max_length=500)
    message: str = Field(min_length=1, max_length=4000)
    at: AwareDatetime


def alerts_for(state: AppState) -> Alerts:
    """The api's one `Alerts` under the `api` role (direct mode, from the secret files), shared by the relay's requests
    and the flush thread, or the one a test injects. Built on first use and kept: every caller uses it under the pager
    lock, and core's `Alerts` is safe across threads (its own lock; a page's channels already run on threads of their
    own). It keeps the channels it was built with, so a rotated pager secret needs an api restart. Two states are not
    kept: a pager that cannot be built (a bad Telegram pair) is 503 `PAGER_UNAVAILABLE` and tried again on the next
    call, and a pager built without Pushover (an unusable pair) is rebuilt once the two Pushover files form a usable
    pair, as a new `Alerts` per request did."""
    if state.alerts_factory is not None:
        built: Alerts = state.alerts_factory()
        return built
    slot = state.pager
    with slot.lock:
        kept: Alerts | None = slot.alerts
        if kept is not None and (kept.pushover_configured or not pushover.load(state.runtime.secrets_dir).configured):
            return kept
        try:
            run = state.runtime
            fresh = quiet.on(
                Alerts.from_secrets(run.data_dir / "alerts", run.secrets_dir, proxy=run.proxy_url, owner=ROLE),
                run.quiet_hours,
                state.now,
            )
        except ConfigError as e:
            raise ApiError(503, "PAGER_UNAVAILABLE") from e
        log_event("pager", outcome="rebuilt" if kept is not None else "built", pushover=fresh.pushover_status)
        slot.alerts = fresh
        return fresh


def _latches(alerts: Alerts, latch: str) -> dict[str, str]:
    """Each channel that holds core's latch for `latch`, with how it took the page (`sent` or `spooled`). Core keeps
    them in `state.json` as `<channel>|<latch>`; an unreadable file reads as no latch (the page is then not reported
    as taken by a channel that did not take it)."""
    try:
        state = json.loads((alerts.root / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, str] = {}
    for ch in alerts.channels_configured:
        held = state.get(f"{ch}|{latch}") if isinstance(state, dict) else None
        if isinstance(held, dict) and held.get("firing") and isinstance(held.get("via"), str):
            out[ch] = held["via"]
    return out


def _waits(spool: Path, latch: str) -> bool:
    """A page for `latch` waits in this channel's spool folder."""
    with contextlib.suppress(OSError):
        for f in spool.glob("*.json"):
            with contextlib.suppress(OSError, ValueError):
                doc = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("latch") == latch:
                    return True
    return False


def latch_of(key_id: str, raw_key: str, priority: int, now: dt.datetime) -> str:
    """Core's latch for an engine page: engine, priority, a digest of the raw key, and the re-page window. Every latch
    ends in `@<30-minute bucket>` (the day's first bucket below priority 4), so core prunes it after two days."""
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
    base = f"engine:{key_id}:p{priority}:{digest}"
    if priority >= REPAGE_FROM:
        return f"{base}@{int(now.timestamp() // REPAGE_S)}"
    day = now.astimezone(ET).date()
    midnight = dt.datetime.combine(day, dt.time(0), ET)
    return f"{base}:{day.isoformat()}@{int(midnight.timestamp() // REPAGE_S)}"


def _channels(alerts: Alerts, priority: int, latch: str, before: dict[str, str]) -> dict[str, str]:
    """Per channel the priority goes to: who took the page. Read from core's per-channel latches and spool folders,
    because core answers a page with one boolean."""
    after = _latches(alerts, latch)
    out: dict[str, str] = {}
    for ch, _level in pushover.PRIORITY_TABLE[priority]:
        if ch not in alerts.channels_configured:
            out[ch] = "not_configured"
        elif after.get(ch) == "sent" and before.get(ch) != "sent":
            out[ch] = "sent"
        elif _waits(alerts.root / "spool" / ch, latch):
            out[ch] = "spooled"
        elif ch in before:
            out[ch] = "suppressed"
        else:
            out[ch] = "failed"
    return out


def _delivered(channels: dict[str, str], before: dict[str, str]) -> bool:
    """This page went out on some channel, or that channel delivered the same latch earlier (`via` sent). A latch a
    channel holds only because it spooled a copy is not a delivery."""
    return any(o == "sent" or (o == "suppressed" and before.get(ch) == "sent") for ch, o in channels.items())


def relay(state: AppState, req: AlertIn, key_id: str) -> dict[str, Any]:
    key = "engine:" + (scrub(req.key)[:64] or "page")  # sanitised again here: an engine's own scrub is not trusted
    latch = latch_of(key_id, req.key, req.priority, state.now())
    title = req.title or "QuantDesk engine page"
    lost: PageLostError | None = None
    with pager_lock.held(state.runtime.data_dir, "relay"):
        try:
            alerts = alerts_for(state)
        except ApiError:
            if req.priority >= 5:  # a priority-5 page no channel can take: a loss, recorded like any other
                log_event(
                    "alert",
                    level=logging.ERROR,
                    outcome="lost",
                    code="PAGER_UNAVAILABLE",
                    key_id=key_id,
                    priority=req.priority,
                )
                page_lost.record(state.runtime.data_dir, state.now(), "relay")
            raise
        before = _latches(alerts, latch)
        fired = False
        try:
            # core's `_fire` (what `fire` and `once_per_day` call) takes the latch apart from the page's key, so the
            # digest stays in the latch and the page carries the scrubbed key only
            fired = alerts._fire(latch, key, title, req.message, req.priority)
        except PageLostError as e:  # this page sent and spooled nowhere, or an earlier one unsent past its deadline
            lost = e
        channels = _channels(alerts, req.priority, latch, before)
        spool_total = alerts.spool_count()
    took = channels.values()
    delivered = _delivered(channels, before)
    fields: dict[str, Any] = {"key_id": key_id, "page_key": key, "priority": req.priority, "spooled_total": spool_total}
    if lost is not None:
        codes: tuple[str, ...]
        if req.priority >= 5 and not delivered and "spooled" not in took:
            codes, outcome = ("PAGE_LOST", "PAGE_NOT_SPOOLED"), "lost"
        elif req.priority >= 5 and not delivered:
            codes, outcome = ("PAGE_LOST", "PAGE_NOT_SENT", "EARLIER_PAGE_LOST"), "earlier_lost"
        else:
            codes, outcome = ("PAGE_LOST", "EARLIER_PAGE_LOST"), "earlier_lost"
        log_event("alert", level=logging.ERROR, outcome=outcome, **fields, **channels)
        page_lost.record(state.runtime.data_dir, state.now(), "relay")
        raise ApiError(503, "PAGE_LOST", *codes) from lost
    if req.priority >= 5 and not delivered:
        # W4: core's relay client counts any 2xx as sent, so a priority-5 page delivered nowhere (spooled, or held
        # behind an earlier copy) is a loss for the engine. The spooled copies stay: the api keeps retrying them.
        log_event("alert", level=logging.ERROR, outcome="lost_spooled", **fields, **channels)
        page_lost.record(state.runtime.data_dir, state.now(), "relay")
        raise ApiError(503, "PAGE_LOST", "PAGE_LOST", "PAGE_NOT_SENT")
    status = "suppressed" if not fired else ("sent" if "sent" in took else "spooled")
    outcome = status if fired or any(o in ("sent", "spooled", "suppressed") for o in took) else "not_taken"
    log_event(
        "alert", level=logging.ERROR if outcome == "not_taken" else logging.INFO, outcome=outcome, **fields, **channels
    )
    return {"status": status, "channels": channels}
