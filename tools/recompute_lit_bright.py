"""
Recompute a saved session with a bright calibration of lit frames only.

Rig, 2026-12-02 (session scos_20261202_161335): OK was clicked at "Please turn
on the laser" before the laser was on, and the first 56 of 600 bright frames
were dark. They went into spIm and spVar, and κ²_corr came out about 31 % too
high. The app now skips such frames (core/bright_light.py); this tool applies
the same rule to a session saved with Save Frames before that, and writes the
corrected results next to the original — the user's decision, 2026-12-07.

Everything is the app's own code: the lit rule (core/bright_light.py), the
bright calibration (BrightCalCollector), κ² (SCOSProcessor, set up as
tools/check_saved_frames.py sets it up) and the normalization
(core.session.normalization_constant / choose_norm_method). Before the lit
result is trusted, three controls must pass, with the session's own frames:
  1. all bright frames → spIm and spVar as in Calibration.h5;
  2. the original spVar → k2_corr as in the results file;
  3. the original bfi → the normalization constant in Params.
If one fails, nothing is written.

The live picture's reference is the one the dark light check recorded
(metadata dark_light_check_reference_du + camera_black_level); --live-du gives
it by hand (the live ⟨I⟩ in DU, black level included) for sessions without it.

Output — the original files are never touched: a folder `recomputed_lit_bright`
in the session folder, with the protocol's file names —
  rBFi_resultsAndParameters.h5  a copy with k2_corr, bfi, rBFi and the
                                normalization constant replaced; metadata
                                says what was recomputed;
  Calibration.h5                a copy with bright spIm, spVar, n_frames
                                replaced, and the light-check record;
  rBfi_fig.png                  drawn from the new results.
k2_raw, Intensity and timeVec do not depend on the bright calibration and
are unchanged.

Usage:
    venv\\Scripts\\python.exe tools/recompute_lit_bright.py "<session folder>"
"""

from __future__ import annotations

import argparse
import csv
import shutil
import sys
from pathlib import Path

import h5py
import numpy as np
import tifffile

_REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO))

from core import bright_light                                     # noqa: E402
from core.frame_writer import FRAME_TIMES_FILENAME, FRAMES_DIRNAME  # noqa: E402
from core.recorder import CALIBRATION_FILENAME, RESULTS_FILENAME  # noqa: E402
from core.results_figure import save_results_figure               # noqa: E402
from core.session import (BrightCalCollector, choose_norm_method,  # noqa: E402
                          normalization_constant)
from folder_camera import FolderMockCamera                        # noqa: E402
from processor import SCOSProcessor, shrink_mask_for_window       # noqa: E402

OUT_DIRNAME = "recomputed_lit_bright"
FIGURE_FILENAME = "rBfi_fig.png"
# Calibration.h5 keeps its arrays as float32.
CAL_TOLERANCE_REL = 1e-5
# spVar comes from processor.local_variance(), which works in float32 as
# mean(x²) − mean(x)². At the rig's spIm (≈ 235 DU) that subtraction loses
# digits: the stored float32 dark mean moves its rounding by a few float32
# steps of spIm², up to 0.6 % of a pixel's spVar on 2026-12-02 (2.2 × 1.2e-7 ×
# spIm²). The same code, not a different frame — so spVar is judged against
# that rounding: a few float32 steps of the local spIm².
SPVAR_ROUNDING = 8 * 1.2e-7
# The same code on the same frames (tools/check_saved_frames.py's limit).
RERUN_TOLERANCE = 1e-6
NORM_TOLERANCE_REL = 1e-9
PULSATION_TYPE = "Pulsation lower level"


def _bright_files(folder: Path, meta: dict) -> list[Path]:
    main = folder / str(meta["frames_folder"])
    return sorted((main.parent / f"{main.name}_bright").glob("*.tiff"))


def _matched_measurement(folder: Path, t: np.ndarray) -> list[tuple[Path, int]]:
    """(file, index into timeVec) of every measurement frame with a result."""
    with open(folder / FRAMES_DIRNAME / FRAME_TIMES_FILENAME, newline="") as fh:
        rows = [r for r in csv.DictReader(fh) if r["phase"] == "measurement"]
    index = {round(float(v), 6): i for i, v in enumerate(t)}
    out = []
    for r in rows:
        if r["timeVec_s"] and round(float(r["timeVec_s"]), 6) in index:
            out.append((folder / FRAMES_DIRNAME / r["file"],
                        index[round(float(r["timeVec_s"]), 6)]))
    return out


def _norm(t: np.ndarray, bfi: np.ndarray, window_s: float, method: str) -> float:
    """The constant as MainWindow._on_scos_result builds it: every finite BFi
    from the start up to and including the first one at t ≥ the window."""
    buf = []
    for ti, b in zip(t, bfi):
        if np.isfinite(b):
            buf.append(b)
            if ti >= window_s:
                break
    return normalization_constant(buf, method)


def _rel(a, b) -> float:
    a, b = np.asarray(a, np.float64), np.asarray(b, np.float64)
    return float(np.nanmax(np.abs(a - b) / np.maximum(np.abs(b), 1e-300)))


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("folder", type=Path, help="the session folder")
    ap.add_argument("--live-du", type=float, default=None,
                    help="live picture ⟨I⟩ in DU, black level included "
                         "(default: from the results file's metadata)")
    args = ap.parse_args(argv)
    folder: Path = args.folder

    with h5py.File(folder / RESULTS_FILENAME, "r") as f:
        meta = dict(f["metadata"].attrs)
        params = dict(f["Params"].attrs)
        t = f["timeVec"][:].ravel()
        k2_corr_file = f["k2_corr"][:].ravel()
        bfi_file = f["bfi"][:].ravel()
    with h5py.File(folder / CALIBRATION_FILENAME, "r") as f:
        mean_dark = f["dark/mean_dark"][:].astype(np.float64)
        var_dark = f["dark/var_dark"][:].astype(np.float64)
        mask = f["dark/mask"][:].astype(bool)
        sp_im_file = f["bright/spIm"][:]
        sp_var_file = f["bright/spVar"][:]
        n_bright_file = int(f["bright"].attrs["n_frames"])

    window = int(params["windowSize"])
    files = _bright_files(folder, meta)
    if len(files) != n_bright_file:
        print(f"NOT OK  {len(files)} bright files, Calibration.h5 used {n_bright_file}")
        return 1
    scale = FolderMockCamera._pixel_layout(tifffile.imread(files[0]))[1]

    # The lit rule, exactly as the app applies it.
    if args.live_du is not None:
        live = args.live_du
    elif "dark_light_check_reference_du" in meta and "camera_black_level" in meta:
        live = float(meta["dark_light_check_reference_du"]) + float(meta["camera_black_level"])
    else:
        print("NOT OK  no live-picture reference in the results file — give --live-du")
        return 1
    zero = bright_light.roi_mean(mean_dark, mask)
    reference = live - zero
    skipper = bright_light.LeadingDarkSkipper(bright_light.lit_limit(reference))
    print(f"Session    {folder.name}")
    print(f"Live       {live:.1f} DU; dark zero {zero:.2f} DU → reference "
          f"{reference:.1f} DU, a lit frame ≥ {skipper.limit:.1f} DU")

    every = BrightCalCollector(len(files), window)
    lit = BrightCalCollector(len(files), window)
    lights = []
    for fp in files:
        du = tifffile.imread(fp).astype(np.float64) / scale
        every.add_frame(du)
        light = bright_light.roi_mean(du, mask) - zero
        lights.append(light)
        if skipper.count(light):
            lit.add_frame(du)
    print(f"Bright     {len(files)} frames: {skipper.skipped} dark at the start skipped "
          f"(at most {max(lights[:skipper.skipped], default=float('nan')):.2f} DU), "
          f"{lit.n_collected} counted (at least "
          f"{min(lights[skipper.skipped:], default=float('nan')):.1f} DU), "
          f"{skipper.unlit_after_start} under the limit after the start")
    if lit.n_collected < 2:
        print("NOT OK  fewer than 2 lit bright frames")
        return 1

    ok = True
    # Control 1 — all frames give Calibration.h5's bright calibration.
    sp_im_all, sp_var_all = every.result(dark_mean=mean_dark)
    d_im = _rel(sp_im_all[mask], sp_im_file[mask])
    d_var = np.abs(sp_var_all - sp_var_file)[mask]
    steps = float(np.max(d_var / (sp_im_file[mask].astype(np.float64) ** 2)))
    c1 = d_im <= CAL_TOLERANCE_REL and steps <= SPVAR_ROUNDING
    ok &= c1
    print(f"{'OK    ' if c1 else 'NOT OK'}  control 1: all {len(files)} bright frames → "
          f"spIm {d_im:.1e} (relative), spVar up to {d_var.max():.3g} DU² = "
          f"{steps / 1.2e-7:.1f} float32 steps of spIm² (limit "
          f"{SPVAR_ROUNDING / 1.2e-7:.0f}) from Calibration.h5, in the ROI")
    sp_im_lit, sp_var_lit = lit.result(dark_mean=mean_dark)

    def processor(sp_var):
        p = SCOSProcessor(window_size=window, gain_db=float(params["gain"]),
                          bit_depth=int(params.get("bitDepth", 12)),
                          camera_sn=str(meta.get("camera_sn")))
        p.scale = scale
        p.dark_mean = mean_dark
        p.dark_var = var_dark
        p.bright_var = np.asarray(sp_var, dtype=np.float64)
        p.set_roi(shrink_mask_for_window(mask, window))
        return p

    proc_file = processor(sp_var_file)
    proc_lit = processor(sp_var_lit)
    matched = _matched_measurement(folder, t)
    if len(matched) != len(t):
        print(f"NOT OK  {len(matched)} saved frames for {len(t)} results")
        return 1
    k2_again = np.full(len(t), np.nan)
    k2_lit = np.full(len(t), np.nan)
    for fp, i in matched:
        frame = tifffile.imread(fp)
        k2_again[i] = proc_file.process(frame, None)[1]
        k2_lit[i] = proc_lit.process(frame, None)[1]
    # Control 2 — the original spVar gives the results file's κ²_corr.
    d = _rel(k2_again, k2_corr_file)
    c2 = d <= RERUN_TOLERANCE
    ok &= c2
    print(f"{'OK    ' if c2 else 'NOT OK'}  control 2: {len(matched)} measurement frames "
          f"with the original spVar → k2_corr {d:.1e} from the results file")

    # Control 3 — the normalization, rebuilt from the original bfi.
    method = choose_norm_method(float(t[-1]),
                                force_percentile=meta.get("normalization_type") == PULSATION_TYPE)
    window_s = float(params["normalizationWindowSec"])
    const_file = float(params["normalizationConstant"])
    const_again = _norm(t, bfi_file, window_s, method)
    c3 = method == params["normalizationMethod"] and \
        abs(const_again / const_file - 1) <= NORM_TOLERANCE_REL
    ok &= c3
    print(f"{'OK    ' if c3 else 'NOT OK'}  control 3: normalization {method} over "
          f"{window_s:g} s → {const_again:.6g} (file {const_file:.6g}, "
          f"{params['normalizationMethod']})")
    if not ok:
        print("A control failed — nothing written.")
        return 1

    bfi_lit = np.where(k2_lit > 0, 1.0 / np.where(k2_lit > 0, k2_lit, 1.0), np.nan)
    const_lit = _norm(t, bfi_lit, window_s, method)
    rbfi_lit = bfi_lit / const_lit
    rbfi_file = bfi_file / const_file
    print()
    print(f"κ²_corr    mean {np.nanmean(k2_corr_file):.6f} as saved → "
          f"{np.nanmean(k2_lit):.6f} lit only ({np.nanmean(k2_corr_file) / np.nanmean(k2_lit) - 1:+.1%}"
          f" was the error)")
    print(f"rBFi       range {np.nanmin(rbfi_file):.3f}–{np.nanmax(rbfi_file):.3f} as saved → "
          f"{np.nanmin(rbfi_lit):.3f}–{np.nanmax(rbfi_lit):.3f}; normalization constant "
          f"{const_file:.6g} → {const_lit:.6g}")

    out = folder / OUT_DIRNAME
    if out.exists():
        print(f"NOT OK  {out} exists already — remove it to recompute")
        return 1
    out.mkdir()
    note = (f"bright calibration recomputed from lit frames only — "
            f"tools/recompute_lit_bright.py; {skipper.skipped} dark frame(s) at the start "
            f"skipped; original: ../{RESULTS_FILENAME}")
    cal_out = out / CALIBRATION_FILENAME
    shutil.copy2(folder / CALIBRATION_FILENAME, cal_out)
    with h5py.File(cal_out, "a") as f:
        g = f["bright"]
        g["spIm"][...] = sp_im_lit.astype(g["spIm"].dtype)
        g["spVar"][...] = sp_var_lit.astype(g["spVar"].dtype)
        g.attrs["n_frames"] = lit.n_collected
        g.attrs["light_check"] = skipper.status
        g.attrs["light_check_zero_du"] = zero
        g.attrs["light_check_reference_du"] = reference
        g.attrs["light_check_limit_du"] = skipper.limit
        g.attrs["frames_skipped_unlit"] = skipper.skipped
        g.attrs["frames_unlit_after_start"] = skipper.unlit_after_start
        g.attrs["recomputed"] = note
    res_out = out / RESULTS_FILENAME
    shutil.copy2(folder / RESULTS_FILENAME, res_out)
    with h5py.File(res_out, "a") as f:
        for name, new in (("k2_corr", k2_lit), ("bfi", bfi_lit), ("rBFi", rbfi_lit)):
            f[name][...] = new.reshape(f[name].shape).astype(f[name].dtype)
        f["Params"].attrs["normalizationConstant"] = const_lit
        m = f["metadata"].attrs
        m["recomputed"] = note
        m["recomputed_k2_corr_mean_before"] = float(np.nanmean(k2_corr_file))
        m["bright_light_check"] = skipper.status
        m["bright_frames_skipped_unlit"] = skipper.skipped
        m["bright_frames_unlit_after_start"] = skipper.unlit_after_start
        m["bright_light_check_limit_du"] = skipper.limit
        m["bright_light_check_reference_du"] = reference
        m["bright_light_check_zero_du"] = zero
        save_results_figure(f, out / FIGURE_FILENAME, calibration_path=cal_out,
                            title=f"{folder.name} — lit bright frames only")
    print(f"\nWritten: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
