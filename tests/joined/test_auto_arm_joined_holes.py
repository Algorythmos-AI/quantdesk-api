"""Holes B and C2 with both real programs joined: this api (its own test world) and quantdesk-execution's real gateway
and api client, on one clock and one kill folder. No socket: the client's transport calls the app in process.

These tests need the other repository. They run when its `src` and `tests` folders are on PYTHONPATH and are skipped
otherwise:

    PYTHONPATH=../quantdesk-execution/src:../quantdesk-execution/tests pytest tests/joined

On this side the names are the api's own: the decision is `<New York date>.json` in the decisions folder
(`test_standing.ready`), the take is the `arm_taken` report, and the night's outcome is `auto.outcome`."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from quantdesk_core.clock import ET
from quantdesk_core.safety import DisarmReason

pytest.importorskip("quantdesk_execution.auto_arm", reason="quantdesk-execution's src is not on PYTHONPATH")
pytest.importorskip("unit.test_auto_arm_holes", reason="quantdesk-execution's tests are not on PYTHONPATH")

from quantdesk_execution.api_client import ApiClient  # type: ignore[import-not-found]
from quantdesk_execution.auto_arm import requester  # type: ignore[import-not-found]

from tests.conftest import World
from tests.unit import test_standing as proto
from tests.unit import test_standing_holes as holes
from unit import auto_arm_rig as xproto  # type: ignore[import-not-found]
from unit import test_auto_arm_holes as xholes

REF = "live-main"  # the rig's label for its one account; the environment on both sides is the paper one


class Joined:
    def __init__(self, world: World, tmp: Path) -> None:
        self.w = proto.setup(world, "paper", REF)
        g = proto.grant(self.w, account_ref=REF)
        assert g.status_code == 200, g.text
        self.sha = g.json()["record"]["figures_sha256"]
        self.w.scopes = {**self.w.scopes, "sha": self.sha}  # this world's own dict, never conftest's DEFAULT_SCOPES
        self.cut = False  # execution's disarm reports do not reach the api
        self.mute = False  # nothing execution posts reaches the api, whatever the route: its take report is lost
        self.tmp = tmp
        self.r = xproto.rig(tmp / "x", now=xproto.T - dt.timedelta(days=1))
        self.r.control = self.w.runtime.control_dir  # one kill folder, as on the host
        self.gate = self.client("gateway-1")
        self.job = self.client("auto-arm")
        self.r._arm_source = lambda: self.gate.arm_record(REF)
        self.r._at_hand = self.gate.last_auto  # the `auto` object that came with that answer
        self.r.take_sink = self.gate.report_take
        self.r._report = self.gate.report_disarm
        self.r.clock.t = xproto.T
        self.r.verify_pager()
        self.boot()

    def client(self, key_id: str) -> Any:
        def go(q: httpx.Request) -> httpx.Response:
            if self.cut and q.url.path == "/ingest/disarm":
                raise httpx.ConnectError("down")
            if self.mute and key_id == "gateway-1" and q.method == "POST":
                raise httpx.ConnectError("down")
            keep = {k: v for k, v in q.headers.items() if k.startswith("x-qd") or k == "content-type"}
            a = self.w.client.request(q.method, q.url.path, content=q.content, headers=keep)
            return httpx.Response(a.status_code, content=a.content)

        def now() -> float:
            return self.w.clock.t.timestamp()

        return ApiClient(
            "http://api",
            key_id,
            SecretStr(self.w.keys[key_id]),
            transport=httpx.MockTransport(go),
            clock=now,
        )

    def sync(self) -> None:
        self.w.clock.t = self.r.clock().astimezone(dt.UTC)

    def boot(self) -> None:
        """A new execution process on the same disk."""
        self.r.build()
        self.r.beat()
        self.sync()
        self.r.gw.poll()
        self.r.gw.poll()

    def tick(self, s: float = 2) -> None:
        xproto.later(self.r, s)
        self.sync()
        self.r.beat()
        self.r.gw.poll()

    def ask(self) -> str:
        """The night's one request, everything green: the request job reads the very decision the api reads, and sends
        with its own key."""
        self.sync()
        proto.market(self.w)
        decided = proto.decision(self.w, account_ref=REF, figures_sha256=self.sha)
        proto.decide(self.w, decided)
        got = requester.request(self.job, REF, self.w.runtime.decisions_dir, self.tmp, self.r.clock())
        return str(got.result)

    def confirm(self) -> None:
        self.r.beat()
        xholes.confirm(self.r, self.sha)

    def next_night(self) -> None:
        self.r.clock.t = (self.r.clock() + dt.timedelta(days=1)).astimezone(ET).replace(hour=9, minute=48, second=0)
        self.sync()
        self.r.verify_pager()
        self.tick(0)
        self.tick(1)


@pytest.fixture
def j(world: World, tmp_path: Path) -> Joined:
    return Joined(world, tmp_path)


@pytest.mark.parametrize("restart", [False, True], ids=["same_process", "after_a_restart"])
def test_hole_b_joined_a_disarm_the_api_never_heard_stops_the_next_nights_arming(j: Joined, restart: bool) -> None:
    """The prototype's own joined test calls this case a gap (`cut=True`). The api never learns of the disarm, so the
    next night it grants again; execution alone must refuse to take it, in the same process and in a new one."""
    assert j.ask() == "requested"
    j.tick()
    j.confirm()
    assert j.r.gw.armed()
    j.cut = True  # and it stays cut: no later report gets through either
    j.r.gw.disarm(DisarmReason.CLOCK_SKEW)
    j.tick()
    assert not j.r.gw.armed()
    if restart:
        j.boot()
    j.next_night()
    assert j.ask() == "requested"
    j.tick()
    assert (
        proto.rows(j.w, "disarm") == [] and len(proto.rows(j.w, "arm")) == 2
    )  # the api knew nothing and granted again
    assert not j.r.gw.armed()
    assert xholes.SUSPENDED_CODE in j.r.gw.arm_refused


@pytest.mark.parametrize("lost", [False, True], ids=["refusal_heard", "refusal_lost"])
def test_hole_c2_joined_an_arming_execution_refused_does_not_read_armed_after_the_deadline(
    j: Joined, lost: bool
) -> None:
    """Execution is suspended by a stop of its own and refuses the arming. The api, told so, serves none at once; when
    the word is lost it cannot know, and after 09:59 it must say what happened. (The lateness of 61 s this test once
    used is no ground of refusal in execution any more.)"""
    j.r.gw.auto.suspend("CLOCK_SKEW")
    j.mute = lost
    assert j.ask() == "requested"
    j.tick()
    assert not j.r.gw.armed() and xholes.SUSPENDED_CODE in j.r.gw.arm_refused
    assert proto.state(j.w)["arms"][0]["armed"] is lost
    while j.r.clock().astimezone(ET).time() <= holes.CONFIRM_BY:
        j.tick(30)
    st = proto.state(j.w)
    assert st["arms"][0]["armed"] is False
    assert st["auto"]["outcome"] == "did_not_arm"


def test_hole_c2_joined_a_lost_take_report_withdraws_the_arming_and_no_entry_is_accepted_at_ten(j: Joined) -> None:
    """Execution took the arming and was confirmed, but its report of the take never reached the api. At 09:59 the api
    withdraws the arming; execution reads none and drops it (that path exists); at 10:00 no entry is accepted and the
    night reads `did not arm`. It was not a stop of execution's own: no disarm row, no suspended marker."""
    j.mute = True
    assert j.ask() == "requested"
    j.tick()
    j.confirm()
    assert j.r.gw.armed()
    while j.r.clock().astimezone(ET).time() < dt.time(10, 0):
        j.tick(30)
    _doc, res = xholes.enter(j.r, "ABC")
    assert res.status == "refused", res.codes
    assert not j.r.gw.armed()
    st = proto.state(j.w)
    assert st["arms"][0]["armed"] is False and st["auto"]["outcome"] == "did_not_arm"
    assert proto.rows(j.w, "disarm") == [] and not (j.r.data / xholes.SUSPENDED_FILE).exists()
