"""One audit pair per verification attempt; no biometric values are recorded."""
from __future__ import annotations

import threading
import uuid


class VerificationAttempts:
    def __init__(self, record):
        self._record = record
        self._lock = threading.RLock()
        self._current = None
        self._fusion_used = False

    def _emit(self, event, **fields):
        try:
            self._record(event, **fields)
        except Exception:
            # An unavailable audit sink must never change a verification decision.
            pass

    def start(self, kind):
        with self._lock:
            self.end("ambiguous", "superseded")
            self._current = dict(id=uuid.uuid4().hex, kind=kind)
            self._fusion_used = False
            self._emit("attempt_start", **self._current)

    def note_fusion(self):
        with self._lock:
            if self._current is not None:
                self._fusion_used = True

    def end(self, outcome, reason):
        with self._lock:
            if self._current is not None:
                current, self._current = self._current, None
                self._emit("attempt_end", **current, outcome=outcome, reason=reason, fusion_used=self._fusion_used)
