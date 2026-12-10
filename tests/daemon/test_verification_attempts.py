from verification_attempts import VerificationAttempts


def test_attempts_end_exactly_once_and_only_record_non_biometric_evidence():
    events = []
    attempts = VerificationAttempts(lambda name, **detail: events.append((name, detail)))
    attempts.start("idle_probe")
    attempts.note_fusion()
    attempts.end("accepted", "owner_verified")
    attempts.end("ambiguous", "camera_fault")
    assert [name for name, _ in events] == ["attempt_start", "attempt_end"]
    start, end = (fields for _, fields in events)
    assert start["id"] == end["id"] and start["kind"] == end["kind"] == "idle_probe"
    assert end["outcome"] == "accepted" and end["fusion_used"] is True
    assert set(end) == {"id", "kind", "outcome", "reason", "fusion_used"}


def test_new_attempt_closes_previous_as_ambiguous():
    events = []
    attempts = VerificationAttempts(lambda name, **detail: events.append((name, detail)))
    attempts.start("idle_probe")
    attempts.start("soft_lock_verify")
    assert events[1][0] == "attempt_end"
    assert events[1][1]["outcome"] == "ambiguous"
    assert events[1][1]["reason"] == "superseded"
    assert events[0][1]["id"] != events[2][1]["id"]
