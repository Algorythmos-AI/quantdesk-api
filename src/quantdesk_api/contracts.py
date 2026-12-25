"""The vendored contract bundle, checked against its lock and against the quantdesk-core this api is pinned to.

`contracts/` is a verbatim copy of quantdesk-core's bundle (`contracts/VENDORED_FROM` names the commit). Three checks
keep it honest: `make contracts` (files against `contracts.lock.json`), `assert_bundle()` at startup (lock, and the
digest equals the installed core's, so core and this api never disagree about a document), and a unit test. Validation
runs against these vendored files, so what is vendored is exactly what is enforced.

`schemas/report.schema.json` is quantdesk-research's report contract (tca, attribution, drift, replay_parity), copied unchanged;
`schemas/research_report.schema.json` is the api-local gate report; `schemas/arm_taken.schema.json` is the api-local
take report of an automatic arming; `schemas/auto_suspended.schema.json` is the api-local report of the order service's
suspended marker. None of the four is part of the core bundle.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Final

from jsonschema import Draft202012Validator
from quantdesk_core import contracts as core_contracts

LOCAL_NAMES: Final = ("research_report", "report", "arm_taken", "auto_suspended")
_LOCAL_DIR: Final = Path(__file__).resolve().parent / "schemas"


def contracts_dir() -> Path:
    """The installed bundle (`_contracts` in the wheel), or the repository's `contracts/` in a source checkout."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "_contracts", here.parent.parent / "contracts"):
        if (candidate / core_contracts.LOCK_NAME).is_file():
            return candidate
    raise core_contracts.ContractError("CONTRACT_MISMATCH", "vendored contracts not found")


@functools.cache
def _validator(name: str) -> Draft202012Validator:
    if name in LOCAL_NAMES:
        path = _LOCAL_DIR / f"{name}.schema.json"
    elif name in core_contracts.NAMES:
        path = contracts_dir() / f"{name}.schema.json"
    else:
        raise core_contracts.ContractError("CONTRACT_UNKNOWN", name)
    schema: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def errors(name: str, doc: object) -> list[str]:
    """Every way `doc` breaks contract `name`: JSON paths and the failing keyword, never values."""
    return sorted(f"{e.json_path}: {e.validator}" for e in _validator(name).iter_errors(doc))


def assert_bundle() -> str:
    """The bundle digest, after checking the vendored files against their lock and against core's own bundle.
    Raises ContractError (CONTRACT_MISMATCH) on any drift."""
    vendored = core_contracts.assert_lock(contracts_dir())
    installed = core_contracts.assert_lock()
    if vendored != installed:
        raise core_contracts.ContractError("CONTRACT_MISMATCH", "vendored contracts differ from the installed core's")
    return vendored
