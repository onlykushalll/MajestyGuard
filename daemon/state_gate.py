"""Serialises lock-state decisions between the camera loop and everything else.

Who can change the lock state: the main loop (frame results, queued session events and UI
commands) and, deliberately, two other threads that must not wait for a camera call - the
loop-stall guard and the pill's emergency lock. A frame can take hundreds of milliseconds to
analyse, so a decision made from that frame may be *older* than a lock, a Windows session event
or an emergency request that arrived while it was being computed.

``TransitionGate`` gives the loop a cheap way to ask "is the result I am holding still current?":

* every state change bumps an epoch under ``lock``;
* the loop remembers the epoch when it picked the frame up;
* queued session events and urgent UI requests make a result stale too, because the loop applies
  them before it decides anything else.

A stale result is dropped, never applied: the next frame is simply analysed under the new state.
Nothing here ever *unlocks* anything.

Pure logic (stdlib only) so it is testable anywhere.
"""
from __future__ import annotations

import threading


class TransitionGate:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self._epoch = 0
        self._urgent = 0

    @property
    def epoch(self) -> int:
        return self._epoch

    def bump(self) -> int:
        """Record that the lock state changed. Call with ``lock`` held."""
        self._epoch += 1
        return self._epoch

    def note_urgent(self) -> None:
        """An emergency request is queued; results computed before it must not be applied."""
        with self.lock:
            self._urgent += 1

    def clear_urgent(self) -> None:
        with self.lock:
            self._urgent = max(0, self._urgent - 1)

    @property
    def urgent_pending(self) -> bool:
        return self._urgent > 0

    def is_stale(self, token: int, queued_session_events: int = 0) -> bool:
        return token != self._epoch or self._urgent > 0 or queued_session_events > 0
