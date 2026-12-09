"""
Main application window.
Combines: live image, SCOS time-series plot, camera controls panel.
"""

import collections
import datetime
import functools
import json
import logging
import os
import re
import shutil
import time
import warnings
from pathlib import Path

logger = logging.getLogger(__name__)

import numpy as np
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QHBoxLayout, QVBoxLayout,
    QGroupBox, QLabel, QLineEdit, QDoubleSpinBox, QSpinBox,
    QPushButton, QCheckBox, QComboBox, QSplitter, QGridLayout, QScrollArea,
    QStatusBar, QFileDialog, QMessageBox, QFrame
)
from PyQt6.QtCore import Qt, QEvent, QEventLoop, QSize, QTimer, QThread, pyqtSignal
import scipy.io

from camera    import CameraThread
from processor import (SCOSProcessor, GainRescaledWarning, GainTableError,
                       shrink_mask_for_window)
from core.session   import (BrightCalCollector, DarkCalCollector, State,
                            NORM_METHOD_MEAN, NORM_METHOD_PERCENTILE,
                            choose_norm_method, normalization_constant)
from core.recorder  import (CALIBRATION_FILENAME, RESULTS_FILENAME, HDF5Recorder,
                            write_calibration)
from core.results_figure import save_results_figure
from core.pipeline  import MAX_WORKERS, RealtimePipeline
from core.crop      import Crop, circle_mask, crop_for_circle
from core.frame_writer import FRAMES_DIRNAME, FrameWriter, frames_folder_name
from core import bright_light, dark_light, disk_space, keep_awake
from gui.image_widget import ImageWidget
from gui.plot_widget  import PlotWidget
# Imported as a module, not by name, so tests and tools/rehearsal.py can
# replace its windows (they would otherwise wait for a click forever).
from gui import safety_dialog

# "Norm. type" choices: internal name → the wording shown in the GUI, which is
# also what the results file's metadata.normalization_type records.
NORM_TYPE_LABELS = {
    "seconds":   "Number of seconds",
    "pulsation": "Pulsation lower level",
}


class _ControlsScrollArea(QScrollArea):
    """The right-hand control panel, scrolling vertically if it ever must.

    A safety net for U3. A window may never be smaller than its contents'
    minimum, so a panel taller than the screen pushes the window — status
    bar, warnings and all — past the bottom edge. Inside a scroll area the
    panel asks for almost no height, so the window always fits; on the rig
    screen the panel fits as it is and no scrollbar appears.

    It does ask for its full *width*: there is no horizontal scrollbar, so a
    narrower area would clip the fields. Qt's own hint does not follow the
    panel, hence the overrides. When the panel's layout changes (a longer
    label, a shown widget) Qt passes that on to the window only after a delay
    — once, in a test, not within a second — so the event filter passes it on
    at once.
    """

    def __init__(self, panel: QWidget):
        super().__init__()
        self.setWidget(panel)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QScrollArea.Shape.NoFrame)
        panel.installEventFilter(self)

    def _width_for(self, panel_width: int) -> int:
        return (panel_width + self.verticalScrollBar().sizeHint().width()
                + 2 * self.frameWidth())

    def minimumSizeHint(self) -> QSize:
        return QSize(self._width_for(self.widget().minimumSizeHint().width()),
                     super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        hint = self.widget().sizeHint()
        return QSize(self._width_for(hint.width()), hint.height())

    def eventFilter(self, obj, event) -> bool:
        if obj is self.widget() and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(obj, event)


class _CalibrationLoaderThread(QThread):
    """Background thread: streams dark TIFFs + computes spVar from main TIFFs."""
    done     = pyqtSignal(bool, str)   # (success, status message)
    progress = pyqtSignal(str)         # human-readable step description

    def __init__(self, processor, dark_dir, main_dir, smoothing_mat,
                 scale, window_size, parent=None):
        super().__init__(parent)
        self._proc    = processor
        self._dark    = dark_dir
        self._main    = main_dir        # NEW: compute spVar from raw frames
        self._smooth  = smoothing_mat   # fallback if main_dir is None
        self._scale   = scale
        self._window  = window_size

    def run(self):
        try:
            self._proc.load_calibration_mat(
                smoothing_mat=self._smooth,
                dark_dir=self._dark,
                main_dir=self._main,
                scale=self._scale,
                window_size=self._window,
                on_progress=self.progress.emit,
            )
            n_dark = len(list(self._dark.glob("*.tiff"))) if self._dark else 0
            src    = "computed from frames" if self._main else "loaded from mat"
            self.done.emit(True, f"dark:{n_dark}  spVar:{src}")
        except Exception as e:
            self.done.emit(False, str(e))


class _ArduinoUploadThread(QThread):
    """Background thread that compiles and uploads the Arduino sketch."""
    progress = pyqtSignal(str)          # intermediate status messages
    done     = pyqtSignal(bool, str)    # (success, final message)

    def __init__(self, exposure_ms: float, frame_rate_hz: float, parent=None):
        super().__init__(parent)
        self._exposure_ms   = exposure_ms
        self._frame_rate_hz = frame_rate_hz

    def run(self):
        try:
            from arduino_uploader import upload_sketch
            ok, msg = upload_sketch(
                self._exposure_ms,
                self._frame_rate_hz,
                on_progress=self.progress.emit,
            )
        except Exception as exc:
            ok, msg = False, f"Arduino upload error: {exc}"
        self.done.emit(ok, msg)



class MainWindow(QMainWindow):
    def __init__(self, camera=None, h5_replay=None):
        super().__init__()
        self.setWindowTitle("SCOS — Speckle Contrast Optical Spectroscopy")

        # State
        self._mask        = None   # full ROI circle — used for display and calibration
        self._scos_mask   = None   # shrunk by window//2+1 — used for κ² processing only
        self._start_time  = None
        self._frame_count = 0
        self._proc_times  = []   # rolling window of process() durations (ms)
        self._last_proc_label_time = 0.0
        self._last_logged_dropped_count = 0   # for change-triggered app.log warnings
        self._last_stats_time = 0.0
        self._last_display_time = 0.0
        self._calib_thread:   _CalibrationLoaderThread | None = None
        self._arduino_thread: _ArduinoUploadThread | None = None
        self._recorder:       HDF5Recorder | None = None
        self._roi_circ:       dict = {}
        # The camera's image area, read back from the camera after Start Video
        # and after every Cut/Full Image (todo U6). None until known, and for
        # sources that cannot crop. Frames of any other size are skipped — see
        # _on_scos_frame — and counted here until the first right-size one.
        self._camera_crop:    Crop | None = None
        self._frames_wrong_size: int = 0

        # Frame-timing check (_check_frame_timing): capture times of the last
        # few seconds of frames; frames captured before _rate_ignore_before
        # are left out (see _reset_frame_timing); whether the mismatch warning
        # / the "timing OK" log line have been given since the last reset; the
        # warning window, kept so a repeat updates it instead of stacking.
        self._rate_times:          collections.deque[float] = collections.deque()
        self._rate_ignore_before:  float = time.monotonic() + self._RATE_SETTLE_S
        self._rate_warned:         bool  = False
        self._rate_ok_logged:      bool  = False
        self._rate_box:            QMessageBox | None = None

        # No-frames watch (_watch_frames, rig 2026-12-02: the PC slept for 84 s
        # mid-measurement and nothing noticed): when the last frame arrived;
        # when the watch last started over (state change, camera restart —
        # see _reset_frame_timing); since when frames have been missing, once
        # the warning has been given; its window. Checked once a second.
        self._last_frame_arrival:  float = time.monotonic()
        self._frame_watch_since:   float = time.monotonic()
        self._no_frames_since:     float | None = None
        self._last_capture:        float | None = None
        self._no_frames_box:       QMessageBox | None = None
        self._frame_watch_timer = QTimer(self)
        self._frame_watch_timer.setInterval(1000)
        self._frame_watch_timer.timeout.connect(self._watch_frames)
        self._frame_watch_timer.start()
        # Whether this window has asked Windows to keep the PC awake
        # (core/keep_awake.py) — from Start SCOS to the end of the run.
        self._keep_awake_on:       bool = False

        # Session state machine
        self._state:           State       = State.IDLE
        self._bfi_norm:        float | None = None              # mean BFI over baseline window
        # How that constant was actually produced, for Params.normalizationMethod
        # — NORM_METHOD_MEAN or NORM_METHOD_PERCENTILE. Not the same as
        # _norm_type, which is the mode the operator picked in the GUI: in the
        # default "seconds" mode the recording's length decides, so the method
        # is not known until the run ends (see _finalize_normalization).
        self._bfi_norm_method: str          = NORM_METHOD_MEAN
        # Last timestamp seen in this run. This is `timeVec(end)` in the
        # reference, and it decides mean vs percentile at close.
        self._last_result_t:   float        = 0.0
        self._bfi_norm_buffer: list[tuple[float, float]] = []  # (t, bfi_raw) during MEASURING_INIT
        # Length of the baseline window the constant was actually computed
        # over, for Params.normalizationWindowSec. Usually the spinbox's
        # _norm_seconds; shorter when the run was stopped before the window
        # closed (open question 11, see _normalize_early_stop).
        self._bfi_norm_window_s: float      = 0.0
        # Guard against a measurement that can never start because every
        # corrected kappa^2 is <= 0 (see _abort_on_invalid_k2).
        self._n_invalid_k2:        int  = 0
        # Frames this window has received, and the arrival index below which
        # they are stale — see _flush_stale_frames().
        self._frames_seen:         int  = 0
        self._skip_frames_until:   int  = 0
        # Dark calibration at the camera's maximum frame rate (todo U11): dark
        # frames skipped because this thread fell behind (_on_scos_frame), the
        # capture times of the first and last one collected, the rate the
        # camera reported and its frame count at the start — for the summary
        # line and Calibration.h5 (_finish_dark_cal).
        self._dark_skipped:         int          = 0
        self._dark_t_first:         float | None = None
        self._dark_t_last:          float | None = None
        self._dark_camera_rate:     float | None = None
        self._dark_emitted_start:   int          = 0
        self._dark_wall_start:      float        = 0.0
        self._dark_backlog_floor:   int | None   = None
        # Set when set_max_frame_rate(False) raised — see _set_dark_max_rate.
        self._frame_rate_restore_failed: bool    = False
        # Is the camera dark for the dark calibration (core/dark_light.py)?
        # (capture time, ⟨I⟩) of the live picture in PREVIEW, trailing
        # _DARK_LIGHT_REF_S: the reference, read before the laser prompt opens.
        self._preview_light: list[tuple[float, float]] = []
        self._dark_light_black: float | None = None    # None = check skipped
        self._dark_light_ref:   float | None = None    # live picture above it
        self._dark_light_limit: float        = dark_light.FIXED_LIMIT_DU
        self._dark_light_basis: str          = "fixed"
        self._dark_light_ceiling: float | None = None  # at or above = the laser
        self._dark_light_watching: bool      = False   # first frames still checked
        self._dark_light_after: float        = float("inf")
        self._dark_light_t0:    float | None = None
        self._dark_light_n:     int          = 0
        self._dark_light_max:   float | None = None
        # Every collected dark frame's ROI light — the flicker of a leak.
        self._dark_frame_light = dark_light.FrameLight()
        # True while the light-leak window is open: frames that arrive behind
        # it must not reach the finished collector (or _finish_dark_cal again).
        self._dark_light_deciding: bool = False
        # What Calibration.h5 keeps of the check, for the results file too.
        self._dark_light_record: dict = {}
        # The live picture's ⟨I⟩ (DU, black level included), read with the
        # dark check's reference before the laser-off prompt — also the
        # reference of the bright calibration's light check (core/bright_light.py).
        self._live_light_du:    float | None = None
        # The bright calibration's light check: which frames are counted, the
        # dark zero it measures from, the capture time of the first bright
        # frame, and what Calibration.h5 and the results file keep of it.
        self._bright_light:        bright_light.LeadingDarkSkipper | None = None
        self._bright_light_zero:   float = 0.0
        self._bright_light_mask:   np.ndarray | None = None
        self._bright_t_first:      float | None = None
        self._bright_light_record: dict = {}
        self._invalid_k2_reported: bool = False
        # Trailing (t, mean_i) from every result, for the end-of-session
        # laser-off check (E3). todo.md claims the last mean_i is "already
        # available"; it is not — it is only ever a parameter of
        # _on_scos_result, so it has to be kept here on purpose.
        self._intensity_history: list[tuple[float, float]] = []
        # Set only while _laser_off_check() is waiting for one fresh frame, so
        # the per-frame handler is not copying a 700x700 array it will never
        # look at. See _await_fresh_frame().
        self._awaiting_laser_off_frame: bool = False
        self._laser_off_frame: np.ndarray | None = None
        # How the last laser-off check ended — safety_dialog.PROBE_PASSED /
        # _SKIPPED / _FAILED. Chooses the probe-removal window shown once the
        # session is saved (U2).
        self._laser_off_outcome: str = safety_dialog.PROBE_SKIPPED
        self._norm_seconds:           float       = 5.0          # baseline window length (seconds)
        self._norm_type:              str         = "seconds"    # "seconds" | "pulsation"
        self._measurement_duration_s: float       = float('inf') # ∞ = run until Stop SCOS
        self._measuring_start_time:   float | None = None         # set when normalization ends
        self._arduino_debounce = QTimer(self)
        self._arduino_debounce.setSingleShot(True)
        self._arduino_debounce.setInterval(1000)  # 1 second
        self._arduino_debounce.timeout.connect(self._upload_arduino)
        # Raw-frame saving (docs/Plan_Frame_Saving.md): this run's writer —
        # None when Save Frames is off or no run is on — and a 1 s timer that
        # reports frames that could not be saved and, every CHECK_INTERVAL_S
        # of a measurement, the free disk space (_check_frame_saving).
        self._frame_writer: FrameWriter | None = None
        self._frames_not_saved_reported: int = 0
        self._last_disk_check: float = 0.0
        self._frame_save_timer = QTimer(self)
        self._frame_save_timer.setInterval(1000)
        self._frame_save_timer.timeout.connect(self._check_frame_saving)

        # Calibration state (dark and bright are mutually exclusive)
        self._dark_cal_collector:      DarkCalCollector   | None = None
        self._bright_cal_collector:    BrightCalCollector | None = None
        self._dark_cal_trigger_was_on: bool = False
        # Output layout: the operator picks a parent folder once (remembered for
        # the lifetime of the window), and every run creates its own timestamped
        # session folder underneath it. Calibration, results and figure all land
        # in that one folder — see merged_worklist.md #8 and docs/session_tab.
        self._output_root:    Path | None = None
        self._session_folder: Path | None = None
        # The folder chosen in a previous launch (B3). Only ever the folder
        # dialog's *starting directory* — it is deliberately not loaded into
        # _output_root, because _output_root being None is what makes the
        # dialog appear, and writing a session into the previous subject's
        # folder without being asked is worse than one extra click.
        self._last_output_root: Path | None = None

        # Camera & processor
        self.camera    = camera if camera is not None else CameraThread()
        self.processor = SCOSProcessor()
        self._h5_replay = h5_replay          # not None → HDF5 replay mode
        self._scos_worker = RealtimePipeline(self.processor, n_workers=3, parent=self)
        self._scos_worker.start()

        self._build_ui()
        self._fit_to_screen()
        self._load_config()
        self._apply_loaded_settings()
        self._connect_signals()
        self._upload_arduino_at_launch()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)

        # Left: image + plot stacked
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.image_widget = ImageWidget()
        self.plot_widget  = PlotWidget()
        splitter.addWidget(self.image_widget)
        splitter.addWidget(self.plot_widget)
        splitter.setStretchFactor(0, 1)   # image : plot = 1 : 4 — graph is primary
        splitter.setStretchFactor(1, 4)
        self.image_widget.setMinimumHeight(80)
        self.plot_widget.setMinimumHeight(200)
        root.addWidget(splitter, stretch=3)

        # Right: controls panel
        root.addWidget(self._build_controls(), stretch=1)

        # Status bar
        self.status = QStatusBar()
        self.setStatusBar(self.status)
        self.status.showMessage("Ready — camera not started")
        # The live frame readout has a label of its own (todo K1/K4). Written
        # up to 30 times a second, it used to go through showMessage() and so
        # replaced every message within moments — the session folder, the
        # closing "Session finished … | laser-off note", the overload warning.
        # A permanent widget sits at the right and showMessage() never hides
        # it, so messages now stay until the next event replaces them. Kept
        # short: it takes its width from the message area.
        self._frame_info_label = QLabel("")
        self.status.addPermanentWidget(self._frame_info_label)

        self._last_fps_time = time.time()
        self._fps_count = 0


    # Room left for the title bar and borders Windows draws around the window
    # (≈ 30 logical px at 150 % on the rig PC); resize() sets the inside only.
    _WINDOW_FRAME_ALLOWANCE = QSize(16, 48)

    def _fit_to_screen(self) -> None:
        """Make the un-maximized size fit the screen (todo U3).

        main.py opens the window maximized, but "Restore Down" returns it to
        its normal size. Left to Qt, that is two thirds of the screen — on
        the rig PC 853 × 533, too short for the control panel, which then
        needs its scrollbar. Use the contents' preferred size instead, capped
        to the screen's free area, centred.
        """
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        room = avail.size() - self._WINDOW_FRAME_ALLOWANCE
        size = self.sizeHint().boundedTo(room).expandedTo(self.minimumSizeHint())
        self.resize(size)
        # move() places the outer frame, so centre the inside plus its frame.
        self.move(avail.left() + max(0, (room.width()  - size.width())  // 2),
                  avail.top()  + max(0, (room.height() - size.height()) // 2))

    def _build_controls(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        layout.setSpacing(4)
        layout.setContentsMargins(4, 4, 4, 4)

        # The fields sit two to a row (todo U3/U4). One per row made the panel
        # 861 px tall, and the rig screen (1280 × 800 at 150 % scaling, less
        # the taskbar) leaves about 690: the maximized window squeezed every
        # field below its minimum height so they overlapped, and a normal
        # window was pushed past the bottom edge, status bar and all.
        # tests/test_window_fits_screen.py holds the panel to that budget.

        # --- Camera Controls ---
        self.cam_group = QGroupBox("Camera")
        cam_grid = self._field_grid(self.cam_group)

        self.cmb_format = QComboBox()
        self.cmb_format.addItems(["Mono8", "Mono10", "Mono12"])
        self.cmb_format.setCurrentText("Mono12")
        self._grid_field(cam_grid, 0, 0, "Format:", self.cmb_format)

        self.spn_exposure = self._grid_spin(
            cam_grid, 0, 1, "Exposure (ms):", 0.021, 10000.0, 8.0, 3, step=0.1
        )
        self.spn_gain = self._grid_spin(
            cam_grid, 1, 0, "Gain (dB):", 0.0, 24.0, 8.0, 1, step=0.5
        )
        self.spn_fps = self._grid_spin(
            cam_grid, 1, 1, "Frame Rate (Hz):", 1.0, 220.0, 20.0, 1, step=1.0
        )
        self.spn_trigger_delay = self._grid_spin(
            cam_grid, 2, 0, "Trigger Delay (µs):", 0.0, 1e6, 0.0, 0, step=100.0
        )
        self.chk_trigger = QCheckBox("External Trigger")
        cam_grid.addWidget(self.chk_trigger, 2, 2, 1, 2)
        layout.addWidget(self.cam_group)

        # --- Video Controls ---
        self.btn_start_video = QPushButton("Start Video")
        self.btn_start_video.setCheckable(True)
        layout.addWidget(self.btn_start_video)

        # --- SCOS Controls ---
        self.scos_group = QGroupBox("SCOS")
        scos_grid = self._field_grid(self.scos_group)

        # First in the box because it is the first thing the protocol asks
        # for (SCOS_protocol.md:13) and the first thing an operator setting up
        # a subject wants to fill in.
        self.txt_recording_name = QLineEdit()
        self.txt_recording_name.setPlaceholderText("optional — e.g. subject03_rest")
        self.txt_recording_name.setToolTip(
            "Prefix for this session's folder. A timestamp is always appended, "
            "so two runs with the same name never collide.\n"
            "Left empty, the folder is named scos_<date>_<time>."
        )
        scos_grid.addWidget(QLabel("Recording name:"), 0, 0)
        scos_grid.addWidget(self.txt_recording_name, 0, 1, 1, 3)

        self.spn_n1 = self._grid_int_spin(
            scos_grid, 1, 0, "Dark Frames:", 10, 3000, 600, step=50
        )
        self.spn_n2 = self._grid_int_spin(
            scos_grid, 1, 1, "Bright Frames:", 10, 3000, 600, step=50
        )
        self.spn_window = self._grid_int_spin(
            scos_grid, 2, 0, "Window Size:", 3, 51, 7, step=2
        )
        self.spn_workers = self._grid_int_spin(
            scos_grid, 2, 1, "Processing workers:", 1, MAX_WORKERS, 3, step=1
        )
        self.spn_duration = self._grid_spin(
            scos_grid, 3, 0, "Measuring duration (min):", 0.0, 240.0, 0.0, 1, step=1.0
        )
        self.spn_duration.setSpecialValueText("∞")
        self.spn_duration.setToolTip(
            "Measuring duration in minutes.\n"
            "0 = run until Stop SCOS is clicked  |  max 240 min (4 h)"
        )

        # Normalization type row
        self.cmb_norm_type = QComboBox()
        self.cmb_norm_type.addItems([NORM_TYPE_LABELS["seconds"],
                                     NORM_TYPE_LABELS["pulsation"]])
        self.spn_norm_seconds = QSpinBox()
        self.spn_norm_seconds.setRange(1, 60)
        self.spn_norm_seconds.setValue(5)
        self.spn_norm_seconds.setSuffix(" s")
        scos_grid.addWidget(QLabel("Norm. type:"), 4, 0)
        scos_grid.addWidget(self.cmb_norm_type, 4, 1, 1, 2)
        scos_grid.addWidget(self.spn_norm_seconds, 4, 3)
        _cores = os.cpu_count() or 4
        self.spn_workers.setToolTip(
            f"Parallel threads for κ² computation.\n"
            f"This machine has {_cores} logical cores.\n"
            f"Recommended: 1–{max(1, _cores - 2)}  (leave cores for GUI + camera)"
        )

        layout.addWidget(self.scos_group)

        # --- Action buttons (outside scos_group so they are never locked) ---
        self.btn_start_scos = QPushButton("Start SCOS")
        self.btn_start_scos.setCheckable(True)
        self.btn_start_scos.setEnabled(False)
        self.btn_start_scos.setStyleSheet("""
            QPushButton          { background:#2a7a2a; color:white; font-weight:bold;
                                   padding:4px; border-radius:3px; }
            QPushButton:checked  { background:#7a2a2a; }
            QPushButton:disabled { background:#444; color:#888; font-weight:normal; }
        """)
        layout.addWidget(self.btn_start_scos)

        # Saves every dark, bright and measurement frame as one TIFF per frame
        # in the session's Frames folder, laid out for Vika's MATLAB script
        # (docs/Plan_Frame_Saving.md). ~4.7 MB per full 1216 x 1936 frame,
        # ~340 GB/hour at 20 Hz, so Start SCOS checks the free space first.
        # Off at every launch — deliberately not a remembered setting: a box
        # that fills a disk in an hour should never be on without being ticked.
        # Bigger, inside a coloured border, and "Frames will be saved" shows
        # while it is ticked: a plain checkbox was missed in two rig sessions
        # running (todo U12, 2026-10-22).
        self.save_frames_strip = QFrame()
        self.save_frames_strip.setObjectName("saveFramesStrip")
        self.save_frames_strip.setStyleSheet(
            "QFrame#saveFramesStrip { border:2px solid #d39e00; border-radius:4px; }")
        strip_layout = QHBoxLayout(self.save_frames_strip)
        strip_layout.setContentsMargins(8, 4, 8, 4)
        self.chk_save_frames = QCheckBox("Save Frames")
        self.chk_save_frames.setStyleSheet("font-size:14px;")
        self.chk_save_frames.setChecked(False)
        self.chk_save_frames.setToolTip(
            "Save every raw frame (dark, bright and measurement) as TIFF files\n"
            "in the session's Frames folder. Full frame: ~340 GB per hour at\n"
            "20 Hz — Start SCOS checks the free disk space first."
        )
        self.lbl_save_frames = QLabel("Frames will be saved")
        self.lbl_save_frames.setStyleSheet("font-size:11px; font-style:italic;")
        self.lbl_save_frames.setVisible(False)
        self.chk_save_frames.toggled.connect(self.lbl_save_frames.setVisible)
        strip_layout.addWidget(self.chk_save_frames)
        strip_layout.addWidget(self.lbl_save_frames, 1)
        layout.addWidget(self.save_frames_strip)

        # --- Status indicator ---
        status_group = QGroupBox("Status")
        status_layout = QVBoxLayout(status_group)
        status_layout.setSpacing(2)
        status_layout.setContentsMargins(4, 8, 4, 4)

        # Top row: state name (left) + time remaining (right)
        state_row = QHBoxLayout()
        self._state_label = QLabel("IDLE")
        self._state_label.setStyleSheet(
            "font-size: 15px; font-weight: bold; color: #888888;"
        )
        self._time_left_label = QLabel("")
        self._time_left_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._time_left_label.setStyleSheet(
            "font-size: 13px; font-weight: bold; color: #00aaff;"
        )
        self._time_left_label.hide()
        state_row.addWidget(self._state_label)
        state_row.addWidget(self._time_left_label)
        status_layout.addLayout(state_row)

        # Second row: calibration / normalization progress
        self._calib_label = QLabel("")
        self._calib_label.setWordWrap(True)
        self._calib_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._calib_label.setStyleSheet("font-size: 11px; color: #aaaaaa;")
        status_layout.addWidget(self._calib_label)
        layout.addWidget(status_group)

        # --- Info labels ---
        info_group = QGroupBox("Info")
        info_layout = QGridLayout(info_group)
        info_layout.setVerticalSpacing(1)
        info_layout.setHorizontalSpacing(12)
        info_layout.setContentsMargins(4, 8, 4, 4)

        self._fps_label  = QLabel("FPS  : --")
        self._proc_label = QLabel("Proc : -- ms")
        for lbl in (self._fps_label, self._proc_label):
            lbl.setStyleSheet("font-weight: bold; color: #00cc44;")
        self._proc_label.setStyleSheet("font-weight: bold; color: #ffaa00;")

        self.lbl_dropped = QLabel()
        self._show_frame_loss(0, 0)

        self.lbl_size   = QLabel("Size : --")
        self.lbl_mean_i = QLabel("⟨I⟩  : --")
        self.lbl_p5     = QLabel("p5   : --")
        self.lbl_p95    = QLabel("p95  : --")
        self.lbl_kappa  = QLabel("κ²   : --")
        self.lbl_bfi    = QLabel("1/κ² : --")
        self.lbl_roi    = QLabel("ROI  : full frame")
        # Two columns: rate and dropped frames on the left, image values on
        # the right.
        left  = (self._fps_label, self._proc_label, self.lbl_dropped,
                 self.lbl_size, self.lbl_roi)
        right = (self.lbl_mean_i, self.lbl_p5, self.lbl_p95,
                 self.lbl_kappa, self.lbl_bfi)
        for row, (lbl_l, lbl_r) in enumerate(zip(left, right)):
            info_layout.addWidget(lbl_l, row, 0)
            info_layout.addWidget(lbl_r, row, 1)
        layout.addWidget(info_group)

        layout.addStretch()
        return _ControlsScrollArea(panel)

    @staticmethod
    def _field_grid(group: QGroupBox) -> QGridLayout:
        """Grid for a box of fields, two to a row: label, field, label, field."""
        grid = QGridLayout(group)
        grid.setVerticalSpacing(2)
        grid.setHorizontalSpacing(6)
        grid.setContentsMargins(4, 8, 4, 4)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        return grid

    @staticmethod
    def _grid_field(grid: QGridLayout, row: int, col: int, label: str,
                    widget: QWidget) -> None:
        """Put `label` and `widget` in field column `col` (0 or 1) of `row`."""
        grid.addWidget(QLabel(label), row, 2 * col)
        grid.addWidget(widget, row, 2 * col + 1)

    @classmethod
    def _grid_spin(cls, grid, row, col, label, min_, max_, default, decimals, step=1.0):
        spn = QDoubleSpinBox()
        spn.setRange(min_, max_)
        spn.setValue(default)
        spn.setDecimals(decimals)
        spn.setSingleStep(step)
        cls._grid_field(grid, row, col, label, spn)
        return spn

    @classmethod
    def _grid_int_spin(cls, grid, row, col, label, min_, max_, default, step=1):
        spn = QSpinBox()
        spn.setRange(min_, max_)
        spn.setValue(default)
        spn.setSingleStep(step)
        cls._grid_field(grid, row, col, label, spn)
        return spn

    # ------------------------------------------------------------------
    # Config loading
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Settings persistence (todo.md B3)
    # ------------------------------------------------------------------
    #
    # Two files. scos_config.json is tracked by git and holds the defaults; the
    # app never writes it. scos_config.local.json (gitignored) holds what the
    # operator last used and overrides the defaults key by key. Writing the
    # tracked file instead would leave the rig's working tree permanently dirty
    # and turn every `git pull` there into a possible conflict. Deleting the
    # local file resets the app to the defaults.

    CONFIG_FILENAME       = "scos_config.json"
    LOCAL_CONFIG_FILENAME = "scos_config.local.json"

    @staticmethod
    def _config_dir() -> Path:
        # SCOS_CONFIG_DIR exists for the test suite (tests/conftest.py), so
        # that hundreds of w.close() calls never touch the real files.
        override = os.environ.get("SCOS_CONFIG_DIR")
        return Path(override) if override else Path(__file__).resolve().parent.parent

    @staticmethod
    def _read_json(path: Path) -> dict:
        """A missing or unreadable file is simply no settings, never a crash."""
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
            logger.warning("Ignoring unreadable config %s: %s", path, exc)
            return {}
        return data if isinstance(data, dict) else {}

    def _load_config(self):
        """Fill the widgets from the defaults, then from the operator's last settings."""
        d = self._config_dir()
        cfg = self._read_json(d / self.CONFIG_FILENAME)
        cfg.update(self._read_json(d / self.LOCAL_CONFIG_FILENAME))

        root = cfg.get("output_root")
        if isinstance(root, str) and root:
            self._last_output_root = Path(root)

        for key, apply_fn in {
            "pixel_format":    lambda v: self.cmb_format.setCurrentText(str(v)),
            "exposure_ms":     lambda v: self.spn_exposure.setValue(float(v)),
            "gain_db":         lambda v: self.spn_gain.setValue(float(v)),
            "frame_rate_hz":   lambda v: self.spn_fps.setValue(float(v)),
            "trigger_delay_us": lambda v: self.spn_trigger_delay.setValue(float(v)),
            "external_trigger": lambda v: self.chk_trigger.setChecked(bool(v)),
            "window_size":     lambda v: self.spn_window.setValue(int(v)),
            "n_dark_frames":   lambda v: self.spn_n1.setValue(int(v)),
            "n_bright_frames": lambda v: self.spn_n2.setValue(int(v)),
            "norm_seconds":    lambda v: self.spn_norm_seconds.setValue(int(float(v))),
            "norm_type":       lambda v: self.cmb_norm_type.setCurrentIndex(
                                   0 if str(v) == "seconds" else 1),
            "measurement_duration_min": lambda v: self.spn_duration.setValue(float(v)),
            "n_workers":               lambda v: self.spn_workers.setValue(int(v)),
        }.items():
            if key in cfg:
                try:
                    apply_fn(cfg[key])
                except (ValueError, TypeError):
                    pass

    def _apply_loaded_settings(self) -> None:
        """Copy the loaded settings that live outside their widgets.

        _load_config() runs before _connect_signals(), so the handlers that
        copy these widgets into their attributes never saw the loaded values:
        until 2026-10-19 a saved 1-min duration showed in its box but never
        stopped the run, and a saved "Pulsation lower level" showed in the
        dropdown while the run normalized by "Number of seconds". The camera
        settings, window size and frame counts are read from their widgets
        when they are used. A loaded External Trigger tick is handled by
        _upload_arduino_at_launch(), after the signals are connected.

        Set directly, not through _on_duration_changed(): that one may open
        the "Short Recording Detected" question at every launch.
        """
        minutes = float(self.spn_duration.value())
        self._measurement_duration_s = float('inf') if minutes == 0.0 else minutes * 60.0
        self._on_norm_type_changed(self.cmb_norm_type.currentIndex())
        self._norm_seconds = float(self.spn_norm_seconds.value())

    def _current_settings(self) -> dict:
        """The widget values, under exactly the keys _load_config() reads."""
        cfg = {
            "pixel_format":             self.cmb_format.currentText(),
            "exposure_ms":              float(self.spn_exposure.value()),
            "gain_db":                  float(self.spn_gain.value()),
            "frame_rate_hz":            float(self.spn_fps.value()),
            "trigger_delay_us":         float(self.spn_trigger_delay.value()),
            "external_trigger":         bool(self.chk_trigger.isChecked()),
            "window_size":              int(self.spn_window.value()),
            "n_dark_frames":            int(self.spn_n1.value()),
            "n_bright_frames":          int(self.spn_n2.value()),
            "measurement_duration_min": float(self.spn_duration.value()),
            "norm_type":                ("seconds" if self.cmb_norm_type.currentIndex() == 0
                                         else "pulsation"),
            "norm_seconds":             int(self.spn_norm_seconds.value()),
            "n_workers":                int(self.spn_workers.value()),
        }
        root = self._output_root or self._last_output_root
        if root is not None:
            cfg["output_root"] = str(root)
        # The recording name is deliberately absent: it names one subject's
        # session, and carrying it into the next launch would mislabel the next.
        return cfg

    def _is_playback(self) -> bool:
        """True for the playback sources: --mock-h5, --mock-folder, --mock-tiff."""
        cam = self.camera
        return (self._h5_replay is not None
                or hasattr(cam, "get_calibration_mat")      # --mock-folder
                or getattr(cam, "is_synthetic", False))     # --mock-tiff

    def _has_real_camera(self) -> bool:
        """True for the real camera — see CameraThread.persists_settings."""
        return (not self._is_playback()
                and getattr(self.camera, "persists_settings", False))

    def _save_config(self) -> bool:
        """Write the operator's settings to the local override file.

        Only for a real camera — see CameraThread.persists_settings. Written to
        a temp file and swapped in with os.replace, which is atomic, so a crash
        mid-write can never leave a half-written file that breaks the next
        launch. Keys this version does not know about are preserved.
        """
        if not self._has_real_camera():
            return False
        path = self._config_dir() / self.LOCAL_CONFIG_FILENAME
        cfg = self._read_json(path)
        cfg.update(self._current_settings())
        tmp = path.with_name(path.name + ".tmp")
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump(cfg, f, indent=4)
                f.write("\n")
            os.replace(tmp, path)
        except OSError:
            logger.exception("Could not save settings to %s", path)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        logger.info("Settings saved to %s", path)
        return True

    # ------------------------------------------------------------------
    # State machine
    # ------------------------------------------------------------------

    # From Start SCOS until the run has fully ended: ROI and crop are locked.
    _RUN_STATES = (State.DARK_CAL, State.BRIGHT_CAL, State.MEASURING_INIT,
                   State.MEASURING, State.FINISHED)

    _STATE_COLORS = {
        State.IDLE:           "#888888",
        State.PREVIEW:        "#aabbcc",
        State.DARK_CAL:       "#ffaa00",
        State.BRIGHT_CAL:     "#ffaa00",
        State.MEASURING_INIT: "#ffdd00",
        State.MEASURING:      "#00cc44",
        State.FINISHED:       "#00aaff",
        State.ERROR:          "#ff4444",
    }

    def _set_state(self, new_state: State) -> None:
        logger.info("State: %s → %s", self._state.name, new_state.name)
        self._state = new_state
        self._reset_frame_timing(rearm=False)
        self._update_keep_awake()
        color = self._STATE_COLORS.get(new_state, "#888888")
        self._state_label.setStyleSheet(
            f"font-size: 15px; font-weight: bold; color: {color}; padding: 2px;"
        )
        self._state_label.setText(new_state.name.replace("_", " "))
        # Lock ROI edits while worker threads are reading processor ROI
        # state concurrently in process() — dragging the circle mid-run is
        # a data race, not just a UX nuisance (see merged_worklist.md #3).
        # Since U6 the lock starts at Start SCOS (plan decision D2): the mask
        # goes into Calibration.h5 at the end of the dark calibration, and the
        # calibrations must be taken with the same crop as the measurement.
        # It ends only at PREVIEW, which a finished run reaches after the
        # laser-off check (that check measures a fresh frame with the run's
        # mask) — not when _set_params_enabled(True) unlocks the fields, which
        # happens before the check.
        self.image_widget.set_roi_locked(new_state in self._RUN_STATES)
        # Cut/Full Image restart the camera: only with the video running and
        # no run on (plan 4.6).
        self.image_widget.set_cut_available(
            new_state == State.PREVIEW and hasattr(self.camera, "set_roi"))

    # ------------------------------------------------------------------
    # Signal connections
    # ------------------------------------------------------------------

    def _connect_signals(self):
        # Camera thread signals
        self.camera.display_ready.connect(self._on_display_frame)   # 30 FPS cap → GUI
        # Queued (GUI thread): FPS/intensity labels, calibration collectors,
        # raw-frame saving. SCOS intake is NOT here any more — see
        # _connect_pipeline_intake().
        self.camera.frame_ready.connect(self._on_scos_frame)
        self.camera.error.connect(self._on_camera_error)
        self.camera.warning.connect(self._on_camera_warning)

        # SCOS worker thread signals (results arrive on GUI thread via queued connection)
        self._scos_worker.result_ready.connect(self._on_scos_result)
        self._scos_worker.error_occurred.connect(self._on_scos_error)
        self._connect_pipeline_intake()

        if self._h5_replay is not None:
            self._h5_replay.result_ready.connect(self._on_scos_result)
            self._h5_replay.finished_replay.connect(self._on_h5_replay_finished)

        # Video start/stop
        self.btn_start_video.toggled.connect(self._toggle_video)

        # SCOS start/stop
        self.btn_start_scos.toggled.connect(self._toggle_scos)

        # Camera parameter changes (live)
        self.spn_exposure.valueChanged.connect(
            lambda v: self.camera.set_exposure(v * 1000))   # ms → µs
        self.spn_exposure.valueChanged.connect(self._schedule_arduino_reupload)
        self.spn_gain.valueChanged.connect(self.camera.set_gain)
        self.spn_fps.valueChanged.connect(self.camera.set_frame_rate)
        self.spn_fps.valueChanged.connect(self._schedule_arduino_reupload)
        # The trigger stays off while the Arduino program is still on its way
        # (see _arduino_pending).
        self.spn_trigger_delay.valueChanged.connect(
            lambda v: self.camera.set_trigger(
                self.chk_trigger.isChecked() and not self._arduino_pending(), v))
        self.chk_trigger.toggled.connect(self._on_trigger_toggled)
        self.cmb_format.currentTextChanged.connect(self.camera.set_pixel_format)
        # Each of these changes the frame timing or restarts the camera: the
        # frame-timing check starts over (Cut/Full Image, state changes and
        # the Arduino's answer reset it where they happen).
        for changed in (self.spn_exposure.valueChanged, self.spn_fps.valueChanged,
                        self.spn_trigger_delay.valueChanged, self.chk_trigger.toggled,
                        self.cmb_format.currentTextChanged):
            changed.connect(self._reset_frame_timing)

        # ROI
        self.image_widget.roi_changed.connect(self._on_roi_changed)
        self.image_widget.cut_requested.connect(self._on_cut_requested)

        # Window size → processor
        self.spn_window.valueChanged.connect(
            lambda v: setattr(self.processor, 'window_size', v))

        # Measurement duration
        self.spn_duration.valueChanged.connect(self._on_duration_changed)

        # Normalization type + seconds
        self.cmb_norm_type.currentIndexChanged.connect(self._on_norm_type_changed)
        self.spn_norm_seconds.valueChanged.connect(
            lambda v: setattr(self, "_norm_seconds", float(v))
        )

    # ------------------------------------------------------------------
    # Pipeline intake wiring
    # ------------------------------------------------------------------

    def _connect_pipeline_intake(self) -> None:
        """Feed the camera's frames straight into the pipeline, off the GUI thread.

        DirectConnection means RealtimePipeline.on_frame() executes on the
        *camera* thread, so a full input queue blocks the grab loop — real
        backpressure, absorbed by Pylon's own 20-frame buffer — instead of
        piling frames up in Qt's unbounded queued-connection event queue while
        the GUI thread is busy (Implementation_Plan §2).
        """
        self.camera.frame_ready.connect(
            self._scos_worker.on_frame, Qt.ConnectionType.DirectConnection
        )
        self._scos_worker.overload_detected.connect(self._on_overload)

    def _disconnect_pipeline_intake(self) -> None:
        """Unhook the current pipeline before it is replaced or stopped.

        A stopped pipeline no longer drains its input queue, so a camera thread
        still connected to it would block for the full put timeout on every
        single frame. Must run before the old pipeline is torn down.
        """
        try:
            self.camera.frame_ready.disconnect(self._scos_worker.on_frame)
        except TypeError:
            pass   # not connected (e.g. _NullCamera in HDF5 replay mode)
        try:
            self._scos_worker.overload_detected.disconnect(self._on_overload)
        except TypeError:
            pass

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _toggle_video(self, checked: bool):
        if self._h5_replay is not None:
            self._toggle_video_h5(checked)
            return

        if checked:
            try:
                self.camera.pixel_format  = self.cmb_format.currentText()
                self.camera.exposure_us   = self.spn_exposure.value() * 1000
                self.camera.gain_db       = self.spn_gain.value()
                self.camera.frame_rate    = self.spn_fps.value()
                # With the Arduino program still on its way the camera runs on
                # its own clock: a triggered camera would get no pulses while
                # the Arduino restarts, and give up after 10 s. _on_arduino_done
                # switches the trigger on once the program is running.
                trigger_on = self.chk_trigger.isChecked() and not self._arduino_pending()
                if self.chk_trigger.isChecked() and not trigger_on:
                    logger.info("Start Video with the trigger off until the "
                                "Arduino program is sent")
                self.camera.trigger_mode  = "On" if trigger_on else "Off"
                self.camera.trigger_delay = self.spn_trigger_delay.value()
                logger.info(
                    "Start Video — format=%s  exposure=%.1f ms  gain=%.1f dB  "
                    "fps=%.1f Hz  trigger=%s",
                    self.camera.pixel_format,
                    self.spn_exposure.value(),
                    self.camera.gain_db,
                    self.camera.frame_rate,
                    self.camera.trigger_mode,
                )
                self.camera.start_capture()
                self.btn_start_video.setText("Stop Video")
                self.btn_start_scos.setEnabled(True)
                self.status.showMessage("Video running")
                # The image area the camera starts with — the full sensor, or
                # the crop kept from before a Stop Video — before the state
                # change, which enables Cut/Full Image.
                crop = getattr(self.camera, "applied_crop", None)
                if crop is not None:
                    self._apply_camera_crop(crop)
                self._set_state(State.PREVIEW)
                # Read back actual camera params and update spinboxes
                self._sync_params_from_camera()
                # Auto-load calibration when replaying a real recording folder
                is_mock_folder = hasattr(self.camera, "get_calibration_mat")
                if is_mock_folder:
                    # External trigger and Arduino make no sense in playback mode
                    self.chk_trigger.blockSignals(True)
                    self.chk_trigger.setChecked(False)
                    self.chk_trigger.setEnabled(False)
                    self.chk_trigger.blockSignals(False)
                    self._auto_load_folder_calibration()
            except Exception as e:
                logger.exception("Failed to start video: %s", e)
                self.btn_start_video.setChecked(False)
                QMessageBox.critical(self, "Camera Error", str(e))
        else:
            logger.info("Stop Video")
            # Close the intake gate before camera.stop(), which wait()s on the
            # camera thread with no timeout. Every route to stopping capture
            # passes through here — including _on_camera_error, which unchecks
            # Start Video directly without going through _toggle_scos.
            self._scos_worker.disable_intake()
            self.btn_start_scos.setChecked(False)
            self.btn_start_scos.setEnabled(False)
            self.chk_trigger.setEnabled(True)   # re-enable in case it was disabled for mock-folder
            # Cancel any in-progress calibration gracefully
            if self._state == State.DARK_CAL:
                self._dark_cal_collector = None
                self._calib_label.setText("Dark cal cancelled")
            elif self._state == State.BRIGHT_CAL:
                self._bright_cal_collector = None
                self._calib_label.setText("Bright cal cancelled")
            self.camera.stop()
            self.btn_start_video.setText("Start Video")
            self.status.showMessage("Video stopped")
            self._set_state(State.IDLE)

    def _toggle_video_h5(self, checked: bool):
        """Start/stop HDF5 replay — no camera, no processor."""
        if checked:
            meta = self._h5_replay.get_metadata()
            self.spn_fps.setValue(meta.get("frame_rate_hz", 20.0))
            self.spn_exposure.setValue(meta.get("exposure_ms", 8.0))
            self.spn_gain.setValue(meta.get("gain_db", 8.0))
            self._start_time  = time.time()
            self._bfi_norm        = None
            self._bfi_norm_buffer = []
            self.plot_widget.reset()
            # Show a placeholder so the image panel isn't empty (no frames in HDF5)
            placeholder = np.full((700, 700), 512, dtype=np.uint16)
            self.image_widget.update_frame(placeholder)
            self._h5_replay.start_replay()
            self._set_state(State.MEASURING_INIT)
            self.btn_start_video.setText("Stop Replay")
            self.btn_start_scos.setEnabled(False)   # replay drives results directly
            self.chk_trigger.setEnabled(False)
            self.status.showMessage(f"Replaying: {self._h5_replay._path.name}")
        else:
            self._h5_replay.stop()
            self.btn_start_video.setText("Start Replay")
            self.status.showMessage("Replay stopped")
            self._set_state(State.IDLE)

    def _on_h5_replay_finished(self):
        """Called when H5ReplayThread exhausts the file (non-loop mode)."""
        self.btn_start_video.setChecked(False)
        self.btn_start_video.setText("Start Replay")
        self.status.showMessage("Replay finished")
        self._set_state(State.FINISHED)

    # Stylesheet applied to the Camera / SCOS group boxes while SCOS is running.
    # Qt's built-in disabled appearance is too subtle in dark themes, so we set
    # explicit colors that are unmistakably different from the active state.
    # A styled QGroupBox loses the room Qt keeps for its title, which then sat
    # on the first row of fields (todo U4) — margin-top and the title's
    # position give it back, about as high as the unlocked box.
    _LOCKED_GROUP_STYLE = """
        QGroupBox {
            color: #555555;
            border: 1px solid #333333;
            margin-top: 1.1em;
        }
        QGroupBox::title {
            color: #555555;
            subcontrol-origin: margin;
            subcontrol-position: top left;
            left: 0px;
        }
        QDoubleSpinBox, QDoubleSpinBox:disabled,
        QSpinBox,       QSpinBox:disabled {
            color: #484848;
            background-color: #1c1c1c;
            border: 1px solid #2e2e2e;
        }
        QComboBox, QComboBox:disabled {
            color: #484848;
            background-color: #1c1c1c;
            border: 1px solid #2e2e2e;
        }
        QCheckBox, QCheckBox:disabled { color: #484848; }
        QLabel                        { color: #505050; }
    """

    def _set_params_enabled(self, enabled: bool) -> None:
        """Lock / unlock all Camera and SCOS parameter inputs during a session."""
        for widget in (
            self.txt_recording_name,
            self.cmb_format,
            self.spn_exposure,
            self.spn_gain,
            self.spn_fps,
            self.spn_trigger_delay,
            self.chk_trigger,
            self.spn_window,
            self.spn_n1,
            self.spn_n2,
            self.spn_duration,
            self.cmb_norm_type,
            self.spn_norm_seconds,
            self.spn_workers,
            self.chk_save_frames,
        ):
            widget.setEnabled(enabled)

        # Apply / remove the explicit locked stylesheet so the visual change is
        # obvious even in dark themes where Qt's default disabled look is subtle.
        locked_ss = "" if enabled else self._LOCKED_GROUP_STYLE
        self.cam_group.setStyleSheet(locked_ss)
        self.scos_group.setStyleSheet(locked_ss)

    def _reset_start_button(self) -> None:
        """Put Start SCOS back to its un-pressed state after a refused run.

        blockSignals keeps setChecked() from re-entering _toggle_scos with
        checked=False, which would run the whole Stop branch against a session
        that never started.
        """
        self.btn_start_scos.blockSignals(True)
        self.btn_start_scos.setChecked(False)
        self.btn_start_scos.setText("Start SCOS")
        self.btn_start_scos.blockSignals(False)
        self._set_params_enabled(True)

    # ------------------------------------------------------------------
    # Is the laser on for the bright calibration? (core/bright_light.py)
    # ------------------------------------------------------------------
    # Rig, 2026-12-02: OK clicked at "turn on the laser" before the laser was
    # on — 56 of 600 bright frames dark, κ²_corr 31 % too high. The dark
    # frames before the first lit one are skipped (user's decision,
    # 2026-12-07); none lit for NO_LIGHT_TIMEOUT_S stops the run.

    def _prepare_bright_light_check(self) -> None:
        """After OK at the bright prompt: the zero (the dark calibration's ROI
        mean) and the limit from the live picture read before the laser-off
        prompt."""
        dark = self.processor.dark_mean
        self._bright_light_mask = (self._dark_frame_mask(dark.shape)
                                   if dark is not None else None)
        self._bright_light_zero = (bright_light.roi_mean(dark, self._bright_light_mask)
                                   if dark is not None else 0.0)
        reference = (None if self._live_light_du is None or dark is None
                     else self._live_light_du - self._bright_light_zero)
        self._bright_light = bright_light.LeadingDarkSkipper(
            bright_light.lit_limit(reference))
        self._bright_t_first = None
        record = {"light_check": self._bright_light.status,
                  "light_check_zero_du": self._bright_light_zero}
        if reference is not None:
            record["light_check_reference_du"] = reference
        if self._bright_light.limit is not None:
            record["light_check_limit_du"] = self._bright_light.limit
        self._bright_light_record = record
        if self._bright_light.limit is None:
            logger.info("Bright calibration light check skipped — live picture %s "
                        "(dark zero %.1f DU); every frame counted",
                        "none" if reference is None else f"{reference:.1f} DU",
                        self._bright_light_zero)
        else:
            logger.info("Bright calibration light check: live picture %.1f DU above "
                        "the dark zero %.1f DU → a lit frame has ≥ %.1f DU",
                        reference, self._bright_light_zero, self._bright_light.limit)

    def _bright_frame_counts(self, du: np.ndarray, t_capture: float) -> bool:
        """Judge one bright frame. False = not counted: dark before the first
        lit frame, or — after NO_LIGHT_TIMEOUT_S without one — the run has
        been stopped."""
        check = self._bright_light
        if check is None or check.limit is None:
            return True
        if self._bright_t_first is None:
            self._bright_t_first = t_capture
        light = bright_light.roi_mean(du, self._bright_light_mask) - self._bright_light_zero
        was_started = check.started
        if check.count(light):
            if not was_started and check.skipped:
                logger.warning("Bright calibration: laser light from %.1f s after the "
                               "first frame — %d dark frame(s) before it skipped "
                               "(%.1f DU, limit %.1f DU)",
                               t_capture - self._bright_t_first, check.skipped,
                               light, check.limit)
            return True
        if check.skipped == 1:
            logger.info("Bright calibration: first frame dark (%.1f DU above the dark "
                        "zero, limit %.1f DU) — waiting for the laser light",
                        light, check.limit)
        waited = t_capture - self._bright_t_first
        if waited < bright_light.NO_LIGHT_TIMEOUT_S:
            self._calib_label.setText(
                f"Bright cal: waiting for the laser light — {check.skipped} dark "
                f"frame(s) skipped")
            return False
        logger.warning("Bright calibration stopped: no lit frame in %.0f s (%d frames, "
                       "at most %.1f DU, limit %.1f DU)", waited, check.skipped,
                       light, check.limit)
        # Undo first, dialog second — see _abandon_calibration.
        self._abandon_calibration("Bright cal stopped — no laser light")
        QMessageBox.critical(
            self, "Bright Calibration Stopped — No Laser Light",
            f"No frame was lit in the {bright_light.NO_LIGHT_TIMEOUT_S:.0f} s after "
            "OK was clicked at \"Please turn on the laser\".\n\n"
            "The bright calibration counts only frames with the laser light on the "
            "subject. Nothing was measured.\n\n"
            "Check that the laser is on and reaches the measurement area, then "
            "click Start SCOS again.")
        self._show_probe_removal(safety_dialog.PROBE_CANCELLED)
        return False

    def _close_bright_light_check(self) -> None:
        """Into the record: how many frames were skipped, and any lit-series
        frame that fell under the limit (counted — see core/bright_light.py)."""
        check = self._bright_light
        if check is None:
            return
        self._bright_light_record["frames_skipped_unlit"] = check.skipped
        self._bright_light_record["frames_unlit_after_start"] = check.unlit_after_start
        if check.limit is not None:
            logger.info("Bright calibration light check: %d dark frame(s) skipped "
                        "at the start", check.skipped)
        if check.unlit_after_start:
            logger.warning("Bright calibration: %d frame(s) under the light limit "
                           "after the laser came on — counted; was the laser "
                           "switched off for a moment?", check.unlit_after_start)
        self._bright_light = None

    def _abandon_calibration(self, label: str) -> None:
        """Undo a run that ends before its measurement began (todo K2, K3).

        Every early way out of the calibration sequence comes through here:
        Cancel at the bright prompt, an error from either collector, and Stop
        SCOS during DARK_CAL or BRIGHT_CAL — Stop Video presses Stop SCOS, so
        it arrives here too. (Closing the window mid-calibration does not;
        closeEvent needs only the folder step.) Before this, each path undid its own subset: the
        parameters stayed locked after a Cancel or an error, playback stayed on
        the dark folder after a stop during dark calibration, and an error
        during dark calibration also left the external trigger off.

        The state goes to PREVIEW and the collectors are dropped first. The
        error paths show a modal dialog after this, and a real dialog runs a
        nested event loop that keeps delivering frames: with the state still
        DARK_CAL and a finished collector, each one would call _finish_*_cal
        again and open another dialog.
        """
        dark_pending = self._state == State.DARK_CAL
        self._set_state(State.PREVIEW)
        self._dark_cal_collector   = None
        self._bright_cal_collector = None
        self._calib_label.setText(label)
        # K3 — a no-op unless --mock-folder playback is on its dark folder.
        self._set_playback_source("main")
        # The set frame rate back (todo U11) — under dark_pending alone, so a
        # run with the trigger Off gets it too (plan pitfall P2), and before
        # the trigger below (P1).
        if dark_pending:
            self._set_dark_max_rate(False)
        # Only while dark calibration still had the trigger switched off:
        # _finish_dark_cal has restored it for every later exit, and setting
        # it again would make a real camera restart grabbing for nothing.
        if dark_pending and self._dark_cal_trigger_was_on:
            self.camera.set_trigger(True, self.spn_trigger_delay.value())
        self._reset_start_button()
        self._discard_session_folder()

    def _discard_session_folder(self) -> None:
        """Deal with the folder of a run that never reached its measurement.

        Empty — the run was abandoned before anything was written — it is
        removed, so cancelled runs do not litter the output root. Not empty —
        after dark calibration it holds a Calibration.h5 with only the dark
        group — it is renamed to `<name>_cancelled` instead (the user's choice,
        2026-10-07): nothing measured is deleted, and it cannot be mistaken for
        a finished session missing its results.

        Saved calibration frames count as something in it: they are kept with
        the partial calibration. The frame writer is closed first — Windows
        cannot rename a folder with a file open in it.
        """
        self._close_frame_writer()
        folder, self._session_folder = self._session_folder, None
        if folder is None or not folder.is_dir():
            return
        try:
            folder.rmdir()          # only ever removes an empty directory
            logger.info("Run cancelled — removed empty %s", folder)
            return
        except OSError:
            pass
        target = folder.with_name(f"{folder.name}_cancelled")
        try:
            folder.rename(target)
        except OSError:
            logger.exception("Run cancelled — could not rename %s; left in place",
                             folder)
            self.status.showMessage(f"Run cancelled — {folder} left in place")
            return
        logger.warning("Run cancelled before the measurement — %s renamed to %s "
                       "(partial calibration, no results)", folder, target.name)
        # Only into a folder kept anyway — an empty one is still removed above.
        # It says why the run stopped (e.g. light during the dark calibration).
        self._copy_app_log(target)
        self.status.showMessage(
            f"Run cancelled — partial calibration kept in {target}")

    def _toggle_scos(self, checked: bool):
        if checked:
            # The Arduino program is still being sent: when it arrives,
            # _on_arduino_done restarts the camera with the trigger on — in the
            # middle of the dark calibration, which runs with the trigger off.
            if self._arduino_pending():
                logger.info("Start SCOS refused — the Arduino program is still "
                            "being sent")
                QMessageBox.information(
                    self, "Arduino Not Ready",
                    "The Arduino program is still being sent (about 10 seconds).\n\n"
                    "Click Start SCOS again when the status bar says "
                    "\"Arduino: trigger pulses active\".")
                self._reset_start_button()
                return
            # No ROI circle — never set, or removed with Clear ROI. The mask is
            # then the whole frame, mostly pixels the laser does not reach, and
            # κ² divides by ⟨I⟩² window by window: those near-zero windows swamp
            # the mean (rig 2026-11-29, session scos_20261129_170200: mean
            # κ²_corr −1.4e7, 184 of 332 points ≤ 0), and the dark calibration's
            # light check has no lit live picture to compare with. User's
            # decision 2026-11-29: refuse. Whole frames can still be saved — the
            # crop follows Cut/Full Image, not the ROI.
            if self._roi_circ.get("r", 0) <= 0:
                logger.info("Start SCOS refused — no ROI set")
                QMessageBox.warning(
                    self, "No ROI Set",
                    "Set the ROI on the laser spot first, then click Start SCOS "
                    "again.\n\n"
                    "Cut Image is recommended — but don't click it if you want "
                    "to save whole frames.")
                self._reset_start_button()
                return
            # An ROI with no pixel left for κ² (todo B5): the circle dragged off
            # the image, or so small that the edge trim for the window removes
            # all of it. Without this the run went through both calibrations
            # and then measured over nothing. Checked on the shrunk mask the
            # measurement will use; the ROI and Window Size are locked from
            # here on, so it cannot change before the measurement starts.
            if (self._mask is not None and not shrink_mask_for_window(
                    self._mask, self.spn_window.value()).any()):
                logger.info("Start SCOS refused — the ROI has no pixel left for κ² "
                            "(%d px on the image, window %d)",
                            int(self._mask.sum()), self.spn_window.value())
                QMessageBox.warning(
                    self, "ROI Outside the Image",
                    "The ROI circle has no pixels on the image that can be "
                    "measured — it is outside the image, or too small for "
                    f"Window Size {self.spn_window.value()}.\n\n"
                    "Move the circle onto the image or make it larger "
                    "(or click Auto ROI), then click Start SCOS again.")
                self._reset_start_button()
                return
            logger.info(
                "Start SCOS — window=%d  gain=%.1f dB  format=%s  fps=%.1f Hz",
                self.spn_window.value(), self.spn_gain.value(),
                self.cmb_format.currentText(), self.spn_fps.value(),
            )
            # Set processor params now so they're ready when measurement begins
            self.processor.window_size = self.spn_window.value()
            self.processor.gain_db     = self.spn_gain.value()
            fmt = self.cmb_format.currentText()
            self.processor.bit_depth   = int(fmt.replace("Mono", ""))
            # G[DU/e] is resolved here, before anything else changes state: a
            # camera that is not in the gain table must stop the run now, while
            # nothing has been started and there is nothing to unwind.
            if not self._prepare_gain():
                self._reset_start_button()
                return
            self.btn_start_scos.setText("Stop SCOS")
            self._set_params_enabled(False)   # lock all parameter inputs
            # Recreate pipeline with the currently selected worker count.
            # Unhook the camera from the outgoing pipeline first — once it is
            # stopped nothing drains its queue, and a camera thread still
            # feeding it would stall on every frame.
            self._disconnect_pipeline_intake()
            # Its results are no longer wanted: don't make it work through a
            # backlog first (todo K5).
            self._scos_worker.stop(discard_queued=True)
            self._scos_worker.wait(2000)
            n_workers = self.spn_workers.value()
            self._scos_worker = RealtimePipeline(self.processor, n_workers=n_workers, parent=self)
            self._scos_worker.result_ready.connect(self._on_scos_result)
            self._scos_worker.error_occurred.connect(self._on_scos_error)
            self._connect_pipeline_intake()
            self._scos_worker.start()
            self._last_logged_dropped_count = 0
            self._show_frame_loss(0, 0)
            logger.info("Pipeline started with %d workers", n_workers)
            # Begin calibration sequence: dark cal → bright cal → measure
            self._start_dark_cal()
        else:
            logger.info("Stop SCOS")
            # Was this a real measurement, or an abandoned calibration? Only a
            # measurement gets finalized — cancelling during DARK_CAL/BRIGHT_CAL
            # has no results to write, so it must not pass through FINISHED.
            was_measuring = self._state in (State.MEASURING_INIT, State.MEASURING)
            # The laser is on during the bright calibration (and the subject is
            # in place): stopping there needs the probe warning too.
            bright_stopped = self._state == State.BRIGHT_CAL
            self._scos_worker.disable_intake()   # camera stops feeding immediately
            # Kept before _scos_mask is cleared below: the laser-off check must
            # measure over the same ROI the processor used, so that its reading
            # is comparable with the Intensity values recorded during the run.
            laser_check_mask = (self._scos_mask if self._scos_mask is not None
                                else self._mask)
            self._scos_mask            = None
            self._measuring_start_time = None
            self._time_left_label.hide()
            # Cancel any in-progress calibration
            if self._state == State.DARK_CAL:
                self._abandon_calibration("Dark cal cancelled")
            elif self._state == State.BRIGHT_CAL:
                self._abandon_calibration("Bright cal cancelled")
            self.btn_start_scos.setText("Start SCOS")
            self._set_params_enabled(True)    # restore all parameter inputs
            # Bound unconditionally: the closing message below is guarded by the
            # same `was_measuring` flag, but leaving this to the guard alone
            # makes an unbound-local NameError one edit away.
            session_folder = None
            laser_note     = None
            # Reset on every stop, so the previous run's result can never
            # choose this run's probe-removal window; anything that keeps the
            # check from finishing leaves it at "skipped".
            self._laser_off_outcome = safety_dialog.PROBE_SKIPPED
            if was_measuring:
                # Laser off first, while the state is still MEASURING: results
                # from frames already in flight are captured from before the
                # prompt, and _on_scos_result drops everything once the state
                # is FINISHED. Nothing raised in here may cost the session the
                # data already collected, so the whole step is contained — a
                # broken check is a warning, never a lost recording.
                try:
                    laser_note = self._laser_off_check(laser_check_mask)
                except Exception:
                    logger.exception("Laser-off check failed to run; "
                                     "saving the session regardless")
                    laser_note = "laser-off check could not run"
                self._set_state(State.FINISHED)
                session_folder = self._session_folder   # kept for the closing message
                self._finish_session()
            self._stop_recorder()
            # Normally closed by _finish_session or _abandon_calibration; this
            # catches any other way out, so no writer outlives its run.
            self._close_frame_writer()
            if was_measuring:
                closing = (
                    f"Session finished → {session_folder}"
                    if session_folder is not None
                    else "Session finished (not saved — no output folder)"
                )
                # Appended, not posted separately: this message is the last one
                # written to the status bar, so anything the check wants the
                # operator to see has to ride along with it.
                if laser_note:
                    closing = f"{closing}  |  {laser_note}"
                self.status.showMessage(closing)
            self._set_state(State.PREVIEW)
            if was_measuring:
                self._show_probe_removal()
                self._copy_app_log(session_folder)
            elif bright_stopped:
                self._show_probe_removal(safety_dialog.PROBE_CANCELLED)

    def _show_probe_removal(self, outcome: str | None = None) -> None:
        """Tell the operator when the probe may come off, and how (U2).

        `outcome` defaults to how the last laser-off check ended. The one other
        caller passes safety_dialog.PROBE_CANCELLED: a run stopped during the
        bright calibration, laser on, nothing measured and nothing to check
        against (user's request, 2026-10-09).

        Shown only now, after _finish_session() and _stop_recorder() have put
        everything on disk: the window waits for a click, and a recording must
        never wait for one. Which window depends on the laser-off check — passed
        (green), could not run (amber: check the red light yourself), or failed
        and continued anyway (red: do not remove the probe yet). Even after a
        passed check it asks for a look at the laser's red indicator light: the
        camera going dark is not the safety rule, the light is (U1).

        Contained like the check itself: the data is already saved, and an
        exception escaping a Qt slot aborts the whole app.
        """
        try:
            safety_dialog.show_probe_removal(
                self, outcome if outcome is not None else self._laser_off_outcome)
        except Exception:
            logger.exception("Probe-removal window could not be shown")

    SESSION_LOG_FILENAME = "app.log"

    def _copy_app_log(self, folder: Path | None) -> None:
        """Copy the app's log, as it stands now, into a session folder.

        app.log is rewritten at every launch, and started from the desktop icon
        the app has no console — without this copy the record of a session (the
        laser-safety confirmation, the calibration checks, the warnings) is gone
        at the next start. Called last, after the probe-removal window, so the
        copy holds everything up to the session's end; it starts at the app's
        launch, so it may hold earlier sessions of the same run too.

        The log is whatever file the root logger writes (main.py's app.log;
        tools/rehearsal.py's own log in a rehearsal). A failed copy is only
        logged — the session's data is already on disk.
        """
        if folder is None or not folder.is_dir():
            return
        # A real file only: pytest adds a FileHandler of its own on `nul`.
        source = next((h for h in logging.getLogger().handlers
                       if isinstance(h, logging.FileHandler)
                       and Path(h.baseFilename).is_file()), None)
        if source is None:
            return
        target = folder / self.SESSION_LOG_FILENAME
        logger.info("Copying the app log into the session folder: %s", target)
        source.flush()
        try:
            shutil.copyfile(source.baseFilename, target)
        except OSError:
            logger.exception("Could not copy the app log to %s", target)

    def _finish_session(self) -> None:
        """Single finalization point for a completed measurement.

        Reached from exactly one place — the Stop branch of _toggle_scos — which
        both the Stop SCOS button and the duration auto-stop funnel through, so
        a manual stop and an automatic one finalize identically.

        The recorder is deliberately still OPEN here: the caller runs
        _stop_recorder() only after this returns. Work that must write into the
        results file belongs in this method, not after it — task 9's design
        buffers raw BFi during the session and writes the final rBFi once at
        close, and task 10 supplies the normalization constant that write uses.
        Tasks 11 (laser-off popup + intensity check) and 12 (save the figure)
        hook in here too. See merged_worklist.md #8-#12.
        """
        logger.info("Session finished — state FINISHED")
        if self._session_folder is not None:
            logger.info("Session output folder: %s", self._session_folder)
        self._finalize_normalization()
        self._write_rbfi()
        self._write_frame_accounting()
        self._finish_frame_saving()
        self._write_start_time()
        self._save_plot_figure()
        # Released so the next run creates its own folder rather than writing
        # into this one. The parent (_output_root) is kept, so the operator is
        # asked for a location only once per window. The status message is left
        # to the caller: _stop_recorder() runs after this and would overwrite
        # anything set here.
        self._session_folder = None

    def _start_recorder(self) -> None:
        """Open the results recorder in this session's folder.

        Deliberately shows no dialog. It used to prompt for a second folder
        here — mid-measurement, after calibration had already finished — which
        stalled the GUI at the worst possible moment and let a session's files
        be scattered across two directories. The folder is now chosen once, up
        front, in _start_dark_cal (merged_worklist.md #8).
        """
        if self._session_folder is None:
            # No folder was chosen at Start SCOS — measure without auto-save,
            # matching the previous behaviour when the operator cancelled the
            # dialog. Data still plots live; it is just not written to disk.
            logger.warning("No session folder — SCOS runs without auto-save")
            return
        # Name from the protocol's step 6 (todo U9); contents from
        # `docs/session_tab` and the supervisor's answers of 2026-09-23.
        path = self._session_folder / RESULTS_FILENAME
        # Engineering provenance — kept out of Params on purpose, see recorder.
        meta = {
            "camera_sn":      str(self.processor.camera_sn or ""),
            "camera_model":   str(self.camera.get_info().get("model", "")),
            "gain_du_per_e":  float(self.processor.gain_du_per_e or 0.0),
            "gain_source":    str(self.processor.gain_source or ""),
            **self._black_level_record(),
            # The dark calibration's light check, as Calibration.h5 keeps it —
            # here too, so a leak the operator continued with is in the file
            # Vika opens (2026-10-28).
            **{f"dark_{k}": v for k, v in self._dark_light_record.items()},
            # The bright calibration's light check (rig 2026-12-02).
            **{f"bright_{k}": v for k, v in self._bright_light_record.items()},
        }
        # Params: exactly the fields the supervisor listed (2026-09-23), named
        # as she named them. satCapacity is deliberately absent. The three
        # normalization fields are filled in by write_rbfi() at close, because
        # the constant is not known until the recording's length is final.
        params = {
            "frameRate":    float(self.spn_fps.value()),
            "exposureTime": float(self.spn_exposure.value()),       # ms
            "gain":         float(self.spn_gain.value()),           # dB
            "windowSize":   int(self.spn_window.value()),
            "ROI":          [float(self._roi_circ.get("cx", -1)),
                             float(self._roi_circ.get("cy", -1)),
                             float(self._roi_circ.get("r",  -1))],
            "bitDepth":     int(self.cmb_format.currentText().replace("Mono", "")),
        }
        self._recorder = HDF5Recorder(path, meta, params, crop=self._session_crop())
        self.status.showMessage(f"Recording → {path}")

    def _finalize_normalization(self) -> None:
        """Re-pick the baseline statistic now that the recording's length is known.

        Worklist task 10. The reference script decides between the mean and the
        5th percentile of the baseline window on `timeVec(end) > 120`, which it
        can do because it normalizes once, offline, after everything is
        recorded. Here the curve has to be drawn live, so a provisional
        constant is computed the moment the window closes and corrected here.

        Only the divisor changes: the window is the same first `norm_seconds`
        of the recording either way, and `_bfi_norm_buffer` still holds it.
        Nothing is recomputed from the frames.

        The plot is rescaled rather than redrawn. What was plotted is
        `bfi / provisional`; multiplying by `provisional / final` turns it into
        `bfi / final` with one pass over a list that is already in memory,
        which matters for a multi-hour recording.

        A run stopped before the window closed has no constant yet; it is
        normalized here on whatever it collected (_normalize_early_stop).
        """
        if not self._bfi_norm and self._bfi_norm_buffer:
            self._normalize_early_stop()

        # Whatever else happens below, the session ends with the curve fully
        # drawn: up to a second of points can still be sitting in the plot's
        # buffer, and the operator looks at this curve once the run ends.
        self.plot_widget.render_now()

        if not self._bfi_norm or not self._bfi_norm_buffer:
            return                      # never normalized; _write_rbfi says so

        method = choose_norm_method(
            duration_s       = self._last_result_t,
            force_percentile = self._norm_type == "pulsation",
        )
        if method == self._bfi_norm_method:
            logger.info(
                "Recording is %.1f s — normalization stays %s, constant %.6g",
                self._last_result_t, method, self._bfi_norm,
            )
            return

        previous        = self._bfi_norm
        previous_method = self._bfi_norm_method
        try:
            final = normalization_constant(
                [b for _, b in self._bfi_norm_buffer], method)
        except ValueError:
            # Cannot happen if `previous` was computed from the same values,
            # but a bad constant here would divide the whole results file.
            logger.exception("Could not re-compute the normalization constant; "
                             "keeping %s = %.6g", self._bfi_norm_method, previous)
            return
        if not final or not np.isfinite(final):
            logger.error("Re-computed constant is %r — keeping %s = %.6g",
                         final, self._bfi_norm_method, previous)
            return

        self._bfi_norm        = final
        self._bfi_norm_method = method
        self.plot_widget.rescale(previous / final)
        logger.info(
            "Recording is %.1f s — normalization switched to %s: "
            "constant %.6g (was %.6g by %s), plot rescaled by %.6g",
            self._last_result_t, method, final, previous, previous_method,
            previous / final,
        )

    def _normalize_early_stop(self) -> None:
        """Normalize a run that was stopped before its baseline window closed.

        Open question 11, answered by the supervisor on 2026-10-07: "normalize
        on whatever data exists". Before that, such a run wrote raw `bfi` and no
        `rBFi` at all, which is what a short test run at the rig would produce.

        The whole recording is the baseline window, so the constant comes from
        every BFi value in `_bfi_norm_buffer`, and the method is picked on the
        final length directly — there is no provisional constant to correct.
        `normalizationWindowSec` records the span actually used, not the
        spinbox value: the file must not describe a baseline that never
        happened.

        Those points were collected but never plotted (MEASURING_INIT plots
        nothing until the window closes), so they are drawn here; otherwise the
        saved figure would be empty.
        """
        method = choose_norm_method(
            duration_s       = self._last_result_t,
            force_percentile = self._norm_type == "pulsation",
        )
        try:
            constant = normalization_constant(
                [b for _, b in self._bfi_norm_buffer], method)
        except ValueError:
            logger.exception("Stopped before the baseline window closed and "
                             "the BFi collected so far cannot be normalized")
            return
        if not constant or not np.isfinite(constant):
            logger.error("Stopped before the baseline window closed; constant "
                         "is %r — no rBFi", constant)
            return

        self._bfi_norm          = constant
        self._bfi_norm_method   = method
        self._bfi_norm_window_s = self._last_result_t
        for t_buf, bfi_buf in self._bfi_norm_buffer:
            self.plot_widget.append(t_buf, bfi_buf / constant)
        self._calib_label.setText(
            f"Normalized on {self._last_result_t:.1f} s (stopped early)")
        logger.warning(
            "Stopped at %.1f s, before the %.0f s baseline window closed — "
            "normalized on the %d BFi values collected: constant %.6g by %s",
            self._last_result_t, self._norm_seconds,
            len(self._bfi_norm_buffer), constant, method,
        )

    # `session_tab` names this file `rBfi_fig.fig` — MATLAB's own figure format,
    # which Python cannot write. The supervisor accepted PNG as a first version
    # (open question 7, answered 2026-10-07); a figure that can be reopened and
    # zoomed in Python is todo F5. `timeVec`, `rBFi` and `Intensity` are in the
    # results file beside it, so the figure can always be redrawn from them.
    FIGURE_FILENAME = "rBfi_fig.png"

    def _save_plot_figure(self) -> None:
        """Write the session figure beside the results file (protocol 6g, U5).

        rBFi and <I> against time, stacked, plus a box with the parameters
        used — all read back from the results file (core/results_figure.py),
        so the figure shows exactly what was saved. Runs at FINISHED, after
        `_write_rbfi()` has written the final rBFi and while the recorder still
        holds the file open: it reads through that same handle.

        A figure is a convenience; the data is not. Every failure here is
        logged and swallowed, because nothing about a missing PNG justifies
        interrupting the close of a session whose HDF5 is already on disk.
        """
        if self._session_folder is None or self._recorder is None:
            return
        path = self._session_folder / self.FIGURE_FILENAME
        try:
            self._recorder.flush()
            n = save_results_figure(
                self._recorder.file, path,
                calibration_path = self._session_folder / CALIBRATION_FILENAME,
                title            = self._session_folder.name,
            )
        except Exception:
            logger.exception("Could not save the plot figure to %s", path)
            return
        if n == 0:
            logger.info("No rBFi to draw — figure not written")
            return
        logger.info("Plot figure saved — %d points → %s", n, path)

    def _camera_frames_lost(self) -> int:
        """Frames lost before reaching the app, as the frame source counts
        them (camera.py, from BlockID gaps); 0 for sources that cannot lose
        frames this way (playback)."""
        return int(getattr(self.camera, "frames_lost", 0))

    def _camera_frames_lost_in_run(self) -> int:
        """Frames lost at the camera since this measurement's t=0. The camera
        counts from Start Video; the pipeline notes that count when it keeps
        its first frame, so frames lost before it — calibrations, the
        camera-clock wait (todo D10) — are not charged to the measurement."""
        base = self._scos_worker.frames_lost_at_t0
        return 0 if base is None else self._camera_frames_lost() - base

    def _write_start_time(self) -> None:
        """`startTime` = the wall-clock time of timeVec's t=0, latched by the
        pipeline with the first kept frame. The results file was opened
        earlier — up to ≈ 5 s earlier when the measurement waited for the
        camera-clock check (todo D10). If no frame was kept (Stop during
        that wait), the time written at opening stays."""
        t0_wall = self._scos_worker.t0_wall
        if self._recorder is None or t0_wall is None:
            return
        try:
            self._recorder.set_start_time(t0_wall)
        except Exception:
            logger.exception("Could not write startTime from t=0 — the file "
                             "keeps the time it was opened")

    # Looks of the lost-frames counter: quiet while nothing is lost, a red
    # block as soon as one frame is — red text all the time told nothing.
    _FRAME_LOSS_NONE_SS = "font-weight: bold; color: #aaaaaa;"
    _FRAME_LOSS_SOME_SS = ("font-weight: bold; color: white; "
                           "background-color: #cc0000; padding: 1px 4px;")

    def _show_frame_loss(self, dropped: int, lost: int) -> None:
        """Show how many frames this run has lost, and make it impossible to
        overlook when it is not zero. "Dropped" = the app's queue overflowed;
        "lost at camera" = the frame never reached the app. The red stays
        until the next Start SCOS resets the count."""
        self.lbl_dropped.setText(
            f"Dropped: {dropped}" + (f" + {lost} lost at camera" if lost else ""))
        style = (self._FRAME_LOSS_SOME_SS if (dropped or lost)
                 else self._FRAME_LOSS_NONE_SS)
        if self.lbl_dropped.styleSheet() != style:
            self.lbl_dropped.setStyleSheet(style)

    def _write_frame_accounting(self) -> None:
        """Record in the results file which clock timeVec came from and how
        many frames never made it into it. Runs inside _finish_session().

        time_source "camera": each time is the camera's own exposure
        timestamp. "pc": the PC clock when the frame was retrieved — the same
        within milliseconds unless frames waited in Pylon's buffers (todo D5).
        """
        source  = str(getattr(self.camera, "time_source", "pc"))
        lost    = self._camera_frames_lost_in_run()
        dropped = int(self._scos_worker.dropped_count)
        logger.info("Frame accounting — time source %s; %d frame(s) lost at the "
                    "camera, %d dropped from the processing queue",
                    source, lost, dropped)
        # The label is otherwise refreshed once a second, from results: make
        # it show the run's final count, which stays up until the next run.
        self._show_frame_loss(dropped, lost)
        if self._recorder is None:
            return
        try:
            self._recorder.set_metadata(
                time_source          = source,
                frames_lost_camera   = lost,
                frames_dropped_queue = dropped,
            )
        except Exception:
            logger.exception("Could not write frame accounting to the results file")

    def _finish_frame_saving(self) -> None:
        """Close this run's frame writer — writing what is still queued — and
        record in the results file how many frames were saved and how many
        were not. Runs inside _finish_session(); a no-op without Save Frames."""
        writer = self._frame_writer
        if writer is None:
            return
        self._close_frame_writer()
        totals = writer.totals()
        saved = totals["saved"]
        not_saved = {p: totals["skipped"][p] + totals["failed"][p] for p in saved}
        logger.info("Frames saved → %s — dark %d, bright %d, measurement %d; "
                    "not saved: %d", writer.frames_dir, saved["dark"],
                    saved["bright"], saved["measurement"], sum(not_saved.values()))
        if self._recorder is None:
            return
        try:
            self._recorder.set_metadata(
                frames_folder                 = f"{FRAMES_DIRNAME}/{writer.folder_name}",
                frames_saved_dark             = saved["dark"],
                frames_saved_bright           = saved["bright"],
                frames_saved_measurement      = saved["measurement"],
                frames_not_saved_dark         = not_saved["dark"],
                frames_not_saved_bright       = not_saved["bright"],
                frames_not_saved_measurement  = not_saved["measurement"],
            )
        except Exception:
            logger.exception("Could not write the saved-frame counts")

    def _write_rbfi(self) -> None:
        """Finalize the results file: rBFi plus the normalization fields.

        Runs inside _finish_session(), while the recorder is still open. A run
        stopped before the baseline window closed has already been normalized
        on what it collected (_finalize_normalization). Only a session with no
        valid BFi at all has no constant: there is nothing to normalize by and
        the file keeps raw `bfi` only — the same state a crash leaves behind,
        which the supervisor accepted.
        """
        if self._recorder is None:
            return
        if not self._bfi_norm:
            logger.warning(
                "No normalization constant (no valid BFi in this session) "
                "— results file keeps raw BFi with no rBFi"
            )
            return
        try:
            self._recorder.write_rbfi(
                norm_constant  = self._bfi_norm,
                method         = self._bfi_norm_method,
                window_seconds = self._bfi_norm_window_s,
            )
            logger.info("rBFi written — constant=%.6g method=%s window=%.1f s",
                        self._bfi_norm, self._bfi_norm_method,
                        self._bfi_norm_window_s)
        except Exception:
            # Never let the finalization step lose the data already on disk.
            logger.exception("Could not write rBFi; raw BFi is still in the file")
            return
        # The GUI's "Norm. type" that produced the method above (user's
        # decision, 2026-10-10): `normalizationMethod` alone does not say
        # whether percentile5 was forced by "Pulsation lower level" or picked
        # for a short recording under "Number of seconds". The box is locked
        # during a measurement, so this is the type the whole run used.
        # metadata, not Params: Params is exactly the supervisor's ten fields.
        try:
            self._recorder.set_metadata(
                normalization_type=NORM_TYPE_LABELS[self._norm_type])
        except Exception:
            logger.exception("Could not write the normalization type")

    def _stop_recorder(self) -> None:
        if self._recorder is None:
            return
        self._recorder.close()
        n = self._recorder.n_points
        path = self._recorder.path
        self._recorder = None
        self.status.showMessage(f"Saved {n} points → {path}")

    # ------------------------------------------------------------------
    # Dark calibration
    # ------------------------------------------------------------------

    # Windows rejects these outright; the control characters and the trailing
    # dot or space are the ones that produce a folder you cannot delete.
    _ILLEGAL_IN_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
    _NAME_MAX_CHARS  = 64

    def _session_folder_name(self) -> str:
        """Folder name for this run: the operator's name plus a timestamp.

        The timestamp is not optional. `SCOS_protocol.md:13` says to create a
        folder per recording, and a name alone would let a second run with the
        same subject either fail or overwrite the first. With it, repeating a
        name is harmless.

        Whatever is typed is sanitised rather than rejected: an operator
        halfway through setting up a subject should not be stopped by a colon.
        """
        ts   = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        name = self.txt_recording_name.text().strip()
        name = self._ILLEGAL_IN_NAME.sub("_", name)
        name = re.sub(r"\s+", "_", name).strip("._ ")[:self._NAME_MAX_CHARS]
        return f"{name}_{ts}" if name else f"scos_{ts}"

    def _start_dark_cal(self):
        """
        Step 1 of the automatic calibration sequence (triggered by Start SCOS):
          1. Ask where to save, and create this run's folder.
          2. Prompt to turn off the laser.
          3. Switch camera to internal trigger (no Arduino upload side-effect).
          4. Collect N1 frames via frame_ready → _on_scos_frame.
          5. _finish_dark_cal() fires automatically when N1 frames are in.

        Steps 1 and 2 are in that order because the protocol puts them in it:
        `SCOS_protocol.md:11-17` reads G[DU/e] from the table, then "Ask for
        recording name and location. Create appropriate folder.", and only
        then the "Please turn off the Laser" pop-up. `docs/session_tab` says
        the same in other words — saving is arranged "at the very beginning of
        the session". It also matters in the room: everything done at the
        keyboard should happen before the lights go out, not while the
        operator is standing in the dark hunting for a folder.
        """
        # Step 1: choose (or reuse) the parent folder, then create this run's
        # session folder inside it. Everything this session produces —
        # calibration, results, figure — goes in there and nowhere else, so a
        # second run can never mix its files into the first run's output.
        # Clear any folder left over from a previous run *before* creating the
        # new one: if this run is cancelled below, a stale path must not remain
        # and silently collect the next run's calibration files.
        self._session_folder = None
        if self._output_root is None:
            folder = QFileDialog.getExistingDirectory(
                self, "Choose folder to save this session's results",
                str(self._last_output_root) if self._last_output_root else "",
            )
            if not folder:
                self._reset_start_button()
                return
            self._output_root = Path(folder)
            self._last_output_root = self._output_root

        # Saving every frame needs room for the whole run: refuse now, while
        # the operator is still at the keyboard and nothing has started.
        if self.chk_save_frames.isChecked() and not self._frames_fit_on_disk():
            self._reset_start_button()
            return

        session_folder = self._output_root / self._session_folder_name()
        try:
            session_folder.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            # An unwritable or full drive must stop the run here, before any
            # frames are collected — not silently produce an unsaved session.
            logger.exception("Could not create session folder %s", session_folder)
            QMessageBox.critical(
                self, "Cannot Create Session Folder",
                f"Could not create\n{session_folder}\n\n{exc}\n\n"
                "Choose a different location and start again.",
            )
            self._output_root = None   # force a re-pick on the next attempt
            self._reset_start_button()
            return
        self._session_folder = session_folder
        logger.info("Session folder created: %s", session_folder)
        self.status.showMessage(f"Session folder: {session_folder}")

        # Step 2: ask user to turn off the laser. The light check's reference
        # is read first: this prompt keeps delivering frames, and they turn
        # dark as soon as the laser goes off.
        self._prepare_dark_light_check()
        reply = QMessageBox.question(
            self,
            "Calibration — Step 1 of 2: Dark Frames",
            "Please turn off the laser.\n\n"
            "Click OK when the laser is off and the measurement area is dark.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Ok:
            # The folder exists by now and nothing was ever written to it, so
            # it is removed; one that somehow has something in it is renamed,
            # never deleted.
            self._reset_start_button()
            self._discard_session_folder()
            return

        # Opened only now, so a Cancel above leaves an empty folder (removed).
        if self.chk_save_frames.isChecked() and not self._open_frame_writer():
            self._reset_start_button()
            self._discard_session_folder()
            return

        # Step 3: disable external trigger without triggering Arduino upload
        self._dark_cal_trigger_was_on = self.chk_trigger.isChecked()
        self.camera.set_trigger(False, self.spn_trigger_delay.value())

        # In playback there is no laser to switch off, so the mock camera
        # switches folders instead (todo D6). Nothing to do for a real camera.
        self._set_playback_source("dark")
        self._flush_stale_frames("the laser was switched off")
        # The flush goes by count; this goes by capture time, so a lit frame
        # captured before OK can never be taken for the laser still being on.
        self._dark_light_after = time.monotonic() + self._DARK_LIGHT_SETTLE_S

        # Step 4: the camera at its maximum frame rate. Dark frames depend on
        # exposure, gain, pixel format and image area, not on the spacing
        # between them (Vika, 2026-10-08, todo U11), and the operator waits in
        # the dark. Every way out of DARK_CAL puts the set rate back:
        # _finish_dark_cal, _abandon_calibration, closeEvent.
        self._dark_skipped = 0
        self._dark_backlog_floor = None
        self._dark_t_first = self._dark_t_last = None
        self._dark_emitted_start = int(getattr(self.camera, "frames_emitted", 0))
        self._dark_wall_start = time.monotonic()
        self._dark_camera_rate = self._set_dark_max_rate(True)

        # Step 5: start collecting
        n1 = self.spn_n1.value()
        self._dark_cal_collector = DarkCalCollector(n1, self.spn_window.value())
        self._calib_label.setText(f"Dark cal: 0 / {n1}")
        self._set_state(State.DARK_CAL)

    # ------------------------------------------------------------------
    # Raw-frame saving (docs/Plan_Frame_Saving.md)
    # ------------------------------------------------------------------

    def _frame_size(self) -> tuple[int, int] | None:
        """(width, height) of the frames this run will get: the camera's
        image area if it reports one (after Cut Image, the crop), else the
        current frame's, else what the source says."""
        if self._camera_crop is not None:
            return self._camera_crop.width, self._camera_crop.height
        if self._mask is not None:
            h, w = self._mask.shape
            return w, h
        try:
            info = self.camera.get_info()
            w, h = int(info.get("width", 0)), int(info.get("height", 0))
        except Exception:
            return None
        return (w, h) if w and h else None

    def _frames_fit_on_disk(self) -> bool:
        """The free-space check before a run that saves frames. Shows why
        and returns False when the frames would not fit."""
        size = self._frame_size()
        if size is None:
            logger.warning("Frame size unknown — free-space check skipped")
            return True
        bpp = 1 if self.cmb_format.currentText() == "Mono8" else 2
        fps = float(self.spn_fps.value())
        est = disk_space.estimate(*size, bpp, fps, self._measurement_duration_s,
                                  self.spn_n1.value(), self.spn_n2.value())
        try:
            measured = disk_space.existing_folder(self._output_root)
            if measured != Path(self._output_root):
                # Deleted while the app ran (rig, 2026-12-02); the session
                # folder will re-create it, on the same drive.
                logger.warning("Output folder %s does not exist — free space "
                               "measured at %s", self._output_root, measured)
            free = disk_space.free_bytes(measured)
        except OSError:
            # Not even the drive can be read: the session folder cannot be
            # created either, and the "Cannot Create Session Folder" window says so.
            logger.exception("Could not read the free space of %s", self._output_root)
            return True
        gb = disk_space.GB
        logger.info("Save Frames: %d frames of %dx%d need %.1f GB (%.1f GB with the "
                    "margin); %.1f GB free", est.n_frames, *size,
                    est.bytes_needed / gb, est.bytes_required_free / gb, free / gb)
        if free >= est.bytes_required_free:
            return True
        unlimited = not np.isfinite(self._measurement_duration_s)
        length = ("an unlimited measurement (counted as 4 h)" if unlimited
                  else f"a {est.duration_s / 60:g}-min measurement")
        fit = disk_space.minutes_that_fit(free, *size, bpp, fps)
        QMessageBox.critical(
            self, "Not Enough Disk Space",
            f"Saving every frame needs about {est.bytes_needed / gb:.0f} GB "
            f"(dark, bright and {length}), plus a safety margin.\n"
            f"Only {free / gb:.0f} GB is free on {self._output_root.anchor or self._output_root}.\n\n"
            f"With these settings about {fit:.0f} min of measurement fit.\n"
            "Set a shorter Measuring duration, click Cut Image, or untick Save Frames.")
        return False

    def _open_frame_writer(self) -> bool:
        """Create this run's Frames folder and its writer. False (with a
        dialog) if the folder cannot be created."""
        fmt = self.cmb_format.currentText()
        if fmt == "Mono10":
            logger.warning("Save Frames with Mono10: the MATLAB script reads every "
                           "16-bit TIFF as Mono12 and would look up the wrong G")
        name = frames_folder_name(float(self.spn_exposure.value()),
                                  float(self.spn_gain.value()),
                                  float(self.spn_fps.value()),
                                  getattr(self.camera, "black_level", None))
        frames_dir = self._session_folder / FRAMES_DIRNAME
        try:
            model = str(self.camera.get_info().get("model", "") or "")
        except Exception:
            model = ""
        try:
            self._frame_writer = FrameWriter(frames_dir, name, camera_model=model,
                                             camera_sn=self._camera_serial())
        except OSError as exc:
            logger.exception("Could not create %s", frames_dir)
            QMessageBox.critical(self, "Cannot Save Frames",
                                 f"Could not create\n{frames_dir}\n\n{exc}")
            return False
        self._frames_not_saved_reported = 0
        self._last_disk_check = time.monotonic()
        self._frame_save_timer.start()
        logger.info("Saving frames → %s", self._frame_writer.phase_dir("measurement"))
        return True

    def _save_frame(self, phase: str, frame: np.ndarray, t_capture: float) -> None:
        """Hand a calibration frame to the writer (GUI thread). Never waits."""
        if self._frame_writer is not None:
            self._frame_writer.put(phase, frame, t_capture)

    def _close_frame_writer(self) -> None:
        """Write what is queued and close the writer. Safe to call when none."""
        writer, self._frame_writer = self._frame_writer, None
        self._frame_save_timer.stop()
        if writer is None:
            return
        if not writer.close():
            logger.error("Frame writer did not finish — some frames may be missing")
        self._check_frames_not_saved(writer)

    def _check_frames_not_saved(self, writer: FrameWriter) -> None:
        totals = writer.totals()
        n = sum(totals["skipped"].values()) + sum(totals["failed"].values())
        if n > self._frames_not_saved_reported:
            logger.warning("%d frame(s) not saved so far — the disk could not keep "
                           "up, or a write failed (see above)", n)
            self.status.showMessage(f"WARNING: {n} frame(s) could not be saved")
            self._frames_not_saved_reported = n

    def _check_frame_saving(self) -> None:
        """Every second while frames are saved: report unsaved frames; every
        CHECK_INTERVAL_S of a measurement, stop it cleanly when the disk is
        nearly full — as if Stop SCOS were pressed, so rBFi and the figure are
        still written."""
        writer = self._frame_writer
        if writer is None:
            return
        self._check_frames_not_saved(writer)
        if self._state not in (State.MEASURING_INIT, State.MEASURING):
            return
        now = time.monotonic()
        if now - self._last_disk_check < disk_space.CHECK_INTERVAL_S:
            return
        self._last_disk_check = now
        try:
            free = disk_space.free_bytes(writer.frames_dir)
        except OSError:
            logger.exception("Could not read the free disk space")
            return
        if free >= disk_space.STOP_BELOW_BYTES:
            return
        logger.error("Less than %.0f GB free (%.2f GB) — stopping the measurement",
                     disk_space.STOP_BELOW_BYTES / disk_space.GB, free / disk_space.GB)
        self.btn_start_scos.setChecked(False)   # triggers _toggle_scos(False)
        self.status.showMessage(
            "Measurement stopped: the disk is almost full — the session is saved")

    def _set_playback_source(self, source: str) -> None:
        """Ask a mock-folder camera to play its dark folder, or the recording.

        A no-op for every other camera: a real Basler has one stream and a
        real laser, and `--mock-tiff` has no dark frames to offer.
        """
        setter = getattr(self.camera, "set_playback_source", None)
        if setter is None:
            return
        if setter(source):
            logger.info("Playback source \u2192 %s", source)

    def _set_dark_max_rate(self, enabled: bool) -> float | None:
        """Camera at its maximum frame rate for the dark calibration, or back
        to the set rate (todo U11). Returns the rate the camera reports, if any.

        All three frame sources have set_max_frame_rate(); a test stub without
        it is left alone. Never raises — this runs inside Qt slots, where an
        exception would end the app. A failed restore sets
        `_frame_rate_restore_failed`, and _finish_dark_cal then stops the run:
        the measurement would otherwise run at the camera's maximum while
        Params.frameRate records the set rate.
        """
        setter = getattr(self.camera, "set_max_frame_rate", None)
        if setter is None:
            return None
        try:
            rate = setter(enabled)
            if not enabled:
                self._frame_rate_restore_failed = False
            return rate
        except Exception:
            if enabled:
                logger.exception("Could not switch the camera to its maximum "
                                 "frame rate — dark calibration at the set rate")
            else:
                logger.exception("Could not put the camera's frame rate back")
                self._frame_rate_restore_failed = True
                self.status.showMessage(
                    "WARNING: could not put the camera's frame rate back after "
                    "the dark calibration — check the FPS")
            return None

    def _finish_dark_cal(self):
        """
        Called (on GUI thread) when N1 frames have been collected.
        Computes dark_mean + dark_var, stores them in the processor,
        saves a .mat file, and restores the camera trigger.
        """
        # The set frame rate back first: before anything below can fail, and
        # before the trigger is switched back on — with the trigger On the
        # camera's restart writes no frame-rate setting at all (todo U11,
        # plan pitfall P1).
        self._set_dark_max_rate(False)
        if self._frame_rate_restore_failed:
            # Measuring now would record the set rate in Params while the
            # camera runs at its maximum. Undo first, dialog second.
            self._abandon_calibration("Dark cal stopped — frame rate not restored")
            QMessageBox.critical(
                self, "Frame Rate Not Restored",
                "The camera's frame rate could not be set back after the dark "
                "calibration, so the run was stopped.\n\n"
                "Stop Video, start it again, check the FPS, then Start SCOS "
                "again. app.log has the details.")
            return
        try:
            dark_mean, dark_var = self._dark_cal_collector.result()
        except RuntimeError as exc:
            # Undo first, dialog second — see _abandon_calibration.
            self._abandon_calibration("Dark cal failed")
            QMessageBox.critical(self, "Dark Calibration Error", str(exc))
            return
        # Before anything is stored or written: a laser switched on part-way
        # through, or a leak — which may ask the operator.
        light_attrs = self._check_dark_mean_light(dark_mean, dark_var)
        if light_attrs is None:
            return   # light on the camera — the run was stopped
        self._dark_light_record = light_attrs

        n_collected = self._dark_cal_collector.n_collected
        logger.info("Dark calibration complete — %d frames collected", n_collected)
        dark_attrs = {"n_frames":    n_collected,
                      "window_size": self._dark_cal_collector.window_size}
        dark_attrs.update(self._dark_rate_record())
        dark_attrs.update(self._black_level_record())
        dark_attrs.update(light_attrs)
        # Store in processor and rebuild float32 crops used in process()
        self.processor.dark_mean = dark_mean
        self.processor.dark_var  = dark_var
        if self._mask is not None:
            self.processor.set_roi(self._mask)

        # One calibration file per session, holding both kinds (supervisor,
        # 2026-09-23). Key names are the ones used throughout processor.py and
        # the MATLAB reference, so the arrays are recognisable on her side.
        if self._session_folder is not None:
            cal_path = self._session_folder / CALIBRATION_FILENAME
            write_calibration(
                cal_path, "dark",
                {
                    "mean_dark": dark_mean,   # per-pixel temporal mean [DU]
                    "var_dark":  dark_var,    # per-pixel variance, spatially filtered [DU²]
                    # The ROI mask has no other home now that the results file
                    # carries no calibration group; it belongs with the arrays
                    # it was applied to.
                    "mask":      self._mask,
                },
                dark_attrs,
                crop=self._session_crop(),
            )
            self._calib_label.setText(
                f"Dark cal OK — {n_collected} frames, saved {cal_path.name}"
            )
        else:
            self._calib_label.setText(f"Dark cal OK — {n_collected} frames (not saved)")

        # Back to the recording before _start_bright_cal() opens its modal
        # prompt: frames keep arriving while a dialog is up, and the first
        # bright ones would otherwise still be dark.
        self._set_playback_source("main")

        # Restore trigger to whatever the user had before
        if self._dark_cal_trigger_was_on:
            self.camera.set_trigger(True, self.spn_trigger_delay.value())

        # Change state to PREVIEW *before* nulling the collector and before
        # _start_bright_cal() shows its dialog — otherwise frames arriving
        # during the dialog hit the DARK_CAL branch with a None collector.
        self._set_state(State.PREVIEW)
        self._dark_cal_collector = None
        # Automatically move to bright calibration
        self._start_bright_cal()

    # ------------------------------------------------------------------
    # Is the camera dark for the dark calibration? (core/dark_light.py)
    # ------------------------------------------------------------------
    # Rig, 2026-10-22: OK clicked at the laser prompt with the laser on, and
    # nothing noticed. With the trigger off the camera runs at its maximum
    # rate while the Arduino keeps flashing the laser, so only some dark
    # frames are lit — each of the first frames is judged on its own (the
    # brightest counts), not their average; one at the laser's level stops
    # the run at once. The finished dark_mean is checked as well, for a laser
    # switched on part-way through and for a leak: the laser or a flickering
    # leak stops the run (the user's choice, 2026-10-26), a steady leak asks
    # the operator (Vika, 2026-10-28) — core/dark_light.py says how they are
    # told apart.
    _DARK_LIGHT_REF_S        = 2.0   # live picture averaged before the prompt
    _DARK_LIGHT_SETTLE_S     = 0.2   # frames captured before OK + this are ignored
    _DARK_LIGHT_WATCH_S      = 1.0   # first dark frames checked one by one…
    _DARK_LIGHT_WATCH_FRAMES = 10    # …at least this many

    def _note_preview_light(self, t_capture: float, mean_i: float) -> None:
        """Keep the live picture's ⟨I⟩ (DU, black level included) over the
        last _DARK_LIGHT_REF_S — the reference for the dark calibration."""
        light = self._preview_light
        light.append((t_capture, mean_i))
        cutoff = t_capture - self._DARK_LIGHT_REF_S
        while light and light[0][0] < cutoff:
            light.pop(0)

    def _prepare_dark_light_check(self) -> None:
        """Set the light check up for this dark calibration — before the
        laser prompt, while the live picture still shows the laser light."""
        self._dark_light_watching = False
        self._dark_light_after = float("inf")
        self._dark_light_t0 = None
        self._dark_light_n = 0
        self._dark_light_max = None
        self._dark_light_ref = None
        self._dark_light_ceiling = None
        self._dark_frame_light = dark_light.FrameLight()
        self._dark_light_deciding = False
        self._dark_light_record = {}
        light = self._preview_light
        # A reference older than its own window is not "just before the
        # prompt" (capture times are on the monotonic scale).
        self._live_light_du = None
        if light and time.monotonic() - light[-1][0] <= self._DARK_LIGHT_REF_S:
            self._live_light_du = float(np.mean([v for _, v in light]))
        black = getattr(self.camera, "black_level", None)
        self._dark_light_black = None if black is None else float(black)
        if self._dark_light_black is None:
            # Without the camera's offset there is no zero to measure light
            # from (playback of a folder without BL…DU in its name; --mock-tiff).
            logger.info("Dark calibration light check skipped — the camera "
                        "reports no black level")
            return
        if self._live_light_du is not None:
            self._dark_light_ref = self._live_light_du - self._dark_light_black
        self._dark_light_limit, self._dark_light_basis = \
            dark_light.light_limit(self._dark_light_ref)
        self._dark_light_ceiling = dark_light.laser_ceiling(self._dark_light_ref)
        self._dark_light_watching = True
        ref = ("none" if self._dark_light_ref is None
               else f"{self._dark_light_ref:.1f} DU")
        ceiling = ("none" if self._dark_light_ceiling is None
                   else f"{self._dark_light_ceiling:.1f} DU")
        logger.info("Dark calibration light check: live picture %s above the "
                    "black level %.1f DU → limit %.1f DU (%s), laser at %s",
                    ref, self._dark_light_black, self._dark_light_limit,
                    self._dark_light_basis, ceiling)

    def _dark_frame_mask(self, shape: tuple) -> np.ndarray | None:
        """The ROI mask for a dark frame of this shape; None = the whole frame."""
        mask = self._mask
        return mask if mask is not None and mask.shape == shape else None

    def _watch_dark_light(self, light: float, t_capture: float) -> bool:
        """Judge one of the first dark frames. False = it was lit at the
        laser's level (or, with no live picture to compare to, above the
        limit), and the run has been stopped. A frame between the limit and
        the laser is left to the finished calibration: a steady leak gets
        the operator's decision there, not a stop here."""
        if self._dark_light_t0 is None:
            self._dark_light_t0 = t_capture
        self._dark_light_n += 1
        if self._dark_light_max is None or light > self._dark_light_max:
            self._dark_light_max = light
        stop_at = (self._dark_light_limit if self._dark_light_ceiling is None
                   else self._dark_light_ceiling)
        if light >= stop_at:
            self._stop_dark_cal_for_light(light, "a dark frame")
            return False
        if (self._dark_light_n >= self._DARK_LIGHT_WATCH_FRAMES
                and t_capture - self._dark_light_t0 >= self._DARK_LIGHT_WATCH_S):
            self._dark_light_watching = False
            word = ("dark" if self._dark_light_max < self._dark_light_limit
                    else "under the laser's level")
            logger.info("Dark calibration light check: first %d frames %s — "
                        "at most %.2f DU above the black level (limit %.1f DU)",
                        self._dark_light_n, word, self._dark_light_max,
                        self._dark_light_limit)
        return True

    def _check_dark_mean_light(self, dark_mean: np.ndarray,
                               dark_var: np.ndarray) -> dict | None:
        """Judge the finished dark calibration. Returns what Calibration.h5
        keeps of the check, or None when the run was stopped — the laser, a
        flickering leak, or a steady leak the operator chose to stop for."""
        if self._dark_light_black is None:
            return {"light_check": "skipped - no black level"}
        mask = self._dark_frame_mask(dark_mean.shape)
        if mask is None:
            mask = np.ones(dark_mean.shape, dtype=bool)
        light = dark_light.roi_light(dark_mean, mask, self._dark_light_black)
        frames = self._dark_frame_light
        sf2 = k2 = None
        if self._dark_light_ref is not None and frames.n >= 2:
            pixel_var = float(np.mean(dark_var, where=mask, dtype=np.float64))
            # The measurement's ⟨I⟩ once the dark mean — leak included — is
            # taken off; the laser ceiling keeps it above half the reference.
            signal = self._dark_light_ref - light
            if signal > 0:
                sf2, k2 = dark_light.flicker_effect(
                    frames.var, pixel_var, int(mask.sum()), signal)
        verdict = dark_light.judge(light, self._dark_light_limit,
                                   self._dark_light_ceiling, k2)
        attrs = {"light_check": "passed",
                 "light_check_limit_du": self._dark_light_limit,
                 "light_check_basis": self._dark_light_basis,
                 "light_check_mean_du": light}
        if self._dark_light_ref is not None:
            attrs["light_check_reference_du"] = self._dark_light_ref
        if self._dark_light_ceiling is not None:
            attrs["light_check_laser_du"] = self._dark_light_ceiling
        if self._dark_light_max is not None:
            attrs["light_check_first_frames_max_du"] = self._dark_light_max
        if frames.n >= 2:
            attrs["light_check_frame_std_du"] = float(np.sqrt(frames.var))
        if k2 is not None:
            attrs["light_check_flicker_var_du2"] = sf2
            attrs["light_check_flicker_k2"] = k2
            attrs["light_check_flicker_limit_k2"] = dark_light.FLICKER_LIMIT_K2
        flicker = ("" if k2 is None else
                   f", flicker would move κ² by {k2:.1e} (limit "
                   f"{dark_light.FLICKER_LIMIT_K2:.0e})")

        if verdict == dark_light.DARK:
            logger.info("Dark calibration light check passed — mean %.2f DU above "
                        "the black level (limit %.1f DU, %s)", light,
                        self._dark_light_limit, self._dark_light_basis)
            return attrs
        if verdict == dark_light.STEADY_LEAK:
            logger.warning("Dark calibration: steady light leak — mean %.2f DU "
                           "above the black level (limit %.1f DU, laser at %.1f "
                           "DU)%s; asking the operator", light,
                           self._dark_light_limit, self._dark_light_ceiling, flicker)
            # The window runs a nested event loop: frames keep arriving, still
            # in DARK_CAL with a finished collector. _on_scos_frame drops them
            # while this is set.
            self._dark_light_deciding = True
            try:
                go_on = safety_dialog.ask_continue_with_leak(
                    self, light, self._dark_light_limit)
            except Exception:
                logger.exception("The light-leak window could not be shown")
                go_on = False      # unanswered = the safe answer
            finally:
                self._dark_light_deciding = False
            if self._state is not State.DARK_CAL or self._dark_cal_collector is None:
                # Stopped while the window was open — a camera error presses
                # Stop Video, which abandons the calibration. Nothing to go on with.
                logger.warning("Dark calibration: the run was stopped while the "
                               "light-leak window was open")
                return None
            if go_on:
                logger.warning("Dark calibration: the operator chose Continue "
                               "with the light leak")
                attrs["light_check"] = "steady leak - operator continued"
                return attrs
            logger.warning("Dark calibration stopped by the operator — light leak")
            self._dark_light_watching = False
            self._abandon_calibration("Dark cal stopped — light leak")
            return None
        reason = {dark_light.LASER: "at the laser's level",
                  dark_light.FLICKER: "flickering light",
                  dark_light.NO_REFERENCE: "no live picture to tell a leak from "
                                           "the laser"}[verdict]
        self._stop_dark_cal_for_light(light, "the dark calibration's mean",
                                      reason + flicker)
        return None

    def _stop_dark_cal_for_light(self, measured: float, what: str,
                                 reason: str = "laser on or light reaching "
                                               "the camera") -> None:
        """Light on the camera during the dark calibration: stop the run.
        Undo first, window second — see _abandon_calibration."""
        logger.warning("Dark calibration STOPPED — %s is %.1f DU above the black "
                       "level, limit %.1f DU (%s): %s", what, measured,
                       self._dark_light_limit, self._dark_light_basis, reason)
        self._dark_light_watching = False
        self._abandon_calibration("Dark cal stopped — light on the camera")
        try:
            safety_dialog.show_dark_not_dark(self, measured, self._dark_light_limit)
        except Exception:
            # Called from a frame slot: an exception escaping it aborts the app.
            logger.exception("The 'camera is not dark' window could not be shown")

    def _black_level_record(self) -> dict:
        """`camera_black_level` for the session's files: the offset the camera
        adds to every pixel, as it reported it (CameraThread.black_level).
        Left out when the source reports none — playback; never guessed.
        Reads the cached value, never the camera, so it cannot fail and abort
        a calibration. The app never changes BlackLevel, so it is the same
        for both calibrations and the measurement."""
        level = getattr(self.camera, "black_level", None)
        return {} if level is None else {"camera_black_level": float(level)}

    def _dark_rate_record(self) -> dict:
        """Log how the dark calibration ran and return what Calibration.h5
        keeps of it (todo U11, decision D2): `duration_s`, first to last
        collected frame, and `camera_frame_rate_hz`, the rate the camera
        reported at its maximum — left out when it reports none (the pylon
        emulator; never guessed). duration_s with n_frames gives the rate the
        collector actually got."""
        record: dict = {}
        if self._dark_t_first is not None and self._dark_t_last is not None:
            record["duration_s"] = float(self._dark_t_last - self._dark_t_first)
        if self._dark_camera_rate is not None:
            record["camera_frame_rate_hz"] = float(self._dark_camera_rate)
        elapsed = time.monotonic() - self._dark_wall_start
        emitted = int(getattr(self.camera, "frames_emitted", 0)) - self._dark_emitted_start
        delivered = emitted / elapsed if elapsed > 0 else 0.0
        reported = (f", {self._dark_camera_rate:.1f} fps reported"
                    if self._dark_camera_rate is not None else "")
        logger.info("Dark calibration took %.1f s; the camera delivered %.1f fps%s; "
                    "%d frame(s) skipped while the PC caught up",
                    elapsed, delivered, reported, self._dark_skipped)
        return record

    def _start_bright_cal(self):
        """
        Step 2 of the automatic calibration sequence (called automatically by
        _finish_dark_cal):
          1. Prompt to turn on the laser, with the subject left in place.
             The bright frames are taken with the subject, as the MATLAB
             reference's were (smoothingCoefficients.mat was made from the
             recording itself) — user's instruction, 2026-10-08.
          2. Collect N2 frames via frame_ready → _on_scos_frame.
          3. _finish_bright_cal() fires automatically when N2 frames are in,
             then immediately starts SCOS measurement.

        External trigger is NOT changed — the laser is on and the camera should
        stay synchronised with whatever trigger mode the user has set.
        """
        reply = QMessageBox.question(
            self,
            "Calibration — Step 2 of 2: Bright Frames",
            "Please turn on the laser. Keep the subject in the measurement area.\n\n"
            "Click OK when the laser is on. The measurement starts "
            "automatically when this calibration ends.",
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
        )
        if reply != QMessageBox.StandardButton.Ok:
            self._abandon_calibration("Bright cal cancelled")
            # The operator may have switched the laser on before cancelling.
            self._show_probe_removal(safety_dialog.PROBE_CANCELLED)
            return

        self._flush_stale_frames("the laser was switched back on")
        self._prepare_bright_light_check()

        n2 = self.spn_n2.value()
        self._bright_cal_collector = BrightCalCollector(n2, self.spn_window.value())
        self._calib_label.setText(f"Bright cal: 0 / {n2}")
        self._set_state(State.BRIGHT_CAL)

    def _finish_bright_cal(self):
        """
        Called (on GUI thread) when N2 frames have been collected.
        Computes sp_im and bright_var, saves a .mat file, then immediately
        starts SCOS measurement — no user action required.
        """
        n_collected = self._bright_cal_collector.n_collected
        try:
            sp_im, bright_var = self._bright_cal_collector.result(
                dark_mean=self.processor.dark_mean
            )
        except RuntimeError as exc:
            # Undo first, dialog second — see _abandon_calibration.
            self._abandon_calibration("Bright cal failed")
            QMessageBox.critical(self, "Bright Calibration Error", str(exc))
            self._show_probe_removal(safety_dialog.PROBE_CANCELLED)
            return

        logger.info("Bright calibration complete — %d frames collected", n_collected)
        self._close_bright_light_check()
        self.processor.bright_var = bright_var
        if self._mask is not None:
            self.processor.set_roi(self._mask)

        if self._session_folder is not None:
            cal_path = self._session_folder / CALIBRATION_FILENAME
            write_calibration(
                cal_path, "bright",
                {
                    "spIm":  sp_im,       # mean bright image minus dark [DU]
                    "spVar": bright_var,  # local spatial variance of spIm [DU²]
                },
                {"n_frames":    n_collected,
                 "window_size": self._bright_cal_collector.window_size,
                 **self._black_level_record(),
                 **self._bright_light_record},
                crop=self._session_crop(),
            )
            self._calib_label.setText(
                f"Cal OK — dark+bright done, saved {cal_path.name}"
            )
        else:
            self._calib_label.setText(f"Cal OK — dark+bright done ({n_collected} bright frames)")

        self._bright_cal_collector = None

        # Calibration complete — initialise measurement state *before*
        # _start_recorder() shows its file dialog, so frames arriving during
        # the dialog go to the SCOS branch instead of the BRIGHT_CAL branch
        # with a None collector.
        logger.info("Starting SCOS measurement after calibration")
        self._start_time          = time.time()
        self._bfi_norm            = None
        self._bfi_norm_method     = NORM_METHOD_MEAN
        self._bfi_norm_buffer     = []
        self._bfi_norm_window_s   = 0.0
        self._last_result_t       = 0.0
        self._n_invalid_k2        = 0
        self._invalid_k2_reported = False
        # Must be cleared per run: otherwise a second Start SCOS in the same
        # window checks this run's laser-off frame against the *previous*
        # run's intensity.
        self._intensity_history   = []
        self._measuring_start_time = None  # set later when normalization ends

        # Shrink the ROI mask so no κ² pixel has its filter window straddle the
        # ROI boundary.  Keep self._mask intact for display and intensity stats.
        w = self.spn_window.value()
        if self._mask is not None:
            self._scos_mask = shrink_mask_for_window(self._mask, w)
            removed = int(self._mask.sum()) - int(self._scos_mask.sum())
            logger.info("ROI mask shrunk by %d px (window=%d) — %d px removed from edge",
                        w // 2 + 1, w, removed)
            self.processor.set_roi(self._scos_mask)
        else:
            self._scos_mask = None

        self.plot_widget.reset()
        self._set_state(State.MEASURING_INIT)
        # Open the intake gate *before* _start_recorder()'s modal folder dialog.
        # Frames captured while that dialog is up are now processed on the
        # camera and worker threads and timestamped at capture, instead of
        # being mis-timed (or lost) by a stalled GUI thread.
        scos_mask = self._scos_mask if self._scos_mask is not None else self._mask
        if scos_mask is None:
            logger.warning("No ROI mask available — SCOS intake not started")
        else:
            self._enable_measurement_intake(scos_mask)
        self._start_recorder()

    def _enable_measurement_intake(self, scos_mask: np.ndarray) -> None:
        """Open the pipeline's intake for this measurement. It keeps no frame
        until the camera-clock check since the last restart has ended — the
        dark calibration always restarts the camera, so after short
        calibrations the check may still be running (todo D10). Sources
        without the property (playback, test stubs) never wait."""
        settled = getattr(self.camera, "clock_settled", None)
        # The writer itself, not self._frame_writer: the camera thread calls
        # this, and must never find the attribute half-way to None.
        writer = self._frame_writer
        self._scos_worker.enable_intake(
            scos_mask,
            clock_settled=(None if settled is None
                           else lambda: self.camera.clock_settled),
            frames_lost=self._camera_frames_lost,
            frame_sink=(None if writer is None
                        else functools.partial(writer.put, "measurement")),
        )

    def _on_duration_changed(self, minutes: float) -> None:
        """Convert spinbox value (minutes) to internal seconds; 0 means infinite."""
        self._measurement_duration_s = float('inf') if minutes == 0.0 else minutes * 60.0
        logger.debug("Measurement duration → %s",
                     "∞" if minutes == 0.0 else f"{minutes:.1f} min")

        # Protocol rule: short recordings (≤ 1 min) should use pulsation lower level.
        # Only prompt if currently on "Number of seconds" and duration is finite and short.
        if 0.0 < minutes <= 1.0 and self._norm_type == "seconds":
            reply = QMessageBox.question(
                self,
                "Short Recording Detected",
                "The recording duration is 1 minute or less.\n\n"
                "The protocol recommends using \"Pulsation lower level\" "
                "normalization for short recordings.\n\n"
                "Switch to \"Pulsation lower level\"?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.cmb_norm_type.setCurrentIndex(1)   # triggers _on_norm_type_changed

    def _on_norm_type_changed(self, index: int) -> None:
        """Show/hide the seconds spinbox based on normalization type selection."""
        is_seconds = (index == 0)
        self.spn_norm_seconds.setVisible(is_seconds)
        self._norm_type = "seconds" if is_seconds else "pulsation"
        logger.debug("Normalization type → %s", self._norm_type)

    def _on_trigger_toggled(self, on: bool):
        """Handle External Trigger checkbox toggle."""
        if on:
            # Don't switch camera yet — wait until Arduino is ready and sending pulses
            self._upload_arduino()
        else:
            self._arduino_debounce.stop()
            self.setWindowTitle("SCOS — Speckle Contrast Optical Spectroscopy")
            self.camera.set_trigger(False, self.spn_trigger_delay.value())

    def _upload_arduino_at_launch(self) -> None:
        """External Trigger was ticked when the app was last closed: send the
        program again now. Otherwise the Arduino runs whatever program was
        last put on it — on the rig on 2026-10-22 someone else's: frames every
        100 ms while the results file said 20 Hz. Real camera only: playback
        has no Arduino. If it fails, _on_arduino_done unticks the box and says
        so, as it does for a tick by hand."""
        if not self.chk_trigger.isChecked() or not self._has_real_camera():
            return
        logger.info("External Trigger was on when the app was last closed — "
                    "sending the Arduino program again")
        self._upload_arduino()

    def _arduino_pending(self) -> bool:
        """True while an Arduino program is being sent, or is about to be (the
        1 s wait after an exposure or frame-rate change)."""
        return (self._arduino_debounce.isActive()
                or (self._arduino_thread is not None
                    and self._arduino_thread.isRunning()))

    def _schedule_arduino_reupload(self):
        """Re-upload Arduino sketch if external trigger is active (debounced)."""
        if self.chk_trigger.isChecked():
            self._arduino_debounce.start()  # restart the 1s timer

    def _upload_arduino(self):
        """Start background thread to compile + upload Arduino sketch."""
        # Previous upload still running — schedule retry so new values get sent
        if self._arduino_thread and self._arduino_thread.isRunning():
            self._arduino_debounce.start()
            return

        exposure_ms   = self.spn_exposure.value()          # already in ms
        frame_rate_hz = self.spn_fps.value()
        logger.info(
            "Scheduling Arduino upload — exposure=%.1f ms  fps=%.1f Hz",
            exposure_ms, frame_rate_hz,
        )
        self._arduino_thread = _ArduinoUploadThread(exposure_ms, frame_rate_hz, self)
        self._arduino_thread.progress.connect(self.status.showMessage)
        self._arduino_thread.done.connect(self._on_arduino_done)
        self._arduino_thread.start()
        self.chk_trigger.setEnabled(False)
        self.status.showMessage("Arduino: connecting…")

    def _on_arduino_done(self, ok: bool, msg: str):
        self._reset_frame_timing()      # the pace changes to the Arduino's
        if ok:
            logger.info("Arduino upload succeeded: %s", msg)
        else:
            logger.error("Arduino upload failed: %s", msg)
        self.chk_trigger.setEnabled(True)
        if ok and not self.chk_trigger.isChecked():
            # Unticked while the program was on its way (a refused Start SCOS
            # or Stop Video unlocks the box): the trigger stays off.
            logger.info("Arduino program sent, but External Trigger was "
                        "unticked meanwhile — the trigger stays off")
            return
        if ok:
            exp = self.spn_exposure.value()
            fps = self.spn_fps.value()
            self.status.showMessage(
                f"Arduino: trigger pulses active  |  exposure={exp} ms, FPS={fps} Hz"
            )
            self.setWindowTitle(
                f"SCOS — Trigger ACTIVE ({fps:.0f} Hz, {exp:.0f} ms)"
            )
            # Arduino is now sending trigger pulses — safe to switch camera
            self.camera.set_trigger(True, self.spn_trigger_delay.value())
        else:
            self.status.showMessage(msg)
            # Upload failed — revert checkbox without re-triggering the signal
            self.chk_trigger.blockSignals(True)
            self.chk_trigger.setChecked(False)
            self.chk_trigger.blockSignals(False)
            QMessageBox.warning(self, "Arduino Upload", msg)

    def _on_display_frame(self, frame: np.ndarray):
        """Runs at ≤30 FPS — only updates the image widget."""
        if self._state in (State.MEASURING_INIT, State.MEASURING):
            now = time.time()
            if now - self._last_display_time < 2.5:
                return
            self._last_display_time = now
        self._frame_count += 1
        # Not showMessage(): that would wipe whatever the operator is meant
        # to read on the status bar (K1/K4). Shape is on the Size label.
        self._frame_info_label.setText(
            f"Frame #{self._frame_count}  min={frame.min()}  max={frame.max()}"
        )
        self.image_widget.update_frame(frame)

    # A frame may already be in flight when the counter is read, so the cutoff
    # is nudged past it. Waiting two frames too long costs 50 ms at 40 Hz;
    # accepting one frame from before the laser changed corrupts a calibration.
    _FLUSH_MARGIN_FRAMES = 2
    # Frames allowed to wait in Qt's queue during the dark calibration before
    # _on_scos_frame starts dropping them (todo U11, plan 4.4). With a 23 ms
    # statistics pass at ~76 fps about 2 more arrive, so the queue peaks near
    # 5 full frames (~24 MB) instead of growing by ~85 MB/s.
    _DARK_MAX_BACKLOG = 3

    def _flush_stale_frames(self, reason: str) -> None:
        """Ignore frames captured before the lighting changed.

        The calibration collectors run on the GUI thread behind a queued
        connection. When the camera outruns this handler — and at 40 Hz with
        per-frame percentiles over 2.4 Mpx it does — a backlog builds up in
        Qt's event queue. Measured headless on the lab recording, where the
        prompts return at once: 60 to 130 frames with 60-frame calibrations;
        with 600 frames, 1555 after the dark one on 2026-10-06, 559 on
        2026-10-11 with the old dark collector and 31 with the in-place one
        (todo D8). A real pop-up keeps draining frames while it is open, so
        on the rig it was 2-3 (2026-10-08). Since the dark calibration runs at
        the camera's maximum rate (todo U11), _on_scos_frame keeps the queue
        to about _DARK_MAX_BACKLOG frames while it lasts, so the flush after
        the bright prompt finds only a few.

        Every one of those was captured before the operator clicked OK. Without
        this, the dark collector's first frames are laser-on and the bright
        collector's are laser-off, which is not a playback quirk: on the rig the
        same backlog puts pre-laser frames into the bright calibration. It was
        found in playback only because there the two sets differ so plainly —
        60 of 60 "bright" frames came out dark.

        The camera counts what it has handed to Qt and this window counts what
        it has received; the difference is the backlog, so everything up to the
        camera's current count is dropped.
        """
        emitted = getattr(self.camera, "frames_emitted", None)
        if emitted is None:
            return                      # replay stub: no live stream to flush
        self._skip_frames_until = emitted + self._FLUSH_MARGIN_FRAMES
        backlog = max(0, self._skip_frames_until - self._frames_seen)
        if backlog:
            logger.info("Flushing %d frame(s) captured before %s", backlog, reason)
            self._calib_label.setText(f"Discarding {backlog} buffered frames…")

    # ------------------------------------------------------------------
    # End-of-session laser-off check (todo.md E3 / task 11)
    # ------------------------------------------------------------------

    # Two of these encode decisions the supervisor has not answered yet
    # (docs/open_questions.md). Both are reasonable defaults, chosen so the
    # check compares like with like, and both are one constant away from being
    # changed when she rules.
    #
    #   ROI, not the whole frame — this is the region the measurement actually
    #   used, and it is the same quantity written as `Intensity` in
    #   the results file, so the before/after comparison is apples to apples. A
    #   full-frame mean would be diluted by background pixels that never saw
    #   laser light, which makes a genuine 90 % drop look smaller than it is
    #   and would produce false warnings.
    #
    #   The trailing average over the last few seconds, not the single last
    #   value — one frame's ROI mean is noisy, and a momentary shadow over the
    #   sensor on the very last frame would otherwise set the reference far too
    #   low and let a laser that is still on pass the check.
    _LASER_OFF_DROP_FRACTION = 0.90   # required fall in mean ROI intensity
    _LASER_OFF_REF_SECONDS   = 5.0    # trailing window the reference averages
    _LASER_OFF_TIMEOUT_MS    = 2000   # how long to wait for one fresh frame

    def _reference_intensity(self) -> float | None:
        """Mean ROI intensity over the last few seconds of the measurement.

        None when there is nothing to compare against — a run stopped before
        any result arrived, or one whose dark-subtracted intensity came out
        non-positive (a ratio against that has no meaning).
        """
        if not self._intensity_history:
            return None
        t_end  = self._intensity_history[-1][0]
        cutoff = t_end - self._LASER_OFF_REF_SECONDS
        window = [mi for ti, mi in self._intensity_history if ti >= cutoff]
        if not window:
            window = [self._intensity_history[-1][1]]
        ref = float(np.mean(window))
        return ref if ref > 0 else None

    def _await_fresh_frame(self) -> np.ndarray | None:
        """Block until one frame captured after the laser change arrives.

        Runs a nested event loop, which is safe here: the measurement is over,
        intake is disabled, and the only thing still expected from the camera
        is this one frame. Returns None on timeout rather than waiting forever
        — a camera that has already stopped must not strand the operator in a
        window that will never close.
        """
        if self._laser_off_frame is not None:
            return self._laser_off_frame        # already arrived
        loop  = QEventLoop(self)
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)

        def _poll():
            if self._laser_off_frame is not None:
                loop.quit()

        poller = QTimer(self)
        poller.setInterval(10)
        poller.timeout.connect(_poll)
        timer.start(self._LASER_OFF_TIMEOUT_MS)
        poller.start()
        try:
            loop.exec()
        finally:
            timer.stop()
            poller.stop()
        return self._laser_off_frame

    def _measure_laser_off_intensity(self, mask: np.ndarray | None) -> float | None:
        """Mean ROI intensity of one post-laser-off frame, in process() units.

        Mirrors process() exactly — frame → DU, minus dark_mean, mean inside
        the ROI (processor.py). The dark subtraction is what makes the 90 %
        threshold reachable at all: the camera's black level (100 DU on this
        rig) never goes away, so a raw-DU comparison could not fall by 90 %
        however completely the laser was switched off.
        """
        self._laser_off_frame          = None
        self._awaiting_laser_off_frame = True
        try:
            self._set_playback_source("dark")   # no laser in --mock-folder playback
            self._flush_stale_frames("the laser was switched off")
            frame = self._await_fresh_frame()
        finally:
            self._awaiting_laser_off_frame = False
            self._laser_off_frame          = None
            # Put playback back where _finish_dark_cal leaves it. Without this
            # the mock camera stays parked on the dark folder after Stop SCOS,
            # and the operator sets up the next run against a black live image
            # that only rights itself at the following Start SCOS.
            self._set_playback_source("main")
        if frame is None:
            return None
        im = np.asarray(self._to_du(frame), dtype=np.float64)
        # Both of the guards below refuse rather than fall through. Skipping
        # the dark subtraction would compare raw DU against a dark-subtracted
        # reference, and skipping the mask would compare a whole-frame mean
        # against an ROI one — either one silently reintroduces exactly the
        # error this check was built to avoid. Neither can happen today (dark
        # calibration is mandatory before MEASURING), which is precisely why
        # a future refactor breaking them must be loud.
        dark_mean = getattr(self.processor, "dark_mean", None)
        if dark_mean is None or dark_mean.shape != im.shape:
            logger.warning("Laser-off check skipped — no dark_mean matching the "
                           "frame shape %s, so the comparison would not be "
                           "dark-subtracted the way Intensity is", im.shape)
            return None
        im = im - dark_mean
        if mask is None or mask.shape != im.shape:
            logger.warning("Laser-off check skipped — no ROI mask matching the "
                           "frame shape %s, so the comparison would not cover "
                           "the region the measurement used", im.shape)
            return None
        return float(im[mask].mean())

    def _laser_off_check(self, mask: np.ndarray | None) -> str | None:
        """Prompt to switch the laser off, then verify that it went off.

        This is not an accuracy check against MATLAB — it is here so that a
        measurement ruined by a laser left running is caught at the rig, while
        the operator is still standing there, instead of weeks later.

        Nothing this method does may cost the session its data: it runs before
        _finish_session() writes rBFi, so every failure path — no reference, no
        frame, a refused check — logs and returns, and the save goes ahead.

        Returns a short note for the closing status message, or None when the
        check passed and there is nothing to say. The outcome is returned
        rather than posted here because _toggle_scos overwrites the status bar
        twice after this runs (_stop_recorder, then the session-finished
        message) — the same hazard already documented in _finish_session. A
        failed check that only ever reached app.log would be a failed check the
        operator never saw.
        """
        ref = self._reference_intensity()
        while True:
            QMessageBox.information(
                self,
                "Measurement Ended",
                "Measurement has ended. Please turn off the laser.",
                QMessageBox.StandardButton.Ok,
            )
            if ref is None:
                # Stopped before any result arrived, or a non-positive mean.
                # The prompt above still matters — the operator should turn the
                # laser off either way — but there is nothing to compare to.
                logger.info("Laser-off check skipped — no measurement intensity "
                            "to compare against")
                self._laser_off_outcome = safety_dialog.PROBE_SKIPPED
                return "laser-off check skipped, no reference intensity"

            measured = self._measure_laser_off_intensity(mask)
            if measured is None:
                logger.warning("Laser-off check skipped — no frame arrived within %d ms",
                               self._LASER_OFF_TIMEOUT_MS)
                self._laser_off_outcome = safety_dialog.PROBE_SKIPPED
                return "laser-off check skipped, no frame from the camera"

            expected = (1.0 - self._LASER_OFF_DROP_FRACTION) * ref
            if measured < expected:
                logger.info("Laser-off check passed — %.1f DU < %.1f DU "
                            "(reference %.1f DU over the last %.0f s)",
                            measured, expected, ref, self._LASER_OFF_REF_SECONDS)
                self._laser_off_outcome = safety_dialog.PROBE_PASSED
                return None

            logger.warning("Laser-off check FAILED — %.1f DU, expected < %.1f DU "
                           "(reference %.1f DU)", measured, expected, ref)
            # The red window (U2). "Check again" means measure again, never
            # "discard the session": the frames are already recorded, and
            # refusing to save them would punish the operator for a laser
            # switch. "Check again" is also what Enter, Escape and the X mean;
            # "Continue anyway" takes a deliberate click, and is always there
            # as the way out.
            if safety_dialog.ask_continue_with_laser_on(self, measured, expected):
                self._laser_off_outcome = safety_dialog.PROBE_FAILED
                return (f"LASER-OFF CHECK FAILED — ⟨I⟩ {measured:.1f} DU, "
                        f"expected < {expected:.1f} DU")
            # Check again → give them another go at the laser and measure again.

    def _to_du(self, frame: np.ndarray) -> np.ndarray:
        """Convert a raw frame to the digital units `process()` computes in.

        `process()` divides by `processor.scale` before doing anything, so a
        calibration array built from undivided frames is wrong by that factor.
        With a real camera `scale` is 1 and this returns the frame untouched;
        it is only ever other than 1 for the Pylon-Viewer TIFFs replayed by
        `--mock-folder`, which store 10-bit data left-justified in uint16.

        Getting this wrong is not subtle but it is silent: a `dark_mean` 64x
        too large made the mean ROI intensity come out at -7872 DU.
        """
        scale = getattr(self.processor, "scale", 1.0)
        if not scale or scale == 1.0:
            return frame
        return frame.astype(np.float64) / float(scale)

    def _on_scos_frame(self, frame: np.ndarray, t_capture: float):
        """Runs on GUI thread (queued signal from camera thread) — every frame.

        GUI-owned per-frame work only: labels, calibration collectors and the
        raw-frame save. SCOS intake happens on the camera thread instead (see
        _connect_pipeline_intake), so this handler falling behind can no longer
        delay or mis-timestamp a measurement frame. `t_capture` is the
        monotonic capture time; the measurement path uses it, and it is
        accepted here so both connections share one signal signature.
        """
        self._frames_seen += 1
        self._note_frame_arrival(t_capture)
        if self._frames_seen < self._skip_frames_until:
            return      # captured before the lighting changed — see _flush_stale_frames

        # A frame of another size than the camera's current image area was
        # captured before Cut/Full Image and is still queued: skip it (todo U6,
        # plan 4.5). It must not reach the calibration collectors or the
        # laser-off check, and it must not reset the mask below — that reset
        # would silently replace the ROI circle by the whole frame (plan
        # pitfall P1). Counted above all the same: _flush_stale_frames
        # compares arrivals with the camera's count.
        if self._camera_crop is not None and frame.shape != self._camera_crop.shape:
            self._frames_wrong_size += 1
            return
        if self._frames_wrong_size:
            logger.info("Skipped %d frame(s) of the previous image size after "
                        "the camera's image area changed", self._frames_wrong_size)
            self._frames_wrong_size = 0

        self._check_frame_timing(t_capture)

        # End-of-session laser-off check (E3): grab the first frame that
        # survives the stale-frame and size guards above, i.e. the first one
        # genuinely captured after the operator confirmed the laser was
        # switched off. Copied because a real pypylon buffer is reused once
        # this handler returns; gated by the flag so the copy costs nothing
        # the rest of the time.
        if self._awaiting_laser_off_frame and self._laser_off_frame is None:
            self._laser_off_frame = frame.copy()

        # Default mask = whole frame when no ROI is set. (With a camera that
        # reports its image area, a frame reaching this line has that area's
        # size, and an ROI circle's mask was rebuilt for it at Cut/Full Image.)
        if self._mask is None or self._mask.shape != frame.shape:
            self._mask = np.ones(frame.shape, dtype=bool)
            self._preview_light.clear()     # measured over another area
            self.processor.set_roi(self._mask)
            h, w = frame.shape
            if self._camera_crop is None:
                self.lbl_size.setText(f"Size : {w}×{h}")
            self.lbl_roi.setText(f"ROI  : full frame ({w}x{h})")

        # FPS counter — counts all camera frames, not the display-capped ones
        self._fps_count += 1
        now = time.time()
        elapsed = now - self._last_fps_time
        if elapsed >= 1.0:
            fps = self._fps_count / elapsed
            self._fps_label.setText(f"FPS: {fps:.1f}")
            self._fps_count = 0
            self._last_fps_time = now

        # Dark calibration at the camera's maximum rate (todo U11, plan 4.4):
        # on the full sensor the camera outruns this thread (~76 vs ~58 fps on
        # the rig PC), and every frame it is behind is a frame copy waiting in
        # Qt's queue. So while more than a few are waiting, dark frames are
        # dropped here — before the statistics and _to_du, which are what cost
        # time. Dark frames are interchangeable samples of the same noise and
        # the collector still gets N1 of them; none of them is ever part of the
        # measurement, whose timeVec and lost/dropped counts start later.
        # The backlog is counted from the smallest seen in this calibration:
        # a constant offset between the two counters (none is known) could
        # otherwise make every frame look late and the calibration never end.
        if self._state == State.DARK_CAL:
            emitted = getattr(self.camera, "frames_emitted", None)
            if emitted is not None:
                backlog = emitted - self._frames_seen
                if self._dark_backlog_floor is None or backlog < self._dark_backlog_floor:
                    self._dark_backlog_floor = backlog
                if backlog - self._dark_backlog_floor > self._DARK_MAX_BACKLOG:
                    self._dark_skipped += 1
                    return

        # Intensity stats — update every 0.5s regardless of SCOS state
        if self._mask is not None and (now - self._last_stats_time) >= 0.5:
            # Same units as everything else on screen and in the file: these
            # labels say "DU", and in playback the raw frame is 64x that.
            pixels = self._to_du(frame)[self._mask].astype(np.float64)
            self._last_stats_time = now
            if pixels.size == 0:
                # The ROI circle is off the image (todo B5): nothing to average.
                # np.percentile raised IndexError here, and an exception in a
                # slot closes the app. Start SCOS refuses such an ROI.
                self.lbl_mean_i.setText("⟨I⟩  : — (ROI off the image)")
                self.lbl_p5.setText(    "p5   : —")
                self.lbl_p95.setText(   "p95  : —")
            else:
                mean_i = float(pixels.mean())
                p5     = float(np.percentile(pixels, 5))
                p95    = float(np.percentile(pixels, 95))
                self.lbl_mean_i.setText(f"⟨I⟩  : {mean_i:.1f} DU")
                self.lbl_p5.setText(    f"p5   : {p5:.1f} DU")
                self.lbl_p95.setText(   f"p95  : {p95:.1f} DU")
                if self._state == State.PREVIEW:
                    self._note_preview_light(t_capture, mean_i)

        # Calibration intercepts — after FPS/stats (so labels stay live) and
        # before the rate-limiter (every frame must be counted).
        # Progress is shown on the calibration label rather than the status
        # bar, where any other message would replace it.
        if self._state == State.DARK_CAL:
            if self._dark_cal_collector is None or self._dark_light_deciding:
                return   # guard: state transition, or behind the light-leak window
            du = self._to_du(frame)
            if self._dark_light_black is not None:
                light = dark_light.roi_light(du, self._dark_frame_mask(du.shape),
                                             self._dark_light_black)
                if self._dark_light_watching and t_capture >= self._dark_light_after:
                    if not self._watch_dark_light(light, t_capture):
                        return   # the laser on the camera — the run was stopped
                # Every frame the collector takes: the flicker of a leak is
                # judged over exactly the frames dark_var is made of.
                self._dark_frame_light.add(light)
            self._dark_cal_collector.add_frame(du)
            # Saved after the skip above: exactly the frames the calibration used.
            self._save_frame("dark", frame, t_capture)
            if self._dark_t_first is None:
                self._dark_t_first = t_capture
            self._dark_t_last = t_capture
            n       = self._dark_cal_collector.n_collected
            n_total = self._dark_cal_collector.n_target
            self._calib_label.setText(f"Dark cal: {n} / {n_total}")
            if self._dark_cal_collector.done:
                self._finish_dark_cal()
            return

        if self._state == State.BRIGHT_CAL:
            if self._bright_cal_collector is None:
                return   # guard: frame arrived during state transition
            du = self._to_du(frame)
            if not self._bright_frame_counts(du, t_capture):
                return   # dark, before the laser came on — or the run was stopped
            self._bright_cal_collector.add_frame(du)
            self._save_frame("bright", frame, t_capture)
            n       = self._bright_cal_collector.n_collected
            n_total = self._bright_cal_collector.n_target
            self._calib_label.setText(f"Bright cal: {n} / {n_total}")
            if self._bright_cal_collector.done:
                self._finish_bright_cal()
            return

        # Measurement frames are neither processed nor saved here: the camera
        # thread does both in RealtimePipeline.on_frame(), from t=0 on, so the
        # saved frames are exactly the measurement's (_enable_measurement_intake).

    # Grace period added to the normalization window before the all-negative
    # kappa^2 guard fires. Long enough that a slow first second cannot trip it,
    # short enough that the operator is not left staring at an empty plot.
    _INVALID_K2_GRACE_S = 2.0
    # ...and a floor on how many results must have arrived, so one stray sample
    # with a late timestamp cannot abort a run on its own.
    _INVALID_K2_MIN_SAMPLES = 10

    def _abort_on_invalid_k2(self, t: float) -> bool:
        """Stop a measurement whose corrected κ² is never positive.

        BFi is 1/κ², so a non-positive corrected κ² yields no value at
        all. If *every* frame is like that, `_bfi_norm_buffer` stays empty, the
        normalization constant is never computed, and MEASURING_INIT never
        advances to MEASURING. Before this guard the app just sat there: an
        empty plot, "Normalizing - 22.3 / 5 s" frozen on screen, and a results
        file that is schema-valid but all NaN with no rBFi. The only trace was
        one WARNING in app.log, which nobody reads during a session.

        The cause is nearly always a dark calibration taken with light on the
        sensor: dark_var then carries the live signal's variance, and
        `var_im - G*mean - spVar - dark_var - 1/12` is negative everywhere.

        Returns True when it has aborted the run, so the caller stops
        processing this result.
        """
        self._n_invalid_k2 += 1
        if (self._invalid_k2_reported
                or self._bfi_norm_buffer                       # some frames were usable
                or t < self._norm_seconds + self._INVALID_K2_GRACE_S
                or self._n_invalid_k2 < self._INVALID_K2_MIN_SAMPLES):
            return False

        self._invalid_k2_reported = True
        logger.error(
            "Corrected kappa^2 was <= 0 for all %d results in the first %.1f s "
            "— no BFi can be computed; aborting the measurement",
            self._n_invalid_k2, t,
        )
        folder = self._session_folder
        # Stop first, show the dialog second. Stopping moves the state out of
        # MEASURING_INIT, so results already queued behind this one are dropped
        # by the guard at the top of _on_scos_result instead of stacking more
        # dialogs up behind this modal one.
        self.btn_start_scos.setChecked(False)   # triggers _toggle_scos(False)
        self._calib_label.setText("Aborted — corrected κ² ≤ 0")
        where = (f"saved in\n{folder}\n\n" if folder is not None
                 else "not saved.\n\n")
        QMessageBox.critical(
            self, "Corrected κ² Is Negative",
            f"Every frame in the first {t:.0f} seconds has a corrected κ² "
            f"of zero or less, so no blood-flow value can be computed and the "
            f"measurement cannot start.\n\n"
            "This almost always means light reached the sensor during the dark "
            "calibration — the laser still on, room lights on, or OK clicked "
            f"before the laser went out.\n\n"
            "The run has been stopped and the raw data collected so far is "
            + where
            + "Make sure the measurement area is dark, then press Start SCOS "
            "again to recalibrate.",
        )
        return True

    def _on_scos_result(self, t: float, k2_raw: float, k2_corr: float,
                        mean_i: float, proc_ms: float):
        """Receives SCOS result from the worker thread — runs on the GUI thread."""
        if self._state not in (State.MEASURING_INIT, State.MEASURING):
            return

        # Elapsed time since normalization ended (None while still in MEASURING_INIT)
        elapsed_measuring = (
            time.time() - self._measuring_start_time
            if self._measuring_start_time is not None else None
        )

        # Auto-stop when user-set duration is reached (only after normalization)
        if elapsed_measuring is not None and elapsed_measuring >= self._measurement_duration_s:
            logger.info("Measurement duration reached (%.1f min) — auto-stopping",
                        self._measurement_duration_s / 60.0)
            self.btn_start_scos.setChecked(False)   # triggers _toggle_scos(False)
            return

        self._proc_times.append(proc_ms)
        if len(self._proc_times) > 100:
            self._proc_times.pop(0)

        now = time.time()
        if (now - self._last_proc_label_time) >= 1.0:
            avg_ms = sum(self._proc_times) / len(self._proc_times)
            self._proc_label.setText(f"Proc: {avg_ms:.0f} ms (last: {proc_ms:.0f} ms)")
            self._last_proc_label_time = now
            # Dropped-frame counter — visible in the GUI at all times; a new
            # log warning is only emitted when the count actually changes, so
            # a stalled pipeline doesn't spam app.log once per second.
            dropped = self._scos_worker.dropped_count
            lost    = self._camera_frames_lost_in_run()
            # Two different losses: "Dropped" = the app's queue overflowed;
            # "lost at camera" = Pylon's buffers were full (or a transfer
            # failed) and the frame never reached the app at all.
            self._show_frame_loss(dropped, lost)
            if dropped != self._last_logged_dropped_count:
                logger.warning(
                    "SCOS pipeline overloaded — %d frame(s) dropped from the "
                    "input queue so far", dropped,
                )
                self._last_logged_dropped_count = dropped
            # Time-remaining indicator — only after normalization ends and duration is finite
            if self._measurement_duration_s < float('inf') and elapsed_measuring is not None:
                remaining_s = max(0.0, self._measurement_duration_s - elapsed_measuring)
                mins = int(remaining_s // 60)
                secs = int(remaining_s % 60)
                self._time_left_label.setText(f"⏱ {mins}:{secs:02d} remaining")
                self._time_left_label.show()

        self._last_result_t = t

        bfi_raw = 1.0 / k2_corr if k2_corr > 0 else None
        if bfi_raw is None and self._state == State.MEASURING_INIT:
            if self._abort_on_invalid_k2(t):
                return
        if bfi_raw is not None:
            if self._state == State.MEASURING_INIT:
                self._bfi_norm_buffer.append((t, bfi_raw))   # collect; don't plot yet
                # Live countdown in the status-bar permanent label
                remaining = max(0.0, self._norm_seconds - t)
                self._calib_label.setText(
                    f"Normalizing — {t:.1f} / {self._norm_seconds:.0f} s  ({remaining:.1f} s left)"
                )
                if t >= self._norm_seconds and self._bfi_norm_buffer:
                    # Provisional constant. Which statistic is correct depends
                    # on how long the recording turns out to be, and it has
                    # barely started — so unless the operator forced the
                    # percentile, assume the long-recording rule for now and
                    # let _finalize_normalization() correct it at the end.
                    self._bfi_norm_method = (
                        NORM_METHOD_PERCENTILE if self._norm_type == "pulsation"
                        else NORM_METHOD_MEAN)
                    bfi_values = [b for _, b in self._bfi_norm_buffer]
                    self._bfi_norm = normalization_constant(
                        bfi_values, self._bfi_norm_method)
                    self._bfi_norm_window_s = self._norm_seconds
                    logger.info(
                        "Normalization window closed at %.1f s — provisional "
                        "constant %.6g by %s over %d points",
                        t, self._bfi_norm, self._bfi_norm_method, len(bfi_values),
                    )
                    self._measuring_start_time = time.time()   # timer starts here
                    # Add normalization window to plot retroactively, already normalized
                    for t_buf, bfi_buf in self._bfi_norm_buffer:
                        self.plot_widget.append(t_buf, bfi_buf / self._bfi_norm)
                    self._calib_label.setText("Normalized ✓")
                    self._set_state(State.MEASURING)
            elif self._state == State.MEASURING:
                self.plot_widget.append(t, bfi_raw / self._bfi_norm)
            else:
                self.plot_widget.append(t, bfi_raw)   # fallback (e.g. h5 replay edge case)

        self.lbl_kappa.setText(f"κ²   : {k2_corr:.5f}")
        self.lbl_bfi.setText(f"1/κ² : {bfi_raw:.2f}" if bfi_raw else "1/κ²: --")
        # Reference for the end-of-session laser-off check. Kept trimmed to the
        # trailing window so an hours-long recording does not accumulate a list
        # of every result it ever produced.
        self._intensity_history.append((t, mean_i))
        cutoff = t - self._LASER_OFF_REF_SECONDS
        if len(self._intensity_history) > 2 and self._intensity_history[0][0] < cutoff:
            self._intensity_history = [
                (ti, mi) for ti, mi in self._intensity_history if ti >= cutoff
            ]
        if self._recorder is not None:
            self._recorder.append(t, k2_raw, k2_corr, mean_i)

    def _on_overload(self, depth: int):
        """Input queue crossed 80 % full — emitted once per overload episode.

        At this point capture is already being throttled by the blocking
        intake, which is the safe behaviour; this is the operator's warning
        that the machine is not keeping up. The queue-fill bar and the
        four-option "what should I give up?" dialog are task 18.
        """
        msg = (
            f"SCOS overload — input queue {depth}/{self._scos_worker.queue_maxsize} "
            f"full; camera capture is being throttled to keep up"
        )
        logger.warning(msg)
        # Stamped with the time: the message now stays up until something
        # replaces it (K4), so after a recovery it must read as a past event,
        # not as the current state.
        self.status.showMessage(f"{msg} (at {time.strftime('%H:%M:%S')})")

    # ------------------------------------------------------------------
    # Frame timing vs the set frame rate (rig finding 2026-10-22)
    # ------------------------------------------------------------------

    # Seconds of capture times the check judges at once; the median time
    # between frames in it is the camera's real period, unmoved by a lost
    # frame or a clock jitter here and there.
    _RATE_CHECK_SPAN_S = 3.0
    # How far the measured rate may be from the set one. The Arduino times
    # its pulses in whole milliseconds, which moves the real rate by up to
    # 4.8 % below 118 Hz (20 Hz: 0 %); every mismatch seen or expected —
    # a stale Arduino program (100 ms instead of 50), an exposure too long
    # for the rate, a rate the camera cannot reach — is far larger.
    _RATE_TOLERANCE = 0.05
    # After a reset, frames captured up to this long after it are left out:
    # the camera may be restarting, and older frames still wait in Qt's queue.
    _RATE_SETTLE_S = 1.0

    def _reset_frame_timing(self, *_args, rearm: bool = True) -> None:
        """Start the frame-timing check over — after anything that changes the
        camera's pace or restarts it. Frames captured before now + a second
        are ignored: capture times are on the monotonic scale, so this holds
        whichever clock stamped them and however many are still queued.

        rearm=False (state changes): a wrong rate that lasts through a run is
        warned about once, not again in every phase — a settings change, the
        Arduino's answer, Cut/Full Image or a recovered rate re-arm it."""
        self._rate_times.clear()
        self._rate_ignore_before = time.monotonic() + self._RATE_SETTLE_S
        # The no-frames watch starts over too: a restarting camera sends
        # nothing for a moment.
        self._frame_watch_since = time.monotonic()
        self._last_capture = None
        if rearm:
            self._rate_warned = False
        self._rate_ok_logged = False

    def _check_frame_timing(self, t_capture: float) -> None:
        """Warn when frames arrive at another rate than the Frame Rate field —
        the value the results file and the frames folder name record. Causes:
        a stale Arduino program, a loose trigger wire, an exposure too long
        for the rate (the camera skips pulses — invisible to the lost-frame
        count, a skipped pulse never becomes a frame), or a rate the camera
        cannot reach. Not during the dark calibration (maximum rate on
        purpose), in playback (the PC sets the pace) or while the Arduino
        program is on its way."""
        if (self._state in (State.IDLE, State.DARK_CAL) or self._is_playback()
                or self._arduino_pending() or t_capture < self._rate_ignore_before):
            return
        times = self._rate_times
        if times and t_capture <= times[-1]:
            return
        times.append(t_capture)
        while len(times) > 2 and t_capture - times[1] >= self._RATE_CHECK_SPAN_S:
            times.popleft()
        if t_capture - times[0] < self._RATE_CHECK_SPAN_S:
            return
        set_hz = float(self.spn_fps.value())
        measured_hz = 1.0 / float(np.median(np.diff(np.asarray(times))))
        if abs(measured_hz / set_hz - 1.0) <= self._RATE_TOLERANCE:
            if self._rate_warned:
                logger.info("Frame timing back to the set rate: %.2f Hz measured, "
                            "%g Hz set", measured_hz, set_hz)
            elif not self._rate_ok_logged:
                logger.info("Frame timing OK: %.2f Hz measured, %g Hz set",
                            measured_hz, set_hz)
            self._rate_warned = False
            self._rate_ok_logged = True
            return
        # Not while a modal dialog is up (laser prompts, the red laser
        # window): the warning would sit over it. It comes with the next
        # frame after the dialog closes.
        if self._rate_warned or QApplication.activeModalWidget() is not None:
            return
        self._rate_warned = True
        self._warn_frame_timing(measured_hz, set_hz)

    def _warn_frame_timing(self, measured_hz: float, set_hz: float) -> None:
        # Fewer frames than set has more causes than more frames: lost frames,
        # a long exposure or a loose wire can only slow the pace down.
        slower = measured_hz < set_hz
        if self.chk_trigger.isChecked():
            lines = ["External Trigger is on, so the Arduino sets the pace. Likely causes:",
                     "→ the Arduino runs an old program — untick and tick External "
                     "Trigger to send it again;"]
            if slower:
                lines += ["→ the exposure is too long for this frame rate — the "
                          "camera then skips pulses;",
                          "→ the trigger wire (Arduino Pin 7 → Basler Line2) is loose;"]
        elif slower:
            lines = ["The camera cannot keep this rate. Likely causes:",
                     "→ the exposure is too long for this frame rate;",
                     "→ the image is too large for the USB link at this rate — "
                     "lower the frame rate or use Cut Image;"]
        else:
            lines = ["The camera runs faster than set: its frame-rate limit is "
                     "off — stop and start the video again."]
        if slower:
            lines.append("→ frames are lost between the camera and the PC — then "
                         "the status bar also shows \"Camera: N frame(s) lost\". "
                         "Without that message, the missing frames were never taken.")
        causes = "\n".join(lines)
        during_run = self._state in self._RUN_STATES
        msg = (f"Frames arrive at {measured_hz:.1f} Hz (one every "
               f"{1000.0 / measured_hz:.0f} ms), but Frame Rate is set to "
               f"{set_hz:g} Hz — the results would record {set_hz:g} Hz.\n\n"
               f"{causes}")
        if during_run:
            msg += "\n\nThe run goes on. Stop SCOS if the rate matters for it."
        logger.warning("Frame timing: %.2f Hz measured, %g Hz set (state %s)",
                       measured_hz, set_hz, self._state.name)
        self.status.showMessage(
            f"Frame timing: {measured_hz:.1f} Hz measured, {set_hz:g} Hz set "
            f"(at {time.strftime('%H:%M:%S')})")
        self._show_frame_timing_window(msg)

    def _show_frame_timing_window(self, msg: str) -> None:
        """Non-modal, so the run and the frames keep going behind it; one
        window, updated, however often the warning comes back."""
        box = self._rate_box
        if box is None:
            box = QMessageBox(QMessageBox.Icon.Warning, "Frame Rate Mismatch", "",
                              QMessageBox.StandardButton.Ok, self)
            box.setWindowModality(Qt.WindowModality.NonModal)
            self._rate_box = box
        box.setText(msg)
        box.show()
        box.raise_()

    # ------------------------------------------------------------------
    # Keep the PC awake, and notice when frames stop (rig 2026-12-02)
    # ------------------------------------------------------------------

    def _update_keep_awake(self) -> None:
        """Keep the PC and the screen awake from Start SCOS (DARK_CAL) until
        the run has fully ended (back to PREVIEW, or an error). Called on
        every state change, so every way out of a run lets the PC sleep again;
        closeEvent clears it too. Always on the GUI thread — the request
        belongs to the thread that makes it (core/keep_awake.py)."""
        want = self._state in self._RUN_STATES
        if want == self._keep_awake_on:
            return
        ok = keep_awake.set_keep_awake(want)
        self._keep_awake_on = want
        if want:
            logger.info("Keeping the PC and the screen awake until the run ends%s",
                        "" if ok else " — Windows refused; set its sleep to Never")
        else:
            logger.info("The PC may sleep again")

    # Frames missing this long (or 5 frame periods, if longer) during a run
    # give the warning. A camera restart (trigger switch, pixel format) takes
    # well under a second and starts the watch over anyway.
    _NO_FRAMES_S = 3.0
    # States in which the camera must keep sending: the calibrations and the
    # measurement. FINISHED is the laser-off check, the camera may be stopping.
    _FRAME_WATCH_STATES = (State.DARK_CAL, State.BRIGHT_CAL,
                           State.MEASURING_INIT, State.MEASURING)

    def _no_frames_limit(self) -> float:
        fps = float(self.spn_fps.value())
        return max(self._NO_FRAMES_S, 5.0 / fps if fps > 0 else 0.0)

    def _frames_watched(self) -> bool:
        return self._state in self._FRAME_WATCH_STATES and self._h5_replay is None

    def _watch_frames(self) -> None:
        """Once a second: warn when no frame has arrived for a while during a
        run. Before this the app logged nothing while frames were missing —
        the frame-timing check runs only when a frame arrives."""
        if not self._frames_watched() or self._no_frames_since is not None:
            return
        now = time.monotonic()
        if now - max(self._last_frame_arrival, self._frame_watch_since) < self._no_frames_limit():
            return
        # Not over a modal dialog (the laser prompts): the next tick tries again.
        if QApplication.activeModalWidget() is not None:
            return
        self._no_frames_since = max(self._last_frame_arrival, self._frame_watch_since)
        silent = now - self._no_frames_since
        since = self._wall_clock(self._no_frames_since)
        logger.warning("No frames for %.1f s (since %s) during %s",
                       silent, since, self._state.name)
        self.status.showMessage(f"No frames from the camera since {since}")
        self._show_no_frames_window(
            f"No frame has arrived from the camera for {silent:.0f} s "
            f"(since {since}).\n\n" + self._NO_FRAMES_CAUSES +
            "\n\nThe run goes on and continues by itself when frames come back; "
            "the results will have no data for the missing time.")

    _NO_FRAMES_CAUSES = (
        "Likely causes:\n"
        "→ the PC went to sleep — closing the lid does that even during a run; "
        "keep the charger in;\n"
        "→ the camera's USB cable is loose;\n"
        "→ with External Trigger on: the Arduino sends no pulses — check its "
        "USB cable and the trigger wire (Pin 7 → Line2).")

    def _note_frame_arrival(self, t_capture: float) -> None:
        """Every frame, first thing: remember when it came, and report a gap
        that ends with it — also one the timer never saw, because the PC was
        asleep and ran no timers either. The gap is measured between capture
        times (the time axis the results get), so a GUI thread that was only
        busy for a moment, with frames waiting in its queue, is no gap."""
        self._last_frame_arrival = time.monotonic()
        prev = self._last_capture
        if prev is None or t_capture > prev:
            self._last_capture = t_capture
        since = self._no_frames_since
        self._no_frames_since = None
        if prev is not None and t_capture > prev:
            gap_from, gap = prev, t_capture - prev
            if since is None and (not self._frames_watched()
                                  or gap < self._no_frames_limit()):
                return
        elif since is not None:
            gap_from, gap = since, self._last_frame_arrival - since
        else:
            return
        start, end = self._wall_clock(gap_from), self._wall_clock(gap_from + gap)
        logger.warning("Frames came back: none for %.1f s, from %s to %s, during %s",
                       gap, start, end, self._state.name)
        self.status.showMessage(f"Frames came back after {gap:.0f} s "
                                f"(no frames {start}–{end})")
        self._show_no_frames_window(
            f"Frames arrive again. None came for {gap:.0f} s, from {start} to "
            f"{end}.\n\nThe results have no data for that time; the run goes on.\n\n"
            + self._NO_FRAMES_CAUSES)

    @staticmethod
    def _wall_clock(t_monotonic: float) -> str:
        """A time.monotonic() value as the clock time it was, HH:MM:SS."""
        return time.strftime("%H:%M:%S",
                             time.localtime(time.time() - (time.monotonic() - t_monotonic)))

    def _show_no_frames_window(self, msg: str) -> None:
        """Non-modal, like Frame Rate Mismatch: the run keeps going behind it,
        and a repeat updates the one window."""
        if QApplication.activeModalWidget() is not None:
            return      # the status bar and app.log have it
        box = self._no_frames_box
        if box is None:
            box = QMessageBox(QMessageBox.Icon.Warning, "No Frames from the Camera", "",
                              QMessageBox.StandardButton.Ok, self)
            box.setWindowModality(Qt.WindowModality.NonModal)
            self._no_frames_box = box
        box.setText(msg)
        box.show()
        box.raise_()

    # ------------------------------------------------------------------
    # G[DU/e] resolution — supervisor's rule, 2026-09-22
    # ------------------------------------------------------------------

    _GAIN_TABLE_HINT = (
        "\n\nMeasure G[DU/e] for this camera at this bit depth and add the row "
        "to CamerasMeasuredGain.csv, then start again."
    )

    def _camera_serial(self) -> str:
        """Serial number reported by the frame source; '' when unknown.

        get_info() returns {} on a camera that is not open yet, and the
        synthetic TIFF mock puts a file path in this field — neither is a
        serial number, so both come back as ''.
        """
        try:
            sn = str(self.camera.get_info().get("serial", "") or "").strip()
        except Exception:
            logger.exception("Could not read camera info for the gain lookup")
            return ""
        return sn if sn.isdigit() else ""

    def _prepare_gain(self) -> bool:
        """Resolve G[DU/e] before a run starts. Returns False to refuse the run.

        Vika's rule (2026-09-22): G always comes from the measured table, never
        from the convert_gain() formula. A camera missing from the table is a
        hard stop — a formula estimate would silently bias the shot-noise term
        and therefore every κ² the session produces. An inexact *gain* is not a
        hard stop: the table entry is rescaled in dB and the operator is told.

        The one exception is the synthetic --mock-tiff source, which has no
        camera at all and so can never be in the table; it keeps the formula and
        says so, because its numbers are for exercising the GUI, not for science.
        """
        synthetic = bool(getattr(self.camera, "is_synthetic", False))
        sn        = self._camera_serial()
        self.processor.camera_sn = sn or None
        self.processor.invalidate_gain()

        if not sn and not synthetic:
            QMessageBox.critical(
                self, "Can't calculate SCOS",
                f"Can't calculate SCOS: CameraSN <unknown> Mono{self.processor.bit_depth} "
                f"was not found in G[DU/e] Calibration file"
                f"\n\nThe camera did not report a serial number, so its measured "
                f"gain cannot be looked up." + self._GAIN_TABLE_HINT,
            )
            return False

        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                g = self.processor.resolve_gain()
        except GainTableError as exc:
            logger.error("Gain table lookup failed: %s", exc)
            QMessageBox.critical(
                self, "Can't calculate SCOS", f"{exc}{self._GAIN_TABLE_HINT}")
            return False
        # Only the table's own warning: `caught` also holds whatever other
        # threads warned meanwhile (catch_warnings is process-wide).
        rescaled = any(issubclass(w.category, GainRescaledWarning) for w in caught)

        logger.info("G = %.6f DU/e (source: %s, SN %s, Mono%d, %.1f dB)",
                    g, self.processor.gain_source, sn or "-",
                    self.processor.bit_depth, self.processor.gain_db)

        if synthetic:
            QMessageBox.warning(
                self, "Synthetic Source — Estimated G",
                f"This is the synthetic --mock-tiff source, which has no camera "
                f"and cannot appear in the gain table.\n\n"
                f"G was calculated from the formula instead "
                f"(test-mode saturation capacity "
                f"{self.processor.test_mode_sat_capacity:.0f} e-, G={g:.4f} DU/e).\n\n"
                f"These results are for exercising the GUI — do not use them as "
                f"measurements.",
            )
        elif rescaled:
            QMessageBox.warning(
                self, "Estimated G[DU/e]",
                f"CameraSN {sn} Mono{self.processor.bit_depth} is in the "
                f"G[DU/e] table, but not at {self.processor.gain_db:g} dB.\n\n"
                f"G was rescaled from the closest measured gain "
                f"(G={g:.4f} DU/e). SCOS will continue.",
            )
        return True

    def _on_scos_error(self, msg: str):
        """GainTableError raised in worker thread — stop SCOS and show dialog."""
        self.btn_start_scos.setChecked(False)
        QMessageBox.critical(self, "SCOS Error", msg)

    def _on_roi_changed(self, mask: np.ndarray, circ: dict):
        self._mask = mask
        self._preview_light.clear()     # measured over the old ROI
        self._roi_circ = circ
        self.processor.window_size = self.spn_window.value()
        self.processor.set_roi(mask)
        if circ.get("r", 0) > 0:
            self.lbl_roi.setText(
                f"ROI  : cx={circ['cx']:.0f} cy={circ['cy']:.0f} r={circ['r']:.0f}"
            )
        else:
            h, w = mask.shape
            self.lbl_roi.setText(f"ROI  : full frame ({w}x{h})")

    def _on_cut_requested(self, cut: bool) -> None:
        """"Cut Image" / "Full Image" clicked (todo U6).

        Cut asks the camera for the ROI circle plus CROP_MARGIN_PX on every
        side, rounded to the camera's own steps (core.crop.crop_for_circle);
        Full asks for the whole sensor. Either way the camera restarts
        grabbing, and what counts afterwards is the image area it *reports*
        (applied_crop), never the one asked for — it may round, or refuse and
        fall back to the full sensor (plan pitfall P4).

        Only reachable in PREVIEW (_set_state), so never between a
        calibration and its measurement (pitfall P3). Contained: an exception
        escaping a Qt slot aborts the whole app.
        """
        cam = self.camera
        try:
            if cut:
                circ = self.image_widget.roi_circle
                if circ is None:
                    return
                sensor_w, sensor_h = cam.sensor_size()
                if not circle_mask((sensor_h, sensor_w), circ).any():
                    # A circle wholly off the sensor (todo B5) would be cut to a
                    # few pixels in a corner, with no ROI pixel in them.
                    logger.info("Cut Image refused — the ROI circle is off the image")
                    self.status.showMessage("Cut Image: the ROI circle is off the "
                                            "image — move it onto the image first")
                    return
                req = crop_for_circle(circ["cx"], circ["cy"], circ["r"],
                                      sensor_w, sensor_h, cam.camera_steps())
                logger.info("Cut Image — asking the camera for %d × %d at (%d, %d)",
                            req.width, req.height, req.offset_x, req.offset_y)
                crop = cam.set_roi(req.offset_x, req.offset_y, req.width, req.height)
            else:
                logger.info("Full Image — asking the camera for the full sensor")
                crop = cam.clear_roi()
        except Exception:
            logger.exception("Could not change the camera's image area")
            self.status.showMessage("Could not change the camera's image area — see app.log")
            crop = getattr(cam, "applied_crop", None)
        if crop is None:
            self.status.showMessage("Start Video first — the camera is not open")
            return
        self._apply_camera_crop(crop)
        if cut and crop.is_full_sensor:
            # The camera refused; its own warning says why.
            self.status.showMessage("The camera kept the full image — see app.log")

    def _session_crop(self) -> Crop | None:
        """The image area this session's frames have, for the files (todo U10).

        The crop the camera reports — Cut/Full Image are locked from DARK_CAL
        until FINISHED, so it is the same for both calibrations and the
        measurement. A source that cannot crop (no applied_crop) sends whatever
        it sends: recorded as a full frame of the mask's size. None only
        before any frame has set the mask.
        """
        if self._camera_crop is not None:
            return self._camera_crop
        if self._mask is None:
            return None
        h, w = self._mask.shape
        return Crop(0, 0, w, h, w, h)

    def _apply_camera_crop(self, crop: Crop) -> None:
        """Make everything follow the camera's image area: the frame size
        _on_scos_frame accepts, the image display and its ROI mask (re-emitted
        through roi_changed → _on_roi_changed, so _mask and the processor's
        crop follow), and the Size label."""
        self._camera_crop = crop
        self._frames_wrong_size = 0
        self._reset_frame_timing()      # the camera restarted for the crop
        self.image_widget.set_camera_crop(crop)
        if crop.is_full_sensor:
            self.lbl_size.setText(f"Size : {crop.width}×{crop.height}")
        else:
            self.lbl_size.setText(f"Size : {crop.width}×{crop.height} of "
                                  f"{crop.sensor_width}×{crop.sensor_height}")

    def _on_camera_warning(self, msg: str):
        """Camera-side warning — most often frames lost before reaching the app
        ("Camera: N frame(s) lost", counted from BlockID gaps by FrameClock).

        Now that intake blocks the grab loop under overload, buffer-overflow
        warnings are the *expected* symptom of a slow patch rather than a
        rarity, and a modal dialog per event would freeze the GUI thread —
        exactly what this backpressure work exists to prevent. During a session
        they go to the status bar and app.log only; outside one (parameter
        problems at start-up, where there is no data to lose) the blocking
        dialog is still the right call.
        """
        logger.warning("%s", msg)   # camera messages already name their source
        self.status.showMessage(msg)
        if self._state in (State.DARK_CAL, State.BRIGHT_CAL,
                           State.MEASURING_INIT, State.MEASURING):
            return
        QMessageBox.warning(self, "Camera Warning", msg)

    def _on_camera_error(self, msg: str):
        logger.error("Camera error: %s", msg)
        # pypylon reports "device removed" on GigE timeout even when the camera
        # is physically present — rewrite to avoid confusing the user.
        if "removed" in msg.lower() or "disconnect" in msg.lower():
            display = "Camera connection lost — press Start Video to reconnect."
        else:
            display = f"Camera error: {msg}"
        self.status.showMessage(display)
        self.btn_start_video.setChecked(False)

        # Diagnose trigger-mode failures: the camera times out when no triggers arrive
        if self.chk_trigger.isChecked():
            from arduino_uploader import find_arduino_port
            port = find_arduino_port()
            if port is None:
                QMessageBox.warning(
                    self,
                    "No Frames — Arduino Disconnected",
                    "Frames stopped arriving in external trigger mode, and the "
                    "Arduino is no longer detected on any COM port.\n\n"
                    "→ Check the USB cable to the Arduino.\n"
                    "→ Reconnect the Arduino, then re-enable External Trigger."
                )
            else:
                QMessageBox.warning(
                    self,
                    "No Frames — No Triggers Received",
                    f"Frames stopped arriving in external trigger mode.\n\n"
                    f"Arduino is detected on {port}, but the camera receives "
                    f"no trigger pulses.\n\n"
                    "→ Check the wire from Arduino Pin 7 to Basler Line2.\n"
                    "→ Verify the Arduino is powered and running the sketch."
                )

    def _sync_params_from_camera(self):
        """Read current camera params and populate all GUI controls."""
        try:
            info = self.camera.get_info()
            if info:
                self.spn_exposure.blockSignals(True)
                self.spn_gain.blockSignals(True)
                self.spn_fps.blockSignals(True)
                self.cmb_format.blockSignals(True)
                self.spn_exposure.setValue(info["exposure_us"] / 1000.0)
                self.spn_gain.setValue(info["gain_db"])
                if not self.chk_trigger.isChecked():
                    self.spn_fps.setValue(info["frame_rate"])
                if info.get("pixel_format"):
                    self.cmb_format.setCurrentText(info["pixel_format"])
                self.spn_exposure.blockSignals(False)
                self.spn_gain.blockSignals(False)
                self.spn_fps.blockSignals(False)
                self.cmb_format.blockSignals(False)
                self.status.showMessage(
                    f"{info['model']}  SN:{info['serial']}  "
                    f"{info['width']}×{info['height']}  {info['pixel_format']}"
                )
        except Exception:
            pass

    def _auto_load_folder_calibration(self):
        """Start background calibration load for FolderMockCamera recordings.

        Streams dark TIFFs + main TIFFs in a background thread so the GUI stays
        responsive.  Disables 'Start SCOS' until calibration finishes.

        Calibration order:
          1. Stream dark_dir TIFFs  → dark_mean, dark_var
          2. Stream recording TIFFs → mean_bright → spIm → spVar (computed from scratch)
          Uses smoothingCoefficients.mat as spVar fallback if main_dir fails.
        """
        dark_dir  = self.camera.get_dark_dir()
        smoothing = self.camera.get_calibration_mat()
        # If smoothingCoefficients.mat exists, use it — avoids reading all main
        # TIFFs concurrently with playback, which saturates the disk.
        main_dir  = None if smoothing is not None else self.camera._recording_dir

        info    = self.camera.get_info()
        self.processor.gain_db   = info.get("gain_db",   self.processor.gain_db)
        self.processor.bit_depth = info.get("bit_depth", 10)
        self._pending_mask_mat   = self.camera.get_mask_mat()

        self.btn_start_scos.setEnabled(False)
        self.btn_start_scos.setText("Waiting for calibration…")
        self._calib_label.setText("Calibrating…")

        # 64 for Pylon Viewer's left-justified 10-bit TIFFs, 1 for frames this
        # app saved (FolderMockCamera._pixel_layout).
        self._calib_thread = _CalibrationLoaderThread(
            self.processor, dark_dir, main_dir, smoothing,
            float(info.get("scale", 64.0)), self.spn_window.value(), self,
        )
        self._calib_thread.progress.connect(self._calib_label.setText)
        self._calib_thread.done.connect(self._on_calibration_done)
        self._calib_thread.start()

    def _on_calibration_done(self, success: bool, msg: str):
        """Runs on the GUI thread when _CalibrationLoaderThread finishes."""
        self.btn_start_scos.setText("Start SCOS")
        self.btn_start_scos.setEnabled(True)

        if not success:
            self._calib_label.setText(f"Cal FAILED: {msg}")
            return

        # Load ROI mask from Mask.mat (fast — just reads one small file)
        mask_mat = getattr(self, "_pending_mask_mat", None)
        if mask_mat is not None:
            # Mask.mat is full-sensor and replaces the circle. If the operator
            # cut the image while the calibration was loading, go back to the
            # full sensor first: a full-size totMask against cropped frames
            # would be thrown away for the whole frame (plan pitfall P1), and
            # the new circle need not lie inside the old crop.
            if self.image_widget.is_cut:
                logger.info("Mask.mat replaces the ROI — back to the full image first")
                self._on_cut_requested(False)
            try:
                mat = scipy.io.loadmat(str(mask_mat))
                if "totMask" in mat:
                    self._mask = mat["totMask"].astype(bool)
                    self.processor.set_roi(self._mask)
                if "channels" in mat:
                    ch = mat["channels"][0, 0]
                    # MATLAB's imfindcircles returns centers as [x y], so the
                    # first column is cx. Reading it the other way round put
                    # the circle at (684, 1215) — centred on the bottom edge of
                    # a 1216-row frame — and the mask it generates then
                    # overwrites totMask through the roi_changed signal.
                    # Measured on this recording: the swapped reading agrees
                    # with totMask on 49.4 % of pixels, the correct one on
                    # 99.3 %. Every kappa^2 in a replayed session was computed
                    # over roughly the wrong half of the sensor.
                    cx = float(ch["Centers"][0, 0])
                    cy = float(ch["Centers"][0, 1])
                    r  = float(ch["Radii"][0, 0])
                    self.image_widget.set_roi_circle(cx, cy, r)
            except Exception:
                logger.exception("Could not apply the ROI from %s", mask_mat)

        self._calib_label.setText(f"Cal OK — {msg}")

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def closeEvent(self, event):
        # Closed mid-measurement: end it exactly as Stop SCOS does, while the
        # camera still runs — "turn off the laser", the laser-off check, rBFi
        # and the figure written, then the probe-removal window (user's
        # request, 2026-10-09; before this the window just closed, with the
        # laser on and no rBFi in the file). Contained: closing must finish.
        if self._state in (State.MEASURING_INIT, State.MEASURING):
            try:
                self.btn_start_scos.blockSignals(True)
                self.btn_start_scos.setChecked(False)
                self.btn_start_scos.blockSignals(False)
                self._toggle_scos(False)
            except Exception:
                logger.exception("Stopping the measurement on close failed")
        bright_pending = self._state == State.BRIGHT_CAL
        # Stop calibration thread first so it isn't writing to the processor
        # while the camera thread is also stopped.
        if self._calib_thread and self._calib_thread.isRunning():
            self._calib_thread.wait(5000)
            if self._calib_thread.isRunning():
                self._calib_thread.terminate()
        # Nothing will receive these results any more — no event loop runs
        # after close — so drop the backlog instead of processing it, or on a
        # machine far behind the thread outlives this 2 s wait (todo K5).
        self._scos_worker.stop(discard_queued=True)
        self._scos_worker.wait(2000)
        if self._h5_replay is not None:
            self._h5_replay.stop()
        # A camera keeps its frame-rate setting until it is powered off; the
        # next session must not inherit the dark calibration's maximum (U11, P3).
        if self._state == State.DARK_CAL:
            self._set_dark_max_rate(False)
        self._frame_watch_timer.stop()
        if self._keep_awake_on:
            keep_awake.set_keep_awake(False)
            self._keep_awake_on = False
        self.camera.stop()
        self.camera.close()
        if self._recorder is not None:
            self._recorder.close()
            self._recorder = None
        # Mid-calibration this happens in _discard_session_folder below, before
        # its rename; here for any other way a writer could still be open.
        if self._state not in (State.DARK_CAL, State.BRIGHT_CAL):
            self._close_frame_writer()
        # Closed mid-calibration: the run never reached its measurement, so its
        # folder is handled like any other abandoned run's (todo K2).
        if self._state in (State.DARK_CAL, State.BRIGHT_CAL):
            self._discard_session_folder()
        # Laser on, subject in place. Shown only now that the camera is
        # stopped — earlier, frames arriving during the open window could
        # finish the calibration and start a measurement.
        if bright_pending:
            self._show_probe_removal(safety_dialog.PROBE_CANCELLED)
        # After the recorder: a settings write must never cost a session its data.
        try:
            self._save_config()
        except Exception:
            logger.exception("Saving settings failed")
        event.accept()
