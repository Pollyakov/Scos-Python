"""
Is the laser really on for the bright calibration?

Found on the rig, 2026-12-02 (session scos_20261202_161335): the operator
clicked OK at "Please turn on the laser" before the laser was on. The first
56 of 600 bright frames were dark — a flat 101 DU, then a clean step to
335 DU — and went into spIm and spVar like the rest. κ²_corr came out 31 %
too high, an offset the rBFi normalization does not remove. The stale-frame
flush cannot catch it: those frames were captured after OK.
The user's decision (2026-12-07): skip the dark frames at the start of the
bright calibration and count only lit ones.

The rule:
  - zero = the ROI mean of the dark calibration just taken (DU). It holds the
    camera's black level and any steady leak, so no black level is needed;
  - reference = the live picture's ⟨I⟩ (last 2 s of PREVIEW, read before the
    laser-off prompt, the dark light check's reference) minus that zero. The
    subject is in place for both, so a lit bright frame looks like it;
  - a frame is lit when its ROI mean minus the zero is at least
    LIT_FRACTION of the reference. On 2026-12-02: reference 234 DU, limit
    117 DU; the dark frames were at about 1 DU, the lit ones at about 235 DU;
  - only the frames **before the first lit one** are skipped. From the first
    lit frame on every frame is counted, so the rule never picks the brighter
    frames out of a lit series (that would bias spIm and spVar). A later frame
    under the limit is counted but reported (unlit_after_start);
  - no lit frame within NO_LIGHT_TIMEOUT_S of the first frame: the run stops;
  - no reference (no live picture, or one under MIN_REFERENCE_DU above the
    zero): nothing to compare to — every frame is counted, and the check is
    recorded as skipped. Never a guessed limit.
"""

from __future__ import annotations

import numpy as np

LIT_FRACTION = 0.50          # a lit frame has at least half the live picture's light
MIN_REFERENCE_DU = 5.0       # a dimmer live picture is no reference (as dark_light)
NO_LIGHT_TIMEOUT_S = 30.0    # no lit frame this long after the first frame: stop

# What the check was, for Calibration.h5 and the results file's metadata.
CHECKED = "checked"
SKIPPED_NO_REFERENCE = "skipped - no live picture to compare to"


def roi_mean(du_frame: np.ndarray, mask: np.ndarray | None) -> float:
    """Mean inside the ROI (the whole frame without one), in DU."""
    where = True if mask is None else mask
    return float(np.mean(du_frame, where=where, dtype=np.float64))


def lit_limit(reference_du: float | None) -> float | None:
    """Light above the dark zero (DU) a lit frame reaches; None when the
    reference is missing or too dim to judge by."""
    if reference_du is None or not np.isfinite(reference_du) \
            or reference_du < MIN_REFERENCE_DU:
        return None
    return LIT_FRACTION * reference_du


class LeadingDarkSkipper:
    """Decides, frame by frame, whether a bright frame is counted.

    ``limit`` from lit_limit(); None = no check, every frame counted.
    """

    def __init__(self, limit: float | None) -> None:
        self.limit = limit
        self.started = limit is None     # no check: counting from the start
        self.skipped = 0                 # dark frames before the first lit one
        self.unlit_after_start = 0       # frames under the limit counted anyway
        self.first_lit_light: float | None = None

    @property
    def status(self) -> str:
        return SKIPPED_NO_REFERENCE if self.limit is None else CHECKED

    def count(self, light: float) -> bool:
        """light = the frame's ROI mean minus the dark zero, DU.
        True = add the frame to the calibration."""
        if self.limit is None:
            return True
        lit = light >= self.limit
        if not self.started:
            if not lit:
                self.skipped += 1
                return False
            self.started = True
            self.first_lit_light = float(light)
            return True
        if not lit:
            self.unlit_after_start += 1
        return True
