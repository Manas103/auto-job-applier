"""The dashboard's home page data (Alex, 2026-12-15: "the best way to ask me one-time questions ... to-dos and when
they are due, stats like monthly applied and heard back").

Everything here only reads: Smart Apply's own tracker, and the pipeline's DB through `intake.open_pipeline_db`
(read-only). Four parts, each safe on its own (a missing table or file leaves that part empty, never the page):

- `todos`: what is waiting on Alex, soonest due first. Online assessments, interviews and offers (due date from the
  mail, `outcomes.due_at`, else about a week after it came); CAPTCHA / sign-in / email-code tabs (due when the form
  would expire, `tabs.expiry_s`); questions holding applications (due 4 days after the posting, the fresh window);
  do-it-yourself jobs (same window; Initech referrals flagged).
- `monthly`: this month against last month. Applied (the pipeline's `applied` events cover every application, his
  own included) by company tier and by lane; replies from `outcomes`; response rate of the month's applications;
  share applied within 1 h of discovery and the median time from posting to applied.
- `health`: paused or running, Claude login, boards watched / blocked / stale, last discovery, the Claude in Chrome
  trial's progress.
- usage of the week in percent (never dollars).
"""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .log import get_logger

log = get_logger("home")

TIERS = ("S", "A", "B", "C", "D")
# who sent it: submitted automatically by Smart Apply or by Claude in Chrome, by him from a form one of them filled,
# or by him by hand (no fill of ours reached Review)
LANES = (("smartapply", "Smart Apply"), ("chrome", "Claude in Chrome"), ("filled", "You, on our fill"),
         ("you", "You, by hand"))
REPLY_KINDS = ("rejection", "assessment", "interview", "offer")       # a reply beyond the automatic receipt
FRESH_DAYS = 4                    # apply within 4 days of posting (fresh-first, Alex 2026-11-15)
ACTION_WINDOW_DAYS = 21           # assessment / interview mails older than this are not to-dos any more
DEFAULT_ACTION_DAYS = 7           # a mail that names no date: about a week
SELF_MAX_AGE_DAYS = 30            # do-it-yourself postings older than this are left off the list
TAB_MAX_AGE_DAYS = 4
TAB_SUBS = {"captcha": "Solve the CAPTCHA", "code": "Enter the emailed code", "login": "Sign in",
            "signature": "Sign the form"}
KIND_LABEL = {"assessment": "Online assessment", "interview": "Interview", "offer": "Offer"}
# a later mail that says the step is done ("Thanks for taking the Visa ... Assessment")
DONE_RX = re.compile(r"thank(s| you) for (taking|completing|your time)|you (have )?completed|"
                     r"received your (assessment|submission|responses|video)|assessment (is )?complete", re.I)


# ---------------------------------------------------------------- time helpers

def _parse(ts: Any) -> datetime | None:
    """An aware datetime from an ISO stamp; naive stamps are local time."""
    s = str(ts or "").strip()
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.astimezone()


def _posted(date_posted: Any, first_seen: Any) -> datetime | None:
    """When the posting went up: the earlier of its posted date (a bare date counts from the end of that day, so it
    errs fresh, as intake does) and when the pipeline first saw it."""
    found = _parse(first_seen)
    s = str(date_posted or "").strip()
    posted = None
    if len(s) == 10:
        try:
            posted = datetime.fromisoformat(s).replace(hour=23, minute=59).astimezone()
        except ValueError:
            posted = None
    elif s:
        posted = _parse(s)
    cands = [d for d in (posted, found) if d is not None]
    return min(cands) if cands else None


def month_starts(now: datetime | None = None) -> tuple[datetime, datetime, datetime]:
    """Local midnight on the 1st of last month, this month and next month (aware, each with its own UTC offset)."""
    now = (now or datetime.now()).astimezone()
    this = datetime(now.year, now.month, 1).astimezone()
    last = datetime(now.year - (now.month == 1), 12 if now.month == 1 else now.month - 1, 1).astimezone()
    nxt = datetime(now.year + (now.month == 12), 1 if now.month == 12 else now.month + 1, 1).astimezone()
    return last, this, nxt


# ---------------------------------------------------------------- applied jobs (pipeline, read-only)

APPLIED_SQL = ("SELECT j.id, j.company, j.title, j.priority, j.date_posted, j.first_seen, MAX(e.ts) AS applied_at "
               "FROM job_events e JOIN jobs j ON j.id = e.job_id "
               "WHERE e.event = 'applied' AND j.flags LIKE '%\"applied\"%' GROUP BY j.id")

# Smart Apply's own submits; a Claude in Chrome submit carries "lane": "chrome" in its click event
LANE_SQL = ("SELECT a.job_id, MAX(CASE WHEN e.detail LIKE '%\"lane\": \"chrome\"%' THEN 2 ELSE 1 END) AS lane "
            "FROM app_events e JOIN applications a ON a.id = e.app_id "
            "WHERE e.event IN ('auto_submit_click', 'auto_submitted') "
            "OR (e.event = 'applied' AND e.detail LIKE '%\"source\": \"auto_submit\"%') GROUP BY a.job_id")
FILLED_SQL = ("SELECT DISTINCT a.job_id FROM app_events e JOIN applications a ON a.id = e.app_id "
              "WHERE e.event = 'ready_for_review'")


class _Tiers:
    """intake.job_tier, cached per company for one page."""

    def __init__(self, pconn: sqlite3.Connection):
        self.p = pconn
        self.cache: dict[str, str] = {}

    def __call__(self, company: str, priority: Any = None) -> str:
        if company not in self.cache:
            from .intake import job_tier
            try:
                self.cache[company] = job_tier(self.p, company, priority)
            except (sqlite3.Error, ValueError, TypeError):
                self.cache[company] = "C"
        return self.cache[company]


def applied_jobs(conn: sqlite3.Connection, pconn: sqlite3.Connection) -> list[dict]:
    """Every job the pipeline has as applied: id, company, tier, lane, applied_at, posted_at, found_at."""
    try:
        rows = pconn.execute(APPLIED_SQL).fetchall()
    except sqlite3.Error as e:
        log.info("applied jobs not read: %s", e)
        return []
    lanes = {int(r[0]): int(r[1]) for r in conn.execute(LANE_SQL)}
    filled = {int(r[0]) for r in conn.execute(FILLED_SQL)}
    tier = _Tiers(pconn)
    out = []
    for r in rows:
        at = _parse(r["applied_at"])
        if at is None:
            continue
        lane = {2: "chrome", 1: "smartapply"}.get(lanes.get(int(r["id"]), 0)) or (
            "filled" if int(r["id"]) in filled else "you")
        out.append({"id": int(r["id"]), "company": r["company"], "title": r["title"],
                    "tier": tier(r["company"], r["priority"]), "lane": lane, "applied_at": at,
                    "found_at": _parse(r["first_seen"]), "posted_at": _posted(r["date_posted"], r["first_seen"])})
    return out


# ---------------------------------------------------------------- this month vs last month

def _outcome_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for r in conn.execute("SELECT job_id, kind, received_at FROM outcomes"):
        at = _parse(r["received_at"])
        if at is not None:
            rows.append({"job_id": int(r["job_id"]), "kind": r["kind"], "at": at})
    return rows


def _median(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def period_stats(jobs: list[dict], outcomes: list[dict], start: datetime, end: datetime) -> dict:
    """One month: applications sent in it, replies received in it, and the response rate of its applications."""
    sent = [j for j in jobs if start <= j["applied_at"] < end]
    ids = {j["id"] for j in sent}
    got = [o for o in outcomes if start <= o["at"] < end]

    def jobs_with(kinds: tuple[str, ...], rows: list[dict]) -> int:
        return len({o["job_id"] for o in rows if o["kind"] in kinds})
    answered = {o["job_id"] for o in outcomes if o["kind"] in REPLY_KINDS and o["job_id"] in ids}
    fast = [j for j in sent if j["found_at"] and (j["applied_at"] - j["found_at"]) <= timedelta(hours=1)]
    lags = [max(0.0, (j["applied_at"] - j["posted_at"]).total_seconds() / 3600) for j in sent if j["posted_at"]]
    n = len(sent)
    return {
        "applied": n,
        "by_tier": {t: sum(1 for j in sent if j["tier"] == t) for t in TIERS},
        "by_lane": {k: sum(1 for j in sent if j["lane"] == k) for k, _ in LANES},
        "heard_back": jobs_with(REPLY_KINDS, got),
        "rejections": jobs_with(("rejection",), got),
        "assessments": jobs_with(("assessment",), got),
        "interviews": jobs_with(("interview",), got),
        "offers": jobs_with(("offer",), got),
        "confirmations": jobs_with(("confirmation",), got),
        "answered_of_sent": len(answered),
        "response_rate": round(100 * len(answered) / n, 1) if n else None,
        "within_1h": len(fast),
        "within_1h_pct": round(100 * len(fast) / n) if n else None,
        "median_hours_to_apply": _median(lags),
    }


def monthly(conn: sqlite3.Connection, pconn: sqlite3.Connection | None, *, now: datetime | None = None,
            jobs: list[dict] | None = None) -> dict:
    last, this, nxt = month_starts(now)
    if jobs is None:
        jobs = applied_jobs(conn, pconn) if pconn is not None else []
    outs = _outcome_rows(conn)
    return {"this": period_stats(jobs, outs, this, nxt), "last": period_stats(jobs, outs, last, this),
            "this_label": this.strftime("%B"), "last_label": last.strftime("%B"),
            "day_of_month": (now or datetime.now()).day}


# ---------------------------------------------------------------- to-dos

@dataclass
class Todo:
    kind: str                  # assessment | interview | offer | tab | question | self | referral | review
    title: str
    detail: str = ""
    due: datetime | None = None
    estimated: bool = False    # the due date is our guess, not the mail's or the form's
    links: list[tuple[str, str]] = field(default_factory=list)
    badge: str = ""

    def overdue(self, now: datetime) -> bool:
        return self.due is not None and self.due < now


def _job_info(pconn: sqlite3.Connection | None, job_ids: set[int]) -> dict[int, dict]:
    if pconn is None or not job_ids:
        return {}
    out: dict[int, dict] = {}
    ids = sorted(job_ids)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        try:
            rows = pconn.execute(f"SELECT id, url, date_posted, first_seen, flags, active FROM jobs WHERE id IN "
                                 f"({','.join('?' * len(chunk))})", chunk).fetchall()
        except sqlite3.Error:
            return out
        for r in rows:
            out[int(r["id"])] = {"url": r["url"], "posted_at": _posted(r["date_posted"], r["first_seen"]),
                                 "applied": '"applied"' in (r["flags"] or ""), "active": bool(r["active"])}
    return out


def _outcome_todos(conn: sqlite3.Connection, pipeline_url: str, now: datetime) -> list[Todo]:
    from .outcomes import ACTION_KINDS, gmail_link
    floor = now - timedelta(days=ACTION_WINDOW_DAYS)
    rows = [dict(r) for r in conn.execute("SELECT id, job_id, company, kind, received_at, msg_key, subject, due_at, "
                                          "due_text FROM outcomes ORDER BY received_at")]
    for r in rows:
        r["at"] = _parse(r["received_at"])
    rows = [r for r in rows if r["at"] is not None]
    rows.sort(key=lambda r: r["at"])
    latest: dict[tuple[int, str], dict] = {}
    for r in rows:
        if r["kind"] in ACTION_KINDS and r["at"] >= floor:
            latest[(r["job_id"], r["kind"])] = r
    out = []
    for (job_id, kind), r in latest.items():
        later = [x for x in rows if x["job_id"] == job_id and x["at"] > r["at"]]
        if DONE_RX.search(r["subject"] or "") or any(
                DONE_RX.search(x["subject"] or "") or x["kind"] == "rejection" or (x["kind"] == "offer" and kind != "offer")
                for x in later):
            continue                    # done, or the process ended
        due = _parse(r.get("due_at"))
        estimated = due is None
        if due is None:
            due = r["at"] + timedelta(days=DEFAULT_ACTION_DAYS)
        if due < now - timedelta(days=1):
            continue
        links = []
        mail = gmail_link(r["msg_key"])
        if mail:
            links.append(("mail", mail))
        if pipeline_url:
            links.append(("job", f"{pipeline_url.rstrip('/')}/job/{job_id}"))
        detail = (r["subject"] or "")[:140]
        if r.get("due_text"):
            detail += f' (mail says "{r["due_text"][:60]}")'
        out.append(Todo(kind, f"{KIND_LABEL.get(kind, kind.title())}: {r['company']}", detail, due, estimated, links))
    return out


def _tab_todos(cfg: Any, conn: sqlite3.Connection, now: datetime) -> list[Todo]:
    """CAPTCHA / email code / sign-in steps waiting for him, due when the form would expire."""
    from . import presence, tabs
    from .models import Application
    out: dict[int, Todo] = {}
    since = (now - timedelta(days=TAB_MAX_AGE_DAYS)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    for row in conn.execute("SELECT * FROM applications WHERE state='needs_human' AND target_id IS NOT NULL AND "
                            "target_id != '' AND updated_at >= ?", (since,)).fetchall():
        app = Application.from_row(row)
        try:
            cause = tabs.cause_of(conn, app)
        except Exception:  # noqa: BLE001
            continue
        if cause.kind != "you" or cause.sub not in TAB_SUBS:
            continue
        ended = conn.execute("SELECT ts FROM app_events WHERE app_id=? AND event IN ('needs_human','waiting_for_alex') "
                             "ORDER BY id DESC LIMIT 1", (app.id,)).fetchone()
        start = _parse(ended[0] if ended else app.updated_at) or now
        due = start + timedelta(seconds=tabs.expiry_s(cfg, app.ats, app.tab_url or app.url))
        out[app.id] = Todo("tab", f"{TAB_SUBS[cause.sub]}: {app.company}", app.title, due, False,
                           [("details", f"/app/{app.id}"), ("show the window", "/open-review")])
    for need in presence.waiting(conn):
        if need.app_id in out:
            continue
        try:
            app = Application.from_row(conn.execute("SELECT * FROM applications WHERE id=?", (need.app_id,)).fetchone())
        except Exception:  # noqa: BLE001
            continue
        start = datetime.fromtimestamp(float(need.since)).astimezone()
        due = start + timedelta(seconds=tabs.expiry_s(cfg, app.ats, app.tab_url or app.url))
        what = {"captcha": "Solve the CAPTCHA", "code": "Enter the emailed code"}.get(need.kind, "Finish the step")
        where = "your Chrome" if need.lane == "chrome" else "the SmartApply window"
        out[app.id] = Todo("tab", f"{what}: {app.company}", f"{app.title} (in {where})", due, False,
                           [("details", f"/app/{app.id}")])
    return list(out.values())


def _question_todos(cards: list[dict], info: dict[int, dict]) -> list[Todo]:
    out = []
    for i, c in enumerate(cards):
        posted = [info[a["job_id"]]["posted_at"] for a in c["apps"]
                  if a.get("job_id") in info and info[a["job_id"]]["posted_at"] is not None]
        due = min(posted) + timedelta(days=FRESH_DAYS) if posted else None
        names = ", ".join(sorted({a["company"] for a in c["apps"]}))
        out.append(Todo("question", f"Answer: {c['label'][:120]}", f"Holding {len(c['apps'])} job(s): {names[:160]}",
                        due, False, [("answer", f"#q-{i}")]))
    return out


def _self_todos(cfg: Any, conn: sqlite3.Connection, info: dict[int, dict], pipeline_url: str, now: datetime) -> list[Todo]:
    from .intake import referral_reason
    out = []
    for r in conn.execute("SELECT id, job_id, company, title, url, reason FROM applications WHERE state='self_apply'"):
        j = info.get(int(r["job_id"]))
        if j is not None and (j["applied"] or not j["active"]):
            continue
        posted = j["posted_at"] if j else None
        if posted is not None and now - posted > timedelta(days=SELF_MAX_AGE_DAYS):
            continue
        referral = referral_reason(r["company"], r["url"])
        links = [("posting", r["url"]), ("packet", f"/packet/{r['id']}")]
        if pipeline_url:
            links.append(("job", f"{pipeline_url.rstrip('/')}/job/{r['job_id']}"))
        title = f"{'Get the referral, then apply' if referral else 'Apply yourself'}: {r['company']}"
        out.append(Todo("referral" if referral else "self", title, f"{r['title']}. {(r['reason'] or '')[:120]}",
                        posted + timedelta(days=FRESH_DAYS) if posted else None, False, links,
                        badge="Initech referral" if referral else ""))
    return out


def todos(cfg: Any, conn: sqlite3.Connection, pconn: sqlite3.Connection | None, cards: list[dict], *,
          pipeline_url: str = "", now: datetime | None = None) -> list[Todo]:
    """Everything waiting on Alex, soonest due first (no due date last)."""
    now = (now or datetime.now()).astimezone()
    items: list[Todo] = []
    for part in (lambda: _outcome_todos(conn, pipeline_url, now), lambda: _tab_todos(cfg, conn, now)):
        try:
            items += part()
        except (sqlite3.Error, OSError) as e:
            log.info("to-do part skipped: %s", e)
    job_ids = {int(a["job_id"]) for c in cards for a in c["apps"] if a.get("job_id") is not None}
    job_ids |= {int(r[0]) for r in conn.execute("SELECT job_id FROM applications WHERE state='self_apply'")}
    info = _job_info(pconn, job_ids)
    items += _question_todos(cards, info)
    try:
        items += _self_todos(cfg, conn, info, pipeline_url, now)
    except sqlite3.Error as e:
        log.info("self-apply to-dos skipped: %s", e)
    items += _review_todos(conn)
    return order(items)


def _review_todos(conn: sqlite3.Connection) -> list[Todo]:
    """The daily random review PDFs not opened yet (daily_review.py, 2026-12-16)."""
    from . import daily_review
    out = []
    try:
        unread = daily_review.todo(conn)
    except sqlite3.Error:
        return out
    for d in unread:
        day = datetime.strptime(d["day"], "%Y-%m-%d")
        out.append(Todo("review", f"Read the daily review: {len(d['ids'])} of {d.get('sent', '?')} sent on "
                                  f"{day:%a %b} {day.day}",
                        "Every question and answer of applications picked at random across the day. Tell Claude the "
                        "number of anything wrong.", None, False, [("open PDF", f"/daily-review/{d['day']}.pdf")]))
    return out


def order(items: list[Todo]) -> list[Todo]:
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(items, key=lambda t: (t.due is None, t.due or far, t.title))


# ---------------------------------------------------------------- health

BLOCKED_FAILURES = 3              # the pipeline backs a board off after 3 failures in a row (watchlist.due_entries)
STALE_HOURS = 24


def health_strip(cfg: Any, conn: sqlite3.Connection, pconn: sqlite3.Connection | None, *,
                 now: datetime | None = None) -> dict:
    from . import chrome_trial, health, submit
    now = (now or datetime.now()).astimezone()
    out: dict[str, Any] = {"paused": submit.paused(), "pause_note": ""}
    if out["paused"]:
        try:
            out["pause_note"] = submit.PAUSE_FILE.read_text(encoding="utf-8").strip()[:120]
        except OSError:
            pass
    h = health.state(cfg)
    out["login"] = h.get("auth") or "unknown"
    out["login_checked"] = h.get("checked_at")
    out["login_since"] = h.get("since")
    out["boards"] = None
    out["last_found"] = out["last_source_run"] = None
    if pconn is not None:
        stale_floor = (now - timedelta(hours=STALE_HOURS)).astimezone(timezone.utc).isoformat(timespec="seconds")
        try:
            r = pconn.execute("SELECT COUNT(*), SUM(consecutive_failures >= ?), "
                              "SUM(consecutive_failures < ? AND (last_ok_at IS NULL OR last_ok_at < ?)) "
                              "FROM watchlist WHERE enabled=1", (BLOCKED_FAILURES, BLOCKED_FAILURES, stale_floor)).fetchone()
            out["boards"] = {"watched": int(r[0] or 0), "blocked": int(r[1] or 0), "stale": int(r[2] or 0)}
        except sqlite3.Error:
            pass
        for key, sql in (("last_found", "SELECT MAX(first_seen) FROM jobs"),
                         ("last_source_run", "SELECT MAX(ts) FROM source_runs WHERE ok=1")):
            try:
                out[key] = _parse(pconn.execute(sql).fetchone()[0])
            except sqlite3.Error:
                pass
    s = chrome_trial.settings(cfg)
    try:
        n = chrome_trial.count(conn)
    except sqlite3.Error:
        n = 0
    out["trial"] = {"enabled": bool(s.get("enabled")), "size": int(s.get("size") or 30), "n": n,
                    "label": "Claude in Chrome trial"}
    from . import cic_test
    t = cic_test.settings(cfg)
    if t.get("enabled"):
        try:
            n_test = len(cic_test._members(conn))
        except sqlite3.Error:
            n_test = 0
        cells = sum(len(v) for v in cic_test.GROUP_SETUPS.values())
        out["trial"] = {"enabled": True, "size": cells * int(t.get("per_cell") or 4), "n": n_test,
                        "label": "Claude in Chrome speed test"}
    return out


def usage(cfg: Any) -> dict:
    """The week's Claude usage in percent of the weekly limit (never dollars) and the hard cap."""
    from . import usage as u
    try:
        pct = u.week_pct(cfg)
    except Exception:  # noqa: BLE001
        pct = None
    try:
        cap = float(cfg.get("usage_hard_cap_pct", 70) or 70)
    except (TypeError, ValueError):
        cap = 70.0
    out = {"week_pct": pct, "cap_pct": cap, "today_pct": None, "daily_cap": None}
    try:
        caps = u.pipeline_caps(cfg)
        out["daily_cap"] = float(caps["daily_cap_pct"])
        out["today_pct"] = u.project_shares(cfg)[1]
    except Exception:  # noqa: BLE001
        pass
    return out


def annotate_cards(cards: list[dict], pconn: sqlite3.Connection | None, now: datetime | None = None) -> list[dict]:
    """Each question card gets `due` (the earliest waiting posting's fresh window, posting + 4 days) and `tier` (the
    best company tier waiting on it), and the cards are ordered for answering: still inside the window soonest first
    (better tier, then more jobs, on a tie), then the ones past it by tier (redesign 2026-12-15)."""
    now = (now or datetime.now()).astimezone()
    info = _job_info(pconn, {int(a["job_id"]) for c in cards for a in c["apps"] if a.get("job_id") is not None})
    tier = _Tiers(pconn) if pconn is not None else None
    for c in cards:
        posted = [info[a["job_id"]]["posted_at"] for a in c["apps"]
                  if a.get("job_id") in info and info[a["job_id"]]["posted_at"] is not None]
        c["due"] = min(posted) + timedelta(days=FRESH_DAYS) if posted else None
        if tier is not None and c["apps"]:
            c["tier"] = min((tier(a["company"]) for a in c["apps"]), key=lambda t: TIERS.index(t) if t in TIERS else 9)
    far = datetime.max.replace(tzinfo=timezone.utc)

    def rank(c: dict) -> tuple:
        t = TIERS.index(c["tier"]) if c.get("tier") in TIERS else 9
        late = c["due"] is not None and c["due"] < now
        return (late, c["due"] is None, (far if late else (c["due"] or far)), t, -len(c["apps"]))
    cards.sort(key=rank)
    return cards


# ---------------------------------------------------------------- what happened lately (the activity feed)

FEED_EVENTS = {
    "applied": ("good", "\u2713", "Sent"),
    "auto_submit_held": ("warn", "!", "Held before Submit"),
    "needs_human": ("warn", "!", "Stopped"),
    "failed": ("bad", "\u00d7", "Failed"),
    "ready_for_review": ("accent", "\u2022", "Filled to the last page"),
    "sa_fallback": ("accent", "\u2192", "Handed to Claude in Chrome"),
    "release_queued": ("", "+", "Started"),
    "popped_for_alex": ("warn", "!", "Popped up for you"),
    "question_answered_refill": ("accent", "\u21bb", "Refilling after your answer"),
    "skipped_by_human": ("", "\u2013", "Skipped"),
}


def friendly_reason(state: str | None, reason: str | None) -> str:
    """A hold reason in his words: 'Workday rate limit, retries by itself' instead of 'crash: HttpError: HTTP 429 (...)'."""
    r = (reason or "").strip()
    if not r:
        return ""
    if "429" in r:
        return "site rate limit, retries by itself"
    if re.search(r"PostingGone|posting.?gone|posting_closed|HTTP 404|no longer available", r, re.I):
        return "posting closed"
    if re.search(r"HTTP 403", r):
        return "site refused the request (403)"
    if r.startswith("crash:") or r.startswith(("ValueError", "HttpError")):
        return "crashed: " + re.sub(r"\s*\(https?://\S+\)", "", r.split(":", 1)[-1]).strip()[:70]
    from .tabs import REASON_CAUSES
    if r == "unanswered_required":
        return "a required question had no answer"
    if r == "login":
        return "sign-in needed"
    hit = REASON_CAUSES.get(r)
    return hit[2] if hit else r.replace("_", " ")


def activity(conn: sqlite3.Connection, *, limit: int = 14, hours: int = 48) -> list[dict]:
    """The latest notable events (newest first) for the home page's live feed."""
    since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    marks = ",".join("?" * len(FEED_EVENTS))
    rows = conn.execute(
        f"SELECT e.id, e.app_id, e.ts, e.event, e.detail, a.company, a.title, a.state, a.reason FROM app_events e "
        f"JOIN applications a ON a.id = e.app_id WHERE e.ts >= ? AND e.event IN ({marks}) "
        f"AND NOT (e.event = 'applied' AND e.detail LIKE '%already%') ORDER BY e.id DESC LIMIT ?",
        (since, *FEED_EVENTS, limit * 3)).fetchall()
    out, seen = [], set()
    for r in rows:
        k = (r["app_id"], r["event"])
        if k in seen:
            continue
        seen.add(k)
        tone, icon, text = FEED_EVENTS[r["event"]]
        detail = ""
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            d = {}
        if r["event"] == "needs_human":
            detail = friendly_reason("needs_human", d.get("reason") if isinstance(d, dict) else None) or ""
        elif r["event"] == "applied" and isinstance(d, dict):
            detail = {"auto_submit": "by itself", "human": "marked by you", "mail": "confirmation mail"}.get(
                str(d.get("source") or ""), "")
        elif r["event"] == "release_queued" and isinstance(d, dict):
            detail = "Claude in Chrome" if d.get("lane") == "chrome" else "Smart Apply"
        out.append({"app": r["app_id"], "at": _parse(r["ts"]), "tone": tone, "icon": icon, "text": text,
                    "detail": detail, "company": r["company"], "title": r["title"]})
        if len(out) >= limit:
            break
    return out


def now_counts(conn: sqlite3.Connection, jobs: list[dict], now: datetime) -> dict:
    """The home page's 'right now' numbers: sent today and this week, filling, queued."""
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week0 = day0 - timedelta(days=day0.weekday())
    c = dict(conn.execute("SELECT state, COUNT(*) FROM applications GROUP BY state").fetchall())
    return {"sent_today": sum(1 for j in jobs if j["applied_at"] >= day0),
            "sent_week": sum(1 for j in jobs if j["applied_at"] >= week0),
            "filling": int(c.get("filling", 0)),
            "queued": int(c.get("queued", 0)) + int(c.get("prefetched", 0)) + int(c.get("drafted", 0))}


def gather(cfg: Any, conn: sqlite3.Connection, *, pipeline_url: str = "", now: datetime | None = None) -> dict:
    """Everything the home page shows. The pipeline DB is opened once, read-only; a missing one empties its parts."""
    from . import intake, questions_inbox
    cards = questions_inbox.open_questions(conn)
    when = (now or datetime.now()).astimezone()
    try:
        cm = intake.open_pipeline_db(cfg)
        pconn = cm.__enter__()
    except (FileNotFoundError, sqlite3.Error) as e:
        log.info("pipeline DB not read: %s", e)
        cm, pconn = None, None
    try:
        annotate_cards(cards, pconn, when)
        jobs = applied_jobs(conn, pconn) if pconn is not None else []
        return {"cards": cards, "minutes": questions_inbox.minutes_estimate(cards),
                "todos": todos(cfg, conn, pconn, cards, pipeline_url=pipeline_url, now=now),
                "monthly": monthly(conn, pconn, now=now, jobs=jobs), "health": health_strip(cfg, conn, pconn, now=now),
                "usage": usage(cfg), "now": when, "right_now": now_counts(conn, jobs, when),
                "activity": activity(conn), "repeats": _repeats(conn)}
    finally:
        if cm is not None:
            cm.__exit__(None, None, None)


_REPEATS_CACHE: dict[str, Any] = {}


def _repeats(conn: sqlite3.Connection, *, max_age_s: float = 300) -> dict:
    """Repeat mistakes the checks keep catching (findings.py, 2026-12-16) and the weekly held-per-100 measure.
    Reading every check event and workdir takes about 0.8 s, so the result is kept for 5 minutes."""
    import time
    hit = _REPEATS_CACHE.get("v")
    if hit and time.monotonic() - _REPEATS_CACHE["t"] < max_age_s:
        return hit
    try:
        from . import findings
        v = {"groups": findings.repeats(conn, days=14), "weekly": findings.weekly(conn, weeks=2)}
    except Exception as e:  # noqa: BLE001
        log.info("repeat mistakes not read: %s", e)
        return {"groups": [], "weekly": []}
    _REPEATS_CACHE.update(v=v, t=time.monotonic())
    return v


def as_json(data: dict) -> str:
    """For /api/home (and debugging): datetimes as ISO strings."""
    def enc(o: Any) -> Any:
        if isinstance(o, datetime):
            return o.isoformat(timespec="seconds")
        if isinstance(o, Todo):
            return {**o.__dict__, "due": o.due.isoformat(timespec="seconds") if o.due else None}
        return str(o)
    return json.dumps({k: v for k, v in data.items()}, default=enc, ensure_ascii=False)
