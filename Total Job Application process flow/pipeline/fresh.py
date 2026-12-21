"""Fresh-first: apply to new postings within `fresh.max_age_days` (4) of going up.

Alex, 2026-11-15: of 212 applied jobs only 2 went in within 4 days of posting (median 41 days). Discovery takes about
a day; the delay was his approval (median 13.6 days) and fills drawn from an old backlog. So, every few minutes while
`serve` runs:

- auto-approve: pinged jobs no older than `max_age_days` from tiers in `auto_tiers` (S, A) are approved and queued
  with no cap check. Tiers in `capped_tiers` (B) are approved only while the usage brake's full gate is open
  (project and daily caps), so B gets what the cap allows. Newest first, best tier first.
- archive stale: pinged jobs from `stale_tiers` (B, C) older than `stale_days` (14) move to ignored with event
  `ignored_stale`. Reversible: approve them from the dashboard as usual. S and A pings are never archived.

Age is measured from the earlier of the listing's `date_posted` and our `first_seen`.
Jobs of `cap_exempt_tiers` (S, A) also skip the project and daily caps in the worker (still stop at the hard cap).

Low priority (Alex, 2026-12-14/15; order S > A > B > C > older still-open > D), each only while nothing better
waits (`waiting`: a non-D job approved or building here, or finished and not yet picked up by Smart Apply) and the
usage brake's full gate is open, so they use leftover daily capacity only:

- older still-open (`older_enabled`): never-applied postings past the fresh window, up to `older_max_age_days`, from
  `older_tiers` (S, A, B; seeds from `older_seed_tiers`), each confirmed still open first (`postings.confirm_open`).
  Event `approved_older`, flag `older_release`; at most `older_per_cycle` a cycle.
- D (Phase 6, "D" in `auto_tiers`): fresh D jobs (auto-ignored by the collector as before) are approved after that.
  Event `approved_d`, flag `d_release`; at most `d_per_cycle` a cycle.
Neither is cap-exempt, whatever the tier.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import db, postings, usage
from .models import JobState
from .statemachine import IllegalTransition, transition

log = logging.getLogger("pipeline.fresh")

DEFAULTS = {"enabled": True, "max_age_days": 4, "auto_tiers": ["S", "A"], "capped_tiers": ["B"],
            "cap_exempt_tiers": ["S", "A"], "stale_days": 14, "stale_tiers": ["B", "C"], "interval_min": 10,
            "queue_boost": 1000,
            # low priority (see the module docstring); off unless config turns them on
            "older_enabled": False, "older_tiers": ["S", "A", "B"], "older_seed_tiers": ["S", "A", "B", "C"],
            "older_max_age_days": 150, "older_per_cycle": 2, "older_checks_per_cycle": 10,
            "older_last_seen_days": 3, "d_per_cycle": 2, "waiting_hours": 24}
OLDER_FLAG, D_FLAG = "older_release", "d_release"
_IN_FLIGHT = ("approved", "jd_ready", "tailoring", "ideamaker_running", "ideamaker_done", "building", "built",
              "reconciling", "reconciled", "reviewing")
_TIER_ORDER = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
# Alex 2026-12-01: never apply outside the U.S.; a posting whose location is not certainly U.S. waits for him.
_SKIP_FLAGS = ("do_not_apply", "applied", "shelved", "non_us_location", "location_unknown")


# Kill switch shared with Smart Apply (Alex 2026-12-02, apply-on-release): while this file exists nothing is
# auto-approved here and Smart Apply neither starts release fills nor submits. `smartapply pause` / `resume`.
PAUSE_FILE = Path(__file__).resolve().parents[2] / "PAUSE"


def paused() -> bool:
    return PAUSE_FILE.exists()


def settings(cfg) -> dict:
    out = dict(DEFAULTS)
    out.update(dict(cfg.get("fresh", {}) or {}) if hasattr(cfg, "get") else {})
    return out


def _parse(s: str | None) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        if s.isdigit():  # epoch seconds
            return datetime.fromtimestamp(int(s), tz=timezone.utc)
        if len(s) == 10:  # a date only: the posting may be late that day, so count from its end (errs fresh)
            return datetime.fromisoformat(s).replace(hour=23, minute=59, tzinfo=timezone.utc)
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def age_days(date_posted: str | None, first_seen: str | None, now: datetime | None = None) -> float | None:
    """Days since the earlier of the posting date and first sighting; None when neither parses."""
    now = now or datetime.now(timezone.utc)
    ds = [d for d in (_parse(date_posted), _parse(first_seen)) if d is not None]
    if not ds:
        return None
    return max(0.0, (now - min(ds)).total_seconds() / 86400)


def is_fresh(cfg, date_posted: str | None, first_seen: str | None, now: datetime | None = None) -> bool:
    a = age_days(date_posted, first_seen, now)
    return a is not None and a <= float(settings(cfg)["max_age_days"])


def tier_of(conn: sqlite3.Connection, cfg, company: str) -> str:
    from .rank import company_tier
    try:
        return company_tier(conn, cfg, company)
    except Exception:  # noqa: BLE001
        return "C"


def cap_exempt(conn: sqlite3.Connection, cfg, company: str, flags=None) -> bool:
    """S/A skip the project and daily caps; a low-priority release (older posting, D) never does."""
    s = settings(cfg)
    if any(f in (flags or []) for f in (OLDER_FLAG, D_FLAG)):
        return False
    return bool(s["enabled"]) and tier_of(conn, cfg, company) in set(s["cap_exempt_tiers"])


def _pinged(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Pinged jobs, plus new ones whose ping was deferred (quiet hours / ping cap): neither waits on Alex."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return list(cur.execute("SELECT id, company, title, date_posted, first_seen, flags, state FROM jobs WHERE active=1 "
                             "AND (state=? OR (state=? AND flags LIKE '%ping_deferred%' AND flags NOT LIKE '%missed_paused%'))",
                             (JobState.PINGED.value, JobState.NEW.value)))


def _approve(conn: sqlite3.Connection, jid: int, event: str, detail: dict) -> bool:
    """PINGED (or a deferred NEW) -> APPROVED. False when the job moved on meanwhile."""
    job = db.job_by_id(conn, jid)
    if job is None:
        return False
    try:
        if job.state == JobState.IGNORED:      # an automatic ignore (stale archive, D tier) released later
            transition(conn, jid, JobState.APPROVED, event, detail, expect_from=JobState.IGNORED)
            return True
        if job.state == JobState.NEW:
            transition(conn, jid, JobState.PINGED, "pinged_state", {"auto": True},
                       extra_fields={"flags": [f for f in job.flags if f != "ping_deferred"]})
        transition(conn, jid, JobState.APPROVED, event, detail, expect_from=JobState.PINGED)
    except IllegalTransition:
        return False
    return True


def release_pick(conn: sqlite3.Connection, cfg, job, tier: str, now: datetime | None = None) -> dict | None:
    """Apply-on-release: should this just-screened job be approved right now, without a ping? Returns the event
    detail when yes. Same rules as the sweeper: fresh, an auto tier (or a capped tier while the caps are open),
    none of the skip flags, and not paused."""
    s = settings(cfg)
    if not bool(s["enabled"]) or not bool(s.get("approve_on_discovery", True)) or paused():
        return None
    if any(f in (job.flags or []) for f in _SKIP_FLAGS):
        return None
    age = age_days(job.date_posted, job.first_seen, now)
    if age is None or age > float(s["max_age_days"]):
        return None
    if tier == "D":
        # Phase 6: D only when D is an auto tier and nothing better waits, within the leftover capacity
        if "D" not in set(s["auto_tiers"]) or not low_priority_open(conn, cfg, now)[0]:
            return None
    elif tier in set(s["auto_tiers"]):
        pass
    elif tier in set(s["capped_tiers"]) and usage.check(cfg, conn, "full")[0]:
        pass
    else:
        return None
    return {"tier": tier, "age_days": round(age, 1), "on_discovery": True}


def approve_on_release(conn: sqlite3.Connection, cfg, jid: int, detail: dict,
                       enqueue: Callable[[int], object]) -> bool:
    if not _approve(conn, jid, "approved_fresh_auto", detail):
        return False
    try:
        enqueue(jid)
    except Exception as e:  # noqa: BLE001
        log.warning("release: approved job %s but could not queue it: %s", jid, e)
    return True


def run_cycle(conn: sqlite3.Connection, cfg, enqueue: Callable[[int], object] | None = None, *,
              dry_run: bool = False, now: datetime | None = None) -> dict:
    """One pass: auto-approve fresh jobs, archive stale ones. Returns counts and the ids touched."""
    s = settings(cfg)
    rep = {"approved": [], "held_by_cap": [], "archived": [], "cap_reason": None}
    if not bool(s["enabled"]):
        return rep
    if paused():
        rep["cap_reason"] = "paused"
        return rep
    now = now or datetime.now(timezone.utc)
    auto, capped, stale_t = set(s["auto_tiers"]), set(s["capped_tiers"]), set(s["stale_tiers"])
    max_age, stale_days = float(s["max_age_days"]), float(s["stale_days"])
    picks, stale = [], []
    for r in _pinged(conn):
        if any(f in (r["flags"] or "") for f in _SKIP_FLAGS):
            continue
        age = age_days(r["date_posted"], r["first_seen"], now)
        if age is None:
            continue
        tier = tier_of(conn, cfg, r["company"])
        if tier == "D":
            continue           # D waits for the low-priority pass below
        if age <= max_age and tier in (auto | capped):
            picks.append((_TIER_ORDER.get(tier, 9), age, int(r["id"]), tier))
        elif age > stale_days and tier in stale_t:
            stale.append((int(r["id"]), tier, age))
    picks.sort()
    cap_ok, cap_reason = usage.check(cfg, conn, "full")
    rep["cap_reason"] = cap_reason
    for _, age, jid, tier in picks:
        if tier not in auto and not cap_ok:
            rep["held_by_cap"].append(jid)
            continue
        if dry_run:
            rep["approved"].append(jid)
            continue
        if not _approve(conn, jid, "approved_fresh_auto", {"tier": tier, "age_days": round(age, 1)}):
            continue
        rep["approved"].append(jid)
        if enqueue is not None:
            try:
                enqueue(jid)
            except Exception as e:  # noqa: BLE001
                log.warning("fresh: approved job %s but could not queue it: %s", jid, e)
    if not dry_run:
        low = release_low_priority(conn, cfg, enqueue, now=now)
        rep["older"], rep["d"], rep["low_reason"] = low["older"], low["d"], low["reason"]
        rep["approved"].extend(low["older"] + low["d"])
    for jid, tier, age in stale:
        if not dry_run:
            if (db.job_by_id(conn, jid).state != JobState.PINGED):
                continue
            try:
                transition(conn, jid, JobState.IGNORED, "ignored_stale", {"tier": tier, "age_days": round(age, 1)},
                           expect_from=JobState.PINGED)
            except IllegalTransition:
                continue
        rep["archived"].append(jid)
    if (rep["approved"] or rep["archived"]) and not dry_run:
        log.info("fresh: approved %d, archived %d stale, %d B held by the cap%s", len(rep["approved"]),
                 len(rep["archived"]), len(rep["held_by_cap"]), f" ({cap_reason})" if rep["held_by_cap"] else "")
    return rep


# ----------------------------------------------------------------------------- low priority: older postings, D

def _sa_states(cfg) -> dict[int, str] | None:
    """Smart Apply's application state per pipeline job id (its DB read-only), or None when unreadable."""
    path = usage._resolve(cfg, usage.settings(cfg)["smartapply_db"])
    if not path.exists():
        return None
    try:
        sa = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            return {int(r[0]): str(r[1]) for r in sa.execute("SELECT job_id, state FROM applications")}
        finally:
            sa.close()
    except sqlite3.Error as e:
        log.debug("smart apply applications unreadable: %s", e)
        return None


def waiting(conn: sqlite3.Connection, cfg, now: datetime | None = None) -> list[int]:
    """Non-D jobs a low-priority release must not jump: approved or building here, or finished (fresh, or an older
    release) and not yet started by Smart Apply (no application there, or still `queued`). Only jobs that moved
    within `waiting_hours` count, so a job stuck for days never blocks the low tiers for good."""
    s = settings(cfg)
    now = now or datetime.now(timezone.utc)
    horizon = float(s["waiting_hours"]) * 3600
    sa = _sa_states(cfg)
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    marks = ",".join("?" * len(_IN_FLIGHT))
    rows = cur.execute(f"SELECT id, company, state, flags, date_posted, first_seen, state_updated_at FROM jobs "
                       f"WHERE active=1 AND (state IN ({marks}) OR state='done')", _IN_FLIGHT).fetchall()
    out = []
    for r in rows:
        flags = r["flags"] or ""
        if any(f in flags for f in ("do_not_apply", "applied", "shelved", "awaiting_lane")):
            continue
        moved = _parse(r["state_updated_at"])
        if moved is None or (now - moved).total_seconds() > horizon:
            continue
        if tier_of(conn, cfg, r["company"]) == "D" or D_FLAG in flags:
            continue
        if r["state"] == "done":
            if not (OLDER_FLAG in flags or is_fresh(cfg, r["date_posted"], r["first_seen"], now)):
                continue
            if sa is not None and sa.get(int(r["id"]), "queued") != "queued":
                continue        # Smart Apply has started it (or set it aside): no longer waiting
        out.append(int(r["id"]))
    return out


def low_priority_open(conn: sqlite3.Connection, cfg, now: datetime | None = None) -> tuple[bool, str | None]:
    """May an older posting or a D job be released now? Not while paused, while the usage brake's full gate is
    closed (D and older postings use leftover daily capacity only), or while a better job waits."""
    if paused():
        return False, "paused"
    ok, why = usage.check(cfg, conn, "full")
    if not ok:
        return False, why
    w = waiting(conn, cfg, now)
    if w:
        return False, f"{len(w)} better job(s) waiting: {w[:5]}"
    return True, None


def _last_ignore(conn: sqlite3.Connection, jid: int) -> str | None:
    r = conn.execute("SELECT event FROM job_events WHERE job_id=? AND to_state='ignored' ORDER BY id DESC LIMIT 1",
                     (jid,)).fetchone()
    return r[0] if r else None


def _passed_screen(conn: sqlite3.Connection, r, ignore_events: tuple[str, ...]) -> bool:
    """Past the screen and never decided by Alex: pinged, a seed, a deferred ping or a job moved back by
    `pipeline rescreen`, or ignored automatically."""
    st, flags = r["state"], r["flags"] or ""
    if st == JobState.PINGED.value:
        return True
    if st == JobState.NEW.value:
        return any(f in flags for f in ("seed", "ping_deferred", "rescreened")) and "missed_paused" not in flags
    if st == JobState.IGNORED.value:
        return _last_ignore(conn, int(r["id"])) in ignore_events
    return False


def _low_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    return list(cur.execute("SELECT id, company, title, url, date_posted, first_seen, last_seen, active, flags, state "
                            "FROM jobs WHERE active=1 AND state IN ('new', 'pinged', 'ignored')"))


def older_candidates(conn: sqlite3.Connection, cfg, now: datetime | None = None) -> list[tuple[str, float, int]]:
    """(tier, age, id) of never-applied postings past the fresh window that may go out as older still-open jobs,
    best tier first, then newest."""
    s = settings(cfg)
    now = now or datetime.now(timezone.utc)
    tiers, seed_tiers = set(s["older_tiers"]), set(s["older_seed_tiers"])
    out = []
    for r in _low_rows(conn):
        flags = r["flags"] or ""
        if any(f in flags for f in _SKIP_FLAGS + ("posting_gone", "not_open", OLDER_FLAG)):
            continue
        age = age_days(r["date_posted"], r["first_seen"], now)
        if age is None or age <= float(s["max_age_days"]) or age > float(s["older_max_age_days"]):
            continue
        tier = tier_of(conn, cfg, r["company"])
        if tier not in (seed_tiers if "seed" in flags else tiers):
            continue
        if not _passed_screen(conn, r, ("ignored_stale",)):
            continue
        out.append((tier, age, int(r["id"])))
    out.sort(key=lambda t: (_TIER_ORDER.get(t[0], 9), t[1]))
    return out


def d_candidates(conn: sqlite3.Connection, cfg, now: datetime | None = None) -> list[tuple[float, int]]:
    """(age, id) of fresh D jobs, newest first."""
    s = settings(cfg)
    now = now or datetime.now(timezone.utc)
    out = []
    for r in _low_rows(conn):
        flags = r["flags"] or ""
        if any(f in flags for f in _SKIP_FLAGS + (D_FLAG,)):
            continue
        age = age_days(r["date_posted"], r["first_seen"], now)
        if age is None or age > float(s["max_age_days"]):
            continue
        if tier_of(conn, cfg, r["company"]) != "D" or not _passed_screen(conn, r, ("ignored_tier",)):
            continue
        out.append((age, int(r["id"])))
    out.sort()
    return out


def release_low_priority(conn: sqlite3.Connection, cfg, enqueue: Callable[[int], object] | None = None, *,
                         now: datetime | None = None,
                         check: Callable[[object], bool | None] | None = None) -> dict:
    """Older still-open postings, then D, while `low_priority_open`. Returns {"older": ids, "d": ids, "reason"}."""
    s = settings(cfg)
    rep: dict = {"older": [], "d": [], "reason": None}
    want_older, want_d = bool(s["older_enabled"]), "D" in set(s["auto_tiers"])
    if not bool(s["enabled"]) or not (want_older or want_d):
        return rep
    now = now or datetime.now(timezone.utc)
    ok, why = low_priority_open(conn, cfg, now)
    if not ok:
        rep["reason"] = why
        return rep

    def _go(jid: int, event: str, flag: str, detail: dict) -> bool:
        if not _approve(conn, jid, event, detail):
            return False
        db.add_flag(conn, jid, flag)
        if enqueue is not None:
            try:
                enqueue(jid)
            except Exception as e:  # noqa: BLE001
                log.warning("low priority: approved job %s but could not queue it: %s", jid, e)
        return True

    if want_older:
        checks = 0
        for tier, age, jid in older_candidates(conn, cfg, now):
            if len(rep["older"]) >= int(s["older_per_cycle"]) or checks >= int(s["older_checks_per_cycle"]):
                break
            job = db.job_by_id(conn, jid)
            if job is None:
                continue
            checks += 1
            is_open, how = postings.confirm_open(job, last_seen_days=float(s["older_last_seen_days"]), now=now,
                                                 **({"check": check} if check else {}))
            if not is_open:
                if how == "api":           # the ATS says it is closed: same as vanishing from every source
                    db.update_job(conn, jid, active=False)
                    db.add_flag(conn, jid, "posting_gone")
                else:
                    db.add_flag(conn, jid, "not_open")
                db.add_event(conn, jid, "older_not_open", detail={"how": how, "tier": tier, "age_days": round(age, 1)})
                continue
            if _go(jid, "approved_older", OLDER_FLAG, {"tier": tier, "age_days": round(age, 1), "open": how}):
                rep["older"].append(jid)
    if want_d and not rep["older"]:
        # an older posting released just now is itself waiting: D goes on a later cycle
        for age, jid in d_candidates(conn, cfg, now):
            if len(rep["d"]) >= int(s["d_per_cycle"]):
                break
            if _go(jid, "approved_d", D_FLAG, {"tier": "D", "age_days": round(age, 1)}):
                rep["d"].append(jid)
    if rep["older"] or rep["d"]:
        log.info("low priority: released %d older posting(s) %s and %d D job(s) %s", len(rep["older"]),
                 rep["older"], len(rep["d"]), rep["d"])
    return rep


def report(conn: sqlite3.Connection, cfg, now: datetime | None = None) -> dict:
    """Freshness of what is in flight: per tier, fresh jobs approved/done/applied and pings still waiting."""
    now = now or datetime.now(timezone.utc)
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row
    out: dict = {}
    rows = cur.execute("SELECT id, company, state, flags, date_posted, first_seen FROM jobs WHERE active=1 AND state "
                        "NOT IN ('screened_out')")
    for r in rows:
        if not is_fresh(cfg, r["date_posted"], r["first_seen"], now):
            continue
        t = tier_of(conn, cfg, r["company"])
        d = out.setdefault(t, {})
        key = "applied" if "applied" in (r["flags"] or "") else r["state"]
        d[key] = d.get(key, 0) + 1
    return out
