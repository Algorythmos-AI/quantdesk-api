"""Policy file, scopes file, secrets from files only, Postgres only."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from quantdesk_core.config import ConfigError

from quantdesk_api import config
from quantdesk_api.config import StartupError, database_url, load_config, load_ingest_keys
from quantdesk_api.scopes import parse_scopes
from tests.conftest import DEFAULT_SCOPES, World, api_config

SRC = Path(__file__).resolve().parents[2] / "src" / "quantdesk_api"


def test_the_policy_file_is_required_and_closed(tmp_path: Path) -> None:
    good = api_config(tmp_path / "jwks.json")
    p = tmp_path / "api.json"
    p.write_text(json.dumps(good))
    assert load_config(p).access.issuer == "https://testteam.cloudflareaccess.com"
    for broken in (
        {k: v for k, v in good.items() if k != "ceilings"},  # no ceilings: no arming, and no defaults to hide it
        {**good, "extra": 1},
        {**good, "ceilings": {**good["ceilings"], "max_arm_hours": 25}},
        {**good, "ceilings": {k: v for k, v in good["ceilings"].items() if k != "max_gross_usd"}},
        {**good, "account_refs": ["live-1234"]},  # an account ref may not hold a run of four digits
        {**good, "engines": ["Bad Engine"]},
        {**good, "expected_services": {}},
    ):
        p.write_text(json.dumps(broken))
        with pytest.raises(StartupError) as e:
            load_config(p)
        assert e.value.code == "CONFIG_INVALID"
    with pytest.raises(StartupError) as e:
        load_config(tmp_path / "missing.json")
    assert e.value.code == "CONFIG_UNREADABLE"


def test_scopes_parse_strictly() -> None:
    assert parse_scopes(json.dumps(DEFAULT_SCOPES)).ok
    bad: list[object] = [
        None, "", "{", "[]", {}, {"keys": {}}, {"keys": {"Bad Key": {"read": ["focus"]}}}, {"keys": {"k1": {}}},
        {"keys": {"k1": {"ingest": ["nonsense"]}}}, {"keys": {"k1": {"read": ["nonsense"]}}},
        {"keys": {"k1": {"ingest": ["radar"], "extra": []}}}, {"keys": {"k1": {"ingest": ["health"]}}},
        {"keys": {"k1": {"ingest": ["radar", "radar"]}}},
        {"keys": {"k1": {"ingest": []}}}, {"extra": 1, "keys": {"k1": {"read": ["focus"]}}},
    ]  # fmt: skip
    for raw in bad:
        text = raw if isinstance(raw, str) or raw is None else json.dumps(raw)
        got = parse_scopes(text)
        assert not got.ok and got.keys == {} and re.fullmatch(r"SCOPES_[A-Z_]+", got.reason), raw


@given(st.text(max_size=200))
def test_scopes_never_allow_anything_from_garbage(text: str) -> None:
    got = parse_scopes(text)
    assert got.ok is False or all(k for k in got.keys)


def test_the_database_url_is_postgres_only_and_the_password_comes_from_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"QD_DB_HOST": "postgres", "QD_DB_NAME": "quantdesk", "QD_DB_USER": "qd_api"}
    (tmp_path / "qd_api_db_password").write_text("from-the-file\n")
    monkeypatch.setenv("QD_API_DB_PASSWORD", "from-the-environment")  # never read
    monkeypatch.setenv("PGPASSWORD", "from-the-environment")
    url = database_url(env, tmp_path)
    assert url.drivername == "postgresql+psycopg" and url.password == "from-the-file" and url.host == "postgres"
    with pytest.raises(StartupError, match="DB_NOT_CONFIGURED"):
        database_url({}, tmp_path)
    (tmp_path / "qd_api_db_password").unlink()
    with pytest.raises(StartupError, match="DB_PASSWORD_MISSING"):
        database_url(env, tmp_path)


def test_the_ingest_keys_file_must_be_a_map_of_non_empty_strings(tmp_path: Path) -> None:
    f = tmp_path / "qd_ingest_keys"
    f.write_text(json.dumps({"gateway-1": "s3cr3t"}))
    assert load_ingest_keys(tmp_path) == {"gateway-1": "s3cr3t"}
    for bad in ("{}", "[]", "nope", json.dumps({"k": ""}), json.dumps({"k": 5}), ""):
        f.write_text(bad)
        with pytest.raises(ConfigError):
            load_ingest_keys(tmp_path)
    f.unlink()
    with pytest.raises(ConfigError):
        load_ingest_keys(tmp_path)


def test_runtime_never_builds_a_sqlite_url_and_reads_no_secret_from_the_environment() -> None:
    """The unit layer's SQLite engine lives under tests/ only (brief rule 1: no fixture switch in anything that ships)."""
    text = "\n".join(p.read_text() for p in SRC.rglob("*.py"))
    assert "sqlite://" not in text and "create_engine(" not in text.replace("create_engine(url", "")
    assert not re.search(r"os\.environ\[|os\.getenv|dotenv|load_dotenv", text)
    assert 'environ.get("QD_DB_PASSWORD' not in text
    assert config.SECRET_INGEST_KEYS.startswith("qd_") and config.SECRET_TOTP.startswith("qd_")


def test_secret_names_are_core_style_qd_files(world: World) -> None:
    for name in (
        config.SECRET_INGEST_KEYS,
        config.SECRET_TOTP,
        config.SECRET_TELEGRAM_TOKEN,
        config.SECRET_TELEGRAM_CHAT,
        config.SECRET_PUSHOVER_TOKEN,
        config.SECRET_PUSHOVER_USER,
        config.SECRET_HC,
        config.SECRET_DB,
    ):
        assert re.fullmatch(r"qd_[a-z0-9_]{1,60}", name)


def test_the_pushover_secret_names_are_the_files_core_reads(world: World) -> None:
    from quantdesk_core import pushover

    assert (config.SECRET_PUSHOVER_TOKEN, config.SECRET_PUSHOVER_USER) == (pushover.TOKEN_FILE, pushover.USER_FILE)
