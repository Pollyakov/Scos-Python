"""
tools/recompute_lit_bright.py — a saved session recomputed with a bright
calibration of lit frames only (rig 2026-12-02: the first 56 of 600 bright
frames were dark). The session is written with the app's own writers and its
κ² computed with SCOSProcessor, the bright calibration from *all* bright
frames, as the app did before the light check. The tool must skip the dark
ones, pass its three controls, write the corrected copies into their own
folder and never touch the originals — and write nothing when a control fails.
"""

import hashlib
import os
import sys
import time

import h5py
import numpy as np
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.frame_writer import FRAMES_DIRNAME, FrameWriter, frames_folder_name
from core.recorder import (CALIBRATION_FILENAME, RESULTS_FILENAME, HDF5Recorder,
                           write_calibration)
from core.session import (BrightCalCollector, NORM_METHOD_PERCENTILE,
                          normalization_constant)
from processor import SCOSProcessor, shrink_mask_for_window
from tools import recompute_lit_bright as tool

SN, MODEL = "40075248", "a2A1920-160umBAS"      # in the gain table at Mono12, 8 dB
SHAPE, WINDOW, N_CAL, N_MEAS, N_DARK_START = (40, 44), 7, 12, 10, 3
PARAMS = {"exposureTime": 8.0, "gain": 8.0, "frameRate": 20.0, "windowSize": WINDOW,
          "ROI": np.array([22.0, 20.0, 15.0]), "bitDepth": 12}
NAME = frames_folder_name(8.0, 8.0, 20.0, 100.0)


def _circle():
    yy, xx = np.mgrid[:SHAPE[0], :SHAPE[1]]
    return (xx - 22) ** 2 + (yy - 20) ** 2 <= 15 ** 2


def _processor(mean_dark, var_dark, sp_var, mask):
    p = SCOSProcessor(window_size=WINDOW, gain_db=8.0, bit_depth=12, camera_sn=SN)
    p.dark_mean = mean_dark.astype(np.float32).astype(np.float64)
    p.dark_var = var_dark.astype(np.float32).astype(np.float64)
    p.bright_var = sp_var.astype(np.float32).astype(np.float64)
    p.set_roi(shrink_mask_for_window(mask, WINDOW))
    return p


def _session(folder):
    """A Save Frames session whose bright calibration starts with
    N_DARK_START dark frames, all counted."""
    rng = np.random.default_rng(7)
    frame = lambda level: rng.integers(level - 60, level + 60, SHAPE).astype(np.uint16)
    writer = FrameWriter(folder / FRAMES_DIRNAME, NAME, MODEL, SN)
    t0 = time.monotonic()
    dark = [frame(100) for _ in range(N_CAL)]
    bright = [frame(100) for _ in range(N_DARK_START)] + \
             [frame(600) for _ in range(N_CAL - N_DARK_START)]
    meas = [frame(600) for _ in range(N_MEAS)]
    for i, a in enumerate(dark):
        writer.put("dark", a, t0 + 0.01 * i)
    for i, a in enumerate(bright):
        writer.put("bright", a, t0 + 1 + 0.05 * i)
    for i, a in enumerate(meas):
        writer.put("measurement", a, t0 + 2 + 0.05 * i, 0.05 * i)
    writer.close()

    mask = _circle()
    mean_dark = np.mean(dark, axis=0)
    var_dark = np.full(SHAPE, 2.0)
    col = BrightCalCollector(N_CAL, WINDOW)
    for a in bright:
        col.add_frame(a)
    sp_im, sp_var = col.result(dark_mean=mean_dark.astype(np.float32).astype(np.float64))
    write_calibration(folder / CALIBRATION_FILENAME, "dark",
                      {"mean_dark": mean_dark.astype(np.float32),
                       "var_dark": var_dark.astype(np.float32), "mask": mask},
                      {"n_frames": N_CAL, "window_size": WINDOW})
    write_calibration(folder / CALIBRATION_FILENAME, "bright",
                      {"spIm": sp_im.astype(np.float32), "spVar": sp_var.astype(np.float32)},
                      {"n_frames": N_CAL, "window_size": WINDOW})

    proc = _processor(mean_dark, var_dark, sp_var, mask)
    meta = {"camera_sn": SN, "camera_black_level": 100.0,
            "gain_du_per_e": proc.resolve_gain(), "frames_dropped_queue": 0,
            "dark_light_check_reference_du": 500.0,      # live picture 600 DU
            "normalization_type": "Pulsation lower level"}
    rec = HDF5Recorder(folder / RESULTS_FILENAME, meta, dict(PARAMS))
    bfi = []
    for i, a in enumerate(meas):
        raw, corr, mean_i = proc.process(a, None)
        rec.append(0.05 * i, raw, corr, mean_i)
        bfi.append(1.0 / corr)
    rec.set_metadata(frames_folder=f"{FRAMES_DIRNAME}/{NAME}",
                     frames_saved_dark=N_CAL, frames_saved_bright=N_CAL,
                     frames_saved_measurement=N_MEAS)
    rec.write_rbfi(normalization_constant(bfi, NORM_METHOD_PERCENTILE),
                   NORM_METHOD_PERCENTILE, 5.0)
    rec.close()
    return mean_dark, var_dark, meas, bright, mask


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_dark_start_skipped_and_written_beside_the_original(tmp_path, capsys):
    mean_dark, var_dark, meas, bright, mask = _session(tmp_path)
    before = {n: _digest(tmp_path / n) for n in (RESULTS_FILENAME, CALIBRATION_FILENAME)}
    assert tool.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.count("OK      control") == 3, out
    assert f"{N_DARK_START} dark at the start skipped" in out
    # The originals are untouched.
    assert {n: _digest(tmp_path / n) for n in before} == before

    new = tmp_path / tool.OUT_DIRNAME
    with h5py.File(new / CALIBRATION_FILENAME, "r") as f:
        a = dict(f["bright"].attrs)
        sp_var_lit = f["bright/spVar"][:]
        assert a["n_frames"] == N_CAL - N_DARK_START
        assert a["frames_skipped_unlit"] == N_DARK_START
    # The new spVar is the lit frames' — as the app now collects them.
    col = BrightCalCollector(N_CAL, WINDOW)
    for b in bright[N_DARK_START:]:
        col.add_frame(b)
    _, expected = col.result(dark_mean=mean_dark.astype(np.float32).astype(np.float64))
    assert np.allclose(sp_var_lit, expected, rtol=1e-6)

    proc = _processor(mean_dark, var_dark, expected, mask)
    k2 = np.array([proc.process(a, None)[1] for a in meas])
    with h5py.File(new / RESULTS_FILENAME, "r") as f:
        assert np.allclose(f["k2_corr"][:], k2, rtol=1e-6)
        assert np.allclose(f["bfi"][:], 1.0 / k2, rtol=1e-6)
        const = f["Params"].attrs["normalizationConstant"]
        assert const == pytest.approx(normalization_constant(1.0 / k2, NORM_METHOD_PERCENTILE))
        assert np.allclose(f["rBFi"][:], (1.0 / k2) / const)
        meta = dict(f["metadata"].attrs)
    assert "lit frames only" in meta["recomputed"]
    assert meta["bright_frames_skipped_unlit"] == N_DARK_START
    assert (new / tool.FIGURE_FILENAME).exists()


def test_a_failed_control_writes_nothing(tmp_path, capsys):
    _session(tmp_path)
    with h5py.File(tmp_path / RESULTS_FILENAME, "a") as f:
        f["k2_corr"][0] *= 1.01              # not what these frames give
    assert tool.main([str(tmp_path)]) == 1
    assert "NOT OK  control 2" in capsys.readouterr().out
    assert not (tmp_path / tool.OUT_DIRNAME).exists()


def test_never_overwrites_an_earlier_recompute(tmp_path, capsys):
    _session(tmp_path)
    assert tool.main([str(tmp_path)]) == 0
    assert tool.main([str(tmp_path)]) == 1
    assert "exists already" in capsys.readouterr().out
