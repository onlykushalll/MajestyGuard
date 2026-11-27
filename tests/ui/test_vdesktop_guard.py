import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ui"))

from vdesktop_guard import DesktopFollower  # noqa: E402


class FakeManager:
    def __init__(self, on_current, ids=None, move_ok=True):
        self.on_current = on_current
        self.ids = ids or {}
        self.move_ok = move_ok
        self.moves = []

    def is_on_current(self, hwnd):
        return self.on_current

    def desktop_id_of(self, hwnd):
        return self.ids.get(hwnd)

    def move(self, hwnd, desktop):
        self.moves.append((hwnd, desktop))
        return self.move_ok


def test_overlay_already_on_current_desktop_is_left_alone():
    mgr = FakeManager(True, {10: "D2"})
    assert DesktopFollower(mgr, lambda: [10]).follow(99) is False
    assert mgr.moves == []


def test_unknown_state_does_nothing():
    mgr = FakeManager(None, {10: "D2"})
    assert DesktopFollower(mgr, lambda: [10]).follow(99) is False
    assert mgr.moves == []


def test_overlay_is_pulled_onto_the_desktop_the_user_switched_to():
    mgr = FakeManager(False, {10: "D2"})
    assert DesktopFollower(mgr, lambda: [10]).follow(99) is True
    assert mgr.moves == [(99, "D2")]


def test_falls_back_to_the_next_candidate_window():
    mgr = FakeManager(False, {30: "D2"})       # foreground (10) and tray (20) have no desktop id
    assert DesktopFollower(mgr, lambda: [10, 20, 30]).follow(99) is True
    assert mgr.moves == [(99, "D2")]


def test_never_uses_the_overlay_itself_as_the_reference_desktop():
    mgr = FakeManager(False, {99: "OLD"})
    assert DesktopFollower(mgr, lambda: [99]).follow(99) is False
    assert mgr.moves == []


def test_failed_move_reports_false():
    mgr = FakeManager(False, {10: "D2"}, move_ok=False)
    assert DesktopFollower(mgr, lambda: [10]).follow(99) is False


def test_no_window_handle_is_a_no_op():
    assert DesktopFollower(FakeManager(False), lambda: [1]).follow(0) is False


def test_private_user32_prototypes_preserve_64bit_hwnds(monkeypatch):
    from ctypes import wintypes
    import vdesktop_guard

    assert vdesktop_guard._user32.GetForegroundWindow.restype is wintypes.HWND
    assert vdesktop_guard._user32.FindWindowW.restype is wintypes.HWND
    assert vdesktop_guard._user32.GetShellWindow.restype is wintypes.HWND

    wide_hwnd = 0x00007FF8_00001234
    fake_u32 = type(
        "_U32",
        (),
        {
            "GetForegroundWindow": staticmethod(lambda: wide_hwnd),
            "FindWindowW": staticmethod(lambda *_: 0),
            "GetShellWindow": staticmethod(lambda: wide_hwnd + 2),
        },
    )()
    monkeypatch.setattr(vdesktop_guard, "_user32", fake_u32)
    assert vdesktop_guard.candidate_windows() == [wide_hwnd, wide_hwnd + 2]


def test_com_desktop_manager_checks_coinit_hr_and_releases_com_pointer(monkeypatch):
    import ctypes
    from types import SimpleNamespace
    import pytest
    import vdesktop_guard

    released = []

    @ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    def fake_release(ptr):
        released.append(ptr)
        return 0

    @ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.BOOL))
    def fake_is_on(_ptr, _hwnd, _flag):
        return 0

    @ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.wintypes.HWND, ctypes.POINTER(vdesktop_guard._GUID))
    def fake_get_id(_ptr, _hwnd, _guid):
        return 0

    @ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, ctypes.wintypes.HWND, ctypes.POINTER(vdesktop_guard._GUID))
    def fake_move(_ptr, _hwnd, _guid):
        return 0

    fn_ptrs = (ctypes.c_void_p * 6)(
        0,
        0,
        ctypes.cast(fake_release, ctypes.c_void_p).value,
        ctypes.cast(fake_is_on, ctypes.c_void_p).value,
        ctypes.cast(fake_get_id, ctypes.c_void_p).value,
        ctypes.cast(fake_move, ctypes.c_void_p).value,
    )
    com_obj = (ctypes.c_void_p * 1)(ctypes.addressof(fn_ptrs))
    fake_com_addr = ctypes.addressof(com_obj)

    coinit_hr = {"val": -2147417850}  # RPC_E_CHANGED_MODE

    def fake_coinit(_res, _flag):
        return coinit_hr["val"]

    def fake_clsid(_s, _out):
        return 0

    def fake_cocreate(_clsid, _outer, _ctx, _iid, ppv):
        out = ctypes.cast(ppv, ctypes.POINTER(ctypes.c_void_p))
        out[0] = fake_com_addr
        return 0

    class _FakeFn:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._fn(*args)

    fake_ole32 = SimpleNamespace(
        CoInitializeEx=_FakeFn(fake_coinit),
        CLSIDFromString=_FakeFn(fake_clsid),
        CoCreateInstance=_FakeFn(fake_cocreate),
    )
    monkeypatch.setattr(vdesktop_guard.ctypes, "WinDLL", lambda name: fake_ole32 if name == "ole32" else None)

    with pytest.raises(OSError, match="CoInitializeEx failed"):
        vdesktop_guard.ComDesktopManager()

    coinit_hr["val"] = 1  # S_FALSE
    mgr = vdesktop_guard.ComDesktopManager()
    assert fake_ole32.CoInitializeEx.restype is ctypes.HRESULT
    mgr.release()
    mgr.release()
    assert released == [fake_com_addr]
    assert mgr.is_on_current(10) is None
    _ = (fn_ptrs, com_obj)
