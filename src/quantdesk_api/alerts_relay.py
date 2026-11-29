"""`POST /internal/alerts`: the engines have no internet, so they page through the api.

Body `{key, priority, title, message, at}` (core's relay client). Title and message go through core's sanitiser again
(an engine's own scrub is not trusted); the key is scrubbed too, then core's once-per-key-per-New-York-day rule, then ntfy. When ntfy cannot be
reached core spools the page and the next one flushes it. Only a machine key with the `alerts` scope may call it.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from quantdesk_core.alerts import Alerts, PageLostError
from quantdesk_core.config import ConfigError, read_secret
from quantdesk_core.sanitise import scrub

from quantdesk_api.config import SECRET_NTFY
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


def _alerts(state: AppState) -> Alerts:
    if state.alerts_factory is not None:
        built: Alerts = state.alerts_factory()
        return built
    try:
        return Alerts(
            state.runtime.data_dir / "alerts",
            read_secret(SECRET_NTFY, state.runtime.secrets_dir),
            proxy=state.runtime.proxy_url,
        )
    except ConfigError as e:
        raise ApiError(503, "PAGER_UNAVAILABLE") from e


def relay(state: AppState, req: AlertIn, key_id: str) -> dict[str, Any]:
    alerts = _alerts(state)
    spool = alerts.root / "spool"
    before = len(list(spool.glob("*.json"))) if spool.is_dir() else 0
    key = "engine:" + (scrub(req.key)[:64] or "page")  # sanitised again here: an engine's own scrub is not trusted
    try:
        fired = alerts.once_per_day(key, req.title or "QuantDesk engine page", req.message, req.priority)
    except PageLostError as e:  # neither delivered nor spooled: say so, so the engine fails closed
        log_event("alert", outcome="lost", key_id=key_id, page_key=req.key, level=logging.ERROR)
        raise ApiError(503, "PAGE_LOST", "PAGE_LOST", "PAGE_NOT_SPOOLED") from e
    after = len(list(spool.glob("*.json"))) if spool.is_dir() else 0
    status = "suppressed" if not fired else ("spooled" if after > before else "sent")
    log_event("alert", outcome=status, key_id=key_id, page_key=req.key, priority=req.priority)
    return {"status": status}
