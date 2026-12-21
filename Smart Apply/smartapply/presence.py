"""At-the-computer mode (Alex, 2026-12-02, apply-on-release).

Applications submit on their own. A CAPTCHA still needs Alex's hands (never solved here). A one-time email code no
longer does: since 2026-12-16 (Alex: "fill out the security codes yourself") `request` hands it to auto_code.py,
which types it; the clipboard flow below runs only with `auto_code.enabled` off. This module decides WHEN windows
come up:

- He says when he is here (`smartapply here` / `away`, or the dashboard toggle). While here, a step that needs him
  pops its window onto the side monitor right away, with a toast.
- More than `presence.idle_away_s` (600) seconds without keyboard or mouse input counts as away even when he said
  here, so windows do not pile up after he walks off. Input again counts as here (he never said away).
- While away, the application waits at its last step on the `waiting` list. When he is back they come up one at a
  time: the next only after the current one is resolved (applied, no longer waiting on him, or its tab closed), or
  after `presence.give_up_s` (900 s) with it still open, which leaves it as an ordinary [YOU] tab.

Nothing else ever raises a window (rule 2).
"""

from __future__ import annotations

import ctypes
import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from . import db
from .config import Config
from .log import get_logger

log = get_logger("presence")

DEFAULTS = {"idle_away_s": 600, "give_up_s": 900}
KEY_MODE, KEY_WAITING, KEY_CURRENT = "presence_mode", "presence_waiting", "presence_current"
KINDS = ("captcha", "code", "you")   # you: any other step only he can do (2026-12-02 night: waiting jobs come to him fresh)


def settings(cfg: Config) -> dict:
    d = dict(DEFAULTS)
    sec = cfg.get("presence")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def idle_seconds() -> float:
    """Seconds since the last keyboard or mouse input on this machine (GetLastInputInfo)."""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    try:
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        return max(0.0, (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0)
    except Exception:  # noqa: BLE001  (not Windows)
        return 0.0


def mode(conn: sqlite3.Connection) -> str:
    return db.get_setting(conn, KEY_MODE) or "away"


def set_mode(conn: sqlite3.Connection, value: str) -> None:
    assert value in ("here", "away")
    db.set_setting(conn, KEY_MODE, value)


def is_here(cfg: Config, conn: sqlite3.Connection, *, idle: Callable[[], float] = idle_seconds) -> bool:
    return mode(conn) == "here" and idle() < float(settings(cfg)["idle_away_s"])


@dataclass
class Need:
    app_id: int
    kind: str              # captcha | code | you
    since: float           # time.time() when it started waiting (codes: the click time)
    lane: str = "smartapply"

    def to_dict(self) -> dict:
        return {"app_id": self.app_id, "kind": self.kind, "since": self.since, "lane": self.lane}


def waiting(conn: sqlite3.Connection) -> list[Need]:
    try:
        return [Need(**d) for d in json.loads(db.get_setting(conn, KEY_WAITING) or "[]")]
    except (ValueError, TypeError):
        return []


def _save_waiting(conn: sqlite3.Connection, items: list[Need]) -> None:
    db.set_setting(conn, KEY_WAITING, json.dumps([n.to_dict() for n in items]))


def current(conn: sqlite3.Connection) -> dict | None:
    try:
        return json.loads(db.get_setting(conn, KEY_CURRENT) or "null")
    except ValueError:
        return None


def _set_current(conn: sqlite3.Connection, need: Need | None) -> None:
    db.set_setting(conn, KEY_CURRENT, json.dumps({**need.to_dict(), "popped_at": time.time()} if need else None))


def request(cfg: Config, conn: sqlite3.Connection, need: Need, popper: Callable[[Need], bool], *,
            idle: Callable[[], float] = idle_seconds) -> str:
    """An application needs Alex for one step. Returns "popped", "waiting", or "auto" (an email code Smart Apply
    enters itself, auto_code.py: no window, no toast; Alex, 2026-12-16)."""
    from . import auto_code
    if need.kind == "code" and auto_code.enabled(cfg):
        auto_code.add(conn, need.app_id, need.since, need.lane)
        _save_waiting(conn, [n for n in waiting(conn) if n.app_id != need.app_id])
        return "auto"
    items = [n for n in waiting(conn) if n.app_id != need.app_id]
    cur = current(conn)
    if is_here(cfg, conn, idle=idle) and not cur:
        if _pop(cfg, conn, need, popper):
            _save_waiting(conn, items)
            return "popped"
    items.append(need)
    _save_waiting(conn, items)
    db.add_event(conn, need.app_id, "waiting_for_alex", detail={"kind": need.kind})
    return "waiting"


def _pop(cfg: Config, conn: sqlite3.Connection, need: Need, popper: Callable[[Need], bool]) -> bool:
    try:
        ok = bool(popper(need))
    except Exception as e:  # noqa: BLE001
        log.warning("pop-up for app %s failed: %s", need.app_id, e)
        ok = False
    if ok:
        _set_current(conn, need)
        db.add_event(conn, need.app_id, "popped_for_alex", detail={"kind": need.kind})
    return ok


def tick(cfg: Config, conn: sqlite3.Connection, popper: Callable[[Need], bool], resolved: Callable[[int], bool], *,
         idle: Callable[[], float] = idle_seconds, now: float | None = None) -> int | None:
    """Daemon poll: clear the current pop-up once it is resolved (or given up on), then, while he is here, pop the
    next waiting one. Returns the app id popped, if any."""
    now = now or time.time()
    cur = current(conn)
    if cur:
        if resolved(int(cur["app_id"])):
            _set_current(conn, None)
        elif now - float(cur.get("popped_at", now)) > float(settings(cfg)["give_up_s"]):
            db.add_event(conn, int(cur["app_id"]), "pop_up_given_up", detail={"kind": cur.get("kind")})
            _set_current(conn, None)
        else:
            return None
    items = [n for n in waiting(conn) if not resolved(n.app_id)]
    from . import auto_code
    if auto_code.enabled(cfg):          # codes waiting from before 2026-12-16 move to the auto list
        for n in [n for n in items if n.kind == "code"]:
            auto_code.add(conn, n.app_id, n.since, n.lane)
        items = [n for n in items if n.kind != "code"]
    _save_waiting(conn, items)
    if not items or not is_here(cfg, conn, idle=idle):
        return None
    nxt = items[0]
    if _pop(cfg, conn, nxt, popper):
        _save_waiting(conn, items[1:])
        return nxt.app_id
    return None


# ---------------------------------------------------------------- clipboard (codes)

def copy_to_clipboard(text: str) -> bool:
    """Put `text` on the Windows clipboard (CF_UNICODETEXT). Alex pastes it; nothing here types it."""
    CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002
    u32, k32 = ctypes.windll.user32, ctypes.windll.kernel32
    k32.GlobalAlloc.restype = ctypes.c_void_p
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [ctypes.c_void_p]
    k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    u32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    data = (text + "\0").encode("utf-16-le")
    for _ in range(10):
        if u32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        return False
    try:
        u32.EmptyClipboard()
        h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        p = k32.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        k32.GlobalUnlock(h)
        return bool(u32.SetClipboardData(CF_UNICODETEXT, h))
    finally:
        u32.CloseClipboard()
