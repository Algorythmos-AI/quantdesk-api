"""One sender at a time on the api's pager folder (`<data>/alerts`).

Core sends a page and flushes its channel's spool in the same call, and nothing in core stops two callers on one
folder from reading the same spool file and both posting it. The callers here are the relay (one request per engine
page, on worker threads), the periodic flush thread, and the anchor and digest jobs (their own processes, on the same
`/data`). Each wraps its call in `held()`, which takes an in-process lock and then an advisory `flock` on
`<data>/alerts-pager.lock`, waiting at most `WAIT_S`.

What it guarantees: while every caller holds it, one spooled page is posted once. What it does not: past `WAIT_S` the
caller goes on without it (logged as `pager_lock outcome=timeout`), because a page delayed behind a slow flush, or
lost, is worse than a page sent twice; a duplicate is then possible. A folder whose lock file cannot be opened is
the same: logged, and the caller goes on.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from quantdesk_api.logs import log_event

LOCK_FILE: Final = "alerts-pager.lock"
WAIT_S: Final = 3.0
_POLL_S: Final = 0.05
_MU = threading.Lock()


@contextlib.contextmanager
def held(data_dir: Path, caller: str) -> Iterator[bool]:
    """Hold the pager lock for `caller` (a fixed word) for the body; yields whether it was taken in time."""
    wait = WAIT_S
    deadline = time.monotonic() + wait
    mine = _MU.acquire(timeout=wait)
    fd: int | None = None
    locked = False
    try:
        if mine:
            try:
                fd = os.open(data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
            except OSError:
                fd = None
            while fd is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(_POLL_S)
        if not locked:
            log_event("pager_lock", level=logging.WARNING, outcome="timeout", caller=caller)
        yield locked
    finally:
        if fd is not None:
            if locked:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        if mine:
            _MU.release()
