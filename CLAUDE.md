# CLAUDE.md

## Scientific Priority — Non-Negotiable

**`docs/SCOS_protocol.md` is the absolute source of truth for this project.**
The purpose of SCOS is to measure cerebral blood flow as accurately as possible.
No code change — refactoring, performance optimization, UI improvement, or architectural cleanup — may reduce measurement accuracy or deviate from the protocol.
When in doubt between correctness and convenience, always choose correctness.

## Purpose

SCOS (Speckle Contrast Optical Spectroscopy) — real-time GUI app that acquires frames from a Basler camera, computes speckle contrast (κ²) with noise correction, and plots blood flow (1/κ²) over time. Translated from MATLAB (SCOSvsTime_WithNoiseSubtraction_Ver2.m). Used in the Optical Neuroimaging Lab at Bar-Ilan University.

SCOS measures cerebral blood flow velocity by illuminating tissue with a laser and capturing speckle patterns with a Basler camera. Frame-to-frame intensity fluctuations reveal how fast blood cells are moving.

## Current status

Work is tracked in [`docs/todo.md`](docs/todo.md) — the only task list (fixes from
the first rig session, U1–U11, at the top, then rig-session prep, the backlog, Done). Run modes: `python main.py` (real camera; run
`python check_camera.py` first; it opens with a laser-safety warning that must be confirmed —
`gui/safety_dialog.py`, todo U1; operators start it from the **SCOS desktop icon** — `pythonw.exe`, no console, `app.log` always next to `main.py`, one copy at a time (`scos.lock`), a "Starting SCOS…" sign while it loads, a Python error shows a window, a crash in C code leaves a stack dump in `app.log`; `tools/make_desktop_shortcut.py` once per PC, todo Done item 65; `app.log` is copied into each session folder at its end, item 66), `--mock-folder <recording dir>`, `--mock-tiff <stack>`,
`--mock-h5 <results file>`. Headless whole-session rehearsal with checks:
`python tools/rehearsal.py [--cal-frames 60] [--scenario normal]` — exit code 0 = all passed. It answers every
dialog by its window title — a new hand-built window (`QDialog`) needs an entry in its
`answers` table, or the rehearsal reports it as an unexpected dialog.

**Math validation result (against MATLAB reference, 600 real frames; re-checked 2026-11-10, todo Done item 70):**
- Vika's MATLAB result `LocalStd7x7_corr.mat` (Ver2, 2024-11-01) is rebuilt **exactly** (< 10⁻¹²) by
  `tools/recheck_matlab_reference.py` from her own saved maps and the 600 dark frames.
- Her file differs from today's method in three named ways — spVar/darkVar on the wrong pixels (her
  cut-mask line), her hand-typed G 1.468449 (table: 1.459666), and a fitted ⟨I⟩ instead of the 7×7
  window mean (`docs/SCOS_protocol.md:53`). They partly cancel: the old "raw 0.45 % / corrected 1.2 %"
  was that cancellation, not the app's error.
- With the three updated (answer key `tests/data/LocalStd7x7_corr_updated.mat`, in git; a copy beside
  hers), the app agrees to
  **≤ 3 × 10⁻⁷** (float32 rounding) — raw κ², corrected κ², ⟨I⟩. The slow tests check it at 10⁻⁵.
- **MATLAB itself confirms the key:** Ver2 with the three changes (plus `ReadRecordVarAndMean` ÷ N − 1),
  run in MATLAB R2020b on the recording, equals it to 8 × 10⁻¹⁴ on all 600 frames (2026-11-10).

**Key parameters for THIS lab:**
- Frame size: not fixed — whatever the camera sends: the full sensor (1216 × 1936 on the rig camera, SN 40075248), or, after **Cut Image**, only a rectangle around the ROI circle that the camera itself crops (todo U6, see below)
- Frame rate: ~20 Hz (target)
- Recording duration: up to several hours
- Camera: Basler camera (USB or GigE) via pypylon — the rig camera is USB

## What NOT to do
- Don't add features in the old `processor.py` — write new code in `core/`
- Don't put math in GUI files
- Don't access GUI widgets from camera/processor threads (only via pyqtSignal)
- Don't break the offline reference test once it's set up

## Setup & Run

```bash
# Windows setup — one step: checks Python, makes venv, installs the pinned
# libraries, makes the desktop icon, runs tools/check_install.py (README.md is the
# new user's guide). requirements.txt holds EXACT tested versions — change one only
# after the whole suite passes, slow tests included; pytest is in requirements-dev.txt.
setup.bat

# Run app
python main.py

# Verify camera
python check_camera.py

# Benchmark (no camera needed)
python bench_processor.py
python bench_processor.py --width 2448 --height 2048 --window 7 --duration 30 --bits 12 --fps 50
```

## Testing

```bash
python -m pytest tests/
```

A pre-commit hook runs the **fast** tests (`-m "not slow"`) before each commit; failures block
the commit. The 4 slow offline MATLAB tests run only with the plain command above.

Test-writing gotchas (QApplication import order, blocked modal dialogs, config
isolation) are in [`tests/CLAUDE.md`](tests/CLAUDE.md), which loads when working in `tests/`.

## Architecture

```
Thread 1 (CameraThread/QThread):  pypylon grabs → t_capture from the camera clock (FrameClock)
                                  → emits frame_ready(frame, t_capture)   (every frame)
                                  → emits display_ready(frame)             (≤30 FPS)

  frame_ready ─direct─→ RealtimePipeline.on_frame()   [runs on the CAMERA thread]
                            ↓ bounded blocking queue (20)
              Thread 2+ (worker pool): SCOSProcessor.process()
                            ↓ result_ready (queued)
  frame_ready ─queued─→ Main thread (GUI): _on_scos_frame()  → labels, calibration
                                                                   collectors, raw-frame save
                       _on_scos_result() → PlotWidget.append() / HDF5Recorder.append()
                       display_ready     → _on_display_frame()  → ImageWidget.update_frame()
```

IMPORTANT: κ² processing runs on a worker pool, and frame **intake** runs on the camera
thread — not the GUI thread (merged_worklist task 5). A slow `process()` therefore fills a
bounded queue and back-pressures the grab loop (visible: `overload_detected`, `Dropped: N`,
"Camera: N frame(s) lost" warnings) instead of lagging the GUI. Each frame's timestamp is its
capture time on the **monotonic** scale, so GUI scheduling jitter can never enter `timeVec`.

IMPORTANT: on the real camera `t_capture` is the grab result's **hardware `TimeStamp`**
(start of exposure), converted by `core/frame_clock.py` — but only after that clock has
agreed with the PC clock within 1 % over the first 5 s after Start Video — and again after
**every** restart of grabbing (trigger switch, pixel format, crop; the dark calibration
always makes one); until then, or for good if it never agrees, it is the PC time at
`RetrieveResult()`. Never assume a tick rate: a wrong one stretches the whole `timeVec`.
**A measurement keeps no frame until that check has ended** (todo D10): `RealtimePipeline.on_frame()`
latches t = 0 only once `camera.clock_settled` is True, so `timeVec` does not start on one
clock and continue on the other — after short calibrations the first result can come up to
≈ 5 s later, and `startTime` is the time of t = 0 (rewritten at the end, not the time the
file opened). The window has **no keyboard shortcuts** — the old **V** (toggle trigger) could
restart the camera mid-run and was removed (Done item 54, `tests/test_no_hotkeys.py`). A new frame
source needs `clock_settled` (playback: always True). The same class counts **lost frames from
`BlockID` gaps** — under `GrabStrategy_OneByOne`, `GetNumberOfSkippedImages()` does not
count frames lost to full buffers; a measurement's count starts at its t = 0
(`frames_lost_at_t0`). Which clock was used and how many frames were lost go
into the results file's `metadata` (`time_source`, `frames_lost_camera`,
`frames_dropped_queue`). Rig verification: todo D5.

Still on the GUI thread, by design for now: the dark/bright calibration collectors and the
raw-frame HDF5 write (tasks 14/16). Intake backpressure bounds Qt's queued-connection event
queue only while a measurement is running. During DARK_CAL `_on_scos_frame` drops surplus
dark frames instead (todo U11, below); during BRIGHT_CAL it is unbounded as before.

## Critical Gotchas

IMPORTANT: Exposure in GUI = **milliseconds**. Camera API (pypylon) = **microseconds**. Conversion: `exposure_us = gui_value * 1000`. Getting this wrong silently produces bad data.

IMPORTANT: **G[DU/e] always comes from the measured table**, never from a formula (supervisor's ruling, 2026-09-22). `load_gain_from_table(camera_sn, n_bits, gain_db)` reads `CamerasMeasuredGain.csv` — the same file MATLAB's `LoadG.m` uses — keyed on the camera's **serial number** plus bit depth. A camera that is not in that table cannot be measured with: `MainWindow._prepare_gain()` refuses to start the run and shows "Can't calculate SCOS: CameraSN <> Mono<> was not found in G[DU/e] Calibration file". A camera that *is* in the table but not at the requested gain is fine — G is rescaled in dB from the closest row and the operator is warned.

IMPORTANT: `sat_capacity` must NOT be used for measurements and must NOT be saved with results. The formula `convert_gain(gain_db, bit_depth, sat_capacity)` survives only for the synthetic `--mock-tiff` source (which has no camera and therefore no serial number) and for the offline scripts in `tools/`. On `SCOSProcessor` it is deliberately named `test_mode_sat_capacity` so nothing suggests it belongs in the measurement path.

Known camera parameters:
| Camera | bit_depth | Notes |
|--------|-----------|-------|
| Basler a2A1920-160umPRO (SN 40513592) | 10 | TIFF ×64 (10-bit left-justified in uint16); 1216×1936; in the gain table at Mono10 (16/18/20 dB) and Mono12 (8 dB) |
| Basler a2A1920-160umBAS (SN 40075248, "DAN01") — **the rig camera**, USB | 12 | 1216×1936 sensor (less after Cut Image); in the gain table at Mono12, 8 dB only. USB block IDs start at 0 (Done item 41). First rig session 2026-10-08 |

- ROI mask: boolean ndarray, same shape as frame, generated from circle (cx, cy, r). **Start SCOS refuses without a circle** ("No ROI Set", todo Done item 75): the whole-frame fallback mask is mostly unlit and its near-zero ⟨I⟩² swamps the mean κ². The ROI never crops the frame — only Cut Image does
- Session output (automatic, per Start SCOS) goes to `<Recording name>_<YYYYMMDD_HHMMSS>/` (`scos_<timestamp>/` if the name is left empty): `rBFi_resultsAndParameters.h5` (the protocol's name, `core.recorder.RESULTS_FILENAME`; sessions before 2026-10-11 have `rBfi_results.h5`) (`startTime`, `timeVec`, `rBFi`, `Intensity`, `Params`, plus `k2_raw`/`k2_corr`/`bfi` and a `metadata` group — camera SN, G source, `camera_black_level` (the camera's `BlackLevel`, read back, never written; the rig camera reported 100 on 2026-10-19 (stored in UserSet1, its power-on set — confirmed by replug on 2026-10-19); in playback the `BL…DU` of the recording's folder name, absent if it has none), `time_source`, lost/dropped frame counts, `normalization_type`, and a `crop` subgroup — the camera's image area: `OffsetX`, `OffsetY`, `Width`, `Height`, `SensorWidth`, `SensorHeight`, todo U10), `Calibration.h5` (`dark` + `bright` groups, each with the same `crop` subgroup and `camera_black_level` attribute) and `rBfi_fig.png` (rBFi above ⟨I⟩ plus a parameters box, drawn from the results file by `core/results_figure.py`) and a copy of `app.log`, made after the probe-removal window (todo Done item 66); with **Save Frames** ticked also `Frames/` (below) and `metadata` `frames_folder` / `frames_saved_<phase>` / `frames_not_saved_<phase>`
- Trigger mode "On" = hardware trigger on Line2; "Off" = internal frame rate
- When changing pixel format or trigger mode, camera must stop and restart grabbing
- Default camera params: Mono12, 8ms exposure, 20 Hz frame rate, gain 8 dB
- Settings: `scos_config.json` is the **committed defaults and is never written by the app**; the operator's last-used settings go to the gitignored `scos_config.local.json` on close (`MainWindow._save_config()`), real camera only (`CameraThread.persists_settings`). Delete it to reset. Tests are redirected to a private copy by `tests/conftest.py` (`SCOS_CONFIG_DIR`).

IMPORTANT: a corrected κ² that is ≤ 0 yields no BFi at all, and if *every* frame is like that the measurement can never leave `MEASURING_INIT`. `MainWindow._abort_on_invalid_k2()` catches this and stops the run with an error naming the likely cause — a dark calibration taken with light on the sensor. Before it existed the app sat silently on an empty plot and wrote an all-NaN results file. Fixed for `--mock-folder` playback on 2026-09-28; see the next note.

IMPORTANT: **calibration frames are discarded until the camera's backlog is gone.**
The dark/bright collectors run on the GUI thread behind a queued connection, so when the
camera outruns that handler a backlog builds in Qt's event queue — from tens to over a
thousand frames, depending on the calibration length and the PC's speed (measurements in
todo D8). Every one of them was captured *before* the operator clicked OK on the
laser prompt, so without this the bright calibration is built from laser-off frames.
`MainWindow._flush_stale_frames()` is called after each prompt and drops the difference
between what the camera has emitted (`camera.frames_emitted` — kept by all three camera
classes, bumped once per frame just before `frame_ready`) and
what this window has received. Any new frame source must keep that counter.

Scope of those measurements: they were taken in **headless** runs where the laser prompt
returns instantly. A real modal dialog runs a nested event loop that keeps delivering
queued frames while nobody is collecting them, so on the rig the backlog at the moment OK
is clicked is much smaller — measured on the rig on 2026-10-08 (full 1216×1936 frames at
20 Hz, about half the per-second GUI work of the 2.4 Mpx 40 Hz playback): "Flushing 2"
and "Flushing 3" frames after the laser prompts. The flush is cheap insurance, not a
measured rig problem. What *is* measured on both is that a backlog builds
during the collection itself.

IMPORTANT: in `--mock-folder` playback there is no laser to switch off, so
`FolderMockCamera.set_playback_source("dark")` plays the `_dark` folder for the duration of
`DARK_CAL` instead. The bright calibration comes from the main recording, subject in
place — which is correct: **the bright calibration is taken with the subject in the
measurement area** (user's instruction, 2026-10-08), and MATLAB's `smoothingCoefficients.mat`
was made from the same frames. With 600 bright frames a playback session matches
(κ²_corr 0.0083, measured 2026-10-08, vs 0.00833, the mean of the updated answer key's
600-frame column — her 2024 file's 0.00838 is off by three partly cancelling differences, see
Math validation above; `spVar` 0.513 vs her 0.528 in `totMask` — hers is from 500 frames, not
600, with the same dark mean). The older claim that playback lands well below MATLAB
because "`spVar` is 2.3× too large from the subject" was wrong: its reference figure, 0.0105,
is not the recording's mean — its origin is not traced: no variable in `LocalStd7x7_corr.mat` or `smoothingCoefficients.mat` averages 0.0105, though single frames reach it (MATLAB's κ²_corr pulses between 0.004 and 0.013). With 60 bright frames κ²_corr *is* lower (≈ 0.0070–0.0076): the leftover noise in
an average of N frames is counted as `spVar` (open question 17). `tests/test_dark_cal_offline.py`
/ `test_bright_cal_offline.py` remain the accuracy check. Also note `MainWindow._to_du()`: the Pylon-Viewer TIFFs store 10-bit data
left-justified in uint16, so a frame must be divided by `processor.scale` before any
calibration array is built from it.

IMPORTANT: `Mask.mat`'s `channels.Centers` is **[x y]**, as MATLAB's `imfindcircles`
returns it. Reading it as [y x] — which the code did until 2026-09-28 — placed the ROI
circle at (684, 1215) on a 1216-row frame, centred on the bottom edge. The mask that
circle generates then replaces `totMask` through the `roi_changed` signal, so every κ² in
a replayed session was computed over roughly the wrong half of the sensor. Measured on the
lab recording: the swapped reading agrees with `totMask` on 49.4 % of pixels, the correct
one on 99.3 %. Real-camera sessions are unaffected — there is no `Mask.mat` and the
operator sets the ROI in the GUI.

IMPORTANT: **"Cut Image" crops on the camera itself** (todo U6, `docs/Plan_U6_Camera_Crop.md`).
The camera then sends only the ROI circle plus `core.crop.CROP_MARGIN_PX` (26 px) on every
side, rounded to the camera's own steps — for the display, both calibrations and the
measurement alike. Rules that keep it accurate:
- Everything follows the crop the camera **reports** (`applied_crop`, read back after
  applying it), never the one asked for — the camera may round it, or refuse it and fall back
  to the full sensor (`MainWindow._apply_camera_crop()`).
- The ROI circle stays in **sensor** coordinates; the mask is built for the crop with
  `core.crop.circle_mask(shape, circle, offset)`. `Params.ROI` is therefore the same in a cut
  and an uncut session; the crop itself is in `metadata/crop` and in `Calibration.h5`'s
  `dark/crop` and `bright/crop` (todo U10, `MainWindow._session_crop()`).
- Frames of the previous size still queued after Cut/Full are **skipped**
  (`_on_scos_frame`, one "Skipped N frame(s)" log line) — before this the mask was reset to
  the whole frame, silently throwing the ROI away.
- Cut/Full Image and the ROI are **locked from DARK_CAL until FINISHED**, so the calibrations
  and the measurement always share one crop. Every camera restart (trigger switch, pixel
  format) re-applies the stored crop (`camera.py` `_apply_roi()`).
- `CROP_MARGIN_PX` = 51 // 2 + 1, from the largest Window Size; `tests/test_crop.py` fails if
  `spn_window`'s maximum is raised without it.
- A new frame source must provide `set_roi()` / `clear_roi()` / `applied_crop` /
  `sensor_size()` / `camera_steps()`, as `camera.py`, `folder_camera.py` and
  `mock_camera.py` do (the playback sources crop with `core.crop.PlaybackCrop`).
Measured: κ² with and without the crop is identical over the same ROI
(`tests/test_crop_accuracy_offline.py`, slow); `tools/rehearsal.py --cut` rehearses a whole
cut session.

IMPORTANT: **the dark calibration runs at the camera's maximum frame rate** (todo U11, Vika
2026-10-08; `docs/Plan_U11_Dark_Cal_Max_Rate.md`). `_start_dark_cal()` switches the camera's
frame-rate limit off (`camera.set_max_frame_rate(True)` → `AcquisitionFrameRateEnable =
False`); exposure, gain, pixel format and crop are not touched and are read back into `app.log`.
Rules that keep it safe:
- **Every way out of DARK_CAL puts the set rate back** — `_finish_dark_cal()` first thing,
  `_abandon_calibration()` under `dark_pending` alone, `closeEvent` — and **before** the
  external trigger is switched back on: with the trigger On, `_apply_params()` writes no
  frame-rate setting, so a late restore would leave a triggered measurement without its
  limit. `set_max_frame_rate(False)` writes the limit *and* the rate, in any trigger mode,
  grabbing or not (a camera keeps the setting until it is powered off). If that write fails,
  `_finish_dark_cal` stops the run ("Frame Rate Not Restored") rather than measure at the
  wrong rate.
- On the full sensor the camera (~76 fps, USB-limited) outruns the GUI thread (~58 fps), so
  `_on_scos_frame` drops dark frames while more than `_DARK_MAX_BACKLOG` (3) wait — before
  the statistics and `_to_du` — counted from the smallest backlog seen, so an offset between
  the two frame counters can never stall the calibration. The collector still gets N1.
- `Calibration.h5` `dark` attributes `duration_s` and `camera_frame_rate_hz` (the latter only
  when the camera reports a rate; the pylon emulator does not — never guessed).
- Playback's "maximum" is `core.crop.playback_max_rate()` (1 / exposure, capped at 360 MB/s).
  In playback it does not make the dark calibration faster — the GUI thread is the limit.
- A new frame source must provide `set_max_frame_rate(enabled)`.
- That the maximum rate gives the same dark calibration was **already checked by Vika** — no
  rig A/B test is needed (user, 2026-10-20). Rig timings 2026-10-19: 4.8 s cut, 11.9 s full.

IMPORTANT: **the dark calibration stops the run when the camera is not dark** (rig
2026-10-22: OK clicked with the laser on; user's decision 2026-10-26, todo Done item 61,
`core/dark_light.py`). Light = ROI mean in DU minus the camera's `black_level` (none →
skipped, recorded in `Calibration.h5` `dark/light_check`, never guessed). Limit: a 90 % drop
from the live picture's ⟨I⟩ (last 2 s of PREVIEW, read **before** the laser prompt opens —
the prompt keeps delivering frames), at least 2 DU; no reference → 5 DU. Each of the first
dark frames is judged **on its own** (the Arduino keeps flashing the laser while the camera
runs untriggered, so only some frames are lit), frames captured before OK are ignored, and the
finished `dark_mean` is checked before anything is written. Failure: `_abandon_calibration()`
first, then the red "Dark Calibration Stopped — Light on the Camera" window.
**Light above the limit is a stop only for the laser or a flickering leak** (Vika's answer to
`docs/open_questions.md` 21, 2026-10-28; `docs/Plan_Q21_Steady_Leak.md`): the laser = light at
≥ 50 % of the live picture (a first frame that high stops at once); flicker = the per-frame ROI
light's variance, less pixel noise, would move κ²_corr by > 1 × 10⁻⁵ (σ_f² / (reference − light)²).
A **steady leak** opens the amber "Light Leak During the Dark Calibration" window — **Stop** is the
default; Continue writes `light_check = "steady leak - operator continued"` into `Calibration.h5`
and (as `dark_light_check…`) the results file's `metadata`. No live picture → still a stop.
Room light flickers with the mains, so a leak around the probe will usually stop the run (the
2026-10-19 leak would have). Frames arriving behind the amber window are dropped
(`_dark_light_deciding`). Rig check: `rig_checklist.md` R10.

IMPORTANT: **the bright calibration counts only lit frames** (rig 2026-12-02: OK clicked before
the laser was on, 56 of 600 bright frames dark, κ²_corr +32 %; user's decision 2026-12-07,
`core/bright_light.py`). Zero = the dark calibration's ROI mean (no black level needed); reference
= the live picture's ⟨I⟩ read before the laser-off prompt (`_live_light_du`) minus that zero; lit
= ≥ 50 % of it. Only the frames **before the first lit one** are skipped (not counted, not saved);
after it every frame counts — never pick frames out of a lit series (bias); one under the limit is
counted and reported (`frames_unlit_after_start`). No lit frame within 30 s of the first frame →
`_abandon_calibration()` first, then the red "Bright Calibration Stopped — No Laser Light". No
reference → every frame counted, recorded as skipped. `Calibration.h5` `bright` attributes and
the results' `metadata` (`bright_…`) keep it. A session saved before this:
`tools/recompute_lit_bright.py "<session>"` writes corrected copies into
`<session>/recomputed_lit_bright/` after three controls (all bright frames → the stored spIm/spVar;
the stored spVar → the stored k2_corr; the stored bfi → the stored constant); the 2026-12-02
session `scos_20261202_161335` is recomputed (κ²_corr 0.001285 → 0.000970). Rehearsal:
`--scenario late_laser`. Rig check: `rig_checklist.md` R12.

IMPORTANT: **the PC is kept awake from DARK_CAL until the run ends** (rig 2026-12-02: a laptop on
battery slept 84 s mid-measurement; `core/keep_awake.py`, `SetThreadExecutionState` with
system + display + continuous). `_set_state()` → `_update_keep_awake()` turns it on for
`_RUN_STATES` and off for every other state, so every way out releases it; `closeEvent` too. The
request belongs to the calling thread — GUI thread only. A closed lid still sleeps. Separately,
`_watch_frames()` (1 s timer) opens the non-modal "No Frames from the Camera" when no frame came
for max(3 s, 5 frame periods) in DARK_CAL / BRIGHT_CAL / MEASURING_INIT / MEASURING, and
`_note_frame_arrival()` reports a gap when frames return — measured between **capture times**,
so a busy GUI thread is no gap, and a sleep the timer never saw is still reported. Both start
over in `_reset_frame_timing()`.

IMPORTANT: **Save Frames saves every frame the math used, in the layout Vika's MATLAB script
reads unchanged** (`docs/Plan_Frame_Saving.md`, `core/frame_writer.py`). `<session>/Frames/`
holds `expT8ms_Gain8dB_FR20Hz_BL100DU/` (measurement, from t = 0, handed over on the camera
thread by the pipeline's `frame_sink`), `…_dark/` and `…_bright/` (exactly the frames the
collectors took — never the skipped dark ones) and `frame_times.csv` (each file's capture
time and `timeVec` value). One uncompressed 16-bit TIFF per frame, as the camera sent it,
named `Basler_<model>__<SN>__<index>.tiff`. Rules found in her code that keep it right:
- **`BL` in the folder name must be the real black level** — her `FitMeanIm` subtracts it
  from the frames; with BL0 instead of BL100 her κ²_raw came out ≈ 2800 (2026-10-21).
- Her script **sorts frames by file modification time**, so each file's time is set to its
  capture time; the index has six digits so the alphabetical order is the same.
- 16-bit TIFFs are read as Mono12 — Mono10 frames would get the wrong G (warned in `app.log`).
- Windows' 260-character path limit: no timestamp in the file names, and `FrameWriter`
  refuses (dialog "Cannot Save Frames") when even those paths would be too long.
- The frames still inside the pipeline at Stop SCOS are saved but get no result (their
  results arrive after FINISHED). On the rig the laser-off prompt lets them finish (tail 1 on
  2026-10-22); headless the tail can be the whole pipeline, `max_frames_held` (20 + 2 ×
  workers + 2). The checks allow that, at the end only; a gap mid-run must be a dropped frame
  (todo Done item 62).
- The writer has its own thread and a 40-frame queue; a full queue skips and counts, never
  waits. Start SCOS checks the free space first (`core/disk_space.py`: estimate × 1.2 +
  5 GB; "unlimited" = 4 h) and a measurement stops cleanly below 2 GB (checked every 30 s).
- Playback replays a saved session: settings from the folder name, the pixel scale from
  the frames (`FolderMockCamera._pixel_layout`: ×64 Pylon 10-bit, ×16, or ×1 as saved).
Checked 2026-10-21: `tools/rehearsal.py --save-frames`; her script on a saved session —
same 1250 frames in the same order, raw κ² within 0.05 %; the app's own rerun bit-identical
(`tools/compare_with_matlab.py`). Rig check: `rig_checklist.md` R8 — passed 2026-10-22; check any
saved session with `tools/check_saved_frames.py "<session>"` before it goes to Vika.

IMPORTANT: **External Trigger restored ticked at launch sends the Arduino program then**
(`_upload_arduino_at_launch()`, real camera only — rig 2026-10-22: an old program gave 10 Hz
while the file said 20 Hz). While a program is on its way (`_arduino_pending()`), Start Video
runs the camera untriggered and Start SCOS is refused ("Arduino Not Ready"). Separately,
`_check_frame_timing()` compares the median capture interval over 3 s with the Frame Rate
field (5 %) and opens a non-modal "Frame Rate Mismatch" window — once per cause, never over a
modal dialog; not in DARK_CAL, playback, or while a program is pending; it starts over (ignoring frames captured before then + 1 s) on
every state change and anything that changes the camera's pace. Anything new that restarts
the camera or changes its rate must call `_reset_frame_timing()`. Todo Done item 60.

IMPORTANT: the opening dialogs follow `docs/SCOS_protocol.md:11-17` and their order is
part of the protocol, not a UI preference: G[DU/e] from the table, then the output folder
(created there and then, named from the **Recording name** field plus a timestamp), and
only then "Please turn off the laser". Anything that needs the keyboard happens before the
room goes dark. `tests/test_recording_name.py` asserts the order by recording which dialog
opens first — don't reorder them to make a code path tidier.

## Future Protocol Design

The full target measurement protocol (multi-phase calibration with dark + bright frames, ROI shrink, `var_bright` noise term, rBFi normalization, recording-length limits, etc.) is documented in [docs/SCOS_protocol.md](docs/SCOS_protocol.md). The current code implements only a subset — assume features described there are NOT yet present unless this CLAUDE.md says otherwise.

## Code Style

- Python 3.11+, type hints on public functions
- PyQt6 signals/slots for thread communication — never access GUI from camera thread
- NumPy vectorized operations preferred over Python loops for image processing
- Use `np.float64` for all intermediate SCOS calculations to avoid precision loss — **one
  measured exception:** `SCOSProcessor.process()` / `local_variance()` stay float32 (≈ 2×
  faster; κ² differs from float64 by 5 × 10⁻⁸ relative on the lab recording; user's decision
  2026-10-20, todo A4). Calibrations stay float64 — except spVar, which goes through the same
  float32 `local_variance()`: at the rig's ≈ 235 DU a pixel's variance is off by up to 0.6 %, but
  κ²_corr moves by < 1 × 10⁻⁶ relative (measured 2026-12-07 on `scos_20261202_161335`, both in
  `process()` and via spVar), so it stays.

## Delegation Policy

Each subagent spawn is its own conversation and costs tokens — be deliberate.

- **Single-file reads, single-symbol greps, "where is X" lookups** → use Read/Grep/Glob directly. Do **not** spawn the Task tool for these.
- **Simple multi-step searches** (e.g. "find all callers of convert_gain across the repo") → prefer the project-local **quick-search** subagent (`.claude/agents/quick-search.md`, pinned to Haiku, read-only). It is cheaper than `general-purpose`.
- **Slightly broader read-only exploration** → use the built-in **Explore** agent.
- **Reserve `general-purpose` and `Plan`** for genuinely multi-file, open-ended, or design-level work — e.g. wiring a new calibration phase from `docs/SCOS_protocol.md`, refactoring the camera/processor threading model, or auditing for race conditions.

If you catch yourself reaching for `Task` to answer a question that could be one Grep call, stop and just do the Grep call.

## Compaction Instructions

When compacting, preserve: list of modified files, current task, any test results or error messages, and the threading model (which thread does what).
