"""A/B test of the cleanup pass (Alex, 2026-12-03).

Every fill that stops as needs_human (adapter_error / unanswered_required) is a "stuck application". Each one is
assigned once, at random by its id, to an arm and keeps it on refills:

- A (current): the browser agent runs only when every leftover is a control the adapter could not operate
  (`filler.rescue_items`); anything that reads as his means no run.
- B (wide): every leftover that is not truly his (knock-out, essay, password, CAPTCHA, attestation) goes to the agent,
  including "no option matches" / "not in list" / answer-check complaints, even when other leftovers stay his; the
  agent also gets his standing answer rules (AUDIT.md), Workday hints and more turns; a ready report is not undone by
  the original fill's stale page-error rows.

Assignment stops once both arms hold `per_arm` applications; after that everything runs as arm A until he decides.
`smartapply rescue-ab` prints the comparison.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from typing import Any

from . import db, tracker
from .config import Config
from .log import get_logger

log = get_logger(__name__)

EVENT = "rescue_ab"
DONE_EVENT = "rescue_ab_complete"
ARMS = ("A", "B")


def settings(cfg: Config) -> dict:
    rc = cfg.get("rescue")
    rc = rc.to_dict() if hasattr(rc, "to_dict") else dict(rc or {})
    ab = dict(rc.get("ab") or {})
    return {"enabled": bool(ab.get("enabled", False)), "per_arm": int(ab.get("per_arm", 15)),
            "wide_max_items": int(ab.get("wide_max_items", 20)), "wide_max_turns": int(ab.get("wide_max_turns", 100))}


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    out = {a: 0 for a in ARMS}
    for r in conn.execute("SELECT detail FROM app_events WHERE event=? GROUP BY app_id", (EVENT,)):
        arm = _arm_of(r[0])
        if arm in out:
            out[arm] += 1
    return out


def _arm_of(detail: Any) -> str | None:
    if isinstance(detail, dict):
        return detail.get("arm")
    m = re.search(r'"arm":\s*"([AB])"', str(detail or ""))
    return m.group(1) if m else None


def existing_arm(conn: sqlite3.Connection, app_id: int) -> str | None:
    r = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event=? ORDER BY id LIMIT 1",
                     (app_id, EVENT)).fetchone()
    return _arm_of(r[0]) if r else None


def _hash_arm(app_id: int) -> str:
    return ARMS[hashlib.sha256(f"rescue-ab:{app_id}".encode()).digest()[0] % 2]


def assign(cfg: Config, conn: sqlite3.Connection, app_id: int, *, detail: dict | None = None) -> str:
    """The arm for this stuck application ('A' or 'B'). Sticky; 'A' once the test is full or off."""
    s = settings(cfg)
    have = existing_arm(conn, app_id)
    if have:
        return have
    if not s["enabled"]:
        return "A"
    c = counts(conn)
    open_arms = [a for a in ARMS if c[a] < s["per_arm"]]
    if not open_arms:
        return "A"
    arm = _hash_arm(app_id)
    if arm not in open_arms:
        arm = open_arms[0]
    tracker.note(conn, app_id, EVENT, {"arm": arm, **(detail or {})})
    c[arm] += 1
    if all(c[a] >= s["per_arm"] for a in ARMS):
        _announce_done(cfg, conn, app_id, c)
    return arm


def _announce_done(cfg: Config, conn: sqlite3.Connection, app_id: int, c: dict) -> None:
    if conn.execute("SELECT 1 FROM app_events WHERE event=? LIMIT 1", (DONE_EVENT,)).fetchone():
        return
    tracker.note(conn, app_id, DONE_EVENT, {"counts": c})
    try:
        from .notify import toast
        toast(cfg, "Cleanup A/B test is full", f"{c['A']} vs {c['B']} stuck applications. Ask Claude for the result.",
              tag="rescue-ab")
    except Exception as e:  # noqa: BLE001
        log.info("A/B toast not shown: %s", e)


# ------------------------------------------------------------------------------------------------ the comparison

_PER_PCT: list[float] = []


def _usage_pct(cost_usd: float) -> float:
    """Recorded cost -> % of the weekly limit, at the pipeline config's `usage.dollars_per_percent` (20 since
    2026-12-15: measured $19 to $25 per 1%; it was 12 here and 11 there before)."""
    if not _PER_PCT:            # read once per process (report loops call this per row)
        from .usage import PIPELINE_DEFAULTS
        try:
            from .config import load_config
            from .usage import pipeline_caps
            _PER_PCT.append(float(pipeline_caps(load_config(None))["dollars_per_percent"]))
        except Exception:  # noqa: BLE001
            _PER_PCT.append(float(PIPELINE_DEFAULTS["dollars_per_percent"]))
    return cost_usd / max(0.01, _PER_PCT[0])


def outcome(conn: sqlite3.Connection, app_id: int) -> dict:
    a = conn.execute("SELECT company, title, ats, state, reason FROM applications WHERE id=?", (app_id,)).fetchone()
    evs = db.events_for_app(conn, app_id)
    names = [e["event"] for e in evs]
    first = next(e for e in evs if e["event"] == EVENT)
    after = [e for e in evs if e["id"] > first["id"]]
    rescued = [e for e in after if e["event"] == "rescue_done"]
    cost = conn.execute("SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(duration_s),0), COUNT(*) FROM costs "
                        "WHERE app_id=? AND purpose='rescue' AND ts>=?", (app_id, first["ts"])).fetchone()
    flagged = sum(1 for e in after if e["event"] == "audit_fill")
    held = sum(1 for e in after if e["event"] in ("auto_submit_held", "precheck_form", "precheck_model")
               and "pass" not in str(e.get("detail") or "").lower()[:40])
    # the fix before Submit (2026-12-04) is not part of either arm: reported so each arm reads with and without it
    check_fix = any(e["event"] == "precheck_fix_start" for e in after)
    corrections = conn.execute("SELECT COUNT(*) FROM corrections WHERE app_id=? AND kind != 'added'",
                               (app_id,)).fetchone()[0]
    if "auto_submit_click" in [e["event"] for e in after] and a["state"] == "applied":
        result = "submitted automatically"
    elif a["state"] == "applied":
        result = "submitted by Alex"
    elif any(e["event"] == "rescue_done" and (e.get("detail") or {}).get("status") == "ready_for_review" for e in after) \
            or a["state"] == "ready_for_review":
        last_held = next((e for e in reversed(after) if e["event"] == "auto_submit_held"), None)
        result = "reached Review"
        if last_held is not None:
            why = "; ".join((last_held.get("detail") or {}).get("why") or [])[:80]
            result = f"reached Review, then held by the gate ({why})"
    else:
        result = f"waiting on Alex ({a['state']}: {a['reason']})"
    return {"app": app_id, "company": a["company"], "title": a["title"], "ats": a["ats"], "arm": _arm_of(first["detail"]),
            "rescue_runs": len(rescued), "usage_pct": _usage_pct(cost[0]), "minutes": cost[1] / 60.0,
            "answer_check_flags": flagged, "held_by_checks": held, "his_corrections": corrections, "check_fix": check_fix,
            "result": result, "events": names[-1:]}


def report(conn: sqlite3.Connection) -> dict:
    ids = [r[0] for r in conn.execute("SELECT DISTINCT app_id FROM app_events WHERE event=? ORDER BY app_id", (EVENT,))]
    rows = [outcome(conn, i) for i in ids]
    summary = {}
    for arm in ARMS:
        rs = [r for r in rows if r["arm"] == arm]
        n = len(rs) or 1
        auto = sum(r["result"] == "submitted automatically" for r in rs)
        review = sum(r["result"] in ("submitted automatically", "reached Review") for r in rs)
        summary[arm] = {"stuck": len(rs), "submitted_automatically": auto, "freed_without_him": review,
                        "freed_pct": round(100 * review / n), "rescue_runs": sum(r["rescue_runs"] for r in rs),
                        "usage_pct": round(sum(r["usage_pct"] for r in rs), 3),
                        "minutes": round(sum(r["minutes"] for r in rs), 1),
                        "answer_check_flags": sum(r["answer_check_flags"] for r in rs),
                        "held_by_checks": sum(r["held_by_checks"] for r in rs),
                        "freed_after_check_fix": sum(r["check_fix"] and r["result"] in
                                                     ("submitted automatically", "reached Review") for r in rs),
                        "his_corrections": sum(r["his_corrections"] for r in rs)}
    return {"summary": summary, "rows": rows}
