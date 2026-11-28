# Ported from trading-lab-research@96b66c09 dashboard/src/lib/ingest-scope.ts (parseScopes, decideScope); changes: Python, fail closed (an unlisted key has no scope), per-document scopes.
"""Per-key scopes: what each machine key may do, from a config file.

    {"keys": {"gateway-1": {"ingest": ["snapshot", "order_events", "health", "disarm"],
                            "read": ["control"], "lease": ["live-main"], "services": ["execution"]}}}

A key not listed has no scope and is refused. A file that is missing, not JSON, not exactly this shape, or that names a
document, a read, a service or a key id it should not, is refused whole: no part of it is applied and every machine call
answers 503 until it is fixed (owner routes do not depend on it). `lease` lists the account refs a key may lease;
`services` lists the service names a key may report health for.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Final

DOCS: Final = ("radar", "options", "journal", "snapshot", "order_events", "health", "disarm", "research", "alerts")
READS: Final = (
    "focus",
    "edition",
    "snapshot",
    "orders",
    "positions",
    "audit",
    "tca",
    "drift",
    "health",
    "sse",
    "control",
)
KEY_ID_RE: Final = re.compile(r"[a-z][a-z0-9-]{1,39}")
_FIELDS: Final = frozenset({"ingest", "read", "lease", "services"})
_LABEL: Final = re.compile(r"[a-z][a-z0-9-]{1,39}")


@dataclass(frozen=True)
class KeyScope:
    ingest: frozenset[str] = frozenset()
    read: frozenset[str] = frozenset()
    lease: frozenset[str] = frozenset()
    services: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Scopes:
    ok: bool
    keys: dict[str, KeyScope] = field(default_factory=dict)
    reason: str = ""  # a fixed code when not ok


def _bad(reason: str) -> Scopes:
    return Scopes(False, {}, reason)


def _names(value: object, allowed: tuple[str, ...] | None, pattern: re.Pattern[str] | None) -> frozenset[str] | None:
    if not isinstance(value, list) or len(value) > 32 or any(not isinstance(x, str) for x in value):
        return None
    out = frozenset(value)
    if len(out) != len(value):
        return None
    if allowed is not None and not out <= set(allowed):
        return None
    if pattern is not None and any(not pattern.fullmatch(x) for x in out):
        return None
    return out


def parse_scopes(raw: str | None) -> Scopes:
    if raw is None or not raw.strip():
        return _bad("SCOPES_MISSING")
    try:
        data = json.loads(raw)
    except ValueError:
        return _bad("SCOPES_NOT_JSON")
    if not isinstance(data, dict) or set(data) != {"keys"} or not isinstance(data["keys"], dict) or not data["keys"]:
        return _bad("SCOPES_SHAPE")
    keys: dict[str, KeyScope] = {}
    for key_id, entry in data["keys"].items():
        if not isinstance(key_id, str) or not KEY_ID_RE.fullmatch(key_id):
            return _bad("SCOPES_BAD_KEY_ID")
        if not isinstance(entry, dict) or not set(entry) <= _FIELDS or not entry:
            return _bad("SCOPES_BAD_ENTRY")
        parsed = {
            "ingest": _names(entry.get("ingest", []), DOCS, None),
            "read": _names(entry.get("read", []), READS, None),
            "lease": _names(entry.get("lease", []), None, _LABEL),
            "services": _names(entry.get("services", []), None, _LABEL),
        }
        if any(v is None for v in parsed.values()):
            return _bad("SCOPES_BAD_ENTRY")
        ingest, read, lease, services = (parsed[k] or frozenset() for k in ("ingest", "read", "lease", "services"))
        if "health" in ingest and not services:
            return _bad("SCOPES_HEALTH_NEEDS_SERVICES")
        if not (ingest or read or lease):
            return _bad("SCOPES_EMPTY_ENTRY")
        keys[key_id] = KeyScope(ingest, read, lease, services)
    return Scopes(True, keys)
