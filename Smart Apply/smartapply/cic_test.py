"""Claude in Chrome speed test (Alex, 2026-12-15: "test out different applications using the splitting of the form
based on what each one is good at ... I also want you to do the improved Claude in Chrome version ... every single
site type should have these Claude in Chrome improvements").

Three setups, compared per site group on accuracy (graded field by field), speed, turns and usage:
  A  improved Claude in Chrome fills the whole form            (chrome_lane, playbook v2)
  B  split: Smart Apply's adapter does what it is reliable at   (chrome_lane + cic_help "prefill")
     (Workday: sign-in, My Information, My Experience; Greenhouse/Ashby: its one-page fill), then the same
     Claude in Chrome session does the rest
  C  Smart Apply alone                                          (the normal SmartApply worker)

Cells (`per_cell` jobs each, config `cic_test`): Workday A/B/C, Greenhouse+Ashby A/B/C, other sites A/C, Lever+Workable
A (his own Chrome: Smart Apply cannot submit there). `release.tick` asks `assign()` for every released job; jobs rotate
through their group's open setups in release order, so nobody picks which employer lands where. The first job of each
Claude in Chrome cell is a "measure" run: it records every field read twice (text and a half-size screenshot) against
the page's own read, and stops before the gate for my review (`smartapply cic-test --go APP`). The test ends at full
cells or `max_days` (toast); everything then routes as before. The gate and every check stay exactly as they are.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import db
from .config import Config
from .log import get_logger

log = get_logger(__name__)

EVENT = "cic_test"
DONE_EVENT = "cic_test_complete"
HOLD_EVENT = "cic_test_hold"
PLAYBOOK_VERSION = "v2.1.1-2026-12-15"   # v2.1: read in parts, SA_SEARCH_ENTER, Workday chips/uploads by sight;
# v2.1.1 (A and B alike): no tabs_close_mcp, a split start leaves its tab open
DEFAULTS = {"enabled": False, "per_cell": 4, "max_days": 5, "measure_first": True}

GROUP_NAMES = {"workday": "Workday", "gh_ashby": "Greenhouse and Ashby", "other": "Other sites",
               "lever_workable": "Lever and Workable"}
SETUP_NAMES = {"A": "Claude in Chrome alone", "B": "Split (Smart Apply, then Claude in Chrome)", "C": "Smart Apply alone"}
GROUP_SETUPS = {"workday": ("A", "B", "C"), "gh_ashby": ("A", "B", "C"), "other": ("A", "C"), "lever_workable": ("A",)}
NO_TEST_ATS = {"smartrecruiters"}           # his do-it-yourself pile (closed shadow DOM upload)


def settings(cfg: Config) -> dict[str, Any]:
    d = dict(DEFAULTS)
    sec = cfg.get("cic_test")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def group_of(ats: str | None) -> str | None:
    a = (ats or "").lower()
    if a in NO_TEST_ATS:
        return None
    if a == "workday":
        return "workday"
    if a in ("greenhouse", "ashby"):
        return "gh_ashby"
    if a in ("lever", "workable"):
        return "lever_workable"
    return "other"


def setups_for(ats: str | None) -> tuple[str, ...]:
    """The setups a job on this site can take part in. iCIMS (his own Chrome, never Smart Apply) takes only A."""
    from .submit import CHROME_LANE_ATS
    g = group_of(ats)
    if g is None:
        return ()
    if (ats or "").lower() in CHROME_LANE_ATS:
        return ("A",)
    return GROUP_SETUPS[g]


# ---------------------------------------------------------------- membership

def _members(conn: sqlite3.Connection) -> list[tuple[int, dict, str]]:
    out = []
    for r in conn.execute("SELECT app_id, detail, ts FROM app_events WHERE event=? ORDER BY id", (EVENT,)):
        try:
            d = json.loads(r[1] or "{}") or {}
        except (ValueError, TypeError):
            d = {}
        out.append((int(r[0]), d, r[2]))
    # one membership per application (a refill never enrolls twice; the first one counts)
    seen, uniq = set(), []
    for aid, d, ts in out:
        if aid not in seen:
            seen.add(aid)
            uniq.append((aid, d, ts))
    return uniq


def member(conn: sqlite3.Connection, app_id: int) -> dict:
    """{group, setup, ats, measure, device, where, playbook} or {} when the app is not in the test."""
    r = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event=? ORDER BY id LIMIT 1", (app_id, EVENT)).fetchone()
    if r is None:
        return {}
    try:
        return json.loads(r[0] or "{}") or {}
    except (ValueError, TypeError):
        return {}


def counted_members(conn: sqlite3.Connection) -> list[tuple[int, dict, str]]:
    """Members that count toward their cell: a skipped job (a duplicate, a PhD posting Alex skipped) gives its slot
    back and stays out of the review PDFs (2026-12-15: other/A was full with only 2 usable jobs)."""
    skipped = {r[0] for r in conn.execute("SELECT id FROM applications WHERE state='skipped'")}
    return [m for m in _members(conn) if m[0] not in skipped]


def cell_counts(conn: sqlite3.Connection) -> Counter:
    return Counter((d.get("group"), d.get("setup")) for _, d, _ in counted_members(conn))


def _started(conn: sqlite3.Connection) -> datetime | None:
    r = conn.execute("SELECT MIN(ts) FROM app_events WHERE event=?", (EVENT,)).fetchone()
    if not r or not r[0]:
        return None
    try:
        t = datetime.fromisoformat(r[0])
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _all_full(cfg: Config, conn: sqlite3.Connection) -> bool:
    n = int(settings(cfg)["per_cell"])
    counts = cell_counts(conn)
    return all(counts[(g, s)] >= n for g, ss in GROUP_SETUPS.items() for s in ss)


def active(cfg: Config, conn: sqlite3.Connection, *, now: datetime | None = None) -> bool:
    s = settings(cfg)
    if not s["enabled"]:
        return False
    if conn.execute("SELECT 1 FROM app_events WHERE event=? LIMIT 1", (DONE_EVENT,)).fetchone():
        return False
    t0 = _started(conn)
    now = now or datetime.now(timezone.utc)
    expired = t0 is not None and (now - t0).total_seconds() > float(s["max_days"]) * 86400
    if expired or _all_full(cfg, conn):
        last = conn.execute("SELECT app_id FROM app_events WHERE event=? ORDER BY id DESC LIMIT 1", (EVENT,)).fetchone()
        if last:
            db.add_event(conn, int(last[0]), DONE_EVENT, detail={"why": "time limit" if expired else "every cell full",
                                                                  "cells": {f"{g}/{st}": n for (g, st), n in cell_counts(conn).items()}})
            try:
                from . import notify
                notify.toast(cfg, "Claude in Chrome speed test", "Every test job is in. The review PDFs are on the "
                                                                 "Trial page once the last ones finish.")
            except Exception as e:  # noqa: BLE001
                log.info("test toast failed: %s", e)
        return False
    return True


def assign(cfg: Config, conn: sqlite3.Connection, ats: str | None) -> tuple[str, str] | None:
    """(group, setup) the next job on this site goes to, or None (not in the test: the cell is full or the site is
    excluded). Rotation per group in release order: the setup after the group's last one that still has room."""
    if not active(cfg, conn):
        return None
    ss = setups_for(ats)
    if not ss:
        return None
    g = group_of(ats)
    n = int(settings(cfg)["per_cell"])
    counts = cell_counts(conn)
    order = GROUP_SETUPS[g]
    last = next((d.get("setup") for _, d, _ in reversed(_members(conn)) if d.get("group") == g), None)
    start = (order.index(last) + 1) if last in order else 0
    for k in range(len(order)):
        s = order[(start + k) % len(order)]
        if s in ss and counts[(g, s)] < n and not measure_pending(conn, g, s):
            return g, s
    return None


MEASURED_EVENT = "cic_test_measured"


def measured(conn: sqlite3.Connection, app_id: int) -> bool:
    """Has this measure run been read (cic-test --go or --measured)?"""
    return conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event=? LIMIT 1", (app_id, MEASURED_EVENT)).fetchone() is not None


def held_for_reading(conn: sqlite3.Connection) -> set[int]:
    """Measure runs held before the gate and not read yet: their tabs are kept (never closed for low memory)."""
    held = {r[0] for r in conn.execute("SELECT DISTINCT app_id FROM app_events WHERE event=?", (HOLD_EVENT,))}
    return {a for a in held if not measured(conn, a)}


def measure_pending(conn: sqlite3.Connection, group: str, setup: str) -> bool:
    """A cell's measure run not yet read by me: its cell takes no more jobs until it is (the playbook is set from what
    the measure runs show, then frozen; Smart Apply's cell C keeps going). Marked read by `cic-test --go` or
    `--measured`."""
    for aid, d, _ in _members(conn):
        if d.get("group") == group and d.get("setup") == setup and d.get("measure"):
            if not conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event=? LIMIT 1",
                                (aid, MEASURED_EVENT)).fetchone():
                return True
    return False


def enroll(cfg: Config, conn: sqlite3.Connection, app_id: int, ats: str | None, group: str, setup: str) -> dict:
    from .chrome_trial import device_for
    detail: dict[str, Any] = {"group": group, "setup": setup, "ats": ats, "playbook": PLAYBOOK_VERSION}
    if setup in ("A", "B"):
        device, where = device_for(cfg, ats or "")
        first = cell_counts(conn)[(group, setup)] == 0
        detail.update(device=device, where=where, measure=bool(settings(cfg)["measure_first"]) and first)
    db.add_event(conn, app_id, EVENT, detail=detail)
    return detail


def is_chrome(setup: str | None) -> bool:
    return setup in ("A", "B")


# ---------------------------------------------------------------- measuring

_LOG_RUN = re.compile(r"^==== claude run (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", re.M)


def session_counts(workdir: Path, since: str | None = None) -> dict[str, int]:
    """Tool use of the Chrome-lane sessions in chrome_lane.log (runs started at or after `since`, local time):
    screenshots, batches, actions by element reference vs by coordinates, page reads, turns."""
    p = Path(workdir) / "chrome_lane.log"
    out = Counter()
    if not p.exists():
        return dict(out)
    text = p.read_text(encoding="utf-8", errors="ignore")
    chunks = _LOG_RUN.split(text)
    # [pre, ts1, body1, ts2, body2, ...]
    for i in range(1, len(chunks) - 1, 2):
        ts, body = chunks[i], chunks[i + 1]
        if since and ts < since:
            continue
        for line in body.splitlines():
            if not line.startswith("{"):
                continue
            try:
                j = json.loads(line)
            except ValueError:
                continue
            if j.get("type") != "assistant":
                continue
            for b in (j.get("message") or {}).get("content") or []:
                if b.get("type") != "tool_use":
                    continue
                _count_call(out, b.get("name", ""), b.get("input") or {})
    return dict(out)


def _count_call(out: Counter, name: str, inp: dict) -> None:
    short = name.replace("mcp__claude-in-chrome__", "")
    out["calls"] += 1
    if short == "browser_batch":
        out["batches"] += 1
        for st in inp.get("actions") or []:
            if isinstance(st, dict):
                _count_call(out, str(st.get("name") or ""), st.get("input") or {})
        return
    if short == "computer":
        act = str(inp.get("action") or "")
        if act in ("screenshot", "zoom"):
            out["screenshots"] += 1
        elif act in ("left_click", "double_click", "triple_click", "right_click", "hover", "scroll_to"):
            out["by_ref" if inp.get("ref") else "by_coordinates"] += 1
        elif act == "scroll":
            out["scrolls"] += 1
        elif act in ("type", "key"):
            out["typing"] += 1
    elif short == "form_input":
        out["by_ref"] += 1
    elif short in ("read_page", "get_page_text", "find"):
        out["text_reads"] += 1
    elif short == "javascript_tool" and "SA_READ_FORM" in str(inp.get("text") or ""):
        out["form_reads"] += 1


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def page_reads(workdir: Path) -> list[dict]:
    """The page's own reads captured by the guard hook (page_reads.jsonl), oldest first."""
    p = Path(workdir) / "page_reads.jsonl"
    out = []
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def compare_reads(workdir: Path) -> list[dict]:
    """Measure runs: each field CiC read from text and from a screenshot (reading_check.json) against the page's own
    read taken right after (page_reads.jsonl, same page). One row per field: {page, label, kind, truth, text,
    screenshot, text_ok, screenshot_ok}."""
    rc = Path(workdir) / "reading_check.json"
    try:
        pages = json.loads(rc.read_text(encoding="utf-8")).get("pages") or []
    except (OSError, ValueError, AttributeError):
        return []
    reads = page_reads(workdir)
    rows = []
    for pg in pages:
        truth_read = _matching_read(reads, pg)
        truth = {}
        for f in (truth_read or {}).get("fields") or []:
            if isinstance(f, list) and len(f) >= 4:
                truth.setdefault(_norm(f[1]), str(f[3]))
        page_rows = []
        for f in pg.get("fields") or []:
            lab = _norm(f.get("label"))
            t = truth.get(lab)
            if t is None:
                t = next((v for k, v in truth.items() if k and lab and (k in lab or lab in k)), None)
            if t is None:
                continue
            page_rows.append({"page": pg.get("page"), "label": f.get("label"), "kind": f.get("kind"), "truth": t,
                              "text": f.get("text"), "screenshot": f.get("screenshot"),
                              "text_ok": _same_value(f.get("text"), t),
                              "screenshot_ok": _same_value(f.get("screenshot"), t)})
        if _stale_truth(page_rows):
            for r in page_rows:
                r.update(stale=True, text_ok=None, screenshot_ok=None)
        rows.extend(page_rows)
    return rows


def _stale_truth(page_rows: list[dict]) -> bool:
    """The page read was taken before the page was filled (CiC called the read early, not after its two readings):
    on half or more of the page's fields, at least 3, text and screenshot agree with each other and both differ from
    the read. Such a page is not scored."""
    both = [r for r in page_rows if not r["text_ok"] and not r["screenshot_ok"]
            and _norm(r["text"]) and _same_value(r["text"], str(r["screenshot"] or ""))]
    return len(both) >= 3 and 2 * len(both) >= len(page_rows)


def _matching_read(reads: list[dict], pg: dict) -> dict | None:
    """The page read for this page: the first read after the reading check was written for it, else by URL."""
    want_url = str(pg.get("url") or "")
    best = None
    for r in reads:
        if want_url and str(r.get("url") or "").split("?")[0] == want_url.split("?")[0]:
            best = r
    return best or (reads[min(int(pg.get("index") or 0), len(reads) - 1)] if reads else None)


def _same_value(seen: Any, truth: str) -> bool:
    a, b = _norm(seen), _norm(truth)
    if not b:
        return a in ("", "blank", "empty", "none", "not selected", "select one")
    return a == b or (len(b) > 3 and (b in a or a in b))


# ---------------------------------------------------------------- report

def _usage_pct(cost_usd: float) -> float:
    from .rescue_ab import _usage_pct as pct
    return pct(cost_usd)


def _local(ts: str) -> str:
    try:
        t = datetime.fromisoformat(ts)
        return t.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts


def rows(conn: sqlite3.Connection) -> list[dict]:
    from .chrome_trial import _events, _has_table, _minutes
    out = []
    for aid, d, ts in _members(conn):
        app = conn.execute("SELECT * FROM applications WHERE id=?", (aid,)).fetchone()
        if app is None:
            continue
        ev = _events(conn, aid)
        names = [e for e, _, _ in ev]
        reached = any(e == "ready_for_review" for e in names)
        submitted = next((t for e, _, t in ev if e == "auto_submitted"), None) or (
            next((t for e, _, t in ev if e == "applied"), None) if app["state"] == "applied" else None)
        first_review = next((t for e, _, t in ev if e == "ready_for_review"), None)
        fill_start = next((t for e, _, t in ev if e in ("fill_started", "filling")), None)
        cost = conn.execute("SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(num_turns),0), COALESCE(SUM(duration_s),0) "
                            "FROM costs WHERE app_id=? AND ts >= ?", (aid, ts)).fetchone()
        checks = [p for e, dd, _ in ev if e in ("precheck_form", "precheck_model") for p in (dd.get("problems") or [])]
        helpers = [dd.get("kind") for e, dd, _ in ev if e == "cic_help"]
        mail = conn.execute("SELECT 1 FROM outcomes WHERE job_id=? AND kind='confirmation' LIMIT 1",
                            (app["job_id"],)).fetchone() if _has_table(conn, "outcomes") else None
        counts = session_counts(Path(app["workdir"]), _local(ts)) if is_chrome(d.get("setup")) else {}
        mism = sum(int((dd or {}).get("n") or 0) for e, dd, _ in ev if e == "cic_read_mismatch")
        out.append({"app": aid, "company": app["company"], "title": app["title"], "ats": d.get("ats") or app["ats"],
                    "group": d.get("group"), "setup": d.get("setup"), "measure": bool(d.get("measure")),
                    "state": app["state"], "reason": app["reason"], "reached_review": reached,
                    "submitted": bool(submitted), "confirmation_mail": bool(mail),
                    "minutes_to_review": _minutes(fill_start or ts, first_review),
                    "minutes_to_submit": _minutes(ts, submitted),
                    "turns": int(cost[1]), "model_minutes": round(float(cost[2]) / 60, 1),
                    "usage_pct": round(_usage_pct(float(cost[0])), 3), "helpers": [h for h in helpers if h],
                    "check_problems": checks[:8], "read_mismatches": mism, **{f"n_{k}": v for k, v in counts.items()}})
    return out


def report(conn: sqlite3.Connection) -> dict:
    rs = rows(conn)
    cells: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rs:
        cells[(r["group"], r["setup"])].append(r)

    def med(xs):
        xs = sorted(x for x in xs if x is not None)
        return xs[len(xs) // 2] if xs else None
    per = {}
    for (g, s), group in sorted(cells.items(), key=lambda kv: (str(kv[0][0]), str(kv[0][1]))):
        speed = [r for r in group if not r["measure"]] or group      # measure runs read every field twice
        per[f"{g}/{s}"] = {"n": len(group), "reached_review": sum(r["reached_review"] for r in group),
                           "submitted": sum(r["submitted"] for r in group),
                           "confirmed_by_mail": sum(r["confirmation_mail"] for r in group),
                           "held_by_checks": sum(1 for r in group if r["check_problems"]),
                           "median_minutes_to_review": med(r["minutes_to_review"] for r in speed),
                           "median_turns": med(r["turns"] for r in speed),
                           "usage_pct": round(sum(r["usage_pct"] for r in group), 3),
                           "median_screenshots": med(r.get("n_screenshots", 0) for r in speed) if is_chrome(s) else None}
    return {"n": len(rs), "cells": per, "rows": rs}


# ---------------------------------------------------------------- live status file (temporary, Alex 2026-12-15)

STATUS_MD = "SPEED_TEST_STATUS.md"     # in the Smart Apply folder; delete it when the speed test ends


def _last(conn: sqlite3.Connection, app_id: int, event: str) -> dict:
    r = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event=? ORDER BY id DESC LIMIT 1",
                     (app_id, event)).fetchone()
    try:
        return (json.loads(r[0]) if r and r[0] else {}) or {}
    except (ValueError, TypeError):
        return {}


def _short(x: Any, n: int = 110) -> str:
    s = " ".join(str(x or "").split()).replace("|", "/").replace("—", ",").replace("–", "-")
    return s if len(s) <= n else s[: n - 3] + "..."


def plain_status(conn: sqlite3.Connection, r: dict) -> tuple[str, str]:
    """(status in plain words, what it waits on: "" / "you" / "claude")."""
    st, aid = r["state"], r["app"]
    if st == "applied":
        return ("Submitted" + (", confirmation email in" if r["confirmation_mail"] else "")), ""
    if st == "skipped":
        why = _last(conn, aid, "duplicate").get("why") or "skipped"
        return f"Skipped ({_short(why, 60)}); its slot was freed", ""
    if st in ("queued", "prefetched", "drafted"):
        return "In line to fill", ""
    if st == "filling":
        return "Filling now", ""
    if st == "ready_for_review":
        if aid in held_for_reading(conn):
            return "At Review; Claude reads every answer before the gate (measure run)", "claude"
        held = conn.execute("SELECT event, detail FROM app_events WHERE app_id=? AND event LIKE 'auto_submit%' "
                            "ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
        if held and held[0] == "auto_submit_held":
            try:
                why = (json.loads(held[1]) or {}).get("why") or []
            except (ValueError, TypeError):
                why = []
            return "At Review, held: " + _short("; ".join(map(str, why)) or "a check flagged it"), "claude"
        return "At Review; checks running", ""
    if st == "needs_human":
        d = _last(conn, aid, "needs_human")
        left = d.get("left") or []
        labels = [(x.get("label") or x.get("question")) if isinstance(x, dict) else x for x in left]
        notes = [n for n in d.get("notes") or [] if not str(n).startswith(("guard aborted", "claude success"))]
        if not labels:      # Smart Apply's own report names the field it left and why
            app = conn.execute("SELECT workdir FROM applications WHERE id=?", (aid,)).fetchone()
            try:
                fr = json.loads((Path(app[0]) / "fill_report.json").read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                fr = {}
            labels = [f"{f.get('label')} ({_short(f.get('note'), 70)})" for f in fr.get("fields") or []
                      if f.get("status") in ("left_for_human", "failed") and f.get("label") != "page"
                      and not str(f.get("note") or "").startswith("submit-like label")]
        flagged = _last(conn, aid, "audit_fill").get("flagged") or []
        labels += [f"check flagged {x.get('label')}" for x in flagged if isinstance(x, dict)][:1]
        what = "; ".join(_short(x, 110) for x in labels[:2] if x) or _short(notes[0] if notes else "", 140)
        reason = (r.get("reason") or d.get("reason") or "").replace("_", " ")
        return f"Stopped ({reason})" + (f": {what}" if what else ""), "you"
    if st == "failed":
        return "Failed: " + _short(r.get("reason"), 100), "claude"
    return st, ""


def status_markdown(cfg: Config, conn: sqlite3.Connection) -> str:
    rs = rows(conn)
    n_cell = int(settings(cfg)["per_cell"])
    counts = cell_counts(conn)
    now = datetime.now().astimezone()
    try:
        from . import usage
        week = usage.week_pct(cfg)
    except Exception:  # noqa: BLE001
        week = None
    out = ["# Speed test status (temporary)", "",
           f"Updated {now.strftime('%a %b %d, %I:%M %p').replace(' 0', ' ')} (every 2 minutes, while Smart Apply runs). "
           f"Playbook {PLAYBOOK_VERSION}. Weekly usage: {week if week is not None else '?'}%.", "",
           "- **A**: Claude in Chrome alone", "- **B**: split (Smart Apply's part first, then Claude in Chrome)",
           "- **C**: Smart Apply alone", "",
           f"Each cell takes {n_cell} jobs; a skipped job (duplicate, PhD-only) gives its slot back.", "",
           "## Cells", "",
           "| Site group | Setup | Jobs | Submitted | At Review | Stopped | Median min to Review | Usage (% of week) |",
           "|---|---|---|---|---|---|---|---|"]
    by = defaultdict(list)
    for r in rs:
        by[(r["group"], r["setup"])].append(r)
    for g, ss in GROUP_SETUPS.items():
        for s in ss:
            grp = [r for r in by.get((g, s), []) if r["state"] != "skipped"]
            mins = sorted(r["minutes_to_review"] for r in grp if r["minutes_to_review"] is not None)
            out.append(f"| {GROUP_NAMES[g]} | {s} | {counts[(g, s)]} of {n_cell} | {sum(r['submitted'] for r in grp)} | "
                       f"{sum(1 for r in grp if r['state'] == 'ready_for_review')} | "
                       f"{sum(1 for r in grp if r['state'] in ('needs_human', 'failed'))} | "
                       f"{mins[len(mins) // 2] if mins else '-'} | {round(sum(r['usage_pct'] for r in grp), 2)} |")
    waiting = []
    out += ["", "## Every job", "", "| Group / setup | Company | Role | Status | Min | Usage % |", "|---|---|---|---|---|---|"]
    for g in GROUP_SETUPS:
        for r in [x for x in rs if x["group"] == g]:
            words, who = plain_status(conn, r)
            if who == "you":
                waiting.append(f"- {r['company']} ({GROUP_NAMES[g]}, {r['setup']}): {words}")
            mins = r["minutes_to_submit"] or r["minutes_to_review"]
            out.append(f"| {GROUP_NAMES[g]} / {r['setup']} | {_short(r['company'], 30)} | {_short(r['title'], 45)} | "
                       f"{words} | {mins if mins is not None else '-'} | {r['usage_pct']} |")
    out += ["", "## Stopped jobs (Claude looks at each; some need your answer)", ""] + (waiting or ["- none"])
    return "\n".join(out) + "\n"


def _fallback_markdown(conn: sqlite3.Connection) -> str:
    """The Smart Apply then Claude in Chrome fallback test (sa_fallback.py), when it has started."""
    try:
        from . import sa_fallback
        rs = sa_fallback.rows(conn)
    except Exception:  # noqa: BLE001
        return ""
    if not rs:
        return ""
    lines = ["", "## Smart Apply stops redone by Claude in Chrome (fallback test)", "",
             "| Company | Site | Why Smart Apply stopped | Claude in Chrome | Usage % |", "|---|---|---|---|---|"]
    for r in rs:
        out = "Submitted" if r["sent"] else f"{r['state']} {str(r['reason'] or '')[:40]}".strip()
        lines.append(f"| {r['company']} | {r['ats'] or '-'} | {str(r['sa_reason'])[:60]} | {out} | {r['usage_pct']} |")
    return "\n".join(lines) + "\n"


def write_status(cfg: Config, conn: sqlite3.Connection, path: Path | None = None) -> Path:
    from .paths import PROJECT_ROOT
    path = path or (PROJECT_ROOT / STATUS_MD)
    text = status_markdown(cfg, conn) + _fallback_markdown(conn)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    if old.split("\n", 3)[3:] != text.split("\n", 3)[3:] or not old:     # line 3 is the time: rewrite on change
        path.write_text(text, encoding="utf-8")
    return path
