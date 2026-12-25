"""The owner's quiet hours."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Any

from quantdesk_core.alerts import Alerts

from quantdesk_api.logs import log_event


class QuietHours:
    @classmethod
    def parse(cls, text: str | None) -> QuietHours | None:
        return None

    def at(self, now: dt.datetime) -> bool:
        return False


def _copy(msg: dict[str, Any]) -> dict[str, Any]:
    return msg


def _form(msg: dict[str, Any]) -> bytes:
    return b""


def on(alerts: Alerts, setting: str | None, now: Callable[[], dt.datetime]) -> Alerts:
    log_event("quiet_hours", state="unset", role=alerts.owner)
    return alerts
