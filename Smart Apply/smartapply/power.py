"""Night wake (Alex, 2026-12-15: wake the PC hourly at night so postings found overnight are applied within the hour).

The PC sleeps (S3) from about 1-2 AM to 9-10 AM. The scheduled task `AutoJobApplierWake`
(scripts/install_wake_task.ps1, "wake to run", hourly 0:00 to 10:00) runs `smartapply wake`, which keeps the system
awake for a while so both serve processes (whose threads resume on wake) can poll every board, release the newest
jobs and fill them. Windows puts a timer-woken PC back to sleep after about 2 minutes unless a thread asks for the
system: `hold()` sets ES_SYSTEM_REQUIRED for the calling thread (never ES_DISPLAY_REQUIRED: the screen stays off).
The daemon also holds it while a fill or a Claude in Chrome session runs, so a fill at 1 AM is never cut by sleep.
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
import time

from .log import get_logger

log = get_logger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _set(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception as e:  # noqa: BLE001
        log.info("SetThreadExecutionState failed: %s", e)
        return False


@contextlib.contextmanager
def hold(reason: str = ""):
    """Keep the system (not the display) awake while the block runs, in this thread."""
    ok = _set(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    if ok and reason:
        log.debug("holding the system awake: %s", reason)
    try:
        yield ok
    finally:
        if ok:
            _set(ES_CONTINUOUS)


def stay_awake(minutes: float, *, busy=None, step_s: float = 30.0, sleep=time.sleep, now=time.time) -> float:
    """Hold the system awake for `minutes`, and longer while `busy()` says work is still running (at most 3x).
    Returns the minutes held."""
    t0 = now()
    limit = t0 + minutes * 60
    hard = t0 + minutes * 180
    with hold("night wake"):
        while True:
            t = now()
            if t >= hard or (t >= limit and not (busy and busy())):
                break
            sleep(min(step_s, max(1.0, limit - t)) if t < limit else step_s)
    return (now() - t0) / 60
