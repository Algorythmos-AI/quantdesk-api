"""Structured JSON logs: one event per line, never a secret.

`log_event("ingest", outcome="stored", key_id="gateway-1")` writes `{"ts": ..., "level": "info", "event": "ingest",
...}`. A field whose name suggests a secret is replaced, and only plain values (strings, numbers, booleans, None and
lists of them) are written, so a request body or a header mapping cannot be logged by accident.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sys
from typing import Any, Final

LOGGER_NAME: Final = "quantdesk_api"
_SECRETISH: Final = re.compile(
    r"secret|signature|token|authorization|auth_header|totp|passw|cookie|jwt|step_up|api_key|private|credential", re.I
)
_MAX_STR: Final = 300


def _plain(v: object) -> object:
    if v is None or isinstance(v, bool | int | float):
        return v
    if isinstance(v, str):
        return v[:_MAX_STR]
    if isinstance(v, list | tuple):
        return [_plain(x) for x in v[:50] if x is None or isinstance(x, bool | int | float | str)]
    return f"<{type(v).__name__}>"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields: dict[str, Any] = getattr(record, "qd_fields", {})
        out: dict[str, Any] = {
            "ts": dt.datetime.fromtimestamp(record.created, dt.UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "event": record.getMessage(),
        }
        for k, v in fields.items():
            out[k] = "[redacted]" if _SECRETISH.search(k) else _plain(v)
        if record.exc_info and record.exc_info[0] is not None:
            out["exc"] = record.exc_info[0].__name__  # the class only: a message can hold a value
        return json.dumps(out, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def configure() -> None:
    """Our logger, and uvicorn's, write JSON lines to stdout. The formatter prints an exception's class and never its
    message or traceback (a database error message can carry bound parameters)."""
    for name in (LOGGER_NAME, "uvicorn", "uvicorn.error"):
        log = logging.getLogger(name)
        if any(getattr(h, "_qd", False) for h in log.handlers):
            continue
        for old in list(log.handlers):
            log.removeHandler(old)
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(JsonFormatter())
        h._qd = True  # type: ignore[attr-defined]
        log.addHandler(h)
        log.setLevel(logging.INFO)
        log.propagate = False


def log_event(event: str, level: int = logging.INFO, **fields: object) -> None:
    logging.getLogger(LOGGER_NAME).log(level, event, extra={"qd_fields": fields})
