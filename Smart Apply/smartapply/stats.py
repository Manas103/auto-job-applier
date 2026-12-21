"""The Stats page's numbers (2026-12-15, Alex: "look at stats and anything else that we should be using the dashboard
for"). Read-only: Smart Apply's DB, the pipeline DB through `intake.open_pipeline_db`, and the usage readings.
Usage is always in percent of the weekly limit, never dollars."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from .log import get_logger

log = get_logger("stats")

SITE_GROUPS = (("workday", "Workday"), ("gh_ashby", "Greenhouse and Ashby"), ("lever_workable", "Lever and Workable"),
               ("other", "Other sites"))
SENT_LANES = (("smartapply", "Smart Apply"), ("chrome", "Claude in Chrome"), ("you", "You"))
SITE_DAYS = 14
PER_DAY_DAYS = 30


def site_group(ats: str | None) -> str:
    a = (ats or "").lower()
    if a == "workday":
        return "workday"
    if a in ("greenhouse", "ashby"):
        return "gh_ashby"
    if a in ("lever", "workable"):
        return "lever_workable"
    return "other"


def _parse(ts: Any) -> datetime | None:
    from .home import _parse as p
    return p(ts)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- usage (percent of the weekly limit)

def usage_panel(cfg: Any, now: datetime | None = None) -> dict:
    """The account's week, this project's week and today (the brakes), and this project's use per day for 7 days."""
    from . import usage as u
    now = (now or datetime.now()).astimezone()
    out: dict[str, Any] = {"week_pct": None, "hard_cap": 70.0, "project_week": None, "project_cap": None,
                           "today": None, "daily_cap": None, "per_day": []}
    try:
        out["week_pct"] = u.week_pct(cfg)
    except Exception:  # noqa: BLE001
        pass
    try:
        out["hard_cap"] = float(cfg.get("usage_hard_cap_pct", 70) or 70)
    except (TypeError, ValueError):
        pass
    try:
        caps = u.pipeline_caps(cfg)
        out["project_cap"] = float(caps["project_cap_pct"])
        out["daily_cap"] = float(caps["daily_cap_pct"])
        per = max(0.01, float(caps["dollars_per_percent"]))
        out["project_week"], out["today"] = u.project_shares(cfg, now.timestamp())
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        days = []
        for i in range(6, -1, -1):
            start = midnight - timedelta(days=i)
            end = start + timedelta(days=1)
            c = u.project_cost_since(cfg, start.timestamp()) - u.project_cost_since(cfg, end.timestamp())
            days.append((start.date(), round(c / per, 1)))
        out["per_day"] = days
    except Exception as e:  # noqa: BLE001
        log.info("usage panel partly empty: %s", e)
    return out


# ---------------------------------------------------------------- applications sent per day

def sent_per_day(jobs: list[dict], now: datetime | None = None, days: int = PER_DAY_DAYS) -> list[dict]:
    """[{day, smartapply, chrome, you}] for the last `days` days (oldest first); `jobs` = home.applied_jobs."""
    now = (now or datetime.now()).astimezone()
    first = (now - timedelta(days=days - 1)).date()
    out = {first + timedelta(days=i): {"smartapply": 0, "chrome": 0, "you": 0} for i in range(days)}
    for j in jobs:
        d = j["applied_at"].astimezone().date()
        if d in out:
            lane = j["lane"] if j["lane"] in ("smartapply", "chrome") else "you"
            out[d][lane] += 1
    return [{"day": d, **v} for d, v in sorted(out.items())]


# ---------------------------------------------------------------- this month's funnel

def funnel(conn: sqlite3.Connection, start: datetime) -> list[tuple[str, int, str]]:
    """Applications first released this month, and how far they got: (stage, count, what it counts)."""
    since = _iso(start)
    ids = [int(r[0]) for r in conn.execute(
        "SELECT app_id FROM app_events GROUP BY app_id HAVING MIN(CASE WHEN event='release_queued' THEN ts END) >= ?",
        (since,))]
    if not ids:
        return [("Released", 0, "")]
    marks = ",".join("?" * len(ids))

    def having(sql: str) -> set[int]:
        return {int(r[0]) for r in conn.execute(sql.format(marks=marks), ids)}
    review = having("SELECT DISTINCT app_id FROM app_events WHERE event='ready_for_review' AND app_id IN ({marks})")
    sent = having("SELECT id FROM applications WHERE state='applied' AND id IN ({marks})")
    jobs = {int(r[0]): int(r[1]) for r in conn.execute(f"SELECT id, job_id FROM applications WHERE id IN ({marks})", ids)}
    sent_jobs = {jobs[i] for i in sent if i in jobs}
    kinds: dict[int, set[str]] = {}
    for r in conn.execute("SELECT job_id, kind FROM outcomes"):
        if int(r[0]) in sent_jobs:
            kinds.setdefault(int(r[0]), set()).add(str(r[1]))
    replied = sum(1 for k in kinds.values() if k & {"rejection", "assessment", "interview", "offer"})
    moved_on = sum(1 for k in kinds.values() if k & {"assessment", "interview", "offer"})
    return [("Released to fill", len(ids), "new postings sent to Smart Apply or Claude in Chrome this month"),
            ("Filled to the last page", len(review | sent), "reached Review, every question answered"),
            ("Sent", len(sent), "submitted and confirmed"),
            ("Heard back", replied, "any reply beyond the automatic receipt"),
            ("Assessment or interview", moved_on, "an online assessment, interview or offer")]


# ---------------------------------------------------------------- by site type

def by_site(conn: sqlite3.Connection, now: datetime | None = None, days: int = SITE_DAYS) -> list[dict]:
    """Applications released in the last `days` days per site type: sent, waiting on him, stuck on us, closed, and
    usage per application sent."""
    from . import tabs, tracker
    from .chrome_trial import _usage_pct
    now = (now or datetime.now()).astimezone()
    since = _iso(now - timedelta(days=days))
    rows = conn.execute(
        "SELECT a.id, a.ats, a.state, MIN(e.ts) AS released FROM applications a JOIN app_events e ON e.app_id=a.id "
        "WHERE e.event='release_queued' GROUP BY a.id HAVING released >= ?", (since,)).fetchall()
    out = {k: {"key": k, "name": n, "released": 0, "sent": 0, "working": 0, "his": 0, "ours": 0, "closed": 0,
               "cost": 0.0} for k, n in SITE_GROUPS}
    for r in rows:
        g = out[site_group(r["ats"])]
        g["released"] += 1
        g["cost"] += float(conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM costs WHERE app_id=?",
                                        (r["id"],)).fetchone()[0])
        st = r["state"]
        if st == "applied":
            g["sent"] += 1
        elif st in ("skipped", "self_apply"):
            g["closed"] += 1
        elif st in ("queued", "prefetched", "drafted", "filling"):
            g["working"] += 1
        else:
            try:
                kind = tabs.cause_of(conn, tracker.load(conn, int(r["id"]))).kind
            except Exception:  # noqa: BLE001
                kind = "fix"
            g["his" if kind == "you" else "closed" if kind == "close" else "working" if kind == "ok" else "ours"] += 1
    res = []
    for g in out.values():
        g["sent_pct"] = round(100 * g["sent"] / g["released"]) if g["released"] else None
        g["usage_per_sent"] = round(_usage_pct(g["cost"]) / g["sent"], 2) if g["sent"] else None
        g["usage"] = round(_usage_pct(g["cost"]), 1)
        del g["cost"]
        res.append(g)
    return res


# ---------------------------------------------------------------- Smart Apply first, Claude in Chrome when it stops

def fallback(conn: sqlite3.Connection) -> dict:
    from . import sa_fallback
    try:
        rows = sa_fallback.rows(conn)
    except (sqlite3.Error, TypeError, ValueError, json.JSONDecodeError) as e:
        log.info("fallback rows not read: %s", e)
        rows = []
    try:
        direct = sa_fallback.direct_rows(conn)
    except (sqlite3.Error, TypeError, ValueError) as e:
        log.info("direct rows not read: %s", e)
        direct = []

    def summary(rs: list[dict]) -> dict:
        done = [r for r in rs if r["state"] not in ("queued", "prefetched", "drafted", "filling")]
        return {"rows": rs, "n": len(rs), "sent": sum(1 for r in rs if r["sent"]), "finished": len(done),
                "usage": round(sum(r["usage_pct"] or 0 for r in rs), 2)}
    return {**summary(rows), "direct": summary(direct)}


def gather(cfg: Any, conn: sqlite3.Connection, *, now: datetime | None = None) -> dict:
    from . import home, intake
    now = (now or datetime.now()).astimezone()
    jobs: list[dict] = []
    try:
        with intake.open_pipeline_db(cfg) as pconn:
            jobs = home.applied_jobs(conn, pconn)
    except (FileNotFoundError, sqlite3.Error) as e:
        log.info("pipeline DB not read: %s", e)
    _, month_start, _ = home.month_starts(now)
    return {"now": now, "usage": usage_panel(cfg, now), "per_day": sent_per_day(jobs, now),
            "funnel": funnel(conn, month_start), "month": month_start.strftime("%B"),
            "sites": by_site(conn, now), "fallback": fallback(conn), "checks": _checks_weekly(conn)}


def _checks_weekly(conn: sqlite3.Connection) -> list[dict]:
    """The repeat-mistake measure (findings.weekly, 2026-12-16): holds and findings per 100 checked forms."""
    try:
        from . import findings
        return findings.weekly(conn, weeks=6)
    except Exception as e:  # noqa: BLE001
        log.info("weekly check measure not read: %s", e)
        return []
