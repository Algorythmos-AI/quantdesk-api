"""The owner's standing yes for the paper account, and what it allows.

grant     the owner (Access) and a step-up code, exactly as an arming is protected; a machine key is refused first.
          One audit row with the account, the limits and the hash of the six figures. It arms nothing. A new one
          while one stands is accepted: the newest counts, and its time is what "switched on again" is read from.
revoke    the signed-in owner (Access) and nothing more: off is easier than on, so no step-up code is asked for or
          looked at. Accepted and audited (one row) whether or not anything was granted; the answer says which. With
          no account named it ends every standing yes there is, one row each. A
          machine key is refused first. A disarm or a kill, which need no code either, also stop a standing yes; so
          does a kill whose file could not be written (`kill`), by a disarm in the same request.

auto_arm  one machine key scope, no owner. The request carries no limit: account, New York day and the hash of the
          figures the host holds. It is answered inside 09:48 to 09:55 New York only; outside, it is refused and the
          night's one attempt is not used. Inside, the api reads for itself, in this order:
            1. tonight's decision, `<New York date>.json` in the decisions folder (the date is the api's own): it
               must be there and readable, of the known schema, for this day, at most 15 minutes old and not from
               the future, `green`, with exactly the twenty-one items and each exactly true, and name the session and,
               in `account_ref`, the request's own account;
            2. its own calendar: a session today, and the same close and kind as the decision names;
               The arming ends at that close (13:00 New York on a half day). A close later than 16:00 New York
               is refused like one that cannot be read, never shortened;
            3. under the audit chain's lock, its own state: no attempt yet tonight, no kill, not armed, a standing
               yes that still stands (no disarm, kill or kill clear after it, the kill folder unchanged since, the
               chain intact from it), whose figures are the request's and the decision's and within the ceilings.
          The clock is read again once the lock is held: a request that waited out of its window, or whose decision
          grew too old meanwhile, is refused as if it were asked then, and the arming is issued at that time. The
          policy file is read again too: unless it still says what this process loaded, nothing is armed
          (`SETTINGS_CHANGED`), and its new values count only after a restart.
          ONE attempt row is written with every reason found, or with none and the arm row beside it, in one
          transaction. An attempt, refused or not, is the night's only one: a second request, a replay or a lost
          answer never arms again, and neither does a clock that went on and came back. An attempt that cannot be
          read, or is dated ahead, shuts the nights with a code of its own until the owner gives a new yes after it.

arm_taken the order service's word on the arming (`POST /ingest/arm_taken`, scope word `arm_taken`): taken, or refused
          and why. It names the arming as it was served: the account, the day and the record's `issued_at`. A
          take at or after 09:59 New York, and any report about an arming the api no longer lets stand, is answered
          422 and leaves no row (`ingest._store_arm_taken`). Until 09:59 New York the arming is served as armed and
          the night is `pending`; but while no take is noted, only as long as the very yes it was made under stands and no
          kill is in force (`control.arm_state`): after that no arm record is served and no take is noted, a new yes
          does not bring it back, and its `auto_withdrawn` row is written at 09:59 as for any other. An arming whose
          take was noted is not ended by a revoke, which stops later nights only. A kill ends tonight's, take noted or
          not: from it on no arm record is served, also after its clear, and no row beside the kill's own says so.
          A "taken" report before 09:59 keeps it to the session's close, or until a kill, or until the order service
          lets it go. A refusal withdraws it at once, at any
          time up to the close and after a noted take too, and silence withdraws it at 09:59:
          `/control/state` then serves no arm record, the owner's own arm is not blocked and the standing yes stands.
          A withdrawal is read from the chain and the clock
          (`control.auto_take`), so it holds whether or not anything could be written; its record is one
          `auto_withdrawn` row, never a `disarm`, written by the first of: the refusal's own transaction, a read of
          `/control/state`, the next arming request.

`/control/state` carries `auto`: whether a standing yes stands, since when, for which figures and their hash, and
whether they are the ones the server holds (`figures_match`, from the host's newest readable decision, whose time is
`figures_checked_at`, and the policy file); tonight's
`night` (`attempted`, `refused`, `armed`, `taken`, and `judged` from 09:59 New York on); `attempt_code`, why the night is
shut without a readable attempt of its own (`ATTEMPT_UNREADABLE`, `ATTEMPT_AHEAD`), or null; and the `outcome`, one of
`pending`, `taken`, `did_not_arm`. A night whose take was noted and that the order service let go afterwards stays `taken`,
with `night.armed` false; it is `did_not_arm` when the refusal says the take was never confirmed (`AUTO_UNCONFIRMED`).
`switch` is the whole in one word for the owner (`suspended.py`): `off`, `on`,
`suspended` as the order service last reported its own marker, or `not_known` without a fresh report.

A standing yes stops counting at the first disarm, kill or kill_clear row after it, and at any change of the kill
folder after it: a kill cleared on the host leaves no file and no audit row, only the folder's own time of last change,
which the yes keeps beside its record (`standing_yes.py`).

`paper` is a literal on this path. The request models have no other word for the environment, the record is written
with the one constant `control.AUTO_ENV`, and an api whose own account is not the paper one refuses (`AUTO_NOT_PAPER`).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import Field
from quantdesk_core.clock import ET, parse_ts, to_utc_iso
from quantdesk_core.errors import FailClosedError
from quantdesk_core.ids import canonical_json
from quantdesk_core.safety import ArmingError, ArmingRecord
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quantdesk_api import audit, contracts, control, desk, suspended
from quantdesk_api.config import ACCOUNT_REF_FIELD, read_regular, same_on_disk
from quantdesk_api.db import lock, try_lock
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.models import AuditRow
from quantdesk_api.security import Owner
from quantdesk_api.standing_yes import FOLDER_TIME, given, newest, standing_grant, stop_after
from quantdesk_api.state import AppState

ACTOR: Final = control.AUTO_ACTOR
FIGURES: Final = ("budgets", "per_trade_max_loss_usd", "per_day_max_loss_usd", "per_week_max_loss_usd",
                  "max_positions", "max_gross_usd")  # fmt: skip
GRANT_SCHEMA: Final = "quantdesk-api/standing_grant@1"
REVOKE_SCHEMA: Final = "quantdesk-api/standing_revoke@1"
WINDOW_FROM_ET: Final = dt.time(9, 48)
WINDOW_UNTIL_ET: Final = dt.time(9, 55)
LATEST_END_ET: Final = dt.time(16, 0)
DECISION_SCHEMA: Final = "quantdesk-infra/arm-decision@1"
DECISION_MAX_AGE: Final = dt.timedelta(minutes=15)
DECISION_MAX_BYTES: Final = 256_000
ATTEMPTS_BACK: Final = 30  # how many of the newest attempts are looked through for one of the night asked for
DECISIONS_BACK: Final = 10  # how many of the newest decisions the state looks through for one that can be read
# Exactly these, never one more or one less: a host from before an item was added measures nothing of it, and arms nothing.
ITEMS: Final = ("session_today", "previous_reconcile_ok", "last_score_ok", "no_reconcile_block", "no_latch", "no_kill",
                "no_off_file", "not_suspended", "pager_passed_today", "gateway_ready", "reconcile_clean", "bot_running",
                "arm_window_check_passed", "pipeline_check_passed", "account_flat", "no_working_order",
                "figures_match", "images_approved", "deploy_lock_free", "disk_ok", "clock_ok")  # fmt: skip
STILL_THERE: Final = {
    "STANDING_YES_NOT_ENDED": "the standing yes still stands, or could not be read: Disarm ends it, once accepted",
    "ARMING_NOT_ENDED": "the arming still stands, or could not be read: Disarm ends it, once accepted",
}
_SHA: Final = re.compile(r"[0-9a-f]{64}", re.ASCII)
_DECISION_NAME: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", re.ASCII)  # never the `.confirm.json` beside it


class GrantRequest(control.LimitsIn):
    env: Literal["paper"]  # no other word is accepted, whatever the api's own account is


class RevokeRequest(control._Req):
    account_ref: str | None = Field(default=None, pattern=ACCOUNT_REF_FIELD)  # none named: every standing yes there is


class AutoArmRequest(control._Req):
    """What the nightly request may say. No limit, no environment, no time: those are the grant's and the api's."""

    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)
    ny_date: dt.date
    figures_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def figures_hash(limits: Mapping[str, Any]) -> str:
    """sha256 of the six figures in core's one spelling (sorted keys, no spaces, an integral amount as an integer):
    what the host computes from the owner's own file, so the two can be compared without the figures leaving it."""
    return hashlib.sha256(canonical_json({k: limits[k] for k in FIGURES}).encode("utf-8")).hexdigest()


def arm_record(ref: str, figures: Mapping[str, Any], issued: dt.datetime, ends: dt.datetime) -> dict[str, Any]:
    """The control contract's `arm` record of an automatic arming. It takes no environment: the record says `paper`
    by construction, so core refuses it on any account that is not the paper one."""
    return {
        "schema": "quantdesk/control@1",
        "type": "arm",
        "account_ref": ref,
        "env": control.AUTO_ENV,
        **{k: figures[k] for k in FIGURES},
        "issued_at": to_utc_iso(issued),
        "expires_at": to_utc_iso(ends),
        "actor": ACTOR,
    }


def record_codes(rec: Mapping[str, Any]) -> list[str]:
    """Why the control contract or core's own reading refuses `rec` as an arming; empty when neither does."""
    try:
        if contracts.errors("control", dict(rec)):
            raise ArmingError("ARM_INVALID")
        ArmingRecord.from_dict(rec)
    except ArmingError as e:
        return list(e.codes)
    return []


def _refuse(s: Session, now: dt.datetime, owner: Owner, codes: list[str], ref: str) -> ApiError:
    audit.append(s, now=now, actor=owner.actor, action="grant_refused", payload={"codes": codes}, account_ref=ref)
    s.commit()
    log_event("control", outcome="refused", action="standing_grant", codes=codes)
    return ApiError(422, "GRANT_REFUSED", *codes)


def grant(state: AppState, s: Session, owner: Owner, req: GrantRequest, code: str | None) -> dict[str, Any]:
    first = control.first_look(state, s)  # before the kill files: a kill set and cleared from here on changes its time
    now = state.now()
    counter = control._verify_step_up(state, s, owner, code, req.account_ref, now)
    cfg = state.config
    codes = control.limit_codes(cfg, req)
    if not control.auto_env(cfg):
        codes.append("AUTO_NOT_PAPER")
    if first.folder is None or control.any_kill(state):  # a folder that cannot be read is a kill
        codes.append("KILL_IN_FORCE")
    figures = {k: v for k, v in req.model_dump(mode="json").items() if k in FIGURES}
    if not codes:  # figures that could never arm (core's own rules) are refused now, not on some later night
        day = now.astimezone(ET).date()
        opens, ends = (dt.datetime.combine(day, t, tzinfo=ET) for t in (WINDOW_FROM_ET, LATEST_END_ET))
        if ends - opens > dt.timedelta(hours=cfg.ceilings.max_arm_hours):  # no full day could be armed under it
            codes.append("ARM_TOO_LONG")
        trial = arm_record(req.account_ref, figures, opens, ends)
        codes += record_codes(trial)
    if codes:
        raise _refuse(s, now, owner, sorted(set(codes)), req.account_ref)
    rec: dict[str, Any] = {
        "schema": GRANT_SCHEMA,
        "type": "standing_grant",
        "account_ref": req.account_ref,
        "env": control.AUTO_ENV,
        **figures,
        "figures_sha256": figures_hash(figures),
        "actor": owner.actor,
        "ts": to_utc_iso(now),
    }
    # The code is consumed and the row written in ONE transaction: a failure leaves neither.
    if not control._consume_step_up(s, counter, now):
        s.rollback()
        raise control._refuse(s, now, owner, "step_up_failed", ["STEP_UP_REUSED"], 403, req.account_ref)
    lock(s, "audit")  # then look again: he may have stopped or revoked since the first look
    if control.stopped_since(state, s, req.account_ref, first, "standing_revoke"):
        s.rollback()  # the code is not spent
        raise _refuse(s, now, owner, [control.STOPPED_SINCE], req.account_ref)
    try:
        # the folder's time is for the api's own use beside the record, not part of what the owner said
        payload = {"record": rec, "via": "access", FOLDER_TIME: first.folder}
        row = audit.append(
            s, now=now, actor=owner.actor, action="standing_grant", payload=payload, account_ref=req.account_ref
        )
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        log_event("control", outcome="standing_grant_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome="standing_grant", audit_seq=row.seq)
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}


def _granted_refs(s: Session) -> list[str]:
    """Every account whose newest word is a standing yes, one this api no longer serves included."""
    refs = s.execute(select(AuditRow.account_ref).where(AuditRow.action == "standing_grant").distinct()).scalars()
    found = ((ref, newest(s, ref, "standing_grant", "standing_revoke")) for ref in refs if ref is not None)
    return sorted(ref for ref, row in found if row is not None and row.action == "standing_grant")


def revoke(state: AppState, s: Session, owner: Owner, req: RevokeRequest) -> dict[str, Any]:
    """The owner's word that the standing yes is over. Off is easier than on: the signed-in owner is enough, no code is
    asked for or looked at, and it is accepted and audited whether or not anything was granted (`was_granted`). With no
    account named it ends every standing yes there is, one row each, all or none; the answer is the api's own account's."""
    now, own = state.now(), state.config.account_refs[0]
    if req.account_ref is not None and req.account_ref not in state.config.account_refs:
        raise ApiError(422, "UNKNOWN_ACCOUNT_REF")
    lock(s, "audit")  # before the first read: a yes given at the same moment is either ended here or comes after
    granted = _granted_refs(s)
    ours = req.account_ref or own
    refs = [ours] if req.account_ref is not None else [*(ref for ref in granted if ref != own), own]
    try:
        for ref in refs:  # the api's own account last: its row is the answer
            rec: dict[str, Any] = {
                "schema": REVOKE_SCHEMA,
                "type": "standing_revoke",
                "account_ref": ref,
                "actor": owner.actor,
                "ts": to_utc_iso(now),
            }
            row = audit.append(
                s, now=now, actor=owner.actor, action="standing_revoke", payload={"record": rec, "via": "access"},
                account_ref=ref,
            )  # fmt: skip
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        log_event("control", outcome="standing_revoke_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome="standing_revoke", audit_seq=row.seq, accounts=len(refs))
    return {
        "record": rec,
        "audit": {"seq": row.seq, "hash": row.hash},
        "was_granted": not set(refs).isdisjoint(granted),
    }


def kill(state: AppState, s: Session, owner: Owner, req: control.KillRequest) -> dict[str, Any]:
    """The owner's kill (`control.kill`). When its file could not be written he pressed Stop all the same, and nothing may
    go on because a disk is full: the api disarms in the same request, as his Disarm would, and that ends the standing yes
    too. The answer is still the kill's failure, with which kill is in force and what became of the
    yes and of the arming."""
    try:
        return control.kill(state, s, owner, req)
    except ApiError as e:
        if e.code != control.KILL_NOT_WRITTEN:
            raise
        codes = _disarm_instead(state, s, owner)
        said = [text for code, text in STILL_THERE.items() if code in codes]
        raise ApiError(e.status, e.code, e.code, control.kill_there(state, req.engine), *codes, errors=said) from e


def _accounts(state: AppState, s: Session) -> list[str]:
    """The api's own accounts, and every one with a standing yes that no revoke has ended."""
    return sorted({*state.config.account_refs, *_granted_refs(s)})


def _disarm_instead(state: AppState, s: Session, owner: Owner) -> list[str]:
    """One `disarm` row for each of the api's own accounts, also with nothing armed (an arm or a yes still on its way is
    refused behind it, `control.stopped_since`), and for any other with a standing yes or an arming in force: all or none.
    Returns the codes that say what became of the yes and of the arming, read from the state afterwards and never
    concluded from the row. Never raises."""
    yes: list[str] | None = None
    arming: list[str] | None = None
    try:
        lock(s, "audit")  # before the first read: an arming made at the same moment is ended here, or refused after
        now = state.now()
        refs = _accounts(state, s)
        yes = [ref for ref in refs if given(s, ref) is not None]
        arming = [ref for ref in refs if control.in_force_by_the_rows(s, ref, now)]
        for ref in sorted({*state.config.account_refs, *yes, *arming}):
            control.disarm_row(s, owner, ref, now, control.KILL_NOT_WRITTEN)
        s.commit()
    except Exception:  # noqa: BLE001 — the kill has failed already: whatever it is, the answer must say what still stands
        with contextlib.suppress(SQLAlchemyError):
            s.rollback()
        log_event("control", outcome="not_disarmed_after_failed_kill", level=logging.CRITICAL)
    after = state.now()
    return [
        *_became(
            state, s, "STANDING_YES", yes,
            lambda ref: given(s, ref) is not None,
            lambda ref: not standing_grant(state, s, ref)[1],
        ),
        *_became(
            state, s, "ARMING", arming,
            lambda ref: control.in_force_by_the_rows(s, ref, after),
            lambda ref: bool(control.arm_state(state, s, ref, after)["armed"]),
        ),
    ]  # fmt: skip


def _became(
    state: AppState,
    s: Session,
    what: str,
    was: list[str] | None,
    by_the_rows: Callable[[str], bool],
    stands: Callable[[str], bool],
) -> list[str]:
    """What became of the yes, or of the arming, in one code. `was`: the accounts that had one, None when that could not
    be read; silent only when it is known that there was none. While no row has ended it, a kill folder that cannot be
    read ends nothing: it only hides what is automatic until it can be read again."""
    if was == []:
        return []
    try:
        refs = _accounts(state, s)
        there = [ref for ref in refs if by_the_rows(ref)]
        left = any(stands(ref) for ref in refs) or (bool(there) and control.kill_folder_unreadable(state))
    except Exception:  # noqa: BLE001 — not read is not ended
        with contextlib.suppress(SQLAlchemyError):
            s.rollback()
        return [f"{what}_NOT_ENDED"]
    if left:
        return [f"{what}_NOT_ENDED"]
    return [f"{what}_ENDED"] if was or there else []


# ---- the night's decision, read by the api itself ------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """What the request needs of a decision file that could be read. Whether it allows an arming is in the codes."""

    sha256: str  # of the file as read: the audit row names the very file the arming stood on
    figures_sha256: str | None  # None: the file holds no hash
    close: dt.datetime | None  # the session close it names; None: it names no session the api can read
    half: bool
    ts: dt.datetime | None  # when it was decided


class _RepeatedKeyError(Exception):
    """A key twice in one object: `json.loads` would keep the last one silently."""


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _RepeatedKeyError
        out[k] = v
    return out


def _instant(value: object) -> dt.datetime | None:
    """An ISO time with an offset, as an aware UTC time; None for anything else, one that UTC or New York time cannot
    hold (the first and last hours of the calendar) included."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        t = parse_ts(value).astimezone(dt.UTC)
        t.astimezone(ET)
    except (FailClosedError, OverflowError, ValueError):
        return None
    return t


def _decision_file(folder: Path, day: dt.date) -> tuple[bytes, dict[str, Any]] | None:
    """The bytes and the document of the decision named for `day`; None when there is none of the known schema that can
    be read. A link is not followed."""
    raw = read_regular(folder / f"{day.isoformat()}.json", DECISION_MAX_BYTES, os.O_NOFOLLOW)
    if raw is None:
        return None
    try:
        doc = json.loads(raw, object_pairs_hook=_no_repeats)
    except (ValueError, RecursionError, _RepeatedKeyError):
        return None
    if not isinstance(doc, dict) or doc.get("schema") != DECISION_SCHEMA:
        return None
    return raw, doc


def server_figures(folder: Path, now: dt.datetime) -> tuple[str | None, dt.datetime] | None:
    """(the hash of the figures the host holds, when it said so) from the newest night decision that can be read, red
    or green, tonight's or an earlier night's; the hash is None when that decision holds none. None when no decision
    can be read. For the owner's page only: an arming is held to tonight's decision (`read_decision`)."""
    today = now.astimezone(ET).date()
    try:
        names = sorted((p.name for p in folder.iterdir() if _DECISION_NAME.fullmatch(p.name)), reverse=True)
    except OSError:
        return None
    tried = 0
    for name in names:
        try:
            day = dt.date.fromisoformat(name.removesuffix(".json"))
        except ValueError:
            continue
        if day > today:
            continue
        if tried == DECISIONS_BACK:
            break
        tried += 1
        found = _decision_file(folder, day)
        if found is None:
            continue
        doc = found[1]
        ts, sha = _instant(doc.get("ts")), doc.get("figures_sha256")
        if doc.get("ny_date") == day.isoformat() and ts is not None and ts <= now:
            return (sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None), ts
    return None


def _fresh(ts: dt.datetime | None, now: dt.datetime) -> bool:
    return ts is not None and dt.timedelta(0) <= now - ts <= DECISION_MAX_AGE


def read_decision(folder: Path, day: dt.date, now: dt.datetime, ref: str) -> tuple[Decision | None, list[str]]:
    """Tonight's decision and every reason it does not allow an arming of `ref` (empty: it does). The file is found by
    `day`, the api's own New York date, never by anything a request says."""
    found = _decision_file(folder, day)
    if found is None:
        return None, ["NO_DECISION"]
    raw, doc = found
    codes: list[str] = []
    if doc.get("ny_date") != day.isoformat():
        codes.append("DECISION_NOT_TODAY")
    if doc.get("account_ref") != ref:  # absent, not a string, or another account's
        codes.append("DECISION_ACCOUNT_DIFFERS")
    ts = _instant(doc.get("ts"))
    if not _fresh(ts, now):
        codes.append("DECISION_STALE")
    items = doc.get("items")
    green = (
        doc.get("green") is True
        and doc.get("red") == []
        and isinstance(items, dict)
        and set(items) == set(ITEMS)
        and all(v is True for v in items.values())
    )
    kind, close = doc.get("session_kind"), _instant(doc.get("session_close"))
    if isinstance(kind, str) and kind in ("full", "half") and close is not None:
        latest = dt.datetime.combine(day, LATEST_END_ET, tzinfo=ET)
        if close.astimezone(ET).date() != day or close <= now or close > latest:
            close = None  # another day's, already past, or later than any arming may end: refused, never shortened
    else:
        close = None
    if not green or close is None:
        codes.append("DECISION_RED")
    sha = doc.get("figures_sha256")
    figures = sha if isinstance(sha, str) and _SHA.fullmatch(sha) else None
    if figures is None:
        codes.append("DECISION_FIGURES_DIFFER")
    return Decision(hashlib.sha256(raw).hexdigest(), figures, close, kind == "half", ts), codes


def session_today(state: AppState, day: dt.date) -> tuple[dt.datetime | None, bool, list[str]]:
    """(close, half day, reasons) of `day` in the api's own calendar. A calendar that cannot say is a refusal in its
    own words; a day without a session is `NO_SESSION_TODAY`."""
    try:
        row = desk.calendar(state, day.isoformat(), day.isoformat())["days"][0]
        opened, close, half = row["open"], _instant(row["close"]), row["half_day"]
    except ApiError as e:
        return None, False, list(e.codes)
    except (KeyError, IndexError, TypeError):
        return None, False, ["CALENDAR_UNAVAILABLE"]
    if opened is None or close is None:
        return None, False, ["NO_SESSION_TODAY"]
    return close, half is True, []


# ---- the standing yes, as it stands now ----------------------------------------------------------------------------


def ended_by(s: Session, ref: str) -> dict[str, Any] | None:
    """The stop that ended the newest standing yes, from its audit row; None when no row did: the owner withdrew it,
    never gave one, or a kill was set or cleared on the host, which leaves no row here."""
    g = newest(s, ref, "standing_grant", "standing_revoke")
    row = stop_after(s, g, ref) if g is not None and g.action == "standing_grant" else None
    if row is None:
        return None
    try:
        reason = json.loads(row.payload)["record"]["reason_code"]
    except (ValueError, KeyError, TypeError):
        reason = None
    return {"action": row.action, "reason": reason if isinstance(reason, str) else None, "ts": row.ts}


def _held(g: AuditRow, ref: str) -> tuple[GrantRequest, str] | None:
    """The limits a standing row holds, read through the same model a grant is made with, and its hash; None when the
    row is not such a grant for `ref` (any environment but the literal is refused by the model)."""
    try:
        rec = json.loads(g.payload)["record"]
        held = GrantRequest.model_validate({k: rec[k] for k in ("account_ref", "env", *FIGURES)})
        sha = rec["figures_sha256"]
    except (ValueError, KeyError, TypeError):
        return None
    if held.account_ref != ref or not isinstance(sha, str):
        return None
    return held, sha


def _figures(limits: GrantRequest) -> dict[str, Any]:
    """The six figures of a standing yes as an arming's record carries them."""
    return {k: v for k, v in limits.model_dump(mode="json").items() if k in FIGURES}


def figures_match(state: AppState, limits: GrantRequest, sha: str, server: str | None) -> bool | None:
    """Whether the figures of a standing yes are the ones the server holds: `server`, the hash the host wrote in its
    newest readable decision, is the yes's own, and the policy file still allows the figures. False when either is not
    so, when the policy file is no longer the one this process loaded (an arming would be refused, `SETTINGS_CHANGED`),
    or when the stored figures no longer give the stored hash; None when the hash of the yes or the host's word is
    missing or cannot be read."""
    if not same_on_disk(state.runtime.config_path, state.config):
        return False
    if not _SHA.fullmatch(sha):
        return None
    if figures_hash(_figures(limits)) != sha or control.limit_codes(state.config, limits):
        return False
    return None if server is None else server == sha


# ---- the one request a night ---------------------------------------------------------------------------------------


def _append(s: Session, now: dt.datetime, action: str, ref: str | None, payload: dict[str, Any]) -> AuditRow:
    try:
        return audit.append(s, now=now, actor=ACTOR, action=action, payload=payload, account_ref=ref)
    except audit.AuditError as e:
        s.rollback()
        log_event("control", outcome=f"{action}_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e


def _turned_away(
    s: Session, now: dt.datetime, key_id: str, ref: str | None, codes: list[str], status: int = 422
) -> ApiError:
    """A refusal that is not the night's attempt: a row of its own kind, and the night stays open."""
    _append(s, now, "auto_refused", ref, {"codes": codes, "via": key_id})
    s.commit()
    log_event("control", outcome="refused", action="auto_arm", codes=codes, attempt=False)
    return ApiError(status, "ALREADY_ATTEMPTED" if status == 409 else "ARM_REFUSED", *codes)


def _attempts(s: Session, ref: str) -> list[tuple[AuditRow, dt.date | None]]:
    """The newest attempts, newest first, each with its night; None for a row that cannot be read."""
    q = select(AuditRow).where(AuditRow.account_ref == ref, AuditRow.action == "auto_attempt")
    out: list[tuple[AuditRow, dt.date | None]] = []
    for row in s.execute(q.order_by(AuditRow.seq.desc()).limit(ATTEMPTS_BACK)).scalars():
        try:
            out.append((row, dt.date.fromisoformat(json.loads(row.payload)["ny_date"])))
        except (ValueError, KeyError, TypeError):
            out.append((row, None))
    return out


@dataclass(frozen=True)
class Tried:
    """What the newest attempts say of one night. `row`: its own attempt, or one that cannot be read and so may be."""

    row: AuditRow | None = None
    code: str | None = None  # why the night is shut without a readable attempt of its own

    @property
    def shut(self) -> bool:
        return self.row is not None or self.code is not None


def tried(state: AppState, s: Session, ref: str, day: dt.date) -> Tried:
    """An attempt for `day` that can be read always counts. So does one that cannot be read (`ATTEMPT_UNREADABLE`: it
    may be `day`'s) or is for a later day (`ATTEMPT_AHEAD`: a clock that went on and came back opens no night again),
    but only until the owner gives a new yes after it: rows older than the yes in force that are either count no more."""
    found = _attempts(s, ref)
    own = next((row for row, night in found if night == day), None)
    if own is not None or not found:
        return Tried(own)
    g, why = standing_grant(state, s, ref)
    since = g.seq if g is not None and not why else 0
    for row, night in found:
        if row.seq < since:
            break
        if night is None:
            return Tried(row, "ATTEMPT_UNREADABLE")
        if night > day:
            return Tried(None, "ATTEMPT_AHEAD")
    return Tried()


# ---- after the arming: the withdrawal's record, and what the night came to ----------------------------------------


def _automatic(s: Session, ref: str) -> AuditRow | None:
    """The newest automatic arming of `ref`, whatever the owner did after it."""
    q = select(AuditRow).where(AuditRow.account_ref == ref, AuditRow.action == "arm", AuditRow.actor == ACTOR)
    return s.execute(q.order_by(AuditRow.seq.desc()).limit(1)).scalar_one_or_none()


def _unrecorded(state: AppState, s: Session, now: dt.datetime) -> list[control.Take]:
    out = []
    for ref in state.config.account_refs:
        row = _automatic(s, ref)
        take = control.auto_take(s, row, now) if row is not None else None
        if take is not None and take.withdrawn and not take.recorded:
            out.append(take)
    return out


def record_withdrawals(state: AppState, s: Session, now: dt.datetime) -> None:
    """One `auto_withdrawn` row for a withdrawn automatic arming that has none yet, inside the caller's transaction
    and under the audit chain's lock, which the caller holds."""
    for take in _unrecorded(state, s, now):
        payload = {"arm_seq": take.arm_seq, "ny_date": take.ny_date, "codes": [take.reason],
                   "withdrawn_at": to_utc_iso(take.at) if take.at is not None else None}  # fmt: skip
        ref = s.get_one(AuditRow, take.arm_seq).account_ref
        audit.append(s, now=now, actor=ACTOR, action="auto_withdrawn", payload=payload, account_ref=ref)


def settle(state: AppState, s: Session, now: dt.datetime) -> None:
    """Record a withdrawal that is due. Nothing served waits for it: while another holds the audit chain's lock, or when
    the row cannot be written (which is logged), it is left to the next reader, and the arming is served as withdrawn
    all the same. A "taken" report that came before 09:59 and holds the lock at that moment is not seen yet: a read
    right after the deadline may say withdrawn until that report is written down, a moment later, and stands."""
    try:
        if not _unrecorded(state, s, now) or not try_lock(s, "audit"):
            return
        # The lock is held: look again, a "taken" report that held it first may have been in time.
        record_withdrawals(state, s, now)
        s.commit()
    except (audit.AuditError, SQLAlchemyError):
        s.rollback()
        log_event("control", outcome="auto_withdrawn_not_recorded", level=logging.ERROR)


def auto_state(state: AppState, s: Session, now: dt.datetime) -> dict[str, Any]:
    """`auto` of `/control/state`: the standing yes as it stands, and tonight."""
    ny = now.astimezone(ET)
    day = ny.date()
    night = {"ny_date": day.isoformat(), "attempted": False, "refused": False, "armed": False, "taken": False,
             "judged": ny.time() >= control.AUTO_TAKE_BY_ET}  # fmt: skip
    out: dict[str, Any] = {"granted": False, "granted_at": None, "grant_figures_sha256": None, "grant_figures": None,
                           "figures_match": None, "figures_checked_at": None, "night": night}  # fmt: skip
    ref = state.config.account_refs[0]
    g, why = standing_grant(state, s, ref) if control.auto_env(state.config) else (None, ["AUTO_NOT_PAPER"])
    if g is not None and not why and (held := _held(g, ref)) is not None:
        ts = json.loads(g.payload)["record"].get("ts")
        if isinstance(ts, str):
            server, checked_at = server_figures(state.runtime.decisions_dir, now) or (None, None)
            out.update(granted=True, granted_at=ts, grant_figures_sha256=held[1], grant_figures=_figures(held[0]),
                       figures_match=figures_match(state, *held, server),
                       figures_checked_at=to_utc_iso(checked_at) if checked_at is not None else None)  # fmt: skip
    outcome = "did_not_arm" if night["judged"] else "pending"
    found = tried(state, s, ref, day)
    attempt, out["attempt_code"] = found.row, found.code
    if attempt is not None:
        night["attempted"] = True
        arm = s.execute(
            select(AuditRow)
            .where(AuditRow.seq > attempt.seq, AuditRow.action == "arm", AuditRow.actor == ACTOR)
            .order_by(AuditRow.seq)
            .limit(1)
        ).scalar_one_or_none()
        take = control.auto_take(s, arm, now) if arm is not None else None
        made = control.auto_of(arm) or {}
        if arm is None or take is None or (made.get("attempt_seq"), made.get("ny_date")) != (attempt.seq, str(day)):
            night["refused"] = True  # the attempt left no arming behind
            outcome = "did_not_arm"
        else:
            cur = control.arm_state(state, s, ref, now)
            night["armed"] = bool(cur["armed"]) and cur["seq"] == arm.seq
            night["taken"] = take.taken
            outcome = "taken" if take.taken else "did_not_arm" if take.withdrawn else "pending"
    granted = out["granted"] is True
    ended = ended_by(s, ref) if not granted and control.auto_env(state.config) else None
    return {**out, "outcome": outcome, "switch": {**suspended.switch(state, granted, now), "ended_by": ended}}


def state_of(state: AppState, s: Session) -> dict[str, Any]:
    """`GET /control/state`. A withdrawal that is due is recorded first when that needs no wait; the answer does not
    depend on it."""
    now = state.now()
    settle(state, s, now)
    return {**control.control_state(state, s), "auto": auto_state(state, s, now)}


def _in_window(now: dt.datetime, req: AutoArmRequest) -> bool:
    ny = now.astimezone(ET)
    return WINDOW_FROM_ET <= ny.time() <= WINDOW_UNTIL_ET and req.ny_date == ny.date()


def auto_arm(state: AppState, s: Session, key_id: str, req: AutoArmRequest) -> dict[str, Any]:
    now, cfg, ref = state.now(), state.config, req.account_ref
    day = now.astimezone(ET).date()
    known = ref in cfg.account_refs
    early: list[str] = []
    if not known:
        early.append("UNKNOWN_ACCOUNT_REF")
    if not control.auto_env(cfg):
        early.append("AUTO_NOT_PAPER")
    if not _in_window(now, req):
        early.append("AUTO_WINDOW")
    if early:  # not this account's night, not the paper account, or not the window: nothing is read, nothing is used
        raise _turned_away(s, now, key_id, ref if known else None, early)

    # What the api reads for itself, before the lock: a file and one call that has a timeout of its own.
    seen, codes = read_decision(state.runtime.decisions_dir, day, now, ref)
    close, half, why = session_today(state, day)
    codes += why
    session_end: dt.datetime | None = None  # the close the decision names and the api's own calendar confirms
    if seen is not None and seen.close is not None and close is not None:
        if seen.close != close or seen.half != half:
            codes.append("DECISION_SESSION_DIFFERS")
        else:
            session_end = close

    lock(s, "audit")  # before the first read of the api's own state: a second request waits here, then sees the first
    now = state.now()  # the wait may have been long: from here on the request is judged, and issued, by this time
    if not _in_window(now, req):
        raise _turned_away(s, now, key_id, ref, ["AUTO_WINDOW"])
    if seen is not None and not _fresh(seen.ts, now):
        codes.append("DECISION_STALE")
    if not same_on_disk(state.runtime.config_path, cfg):
        codes.append("SETTINGS_CHANGED")
    before = tried(state, s, ref, day)
    if before.shut:
        codes = ["ALREADY_ATTEMPTED", *([before.code] if before.code is not None else [])]
        raise _turned_away(s, now, key_id, ref, codes, 409)
    try:
        record_withdrawals(state, s, now)  # last night's, if nobody read the state since: before tonight's rows
    except audit.AuditError as e:
        s.rollback()
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    if control.any_kill(state):
        codes.append("KILL_IN_FORCE")
    if control.arm_state(state, s, ref, now)["armed"]:
        codes.append("ALREADY_ARMED")
    g, why = standing_grant(state, s, ref)
    codes += why
    rec: dict[str, Any] | None = None
    if g is not None:
        if audit.verify(s, start=g.seq):
            codes.append("AUDIT_BROKEN")
        held = _held(g, ref)
        if held is None:
            codes.append("GRANT_INVALID")
        else:
            limits, sha = held
            figures = _figures(limits)
            if req.figures_sha256 != sha or figures_hash(figures) != sha:
                codes.append("FIGURES_CHANGED")
            if seen is not None and seen.figures_sha256 is not None and seen.figures_sha256 != sha:
                codes.append("DECISION_FIGURES_DIFFER")
            codes += control.limit_codes(cfg, limits)
            if session_end is not None:  # with no confirmed close there is no record, so nothing can be armed
                issued = now.replace(microsecond=0)
                ends = min(session_end, dt.datetime.combine(day, LATEST_END_ET, tzinfo=ET))  # refused above
                if ends - issued > dt.timedelta(hours=cfg.ceilings.max_arm_hours):
                    codes.append("ARM_TOO_LONG")
                rec = arm_record(ref, figures, issued, ends)
                if not codes:
                    codes += record_codes(rec)
    codes = sorted(set(codes))
    grant_seq = g.seq if g is not None else None
    decision_sha = seen.sha256 if seen is not None else None
    asked = {"ny_date": day.isoformat(), "codes": codes, "grant_seq": grant_seq, "via": key_id,
             "decision_sha256": decision_sha}  # fmt: skip
    attempt = _append(s, now, "auto_attempt", ref, asked)
    if codes or rec is None or not control.says_auto_env(rec):
        s.commit()
        log_event("control", outcome="refused", action="auto_arm", codes=codes, attempt=True)
        raise ApiError(422, "ARM_REFUSED", *codes)
    auto = {"ny_date": day.isoformat(), "grant_seq": grant_seq, "attempt_seq": attempt.seq,
            "decision_sha256": decision_sha}  # fmt: skip
    row = _append(s, now, "arm", ref, {"record": rec, "via": key_id, "auto": auto})
    s.commit()  # the attempt and the arming together, or neither
    log_event("control", outcome="auto_armed", audit_seq=row.seq)
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}
