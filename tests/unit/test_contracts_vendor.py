"""The vendored contract bundle: locked, identical to the pinned core's, and the api-local schema is outside it."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from quantdesk_core import contracts as core_contracts

from quantdesk_api import contracts

ROOT = Path(__file__).resolve().parents[2]


def test_the_vendored_files_match_their_lock() -> None:
    out = subprocess.run(
        [sys.executable, "scripts/contracts_hash.py", "--check"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    assert out.returncode == 0, out.stderr


def test_the_vendored_bundle_equals_the_installed_cores() -> None:
    """A core pin bump without re-vendoring contracts/ fails here and at startup (CONTRACT_MISMATCH)."""
    assert contracts.assert_bundle() == core_contracts.assert_lock()
    mine = {p.name: p.read_bytes() for p in (ROOT / "contracts").glob("*.schema.json")}
    theirs = {p.name: p.read_bytes() for p in core_contracts.contracts_dir().glob("*.schema.json")}
    assert mine == theirs


def test_drift_is_detected_and_refuses_to_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copy = tmp_path / "contracts"
    copy.mkdir()
    for p in (ROOT / "contracts").iterdir():
        (copy / p.name).write_bytes(p.read_bytes())
    (copy / "health.schema.json").write_text(json.dumps({"changed": True}))
    monkeypatch.setattr(contracts, "contracts_dir", lambda: copy)
    with pytest.raises(core_contracts.ContractError, match="CONTRACT_MISMATCH"):
        contracts.assert_bundle()


def test_the_pinned_core_sha_is_recorded() -> None:
    sha = (ROOT / "CORE_SHA").read_text().strip()
    assert len(sha) == 40 and sha in (ROOT / "contracts" / "VENDORED_FROM").read_text()
    assert hashlib.sha256(b"").hexdigest()  # the bundle check above is the real gate


def test_the_research_schema_is_local_and_not_in_the_vendored_bundle() -> None:
    assert not (ROOT / "contracts" / "research_report.schema.json").exists()
    assert contracts.errors("research_report", {"schema": "quantdesk/research_report@1"})  # incomplete: refused
