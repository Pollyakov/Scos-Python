"""
Keep the PC awake while a run is on.

Found on the rig, 2026-12-02: the laptop ran on battery and Windows put it
into Modern Standby on its idle timeout in the middle of a 10-min measurement.
No frame arrived for 84 s, and the results file has a hole in its time axis.
Nothing in the app noticed. The user's decision (2026-12-07): keep the PC awake
from Start SCOS to the end of the run.

Windows' way to say "busy, do not sleep" is SetThreadExecutionState:
  - ES_SYSTEM_REQUIRED — no sleep on the idle timeout;
  - ES_DISPLAY_REQUIRED — no screen-off either. On Modern Standby laptops the
    screen turning off is what starts the standby, so the first alone may not
    be enough;
  - ES_CONTINUOUS — the request lasts until it is cleared, not just one tick.
The request belongs to the thread that made it, so it is always made and
cleared from the GUI thread (MainWindow._set_state). It also ends when the
process ends. It does not stop a sleep the user asks for: closing the lid or
pressing the power button still puts the PC to sleep.

On other systems nothing happens and set_keep_awake() returns False.
"""

from __future__ import annotations

import logging
import sys

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_AWAKE = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED


def _set_thread_execution_state(flags: int) -> int:
    """The Windows call; returns the previous state, 0 on failure."""
    import ctypes
    fn = ctypes.windll.kernel32.SetThreadExecutionState
    fn.argtypes = [ctypes.c_uint32]
    fn.restype = ctypes.c_uint32
    return int(fn(flags))


def set_keep_awake(on: bool) -> bool:
    """Ask Windows to keep the PC and the screen awake (on=True), or let them
    sleep again (on=False). True if Windows accepted the request."""
    if sys.platform != "win32":
        return False
    try:
        ok = _set_thread_execution_state(_AWAKE if on else ES_CONTINUOUS) != 0
    except Exception:
        logger.exception("SetThreadExecutionState failed")
        return False
    if not ok:
        logger.warning("Windows refused SetThreadExecutionState(%s)",
                       "keep awake" if on else "release")
    return ok
