"""The control audit chain: linked, verifiable, tamper-evident, fork-proof; the anchor job."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from quantdesk_core.ledger import GENESIS, verify_chain
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError

from quantdesk_api import audit, jobs
from quantdesk_api.models import AuditAnchor, AuditRow
from tests.conftest import NOW, World


def put(w: World, n: int = 1, action: str = "kill") -> None:
    with w.state.session_factory() as s:
        for i in range(n):
            audit.append(
                s, now=NOW + dt.timedelta(seconds=i), actor="owner", action=action, payload={"i": i, "usd": 1.5}
            )
        s.commit()


def test_audit_chain_links_every_row_to_the_one_before(world: World) -> None:
    put(world, 5)
    with world.state.session_factory() as s:
        rows = list(s.execute(select(AuditRow).order_by(AuditRow.seq)).scalars())
        assert [r.seq for r in rows] == [1, 2, 3, 4, 5] and rows[0].prev_hash == GENESIS
        assert all(rows[i].prev_hash == rows[i - 1].hash for i in range(1, 5))
        assert audit.verify(s) == [] and audit.head(s) == (5, rows[-1].hash)
        assert audit.verify(s, start=3, stop=4) == []


def test_audit_an_edit_in_the_middle_breaks_the_chain_at_that_row(world: World) -> None:
    put(world, 5)
    with world.engine.begin() as c:
        c.execute(update(AuditRow).where(AuditRow.seq == 3).values(actor="intruder"))
    with world.state.session_factory() as s:
        breaks = audit.verify(s)
    assert any("row 3: hash does not match" in b for b in breaks)


def test_audit_a_deleted_row_is_reported(world: World) -> None:
    put(world, 5)
    with world.engine.begin() as c:
        c.execute(delete(AuditRow).where(AuditRow.seq == 3))
    with world.state.session_factory() as s:
        assert any("row 3: missing" in b for b in audit.verify(s))


def test_audit_a_rewritten_row_with_a_recomputed_hash_still_breaks_the_next_link(world: World) -> None:
    put(world, 4)
    with world.state.session_factory() as s:
        r = s.get(AuditRow, 2)
        assert r is not None
        new_hash = audit.row_hash(
            r.seq, r.ts, "intruder", r.action, r.account_ref, r.scope, r.engine, r.payload, r.prev_hash
        )
    with world.engine.begin() as c:
        c.execute(update(AuditRow).where(AuditRow.seq == 2).values(actor="intruder", hash=new_hash))
    with world.state.session_factory() as s:
        assert any("row 3: prev_hash" in b for b in audit.verify(s))


def test_audit_the_chain_cannot_fork(world: World) -> None:
    put(world, 2)
    with world.state.session_factory() as s:
        prior = s.get(AuditRow, 1)
        assert prior is not None
        s.add(AuditRow(seq=3, ts="x", actor="a", action="kill", payload="{}", prev_hash=prior.hash, hash="f" * 64))
        with pytest.raises(IntegrityError):  # row 2 already extends row 1: a second child of row 1 is refused
            s.flush()


def test_audit_a_lost_race_retries_on_the_new_head(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    put(world, 1)
    real_head = audit.head
    calls = {"n": 0}

    def stale_head(session):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return (0, GENESIS) if calls["n"] == 1 else real_head(session)  # the first look sees a head that is gone

    monkeypatch.setattr(audit, "head", stale_head)
    with world.state.session_factory() as s:
        row = audit.append(s, now=NOW, actor="owner", action="kill", payload={})
        s.commit()
    assert row.seq == 2 and calls["n"] >= 2


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(2, 12), victim=st.integers(1, 12), field=st.sampled_from(["actor", "action", "payload", "ts"]))
def test_audit_property_any_single_change_to_a_row_is_detected(world: World, n: int, victim: int, field: str) -> None:
    with world.engine.begin() as c:
        c.execute(delete(AuditRow))
    put(world, n)
    with world.state.session_factory() as s:
        assert audit.verify(s) == []
    seq = (victim - 1) % n + 1
    with world.engine.begin() as c:
        c.execute(text(f"UPDATE audit SET {field} = {field} || 'x' WHERE seq = :s"), {"s": seq})
    with world.state.session_factory() as s:
        assert audit.verify(s) != []


def test_audit_endpoint_pages_rows_and_reports_the_window(world: World) -> None:
    put(world, 6)
    page = world.get("/audit?limit=3", "console").json()
    assert page["head"]["seq"] == 6 and page["window_ok"] and [r["seq"] for r in page["rows"]] == [6, 5, 4]
    older = world.get("/audit?limit=3&before_seq=4", "console").json()
    assert [r["seq"] for r in older["rows"]] == [3, 2, 1]
    assert world.get("/audit/verify", "console").json()["ok"] is True
    with world.engine.begin() as c:
        c.execute(update(AuditRow).where(AuditRow.seq == 2).values(actor="intruder"))
    assert world.get("/audit/verify", "console").json()["ok"] is False
    assert world.get("/audit?limit=6", "console").json()["window_ok"] is False


def test_audit_every_owner_action_is_one_row_with_actor_time_and_prev_hash(world: World) -> None:
    world.control("kill", {"state": 2, "scope": "root"})
    world.control("disarm", {"account_ref": "live-main"})
    rows = world.client.get("/audit", headers=world.owner()).json()["rows"]
    assert [r["action"] for r in rows] == ["disarm", "kill"]
    assert (
        rows[1]["actor"] == "owner"
        and rows[1]["ts"].startswith("2026-12-01T15:00:00")
        and rows[1]["prev_hash"] == GENESIS
    )
    assert json.loads(rows[1]["payload"])["record"]["state"] == 2


# ---- the daily anchor ------------------------------------------------------------------------------------------


def test_anchor_job_records_the_head_and_a_chained_anchor_file(world: World) -> None:
    put(world, 3)
    assert jobs.run_anchor(world.state) == 0
    with world.state.session_factory() as s:
        a = s.execute(select(AuditAnchor)).scalar_one()
        assert a.seq == 3 and a.chain_ok
    path = world.runtime.data_dir / jobs.ANCHORS_FILE
    assert verify_chain(path) == []
    assert json.loads(path.read_text().splitlines()[-1])["seq"] == 3


def test_anchor_job_detects_a_cut_tail_and_a_rewritten_row(world: World) -> None:
    put(world, 4)
    assert jobs.run_anchor(world.state) == 0
    with world.engine.begin() as c:
        c.execute(delete(AuditRow).where(AuditRow.seq == 4))  # the tail is cut: the chain still verifies by itself
    with world.state.session_factory() as s:
        assert audit.verify(s) == []
    world.clock.advance(86400)
    assert jobs.run_anchor(world.state) == 1  # but the previous anchor no longer finds its row
    with world.state.session_factory() as s:
        assert s.execute(select(func.count()).select_from(AuditAnchor)).scalar_one() == 2


def test_anchor_job_pages_and_fails_loudly_on_a_break(world: World, tmp_path: Path) -> None:
    from pydantic import SecretStr
    from quantdesk_core.alerts import Alerts
    from quantdesk_core.telegram import TelegramTarget

    sent: list[str] = []

    class Spy(Alerts):
        def _deliver(self, title: str, message: str, priority: int, key: str, *a: Any, **k: Any) -> str:
            sent.append(f"{priority}:{message}")
            return "sent"

    put(world, 3)
    with world.engine.begin() as c:
        c.execute(update(AuditRow).where(AuditRow.seq == 2).values(actor="intruder"))
    assert (
        jobs.run_anchor(
            world.state,
            alerts=Spy(tmp_path / "a", TelegramTarget.of(SecretStr("4242:fake-token-for-tests-only_x"), "-1007")),
        )
        == 1
    )
    assert sent and sent[0].startswith("5:") and "break" in sent[0]
