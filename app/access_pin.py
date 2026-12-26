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


def _retry_delay(failures: int) -> int:
    return min(300, 15 * 2 ** (failures - 3)) if failures >= 3 else 0


class AccessPin:
    def __init__(self, settings, *, clock=time.time, monotonic=time.monotonic,
                 protect=_protect, unprotect=_unprotect, audit=None):
        self.settings = settings
        self._clock = clock
        self._monotonic = monotonic
        self._protect = protect
        self._unprotect = unprotect
        self._retry_until = 0.0
        self._audit = audit
        self._reported_missing = False
        self._fallback_retry = None

    def _note(self, name):
        if self._audit is not None:
            try:
                self._audit(name)
            except Exception:
                # An unavailable audit sink must not change the PIN decision.
                pass

    @property
    def configured(self):
        # A missing verifier must not silently turn a configured PIN off.
        present = self.settings.contains(_KEY)
        missing = not present and self.settings.contains(_REQUIRED)
        if missing and not self._reported_missing:
            self._note("pin_missing_unexpectedly")
        self._reported_missing = missing
        return present or missing

    def _read(self):
        try:
            value = self.settings.value(_KEY, "", type=str)
            if not value or len(value) > 4096:
                return None
            row = json.loads(self._unprotect(base64.b64decode(value, validate=True)))
            salt = bytes.fromhex(row["salt"])
            digest = bytes.fromhex(row["digest"])
            if (set(row) - {"retry_started"} != {"v", "salt", "digest", "failures", "retry"}
                    or type(row["v"]) is not int or row["v"] != 1
                    or len(salt) != 16 or len(digest) != 32
                    or salt.hex() != row["salt"] or digest.hex() != row["digest"]
                    or type(row["failures"]) is not int or not 0 <= row["failures"] <= 10
                    or type(row["retry"]) not in (int, float)
                    or not math.isfinite(row["retry"]) or row["retry"] < 0):
                return None
            if "retry_started" in row:
                tick = row["retry_started"]
                if type(tick) not in (int, float) or not math.isfinite(tick) or tick < 0:
                    return None
            return row
        except Exception:
            return None

    def _sync(self, value):
        # QSettings keeps its first error for the life of the object, so each write uses a new one.
        file_name = getattr(self.settings, "fileName", None)
        fmt = getattr(self.settings, "format", None)
        store = type(self.settings)(file_name(), fmt()) if callable(file_name) and callable(fmt) else self.settings
        previous = {key: store.value(key) for key in (_KEY, _REQUIRED)}
        if value is None:
            store.remove(_KEY)
            store.remove(_REQUIRED)
        else:
            store.setValue(_KEY, value)
            store.setValue(_REQUIRED, True)
        store.sync()
        if store.status() == store.Status.NoError:
            return True
        for key, prior in previous.items():
            if prior is None:
                store.remove(key)
            else:
                store.setValue(key, prior)
        store.sync()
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
        changing = self.configured
        salt = os.urandom(16)
        if self._save(dict(v=1, salt=salt.hex(), digest=_derive(pin, salt), failures=0, retry=0)):
            self._retry_until = 0
            self._fallback_retry = None
            self._note("pin_changed" if changing else "pin_set")
            return True
        return False

    def remove(self):
        previous = self.configured
        if not self._sync(None):
            return False
        if previous:
            self._note("pin_removed")
        return True

    def _remaining(self, row):
        now = self._monotonic()
        tick = row.get("retry_started")
        delay = _retry_delay(row["failures"])
        key = (row["retry"], tick, delay)
        if self._fallback_retry is not None and self._fallback_retry[0] == key:
            deadline = self._fallback_retry[1]
        elif tick is not None and tick <= now:
            # Windows monotonic time is shared by processes on the same boot.
            deadline = tick + delay
        else:
            # Earlier records or a reset uptime: bound the wall-time estimate
            # once so rolling the clock back cannot extend a wait indefinitely.
            deadline = now + max(0, min(delay, row["retry"] - self._clock()))
            self._fallback_retry = key, deadline
        return math.ceil(max(0, self._retry_until - now, deadline - now))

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
        delay = _retry_delay(failures)
        now = self._monotonic()
        self._retry_until = now + delay
        row.pop("retry_started", None)
        if delay:
            row["retry_started"] = now
        saved = self._save(dict(row, failures=failures, retry=self._clock() + delay if delay else 0))
        if not saved:
            self._retry_until = max(self._retry_until, self._monotonic() + 30)
            return False, "PIN verification is unavailable. Try again shortly."
        if delay:
            self._note("pin_lockout")
        return matched, "" if matched else (f"Try again in {delay}s." if delay else "PIN did not match.")
