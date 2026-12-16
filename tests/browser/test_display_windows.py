"""Windows display leases with a fake Win32 boundary and optional real driver."""

import ctypes
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from webskrap.display import _windows
from webskrap.errors import ErrorCode, WebSkrapError


def mode(width=1920, height=1080, x=0, y=0):
    result = _windows._Mode()
    result.dmSize = ctypes.sizeof(result)
    result.dmFields = 0x20
    result.dmPelsWidth, result.dmPelsHeight = width, height
    result.x, result.y = x, y
    return result


@pytest.mark.parametrize(
    ("hardware", "description", "expected"),
    [
        (r"ROOT\MTTVDD\0000", "", True),
        (r"Root\MttVDD", "", True),
        ("", "Virtual Display Driver", True),
        (r"Root\MttVDDOther", "Generic Monitor", False),
        ("", "Other Virtual Display Driver", False),
    ],
)
def test_matcher(hardware, description, expected):
    assert _windows._is_vdd(hardware, description) is expected


@pytest.fixture
def win32(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    current = {"one": mode(x=1920), "two": mode(x=3840)}
    changes = []
    claims = []
    busy = set()

    @contextmanager
    def claim(name, *, wait=False):
        if wait:
            yield True
            return
        claims.append((name, "enter"))
        try:
            yield name not in busy
        finally:
            claims.append((name, "exit"))

    def change(name, value):
        changes.append((name, value.dmPelsWidth, value.dmPelsHeight, value.x, value.y))
        current[name] = _windows._Mode.from_buffer_copy(value)

    monkeypatch.setattr(
        _windows,
        "_monitors",
        lambda: [_windows._Monitor(name, current[name].dmPelsWidth > 0) for name in current],
    )
    monkeypatch.setattr(_windows, "VERIFY_TIMEOUT_S", 0)
    monkeypatch.setattr(_windows, "_claim", claim)
    monkeypatch.setattr(_windows, "_mode", lambda name, index=-1: current[name])
    monkeypatch.setattr(_windows, "_modes", lambda name: [mode(1280, 720), mode()])
    monkeypatch.setattr(_windows, "_change", change)
    return current, changes, claims, busy


@pytest.mark.parametrize("busy_first", [False, True])
def test_claim_first_free(win32, busy_first):
    current, changes, claims, busy = win32
    if busy_first:
        busy.add("one")
    name = "two" if busy_first else "one"
    with _windows.hold(1280, 720) as position:
        assert position == (3840 if busy_first else 1920, 0)
        assert current[name].dmPelsWidth == 1280
    assert current[name].dmPelsWidth == 1920
    assert changes[-1][0] == name
    assert claims[-1] == (name, "exit")


def test_restore_on_exception(win32):
    current, changes, claims, _ = win32
    with pytest.raises(ValueError, match="browser failed"), _windows.hold(1280, 720):
        raise ValueError("browser failed")
    assert current["one"].dmPelsWidth == 1920
    assert changes[-1][1:3] == (1920, 1080)
    assert claims[-1] == ("one", "exit")


def test_mode_not_offered(win32):
    _, changes, claims, _ = win32
    with (
        pytest.raises(WebSkrapError, match=r"1280x720.*1920x1080.*<resolutions>") as caught,
        _windows.hold(800, 600),
    ):
        pytest.fail("unavailable mode was accepted")
    assert caught.value.code == ErrorCode.BROWSER_LAUNCH
    assert changes == []
    assert claims[-1] == ("one", "exit")


def test_all_busy(win32):
    win32[3].update({"one", "two"})
    with pytest.raises(WebSkrapError, match=r"All 2.*<count>"), _windows.hold(1280, 720):
        pytest.fail("busy monitor was claimed")


def test_no_monitor(monkeypatch):
    monkeypatch.setattr(_windows, "_monitors", lambda: [])
    with (
        pytest.raises(WebSkrapError, match="Install the Virtual Display Driver"),
        _windows.hold(1280, 720),
    ):
        pytest.fail("missing driver was accepted")


def test_attach_and_detach(win32, monkeypatch):
    current, changes, _, _ = win32
    current["one"] = mode(0, 0)
    monkeypatch.setattr(_windows, "_right_edge", lambda: 5760)
    with _windows.hold(1280, 720) as position:
        assert position == (5760, 0)
    assert changes[-1][1:3] == (0, 0)
    assert current["one"].dmFields == 0x180020


def test_readback_failure_restores(win32, monkeypatch):
    _, changes, _, _ = win32
    monkeypatch.setattr(_windows, "_change", lambda name, value: changes.append(value.dmPelsWidth))
    with pytest.raises(WebSkrapError, match="not at 1280x720"), _windows.hold(1280, 720):
        pytest.fail("incorrect mode was accepted")
    assert changes == [1280, 1920]


def test_available_off_windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert not _windows.available()


def test_available_never_raises(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")

    def fail():
        raise OSError("driver unavailable")

    monkeypatch.setattr(_windows, "_monitors", fail)
    assert not _windows.available()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows byte-range locks")
def test_real_claim_skips_locked_monitor(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with _windows._claim(r"\\.\DISPLAY1") as first:
        assert first
        with _windows._claim(r"\\.\DISPLAY1") as second:
            assert not second
    with _windows._claim(r"\\.\DISPLAY1") as released:
        assert released
    assert len(list(tmp_path.rglob("*.lock"))) == 1


@pytest.mark.skipif(
    sys.platform != "win32" or not _windows.available(), reason="requires Windows with VDD"
)
def test_real_display_restores():
    monitor = _windows._monitors()[0]
    previous = _windows._mode(monitor.name)
    assert previous is not None
    with _windows.hold(1280, 720) as position:
        current = _windows._mode(monitor.name)
        assert current is not None
        assert (current.dmPelsWidth, current.dmPelsHeight) == (1280, 720)
        assert position == (current.x, current.y)
    restored = _windows._mode(monitor.name)
    if monitor.attached:
        assert restored is not None
        assert (restored.dmPelsWidth, restored.dmPelsHeight, restored.x, restored.y) == (
            previous.dmPelsWidth,
            previous.dmPelsHeight,
            previous.x,
            previous.y,
        )
    else:
        assert not next(m for m in _windows._monitors() if m.name == monitor.name).attached


def test_enumerates_adapter_and_monitor_identity(monkeypatch):
    adapter = _windows._Device()
    adapter.DeviceName = r"\\.\DISPLAY1"
    adapter.DeviceString = "Virtual Display Driver"
    adapter.StateFlags = 1
    other = _windows._Device()
    other.DeviceName = r"\\.\DISPLAY2"
    monitor = _windows._Device()
    monitor.DeviceID = r"ROOT\MTTVDD\0000"
    unrelated = _windows._Device()
    unrelated.DeviceName = r"\\.\DISPLAY3"
    devices = {
        None: [adapter, other, unrelated],
        adapter.DeviceName: [],
        other.DeviceName: [monitor],
        unrelated.DeviceName: [],
    }
    monkeypatch.setattr(_windows, "_devices", lambda parent=None: iter(devices[parent]))
    assert _windows._monitors() == [
        _windows._Monitor(adapter.DeviceName, True),
        _windows._Monitor(other.DeviceName, False),
    ]


def test_failed_mode_change_restores(win32, monkeypatch):
    _, changes, claims, _ = win32

    def fail_requested(name, value):
        changes.append(value.dmPelsWidth)
        if value.dmPelsWidth == 1280:
            raise WebSkrapError("DISP_CHANGE code -2", code=ErrorCode.BROWSER_LAUNCH)

    monkeypatch.setattr(_windows, "_change", fail_requested)
    with pytest.raises(WebSkrapError, match="DISP_CHANGE code -2"), _windows.hold(1280, 720):
        pytest.fail("failed mode change was accepted")
    assert changes == [1280, 1920]
    assert claims[-1] == ("one", "exit")


def test_detached_monitor_uses_registry_mode(win32, monkeypatch):
    current, changes, _, _ = win32
    saved = current["one"]
    current["one"] = mode(0, 0)
    monkeypatch.setattr(_windows, "_right_edge", lambda: 1920)
    monkeypatch.setattr(
        _windows,
        "_mode",
        lambda name, index=-1: saved if index == -2 else (current[name] if changes else None),
    )
    with _windows.hold(1280, 720) as position:
        assert position == (1920, 0)
    assert changes[-1][1:3] == (0, 0)


def test_recovers_interrupted_lease_before_reuse(win32):
    current, changes, _, _ = win32
    monitor = _windows._Monitor("one", True)
    journal = _windows._save_restore(monitor, mode())
    current["one"] = mode(1280, 720)
    with _windows.hold(1280, 720):
        assert changes[0][1:3] == (1920, 1080)
    assert not journal.exists()
    assert current["one"].dmPelsWidth == 1920


def test_recovery_rejects_changed_monitor_identity(win32):
    _, changes, _, _ = win32
    _windows._save_restore(_windows._Monitor("one", True, "previous-device"), mode())
    with pytest.raises(WebSkrapError, match="monitor identity changed"), _windows.hold(1280, 720):
        pytest.fail("unrelated monitor settings were changed")
    assert changes == []


def test_failed_restore_keeps_the_journal_for_the_next_lease(win32, monkeypatch):
    _, _, claims, _ = win32
    real_change = _windows._change

    def fail_restore(name, value):
        if value.dmPelsWidth == 1920:
            raise WebSkrapError("DISP_CHANGE code -1", code=ErrorCode.BROWSER_LAUNCH)
        real_change(name, value)

    monkeypatch.setattr(_windows, "_change", fail_restore)
    with (
        pytest.raises(WebSkrapError, match="code -1; the next virtual display lease retries"),
        _windows.hold(1280, 720),
    ):
        pass
    assert _windows._state_path("one", ".json").exists()
    assert claims[-1] == ("one", "exit")


@pytest.mark.parametrize(
    ("detached", "problem"), [(False, "not at 1920x1080"), (True, "still attached")]
)
def test_restore_that_reports_success_but_differs_keeps_the_journal(
    win32, monkeypatch, detached, problem
):
    current, _, _, _ = win32
    if detached:
        current["one"] = mode(0, 0)
        monkeypatch.setattr(_windows, "_right_edge", lambda: 1920)
    else:
        current["one"] = mode(x=1920)
    real_change = _windows._change

    def silent_restore(name, value):
        if value.dmPelsWidth != 1280:
            return
        real_change(name, value)

    monkeypatch.setattr(_windows, "_change", silent_restore)
    with (
        pytest.raises(WebSkrapError, match=f"{problem}; the next virtual display lease retries"),
        _windows.hold(1280, 720),
    ):
        pass
    assert _windows._state_path("one", ".json").exists()


def test_restore_waits_for_a_delayed_display_update(win32, monkeypatch):
    current, _, _, _ = win32
    pending = []
    real_change = _windows._change

    def delayed_restore(name, value):
        if value.dmPelsWidth == 1280:
            real_change(name, value)
        else:
            pending.append((name, _windows._Mode.from_buffer_copy(value)))

    def apply_pending(_seconds):
        for name, value in pending:
            current[name] = value
        pending.clear()

    monkeypatch.setattr(_windows, "_change", delayed_restore)
    monkeypatch.setattr(_windows.time, "sleep", apply_pending)
    monkeypatch.setattr(_windows, "VERIFY_TIMEOUT_S", 5)
    with _windows.hold(1280, 720):
        pass
    assert current["one"].dmPelsWidth == 1920
    assert not _windows._state_path("one", ".json").exists()


def test_recovery_verifies_the_restored_mode(win32, monkeypatch):
    current, _, _, _ = win32
    journal = _windows._save_restore(_windows._Monitor("one", True), mode())
    current["one"] = mode(1280, 720)
    monkeypatch.setattr(_windows, "_change", lambda name, value: None)
    with (
        pytest.raises(WebSkrapError, match="not at 1920x1080; the next virtual display lease"),
        _windows.hold(1280, 720),
    ):
        pytest.fail("an unrecovered monitor was leased")
    assert journal.exists()


def test_restore_leaves_a_replaced_monitor_alone(win32, monkeypatch):
    current, changes, _, _ = win32
    real_monitors = _windows._monitors

    with (
        pytest.raises(WebSkrapError, match="changed identity; the next virtual display lease"),
        _windows.hold(1280, 720),
    ):
        monkeypatch.setattr(
            _windows,
            "_monitors",
            lambda: [_windows._Monitor(m.name, m.attached, "replacement") for m in real_monitors()],
        )
    assert changes[-1][1:3] == (1280, 720)
    assert current["one"].dmPelsWidth == 1280
    assert _windows._state_path("one", ".json").exists()


def test_failed_apply_keeps_its_error_when_rollback_cleanup_fails(win32, monkeypatch):
    def fail_apply(name, value):
        if value.dmPelsWidth == 1280:
            raise WebSkrapError("DISP_CHANGE code -2", code=ErrorCode.BROWSER_LAUNCH)

    def locked(_path, missing_ok=False):
        raise PermissionError("journal in use")

    monkeypatch.setattr(_windows, "_change", fail_apply)
    monkeypatch.setattr(Path, "unlink", locked)
    with (
        pytest.raises(WebSkrapError, match="DISP_CHANGE code -2") as caught,
        _windows.hold(1280, 720),
    ):
        pytest.fail("failed mode change was accepted")
    assert caught.value.__notes__ == ["journal in use"]


def test_lease_refuses_a_mode_without_a_position(win32, monkeypatch):
    current, _, _, _ = win32
    real_change = _windows._change

    def no_position(name, value):
        real_change(name, value)
        current[name].dmFields &= ~0x20

    monkeypatch.setattr(_windows, "_change", no_position)
    with (
        pytest.raises(WebSkrapError, match="Cannot read the position of one"),
        _windows.hold(1280, 720),
    ):
        pytest.fail("a monitor without a position was leased")
    assert not _windows._state_path("one", ".json").exists()


def test_lease_refuses_an_attached_monitor_without_a_position(win32):
    current, changes, _, _ = win32
    current["one"].dmFields = 0
    with (
        pytest.raises(WebSkrapError, match="Cannot read the position of one"),
        _windows.hold(1280, 720),
    ):
        pytest.fail("a monitor without a position was leased")
    assert changes == []
    assert not _windows._state_path("one", ".json").exists()


def test_right_edge_refuses_a_display_without_a_position(monkeypatch):
    devices = []
    for name, fields in (("left", 0x20), ("right", 0)):
        device = _windows._Device()
        device.DeviceName = name
        device.StateFlags = 1
        devices.append((device, fields))
    modes = {}
    for device, fields in devices:
        modes[device.DeviceName] = mode(x=1920 if device.DeviceName == "right" else 0)
        modes[device.DeviceName].dmFields = fields
    monkeypatch.setattr(_windows, "_devices", lambda parent=None: iter(d for d, _ in devices))
    monkeypatch.setattr(_windows, "_mode", lambda name, index=-1: modes[name])
    with pytest.raises(WebSkrapError, match="Cannot read the position of right"):
        _windows._right_edge()
    modes["right"].dmFields = 0x20
    assert _windows._right_edge() == 3840
