"""The owner's standing yes for the paper account, and what it allows.

grant     the owner (Access) and a step-up code, exactly as an arming is protected; a machine key is refused first.
          One audit row with the account, the limits and the hash of the six figures. It arms nothing. A new one
          while one stands is accepted: the newest counts, and its time is what "switched on again" is read from.
revoke    the owner (Access) and a step-up code. One audit row. A disarm or a kill, which need no code, also stop a
          standing yes.

`paper` is a literal here. The request model has no other word for the environment, the record is written with the
constant, and an api whose own account is not the paper one refuses (`AUTO_NOT_PAPER`).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import logging
from collections.abc import Mapping
from typing import Any, Final, Literal

from pydantic import Field
from quantdesk_core.clock import ET, to_utc_iso
from quantdesk_core.config import Environment
from quantdesk_core.ids import canonical_json
from quantdesk_core.safety import ArmingError, ArmingRecord
from sqlalchemy.orm import Session

from quantdesk_api import audit, contracts, control
from quantdesk_api.config import ACCOUNT_REF_FIELD
from quantdesk_api.errors import ApiError
from quantdesk_api.logs import log_event
from quantdesk_api.security import Owner
from quantdesk_api.state import AppState

PAPER: Final = "paper"  # the one environment a standing yes and an automatic arming exist for
ACTOR: Final = "auto.standing"  # the actor of an automatic arming; never the owner's label
FIGURES: Final = ("budgets", "per_trade_max_loss_usd", "per_day_max_loss_usd", "per_week_max_loss_usd",
                  "max_positions", "max_gross_usd")  # fmt: skip
GRANT_SCHEMA: Final = "quantdesk-api/standing_grant@1"
REVOKE_SCHEMA: Final = "quantdesk-api/standing_revoke@1"
WINDOW_FROM_ET: Final = dt.time(9, 48)
LATEST_END_ET: Final = dt.time(16, 0)


class GrantRequest(control.LimitsIn):
    env: Literal["paper"]  # no other word is accepted, whatever the api's own account is


class RevokeRequest(control._Req):
    account_ref: str = Field(pattern=ACCOUNT_REF_FIELD)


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
        "env": PAPER,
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


def _record(
    s: Session, now: dt.datetime, owner: Owner, action: str, rec: dict[str, Any], counter: int
) -> dict[str, Any]:
    """The code is consumed and the row written in ONE transaction: a failure leaves neither."""
    ref = str(rec["account_ref"])
    if not control._consume_step_up(s, counter, now):
        s.rollback()
        raise control._refuse(s, now, owner, "step_up_failed", ["STEP_UP_REUSED"], 403, ref)
    try:
        row = audit.append(
            s, now=now, actor=owner.actor, action=action, payload={"record": rec, "via": "access"}, account_ref=ref
        )
        s.commit()
    except audit.AuditError as e:
        s.rollback()
        log_event("control", outcome=f"{action}_not_recorded", level=logging.ERROR)
        raise ApiError(503, "AUDIT_UNAVAILABLE") from e
    log_event("control", outcome=action, audit_seq=row.seq)
    return {"record": rec, "audit": {"seq": row.seq, "hash": row.hash}}


def grant(state: AppState, s: Session, owner: Owner, req: GrantRequest, code: str | None) -> dict[str, Any]:
    now = state.now()
    counter = control._verify_step_up(state, s, owner, code, req.account_ref, now)
    cfg = state.config
    codes = control.limit_codes(cfg, req)
    if cfg.env is not Environment.PAPER:
        codes.append("AUTO_NOT_PAPER")
    if control.any_kill(state):
        codes.append("KILL_IN_FORCE")
    figures = {k: v for k, v in req.model_dump(mode="json").items() if k in FIGURES}
    if not codes:  # figures that could never arm (core's own rules) are refused now, not on some later night
        day = now.astimezone(ET).date()
        trial = arm_record(
            req.account_ref,
            figures,
            dt.datetime.combine(day, WINDOW_FROM_ET, tzinfo=ET),
            dt.datetime.combine(day, LATEST_END_ET, tzinfo=ET),
        )
        codes += record_codes(trial)
    if codes:
        raise _refuse(s, now, owner, sorted(set(codes)), req.account_ref)
    rec: dict[str, Any] = {
        "schema": GRANT_SCHEMA,
        "type": "standing_grant",
        "account_ref": req.account_ref,
        "env": PAPER,
        **figures,
        "figures_sha256": figures_hash(figures),
        "actor": owner.actor,
        "ts": to_utc_iso(now),
    }
    return _record(s, now, owner, "standing_grant", rec, counter)


def revoke(state: AppState, s: Session, owner: Owner, req: RevokeRequest, code: str | None) -> dict[str, Any]:
    now = state.now()
    counter = control._verify_step_up(state, s, owner, code, req.account_ref, now)
    if req.account_ref not in state.config.account_refs:
        raise ApiError(422, "UNKNOWN_ACCOUNT_REF")
    rec: dict[str, Any] = {
        "schema": REVOKE_SCHEMA,
        "type": "standing_revoke",
        "account_ref": req.account_ref,
        "actor": owner.actor,
        "ts": to_utc_iso(now),
    }
    return _record(s, now, owner, "standing_revoke", rec, counter)
