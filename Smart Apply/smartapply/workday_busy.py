"""A marker file that tells the pipeline's watcher to stop polling Workday while Smart Apply talks to Workday.

Workday rate-limits per client IP across tenants (2,383 429s in the pipeline log on 2026-12-03, nearly all on wd3), so
the watcher and the fills competed. The file holds an expiry time: a crash cannot pause the watcher for longer than
that. Read by pipeline.watchlist.smartapply_workday_busy (same path)."""
from __future__ import annotations

import contextlib
import os
import time

MAX_S = 30 * 60


def path() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "SmartApply", "workday_busy")


def mark(seconds: float = MAX_S) -> str | None:
    tag = f"{time.time() + seconds:.0f}"
    try:
        with open(path(), encoding="utf-8") as f:
            if float(f.read().strip() or 0) >= float(tag):
                return None         # a longer marker (the fill around this prefetch) stays, and stays its owner's
    except (OSError, ValueError):
        pass
    try:
        os.makedirs(os.path.dirname(path()), exist_ok=True)
        with open(path(), "w", encoding="utf-8") as f:
            f.write(tag)
        return tag
    except OSError:
        return None


def clear(tag: str | None) -> None:
    """Remove the marker only if it is still ours (a later fill may have written its own)."""
    if not tag:
        return
    try:
        with open(path(), encoding="utf-8") as f:
            if f.read().strip() != tag:
                return
        os.remove(path())
    except OSError:
        pass


@contextlib.contextmanager
def busy(seconds: float = MAX_S):
    tag = mark(seconds)
    try:
        yield
    finally:
        clear(tag)
