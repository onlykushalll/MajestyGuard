"""Single-owner model residency for the long-lived idle worker.

Only the daemon loop calls idle/require. A loader can construct a fresh pair
of sessions but never touches the camera, current state or enrolled gallery.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("MajestyGuard.Standby")

PREPARE_AHEAD_S = 6.0
MIN_PREPARE_S = 3.0
MAX_PREPARE_S = 8.0
MIN_PARK_S = 5.0
WARM_GRACE_S = 12.0
LOAD_TIMEOUT_S = 10.0
RETRY_S = 15.0
LOW_RAM_MIB = 1024
RECOVERED_RAM_MIB = 1536
CRITICAL_RAM_MIB = 384
LOW_BATTERY_PERCENT = 15


def _low_battery() -> bool:
    try:
        import psutil
        battery = psutil.sensors_battery()
        return (battery is not None and battery.power_plugged is False
                and 0 <= battery.percent <= LOW_BATTERY_PERCENT)
    except (AttributeError, ImportError, OSError, RuntimeError, MemoryError, TypeError):
        return False


def _free_mib() -> int | None:
    try:
        import psutil
        return psutil.virtual_memory().available // (1024 * 1024)
    except (OSError, ImportError, RuntimeError, MemoryError):
        return None


def critical_memory_pressure() -> bool:
    free = _free_mib()
    return free is not None and free < CRITICAL_RAM_MIB


class ModelStandby:
    def __init__(self, engine, *, now: float, report=None):
        self._engine = engine
        self._report = report
        self._last_report = None
        self.parked = False
        self._keep_until = now + WARM_GRACE_S
        self._retry_at = 0.0
        self._started = 0.0
        self._prepare_ahead = PREPARE_AHEAD_S
        self._load_seconds = 0.0
        self._thread: threading.Thread | None = None
        self._prepared = None
        self._next_memory_check = 0.
        self._constrained = False
        self._critical = False
        self._next_power_check = 0.
        self._on_reserve = False
        self._status("ready")

    def _defer_prewarm(self, now: float) -> bool:
        # Don't interrupt an in-flight load or evict a warm model on unplug.
        if not self.parked or self._thread is not None:
            return False
        if now >= self._next_power_check:
            self._next_power_check = now + 30.
            self._on_reserve = _low_battery()
        return self._on_reserve

    def _sample_memory(self, now: float) -> None:
        if now < self._next_memory_check:
            return
        self._next_memory_check = now + 1.
        free = _free_mib()
        if free is None:
            self._critical = False
            return
        # Different entry and recovery levels prevent repeated load/release
        # when releasing our own models moves RAM across the boundary.
        threshold = RECOVERED_RAM_MIB if self._constrained else LOW_RAM_MIB
        self._constrained = free < threshold
        self._critical = free < CRITICAL_RAM_MIB

    def _status(self, status):
        if self._report is not None and status != self._last_report:
            try:
                self._report(status)
            except OSError:
                log.warning("Could not publish model status")
            self._last_report = status
        return status

    def resumed(self, now: float) -> None:
        """Invalidate budget samples and don't charge sleep to a pending load."""
        self._next_power_check = self._next_memory_check = 0.
        if self._thread is not None and self._thread.is_alive():
            self._started = now

    def _load(self):
        started = time.monotonic()
        try:
            self._prepared = self._engine.prepare_idle_models()
        except Exception:
            log.exception("Could not prepare recognition models")
        finally:
            # Measure the loader itself, not how long the main loop took to poll it.
            self._load_seconds = time.monotonic() - started

    def _collect(self, now):
        if self._thread is None or self._thread.is_alive():
            return
        self._thread.join()
        self._thread = None
        prepared, self._prepared = self._prepared, None
        if prepared is not None:
            try:
                self._engine.install_idle_models(prepared)
            except Exception:
                log.exception("Prepared recognition models could not be activated")
                prepared = None
        if prepared is None:
            self._retry_at = now + RETRY_S
            self._status("unavailable")
            return
        self.parked = False
        self._keep_until = now + WARM_GRACE_S
        self._status("ready")
        # Respond immediately to a slow restore. Shorten the lead gradually
        # so a single warm disk-cache hit cannot cause a string of late loads.
        target = min(MAX_PREPARE_S, max(MIN_PREPARE_S, self._load_seconds + 1.0))
        self._prepare_ahead = max(target, self._prepare_ahead - .5)
        log.info("Recognition models ready after %.0f ms (loader %.0f ms, next lead %.1fs)",
                 (now - self._started) * 1000, self._load_seconds * 1000, self._prepare_ahead)

    def require(self, *, now: float, speculative: bool = False) -> str:
        if speculative:
            self._sample_memory(now)
            if self._constrained:
                self.idle(remaining=float("inf"), now=now)
                return "parked" if self.parked else "ready"
            if self._defer_prewarm(now):
                return "parked"
        self._collect(now)
        if not self.parked:
            self._keep_until = now + WARM_GRACE_S
            return "ready"
        if now < self._retry_at:
            return "unavailable"
        if self._thread is None:
            self._sample_memory(now)
            if self._critical:
                # Preserve the running overlay and its Windows recovery path.
                self._retry_at = now + RETRY_S
                log.warning("Deferring model load: critical memory pressure")
                return self._status("unavailable")
            self._started = now
            try:
                self._thread = threading.Thread(target=self._load, name="mg-prewarm", daemon=True)
                self._thread.start()
            except (RuntimeError, MemoryError):
                self._thread = None
                self._retry_at = now + RETRY_S
                log.exception("Could not start model preparation")
                return self._status("unavailable")
        # A timed-out loader still owns its slot. Never start a second copy.
        return self._status("warming" if now - self._started < LOAD_TIMEOUT_S else "unavailable")

    def idle(self, *, remaining: float, now: float, quiet_owner: bool = False) -> None:
        self._sample_memory(now)
        if not self._constrained and remaining <= self._prepare_ahead:
            self.require(now=now, speculative=True)
            return
        self._collect(now)
        if self.parked or remaining < MIN_PARK_S:
            return
        if not self._constrained and (
                now < self._keep_until or quiet_owner or remaining < self._prepare_ahead + MIN_PARK_S):
            return
        if self._engine.release_idle_models():
            self.parked = True
            self._status("parked")
            log.info("Released recognition and depth sessions while parked")
