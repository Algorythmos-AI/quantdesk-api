"""The api's record of a priority-5 page it could not deliver, and how the owner clears it.

An engine has no egress: when the relay answers its priority-5 page with 503 `PAGE_LOST`, the engine can only journal
it, and the api's own pager is the same Pushover and Telegram pair that just failed. So every loss the api sees (the
relay's 503, the flush thread's `page_lost`, a job's exit check) is written here, in `<data>/page-lost.json`, and the
desk watch fails `qd-api-page-lost` on healthchecks.io (a separate channel) for as long as the record exists.

The record never clears by itself: not on a good tick, a later delivered page or a restart. The owner reads the
page-lost alarm, finds out what the engine meant to say (its journal, the broker), and then clears it on the host with
`python -m quantdesk_api clear-page-lost` (the `job` service's command). The check recovers on the watcher's next two
ticks.

The record holds UTC times and a count, never a key, title, message, symbol or price (rule 10). It is written whole
(a temporary file, then a rename) under its own lock, so a reader sees the old record or the new one. The desk watch
reads it without that lock: it never waits on a writer.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from quantdesk_api.logs import log_event
from quantdesk_api.timeutil import iso_utc

FILE: Final = "page-lost.json"
LOCK: Final = "page-lost.lock"


@contextlib.contextmanager
def _locked(data_dir: Path) -> Iterator[None]:
    fd = os.open(data_dir / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def record(data_dir: Path, now: dt.datetime, where: str) -> None:
    """Note one loss at `now` (`where`: `relay`, `flush` or a job's name). Never raises: a record that cannot be written
    is logged at ERROR, and the 503 or the job's exit 1 still stand."""
    path = data_dir / FILE
    try:
        with _locked(data_dir):
            first, count = iso_utc(now), 0
            with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                old = json.loads(path.read_text())
                first, count = str(old["first_at"]), int(old["count"])
            tmp = path.with_name(FILE + ".tmp")
            tmp.write_text(json.dumps({"first_at": first, "last_at": iso_utc(now), "count": count + 1}))
            tmp.replace(path)
    except OSError as e:
        log_event("page_lost", level=logging.ERROR, outcome="record_failed", where=where, error=type(e).__name__)
        return
    log_event("page_lost", level=logging.ERROR, outcome="recorded", where=where)


def held(data_dir: Path) -> bool:
    """A loss is on record: the file exists, whatever it holds (one that cannot be read is a loss too, rule 8)."""
    return (data_dir / FILE).exists()


def clear(data_dir: Path) -> bool:
    """The owner's clear. True when a record was removed, False when there was none."""
    with _locked(data_dir):
        try:
            (data_dir / FILE).unlink()
        except FileNotFoundError:
            log_event("page_lost", outcome="none_held")
            return False
    log_event("page_lost", outcome="cleared")
    return True
