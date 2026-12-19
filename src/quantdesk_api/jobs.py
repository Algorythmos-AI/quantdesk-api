"""The two scheduled jobs (`jobs.yaml`): the audit anchor at 16:50 New York and the health digest at 07:00.

anchor   verifies the whole audit chain, records its head (and appends it to a hash-chained anchors file under the data
         folder, which the host's anchor job can carry off the host), and checks that the previous anchor's head is
         still in the chain unchanged: a cut tail or a rewritten row shows up here. A break pages at priority 5 and
         exits 1; success pings the dead-man check.
digest   one page: the overall status and the names of services that are stale, down or never reported. No symbol, price
         or account number: names of services and counts only.

Both exit non-zero on failure, so the host's unit shows it and `OnFailure` pages.

Paging (core 0.3.1). Both page under their own role, `ROLE` (`api-jobs`, the `owner` of their `Alerts`), apart from the
api's `api` role (the relay's requests and the flush thread) on the same `<data>/alerts`. A job's `Alerts` claims a
priority-5 marker another instance raised only 120 s after that page was raised, so it never takes a relayed page's
marker inside the grace: the api's own instance (the flush thread or a request) claims it first, at 60 s. Each job ends, in a `finally`, with `exit_check`: core's
`flush_and_check(exiting=True)` under the pager lock. A priority-5 page the job raised that is still unsent then counts
as lost at once (no later sweep of this process will see it; its marker stays, so another process raises it again
after the grace), and so does any other page found lost past its deadline. Either way the job logs `page_lost` and
exits 1, so `OnFailure` pages through the host's own channels: the rule the digest already had for a lost page.
"""

from __future__ import annotations

import logging
import sys
from typing import Final

from quantdesk_core import ledger, sanitise
from quantdesk_core.alerts import Alerts, PageLostError
from quantdesk_core.clock import ET
from quantdesk_core.hc import HealthChecks
from sqlalchemy import select

from quantdesk_api import audit, health, page_lost, pager_lock
from quantdesk_api.cfaccess import refresh_jwks
from quantdesk_api.logs import log_event
from quantdesk_api.models import AuditAnchor, AuditRow
from quantdesk_api.state import AppState

ANCHORS_FILE: Final = "audit-anchors.jsonl"
SLUG_ANCHOR: Final = "qd-api-audit-anchor"
SLUG_DIGEST: Final = "qd-api-health-digest"
ROLE: Final = "api-jobs"  # core 0.3.1 `owner` of the jobs' `Alerts` (`alerts_relay.ROLE` is the api's)


def exit_check(state: AppState, alerts: Alerts | None, caller: str) -> bool:
    """A job's last pager call: core's `flush_and_check(exiting=True)` under the pager lock (it flushes the spools).
    True, logged as `page_lost` at ERROR with no page text, when a priority-5 page was lost: this job's own page still
    unsent, or any page found lost past its deadline. Core raises each page once, so a page this job already reported
    is not counted again."""
    if alerts is None:
        return False
    try:
        with pager_lock.held(state.runtime.data_dir, caller):
            alerts.flush_and_check(exiting=True)
    except PageLostError:
        log_event(caller, level=logging.ERROR, outcome="page_lost", code="PAGE_LOST")
        page_lost.record(state.runtime.data_dir, state.now(), caller)
        return True
    return False


def run_anchor(state: AppState, alerts: Alerts | None = None, hc: HealthChecks | None = None) -> int:
    code = 1
    try:
        code = _anchor(state, alerts, hc)
    finally:
        lost = exit_check(state, alerts, "anchor")
    return 1 if lost or page_lost.unrecorded() else code


def _anchor(state: AppState, alerts: Alerts | None, hc: HealthChecks | None) -> int:
    now = state.now()
    with state.session_factory() as s:
        seq, head = audit.head(s)
        breaks = audit.verify(s)
        prior = s.execute(select(AuditAnchor).order_by(AuditAnchor.id.desc()).limit(1)).scalar_one_or_none()
        if prior is not None and prior.seq > 0:
            row = s.execute(select(AuditRow.hash).where(AuditRow.seq == prior.seq)).scalar_one_or_none()
            if row != prior.hash:
                breaks.append(f"anchor at row {prior.seq}: the chain no longer holds that row")
        s.add(AuditAnchor(anchored_at=now, seq=seq, hash=head, chain_ok=not breaks))
        s.commit()
    try:
        audit.chained_write(
            state.runtime.data_dir / ANCHORS_FILE,
            {"anchored_at": now.isoformat(), "seq": seq, "hash": head, "chain_ok": not breaks},
        )
    except ledger.LedgerWriteError as e:
        breaks.append("the anchors file could not be written")
        log_event("anchor", outcome="file_failed", code=e.codes[0])
    log_event("anchor", outcome="broken" if breaks else "ok", seq=seq, n_breaks=len(breaks))
    if breaks:
        if alerts is None:  # the pager could not be built: this priority-5 page goes nowhere
            log_event("anchor", level=logging.ERROR, outcome="page_lost", code="PAGER_UNAVAILABLE")
            page_lost.record(state.runtime.data_dir, state.now(), "anchor")
        else:
            # Core marks a lost page raised before it raises: this is the only place that sees this loss, so it is
            # recorded here (exit_check will not see it again). The exit code below stays the loud signal.
            try:
                with pager_lock.held(state.runtime.data_dir, "anchor"):
                    alerts.fire(
                        "audit-chain",
                        "Audit chain broken",
                        f"The control audit chain failed its check: {len(breaks)} break(s).",
                        5,
                    )
            except PageLostError:
                log_event("anchor", level=logging.ERROR, outcome="page_lost", code="PAGE_LOST")
                page_lost.record(state.runtime.data_dir, state.now(), "anchor")
        if hc is not None:
            hc.ping(SLUG_ANCHOR, "fail", f"{len(breaks)} breaks")
        return 1
    if hc is not None:
        hc.ping(SLUG_ANCHOR, "", f"rows {seq}")
    return 0


def run_digest(state: AppState, alerts: Alerts | None = None, hc: HealthChecks | None = None) -> int:
    code = 1
    try:
        code = _digest(state, alerts, hc)
    finally:
        lost = exit_check(state, alerts, "digest")
    return 1 if lost or page_lost.unrecorded() else code


def _digest(state: AppState, alerts: Alerts | None, hc: HealthChecks | None) -> int:
    with state.session_factory() as s:
        report = health.aggregate(state, s)
    # Each service with its fixed code (or its status), as "name code": the page then says why. No ")" right after a
    # name: core's scrubber takes a short lower-case word before ")" for a ticker ("market-data)" -> "market-(sym))").
    # Codes in core's page form (lower case): the scrubber takes a whole upper-case word of up to six letters for a
    # ticker ("STALE" -> "(sym)").
    bad = [
        f"{x['service']} {sanitise.code(x['code']) if x.get('code') else x['status']}"
        for x in report["services"]
        if x["status"] != "ok"
    ]
    api_bad = [c["name"] for c in report["api"]["checks"] if c["status"] != "ok"]
    day = state.now().astimezone(ET).date().isoformat()
    ok = report["status"] == "ok"
    msg = f"Health digest {day}: {report['status']}; {len(report['services'])} services, {len(bad)} not ok"
    if bad:
        msg += f": {', '.join(bad[:8])}"
    if api_bad:
        msg += f"; api checks failing: {', '.join(api_bad[:8])}"
    log_event("digest", outcome=report["status"], n_not_ok=len(bad), n_api_failing=len(api_bad))
    # The digest's own notice is the one page the owner gets for a degraded desk (priority 4). The job then exits 0
    # and pings success: a non-zero exit would make systemd's OnFailure page again through qd-alert@, and a /fail ping
    # would make healthchecks.io page a third time. The healthchecks check says "the digest ran", nothing more; a
    # digest that cannot be built still fails the job (the exception path above this line).
    # Core raises a priority-5 page sent on no channel in time (a relayed engine page, the anchor's) once, to whichever
    # caller on the shared folder finds it first: another role's page only 120 s after it was raised (core 0.3.1). In
    # `serve` that is normally the 30 s flush thread, which logs it; the digest finds one only when it runs first,
    # here or in `exit_check`. Its own page went out before the raise; the job then exits 1 so the host's `OnFailure`
    # pages through its own channels.
    lost = False
    if alerts is not None:
        try:
            with pager_lock.held(state.runtime.data_dir, "digest"):
                alerts.notify("QuantDesk health digest", msg, 2 if ok else 4)
        except PageLostError:
            lost = True
            log_event("digest", level=logging.ERROR, outcome="page_lost", code="PAGE_LOST")
            page_lost.record(state.runtime.data_dir, state.now(), "digest")
    if hc is not None:
        hc.ping(SLUG_DIGEST, "", msg)
    return 1 if lost else 0


def main_error(code: str) -> int:
    log_event("job", outcome="failed", code=code)
    print(code, file=sys.stderr)
    return 1


def run_jwks(state: AppState) -> int:
    """Refresh the Access JWKS file now (the timer's job); the last good file stays when the fetch fails."""
    ok = refresh_jwks(state, force=True)
    log_event("jwks_job", outcome="refreshed" if ok else "kept")
    return 0 if ok else 1
