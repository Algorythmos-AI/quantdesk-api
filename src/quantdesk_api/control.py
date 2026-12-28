"""Owner controls: arm, disarm, kill, kill_clear, and the state they leave.

Who may call: the owner, by Cloudflare Access JWT, and never a machine key (`security.owner_auth`). Arming and clearing
a kill also need the step-up: a TOTP code in `x-qd-step-up`, checked against the secret file, good once across both.
Kill and disarm are the emergency exits and stay one authenticated call. Every outcome is a row in the hash chain
(`audit.py`), refusals included once the owner's identity is proven.

Effects:
  * arm      the audit row IS the arming (execution reads it through `GET /control/state`); refused when the row cannot
             be written, so nothing is armed without a record. The record is the control contract's `arm`, with
             `issued_at` and `actor` set here, never taken from the request.
  * kill     a core kill file under the control directory (fsynced), then the audit row. A failed audit never undoes
             a kill: it is logged, paged and spooled to a local chained file, and the response says so. A kill file
             that cannot be written is `KILL_WRITE_FAILED`, and what is armed is disarmed instead (`standing.kill`).
  * disarm   the audit row; execution sees it in the state.
  * kill_clear  the step-up code is consumed together with a `step_up_used` audit row, committed first; then core
             removes (or lowers) the kill file; then the `kill_clear` audit row. A request that would be refused
             anyway (unknown engine, a `lower_to` that is not lower, an unreadable file with `lower_to`) is refused
             before the code is consumed. The request names the kill he saw (`seen`: the state and the file's identity, as
             `GET /control/state` gave them under `kill_files`); anything else there is `KILL_NOT_AS_SEEN` and stays:
             looked at before the code is consumed, and compared by core once it holds the folder's lock. A request
             that names none is refused (`KILL_NOT_NAMED`). Without the database or a writable chain nothing is cleared. A stop since the
             request was first looked at refuses it, and the kill stays: looked for in the transaction that consumes the
             code, and in the rows and the kill folder once more right before core touches it.

Arming is refused when the request's `env` (what the owner's dialog showed) is not the policy file's (`ENV_MISMATCH`,
D-032), above the ceilings in the policy file, for a dollar limit or listed budget of zero or below $1, or
fewer than one position (`ARM_ZERO_LIMIT`), for an unknown account or engine, while any kill is in force, while an
unexpired arming exists (disarm first), and for more than the shortest of the ceiling and 24 hours.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal, NamedTuple

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from quantdesk_core.clock import ET, to_utc_iso
from quantdesk_core.config import ConfigError, Environment, read_secret
from quantdesk_core.kill import KillError, KillFiles, KillLook, KillSeen, KillState
from quantdesk_core.safety import ARM_LATEST_ET, ArmingError, ArmingRecord
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from quantdesk_api import audit, contracts, standing_yes, totp
from quantdesk_api.config import ACCOUNT_REF_FIELD, ENGINE_FIELD, SECRET_TOTP, ApiConfig
from quantdesk_api.db import lock
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.models import AuditRow, StepUpState
from quantdesk_api.security import Owner
from quantdesk_api.state import AppState
from quantdesk_api.suspended import AHEAD
from quantdesk_api.timeutil import iso_utc

ROOT_PROBE: Final = "api_control"  # a name that is never an engine: reads the root kill file alone
LOCKOUT_FAILS: Final = 5
LOCKOUT_WINDOW: Final = dt.timedelta(minutes=10)
FALLBACK_FILE: Final = "control-fallback.jsonl"
REASON: Final = r"^[A-Z0-9_]{2,32}$"
STOPPED_SINCE: Final = "STOP_SINCE_REQUEST"  # an arm, a standing yes or a kill clear that a stop overtook
CODE_SPENT: Final = "STEP_UP_SPENT"  # second to why a clear failed or was refused once its code was used
NOT_AS_SEEN: Final = "KILL_NOT_AS_SEEN"  # core's word too: another kill than the one he named is there, and it stays
KILL_NOT_WRITTEN: Final = (
    "KILL_WRITE_FAILED"  # core says so also when the file is in place and only the last sync failed
)
MIN_LIMIT_USD: Final = Decimal(1)  # the smallest option contract: a 0.01 premium x 100
AUTO_ACTOR: Final = "auto.standing"  # the actor of an automatic arming; never the owner's label
AUTO_LOOKBACK: Final = 8  # a take report may name one of the newest automatic armings, no older one
AUTO_TAKE_BY_ET: Final = dt.time(9, 59)  # New York: an automatic arming nobody reported as taken by then is withdrawn
UNCONFIRMED: Final = "AUTO_UNCONFIRMED"  # the order service took it and was never confirmed: nothing was armed


class _Req(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BudgetIn(_Req):
    engine: str = Field(pattern=ENGINE_FIELD)
    usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)


class LimitsIn(_Req):
    """The account, the environment the dialog showed and the limits: what an arming and a standing yes both carry."""

    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)
    env: Literal["live", "paper"]  # what the owner's dialog showed (D-032); it must be the api's own `env`
    budgets: list[BudgetIn] = Field(min_length=1, max_length=16)
    per_trade_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    per_day_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    per_week_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    max_positions: int = Field(ge=0, le=100)
    max_gross_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)


class ArmRequest(LimitsIn):
    expires_at: AwareDatetime


class DisarmRequest(_Req):
    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)


class _KillScope(_Req):
    scope: Literal["root", "engine"]
    engine: str | None = Field(default=None, pattern=ENGINE_FIELD)

    @model_validator(mode="after")
    def _engine_matches_scope(self) -> _KillScope:
        if (self.scope == "engine") != (self.engine is not None):
            raise ValueError("engine is required for scope engine and forbidden for scope root")
        return self


class KillRequest(_KillScope):
    state: Literal[1, 2, 3]
    reason_code: str = Field(default="OWNER", pattern=REASON)


class CloseDeliveryRequest(_Req):
    """Close an option exercise/assignment delivery. `symbol_ref` is the gateway's delivery id (never a raw symbol)."""

    engine: str = Field(pattern=ENGINE_FIELD)
    symbol_ref: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,64}$")
    qty: float = Field(gt=0, le=100_000, allow_inf_nan=False)


class SeenIn(_Req):
    """The kill his page showed for this one file, word for word from `kill_files` in `GET /control/state`."""

    state: Literal[1, 2, 3] | None
    id: str = Field(pattern=r"^(none|[0-9a-f]{32})$")


class KillClearRequest(_KillScope):
    reason_code: str = Field(pattern=REASON)  # required: clearing a kill needs a reason
    lower_to: Literal[1, 2] | None = None  # replace the kill with a lower one in a single rename instead of removing it
    seen: SeenIn | None = None  # left out only by a page older than this rule: refused by a code of its own


# ---- state ---------------------------------------------------------------------------------------------------------


def _record_of(row: AuditRow) -> dict[str, Any]:
    payload = json.loads(row.payload)
    rec = payload.get("record") if isinstance(payload, dict) else None
    return rec if isinstance(rec, dict) else {}


@dataclass(frozen=True)
class Take:
    """What became of one automatic arming. It is served as armed only until the order service's word on it: a "taken"
    report before 09:59 New York keeps it, silence withdraws it at 09:59, and a refusal withdraws it at once, before
    09:59 or after, and after a noted take too. A withdrawal is final: no later report brings the arming back."""

    arm_seq: int
    ny_date: str | None
    taken: bool  # a take was noted; still so when the order service let it go later, unless it was never confirmed
    withdrawn: bool
    recorded: bool  # an `auto_withdrawn` row names this arming
    reason: str | None
    at: dt.datetime | None  # when the withdrawal took effect
    deadline: dt.datetime | None = None  # 09:59 New York of the arming's day; None when the day cannot be read


def auto_of(row: AuditRow | None) -> dict[str, Any] | None:
    """The `auto` block of an automatic arming's row; None for any other row, the owner's arming included. A row that
    says it is automatic and carries no such block gives an empty one, which no night matches."""
    if row is None or row.action != "arm":
        return None
    try:
        payload = json.loads(row.payload)
        auto, actor = payload.get("auto"), payload["record"].get("actor")
    except (ValueError, KeyError, TypeError, AttributeError):
        return {} if row.actor == AUTO_ACTOR else None
    if isinstance(auto, dict):
        return auto
    return {} if AUTO_ACTOR in (row.actor, actor) or auto is not None else None


def automatic_arming(s: Session, ref: str, ny_date: str, issued_at: str) -> AuditRow | None:
    """The automatic arming of `ref` on `ny_date` whose record was issued at `issued_at`: the name the order service
    has for it. Looked up among automatic armings only, where one attempt a night makes it unique; the owner's own
    arming is never found, whatever its time."""
    try:
        issued = dt.datetime.fromisoformat(issued_at)
        if issued.utcoffset() is None:
            return None
    except ValueError:
        return None
    rows = s.execute(
        select(AuditRow)
        .where(AuditRow.account_ref == ref, AuditRow.action == "arm", AuditRow.actor == AUTO_ACTOR)
        .order_by(AuditRow.seq.desc())
        .limit(AUTO_LOOKBACK)
    ).scalars()
    for row in rows:
        try:
            if (auto_of(row) or {}).get("ny_date") != ny_date:
                continue
            if dt.datetime.fromisoformat(str(json.loads(row.payload)["record"]["issued_at"])) == issued:
                return row
        except (ValueError, KeyError, TypeError):
            continue
    return None


def auto_take(s: Session, row: AuditRow, now: dt.datetime) -> Take | None:
    """The take of the automatic arming in `row`, read from the chain and the clock alone; None when the arming is
    not automatic. Whatever cannot be read counts against the arming."""
    auto = auto_of(row)
    if auto is None:
        return None
    try:
        day = dt.date.fromisoformat(auto["ny_date"])
    except (KeyError, TypeError, ValueError):
        return Take(row.seq, None, False, True, False, "AUTO_UNREADABLE", None)
    deadline = dt.datetime.combine(day, AUTO_TAKE_BY_ET, tzinfo=ET)
    later = s.execute(
        select(AuditRow)
        .where(AuditRow.seq > row.seq, AuditRow.action.in_(("arm_taken", "auto_withdrawn")))
        .order_by(AuditRow.seq)
    ).scalars()
    in_time, recorded, refused_at, let_go = False, False, None, False
    for r in later:
        try:
            p = json.loads(r.payload)
            if r.action == "auto_withdrawn":
                recorded = recorded or p["arm_seq"] == row.seq
                continue
            rec = p["record"]
            if p["arm_seq"] != row.seq:
                continue
            seen = dt.datetime.fromisoformat(r.ts)
            if rec["taken"] is True and seen < deadline:
                in_time = True
            elif rec["taken"] is not True and refused_at is None:
                let_go = UNCONFIRMED not in rec["codes"]
                refused_at = seen
        except (ValueError, KeyError, TypeError):
            refused_at = refused_at or deadline  # a row about armings that cannot be read keeps none of them
    late = now >= deadline and not in_time
    reason = "TAKE_REFUSED" if refused_at is not None else "NOT_TAKEN_BY_DEADLINE" if late else None
    withdrawn = recorded or reason is not None
    at = refused_at if refused_at is not None else deadline if late else None
    taken = in_time and (let_go or not withdrawn)
    return Take(row.seq, day.isoformat(), taken, withdrawn, recorded, reason, at, deadline)


def _no_arming(ref: str) -> dict[str, Any]:
    return {"account_ref": ref, "armed": False, "record": None, "seq": None}


def own_yes_stands(state: AppState, s: Session, row: AuditRow) -> bool:
    """The automatic arming in `row` still has its ground: the very yes it was made under is the one that stands now,
    and no kill is in force."""
    g, codes = standing_yes.standing_grant(state, s, row.account_ref or "")
    return g is not None and not codes and (auto_of(row) or {}).get("grant_seq") == g.seq and not any_kill(state)


def _killed(state: AppState, s: Session, row: AuditRow) -> bool:
    """A kill is in force, or was set or cleared since the automatic arming in `row`."""
    return any_kill(state) or standing_yes.killed_since(state, s, row, (auto_of(row) or {}).get("grant_seq"))


def _issued_by(row: AuditRow, now: dt.datetime) -> bool:
    """The arming in `row` was issued by `now`, within what every service's clock is allowed. A clock put back past the
    arming's day must not find it there; a time that cannot be read says nothing, and gives no arming."""
    try:
        return dt.datetime.fromisoformat(str(_record_of(row)["issued_at"])) <= now + AHEAD
    except (KeyError, ValueError, TypeError):
        return False


class Look(NamedTuple):
    """Where the audit chain and the kill folder stood when a request of the owner's was first looked at."""

    seq: int
    folder: int | None
    came: dt.datetime


def first_look(state: AppState, s: Session) -> Look:
    came, folder = state.now(), standing_yes.folder_time(state)  # both before the database, which may let us wait
    return Look(audit.head(s)[0], folder, came)


def stopped_since(state: AppState, s: Session, ref: str, first: Look, *also: str) -> bool:
    """He, or a service, stopped after `first`: a disarm, kill or kill clear has its row (or one of the actions in
    `also`), the kill folder is not as it was, or a kill is there. Asked under the audit chain's lock, so that what he
    sent before a stop and what was held up until after it never goes into force behind it."""
    return standing_yes.stop_row_since(s, first, ref, *also) or folder_moved(state, first) or any_kill(state)


def folder_moved(state: AppState, first: Look) -> bool:
    """The kill folder is not as it was at `first`, or that cannot be read."""
    folder = standing_yes.folder_time(state)
    return folder is None or folder != first.folder


def in_force_by_the_rows(s: Session, ref: str, now: dt.datetime) -> bool:
    """An arming, automatic or his own, that no row has ended yet, and for an automatic one no row about its yes or a
    kill. Without a look at the kill folder, whose time a kill that failed may have changed just now."""
    cur, auto, noted = arm_on_chain(s, ref, now)
    if not cur["armed"] or auto is None:
        return bool(cur["armed"])
    if standing_yes.kill_row_after(s, auto):
        return False
    g = standing_yes.given(s, ref)
    return noted or (g is not None and (auto_of(auto) or {}).get("grant_seq") == g.seq)


def arm_state(state: AppState, s: Session, ref: str, now: dt.datetime) -> dict[str, Any]:
    """`{"account_ref", "armed", "record", "seq"}` as every reader is served it: what the chain says (`arm_on_chain`),
    except that an automatic arming is no arming at all on an api that does not run as the paper account's, whatever
    the account's label, or on a clock that stands before the arming's own time. A kill ends it for good, its take noted
    or not and also once the kill is cleared, and one whose take is not noted is none once its own yes no longer stands.
    The owner's own arming is served beside a kill, as ever."""
    cur, auto, noted = arm_on_chain(s, ref, now)
    if auto is not None and not auto_env(state.config):
        return _no_arming(ref)
    if auto is not None and not _issued_by(auto, now):
        return _no_arming(ref)
    if cur["armed"] and auto is not None and _killed(state, s, auto):
        return _no_arming(ref)
    if cur["armed"] and auto is not None and not noted and not own_yes_stands(state, s, auto):
        return _no_arming(ref)
    return cur


def arm_on_chain(s: Session, ref: str, now: dt.datetime) -> tuple[dict[str, Any], AuditRow | None, bool]:
    """The arming by the chain and the clock alone, its row when it is an automatic one, and whether its take is noted.
    Armed only when the newest arm/disarm row for the account is an arm whose window has not ended. An automatic
    arming that was withdrawn (`auto_take`) is no arming at all."""
    row = s.execute(
        select(AuditRow)
        .where(AuditRow.account_ref == ref, AuditRow.action.in_(("arm", "disarm")))
        .order_by(AuditRow.seq.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row is None:
        return _no_arming(ref), None, False
    take = auto_take(s, row, now) if row.action == "arm" else None
    if take is not None and take.withdrawn:
        return _no_arming(ref), None, False
    rec = _record_of(row)
    armed = False
    if row.action == "arm":
        try:
            armed = dt.datetime.fromisoformat(str(rec["expires_at"])) > now
        except (KeyError, ValueError):
            armed = False
    cur = {"account_ref": ref, "armed": armed, "record": rec, "seq": row.seq}
    return cur, row if take is not None else None, take is not None and take.taken


def kill_state(state: AppState) -> dict[str, Any]:
    root = kill_files(state, ROOT_PROBE).read()
    engines = {e: kill_files(state, e).read() for e in state.config.engines}
    return {
        "root": {"state": int(root.state) if root.state else None, "unreadable": root.unreadable},
        "engines": {
            e: {"state": int(r.state) if r.state else None, "unreadable": r.unreadable, "source": r.source}
            for e, r in engines.items()
        },
    }


def _looked(at: KillLook) -> dict[str, Any]:
    rec = at.record or {}
    return {
        "state": int(at.state) if at.state else None,
        "id": at.id,
        "unreadable": at.unreadable,
        **{k: rec.get(k) for k in ("actor", "reason_code", "ts")},
    }


def kill_looks(state: AppState) -> dict[str, Any]:
    """Each kill file by itself, never the merge of root and engine, with the identity a clear or a lower must name.
    `id` null: what is there cannot be named, and only the host can take it away."""
    return {
        "root": _looked(kill_files(state, ROOT_PROBE).look("root")),
        "engines": {e: _looked(kill_files(state, e).look("engine")) for e in state.config.engines},
    }


def any_kill(state: AppState) -> bool:
    k = kill_state(state)
    return bool(
        k["root"]["state"]
        or k["root"]["unreadable"]
        or any(v["state"] or v["unreadable"] for v in k["engines"].values())
    )


def kill_folder_unreadable(state: AppState) -> bool:
    """The kill folder's time, the folder or a file in it cannot be read."""
    k = kill_state(state)
    bad = k["root"]["unreadable"] or any(v["unreadable"] for v in k["engines"].values())
    return bool(bad) or standing_yes.folder_time(state) is None


def control_state(state: AppState, s: Session) -> dict[str, Any]:
    now = state.now()
    seq, head = audit.head(s)
    return {
        "as_of": iso_utc(now),
        "arms": [arm_state(state, s, ref, now) for ref in state.config.account_refs],
        "kill": kill_state(state),
        "kill_files": kill_looks(state),
        "audit_head": {"seq": seq, "hash": head},
        "close_deliveries": close_deliveries(s, now),
    }


# ---- arming --------------------------------------------------------------------------------------------------------


REFUSED: Final = {"step_up_failed": "STEP_UP_REFUSED", "kill_clear_refused": "KILL_CLEAR_REFUSED"}


def _refuse(
    s: Session, now: dt.datetime, owner: Owner, action: str, codes: list[str], status: int, ref: str | None
) -> ApiError:
    audit.append(s, now=now, actor=owner.actor, action=action, payload={"codes": codes}, account_ref=ref)
    s.commit()
    log_event("control", outcome="refused", action=action, codes=codes)
    return ApiError(status, REFUSED.get(action, "ARM_REFUSED"), *codes)


def _verify_step_up(
    state: AppState, s: Session, owner: Owner, code: str | None, ref: str | None, now: dt.datetime
) -> int:
    cutoff = iso_utc(now - LOCKOUT_WINDOW)
    fails = s.execute(
        select(func.count()).select_from(AuditRow).where(AuditRow.action == "step_up_failed", AuditRow.ts >= cutoff)
    ).scalar_one()
    if fails >= LOCKOUT_FAILS:
        log_event("control", outcome="step_up_locked")
        raise ApiError(429, "STEP_UP_LOCKED")
    try:
        secret = read_secret(SECRET_TOTP, state.runtime.secrets_dir).get_secret_value()
        counter = totp.match(secret, code, now) if code is not None else None
    except (ConfigError, totp.TotpError) as e:
        log_event("control", outcome="step_up_unavailable", level=logging.ERROR)
        raise ApiError(503, "STEP_UP_UNAVAILABLE") from e
    if counter is None:
        raise _refuse(
            s, now, owner, "step_up_failed", ["STEP_UP_MISSING" if code is None else "STEP_UP_INVALID"], 403, ref
        )
    return counter


def _consume_step_up(s: Session, counter: int, now: dt.datetime) -> bool:
    """Record `counter` as used, inside the caller's transaction. False when it, or a newer one, was used before."""
    won = s.execute(
        update(StepUpState)
        .where(StepUpState.id == 1, StepUpState.last_counter < counter)
        .values(last_counter=counter, used_at=now)
    )
    return bool(won.rowcount == 1)  # type: ignore[attr-defined]


# The one environment a standing yes and an automatic arming exist for. A literal, never read from a file or a request.
# It and the one word `standing.GrantRequest.env` takes are the named exception to D-032's rule that no api code holds an
# environment: both can only refuse what is not paper. `test_d032_env_isolation` fails on any other name or place.
AUTO_ENV: Final = "paper"


def auto_env(cfg: ApiConfig) -> bool:
    """This api's own account is the one anything automatic may arm."""
    return cfg.env is Environment.PAPER


def says_auto_env(record: dict[str, Any]) -> bool:
    return record.get("env") == AUTO_ENV


def limit_codes(cfg: ApiConfig, req: LimitsIn) -> list[str]:
    """What the policy file's account, environment, engines and ceilings refuse in `req`."""
    ceil = cfg.ceilings
    codes: list[str] = []
    if req.account_ref not in cfg.account_refs:
        codes.append("UNKNOWN_ACCOUNT_REF")
    if req.env != cfg.env.value:  # the dialog showed another environment than this api's account (D-032)
        codes.append("ENV_MISMATCH")
    engines = [b.engine for b in req.budgets]
    if any(e not in cfg.engines for e in engines):
        codes.append("UNKNOWN_ENGINE")
    if len(set(engines)) != len(engines):
        codes.append("DUPLICATE_ENGINE")
    dec = Decimal
    if any(dec(str(b.usd)) > dec(str(ceil.per_engine_budget_usd)) for b in req.budgets):
        codes.append("BUDGET_ABOVE_CEILING")
    if sum((dec(str(b.usd)) for b in req.budgets), dec(0)) > dec(str(ceil.total_budget_usd)):
        codes.append("TOTAL_BUDGET_ABOVE_CEILING")
    for got, cap, name in (
        (req.per_trade_max_loss_usd, ceil.per_trade_max_loss_usd, "PER_TRADE_LOSS_ABOVE_CEILING"),
        (req.per_day_max_loss_usd, ceil.per_day_max_loss_usd, "PER_DAY_LOSS_ABOVE_CEILING"),
        (req.per_week_max_loss_usd, ceil.per_week_max_loss_usd, "PER_WEEK_LOSS_ABOVE_CEILING"),
        (req.max_gross_usd, ceil.max_gross_usd, "GROSS_ABOVE_CEILING"),
    ):
        if dec(str(got)) > dec(str(cap)):
            codes.append(name)
    if req.max_positions > ceil.max_positions:
        codes.append("POSITIONS_ABOVE_CEILING")
    # A zero, or anything below $1, is never a real limit: execution's latches trip on `today <= -per_day`, so a day
    # or week loss of 0 latches at once, and a listed budget under $1 arms an engine that cannot enter (the smallest
    # option contract costs $1: a 0.01 premium x 100). An engine the owner leaves empty is not sent (core's
    # `budget_for` gives it 0: no entries), so it is never refused here.
    if any(
        dec(str(v)) < MIN_LIMIT_USD
        for v in (
            *(b.usd for b in req.budgets),
            req.per_trade_max_loss_usd,
            req.per_day_max_loss_usd,
            req.per_week_max_loss_usd,
            req.max_gross_usd,
        )
    ):
        codes.append("ARM_ZERO_LIMIT")
    if req.max_positions < 1:
        codes.append("ARM_ZERO_LIMIT")
    return codes


def arm(state: AppState, s: Session, owner: Owner, req: ArmRequest, code: str | None) -> dict[str, Any]:
    first = first_look(state, s)  # before anything else: a stop from here on refuses this arm
    now = state.now()
    counter = _verify_step_up(state, s, owner, code, req.account_ref, now)
    cfg, ceil = state.config, state.config.ceilings
    codes = limit_codes(cfg, req)
    issued = now.replace(microsecond=0)
    if req.expires_at <= now:
        codes.append("EXPIRES_IN_PAST")
    elif req.expires_at - issued > dt.timedelta(hours=min(ceil.max_arm_hours, 24)):
        codes.append("ARM_TOO_LONG")
    if req.expires_at > now:  # core's rule, mirrored so a bad request fails here too: the issue day, by 16:30 New York
        issued_ny, expires_ny = issued.astimezone(ET), req.expires_at.astimezone(ET)
        if expires_ny.date() != issued_ny.date():
            codes.append("ARM_NOT_SAME_NY_DAY")
        elif expires_ny.timetz().replace(tzinfo=None) > ARM_LATEST_ET:
            codes.append("ARM_AFTER_1630_ET")
    if any_kill(state):
        codes.append("KILL_IN_FORCE")
    if req.account_ref in cfg.account_refs and arm_state(state, s, req.account_ref, now)["armed"]:
        codes.append("ALREADY_ARMED")
    rec: dict[str, Any] = {
        "schema": "quantdesk/control@1",
        "type": "arm",
        "account_ref": req.account_ref,
        "env": cfg.env.value,  # the owner's api.json, never the request
        "budgets": [{"engine": b.engine, "usd": b.usd} for b in req.budgets],
        "per_trade_max_loss_usd": req.per_trade_max_loss_usd,
        "per_day_max_loss_usd": req.per_day_max_loss_usd,
        "per_week_max_loss_usd": req.per_week_max_loss_usd,
        "max_positions": req.max_positions,
        "max_gross_usd": req.max_gross_usd,
        "issued_at": to_utc_iso(issued),
        "expires_at": to_utc_iso(req.expires_at),
        "actor": owner.actor,
    }
    if not codes:
        problems = contracts.errors("control", rec)
        try:
            if problems:
                raise ArmingError("ARM_INVALID", "; ".join(problems[:3]))
            ArmingRecord.from_dict(rec)
        except ArmingError as e:
            codes.extend(e.codes)
    if codes:
        raise _refuse(s, now, owner, "arm_refused", sorted(set(codes)), 422, req.account_ref)
    # The code is consumed and the arming recorded in ONE transaction: a failure leaves neither.
    if not _consume_step_up(s, counter, now):
        s.rollback()
        raise _refuse(s, now, owner, "step_up_failed", ["STEP_UP_REUSED"], 403, req.account_ref)
    # Then look again under the lock: he may have stopped since the first look, or the nightly request may have armed.
    lock(s, "audit")
    if stopped_since(state, s, req.account_ref, first):
        codes.append(STOPPED_SINCE)
    if arm_state(state, s, req.account_ref, state.now())["armed"]:
        codes.append("ALREADY_ARMED")
    if codes:
        s.rollback()  # the code is not spent
        raise _refuse(s, now, owner, "arm_refused", sorted(codes), 422, req.account_ref)
    try:
        row = audit.append(
            s,
            now=now,
            actor=owner.actor,
            action="arm",
            payload={"record": rec, "via": "access"},
            account_ref=req.account_ref,
        )
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        log_event("control", outcome="arm_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome="armed", audit_seq=row.seq)
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}


def disarm_row(
    s: Session, owner: Owner, ref: str, now: dt.datetime, cause: str | None = None
) -> tuple[dict[str, Any], AuditRow]:
    """The owner's disarm of `ref` as one row inside the caller's transaction. `cause` is kept beside the record when it
    was not the disarm route he called."""
    rec: dict[str, Any] = {
        "schema": "quantdesk/control@1",
        "type": "disarm",
        "account_ref": ref,
        "reason_code": "OWNER",
        "actor": owner.actor,
        "ts": to_utc_iso(now),
    }
    if contracts.errors("control", rec):  # pragma: no cover
        raise ApiError(500, "RECORD_INVALID")
    payload = {"record": rec, "via": "access", **({"cause": cause} if cause is not None else {})}
    return rec, audit.append(s, now=now, actor=owner.actor, action="disarm", payload=payload, account_ref=ref)


def disarm(state: AppState, s: Session, owner: Owner, req: DisarmRequest) -> dict[str, Any]:
    now = state.now()
    if req.account_ref not in state.config.account_refs:
        raise ApiError(422, "UNKNOWN_ACCOUNT_REF")
    try:
        rec, row = disarm_row(s, owner, req.account_ref, now)
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome="disarmed", audit_seq=row.seq)
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}


# ---- kill ----------------------------------------------------------------------------------------------------------


def kill_files(state: AppState, engine: str) -> KillFiles:
    """Core's KillFiles for `engine` (or the root probe), over the policy file's engine list."""
    return KillFiles(state.runtime.control_dir, engine, engines=[*state.config.engines, ROOT_PROBE])


def _file_state(kf: KillFiles, scope: str) -> tuple[int | None, bool]:
    """(state, unreadable) of the one file `scope` names, never the merge of root and engine. Core's own reading of it:
    a record that breaks the contract, or sits in the wrong file, is unreadable there (state 1) whatever number it
    carries."""
    return kf._read_one(kf.root_path if scope == "root" else kf.engine_path)


def _record_kill(
    state: AppState, s: Session, owner: Owner, action: str, rec: dict[str, Any], now: dt.datetime
) -> dict[str, Any] | None:
    """The audit row after the effect. Never raises: a kill that took effect is reported even if the chain is down."""
    try:
        row = audit.append(
            s,
            now=now,
            actor=owner.actor,
            action=action,
            payload={"record": rec, "via": "access"},
            scope=rec["scope"],
            engine=rec["engine"],
        )
        s.commit()
        return {"seq": row.seq, "hash": row.hash}
    except Exception:  # noqa: BLE001 — the kill file is already written; report, page, spool
        s.rollback()
        log_event("control", outcome="audit_failed_after_effect", action=action, level=logging.ERROR)
        try:
            audit.chained_write(state.runtime.data_dir / FALLBACK_FILE, {"action": action, "record": rec})
        except audit.JournalMissingError as e:  # the effect is done and nothing recorded it: say so loudly
            log_event("control", outcome="fallback_journal_missing", action=action, level=logging.CRITICAL)
            raise ApiError(503, "FALLBACK_JOURNAL_MISSING", "FALLBACK_JOURNAL_MISSING", "EFFECT_APPLIED") from e
        except Exception:  # noqa: BLE001
            log_event("control", outcome="fallback_failed", action=action, level=logging.ERROR)
        return None


def kill_there(state: AppState, engine: str | None) -> str:
    """The kill files read again after a failed write, in one code: what is in force for the engine he named (the whole
    desk's kill covers it), or for the whole desk when he named none; one engine's kill does not stop the desk. What
    cannot be read counts as state 1 and is said to be unreadable; a higher state that was read is in force."""
    try:
        r = kill_files(state, engine or ROOT_PROBE).read()
    except Exception:  # noqa: BLE001 — the kill has failed already: the answer must still go out
        return "KILL_UNREADABLE"
    if r.state is None:
        return "NO_KILL_IN_FORCE"
    if r.unreadable and r.state is KillState.NO_ENTRIES:
        return "KILL_UNREADABLE"
    return f"KILL_{int(r.state)}_IN_FORCE"


def _more_in_force(kf: KillFiles, req: KillRequest) -> bool:
    cur, unreadable = _file_state(kf, req.scope)
    return cur is not None and not unreadable and cur > req.state


def _set_kill(state: AppState, kf: KillFiles, owner: Owner, req: KillRequest, now: dt.datetime) -> dict[str, Any]:
    """Core's `set`. A stop with less than what is in force writes nothing (`KILL_WOULD_LOWER`) and is still his last
    word, so the kill folder's time tells a clear that is on its way (`folder_moved`). A folder that does not take the
    time does not let a file go either. A clear that was past its last look by then may have taken the higher kill away:
    so the file is looked at once more after the mark, and the stop is set when nothing higher is there now. Once, no
    loop. No standing yes is lost by the mark: the higher kill, of whichever engine, ended every one, and none is given
    beside it."""
    wanted, args = KillState(req.state), (req.scope, owner.actor, req.reason_code, now)
    if not _more_in_force(kf, req):
        try:
            return kf.set(wanted, *args)
        except KillError as e:
            if "KILL_WOULD_LOWER" not in e.codes:
                raise
    with contextlib.suppress(OSError):
        os.utime(state.runtime.control_dir)
    if _more_in_force(kf, req):
        raise KillError("KILL_WOULD_LOWER")
    return kf.set(wanted, *args)


def kill(state: AppState, s: Session, owner: Owner, req: KillRequest) -> dict[str, Any]:
    now = state.now()
    if req.engine is not None and req.engine not in state.config.engines:
        raise ApiError(422, "UNKNOWN_ENGINE")
    try:
        rec = _set_kill(state, kill_files(state, req.engine or ROOT_PROBE), owner, req, now)
    except (KillError, OSError) as e:  # core wraps every OSError but that of the folder's lock itself
        if isinstance(e, KillError) and "KILL_WOULD_LOWER" in e.codes:
            raise ApiError(409, "KILL_WOULD_LOWER") from e  # clear it (with a reason) before setting a lower state
        log_event("control", outcome="kill_not_written", level=logging.CRITICAL)
        raise ApiError(500, KILL_NOT_WRITTEN) from e
    entry = _record_kill(state, s, owner, "kill", rec, now)
    log_event("control", outcome="kill", state=req.state, scope=req.scope, audited=entry is not None)
    return {"record": rec, "audit": entry}


def _clear_overtaken(s: Session, owner: Owner, now: dt.datetime, *also: str, why: str = STOPPED_SINCE) -> ApiError:
    return _refuse(s, now, owner, "kill_clear_refused", [why, *also], 422, None)


def _clear_overtaken_late(s: Session, owner: Owner, now: dt.datetime, *also: str, why: str = STOPPED_SINCE) -> ApiError:
    """The same once the code is spent: said also when it takes no row."""
    try:
        return _clear_overtaken(s, owner, now, CODE_SPENT, *also, why=why)
    except (audit.AuditError, SQLAlchemyError):
        s.rollback()
        log_event("control", outcome="kill_clear_not_recorded", level=logging.ERROR)
        return ApiError(422, "KILL_CLEAR_REFUSED", why, CODE_SPENT, *also)


def _stop_row_or_unknown(s: Session, first: Look) -> bool:
    """A stop has its row since `first`, or the database does not say."""
    try:
        return standing_yes.stop_row_since(s, first, None)
    except SQLAlchemyError:
        return True
    finally:
        s.rollback()  # it only read: nothing stays open while core waits for the folder's lock


def kill_clear(state: AppState, s: Session, owner: Owner, req: KillClearRequest, code: str | None) -> dict[str, Any]:
    if req.seen is None:  # a page from before this rule cannot say what it showed: no code is looked at, none is spent
        raise ApiError(422, "KILL_NOT_NAMED")
    seen = KillSeen(None if req.seen.state is None else KillState(req.seen.state), req.seen.id)
    try:
        first = first_look(state, s)  # before anything else: what stops from here on is not his to clear unseen
        now = state.now()  # after it, as for an arm: a clear that had to wait is held to its code's own time
        counter = _verify_step_up(state, s, owner, code, None, now)
        if req.engine is not None and req.engine not in state.config.engines:
            raise ApiError(422, "UNKNOWN_ENGINE")
        kf = kill_files(state, req.engine or ROOT_PROBE)
        as_seen = kf.look(req.scope).seen == seen  # before the code is spent; core asks again under the folder's lock
        if as_seen and req.lower_to is not None:  # what core would refuse is refused here, before the code is spent
            cur, unreadable = _file_state(kf, req.scope)  # core's own reading: refuses exactly what `lower` would
            if cur is None or unreadable or cur <= req.lower_to:
                raise ApiError(409, "KILL_NOT_LOWER")
        # The code is spent, and a chain row says so, in ONE transaction committed BEFORE the kill file is touched:
        # the same code can never clear twice, and nothing is cleared while the chain cannot record it.
        if not _consume_step_up(s, counter, now):
            s.rollback()
            raise _refuse(s, now, owner, "step_up_failed", ["STEP_UP_REUSED"], 403, None)
        lock(s, "audit")
        # Any account's disarm and any engine's kill. Not `stopped_since`: here a kill is there, it is what he clears.
        if standing_yes.stop_row_since(s, first, None) or folder_moved(state, first):
            s.rollback()  # the code is not spent
            raise _clear_overtaken(s, owner, now)
        if not as_seen:
            s.rollback()  # the code is not spent
            raise _clear_overtaken(s, owner, now, kill_there(state, req.engine), why=NOT_AS_SEEN)
        audit.append(
            s,
            now=now,
            actor=owner.actor,
            action="step_up_used",
            payload={"for": "kill_clear", "lower_to": req.lower_to, "seen": req.seen.model_dump()},
            scope=req.scope,
            engine=req.engine,
        )
        s.commit()
    except audit.AuditError as e:  # a refusal or the use could not be recorded: the kill stays, the code is unspent
        s.rollback()
        log_event("control", outcome="kill_clear_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    except SQLAlchemyError as e:  # no database, no step-up: the kill stays
        s.rollback()
        log_event("control", outcome="step_up_unavailable", action="kill_clear", level=logging.ERROR)
        raise ApiError(503, "STEP_UP_UNAVAILABLE") from e
    # A stop that landed after the commit, also one that failed or was refused: the kill stays, the code is spent.
    if _stop_row_or_unknown(s, first) or folder_moved(state, first):
        raise _clear_overtaken_late(s, owner, now)
    try:
        if req.lower_to is not None:  # core's `lower`: clear and the lower kill in one rename, both recorded
            cleared, lowered = kf.lower(
                KillState(req.lower_to), req.scope, owner.actor, req.reason_code, now, seen=seen
            )
        else:
            cleared, lowered = kf.clear(req.scope, owner.actor, req.reason_code, now, seen=seen), None
    except (KillError, OSError) as e:  # core wraps every OSError but that of the folder's lock itself
        if isinstance(e, KillError) and NOT_AS_SEEN in e.codes:  # set after the last look above: it stays
            raise _clear_overtaken_late(s, owner, now, kill_there(state, req.engine), why=NOT_AS_SEEN) from e
        code_ = e.codes[0] if isinstance(e, KillError) else "KILL_CLEAR_FAILED"
        log_event("control", outcome="kill_clear_failed", code=code_, level=logging.ERROR)  # the code was spent
        status = 409 if code_ == "KILL_NOT_LOWER" else (422 if "REASON" in code_ else 500)
        raise ApiError(status, code_, code_, CODE_SPENT, kill_there(state, req.engine)) from e
    entry = _record_kill(state, s, owner, "kill_clear", cleared, now)
    if lowered is not None:
        _record_kill(state, s, owner, "kill", lowered, now)
    log_event("control", outcome="kill_clear", scope=req.scope, lowered=lowered is not None, audited=entry is not None)
    return {"record": cleared, "lowered_to": lowered, "audit": entry}


# ---- close_delivery ------------------------------------------------------------------------------------------------

DELIVERY_SCHEMA: Final = "quantdesk-api/close_delivery@1"
DELIVERY_WINDOW: Final = dt.timedelta(hours=24)
DELIVERY_LIMIT: Final = 50


def close_delivery(state: AppState, s: Session, owner: Owner, req: CloseDeliveryRequest) -> dict[str, Any]:
    """The owner asks the gateway to close a delivered position. The audit row is the whole effect (like arm): it is
    refused when it cannot be written, and the gateway reads it from `/control/state` (`close_deliveries`)."""
    now = state.now()
    if req.engine != "execution" and req.engine not in state.config.engines:
        raise ApiError(422, "UNKNOWN_ENGINE")
    rec: dict[str, Any] = {
        "schema": DELIVERY_SCHEMA,
        "type": "close_delivery",
        "engine": req.engine,
        "symbol_ref": req.symbol_ref,
        "qty": req.qty,
        "actor": owner.actor,
        "ts": to_utc_iso(now),
    }
    try:
        row = audit.append(
            s,
            now=now,
            actor=owner.actor,
            action="close_delivery",
            payload={"record": rec, "via": "access"},
            engine=req.engine,
        )
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome="close_delivery", audit_seq=row.seq, qty=req.qty)  # no delivery id, no symbol
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}


def close_deliveries(s: Session, now: dt.datetime) -> list[dict[str, Any]]:
    """The journaled close requests of the last 24 h (newest 50), oldest first. `seq` only ever grows: the gateway
    remembers the highest it has acted on."""
    rows = s.execute(
        select(AuditRow)
        .where(AuditRow.action == "close_delivery", AuditRow.ts >= iso_utc(now - DELIVERY_WINDOW))
        .order_by(AuditRow.seq.desc())
        .limit(DELIVERY_LIMIT)
    ).scalars()
    out = []
    for r in sorted(rows, key=lambda r: r.seq):
        rec = _record_of(r)
        out.append({"seq": r.seq, "hash": r.hash, **{k: rec.get(k) for k in ("engine", "symbol_ref", "qty", "ts")}})
    return out
