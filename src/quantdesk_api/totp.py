"""RFC 6238 one-time codes for the step-up of arming and of clearing a kill (SHA-1, 30 s steps, 6 digits, one step either side).

`match` returns the time step a code belongs to, or None. The caller records that step so a code works once and never
an older one after it (`control.py`). The secret is the base32 text of the secret file `qd_totp_secret`.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import re
import struct
from typing import Final

STEP_S: Final = 30
DIGITS: Final = 6
WINDOW: Final = 1
CODE_RE: Final = re.compile(r"\d{6}")


class TotpError(ValueError):
    """The secret is not valid base32."""


def secret_bytes(b32: str) -> bytes:
    text = re.sub(r"[\s-]", "", b32).upper()
    text += "=" * (-len(text) % 8)
    try:
        key = base64.b32decode(text)
    except (binascii.Error, ValueError) as e:
        raise TotpError("TOTP_SECRET_INVALID") from e
    if len(key) < 10:
        raise TotpError("TOTP_SECRET_TOO_SHORT")
    return key


def code_at(key: bytes, counter: int) -> str:
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


def counter_for(now: dt.datetime) -> int:
    return int(now.timestamp()) // STEP_S


def match(b32_secret: str, code: str, now: dt.datetime) -> int | None:
    """The time step `code` is valid for at `now` (within one step either side), or None. Every step is compared in
    constant time so the answer does not leak which one was close."""
    if not isinstance(code, str) or not CODE_RE.fullmatch(code):
        return None
    key = secret_bytes(b32_secret)
    now_step = counter_for(now)
    found: int | None = None
    for step in range(now_step - WINDOW, now_step + WINDOW + 1):
        if hmac.compare_digest(code_at(key, step), code):
            found = step
    return found
