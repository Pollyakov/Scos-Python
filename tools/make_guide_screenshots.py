"""Screenshots for docs/User_Guide.md.

Runs the real MainWindow on the lab's recorded session (playback), with the
dialog stubs from tools/rehearsal.py, at the rig PC's screen size, in the app's
dark theme. Then renders the safety windows and the two calibration prompts.

    venv\\Scripts\\python.exe tools\\make_guide_screenshots.py . docs\\images\\user_guide

Needs the lab recording rehearsal.py uses (DEFAULT_RECORDING). Run it again
after a change to the window's look, so the guide's pictures stay true.
Nothing is kept: the session it records goes to a temporary folder.
"""
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(sys.argv[1]).resolve()
OUT = Path(sys.argv[2]).resolve()
OUT.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tools"))

logging.basicConfig(level=logging.WARNING)
cfg_dir = Path(tempfile.mkdtemp(prefix="scos_shots_cfg_"))
shutil.copy(REPO / "scos_config.json", cfg_dir / "scos_config.json")
os.environ["SCOS_CONFIG_DIR"] = str(cfg_dir)
out_root = Path(tempfile.mkdtemp(prefix="scos_shots_out_"))

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

app = QApplication(sys.argv)
app.setStyle("Fusion")
from preview_safety_windows import _dark_palette  # noqa: E402
app.setPalette(_dark_palette())
import pyqtgraph as pg  # noqa: E402
pg.setConfigOption('background', '#1e1e1e')
pg.setConfigOption('foreground', '#cccccc')

W, H = 1280, 752          # the rig PC's screen


def save(widget, name):
    app.processEvents()
    pix = widget.grab()
    pix.save(str(OUT / name))
    print("saved", name, pix.width(), "x", pix.height())


# ---- 1. the dialogs (real classes, before any stubs) ------------------------
from gui import safety_dialog as s  # noqa: E402

dialogs = [
    (s.LaserSafetyDialog(), "laser_safety.png"),
    (s.DarkLeakDialog(10.0, 3.3), "light_leak.png"),
    (s.DarkNotDarkDialog(114.5, 5.0), "dark_not_dark.png"),
    (s.LaserStillOnDialog(114.5, 11.4), "laser_may_still_be_on.png"),
    (s.ProbeRemovalDialog(s.PROBE_PASSED), "probe_removal_ok.png"),
]
for dlg, name in dialogs:
    dlg.setModal(False)
    dlg.show()
    save(dlg, name)
    dlg.close()

B = QMessageBox.StandardButton
for title, text, name in [
    ("Calibration — Step 1 of 2: Dark Frames",
     "Please turn off the laser.\n\n"
     "Click OK when the laser is off and the measurement area is dark.",
     "prompt_dark.png"),
    ("Calibration — Step 2 of 2: Bright Frames",
     "Please turn on the laser. Keep the subject in the measurement area.\n\n"
     "Click OK when the laser is on. The measurement starts "
     "automatically when this calibration ends.",
     "prompt_bright.png"),
]:
    box = QMessageBox(QMessageBox.Icon.Question, title, text, B.Ok | B.Cancel)
    box.setModal(False)
    box.show()
    save(box, name)
    box.close()

# ---- 2. the main window, on the recorded session ----------------------------
import rehearsal  # noqa: E402
from core.session import State  # noqa: E402
from folder_camera import FolderMockCamera  # noqa: E402
from gui.main_window import MainWindow  # noqa: E402

run = rehearsal.Run()
rehearsal.install_dialog_stubs(run, out_root)

cam = FolderMockCamera(str(rehearsal.DEFAULT_RECORDING))
w = MainWindow(camera=cam)
w.resize(W, H)
w.show()


def pump(ready, timeout_s, label):
    t0 = time.monotonic()
    while not ready():
        if time.monotonic() - t0 > timeout_s:
            raise TimeoutError(label)
        app.processEvents()
        time.sleep(0.01)


def hold(seconds):
    t0 = time.monotonic()
    pump(lambda: time.monotonic() - t0 >= seconds, seconds + 10, "hold")


w.txt_recording_name.setText("subject03_rest")
w.spn_n1.setValue(120)
w.spn_n2.setValue(120)
w.btn_start_video.setChecked(True)
pump(lambda: w.btn_start_scos.isEnabled(), 300, "folder calibration loaded")
hold(2.0)
# The operator drags the divider down to see the picture larger while
# setting the ROI (the graph gets most of the room by default).
splitter = w.image_widget.parentWidget()
orig = splitter.sizes()
total = sum(orig)
splitter.setSizes([int(total * 0.62), total - int(total * 0.62)])
hold(1.0)
w.image_widget.auto_contrast()
w.image_widget.plot.autoRange()
save(w, "main_preview.png")
splitter.setSizes(orig)

w.btn_start_scos.setChecked(True)
pump(lambda: w._state is State.DARK_CAL, 60, "dark cal")
pump(lambda: w._dark_cal_collector is not None
     and w._dark_cal_collector.n_collected >= 40, 120, "some dark frames")
save(w, "main_dark_cal.png")
pump(lambda: w._state is State.MEASURING, 600, "measuring")
pump(lambda: w._last_result_t >= 25, 600, "25 s measured")
save(w, "main_measuring.png")

w.btn_start_scos.setChecked(False)
hold(2.0)
w.btn_start_video.setChecked(False)
app.processEvents()
print("dialogs seen:", run.dialogs)
print("unknown:", run.unknown)
w.close()
shutil.rmtree(out_root, ignore_errors=True)
shutil.rmtree(cfg_dir, ignore_errors=True)
