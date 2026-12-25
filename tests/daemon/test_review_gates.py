"""The camera block is explained on the lock overlay."""
from types import SimpleNamespace as NS
from unittest.mock import Mock

from daemon.main import MajestyGuardDaemon
from lock_layout import message_for


def test_untrusted_camera_is_explained_on_the_overlay():
    d = MajestyGuardDaemon.__new__(MajestyGuardDaemon)
    result = NS(virtual_camera_detected=True, replay_suspected=False, face_count=0, raw_face_count=0)
    for name in ("_cancel_interrupted_verification", "_expire_soft_lock_verification_if_needed",
                 "_discard_stale_result", "_deny_shared_frame"):
        setattr(d, name, Mock(return_value=False))
    for name in ("_mark_verification_phase", "_note_attempt_frame", "_broadcast_detection_result",
                 "_log_frame_result", "_break_owner_consensus", "_show_verify_hint"):
        setattr(d, name, Mock())
    d._is_soft_lock_verifying = lambda: True
    d._soft_lock_liveness_mode = lambda: "full"
    d._require_face_engine = lambda: NS(process_frame=None)
    d._camera_call = lambda *a, **k: result
    d._tick_soft_lock(None, 1)
    d._show_verify_hint.assert_called_once_with("Camera not trusted")
    assert "could not be verified" in message_for("verifying_lock", "Camera not trusted")[1]
