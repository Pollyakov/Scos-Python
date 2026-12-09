"""
The PC kept awake during a run, and the warning when frames stop.

Rig, 2026-12-02: the laptop, on battery, went into Modern Standby on its idle
timeout in the middle of a 10-min measurement. No frame arrived for 84 s, the
results file has a hole in its time axis, and the app logged nothing — the
frame-timing check runs only when a frame arrives. The user's decision
(2026-12-07): keep the PC awake from Start SCOS to the end, and warn when no
frames arrive for a few seconds.
"""

import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_app = QApplication.instance() or QApplication([])

from core import keep_awake
from core.session import State
from gui.main_window import MainWindow


class _StubCamera(QObject):
    frame_ready   = pyqtSignal(np.ndarray, float)
    display_ready = pyqtSignal(np.ndarray)
    error         = pyqtSignal(str)
    warning       = pyqtSignal(str)
    pixel_format  = "Mono12"
    exposure_us   = 8000
    gain_db       = 8.0
    frame_rate    = 20.0
    trigger_mode  = "Off"
    trigger_delay = 0

    def __init__(self):
        super().__init__()
        self.frames_emitted = 0

    def set_trigger(self, *a, **k):      pass
    def set_exposure(self, *a, **k):     pass
    def set_gain(self, *a, **k):         pass
    def set_frame_rate(self, *a, **k):   pass
    def set_pixel_format(self, *a, **k): pass
    def start_capture(self, *a, **k):    pass
    def stop(self, *a, **k):             pass
    def close(self, *a, **k):            pass
    def get_info(self):
        return {}


@pytest.fixture
def awake_calls(monkeypatch):
    calls: list[bool] = []
    monkeypatch.setattr(keep_awake, "set_keep_awake",
                        lambda on: calls.append(on) or True)
    return calls


@pytest.fixture
def shown(monkeypatch):
    msgs: list[str] = []
    monkeypatch.setattr(MainWindow, "_show_no_frames_window",
                        lambda self, msg: msgs.append(msg))
    return msgs


@pytest.fixture
def window(awake_calls, shown):
    w = MainWindow(camera=_StubCamera())
    w.spn_fps.setValue(20.0)
    w._set_state(State.PREVIEW)
    yield w
    w._set_state(State.PREVIEW)      # never close mid-measurement (tests/CLAUDE.md)
    w.close()


def _frame(w, t_capture: float) -> None:
    w._on_scos_frame(np.zeros((4, 4), dtype=np.uint16), t_capture)


# ---------------------------------------------------------------------------
# Keep awake
# ---------------------------------------------------------------------------

class TestKeepAwake:
    def test_on_from_the_dark_calibration_to_the_end(self, window, awake_calls):
        assert awake_calls == []
        window._set_state(State.DARK_CAL)
        assert awake_calls == [True]
        for s in (State.BRIGHT_CAL, State.MEASURING_INIT, State.MEASURING, State.FINISHED):
            window._set_state(s)
        assert awake_calls == [True]          # asked once, kept through the run
        window._set_state(State.PREVIEW)
        assert awake_calls == [True, False]

    @pytest.mark.parametrize("end", [State.PREVIEW, State.ERROR, State.IDLE])
    def test_released_on_every_way_out(self, window, awake_calls, end):
        window._set_state(State.BRIGHT_CAL)
        window._set_state(end)
        assert awake_calls == [True, False]

    def test_released_when_the_window_closes_mid_run(self, awake_calls, shown):
        w = MainWindow(camera=_StubCamera())
        w._set_state(State.DARK_CAL)
        w._dark_cal_collector = None
        w._discard_session_folder = lambda: None
        w.close()
        assert awake_calls[-1] is False

    def test_the_windows_call(self, monkeypatch):
        # The flags Windows needs: continuous, system and display.
        flags: list[int] = []
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(keep_awake, "_set_thread_execution_state",
                            lambda f: flags.append(f) or 1)
        assert keep_awake.set_keep_awake(True)
        assert keep_awake.set_keep_awake(False)
        assert flags == [0x80000003, 0x80000000]

    def test_refused_is_reported(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(keep_awake, "_set_thread_execution_state", lambda f: 0)
        assert keep_awake.set_keep_awake(True) is False

    def test_nothing_on_other_systems(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        assert keep_awake.set_keep_awake(True) is False

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_accepts_it(self):
        assert keep_awake.set_keep_awake(True)
        assert keep_awake.set_keep_awake(False)


# ---------------------------------------------------------------------------
# No frames
# ---------------------------------------------------------------------------

class TestNoFramesWarning:
    def test_warned_when_frames_stop_during_a_measurement(self, window, shown, monkeypatch):
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        window._watch_frames()
        assert shown == []                                  # just arrived
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 4.0)
        window._watch_frames()
        assert len(shown) == 1 and "for 4 s" in shown[0]
        assert "No frames from the camera since" in window.status.currentMessage()
        window._watch_frames()
        assert len(shown) == 1                              # once, not every second

    def test_reported_when_they_come_back(self, window, shown, monkeypatch):
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 84.0)
        window._watch_frames()
        _frame(window, t0 + 84.0)
        assert len(shown) == 2
        assert "Frames arrive again. None came for 84 s" in shown[1]
        assert "Frames came back after 84 s" in window.status.currentMessage()

    def test_a_sleep_the_timer_never_saw_is_reported(self, window, shown):
        # Asleep, the PC runs no timers: the first frame after it tells.
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        _frame(window, t0 + 83.7)
        assert len(shown) == 1 and "None came for 84 s" in shown[0]

    def test_normal_frames_are_quiet(self, window, shown):
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        for i in range(100):
            _frame(window, t0 + 0.05 * i)
        window._watch_frames()
        assert shown == []

    def test_a_busy_gui_thread_is_no_gap(self, window, shown, monkeypatch):
        # Frames captured 50 ms apart but handled late, together: capture
        # times decide, not when the GUI thread got to them.
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 5.0)
        _frame(window, t0 + 0.05)
        _frame(window, t0 + 0.10)
        assert shown == []

    @pytest.mark.parametrize("state", [State.PREVIEW, State.IDLE, State.FINISHED])
    def test_not_outside_the_calibrations_and_measurement(self, window, shown,
                                                           monkeypatch, state):
        window._set_state(state)
        t0 = time.monotonic()
        _frame(window, t0)
        _frame(window, t0 + 10.0)
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 30.0)
        window._watch_frames()
        assert shown == []

    @pytest.mark.parametrize("state", [State.DARK_CAL, State.BRIGHT_CAL,
                                       State.MEASURING_INIT])
    def test_also_during_the_calibrations(self, window, shown, monkeypatch, state):
        window._set_state(state)
        t0 = time.monotonic()
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 4.0)
        window._watch_frames()
        assert len(shown) == 1

    def test_a_state_change_starts_the_watch_over(self, window, shown, monkeypatch):
        t0 = time.monotonic()
        _frame(window, t0)                                  # last frame in PREVIEW
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 10.0)
        window._set_state(State.BRIGHT_CAL)                 # long laser prompt
        window._watch_frames()
        assert shown == []
        _frame(window, t0 + 10.05)                          # no gap across the change
        assert shown == []

    def test_slow_frame_rate_waits_five_frames(self, window, shown, monkeypatch):
        window.spn_fps.setValue(1.0)
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 4.0)
        window._watch_frames()
        assert shown == []                                  # 4 s < 5 frames at 1 Hz
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 5.5)
        window._watch_frames()
        assert len(shown) == 1

    def test_not_over_a_modal_dialog(self, window, shown, monkeypatch):
        window._set_state(State.MEASURING)
        t0 = time.monotonic()
        _frame(window, t0)
        monkeypatch.setattr(time, "monotonic", lambda: t0 + 4.0)
        monkeypatch.setattr(QApplication, "activeModalWidget", staticmethod(lambda: object()))
        window._watch_frames()
        assert shown == []
