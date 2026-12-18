"""`POST /internal/alerts`: the engines have no internet, so they page through the api.

Body `{key, priority, title, message, at}` (core's relay client). Title and message go through core's sanitiser again
(an engine's own scrub is not trusted); the key is scrubbed too, then core's once-per-key-per-New-York-day rule, then
the channels core routes the priority to: Pushover and Telegram for 4 and 5, Telegram alone for 1-3 (core 0.3.0,
decision D-031). A channel that cannot be reached spools the page in its own folder (`spool/<channel>/`) and the next
page flushes it. Only a machine key with the `alerts` scope may call it.

The answer is `{status, channels}`. `status` keeps its meaning for every reader: `sent` when some channel delivered the
page, `spooled` when none did and it waits in a spool, `suppressed` when the key already paged today. `channels` names
each channel the priority goes to, with `sent`, `spooled`, `suppressed` (it took this key earlier today), `failed` (it
refused the page or could not spool it) or `not_configured` (no usable Pushover pair). A priority-5 page that no channel
sent, or any call that finds an earlier priority-5 page unsent after 60 s, is the 503 `PAGE_LOST` core's relay client
reads as a loss: `PAGE_NOT_SPOOLED` when no channel could spool it either, `PAGE_NOT_SENT` when it waits in a spool
(the api keeps that copy and retries it; core's client counts any 2xx as sent, so `200 spooled` would hide the loss).
Priorities 1-4 keep `200 spooled`. The periodic flush (`alerts_flush`) retries the spools every 30 s.
"""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from quantdesk_core import pushover
from quantdesk_core.alerts import Alerts, PageLostError
from quantdesk_core.clock import ET
from quantdesk_core.config import ConfigError
from quantdesk_core.sanitise import scrub

from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.state import AppState


class AlertIn(BaseModel):
    """Exactly what core's relay client posts: `{key, priority, title, message, at}`."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(min_length=1, max_length=200)
    priority: int = Field(ge=1, le=5)
    title: str = Field(max_length=500)
    message: str = Field(min_length=1, max_length=4000)
    at: AwareDatetime


def alerts_for(state: AppState) -> Alerts:
    """The api's `Alerts` (direct mode, from the secret files), or the one a test injects."""
    if state.alerts_factory is not None:
        built: Alerts = state.alerts_factory()
        return built
    try:
        return Alerts.from_secrets(
            state.runtime.data_dir / "alerts", state.runtime.secrets_dir, proxy=state.runtime.proxy_url
        )
    except ConfigError as e:
        raise ApiError(503, "PAGER_UNAVAILABLE") from e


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


def relay(state: AppState, req: AlertIn, key_id: str) -> dict[str, Any]:
    alerts = alerts_for(state)
    key = "engine:" + (scrub(req.key)[:64] or "page")  # sanitised again here: an engine's own scrub is not trusted
    day = state.now().astimezone(ET).date()
    latch = f"{key}:{day.isoformat()}"  # core's once-per-day latch for this key
    before = _latches(alerts, latch)
    try:
        fired = alerts.once_per_day(key, req.title or "QuantDesk engine page", req.message, req.priority, day=day)
    except PageLostError as e:  # sent on no channel and spooled on none, or an earlier one unsent after 60 s
        log_event("alert", outcome="lost", key_id=key_id, page_key=key, level=logging.ERROR)
        raise ApiError(503, "PAGE_LOST", "PAGE_LOST", "PAGE_NOT_SPOOLED") from e
    channels = _channels(alerts, req.priority, latch, before)
    took = channels.values()
    if req.priority >= 5 and not any(o in ("sent", "suppressed") for o in took):
        # W4: core's relay client counts any 2xx as sent, so a priority-5 page sent on no channel (spooled, or held
        # behind an earlier copy) is a loss for the engine. The spooled copies stay: the api keeps retrying them.
        # A priority-5 latch is only ever a channel that sent the page, so `suppressed` here means delivered.
        log_event(
            "alert",
            level=logging.ERROR,
            outcome="lost_spooled",
            key_id=key_id,
            page_key=key,
            priority=req.priority,
            spooled_total=alerts.spool_count(),
            **channels,
        )
        raise ApiError(503, "PAGE_LOST", "PAGE_LOST", "PAGE_NOT_SENT")
    status = "suppressed" if not fired else ("sent" if "sent" in took else "spooled")
    outcome = status if fired or any(o in ("sent", "spooled", "suppressed") for o in took) else "not_taken"
    log_event(
        "alert",
        level=logging.ERROR if outcome == "not_taken" else logging.INFO,
        outcome=outcome,
        key_id=key_id,
        page_key=key,
        priority=req.priority,
        spooled_total=alerts.spool_count(),
        **channels,
    )
    return {"status": status, "channels": channels}
