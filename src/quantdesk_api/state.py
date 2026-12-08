"""What every route needs, built once by `app.create_app`."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from quantdesk_api.config import ApiConfig, Runtime
from quantdesk_api.filecache import FileCache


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

    def now(self) -> dt.datetime:
        t = self.clock()
        if t.tzinfo is None or t.utcoffset() is None:
            raise RuntimeError("the clock returned a naive time")
        return t.astimezone(dt.UTC)
