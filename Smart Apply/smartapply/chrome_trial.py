"""Claude in Chrome trial (Alex, 2026-12-15: "switch all the jobs to using claude in chrome. I want to see how a
batch of 30 jobs do, so track the applications that it does and see how well they are, as well as if they need a
double checker").

While config `chrome_trial.enabled` is on and fewer than `size` applications are in the trial, `release.tick` sends
every released job to the Chrome lane (`chrome_lane.run_one`), not only Lever / Workable / SmartRecruiters / iCIMS.
Where it runs:
- Lever and Workable (and iCIMS) stay in his own Chrome (`chrome_lane.device_id`): their CAPTCHAs reject the
  debug-port SmartApply browser;
- everything else runs in the SmartApply Chrome (`chrome_trial.device_id`, its own Claude extension), so Smart
  Apply's code can help on the one step Claude in Chrome cannot do (sign-in with the vault password, a file input in
  a closed shadow DOM, an email code) and the checks can read and screenshot the tab themselves (cic_help.py).
  Without that device id everything goes to his Chrome.
The checks stay on (his choice): the gate, form_check, final_check (with screenshots where the tab is reachable)
and the after-typing answer check on the independent page read. Each trial app gets one `chrome_trial` event at
queue time; `smartapply chrome-trial [--rows]` reports per site type. The trial ends by itself at `size` (toast).
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from typing import Any

from . import db
from .config import Config
from .log import get_logger
from .submit import CHROME_LANE_ATS

log = get_logger(__name__)

EVENT = "chrome_trial"
DONE_EVENT = "chrome_trial_complete"
MAIN_CHROME_ATS = {"lever", "workable", "icims"}       # CAPTCHAs / bot walls reject the SmartApply browser
# ats_caps (Alex, 2026-12-15, after RTX took 151 turns and 0.6% of the week without finishing): at most this many
# trial jobs per site type; past it that site goes back to its usual lane and the trial fills up with other sites
DEFAULTS = {"enabled": False, "size": 30, "device_id": "", "ats_caps": {"workday": 5}}


def settings(cfg: Config) -> dict[str, Any]:
    d = dict(DEFAULTS)
    sec = cfg.get("chrome_trial")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(DISTINCT app_id) FROM app_events WHERE event=?", (EVENT,)).fetchone()[0])


def active(cfg: Config, conn: sqlite3.Connection) -> bool:
    s = settings(cfg)
    if not s["enabled"]:
        return False
    if count(conn) < int(s["size"]):
        return True
    if not conn.execute("SELECT 1 FROM app_events WHERE event=? LIMIT 1", (DONE_EVENT,)).fetchone():
        last = conn.execute("SELECT app_id FROM app_events WHERE event=? ORDER BY id DESC LIMIT 1", (EVENT,)).fetchone()
        db.add_event(conn, int(last[0]), DONE_EVENT, detail={"size": int(s["size"])})
        try:
            from . import notify
            notify.toast(cfg, "Claude in Chrome trial", f"{s['size']} applications in; back to normal routing. "
                                                       "Report: smartapply chrome-trial")
        except Exception as e:  # noqa: BLE001
            log.info("trial toast failed: %s", e)
    return False


def in_trial(conn: sqlite3.Connection, app_id: int) -> bool:
    return conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event=? LIMIT 1", (app_id, EVENT)).fetchone() is not None


def count_ats(conn: sqlite3.Connection, ats: str) -> int:
    return sum(1 for (d,) in conn.execute("SELECT detail FROM app_events WHERE event=?", (EVENT,))
               if (json.loads(d or "{}") or {}).get("ats") == ats)


def takes(cfg: Config, conn: sqlite3.Connection, ats: str) -> bool:
    """Does the trial take this site's next job? (active, and under the site's cap)"""
    if not active(cfg, conn):
        return False
    cap = (settings(cfg).get("ats_caps") or {}).get(ats)
    return cap is None or count_ats(conn, ats) < int(cap)


def device_for(cfg: Config, ats: str) -> tuple[str, str]:
    """(device id, where) for a trial job: 'sa' = the SmartApply Chrome, 'main' = his own Chrome."""
    from . import chrome_lane
    main = str(chrome_lane.settings(cfg)["device_id"] or "")
    sa = str(settings(cfg)["device_id"] or "")
    if ats in MAIN_CHROME_ATS or ats in CHROME_LANE_ATS or not sa:
        return main, "main"
    return sa, "sa"


def enroll(cfg: Config, conn: sqlite3.Connection, app_id: int, ats: str) -> dict:
    device, where = device_for(cfg, ats)
    detail = {"n": count(conn) + 1, "ats": ats, "device": device, "where": where}
    db.add_event(conn, app_id, EVENT, detail=detail)
    return detail


# ---------------------------------------------------------------- report

def _events(conn: sqlite3.Connection, app_id: int) -> list[tuple[str, dict, str]]:
    out = []
    for r in conn.execute("SELECT event, detail, ts FROM app_events WHERE app_id=? ORDER BY id", (app_id,)):
        try:
            d = json.loads(r["detail"]) if r["detail"] else {}
        except (ValueError, TypeError):
            d = {"raw": str(r["detail"])}
        out.append((r["event"], d if isinstance(d, dict) else {"value": d}, r["ts"]))
    return out


def rows(conn: sqlite3.Connection) -> list[dict]:
    """One row per trial application: what happened, what the checks said, cost and time."""
    out = []
    ids = [r[0] for r in conn.execute("SELECT app_id FROM app_events WHERE event=? GROUP BY app_id ORDER BY MIN(id)",
                                      (EVENT,))]
    for aid in ids:
        app = conn.execute("SELECT * FROM applications WHERE id=?", (aid,)).fetchone()
        if app is None:
            continue
        ev = _events(conn, aid)
        enrolled = next(d for e, d, _ in ev if e == EVENT)
        t0 = next(ts for e, _, ts in ev if e == EVENT)
        fills = [d for e, d, _ in ev if e == "chrome_lane_fill"]
        helpers = [d.get("kind") for e, d, _ in ev if e == "cic_help"]
        checks = [d for e, d, _ in ev if e in ("precheck_form", "precheck_model")]
        problems = [p for d in checks for p in (d.get("problems") or [])]
        held = [d for e, d, _ in ev if e in ("auto_submit_held",)]
        submitted = next((ts for e, _, ts in ev if e == "auto_submitted"), None)
        cost = conn.execute("SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(num_turns),0), COALESCE(SUM(duration_s),0) "
                            "FROM costs WHERE app_id=? AND purpose LIKE 'chrome_lane%'", (aid,)).fetchone()
        mail = conn.execute("SELECT 1 FROM outcomes WHERE job_id=? AND kind='confirmation' LIMIT 1", (app["job_id"],)).fetchone() \
            if _has_table(conn, "outcomes") else None
        out.append({"app": aid, "company": app["company"], "title": app["title"], "ats": enrolled.get("ats"),
                    "where": enrolled.get("where"), "state": app["state"], "reason": app["reason"],
                    "fills": len(fills), "fill_status": (fills[-1].get("status") if fills else None),
                    "helpers": [h for h in helpers if h], "check_problems": problems[:8],
                    "held": [w for d in held for w in (d.get("why") or [])][:4],
                    "submitted": bool(submitted), "minutes_to_submit": _minutes(t0, submitted),
                    "usage_pct": _usage_pct(float(cost[0])), "turns": int(cost[1]), "model_minutes": round(float(cost[2]) / 60, 1),
                    "confirmation_mail": bool(mail)})
    return out


def _usage_pct(cost_usd: float) -> float:
    from .rescue_ab import _usage_pct as pct
    return pct(cost_usd)


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _minutes(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    from datetime import datetime
    try:
        return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60, 1)
    except ValueError:
        return None


def report(conn: sqlite3.Connection) -> dict:
    rs = rows(conn)
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rs:
        by[r["ats"] or "?"].append(r)
    per = {}
    for ats, group in sorted(by.items()):
        per[ats] = {"n": len(group), "submitted": sum(r["submitted"] for r in group),
                    "states": dict(Counter(r["state"] for r in group)),
                    "held_by_checks": sum(1 for r in group if r["check_problems"]),
                    "helpers": dict(Counter(h for r in group for h in r["helpers"])),
                    "confirmed_by_mail": sum(r["confirmation_mail"] for r in group),
                    "usage_pct": round(sum(r["usage_pct"] for r in group), 3)}
    return {"n": len(rs), "per_ats": per, "rows": rs}
