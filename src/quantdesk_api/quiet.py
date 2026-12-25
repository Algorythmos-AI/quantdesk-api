"""The owner's quiet hours (`QD_QUIET_HOURS`): in them no page of this api makes a sound.

A page may ring at night only for a trade that is open and cannot be protected or closed. The order service raises
those itself, on its own channels; nothing the api sends is one of them: not its own pages, not the engines' it relays,
not core's notice that a channel did not take a page. So there is no list here. In the hours every page still goes out
at once, on the same channels, with its own word (URGENT, ALERT, NOTICE), without sound. Outside them nothing changes.

There is no default. With no setting, or one that cannot be read, there are no quiet hours and every page is core's.

Only the request on the wire differs. The page keeps its priority, its latch, its 60 s marker, its spool and its loss,
and the engine gets the same answer (`PAGE_LOST` included). The hours are asked when a page is sent, not when it is
raised: one spooled in the night and sent in the morning goes as core sends it.

Core has no parameter for a channel of ours, so `on` replaces `post` on the objects of `Alerts.channels`; core delivers
every page through them, at once and from the spool (pinned by tests/unit/test_quiet_pages.py). A fault in the rule
before the request is with the client is core's own `post`, and a core the rule does not fit keeps its own `post` on every
channel: the page then rings. From the request on the page may be out, so any error is `retry`: never a second, loud one."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final
from zoneinfo import ZoneInfo

from quantdesk_core import pushover, telegram
from quantdesk_core.alerts import Alerts

from quantdesk_api.logs import log_event

Post = Callable[[dict[str, Any]], str]  # core's `Channel.post`: sent, retry, refused or blocked

_SETTING: Final = re.compile(
    r"((?:[01][0-9]|2[0-3]):[0-5][0-9])-((?:[01][0-9]|2[0-3]):[0-5][0-9]) ([A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+)",
    re.ASCII,
)
_LONGEST: Final = dt.timedelta(hours=12)  # longer is the day: start and end were swapped


@dataclass(frozen=True)
class QuietHours:
    """From `start` (in) to `end` (out) on the wall clock of `zone`, across midnight when `end` is the earlier."""

    start: dt.time
    end: dt.time
    zone: ZoneInfo

    @classmethod
    def parse(cls, text: str | None) -> QuietHours | None:
        """`HH:MM-HH:MM Area/City`, exactly: a zone with a slash (not `UTC`, `EST`), and at most twelve hours from start to
        end on the clock. Anything else is None: no quiet hours. Never raises."""
        m = _SETTING.fullmatch(text) if text else None
        if m is None:
            return None
        try:
            start, end, zone = dt.time.fromisoformat(m[1]), dt.time.fromisoformat(m[2]), ZoneInfo(m[3])
        except Exception:  # noqa: BLE001 — no such zone, or a name that is a folder or a path: no quiet hours
            return None
        span = dt.timedelta(hours=end.hour - start.hour, minutes=end.minute - start.minute) % dt.timedelta(days=1)
        return cls(start, end, zone) if dt.timedelta(0) < span <= _LONGEST else None

    def at(self, now: dt.datetime) -> bool:
        if now.tzinfo is None:
            raise ValueError("a time without a zone")
        t = now.astimezone(self.zone).time()
        if self.start < self.end:
            return self.start <= t < self.end
        return t >= self.start or t < self.end


def on(alerts: Alerts, setting: str | None, now: Callable[[], dt.datetime]) -> Alerts:
    """`alerts`, with the rule on its channels when `setting` is usable. Every `Alerts` of the shipped code is built
    inside this call. All or nothing, and never raises: a pager that rings, never an api without its pager."""
    hours = QuietHours.parse(setting)
    state, quiet_now = "unreadable" if setting else "unset", False
    if hours is not None:

        def quiet() -> bool:
            try:
                return hours.at(now())
            except Exception:  # noqa: BLE001 — not known: it rings
                return False

        state = "on" if _install(alerts, quiet) else "not_set"
        quiet_now = state == "on" and quiet()
    log_event("quiet_hours", state=state, quiet_now=quiet_now, role=alerts.owner)  # never the hours or the zone
    return alerts


def _install(alerts: Alerts, quiet: Callable[[], bool]) -> bool:
    done: list[Any] = []
    try:
        if dict(pushover.QUIET) != {"priority": -1}:
            raise ValueError("core's quiet form is another one")
        for ch in alerts.channels:
            rule = {"pushover": _pushover, "telegram": _telegram}[ch.name](ch, ch.post, quiet)
            vars(ch)["post"] = rule
            done.append(ch)
    except Exception:  # noqa: BLE001 — a core the rule does not fit
        for ch in done:
            vars(ch).pop("post", None)
        return False
    return True


def _copy(msg: dict[str, Any]) -> dict[str, Any]:
    """`msg` at priority 1, which core sends with `disable_notification`. Core's word for that priority comes first,
    so the page's own goes into the title."""
    word = telegram.LABELS[int(msg["priority"])]
    return {**msg, "priority": 1, "title": f"{word}, sent without sound: {msg['title']}"}


def _form(msg: dict[str, Any]) -> bytes:
    """Core's form with core's quiet parameters (priority -1: no sound, no vibration, nothing repeated)."""
    return pushover.form_of(msg["title"], msg["message"], int(msg["priority"]), pushover.QUIET)


def _telegram(_ch: Any, core: Post, quiet: Callable[[], bool]) -> Post:
    if not callable(core):
        raise TypeError("no post")

    def post(msg: dict[str, Any]) -> str:
        if not quiet():
            return core(msg)
        try:
            out = msg if int(msg["priority"]) <= telegram.SILENT_AT_OR_BELOW else _copy(msg)
        except Exception:  # noqa: BLE001 — no copy could be made: as core sends it
            return core(msg)
        return core(out)

    return post


def _pushover(ch: Any, core: Post, quiet: Callable[[], bool]) -> Post:
    url = pushover.url_of(ch.server, pushover.MESSAGES_PATH)
    if not callable(core) or not callable(ch.client.post):
        raise TypeError("no post")

    def post(msg: dict[str, Any]) -> str:
        if not quiet():
            return core(msg)
        try:
            if "pushover" not in dict(pushover.PRIORITY_TABLE[int(msg["priority"])]):
                return core(msg)  # core refuses a priority that does not go to Pushover
            form = _form(msg)
        except Exception:  # noqa: BLE001 — a fault of ours before anything went out: as core sends it
            return core(msg)
        try:
            r = ch.client.post(url, content=form, headers={"content-type": "application/x-www-form-urlencoded"})
            return pushover.classify(r)
        except Exception:  # noqa: BLE001 — it may be out: spooled as core does, and never sent again to ring
            return "retry"

    return post
