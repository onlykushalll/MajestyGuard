from cmd_server import CMDServer, cmd_payload, parse_cmd


def test_parse_cmd_rejects_non_object_json():
    assert parse_cmd("[]") is None
    assert parse_cmd('"verify_requested"') is None


def test_parse_cmd_truncates_source_to_log_safe_length():
    parsed = parse_cmd('{"cmd":"verify_requested","source":"' + ("x" * 200) + '"}')

    assert parsed == ("verify_requested", "x" * 80)


def test_parse_cmd_normalizes_non_string_source():
    assert parse_cmd('{"cmd":"verify_requested","source":42}') == ("verify_requested", "")


def test_parse_cmd_rejects_malformed_names_and_normalizes_log_text():
    assert parse_cmd('{"cmd":[]}') is None
    assert parse_cmd(r'{"cmd":"verify_requested","source":"a\r\nb\tc"}') == ("verify_requested", "abc")


def test_parse_cmd_rejects_test_only_crash_command():
    assert parse_cmd('{"cmd":"simulate_crash","source":"attacker"}') is None


def test_cmd_payload_shape_is_minimal():
    payload = cmd_payload("emergency_lock", "overlay")

    assert payload == {"cmd": "emergency_lock", "source": "overlay"}
    assert set(payload) == {"cmd", "source"}


def test_cmd_server_start_is_idempotent_with_existing_live_thread():
    server = CMDServer(lambda *_: None)
    server._thread = type("Thread", (), {"is_alive": lambda self: True})()

    server.start()

    assert server._thread.is_alive()


def test_cmd_server_accepts_only_expected_ui_pid(monkeypatch):
    server = CMDServer(lambda *_: None, expected_client_pid=lambda: 4242)

    # MG-B-07: a matching owned PID must additionally pass the PID-stability
    # (TOCTOU reuse) check before the pipe command is accepted. The check
    # itself inspects the live OS process, so it is patched here; its
    # fail-closed behavior is covered by the two tests below.
    monkeypatch.setattr(
        CMDServer, "_client_pid_is_stable", staticmethod(lambda pid: True)
    )

    assert server._is_expected_client(4242) is True
    assert server._is_expected_client(4243) is False


def test_cmd_server_rejects_matching_pid_that_fails_stability_check(monkeypatch):
    server = CMDServer(lambda *_: None, expected_client_pid=lambda: 4242)

    # PID matches the owned UI, but the stability check says the identity
    # changed (PID reuse between handshake and accept) -> reject.
    monkeypatch.setattr(
        CMDServer, "_client_pid_is_stable", staticmethod(lambda pid: False)
    )

    assert server._is_expected_client(4242) is False


def test_cmd_server_fails_closed_when_stability_check_cannot_run():
    server = CMDServer(lambda *_: None, expected_client_pid=lambda: 4242)

    # No patching: the real stability check runs against PID 4242, which
    # does not exist in the test process table. psutil lookup must fail
    # closed (reject) rather than accept an unverifiable client.
    assert server._is_expected_client(4242) is False


def test_cmd_server_fails_closed_without_owned_ui_pid():
    server = CMDServer(lambda *_: None)

    assert server._is_expected_client(4242) is False


def test_cmd_server_rejects_child_created_before_parent_ppid_reuse(monkeypatch):
    import psutil

    server = CMDServer(lambda *_: None, expected_client_pid=lambda: 1000)
    monkeypatch.setattr(CMDServer, "_client_pid_is_stable", staticmethod(lambda _pid: True))

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def ppid(self):
            return 1000

        def create_time(self):
            return 50.0 if self.pid == 2000 else 100.0

    monkeypatch.setattr(psutil, "Process", FakeProc)
    assert server._is_expected_client(2000) is False


def test_cmd_server_accepts_child_created_after_parent_and_rejects_sid_mismatch(monkeypatch):
    import psutil
    import pipe_security

    server = CMDServer(lambda *_: None, expected_client_pid=lambda: 1000)

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def ppid(self):
            return 1000

        def create_time(self):
            return 150.0 if self.pid == 2000 else 100.0

    monkeypatch.setattr(psutil, "Process", FakeProc)
    monkeypatch.setattr(pipe_security, "current_user_sid_str", lambda: "S-1-5-21-1-2-3-1000")
    monkeypatch.setattr(pipe_security, "process_user_sid_str", lambda _pid: "S-1-5-21-1-2-3-1000")
    assert server._is_expected_client(2000) is True

    monkeypatch.setattr(pipe_security, "process_user_sid_str", lambda _pid: "S-1-5-21-1-2-3-9999")
    assert server._is_expected_client(2000) is False
