"""What every route needs, built once by `app.create_app`."""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from quantdesk_api.config import ApiConfig, Runtime


@dataclass(frozen=True)
class AppState:
    runtime: Runtime
    config: ApiConfig
    session_factory: sessionmaker[Session]
    clock: Callable[[], dt.datetime]
    contracts_digest: str

    def now(self) -> dt.datetime:
        t = self.clock()
        if t.tzinfo is None or t.utcoffset() is None:
            raise RuntimeError("the clock returned a naive time")
        return t.astimezone(dt.UTC)
