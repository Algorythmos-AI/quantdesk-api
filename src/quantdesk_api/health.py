"""`GET /health`: every service's heartbeat, with staleness, and the api's own checks.

Nothing is "ok" because nothing was heard: a service in the policy file's `expected_services` that has never reported
is `down` (NEVER_REPORTED), one whose newest heartbeat was received longer ago than its `stale_after_s` is `down`
(STALE), and one that reports a different contract bundle than this api is `down` (CONTRACT_MISMATCH). Age is measured
from when the api received the heartbeat, not from the sender's own timestamp. The overall status is the worst of all.
Codes only, never free text.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Final

from quantdesk_core.config import ConfigError
from quantdesk_core.kill import KillFiles
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from quantdesk_api import audit
from quantdesk_api.cfaccess import load_jwks
from quantdesk_api.config import load_ingest_keys
from quantdesk_api.control import ROOT_PROBE
from quantdesk_api.errors import ApiError
from quantdesk_api.models import HealthBeat
from quantdesk_api.scopes import parse_scopes
from quantdesk_api.state import AppState
from quantdesk_api.timeutil import iso_utc

RANK: Final = {"ok": 0, "degraded": 1, "down": 2}
AUDIT_TAIL: Final = 100


def _worst(statuses: list[str]) -> str:
    return max(statuses, key=lambda x: RANK[x], default="ok")


def _check(name: str, ok: bool, code: str | None, now: dt.datetime) -> dict[str, Any]:
    return {"name": name, "status": "ok" if ok else "down", "code": None if ok else code, "observed_at": iso_utc(now)}


def api_checks(state: AppState, s: Session, now: dt.datetime) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        s.execute(text("SELECT 1"))
        out.append(_check("database", True, None, now))
    except Exception:  # noqa: BLE001 — any failure is "down"
        s.rollback()
        out.append(_check("database", False, "DB_UNREACHABLE", now))
        return out
    seq, _ = audit.head(s)
    breaks = audit.verify(s, start=max(1, seq - AUDIT_TAIL + 1)) if seq else []
    out.append(_check("audit_chain", not breaks, "AUDIT_CHAIN_BROKEN", now))
    out.append(_check("contracts", True, None, now))  # the bundle was checked against its lock at startup
    try:
        scopes_ok = parse_scopes(state.runtime.scopes_path.read_text(encoding="utf-8")).ok
    except OSError:
        scopes_ok = False
    out.append(_check("scopes", scopes_ok, "SCOPES_UNAVAILABLE", now))
    try:
        load_ingest_keys(state.runtime.secrets_dir)
        keys_ok = True
    except ConfigError:
        keys_ok = False
    out.append(_check("ingest_keys", keys_ok, "KEYS_UNAVAILABLE", now))
    try:
        load_jwks(state.config.access.jwks_path)
        jwks_ok = True
    except ApiError:
        jwks_ok = False
    out.append(_check("access_jwks", jwks_ok, "ACCESS_JWKS_UNAVAILABLE", now))
    kill_ok = not KillFiles(state.runtime.control_dir, ROOT_PROBE).read().unreadable
    out.append(_check("control_dir", kill_ok, "CONTROL_DIR_UNREADABLE", now))
    journals = [state.runtime.data_dir / n for n in ("control-fallback.jsonl", "audit-anchors.jsonl")]
    present = all(p.is_file() and p.stat().st_size > 0 for p in journals)
    out.append(_check("journals", present, "FALLBACK_JOURNAL_MISSING", now))
    return out


def aggregate(state: AppState, s: Session) -> dict[str, Any]:
    now = state.now()
    beats = {b.service: b for b in s.execute(select(HealthBeat)).scalars()}
    names = sorted(set(state.config.expected_services) | set(beats))
    services: list[dict[str, Any]] = []
    for name in names:
        exp = state.config.expected_services.get(name)
        b = beats.get(name)
        if b is None:
            services.append(
                {
                    "service": name,
                    "status": "down",
                    "code": "NEVER_REPORTED",
                    "expected": True,
                    "age_s": None,
                    "version": None,
                }
            )
            continue
        age = (now - b.received_at).total_seconds()
        status, code = b.status, None
        for c in b.doc.get("checks", []):
            if c["status"] != "ok":
                code = c.get("code")
                break
        if exp is not None and age > exp.stale_after_s:
            status, code = "down", "STALE"
        elif b.contracts_sha256 is not None and b.contracts_sha256 != state.contracts_digest:
            status, code = "down", "CONTRACT_MISMATCH"
        services.append(
            {
                "service": name,
                "status": status,
                "code": code,
                "expected": exp is not None,
                "age_s": round(age, 1),
                "version": b.version,
                "reported_at": iso_utc(b.ts),
                "checks": [{k: c[k] for k in ("name", "status", "code")} for c in b.doc.get("checks", [])],
            }
        )
    api = api_checks(state, s, now)
    api_status = _worst([c["status"] for c in api])
    return {
        "as_of": iso_utc(now),
        "status": _worst([x["status"] for x in services] + [api_status]),
        "api": {"status": api_status, "contracts_sha256": state.contracts_digest, "checks": api},
        "services": services,
    }
