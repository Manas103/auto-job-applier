"""Smart Apply first, Claude in Chrome when it stops (Alex, 2026-12-15: "test this on the next 8 or so stops").

When a SmartApply-worker fill ends stopped (a required question it could not answer, an adapter error, a site it does
not know, or a crash on the site's API), the application goes to the Chrome lane and Claude in Chrome does the whole
form again from the start, in the SmartApply Chrome (its sign-in and email-code helpers included). Not a patch of Smart
Apply's half-filled tab: the Dec 3 cleanup test showed that one stays stuck about half the time.

Only the next `max_jobs` stops (config `sa_fallback`; 0 = no limit), never a speed-test job (its cells stay as
measured), never a stop that is a check's hold, a CAPTCHA, an unconfirmed submit or a gone posting. The same gate and
checks decide the submit. `smartapply sa-fallback` lists them.

After the 8-job test (3 of 8 sent; "other" sites 0 of 4 on Smart Apply alone in the speed test), Alex approved it for
every tier on 2026-12-15: Workday and Greenhouse/Ashby go to Smart Apply first and to Claude in Chrome when it stops;
every other site (not Lever/Workable/SmartRecruiters/iCIMS, which have their own routes) goes straight to Claude in
Chrome in the SmartApply Chrome (`direct`, event `cic_direct`), because a failed Smart Apply attempt there spoils the
next one (WSP's codes, UltiPro's sign-in lockout). At most `max_per_site` hand-overs per site family a day.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import db, tracker
from .config import Config
from .log import get_logger
from .models import AppState

log = get_logger(__name__)

EVENT = "sa_fallback"
DIRECT_EVENT = "cic_direct"
DEFAULTS = {"enabled": False, "max_jobs": 8, "max_per_site": 3, "direct": False}
SA_FIRST_ATS = ("workday", "greenhouse", "ashby")            # Smart Apply is reliable enough here to go first
TAKE_REASONS = ("unanswered_required", "adapter_error", "unknown_site")
NO_CHROME_ATS = ("lever", "workable", "smartrecruiters")     # never in the SmartApply Chrome (hCaptcha, shadow DOM)


def settings(cfg: Config) -> dict[str, Any]:
    raw = cfg.get("sa_fallback")
    raw = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw or {})
    return {**DEFAULTS, **raw}


def handed(conn: sqlite3.Connection) -> list[int]:
    return [int(r[0]) for r in conn.execute(f"SELECT DISTINCT app_id FROM app_events WHERE event='{EVENT}' ORDER BY id")]


def handed_since(conn: sqlite3.Connection, seconds: float) -> list[int]:
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")
    return [int(r[0]) for r in conn.execute(
        f"SELECT DISTINCT app_id FROM app_events WHERE event='{EVENT}' AND ts >= ? ORDER BY id", (since,))]


# ---------------------------------------------------------------- other sites straight to Claude in Chrome

def direct_on(cfg: Config) -> bool:
    s = settings(cfg)
    return bool(s["enabled"]) and bool(s.get("direct"))


def goes_direct(ats: str | None) -> bool:
    """Other sites (not Workday, Greenhouse or Ashby, and not one of the sites with their own route)."""
    a = (ats or "").lower()
    return a not in SA_FIRST_ATS and a not in NO_CHROME_ATS


def enroll_direct(cfg: Config, conn: sqlite3.Connection, app_id: int, ats: str | None) -> dict:
    from .chrome_trial import device_for
    device, where = device_for(cfg, ats or "")
    detail = {"ats": ats, "device": device, "where": where}
    db.add_event(conn, app_id, DIRECT_EVENT, detail=detail)
    return detail


def direct_rows(conn: sqlite3.Connection, limit: int = 40) -> list[dict]:
    """The latest jobs sent straight to Claude in Chrome: where they stand and their usage."""
    from .chrome_trial import _usage_pct
    out = []
    for ev in conn.execute(f"SELECT app_id, MIN(id), MIN(ts) FROM app_events WHERE event='{DIRECT_EVENT}' "
                           f"GROUP BY app_id ORDER BY MIN(id) DESC LIMIT ?", (limit,)).fetchall():
        aid = int(ev[0])
        app = conn.execute("SELECT company, title, ats, state, reason FROM applications WHERE id=?", (aid,)).fetchone()
        if app is None:
            continue
        sent = conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND id>? AND event IN ('auto_submitted','applied')",
                            (aid, ev[1])).fetchone() is not None
        out.append({"app": aid, "company": app[0], "title": app[1], "ats": app[2], "state": app[3],
                    "reason": app[4] if app[3] != "applied" else "", "sent": sent, "sa_reason": "",
                    "usage_pct": round(_usage_pct(conn.execute(
                        "SELECT COALESCE(SUM(cost_usd),0) FROM costs WHERE app_id=? AND ts>=?", (aid, ev[2])).fetchone()[0]), 3)})
    return out


def _url(conn: sqlite3.Connection, app_id: int) -> str:
    r = conn.execute("SELECT url FROM applications WHERE id=?", (app_id,)).fetchone()
    return str(r[0] or "") if r else ""


def _site(url: str) -> str:
    """The site family: the host's last two labels (recruiting2.ultipro.com -> ultipro.com)."""
    from urllib.parse import urlsplit
    host = urlsplit(url or "").netloc.lower().split(":")[0]
    return ".".join(host.split(".")[-2:]) if host else ""


def why_not(cfg: Config, conn: sqlite3.Connection, app_id: int) -> str:
    """'' when this stopped application goes to Claude in Chrome, else the reason it does not."""
    s = settings(cfg)
    if not s["enabled"]:
        return "off"
    done = handed(conn)
    if app_id in done:
        return "already handed over"
    if int(s["max_jobs"] or 0) and len(done) >= int(s["max_jobs"]):
        return "test full"
    app = tracker.load(conn, app_id)
    site = _site(app.url)
    today = handed_since(conn, 86400)
    if site and sum(1 for a in today if _site(_url(conn, a)) == site) >= int(s["max_per_site"]):
        return f"{site} already has {s['max_per_site']} today"   # three UltiPro in a row (2026-12-15) all failed
    from . import cic_test
    if cic_test.member(conn, app_id):
        return "speed-test job"
    if (app.ats or "") in NO_CHROME_ATS:
        return f"{app.ats} never runs in the SmartApply Chrome"
    reason = str(app.reason or "")
    if app.state == AppState.NEEDS_HUMAN and reason in TAKE_REASONS:
        return ""
    if app.state == AppState.FAILED and reason.startswith("crash: HttpError"):
        return ""           # the site's API refused Smart Apply (429/403); the browser form may still work
    return f"not a Smart Apply stop ({app.state.value}: {reason[:60]})"


def maybe_hand_over(cfg: Config, conn: sqlite3.Connection, app_id: int, enqueue_chrome) -> bool:
    """After a SmartApply-worker fill: hand a stopped application to the Chrome lane. True when handed over."""
    try:
        why = why_not(cfg, conn, app_id)
    except Exception as e:  # noqa: BLE001
        log.warning("sa_fallback: could not judge app %s: %s", app_id, e)
        return False
    if why:
        return False
    app = tracker.load(conn, app_id)
    from .chrome_trial import device_for
    device, where = device_for(cfg, app.ats or "")
    n = len(handed(conn)) + 1
    detail = {"n": n, "sa_state": app.state.value, "sa_reason": str(app.reason or "")[:200], "ats": app.ats,
              "device": device, "where": where}
    db.add_event(conn, app_id, EVENT, detail=detail)
    db.add_event(conn, app_id, "release_queued", detail={"lane": "chrome", "after": EVENT})
    enqueue_chrome(app_id)
    log.info("sa_fallback %s/%s: app %s (%s) to Claude in Chrome after Smart Apply stopped: %s", n,
             settings(cfg)["max_jobs"] or "no limit", app_id, app.company, detail["sa_reason"])
    if int(settings(cfg)["max_jobs"] or 0) and n >= int(settings(cfg)["max_jobs"]):
        try:
            from . import notify
            notify.toast(cfg, "Fallback test full", f"{n} Smart Apply stops went to Claude in Chrome. Ask Claude for the results.")
        except Exception:  # noqa: BLE001
            pass
    return True


def rows(conn: sqlite3.Connection) -> list[dict]:
    """One row per handed-over application: what stopped Smart Apply, and what Claude in Chrome did after."""
    from .chrome_trial import _usage_pct
    out = []
    for aid in handed(conn):
        ev = conn.execute(f"SELECT id, ts, detail FROM app_events WHERE app_id=? AND event='{EVENT}' ORDER BY id LIMIT 1",
                          (aid,)).fetchone()
        d = json.loads(ev[2] or "{}")
        app = conn.execute("SELECT company, title, ats, state, reason FROM applications WHERE id=?", (aid,)).fetchone()
        sent = conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND id>? AND event IN ('auto_submitted','applied')",
                            (aid, ev[0])).fetchone() is not None
        out.append({"app": aid, "company": app[0], "title": app[1], "ats": app[2], "sa_reason": d.get("sa_reason"),
                    "state": app[3], "reason": app[4] if app[3] != "applied" else "", "sent": sent,
                    "usage_pct": round(_usage_pct(conn.execute(
                        "SELECT COALESCE(SUM(cost_usd),0) FROM costs WHERE app_id=? AND ts>=?", (aid, ev[1])).fetchone()[0]), 3)})
    return out
