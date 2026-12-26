"""Whether the owner's standing yes still stands, read from the audit chain and the kill folder.

It is a module of its own because the armed state (`control.arm_state`) asks it about an automatic arming, while
`standing.py`, which makes the yes and the arming, is built on `control`.

A yes stops counting at the first disarm, kill or kill_clear row after it. A kill set and cleared on the host leaves no
row and no file, only the folder's own time of last change: the yes keeps that time beside its record
(`control_mtime_ns`) and stands only while the folder's is exactly that one, and not later than the yes. So neither a
yes stamped by a fast clock nor a folder time set back makes a yes outlive a kill. A kill ends an automatic arming by the
same two traces (`killed_since`), whether or not its take was noted."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from quantdesk_api.models import AuditRow
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

if TYPE_CHECKING:
    from quantdesk_api.control import Look

KILLS: Final = ("kill", "kill_clear")  # either of these after an automatic arming ends it
STOPS: Final = ("disarm", *KILLS)  # any of these after a standing yes ends it
FOLDER_TIME: Final = "control_mtime_ns"  # beside the record in the yes's own audit row


def newest(s: Session, ref: str, *actions: str) -> AuditRow | None:
    q = select(AuditRow).where(AuditRow.account_ref == ref, AuditRow.action.in_(actions))
    return s.execute(q.order_by(AuditRow.seq.desc()).limit(1)).scalar_one_or_none()


def folder_time(state: AppState) -> int | None:
    """The kill folder's time of last change in nanoseconds; None when it cannot be read."""
    try:
        return state.runtime.control_dir.stat().st_mtime_ns
    except OSError:
        return None


def _folder_unchanged(state: AppState, g: AuditRow) -> bool:
    """The kill folder is as it was when `g` was given. A row that does not hold the folder's time cannot say so."""
    try:
        kept, given = json.loads(g.payload).get(FOLDER_TIME), dt.datetime.fromisoformat(g.ts)
    except (ValueError, AttributeError):
        return False
    seen = folder_time(state)
    return type(kept) is int and seen == kept and kept / 1e9 <= given.timestamp()


def stop_after(s: Session, g: AuditRow, ref: str) -> AuditRow | None:
    """The first disarm, kill or kill clear after the standing yes `g`: what ended it."""
    q = select(AuditRow).where(
        AuditRow.seq > g.seq,
        AuditRow.action.in_(STOPS),
        (AuditRow.account_ref == ref) | AuditRow.account_ref.is_(None),
    )
    return s.execute(q.order_by(AuditRow.seq).limit(1)).scalar_one_or_none()


def kill_row_after(s: Session, arm: AuditRow) -> bool:
    q = select(AuditRow.seq).where(AuditRow.seq > arm.seq, AuditRow.action.in_(KILLS)).limit(1)
    return s.execute(q).first() is not None


def stop_row_since(s: Session, first: Look, ref: str | None, *also: str) -> bool:
    """A stop of `ref` or of the whole desk, or one of the actions in `also`, came after `first`: its row follows the one
    seen then, or is dated after the request came (the database may answer that look late, with the stop already in
    it). With no `ref`: a stop of any account."""
    since = (AuditRow.seq > first.seq) | (AuditRow.ts > iso_utc(first.came))
    q = select(AuditRow.seq).where(since, AuditRow.action.in_((*STOPS, *also)))
    if ref is not None:
        q = q.where((AuditRow.account_ref == ref) | AuditRow.account_ref.is_(None))
    return s.execute(q.limit(1)).first() is not None


def given(s: Session, ref: str) -> AuditRow | None:
    """The standing yes for `ref` that no row has ended: neither a revoke nor a stop. Whether it counts is
    `standing_grant`, which looks at the kill folder too."""
    g = newest(s, ref, "standing_grant", "standing_revoke")
    return g if g is not None and g.action == "standing_grant" and stop_after(s, g, ref) is None else None


def killed_since(state: AppState, s: Session, arm: AuditRow, grant_seq: object) -> bool:
    """A kill was set or cleared after the automatic arming `arm`, made under the yes at `grant_seq`: by the api (its row
    comes after the arming) or on the host (the kill folder is not as it was at that yes). A yes that is not there
    cannot say, and counts as a kill."""
    if kill_row_after(s, arm):
        return True
    g = s.get(AuditRow, grant_seq) if type(grant_seq) is int else None
    return g is None or g.action != "standing_grant" or not _folder_unchanged(state, g)


def standing_grant(state: AppState, s: Session, ref: str) -> tuple[AuditRow | None, list[str]]:
    """The newest standing yes for `ref` and every reason it does not count (empty: it stands). None with `NO_GRANT`
    when there is none or the newest word is a revoke."""
    g = newest(s, ref, "standing_grant", "standing_revoke")
    if g is None or g.action != "standing_grant":
        return None, ["NO_GRANT"]
    codes: list[str] = []
    if stop_after(s, g, ref) is not None:
        codes.append("GRANT_STOPPED")
    if not _folder_unchanged(state, g):
        codes.append("KILL_SINCE_GRANT")
    return g, codes
