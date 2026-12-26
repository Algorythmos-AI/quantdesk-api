"""What every route needs, built once by `app.create_app`."""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from quantdesk_api.config import ApiConfig, Runtime
from quantdesk_api.filecache import FileCache


@dataclass
class PagerSlot:
    """The api's one long-lived core `Alerts` (role `api`), shared by the relay's requests and the flush thread: built
    on first use by `alerts_relay.alerts_for`, under `lock`; None until then."""

    alerts: Any = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class SuspendedReport:
    """The order service's last word on its suspended marker (`suspended.py`)."""

    suspended: bool
    reason_code: str | None
    since: str | None  # the marker's own time, as it was sent
    ts: dt.datetime  # the reporter's clock
    received_at: dt.datetime  # this api's clock
    sha256: str


@dataclass
class SuspendedSlot:
    """The one report held, for the api's one account; None until the first. Written under `lock`."""

    last: SuspendedReport | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class AppState:
    runtime: Runtime
    config: ApiConfig
    session_factory: sessionmaker[Session]
    clock: Callable[[], dt.datetime]
    contracts_digest: str
    jwks_fetch: Callable[[str], bytes] | None = None  # tests inject; None means an https GET through HTTPS_PROXY
    alerts_factory: Callable[[], Any] | None = None  # tests inject a core Alerts; None builds one from the secrets
    calendar_transport: Any = None  # tests inject an httpx transport for market-data's /calendar; None is the network
    memo: dict[str, float] = field(default_factory=dict)  # last JWKS attempt, in epoch seconds
    files: FileCache = field(default_factory=FileCache)  # parsed keys, scopes and JWKS files, by file identity
    verdicts: dict[str, Any] = field(default_factory=dict)  # short-lived results of costly checks (health)
    pager: PagerSlot = field(default_factory=PagerSlot)  # the api's one `Alerts` (alerts_relay.alerts_for)
    suspended: SuspendedSlot = field(default_factory=SuspendedSlot)  # the last `auto_suspended` report (suspended.py)

    def now(self) -> dt.datetime:
        t = self.clock()
        if t.tzinfo is None or t.utcoffset() is None:
            raise RuntimeError("the clock returned a naive time")
        return t.astimezone(dt.UTC)
