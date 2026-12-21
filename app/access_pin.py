"""Local Control Center access, not Windows authentication."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import time

_KEY = "controlCenterPIN"
_REQUIRED = "actionPINRequired"
_ROUNDS = 600_000
IDLE_SECONDS = 60


def valid_pin(pin: str) -> bool:
    if not (6 <= len(pin) <= 12 and pin.isascii() and pin.isdecimal()):
        return False
    return len(set(pin)) > 1 and pin not in ("123456789012"[:len(pin)], "987654321098"[:len(pin)])


def _protect(data: bytes) -> bytes:
    import win32crypt
    return win32crypt.CryptProtectData(data, "MajestyGuard Control Center", None, None, None, 1)


def _unprotect(data: bytes) -> bytes:
    import win32crypt
    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


def _derive(pin: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", pin.encode("ascii"), salt, _ROUNDS).hex()


class AccessPin:
    def __init__(self, settings, *, clock=time.time, monotonic=time.monotonic,
                 protect=_protect, unprotect=_unprotect):
        self.settings = settings
        self._clock = clock
        self._monotonic = monotonic
        self._protect = protect
        self._unprotect = unprotect
        self._retry_until = 0.0

    @property
    def configured(self):
        # A missing verifier must not silently turn a configured PIN off.
        return self.settings.contains(_KEY) or self.settings.contains(_REQUIRED)

    def _read(self):
        try:
            value = self.settings.value(_KEY, "", type=str)
            if not value or len(value) > 4096:
                return None
            row = json.loads(self._unprotect(base64.b64decode(value, validate=True)))
            salt = bytes.fromhex(row["salt"])
            digest = bytes.fromhex(row["digest"])
            if (set(row) != {"v", "salt", "digest", "failures", "retry"}
                    or type(row["v"]) is not int or row["v"] != 1
                    or len(salt) != 16 or len(digest) != 32
                    or salt.hex() != row["salt"] or digest.hex() != row["digest"]
                    or type(row["failures"]) is not int or not 0 <= row["failures"] <= 10
                    or type(row["retry"]) not in (int, float)
                    or not math.isfinite(row["retry"]) or row["retry"] < 0):
                return None
            return row
        except Exception:
            return None

    def _sync(self, value):
        previous = {key: self.settings.value(key) for key in (_KEY, _REQUIRED)}
        if value is None:
            self.settings.remove(_KEY)
            self.settings.remove(_REQUIRED)
        else:
            self.settings.setValue(_KEY, value)
            self.settings.setValue(_REQUIRED, True)
        self.settings.sync()
        if self.settings.status() == self.settings.Status.NoError:
            return True
        for key, prior in previous.items():
            if prior is None:
                self.settings.remove(key)
            else:
                self.settings.setValue(key, prior)
        self.settings.sync()
        return False

    def _save(self, row):
        try:
            sealed = self._protect(json.dumps(row, separators=(",", ":")).encode("ascii"))
            return self._sync(base64.b64encode(sealed).decode("ascii"))
        except Exception:
            return False

    def set_pin(self, pin: str) -> bool:
        if not valid_pin(pin):
            return False
        salt = os.urandom(16)
        if self._save(dict(v=1, salt=salt.hex(), digest=_derive(pin, salt), failures=0, retry=0)):
            self._retry_until = 0
            return True
        return False

    def remove(self):
        return self._sync(None)

    def _remaining(self, row):
        return math.ceil(max(0, min(300, row["retry"] - self._clock()),
                             self._retry_until - self._monotonic()))

    def wait_seconds(self):
        row = self._read()
        return self._remaining(row) if row else 0

    def check(self, pin: str) -> tuple[bool, str]:
        row = self._read()
        if row is None:
            return False, "PIN unavailable. Use Recover access."
        remaining = self._remaining(row)
        if remaining:
            return False, f"Try again in {remaining}s."
        matched = valid_pin(pin) and hmac.compare_digest(_derive(pin, bytes.fromhex(row["salt"])), row["digest"])
        failures = 0 if matched else min(10, row["failures"] + 1)
        delay = min(300, 15 * 2 ** (failures - 3)) if failures >= 3 else 0
        self._retry_until = self._monotonic() + delay
        saved = self._save(dict(row, failures=failures, retry=self._clock() + delay))
        if not saved:
            self._retry_until = self._monotonic() + 30
            return False, "PIN verification is unavailable. Try again shortly."
        return matched, "" if matched else (f"Try again in {delay}s." if delay else "PIN did not match.")
