"""Background upkeep while `serve` runs (2026-12-15, "find and apply within an hour"):

- needs_jd retry: a job whose description could not be fetched used to sit in needs_jd forever. It is retried hourly
  (`jd_retry.hourly_tries` times), then the wait doubles up to `jd_retry.max_wait_h`. Short links (go.vansh.nyc) are
  resolved to the real posting first. Browser fetch is allowed (jd.browser_enabled). A JD that arrives is screened;
  a pass moves the job to jd_ready and queues it, a fail screens it out.
- health toasts: a Windows toast when a feed or a board group has not succeeded for `health.source_failed_h` (6 h), or
  when nothing new was discovered for `health.quiet_discovery_h` (3 h) on a weekday between `day_start` and
  `day_end` local time. At most one toast per condition per `health.realert_h` (6 h). Switch: `health.enabled`
  (on by default, separate from notify.enabled, which only governs job pings).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import db
from .config import Config
from .models import JobState

log = logging.getLogger("pipeline.upkeep")

JD_RETRY_DEFAULTS = {"enabled": True, "every_min": 60, "hourly_tries": 6, "max_wait_h": 24, "per_pass": 20}
HEALTH_DEFAULTS = {"enabled": True, "check_every_min": 10, "source_failed_h": 6, "quiet_discovery_h": 3,
                   "day_start": "08:00", "day_end": "23:00", "realert_h": 6}


def _settings(cfg: Config, name: str, defaults: dict) -> dict:
    out = dict(defaults)
    sec = cfg.get(name, {}) if hasattr(cfg, "get") else {}
    out.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec or {}))
    return out


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ----------------------------------------------------------------------------- needs_jd retry

def retry_wait_hours(cfg: Config, tries: int) -> float:
    """Hours to wait after `tries` retries: 1 h for the first `hourly_tries`, then doubling, capped at max_wait_h."""
    s = _settings(cfg, "jd_retry", JD_RETRY_DEFAULTS)
    base = float(s["every_min"]) / 60.0
    hourly = int(s["hourly_tries"])
    if tries < hourly:
        return base
    return min(float(s["max_wait_h"]), base * (2 ** (tries - hourly + 1)))


def _retry_state(conn: sqlite3.Connection, job_id: int) -> tuple[int, datetime | None]:
    row = conn.execute("SELECT COUNT(*), MAX(ts) FROM job_events WHERE job_id=? AND event='jd_retry'",
                       (job_id,)).fetchone()
    return int(row[0] or 0), _ts(row[1])


def jd_retry_due(conn: sqlite3.Connection, cfg: Config, now: datetime | None = None) -> list[int]:
    """needs_jd jobs whose wait is over, longest-waiting first. The first wait counts from when the job reached
    needs_jd."""
    now = now or datetime.now(timezone.utc)
    due: list[tuple[datetime, int]] = []
    for r in conn.execute("SELECT id, state_updated_at FROM jobs WHERE state=?", (JobState.NEEDS_JD.value,)):
        tries, last = _retry_state(conn, int(r[0]))
        since = last or _ts(r[1]) or now
        if now - since >= timedelta(hours=retry_wait_hours(cfg, tries)):
            due.append((since, int(r[0])))
    return [jid for _, jid in sorted(due)]


def _resolve_short_link(conn: sqlite3.Connection, job, resolve: Callable[[str], str | None]):
    from .collector import _is_short_link
    from .urlnorm import ats_identity
    if not _is_short_link(job.url):
        return job
    real = resolve(job.url)
    if not real or real == job.url:
        return job
    fields: dict = {"url": real}
    if not job.ats:
        ats, ats_id = ats_identity(real)
        if ats:
            fields["ats"], fields["ats_id"] = ats, ats_id
    db.update_job(conn, job.id, **fields)
    db.add_event(conn, job.id, "url_resolved", detail={"from": job.url, "to": real})
    return db.job_by_id(conn, job.id)


def retry_needs_jd(conn: sqlite3.Connection, cfg: Config, *, enqueue=None, now: datetime | None = None,
                   fetch=None, resolve=None) -> dict:
    """One retry pass over the due needs_jd jobs (at most `per_pass`). Returns counts and the ids that got a JD."""
    from .collector import _resolve
    from .jd import fetch_jd, store_jd
    from .roles import ensure_role_folder
    from .screen import screen_jd
    from .statemachine import transition
    from . import util
    s = _settings(cfg, "jd_retry", JD_RETRY_DEFAULTS)
    fetch = fetch or fetch_jd
    resolve = resolve or _resolve
    out = {"due": 0, "tried": 0, "ready": [], "screened_out": [], "still_missing": []}
    if not bool(s["enabled"]):
        return out
    due = jd_retry_due(conn, cfg, now)
    out["due"] = len(due)
    for jid in due[: int(s["per_pass"])]:
        job = db.job_by_id(conn, jid)
        if job is None or job.state != JobState.NEEDS_JD:
            continue
        tries, _ = _retry_state(conn, jid)
        out["tried"] += 1
        try:
            job = _resolve_short_link(conn, job, resolve)
            res = fetch(job, cfg, allow_browser=True)
            store_jd(conn, cfg, jid, res)
            ok = bool(res.ok)
            err = None if ok else (res.error or "no job description")
        except Exception as e:  # noqa: BLE001
            ok, err = False, f"{e.__class__.__name__}: {e}"[:300]
        db.add_event(conn, jid, "jd_retry", detail={"try": tries + 1, "ok": ok, "error": err,
                                                    "next_wait_h": retry_wait_hours(cfg, tries + 1)})
        if not ok:
            out["still_missing"].append(jid)
            continue
        job = db.job_by_id(conn, jid)
        sres = screen_jd(job, job.jd_text or "", cfg, util.today())
        flags = list(job.flags)
        for f in sres.flags:
            if f not in flags:
                flags.append(f)
        if sres.verdict == "screen_out":
            transition(conn, jid, JobState.SCREENED_OUT, "screened_post_approval", sres.to_dict(),
                       extra_fields={"screen_reason": sres.reason, "flags": flags})
            out["screened_out"].append(jid)
            continue
        folder = ensure_role_folder(job, cfg)
        transition(conn, jid, JobState.JD_READY, "jd_ready", {"folder": str(folder), "retry": tries + 1},
                   extra_fields={"role_folder": str(folder), "flags": flags})
        out["ready"].append(jid)
        if enqueue is not None:
            try:
                enqueue(jid)
            except Exception as e:  # noqa: BLE001
                log.warning("enqueue after jd retry failed for %s: %s", jid, e)
    if out["tried"]:
        log.info("jd retry: due=%d tried=%d ready=%s screened_out=%s still_missing=%d", out["due"], out["tried"],
                 out["ready"], out["screened_out"], len(out["still_missing"]))
    return out


# ----------------------------------------------------------------------------- health alerts

def health_conditions(conn: sqlite3.Connection, cfg: Config, *, now: datetime | None = None,
                      local_now: datetime | None = None) -> list[tuple[str, str]]:
    """(condition key, message) for every unhealthy condition right now."""
    s = _settings(cfg, "health", HEALTH_DEFAULTS)
    now = now or datetime.now(timezone.utc)
    local_now = local_now or datetime.now()
    fail_after = timedelta(hours=float(s["source_failed_h"]))
    out: list[tuple[str, str]] = []

    # Feeds (community lists): the latest run failed and none succeeded for fail_after.
    for src in cfg.collector.sources:
        if not src.get("enabled", True):
            continue
        name = src["name"]
        row = conn.execute("SELECT MAX(CASE WHEN ok=1 THEN ts END), MIN(ts), MAX(ts) FROM source_runs WHERE source=?",
                           (name,)).fetchone()
        last_ok, first, last = _ts(row[0]), _ts(row[1]), _ts(row[2])
        latest = conn.execute("SELECT ok FROM source_runs WHERE source=? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
        if last is None or latest is None or int(latest[0]) == 1:
            continue                     # never run, or the latest run worked
        since = last_ok or first
        if since is not None and now - since >= fail_after:
            hours = (now - since).total_seconds() / 3600
            out.append((f"source:{name}", f"Feed {name} has failed for {hours:.0f} h"))

    # Board groups (one per ATS kind): boards are failing and none in the group succeeded for fail_after.
    groups: dict[str, list] = {}
    for e in db.watchlist_all(conn):
        if e.enabled:
            groups.setdefault(e.ats, []).append(e)
    for ats, entries in sorted(groups.items()):
        oks = [d for d in (_ts(e.last_ok_at) for e in entries) if d]
        oldest_add = min((d for d in (_ts(e.added_at) for e in entries) if d), default=None)
        since = max(oks) if oks else oldest_add
        failing = any(e.last_error for e in entries)     # skipped boards (Smart Apply on Workday) are not failing
        if since is not None and failing and now - since >= fail_after:
            hours = (now - since).total_seconds() / 3600
            err = next((e.last_error for e in entries if e.last_error), "") or ""
            out.append((f"boards:{ats}", f"All {len(entries)} {ats} boards have failed for {hours:.0f} h"
                        + (f" ({err[:80]})" if err else "")))

    # Nothing discovered for a while on a weekday during the day.
    hm = local_now.strftime("%H:%M")
    if local_now.weekday() < 5 and str(s["day_start"]) <= hm < str(s["day_end"]):
        last_new = _ts(conn.execute("SELECT MAX(first_seen) FROM jobs").fetchone()[0])
        quiet = timedelta(hours=float(s["quiet_discovery_h"]))
        if last_new is not None and now - last_new >= quiet:
            hours = (now - last_new).total_seconds() / 3600
            out.append(("quiet_discovery", f"No new postings discovered for {hours:.1f} h"))
    return out


def _health_toast_xml(cfg: Config, lines: list[str]) -> str:
    base = str(cfg.dashboard.public_base_url).rstrip("/")
    toast = ET.Element("toast", {"duration": "short", "activationType": "protocol", "launch": f"{base}/"})
    binding = ET.SubElement(ET.SubElement(toast, "visual"), "binding", {"template": "ToastGeneric"})
    ET.SubElement(binding, "text").text = "Job pipeline health"
    ET.SubElement(binding, "text", {"hint-maxLines": "4"}).text = "\n".join(lines[:4])
    return ET.tostring(toast, encoding="unicode")


def _show_health_toast(cfg: Config, lines: list[str]) -> bool:
    from .notify import show_toast
    cfg.toasts_dir.mkdir(parents=True, exist_ok=True)
    p = cfg.toasts_dir / "health.xml"
    p.write_text(_health_toast_xml(cfg, lines), encoding="utf-8")
    try:
        proc = show_toast(cfg, p, tag="health", group="jobpipe-health")
        return proc.returncode == 0
    except Exception as e:  # noqa: BLE001
        log.warning("health toast failed: %s", e)
        return False


def check_health(conn: sqlite3.Connection, cfg: Config, *, now: datetime | None = None,
                 local_now: datetime | None = None, toast: Callable[[Config, list[str]], bool] | None = None
                 ) -> list[str]:
    """Toast the unhealthy conditions not already alerted within `realert_h`. Returns the keys alerted now."""
    s = _settings(cfg, "health", HEALTH_DEFAULTS)
    if not bool(s["enabled"]):
        return []
    now = now or datetime.now(timezone.utc)
    again = timedelta(hours=float(s["realert_h"]))
    fresh: list[tuple[str, str]] = []
    for key, msg in health_conditions(conn, cfg, now=now, local_now=local_now):
        last = _ts(db.get_setting(conn, f"health_alert:{key}"))
        if last is not None and now - last < again:
            continue
        fresh.append((key, msg))
    if not fresh:
        return []
    for key, msg in fresh:
        log.warning("health: %s", msg)
        db.set_setting(conn, f"health_alert:{key}", now.isoformat())
    (toast or _show_health_toast)(cfg, [m for _, m in fresh])
    return [k for k, _ in fresh]


# ----------------------------------------------------------------------------- thread

class UpkeepThread(threading.Thread):
    """Runs the needs_jd retry every `jd_retry.every_min` and the health check every `health.check_every_min`
    (the first health check waits 15 minutes so a fresh start can collect first)."""

    def __init__(self, cfg: Config, db_path, *, enqueue=None):
        super().__init__(name="upkeep", daemon=True)
        self.cfg, self.db_path, self.enqueue = cfg, db_path, enqueue
        self.stop_event = threading.Event()
        self.last_error: str | None = None

    def run(self) -> None:
        conn = db.thread_conn(self.db_path)
        hs = _settings(self.cfg, "health", HEALTH_DEFAULTS)
        next_jd = time.time() + 120
        next_health = time.time() + 15 * 60
        while not self.stop_event.wait(30):
            try:
                if time.time() >= next_jd:
                    next_jd = time.time() + 10 * 60     # look every 10 min; each job keeps its own hourly schedule
                    retry_needs_jd(conn, self.cfg, enqueue=self.enqueue)
                if time.time() >= next_health:
                    next_health = time.time() + float(hs["check_every_min"]) * 60
                    check_health(conn, self.cfg)
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("upkeep pass failed")

    def stop(self) -> None:
        self.stop_event.set()
