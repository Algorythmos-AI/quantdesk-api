"""The periodic flush of the api's pager spools (plan item A7).

Core retries a spooled page only when the next page is sent. The api pages rarely (relayed engine pages, its two jobs),
so a page spooled while Telegram or Pushover was down could wait for hours. This thread calls core's
`Alerts.flush_and_check()` every `TICK_S` (30 s), off the event loop: spooled pages are retried as soon as their channel
is back, and a priority-5 page sent on no channel in time is found within a tick of its deadline.

  * Each round uses the api's one `Alerts` (`alerts_relay.alerts_for`, role `api`, core 0.3.1 `owner`), the same
    instance the relay's requests page with. A relayed page's marker is then this instance's own: the thread claims it
    60 s after the page, within a round (60-90 s). A job's marker (`api-jobs`) is another instance's, claimed only at
    120 s (60 s, then `P5_FALLBACK_GRACE_S`). The engine was answered 503 at request time either way.
  * A loss (`PageLostError`) is logged as the fixed word `page_lost` at ERROR, with no page text, and never raised: the
    thread outlives it. Core raises each lost page once (it claims the page's marker on disk; another instance's leaves
    a tombstone for the raising one), so the loss of a relayed page whose engine was already answered 503 is logged here,
    normally, and not answered to a later caller. The round never passes `exiting=True`: it raises no page of its own.
  * Any other fault in a tick is logged with its class only and the next tick runs. A pager that cannot be built (a
    bad Telegram pair) logs `pager_unavailable` when it starts and `pager_available` when it ends; the relay answers
    503 for the same reason.
  * One flusher thread per data folder, by an advisory file lock held for the thread's life (`alerts-flush.lock`), the
    desk watch's shape. Each round also takes the pager lock (`pager_lock`, `alerts-pager.lock`) that the relay and
    the jobs take around their sends, so a spooled page is not posted by two of them at once; that lock is waited for
    at most 3 s, after which the caller goes on and a duplicate is possible.
  * Started by `serve` alone, from the app's startup to its shutdown; `stop` is a bounded join.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Final

from quantdesk_core.alerts import Alerts, PageLostError

from quantdesk_api import page_lost, pager_lock
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.state import AppState

TICK_S: Final = 30.0
# A tick is at most one send per spooled page and channel, each phase bounded at 5 s by core; shutdown waits this long
# and goes on (the thread is a daemon and ends with the process).
JOIN_S: Final = 15.0
LOCK_FILE: Final = "alerts-flush.lock"
THREAD_NAME: Final = "qd-alerts-flush"
_monotonic: Callable[[], float] = time.monotonic  # the tick schedule's clock (tests move it)


class AlertsFlush:
    """Flushes every `tick_s` in its own thread. `tick()` is one round, for tests and the thread. `alerts` gives the
    `Alerts` for a round: in `serve`, the api's one `api` instance, shared with the relay (`alerts_relay.alerts_for`)."""

    def __init__(self, state: AppState, alerts: Callable[[], Alerts], tick_s: float = TICK_S) -> None:
        self.state, self.alerts, self.tick_s = state, alerts, tick_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock_fd: int | None = None
        self._lock_logged = False
        self._pager_ok: bool | None = None

    # -- one round

    def tick(self) -> str:
        """Flush once, under the pager lock. Returns `ok`, `page_lost` or `pager_unavailable`. A pager that cannot be
        built is logged when that starts (ERROR) and when it ends, not every round."""
        try:
            alerts = self.alerts()
        except ApiError:
            page_lost.unrecorded()  # this process retries a loss it could not write, pager or not
            if self._pager_ok is not False:
                log_event("alerts_flush", level=logging.ERROR, outcome="pager_unavailable")
            self._pager_ok = False
            return "pager_unavailable"
        if self._pager_ok is False:
            log_event("alerts_flush", outcome="pager_available")
        self._pager_ok = True
        try:
            with pager_lock.held(self.state.runtime.data_dir, "flush"):
                alerts.flush_and_check()
        except PageLostError:
            log_event("alerts_flush", level=logging.ERROR, outcome="page_lost", code="PAGE_LOST")
            page_lost.record(self.state.runtime.data_dir, self.state.now(), "flush")
            return "page_lost"
        return "ok"

    # -- the thread

    def _own_lock(self) -> bool:
        """One flusher per data folder: a second process keeps trying each tick and flushes once it holds the lock."""
        if self._lock_fd is not None:
            return True
        fd = os.open(self.state.runtime.data_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            if not self._lock_logged:
                log_event("alerts_flush", outcome="not_leader", level=logging.WARNING)
                self._lock_logged = True
            return False
        self._lock_fd = fd
        return True

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def _run(self) -> None:
        due = _monotonic()
        while not self._stop.is_set():
            try:
                if self._own_lock():
                    self.tick()
            except Exception as e:  # noqa: BLE001 — the thread must outlive any one tick
                log_event("alerts_flush_error", level=logging.ERROR, error=type(e).__name__)
            due += self.tick_s
            due = max(due, _monotonic())  # a long tick does not cause a burst of catch-up ticks
            self._stop.wait(max(due - _monotonic(), 0.0))
        self._release_lock()

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("the alerts flush is already started")
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        self._thread.start()
        log_event("alerts_flush", outcome="started")

    def stop(self, timeout: float = JOIN_S) -> bool:
        """Ask the thread to end and wait at most `timeout`. True when it ended."""
        self._stop.set()
        if self._thread is None:
            return True
        self._thread.join(timeout)
        ended = not self._thread.is_alive()
        log_event("alerts_flush", outcome="stopped" if ended else "stop_timeout")
        return ended
