"""The keys, scopes and JWKS files are parsed once per version of the file, and `/health` reuses its audit check for a
few seconds. Every refusal that a changed or removed file must cause still happens on the very next call."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from quantdesk_api import audit, cfaccess, filecache, health, security
from quantdesk_api.filecache import FileCache
from tests.conftest import World, options_edition

_AGED: set[tuple[int, int]] = set()  # (inode, ctime) of files `age` set back and nothing changed since


def age(path: Path, seconds: float = 60.0) -> None:
    """Make `path` look last written `seconds` ago: a just-written file is deliberately never served from memory.
    `os.utime` sets the ctime to now, which the cache rightly counts as a change; the fixture below reads such a file's
    change time as its mtime until it is written again (a write moves the ctime)."""
    t = time.time() - seconds
    os.utime(path, (t, t))
    st = path.stat()
    _AGED.add((st.st_ino, st.st_ctime_ns))


@pytest.fixture(autouse=True)
def _aged_files_count_as_settled(monkeypatch: pytest.MonkeyPatch) -> None:
    real = filecache._changed_ns

    def changed(st: os.stat_result) -> int:
        return st.st_mtime_ns if (st.st_ino, st.st_ctime_ns) in _AGED else real(st)

    monkeypatch.setattr(filecache, "_changed_ns", changed)


def count_calls(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[int]:
    calls: list[int] = []
    real = getattr(module, name)

    def spy(*a: Any, **k: Any) -> Any:
        calls.append(1)
        return real(*a, **k)

    monkeypatch.setattr(module, name, spy)
    return calls


def keys_path(w: World) -> Path:
    return w.runtime.secrets_dir / "qd_ingest_keys"


# ---- the cache itself -----------------------------------------------------------------------------------------------


def test_file_cache_loads_once_per_version_of_a_settled_file(tmp_path: Path) -> None:
    f = tmp_path / "f.json"
    f.write_text("1")
    age(f)
    cache, loads = FileCache(), []

    def load() -> str:
        loads.append(1)
        return f.read_text()

    assert [cache.get("a", f, load) for _ in range(5)] == ["1"] * 5 and len(loads) == 1
    assert cache.get("b", f, load) == "1" and len(loads) == 2  # another parser of the same path has its own entry
    f.write_text("2")  # same size; the mtime moves
    age(f, 30)
    assert cache.get("a", f, load) == "2" and cache.get("a", f, load) == "2" and len(loads) == 3
    other = tmp_path / "g.json"
    other.write_text("3")
    os.utime(other, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns))
    other.replace(f)  # same size and the same mtime, another inode: an atomic replace is still seen
    assert cache.get("a", f, load) == "3" and len(loads) == 4


def test_file_cache_never_trusts_a_file_written_a_moment_ago(tmp_path: Path) -> None:
    f = tmp_path / "f.json"
    f.write_text("1")
    cache, loads = FileCache(), []

    def load() -> str:
        loads.append(1)
        return f.read_text()

    assert [cache.get("a", f, load) for _ in range(3)] == ["1"] * 3 and len(loads) == 3


def test_file_cache_drops_the_entry_when_the_file_is_gone_or_the_loader_fails(tmp_path: Path) -> None:
    f = tmp_path / "f.json"
    f.write_text("1")
    age(f)
    cache = FileCache()
    assert cache.get("a", f, f.read_text) == "1"
    f.unlink()
    with pytest.raises(OSError):
        cache.get("a", f, f.read_text)  # never the last good copy
    f.write_text("2")
    age(f)

    def boom() -> str:
        raise ValueError("bad")

    with pytest.raises(ValueError):
        cache.get("a", f, boom)
    assert cache.get("a", f, f.read_text) == "2"


def test_file_cache_sees_a_symlink_put_in_place_of_the_file(tmp_path: Path) -> None:
    f, real = tmp_path / "f.json", tmp_path / "real.json"
    f.write_text("1")
    age(f)
    cache, loads = FileCache(), []

    def load() -> str:
        loads.append(1)
        return "link" if f.is_symlink() else f.read_text()

    assert cache.get("a", f, load) == "1"
    f.rename(real)  # the same inode, size and mtime, now reached through a link
    f.symlink_to(real)
    assert cache.get("a", f, load) == "link" and len(loads) == 2


# ---- machine keys and scopes ---------------------------------------------------------------------------------------


def test_the_keys_and_scopes_files_are_parsed_once_for_many_requests(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    age(keys_path(world))
    age(world.runtime.scopes_path)
    world.post("/ingest/options", options_edition(), "routine")
    keys = count_calls(monkeypatch, security, "load_ingest_keys")
    scopes = count_calls(monkeypatch, security, "parse_scopes")
    for _ in range(6):
        assert world.get("/api/focus", "clone").status_code == 200
    assert len(keys) == 0 and len(scopes) == 0  # the request before the spies filled the cache
    assert world.get("/health", "console").status_code == 200  # and the health checks read the same entries
    assert len(keys) == 0 and len(scopes) == 0


def test_a_key_removed_from_the_file_is_refused_on_the_next_request(world: World) -> None:
    age(keys_path(world))
    world.post("/ingest/options", options_edition(), "routine")
    assert world.get("/api/focus", "clone").status_code == 200
    kept = {k: v for k, v in world.keys.items() if k != "clone"}
    keys_path(world).write_text(json.dumps(kept))
    age(keys_path(world), 30)  # settled, and still caught: the mtime and size changed
    assert world.get("/api/focus", "clone").status_code == 401
    assert world.get("/api/focus", "console").status_code == 200
    rotated = {**kept, "clone": "0" * 48}  # the same length as the old secret
    keys_path(world).write_text(json.dumps(rotated))
    age(keys_path(world), 20)
    assert world.get("/api/focus", "clone").status_code == 401  # signed with the old secret
    keys_path(world).unlink()
    assert world.get("/api/focus", "console").status_code == 503  # no file: refused, not the last good copy
    assert world.get("/api/focus", "console").json()["error"] == "KEYS_UNAVAILABLE"


def test_a_scope_change_or_a_missing_scopes_file_applies_on_the_next_request(world: World) -> None:
    path = world.runtime.scopes_path
    age(path)
    world.post("/ingest/options", options_edition(), "routine")
    assert world.get("/api/focus", "clone").status_code == 200
    scopes = json.loads(path.read_text())
    scopes["keys"]["clone"] = {"read": ["edition"]}
    path.write_text(json.dumps(scopes))
    age(path, 30)
    assert world.get("/api/focus", "clone").status_code == 403
    path.write_text("{")
    age(path, 20)
    assert world.get("/api/focus", "clone").status_code == 503
    path.unlink()
    r = world.get("/api/focus", "clone")
    assert r.status_code == 503 and r.json()["error"] == "SCOPES_UNAVAILABLE"
    api = world.client.get("/health", headers=world.owner()).json()["api"]
    assert {c["name"]: c["status"] for c in api["checks"]}["scopes"] == "down"


def test_the_jwks_file_is_parsed_once_and_a_replaced_file_is_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = world.state.config.access.jwks_path
    age(path)
    assert world.client.get("/control/state", headers=world.owner()).status_code == 200
    loads = count_calls(monkeypatch, cfaccess, "load_jwks")
    for _ in range(4):
        assert world.client.get("/control/state", headers=world.owner()).status_code == 200
    assert len(loads) == 0
    path.write_text(json.dumps({"keys": []}))
    age(path, 30)
    assert world.client.get("/control/state", headers=world.owner()).status_code == 503
    path.unlink()
    assert world.client.get("/control/state", headers=world.owner()).status_code == 503


# ---- /health --------------------------------------------------------------------------------------------------------


def test_health_reuses_its_audit_check_for_a_few_seconds_and_redoes_it_on_a_new_head(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.control("kill", {"state": 1, "scope": "root"})
    verifies = count_calls(monkeypatch, audit, "verify")
    for _ in range(4):
        assert world.get("/health", "console").status_code == 200
    assert len(verifies) == 1
    world.clock.advance(health.AUDIT_TTL_S - 1)
    world.get("/health", "console")
    assert len(verifies) == 1
    world.clock.advance(1)
    world.get("/health", "console")
    assert len(verifies) == 2  # the verdict has aged out
    world.control("kill", {"state": 2, "scope": "root"})  # a new head row
    world.get("/health", "console")
    assert len(verifies) == 3  # verified again at once, inside the window
    world.clock.advance(-3600)  # a clock that went backwards never extends a verdict
    world.get("/health", "console")
    assert len(verifies) == 4


def test_health_shows_a_broken_chain_once_the_short_verdict_has_aged(world: World) -> None:
    from sqlalchemy import update

    from quantdesk_api.models import AuditRow

    for state in (1, 2, 3):
        world.control("kill", {"state": state, "scope": "root"})

    def chain() -> str:
        api = world.client.get("/health", headers=world.owner()).json()["api"]
        return str({c["name"]: c["status"] for c in api["checks"]}["audit_chain"])

    assert chain() == "ok"
    with world.state.session_factory() as s:
        s.execute(update(AuditRow).where(AuditRow.seq == 2).values(actor="someone-else"))
        s.commit()
    world.clock.advance(health.AUDIT_TTL_S)
    assert chain() == "down"
    assert world.get("/audit/verify", "console").json()["ok"] is False  # the full check never uses the verdict


def test_file_cache_stores_nothing_read_while_the_file_was_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A coarse filesystem: the second write lands in the same mtime and ctime tick, so the identity cannot tell the two
    # versions apart. Only the rule that a read made while the file was settling is never kept stops the stale copy.
    f = tmp_path / "f.json"
    f.write_text("1")
    real_identity = filecache._identity

    def coarse(path: Path) -> Any:
        seen = real_identity(path)
        return None if seen is None else ((*seen[0][:5], 0, 0), seen[1])

    monkeypatch.setattr(filecache, "_identity", coarse)
    cache = FileCache()
    assert cache.get("a", f, f.read_text) == "1"  # read inside the settle time
    f.write_text("2")  # same size, the same tick
    later = time.time_ns() + 30 * 10**9
    monkeypatch.setattr(filecache, "time", type("Clock", (), {"time_ns": staticmethod(lambda: later)}))
    assert cache.get("a", f, f.read_text) == "2"


def test_file_cache_counts_a_change_by_its_ctime_even_with_the_mtime_set_back(tmp_path: Path) -> None:
    f = tmp_path / "f.json"
    f.write_text("1")
    old = time.time() - 60
    os.utime(f, (old, old))  # `cp -p` / `touch -r`: an old mtime on a file changed just now
    cache, loads = FileCache(), []

    def load() -> str:
        loads.append(1)
        return f.read_text()

    assert [cache.get("a", f, load) for _ in range(3)] == ["1"] * 3 and len(loads) == 3  # never kept while settling


def test_file_cache_sees_an_in_place_rewrite_that_restores_the_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = tmp_path / "f.json"
    f.write_text("1")
    age(f)
    cache = FileCache()
    assert cache.get("a", f, f.read_text) == "1"
    st = f.stat()
    f.write_text("2")  # same inode and size; the old mtime put back afterwards: only the ctime moved
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    later = time.time_ns() + 30 * 10**9  # read once the rewrite has settled: only the identity can catch it now
    monkeypatch.setattr(filecache, "time", type("Clock", (), {"time_ns": staticmethod(lambda: later)}))
    assert cache.get("a", f, f.read_text) == "2"
