"""Configuration: one policy file, one scopes file, secrets from `/run/secrets` files only.

Nothing here reads a secret from the environment. The environment holds only non-secret locations (`QD_API_CONFIG`,
`QD_API_SCOPES`, `QD_API_READINESS`, `QD_API_CALENDAR_URL`, `QD_API_ARM_DECISIONS`, `QD_PROXY_URL`, `QD_CONTROL_DIR`,
`QD_DATA_DIR`, `QD_DB_HOST`, `QD_DB_NAME`, `QD_DB_USER`). The database password is the secret file `qd_api_db_password`.

The policy file (`api.json`) is required and closed: a missing or malformed one stops the api from starting, because
without it the owner's identity and the arming ceilings are unknown. Its ceilings have no defaults on purpose, and
neither has its `env` (D-032): the account's environment, `live` or `paper`, written by the owner beside its one
account ref. Nothing else in the api names an environment; the arm handler writes it into the record and refuses an
arming whose dialog showed another one (`ENV_MISMATCH`).
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from quantdesk_core.config import SECRETS_DIR, ConfigError, Environment, parse_environment, read_secret
from sqlalchemy.engine import URL

ENGINE_RE: Final = re.compile(r"[a-z][a-z0-9_]{1,23}")
ENGINE_FIELD: Final = r"^[a-z][a-z0-9_]{1,23}$"
ACCOUNT_REF_RE: Final = re.compile(r"(?!.*[0-9]{4})[a-z][a-z0-9-]{1,31}")
ACCOUNT_REF_FIELD: Final = (
    r"^[a-z][a-z0-9-]{1,31}$"  # pydantic's regex engine has no look-ahead; membership in the policy file is the rest
)
SERVICE_RE: Final = re.compile(r"[a-z][a-z0-9-]{1,39}")
ACTOR_RE: Final = re.compile(r"[a-z][a-z0-9_.-]{1,31}")
CONFIG_MAX_BYTES: Final = 1_000_000
SECRET_INGEST_KEYS: Final = "qd_ingest_keys"  # noqa: S105 — a file name, not a value
SECRET_TOTP: Final = "qd_totp_secret"  # noqa: S105 — a file name, not a value
SECRET_TELEGRAM_TOKEN: Final = "qd_telegram_bot_token"  # noqa: S105 — a file name, not a value
SECRET_TELEGRAM_CHAT: Final = "qd_telegram_chat_id"  # noqa: S105 — a file name, not a value
SECRET_PUSHOVER_TOKEN: Final = "qd_pushover_app_token"  # noqa: S105 — a file name, not a value; optional (core)
SECRET_PUSHOVER_USER: Final = "qd_pushover_user_key"  # noqa: S105 — a file name, not a value; optional (core)
SECRET_HC: Final = "qd_hc_ping_key"  # noqa: S105 — a file name, not a value
SECRET_DB: Final = "qd_api_db_password"  # noqa: S105 — a file name, not a value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AccessConfig(_Strict):
    """Cloudflare Access: the team's domain, the application's audience tag, the owner's identity and the JWKS file."""

    team_domain: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}\.cloudflareaccess\.com$")
    audience: str = Field(min_length=16, max_length=128)
    owner_email: str = Field(pattern=r"^[^@\s]{1,64}@[^@\s]{3,190}$")
    owner_actor: str = Field(pattern=ACTOR_RE.pattern)  # the label the audit chain records instead of the email
    jwks_path: Path
    jwks_url: str | None = Field(default=None, pattern=r"^https://[a-z0-9.-]+/[A-Za-z0-9/_.-]*$")
    jwks_refresh_s: int = Field(default=3600, ge=60, le=86400)
    leeway_s: int = Field(default=30, ge=0, le=120)

    @field_validator("owner_actor")
    @classmethod
    def _owner_actor(cls, v: str) -> str:
        if v.startswith("auto."):  # the actors of what arms by itself: his own arming would read as one of those
            raise ValueError("owner_actor: must not start with auto.")
        return v

    @property
    def issuer(self) -> str:
        return f"https://{self.team_domain}"


class Ceilings(_Strict):
    """What an arming may ask for at most. The api refuses anything above, whatever the owner's console sends."""

    per_engine_budget_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    total_budget_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    per_trade_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    per_day_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    per_week_max_loss_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    max_positions: int = Field(ge=0, le=100)
    max_gross_usd: float = Field(ge=0, le=100_000_000, allow_inf_nan=False)
    max_arm_hours: float = Field(gt=0, le=24, allow_inf_nan=False)


class ServiceExpectation(_Strict):
    stale_after_s: int = Field(ge=5, le=3600)


class ApiConfig(_Strict):
    access: AccessConfig
    ceilings: Ceilings
    env: Environment  # D-032: the account's environment, the owner's word in this file; no default
    account_refs: list[str] = Field(min_length=1, max_length=1)  # one account at a time (D-032 Q11)
    engines: list[str] = Field(min_length=1, max_length=16)
    expected_services: dict[str, ServiceExpectation] = Field(min_length=1)
    snapshot_stale_s: int = Field(default=90, ge=5, le=3600)

    @field_validator("env", mode="before")
    @classmethod
    def _env(cls, v: object) -> Environment:
        try:
            return parse_environment(v)  # exactly "live" or "paper": no other case, no padding, no default
        except ConfigError as e:
            raise ValueError("env: live or paper") from e

    @field_validator("account_refs")
    @classmethod
    def _refs(cls, v: list[str]) -> list[str]:
        if any(not ACCOUNT_REF_RE.fullmatch(x) for x in v) or len(set(v)) != len(v):
            raise ValueError("account_refs: opaque labels, no run of four digits, no repeats")
        return v

    @field_validator("engines")
    @classmethod
    def _engines(cls, v: list[str]) -> list[str]:
        if any(not ENGINE_RE.fullmatch(x) for x in v) or len(set(v)) != len(v):
            raise ValueError("engines: lower-case names, no repeats")
        return v

    @field_validator("expected_services")
    @classmethod
    def _services(cls, v: dict[str, ServiceExpectation]) -> dict[str, ServiceExpectation]:
        if any(not SERVICE_RE.fullmatch(k) for k in v):
            raise ValueError("expected_services: service names are slugs")
        return v


class StartupError(RuntimeError):
    """The api must not start: its policy file is missing, unreadable or invalid. `code` is a fixed word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def read_regular(path: Path, limit: int, flags: int = 0) -> bytes | None:
    """The bytes of an ordinary file of at most `limit` bytes; None for anything else. It is opened without waiting, so
    a pipe or a device in its place never holds a thread."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as fh:
            raw = fh.read(limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return raw if len(raw) <= limit else None


def load_config(path: Path) -> ApiConfig:
    try:
        return ApiConfig.model_validate_json(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise StartupError("CONFIG_UNREADABLE") from e
    except ValidationError as e:
        raise StartupError("CONFIG_INVALID") from e


def same_on_disk(path: Path, loaded: ApiConfig) -> bool:
    """The policy file still says what this process loaded. Unreadable, invalid or different is no; its new values are
    never taken without a restart."""
    raw = read_regular(path, CONFIG_MAX_BYTES)
    try:
        return raw is not None and ApiConfig.model_validate_json(raw) == loaded
    except ValueError:  # pydantic's ValidationError is one
        return False


@dataclass(frozen=True)
class Runtime:
    """Where things are. Locations only; no secret value lives here."""

    config_path: Path
    scopes_path: Path
    control_dir: Path
    data_dir: Path
    secrets_dir: Path = SECRETS_DIR
    proxy_url: str | None = None  # QD_PROXY_URL: core's HTTP clients ignore HTTPS_PROXY and take this explicitly
    readiness_path: Path = Path("/data/config/readiness.json")  # owner-maintained; absent means 404 NO_READINESS
    calendar_url: str = "http://market-data:8081/calendar"  # market-data on qd-internal; plain http, no credential
    # The night's arming decisions, `<New York date>.json`, written by the host and mounted read-only: the api only
    # ever reads there. Absent or unreadable means no automatic arming.
    decisions_dir: Path = Path("/auto-arm/decisions")
    # The owner's quiet hours as given (`quiet.QuietHours.parse` reads it; anything unusable means none). No default.
    quiet_hours: str | None = None

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> Runtime:
        return cls(
            config_path=Path(environ.get("QD_API_CONFIG", "/data/config/api.json")),
            scopes_path=Path(environ.get("QD_API_SCOPES", "/data/config/scopes.json")),
            control_dir=Path(environ.get("QD_CONTROL_DIR", "/control")),
            data_dir=Path(environ.get("QD_DATA_DIR", "/data")),
            proxy_url=environ.get("QD_PROXY_URL") or None,
            readiness_path=Path(environ.get("QD_API_READINESS", "/data/config/readiness.json")),
            calendar_url=environ.get("QD_API_CALENDAR_URL", "http://market-data:8081/calendar"),
            decisions_dir=Path(environ.get("QD_API_ARM_DECISIONS", "/auto-arm/decisions")),
            quiet_hours=environ.get("QD_QUIET_HOURS"),
        )


def database_url(environ: Mapping[str, str], secrets_dir: Path = SECRETS_DIR) -> URL:
    """The Postgres URL. Host, name and user come from the environment; the password only from its secret file.
    There is no other database this api can be pointed at."""
    host, name, user = environ.get("QD_DB_HOST"), environ.get("QD_DB_NAME"), environ.get("QD_DB_USER")
    if not host or not name or not user:
        raise StartupError("DB_NOT_CONFIGURED")
    try:
        password = read_secret(SECRET_DB, secrets_dir).get_secret_value()
    except ConfigError as e:
        raise StartupError("DB_PASSWORD_MISSING") from e
    return URL.create("postgresql+psycopg", username=user, password=password, host=host, port=5432, database=name)


def load_ingest_keys(secrets_dir: Path) -> dict[str, str]:
    """`{key id: secret}` from the secret file `qd_ingest_keys` (a JSON object). Raises ConfigError when it is absent,
    empty or not a map of non-empty strings, so a broken file refuses every machine call instead of admitting any."""
    raw = read_secret(SECRET_INGEST_KEYS, secrets_dir).get_secret_value()
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ConfigError("INGEST_KEYS_INVALID") from e
    if (
        not isinstance(data, dict)
        or not data
        or any(not isinstance(k, str) or not isinstance(v, str) or not v.strip() for k, v in data.items())
    ):
        raise ConfigError("INGEST_KEYS_INVALID")
    return {str(k): str(v) for k, v in data.items()}
