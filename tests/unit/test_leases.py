"""Leases: one writer per account, a fencing token that only goes up, compare-and-set transitions (H2)."""

from __future__ import annotations

import json
from typing import Any

from quantdesk_api import contracts
from tests.conftest import World


def acquire(w: World, holder: str, key: str = "gateway-1", ttl: int = 30, ref: str = "live-main") -> Any:
    return w.post("/lease/acquire", {"account_ref": ref, "holder": holder, "ttl_s": ttl}, key)


def renew(w: World, holder: str, token: int, key: str = "gateway-1", ttl: int = 30) -> Any:
    return w.post("/lease/renew", {"account_ref": "live-main", "holder": holder, "token": token, "ttl_s": ttl}, key)


def release(w: World, holder: str, token: int, key: str = "gateway-1") -> Any:
    return w.post("/lease/release", {"account_ref": "live-main", "holder": holder, "token": token}, key)


def test_lease_first_token_is_one_and_the_answer_is_a_control_lease_record(world: World) -> None:
    r = acquire(world, "execution-a")
    assert r.status_code == 200
    rec = r.json()
    assert rec["token"] == 1 and rec["holder"] == "execution-a" and rec["type"] == "lease"
    assert contracts.errors("control", rec) == []
    assert rec["expires_at"] == "2026-12-01T15:00:30+00:00"


def test_lease_a_second_holder_is_refused_while_the_first_is_live(world: World) -> None:
    acquire(world, "execution-a")
    world.clock.advance(1)
    r = acquire(world, "execution-b", key="clone")
    assert r.status_code == 409 and r.json()["error"] == "LEASE_HELD"


def test_lease_same_holder_acquire_again_keeps_its_token(world: World) -> None:
    acquire(world, "execution-a")
    world.clock.advance(5)
    r = acquire(world, "execution-a")
    assert r.status_code == 200 and r.json()["token"] == 1 and r.json()["expires_at"] == "2026-12-01T15:00:35+00:00"


def test_lease_fencing_an_expired_holder_cannot_renew_after_a_takeover(world: World) -> None:
    assert acquire(world, "execution-a").json()["token"] == 1
    world.clock.advance(31)  # a's lease has lapsed (a was paused)
    took = acquire(world, "execution-b", key="clone")
    assert took.status_code == 200 and took.json()["token"] == 2
    stale = renew(world, "execution-a", 1)  # a wakes up holding token 1
    assert stale.status_code == 409 and stale.json()["error"] == "LEASE_LOST"
    assert renew(world, "execution-a", 2).status_code == 409  # nor with b's token under a's name
    ok = renew(world, "execution-b", 2, key="clone")
    assert ok.status_code == 200 and ok.json()["token"] == 2


def test_lease_an_expired_lease_cannot_be_renewed_even_by_its_holder(world: World) -> None:
    acquire(world, "execution-a")
    world.clock.advance(31)
    assert renew(world, "execution-a", 1).status_code == 409


def test_lease_the_token_never_resets_on_release_or_expiry(world: World) -> None:
    assert acquire(world, "execution-a").json()["token"] == 1
    rel = release(world, "execution-a", 1)
    assert rel.status_code == 200 and rel.json()["expires_at"] == "2026-12-01T15:00:00+00:00"
    assert renew(world, "execution-a", 1).status_code == 409  # released: no longer live
    world.clock.advance(1)  # an identical signed request inside one second is a replay
    assert release(world, "execution-a", 1).status_code == 200  # releasing twice is harmless
    world.clock.advance(1)
    again = acquire(world, "execution-a")  # the same holder takes it back: a new token
    assert again.json()["token"] == 2
    world.clock.advance(60)
    assert acquire(world, "execution-b", key="clone").json()["token"] == 3


def test_lease_release_by_a_stranger_or_with_an_old_token_changes_nothing(world: World) -> None:
    acquire(world, "execution-a")
    assert release(world, "execution-b", 1).status_code == 409
    assert release(world, "execution-a", 9).status_code == 409
    world.clock.advance(1)
    assert acquire(world, "execution-b", key="clone").status_code == 409  # still held by a


def test_lease_check_returns_the_current_record(world: World) -> None:
    assert world.get("/lease/live-main", "gateway-1").status_code == 404
    acquire(world, "execution-a")
    got = world.get("/lease/live-main", "gateway-1").json()
    assert got["holder"] == "execution-a" and got["token"] == 1


def test_lease_needs_a_scoped_machine_key_and_a_known_account(world: World) -> None:
    assert acquire(world, "execution-a", key="routine").status_code == 403  # no lease scope
    assert acquire(world, "execution-a", key="console").status_code == 403
    assert acquire(world, "execution-a", ref="other-acct").status_code == 403  # not in the key's scope
    world.scopes["keys"]["gateway-1"]["lease"] = ["live-main", "other-acct"]
    world.runtime.scopes_path.write_text(json.dumps(world.scopes))
    world.clock.advance(1)
    assert acquire(world, "execution-a", ref="other-acct").json()["error"] == "UNKNOWN_ACCOUNT_REF"
    # the owner's Access JWT is not a machine key and does not lease
    assert (
        world.client.post(
            "/lease/acquire",
            json={"account_ref": "live-main", "holder": "execution-a", "ttl_s": 10},
            headers=world.owner(),
        ).status_code
        == 401
    )


def test_lease_ttl_is_bounded_and_requests_are_closed(world: World) -> None:
    assert acquire(world, "execution-a", ttl=4).json()["error"] == "LEASE_TTL_OUT_OF_RANGE"
    assert acquire(world, "execution-a", ttl=121).json()["error"] == "LEASE_TTL_OUT_OF_RANGE"
    r = world.post(
        "/lease/acquire", {"account_ref": "live-main", "holder": "execution-a", "ttl_s": 10, "extra": 1}, "gateway-1"
    )
    assert r.status_code == 422
    assert (
        world.post(
            "/lease/acquire", {"account_ref": "live-main", "holder": "Bad Holder", "ttl_s": 10}, "gateway-1"
        ).status_code
        == 422
    )


def test_lease_uses_the_server_clock_never_the_callers(world: World) -> None:
    acquire(world, "execution-a", ttl=10)
    world.clock.advance(11)
    # a request signed with a time 200 s in the future (inside the HMAC window) still sees the lease as expired
    r = world.post(
        "/lease/renew",
        {"account_ref": "live-main", "holder": "execution-a", "token": 1, "ttl_s": 10},
        "gateway-1",
        ts=world.clock.ts + 200,
    )
    assert r.status_code == 409
