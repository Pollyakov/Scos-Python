"""
The bright calibration counts only frames with the laser on (core/bright_light.py).

Rig, 2026-12-02 (session scos_20261202_161335): OK was clicked at "Please turn
on the laser" before the laser was on. The first 56 of 600 bright frames were
dark and went into spIm and spVar; κ²_corr came out 31 % too high. The user's
decision (2026-12-07): skip the dark frames at the start of the bright
calibration and count only lit ones. What these tests hold the window to:

  - lit = at least half the live picture's light above the dark calibration's
    ROI mean (the live picture read before the laser-off prompt);
  - only the dark frames *before the first lit one* are skipped; from then on
    every frame counts (no picking of bright frames out of a lit series);
  - skipped frames are not saved and not counted, and Calibration.h5 says how
    many there were;
  - no lit frame for 30 s stops the run — undone first, then the window;
  - no live picture → every frame counted, the check recorded as skipped.
"""

import os
import sys
import time

import h5py
import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PyQt6.QtWidgets import QApplication, QMessageBox
from PyQt6.QtCore import QObject, pyqtSignal

_app = QApplication.instance() or QApplication([])

from core import bright_light
from core.recorder import CALIBRATION_FILENAME
from core.session import State
from gui import safety_dialog
from gui.main_window import MainWindow

BLACK = 100.0                 # the rig cameras' black level, DU
DARK = BLACK + 1.0            # the 2026-12-02 dark frames: 101 DU
LIT = BLACK + 235.0           # …and the lit ones: 335 DU (live picture the same)
SIZE = 16
N = 10


def _frame(level: float) -> np.ndarray:
    return np.full((SIZE, SIZE), level, dtype=np.uint16)


class _FakeCamera(QObject):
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

    def __init__(self, black_level=BLACK):
        super().__init__()
        self.frames_emitted = 0
        self.black_level = black_level

    def set_max_frame_rate(self, enabled):
        return 118.0 if enabled else self.frame_rate

    def set_trigger(self, *a, **k):      pass
    def set_playback_source(self, source): return False
    def stop(self, *a, **k):             pass
    def set_exposure(self, *a, **k):     pass
    def set_gain(self, *a, **k):         pass
    def set_frame_rate(self, *a, **k):   pass
    def set_pixel_format(self, *a, **k): pass
    def start_capture(self, *a, **k):    pass
    def close(self, *a, **k):            pass
    def get_info(self):
        return {"serial": "40513592", "model": "a2A1920-160umPRO"}


@pytest.fixture
def windows(monkeypatch):
    """Every dialog the run opens: the two laser prompts answer OK, the red
    stop window and the probe-removal window are recorded."""
    seen = []
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: QMessageBox.StandardButton.Ok))

    def _critical(parent, title, text, *a, **k):
        seen.append({"title": title, "text": text, "state": parent._state,
                     "collector": parent._bright_cal_collector})
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(_critical))
    monkeypatch.setattr(safety_dialog, "show_probe_removal",
                        lambda *a, **k: seen.append({"title": "probe removal"}))
    return seen


@pytest.fixture
def make(monkeypatch, tmp_path, windows):
    made = []

    def _make(camera=None):
        w = MainWindow(camera=camera or _FakeCamera())
        w._output_root = tmp_path
        w.spn_n1.setValue(N)
        w.spn_n2.setValue(N)
        # The measurement's camera-thread intake is not what these test.
        monkeypatch.setattr(w, "_enable_measurement_intake", lambda mask: None)
        w._set_state(State.PREVIEW)
        made.append(w)
        return w
    yield _make
    for w in made:
        w._set_state(State.PREVIEW)
        w.close()


def _feed(w, level, n, t0=None, dt=0.05):
    t0 = time.monotonic() if t0 is None else t0
    for i in range(n):
        w.camera.frames_emitted = w._frames_seen + 1
        w._on_scos_frame(_frame(level), t0 + dt * i)
    return t0 + dt * n


def _to_bright(w, live=LIT):
    """Live picture, Start SCOS, a dark calibration: the window is then in
    BRIGHT_CAL, the laser prompt answered."""
    if live is not None:
        t0 = time.monotonic()
        for i in range(4):
            w._last_stats_time = 0.0
            w.camera.frames_emitted = w._frames_seen + 1
            w._on_scos_frame(_frame(live), t0 - 0.1 * (3 - i))
    w.btn_start_scos.blockSignals(True)
    w.btn_start_scos.setChecked(True)
    w.btn_start_scos.setText("Stop SCOS")
    w.btn_start_scos.blockSignals(False)
    w._start_dark_cal()
    w._skip_frames_until = 0
    _feed(w, DARK, N, t0=w._dark_light_after)
    assert w._state is State.BRIGHT_CAL
    w._skip_frames_until = 0


def _bright_attrs(w):
    with h5py.File(w._session_folder / CALIBRATION_FILENAME, "r") as f:
        return dict(f["bright"].attrs), f["bright/spIm"][()]


class TestRule:
    def test_limit_is_half_the_live_picture(self):
        assert bright_light.lit_limit(234.6) == pytest.approx(117.3)

    def test_no_limit_without_a_reference(self):
        assert bright_light.lit_limit(None) is None
        assert bright_light.lit_limit(2.0) is None          # too dim to judge by
        assert bright_light.lit_limit(float("nan")) is None

    def test_only_the_leading_dark_frames_are_skipped(self):
        s = bright_light.LeadingDarkSkipper(100.0)
        got = [s.count(x) for x in (1, 1, 1, 235, 90, 235)]
        assert got == [False, False, False, True, True, True]
        assert s.skipped == 3 and s.unlit_after_start == 1

    def test_no_check_counts_everything(self):
        s = bright_light.LeadingDarkSkipper(None)
        assert all(s.count(x) for x in (0, 1, 2))
        assert s.status == bright_light.SKIPPED_NO_REFERENCE


class TestLateLaser:
    def test_the_dark_frames_of_2_december_are_skipped(self, make, windows):
        w = make()
        _to_bright(w)
        t = _feed(w, DARK, 6)                      # OK clicked, laser still off
        assert w._bright_cal_collector.n_collected == 0
        assert "waiting for the laser light — 6 dark frame(s)" in w._calib_label.text()
        _feed(w, LIT, N, t0=t)
        assert w._state is State.MEASURING_INIT
        attrs, sp_im = _bright_attrs(w)
        assert attrs["n_frames"] == N
        assert attrs["frames_skipped_unlit"] == 6
        assert attrs["frames_unlit_after_start"] == 0
        assert attrs["light_check"] == bright_light.CHECKED
        assert attrs["light_check_zero_du"] == pytest.approx(DARK)
        assert attrs["light_check_reference_du"] == pytest.approx(LIT - DARK)
        assert attrs["light_check_limit_du"] == pytest.approx((LIT - DARK) / 2)
        # spIm is the lit frames' mean minus dark — no dark frame in it.
        assert np.allclose(sp_im, LIT - DARK)
        assert windows == []

    def test_skipped_frames_are_not_saved(self, make, monkeypatch):
        # Save Frames keeps exactly the frames the collector took.
        w = make()
        saved = []
        monkeypatch.setattr(w, "_save_frame",
                            lambda phase, frame, t: saved.append((phase, int(frame[0, 0]))))
        _to_bright(w)
        t = _feed(w, DARK, 5)
        _feed(w, LIT, N, t0=t)
        bright = [level for phase, level in saved if phase == "bright"]
        assert bright == [LIT] * N

    def test_laser_on_in_time_skips_nothing(self, make):
        w = make()
        _to_bright(w)
        _feed(w, LIT, N)
        attrs, _ = _bright_attrs(w)
        assert attrs["frames_skipped_unlit"] == 0

    def test_after_the_first_lit_frame_every_frame_counts(self, make):
        w = make()
        _to_bright(w)
        t = _feed(w, LIT, 3)
        t = _feed(w, DARK, 1, t0=t)                # a dip — counted, reported
        _feed(w, LIT, N - 4, t0=t)
        attrs, _ = _bright_attrs(w)
        assert attrs["n_frames"] == N
        assert attrs["frames_skipped_unlit"] == 0
        assert attrs["frames_unlit_after_start"] == 1

    def test_the_results_file_records_it(self, make):
        w = make()
        _to_bright(w)
        t = _feed(w, DARK, 2)
        _feed(w, LIT, N, t0=t)
        assert w._bright_light_record["frames_skipped_unlit"] == 2
        assert w._bright_light_record["light_check"] == bright_light.CHECKED


class TestNoLaserStops:
    def test_thirty_seconds_without_light(self, make, windows):
        w = make()
        _to_bright(w)
        # 206 dark frames at 20 Hz, as the cancelled run of 2026-12-02 — then on.
        t = _feed(w, DARK, 206)
        assert w._state is State.BRIGHT_CAL and windows == []   # 10 s: still waiting
        _feed(w, DARK, 400, t0=t)                  # past 30 s
        assert w._state is State.PREVIEW
        assert windows[0]["title"] == "Bright Calibration Stopped — No Laser Light"
        # Undone before the window opened: no collector to finish behind it.
        assert windows[0]["state"] is State.PREVIEW
        assert windows[0]["collector"] is None
        assert windows[1]["title"] == "probe removal"
        assert len(windows) == 2                   # once, not once per later frame
        assert w._session_folder is None
        assert w.btn_start_scos.text() == "Start SCOS"


class TestNoReference:
    def test_no_live_picture_counts_every_frame(self, make):
        w = make()
        _to_bright(w, live=None)
        _feed(w, DARK, N)                          # nothing to tell dark from lit
        attrs, _ = _bright_attrs(w)
        assert attrs["light_check"] == bright_light.SKIPPED_NO_REFERENCE
        assert "light_check_limit_du" not in attrs
        assert attrs["frames_skipped_unlit"] == 0

    def test_no_black_level_still_checked(self, make):
        # The zero is the dark calibration itself, so a source without a
        # black level (playback of an old folder) is checked all the same.
        w = make(camera=_FakeCamera(black_level=None))
        _to_bright(w)
        t = _feed(w, DARK, 3)
        _feed(w, LIT, N, t0=t)
        attrs, _ = _bright_attrs(w)
        assert attrs["frames_skipped_unlit"] == 3
