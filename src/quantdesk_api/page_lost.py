"""The api's record of a priority-5 page it could not deliver, and how the owner clears it.

An engine has no egress: when the relay answers its priority-5 page with 503 `PAGE_LOST`, the engine can only journal
it, and the api's own pager is the same Pushover and Telegram pair that just failed. So every loss the api sees (the
relay's 503, the flush thread's `page_lost`, a job's exit check) is written here, in `<data>/page-lost.json`, and the
desk watch fails `qd-api-page-lost` on healthchecks.io (a separate channel) for as long as the record exists.

The record never clears by itself: not on a good tick, a later delivered page or a restart. The owner reads the
page-lost alarm, finds out what the engine meant to say (its journal, the broker), and then clears it on the host with
`python -m quantdesk_api clear-page-lost --through <last_at>` (the `job` service's command, through `qd-job`). Times
are written and printed as `YYYY-MM-DDTHH:MM:SS.ffffffZ`, the one form `qd-job` passes (its argument rule has no `+`),
and `--through` is accepted in that form only and compared exactly with the record's `last_at`: a loss recorded after
the owner looked is never cleared unseen. Without `--through`, or on a mismatch, nothing is cleared and the record's
count and last_at are printed. The check recovers on the watcher's next two ticks.

Fail closed (rule 8). A loss whose record cannot be written is logged at ERROR and held in the process (`_unrecorded`):
`held()` is then true, and every `held()` and `record()` call tries the write again, so the loss lands on disk once
the folder takes it and then waits for the owner like any other. `held()` is also true whenever the data folder or the
record cannot be read or written, so a fresh process (a restart) on a folder that still cannot take the record fails
the check from its first tick. Each process keeps failing its own signal while it holds an unwritten loss: the api's
own `/health` check `page_record` (every serve process), the desk watch's ping (the leader), a job's exit 1. The
limit: a loss held only in memory by a process that then ends, on a folder that has since become writable, is gone;
the 503 to the engine, the ERROR log line and that process's own failure signal are what remain of it.

The record holds UTC times and a count, never a key, title, message, symbol or price (rule 10). It is written whole
(a temporary file, fsynced, then a rename and an fsync of the folder) under its own lock, so a reader sees the old record
or the new one, and a crash does not lose it. The desk watch reads it without that lock: it never waits on a writer.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import logging
import os
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from quantdesk_api.logs import log_event
from quantdesk_api.timeutil import iso_utc

FILE: Final = "page-lost.json"
LOCK: Final = "page-lost.lock"
UNREADABLE: Final = "UNREADABLE"  # what `--through` names for a record that cannot be read
THROUGH: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")


def stamp(ts: dt.datetime) -> str:
    """A record time: UTC, microseconds, `Z` (never `+00:00`, which `qd-job` refuses as an argument)."""
    return iso_utc(ts).removesuffix("+00:00") + "Z"


def _z(s: str) -> str:
    return s.removesuffix("+00:00") + "Z" if s.endswith("+00:00") else s


# Losses this process saw but could not write: (data_dir, time, where), oldest first.
_unrecorded: list[tuple[Path, dt.datetime, str]] = []
_held_lock = threading.Lock()


@contextlib.contextmanager
def _locked(data_dir: Path) -> Iterator[None]:
    fd = os.open(data_dir / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read(path: Path) -> dict[str, object] | None:
    """The record, None when there is none. Raises OSError or ValueError when it cannot be read."""
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if not isinstance(doc, dict) or set(doc) != {"first_at", "last_at", "count"}:
        raise ValueError("not a loss record")
    return {"first_at": _z(str(doc["first_at"])), "last_at": _z(str(doc["last_at"])), "count": int(doc["count"])}


def _write(data_dir: Path, now: dt.datetime) -> None:
    """Add one loss at `now`, under the lock. Raises OSError when it cannot."""
    path = data_dir / FILE
    with _locked(data_dir):
        first, count = stamp(now), 0
        with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
            old = _read(path)
            if old is not None:
                first, count = str(old["first_at"]), int(str(old["count"]))
        tmp = path.with_name(FILE + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps({"first_at": first, "last_at": stamp(now), "count": count + 1}).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.replace(path)
        dfd = os.open(data_dir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)


def record(data_dir: Path, now: dt.datetime, where: str) -> None:
    """Note one loss at `now` (`where`: `relay`, `flush`, `anchor`, `digest` or a job's name). Never raises: a record
    that cannot be written is held in the process and logged at ERROR, and the 503 or the job's exit 1 still stand."""
    _retry_unrecorded()
    try:
        _write(data_dir, now)
    except OSError as e:
        with _held_lock:
            _unrecorded.append((data_dir, now, where))
        log_event("page_lost", level=logging.ERROR, outcome="record_failed", where=where, error=type(e).__name__)
        return
    log_event("page_lost", level=logging.ERROR, outcome="recorded", where=where)


def _retry_unrecorded() -> bool:
    """Write the losses held in the process, oldest first. True while any is still unwritten."""
    with _held_lock:
        while _unrecorded:
            data_dir, at, where = _unrecorded[0]
            try:
                _write(data_dir, at)
            except OSError:
                return True
            _unrecorded.pop(0)
            log_event("page_lost", level=logging.ERROR, outcome="recorded_late", where=where)
        return False


def unrecorded() -> bool:
    """This process holds a loss it could not write (after one more try)."""
    return _retry_unrecorded()


def held(data_dir: Path) -> bool:
    """A loss is on record, or may be: a loss this process could not write, a record file (readable or not), or a data
    folder that cannot be read or written. Only a readable, writable folder with no record and nothing held is False."""
    if _retry_unrecorded():
        return True
    try:
        if not data_dir.is_dir() or not os.access(data_dir, os.R_OK | os.W_OK | os.X_OK):
            return True
        (data_dir / FILE).stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def describe(data_dir: Path) -> str:
    """The record as the owner reads it: `count N, first_at T, last_at T`, `none`, or `unreadable`."""
    try:
        doc = _read(data_dir / FILE)
    except (OSError, ValueError, TypeError, KeyError):
        return "unreadable"
    return "none" if doc is None else f"count {doc['count']}, first_at {doc['first_at']}, last_at {doc['last_at']}"


def clear(data_dir: Path, through: str | None) -> int:
    """The owner's clear: removes the record only when `through` equals its `last_at` (`UNREADABLE` for a record that
    cannot be read). `through` must be in the record's own form (`...Z`). 0 cleared or none held; 2 no `--through`, or
    one not in that form; 1 refused. Prints what it found."""
    if through is not None and through != UNREADABLE and not THROUGH.fullmatch(through):
        print("page-lost: --through takes the record's last_at as printed (YYYY-MM-DDTHH:MM:SS.ffffffZ) or UNREADABLE")
        return 2
    with _locked(data_dir):
        try:
            doc = _read(data_dir / FILE)
            seen = None if doc is None else str(doc["last_at"])
        except (OSError, ValueError, TypeError, KeyError):
            doc, seen = None, UNREADABLE
        if doc is None and seen is None:
            log_event("page_lost", outcome="none_held")
            print("page-lost: none held")
            return 0
        now = describe(data_dir)
        if through is None:
            print(f"page-lost: {now}; to clear: clear-page-lost --through {seen}")
            return 2
        if through != seen:
            log_event("page_lost", level=logging.WARNING, outcome="clear_refused", code="THROUGH_MISMATCH")
            print(f"page-lost: refused, --through is not the record's last_at; {now}")
            return 1
        (data_dir / FILE).unlink()
    if doc is None:
        log_event("page_lost", outcome="cleared", unreadable=True)
    else:
        log_event("page_lost", outcome="cleared", first_at=doc["first_at"], last_at=doc["last_at"], count=doc["count"])
    print(f"page-lost: cleared ({now})")
    return 0
