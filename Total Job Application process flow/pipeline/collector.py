"""Collector: fetch sources, dedupe into the store, screen new jobs, ping the user."""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, field

from . import db, locations, watchlist
from .config import Config
from .dedupe import find_duplicate, fuzzy_key
from .jd import fetch_jd, store_jd
from .models import Job, JobState, Listing
from .notify import in_quiet_hours, notify_job
from .screen import screen_jd, screen_metadata
from .sources import SOURCE_TYPES
from .statemachine import transition
from .urlnorm import canonical_key, detect_ats
from . import util as _util
from .util import http_get, now_iso

log = logging.getLogger("pipeline.collector")
_http_get = http_get
# merge + screen run on the collector and the two watch threads; one at a time (find_duplicate then insert)
MERGE_LOCK = threading.RLock()


def watch_threads_on(cfg: Config) -> bool:
    return bool(cfg.get("watchlist", {}).get("watch_threads", False))


@dataclass
class CollectReport:
    fetched_per_source: dict[str, int] = field(default_factory=dict)
    new: int = 0
    updated: int = 0
    deactivated: int = 0
    screened_out: int = 0
    pinged: int = 0
    deferred: int = 0
    tier_ignored: int = 0
    released: int = 0
    watch_added: int = 0
    seed: bool = False
    errors: dict[str, str] = field(default_factory=dict)
    suspicious: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def summary(self) -> str:
        per = ", ".join(f"{k}={v}" for k, v in self.fetched_per_source.items())
        s = (f"fetched={sum(self.fetched_per_source.values())} ({per}) new={self.new} updated={self.updated} "
             f"deactivated={self.deactivated} screened_out={self.screened_out} pinged={self.pinged} deferred={self.deferred}"
             f"{f' tier_ignored={self.tier_ignored}' if self.tier_ignored else ''}"
             f"{f' approved_on_release={self.released}' if self.released else ''}"
             f"{f' watch_added={self.watch_added}' if self.watch_added else ''}")
        if self.seed:
            s += " SEED"
        if self.errors:
            s += " errors=" + ",".join(self.errors)
        if self.suspicious:
            s += " suspicious=" + ",".join(self.suspicious)
        return s


def _fetch_tier1(conn: sqlite3.Connection, cfg: Config, only: list[str] | None, report: CollectReport) -> tuple[list[Listing], set[str]]:
    listings: list[Listing] = []
    fetched: set[str] = set()
    for src in cfg.collector.sources:
        name, typ = src["name"], src["type"]
        if not src.get("enabled", True) or (only and name not in only):
            continue
        parser = SOURCE_TYPES.get(typ)
        if parser is None:
            report.errors[name] = f"unknown source type {typ}"
            continue
        try:
            raw = _http_get(src["url"], timeout=int(cfg.collector.http_timeout_s), user_agent=str(cfg.collector.user_agent))
            items = parser(raw, name, today=_util.today())
        except Exception as e:  # noqa: BLE001
            report.errors[name] = str(e)[:300]
            db.record_source_run(conn, name, 0, False, str(e)[:300])
            log.warning("source %s failed: %s", name, e)
            continue
        prev = db.last_source_count(conn, name)
        if prev and (len(items) == 0 or len(items) < prev * 0.4):
            report.suspicious.append(name)
            log.warning("source %s returned %d items (previous %d): marking suspicious", name, len(items), prev)
        db.record_source_run(conn, name, len(items), True)
        report.fetched_per_source[name] = len(items)
        listings.extend(items)
        fetched.add(name)
    return listings, fetched


def _fetch_tier2(conn: sqlite3.Connection, cfg: Config, report: CollectReport, *,
                 workday: bool | None = None) -> tuple[list[Listing], set[str]]:
    """Poll due watchlist boards. workday=False: only the API boards (fast, polled first so their new jobs
    are screened within the tick); workday=True: only Workday, at most `watchlist.workday_per_tick` per tick
    (Workday calls are paced a few seconds apart); None: all."""
    listings: list[Listing] = []
    fetched: set[str] = set()
    due = watchlist.due_entries(conn, cfg=cfg)
    if workday is not None:
        due = [e for e in due if (e.ats == "workday") == workday]
    if workday:
        due = due[: int(cfg.get("watchlist", {}).get("workday_per_tick", 40))]
    for entry in due:
        items = watchlist.poll_entry(conn, cfg, entry)
        name = f"watch:{entry.company}"
        e = db.watchlist_by_id(conn, entry.id)
        if e and e.last_error:
            report.errors[name] = e.last_error
            continue
        report.fetched_per_source[name] = len(items)
        listings.extend(items)
        fetched.add(name)
    return listings, fetched


SHORT_LINK_HOSTS = ("go.vansh.nyc",)


def _is_short_link(url: str) -> bool:
    import urllib.parse
    return urllib.parse.urlsplit(url or "").netloc.lower() in SHORT_LINK_HOSTS


def _resolve(url: str, timeout: float = 10.0) -> str | None:
    """Where a short link lands (a plain GET, redirects followed); None on any error. Monkeypatch target."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl() or None
    except Exception as e:  # noqa: BLE001
        log.info("short link %s not resolved: %s", url, e)
        return None


def _source_id_index(conn: sqlite3.Connection) -> dict[tuple[str, str], int]:
    """(source, source id) -> job id, so a listing seen once is matched again without its URL (a resolved short
    link is stored under the real address)."""
    import json as _json
    out: dict[tuple[str, str], int] = {}
    for r in conn.execute("SELECT id, source_ids FROM jobs WHERE source_ids IS NOT NULL AND source_ids != '{}'"):
        try:
            for src, sid in (_json.loads(r[1]) or {}).items():
                if sid:
                    out[(src, str(sid))] = int(r[0])
        except (ValueError, AttributeError):
            continue
    return out


def merge_listings(conn: sqlite3.Connection, listings: list[Listing], fetched_sources: set[str],
                   report: CollectReport, *, deactivate: bool = True) -> list[int]:
    """Insert or update. Returns ids of newly inserted jobs (in insertion order)."""
    ts = now_iso()
    new_ids: list[int] = []
    present_keys: set[str] = set()
    sids = _source_id_index(conn)
    with db.tx(conn):
        for item in listings:
            key = canonical_key(item.url)
            present_keys.add(key)
            existing = None
            if item.source_id and (item.source, str(item.source_id)) in sids:
                existing = db.job_by_id(conn, sids[(item.source, str(item.source_id))])
            if existing is None:
                existing = find_duplicate(conn, item, key)
            if existing is None and _is_short_link(item.url):
                # vanshb03 lists go.vansh.nyc short links: the same posting found on its board or in Simplify was
                # inserted twice (Moloco x2 and Samsung on 2026-12-02; the copies were filled again). Follow the link
                # and dedupe on the real ATS address, which is also what gets stored.
                real = _resolve(item.url)
                if real and real != item.url:
                    item.url = real
                    kind, params = detect_ats(real)
                    if kind in ("greenhouse", "lever", "ashby") and not item.ats:
                        aid = params.get("job_id") or params.get("posting_id")
                        if aid:
                            item.ats, item.ats_id = kind, str(aid)
                    key = canonical_key(real)
                    present_keys.add(key)
                    existing = find_duplicate(conn, item, key)
            if existing is None:
                jid = db.insert_job(conn, item, key, fuzzy_key(item.company, item.title, item.locations), ts=ts)
                db.add_event(conn, jid, "discovered", None, JobState.NEW.value, {"source": item.source, "url": item.url})
                new_ids.append(jid)
                continue
            present_keys.add(existing.key)
            fields: dict = {"last_seen": ts, "active": True}
            sources = list(existing.sources)
            if item.source not in sources:
                sources.append(item.source)
                fields["sources"] = sources
            if item.source_id:
                sids = dict(existing.source_ids)
                sids[item.source] = item.source_id
                fields["source_ids"] = sids
            for f in ("company", "title", "category", "sponsorship", "pay", "date_posted"):
                cur = getattr(existing, f)
                val = getattr(item, f)
                if (not cur or cur == "Other") and val and val != "Other":
                    fields[f] = val
            for f in ("locations", "terms", "degrees"):
                if not getattr(existing, f) and getattr(item, f):
                    fields[f] = getattr(item, f)
            if item.ats and not existing.ats:
                fields["ats"], fields["ats_id"] = item.ats, item.ats_id
            if item.jd_text and not existing.jd_text:
                fields["jd_text"], fields["jd_source"], fields["jd_fetched_at"] = item.jd_text, "ats_api", ts
            db.update_job(conn, existing.id, **fields)
            report.updated += 1
        # Deactivate jobs that vanished from every source that listed them (only among sources fetched OK).
        if fetched_sources and deactivate:
            rows = conn.execute("SELECT id, key, sources FROM jobs WHERE active=1").fetchall()
            for r in rows:
                if r["key"] in present_keys:
                    continue
                import json as _json
                srcs = set(_json.loads(r["sources"]))
                if srcs and srcs <= fetched_sources:
                    db.update_job(conn, r["id"], active=False)
                    report.deactivated += 1
    report.new += len(new_ids)
    return new_ids


def _watch_board(conn: sqlite3.Connection, cfg: Config, job: Job, report: CollectReport, *, seed: bool) -> None:
    """Every new job with an ATS identity adds its company's board to the watchlist, whatever the company's tier
    (2026-12-15: D and unscored too, so the board is already watched if the score changes). Jobs that came from a
    board are skipped (already watched); the very first collection (seed) is left to `watch-backfill`."""
    if seed or any(s.startswith("watch:") for s in (job.sources or [])):
        return
    if detect_ats(job.url)[0] is None:
        return
    from .rank import company_tier
    before = conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0]
    watchlist.auto_add_seen(conn, cfg, job, company_tier(conn, cfg, job.company))
    if conn.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] > before:
        report.watch_added += 1


def screen_and_ping(conn: sqlite3.Connection, cfg: Config, new_ids: list[int], *, notify: bool, seed: bool,
                    report: CollectReport, enqueue=None) -> None:
    """Screen each new job; ping those that pass (up to the per-run cap), best companies first. Companies are
    scored before pinging, and a tier whose `tiers.ping` is false is ignored automatically instead (event
    `ignored_tier`, decided_at left empty so it reads as automatic; approve it from /screened to undo)."""
    pinged = 0
    cap = int(cfg.notify.max_pings_per_run)
    quiet = in_quiet_hours(cfg)
    # Deferred from an earlier tick, oldest first. 'missed_paused' jobs (the backlog that piled up while the
    # pipeline was paused) are review-only: they live in the dashboard for manual review and are never auto-pinged.
    deferred_rows = conn.execute("SELECT id FROM jobs WHERE state='new' AND flags LIKE '%ping_deferred%' AND flags NOT LIKE '%missed_paused%' ORDER BY id").fetchall()
    candidates = [int(r["id"]) for r in deferred_rows] + [j for j in new_ids]
    seen: set[int] = set()
    to_ping: list[int] = []
    for jid in candidates:
        if jid in seen:
            continue
        seen.add(jid)
        job = db.job_by_id(conn, jid)
        if job is None or job.state != JobState.NEW:
            continue
        is_new = jid in new_ids
        if is_new:
            job = locations.resolve_into(conn, cfg, job)   # "3 Locations": the posting's own list (2026-12-15)
            _watch_board(conn, cfg, job, report, seed=seed)
            res = screen_metadata(job, cfg, _util.today())
            if res.verdict == "screen_out":
                transition(conn, jid, JobState.SCREENED_OUT, "screened", res.to_dict(),
                           extra_fields={"screen_reason": res.reason, "flags": res.flags})
                report.screened_out += 1
                continue
            flags = list(res.flags)
            if seed and bool(cfg.collector.seed_quiet):
                flags.append("seed")
                db.update_job(conn, jid, flags=flags)
                db.add_event(conn, jid, "screened", detail=res.to_dict())
                continue
            if bool(cfg.screen.fetch_jd_before_ping) and not job.jd_text:
                try:
                    jr = fetch_jd(job, cfg, allow_browser=False)
                    if jr.ok:
                        store_jd(conn, cfg, jid, jr)
                        job = db.job_by_id(conn, jid)
                except Exception as e:  # noqa: BLE001
                    log.info("pre-ping jd fetch failed for %s: %s", jid, e)
            if job and job.jd_text:
                jres = screen_jd(job, job.jd_text, cfg, _util.today())
                if jres.verdict == "screen_out":
                    transition(conn, jid, JobState.SCREENED_OUT, "screened", jres.to_dict(),
                               extra_fields={"screen_reason": jres.reason, "flags": flags + jres.flags})
                    report.screened_out += 1
                    continue
                for f in jres.flags:
                    if f not in flags:
                        flags.append(f)
            db.update_job(conn, jid, flags=flags)
            db.add_event(conn, jid, "screened", detail=res.to_dict())
        to_ping.append(jid)
    if not to_ping:
        return
    from .rank import company_tier, ensure_scores, get_score, tier_pings
    companies = {jid: (db.job_by_id(conn, jid).company or "") for jid in to_ping}
    if bool(cfg.get("rank", {}).get("enabled", True)):
        ensure_scores(conn, cfg, set(companies.values()))
    order = {jid: i for i, jid in enumerate(to_ping)}
    to_ping.sort(key=lambda j: (-get_score(conn, companies[j]), order[j]))
    for jid in to_ping:
        tier = company_tier(conn, cfg, companies[jid])
        if not tier_pings(cfg, tier):
            job = db.job_by_id(conn, jid)
            flags = [f for f in job.flags if f != "ping_deferred"]
            transition(conn, jid, JobState.PINGED, "pinged_state", {"auto": True})
            transition(conn, jid, JobState.IGNORED, "ignored_tier", {"tier": tier, "score": get_score(conn, companies[jid])},
                       extra_fields={"decided_at": None, "flags": flags})
            report.tier_ignored += 1
            continue
        # Apply-on-release: a fresh job from an auto tier is approved and queued now, with no ping to wait on.
        if enqueue is not None:
            from . import fresh
            job = db.job_by_id(conn, jid)
            detail = fresh.release_pick(conn, cfg, job, tier) if job else None
            if detail and fresh.approve_on_release(conn, cfg, jid, detail, enqueue):
                report.released += 1
                continue
        # Ping or defer.
        if not notify or quiet or pinged >= cap:
            db.add_flag(conn, jid, "ping_deferred")
            report.deferred += 1
            continue
        job = db.job_by_id(conn, jid)
        assert job is not None
        if "ping_deferred" in job.flags:
            db.update_job(conn, jid, flags=[f for f in job.flags if f != "ping_deferred"])
            job = db.job_by_id(conn, jid)
        transition(conn, jid, JobState.PINGED, "pinged_state")
        notify_job(conn, cfg, job)  # type: ignore[arg-type]
        pinged += 1
        report.pinged += 1


def run_collect(conn: sqlite3.Connection, cfg: Config, *, notify: bool = True, only_sources: list[str] | None = None,
                tier2: bool = True, enqueue=None) -> CollectReport:
    report = CollectReport(started_at=now_iso())
    seed = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    report.seed = seed
    listings, fetched = _fetch_tier1(conn, cfg, only_sources, report)
    if watch_threads_on(cfg) and enqueue is not None:
        tier2 = False          # the watch threads poll the boards (WatchThread below)
    split = tier2 and not only_sources and not seed
    if tier2 and not only_sources:
        l2, f2 = _fetch_tier2(conn, cfg, report, workday=False if split else None)
        listings.extend(l2)
        fetched |= f2
    if split:
        # Phase 1: feeds + API boards are merged and screened now, so a new posting there is not held
        # behind several minutes of paced Workday calls. Deactivation waits for the full set below.
        with MERGE_LOCK:
            new_ids = merge_listings(conn, listings, set(), report, deactivate=False)
            screen_and_ping(conn, cfg, new_ids, notify=notify, seed=seed, report=report, enqueue=enqueue)
        l3, f3 = _fetch_tier2(conn, cfg, report, workday=True)
        listings.extend(l3)
        fetched |= f3
    if not fetched and not listings:
        report.finished_at = now_iso()
        log.error("collect: all sources failed")
        return report
    with MERGE_LOCK:
        new_ids = merge_listings(conn, listings, fetched, report)
        screen_and_ping(conn, cfg, new_ids, notify=notify, seed=seed, report=report, enqueue=enqueue)
    if bool(cfg.get("rank", {}).get("enabled", True)):
        from .rank import ensure_scores, scoring_queue
        ensure_scores(conn, cfg, scoring_queue(conn))   # every unscored company past the screen, not only pinged
    report.finished_at = now_iso()
    log.info("collect: %s", report.summary())
    return report


class CollectorThread(threading.Thread):
    def __init__(self, cfg: Config, db_path, *, interval_minutes: float | None = None, enqueue=None):
        super().__init__(name="collector", daemon=True)
        self.enqueue = enqueue
        self.cfg = cfg
        self.db_path = db_path
        self.interval = float(interval_minutes or cfg.collector.interval_minutes) * 60.0
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.last_report: CollectReport | None = None
        self.last_error: str | None = None

    def trigger(self) -> None:
        self.wake.set()

    def run(self) -> None:
        conn = db.thread_conn(self.db_path)
        while not self.stop_event.is_set():
            try:
                self.last_report = run_collect(conn, self.cfg, enqueue=self.enqueue)
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("collector tick failed")
            self.wake.clear()
            self.wake.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        self.wake.set()


def watch_pass(conn: sqlite3.Connection, cfg: Config, *, ats: tuple[str, ...], limit: int | None = None,
               enqueue=None, notify: bool = True, workers: int | None = None,
               one_per_host: bool = False) -> CollectReport:
    """Poll the due boards of these ATS kinds (best tiers first) on a small thread pool, then merge and screen what
    they listed. Boards are fetched in chunks and each chunk is merged as soon as it lands, so S/A releases are not
    held behind thousands of slower boards. one_per_host: the first due board of each throttle group only (Workday
    hosts are paced separately, so one board per host runs in parallel). Only jobs listed solely by the boards polled
    here can be deactivated (merge_listings' fetched-sources rule); a company with several boards never is."""
    report = CollectReport(started_at=now_iso())
    due = watchlist.due_entries(conn, cfg=cfg, ats=ats)
    if one_per_host:
        due = watchlist.one_per_pace_key(due, limit)
    elif limit is not None:
        due = due[:limit]
    wl = cfg.get("watchlist", {})
    n_workers = int(workers if workers is not None else wl.get("api_workers", 8))
    chunk = max(1, n_workers * 4)
    from collections import Counter
    multi = {c for c, n in Counter(e.company for e in db.watchlist_all(conn) if e.enabled).items() if n > 1}
    for i in range(0, len(due), chunk):
        part = due[i:i + chunk]
        fetched_rows = watchlist.fetch_many(cfg, part, workers=n_workers)
        listings: list[Listing] = []
        fetched: set[str] = set()
        first: set[str] = set()   # boards polled OK for the first time: their old postings are seeded quietly
        for entry, items, err in fetched_rows:
            watchlist.record_poll(conn, entry, items, err)
            name = f"watch:{entry.company}"
            if err is not None:
                report.errors[name] = err[:300]
                continue
            if not entry.last_ok_at:
                first.add(name)
            report.fetched_per_source[name] = report.fetched_per_source.get(name, 0) + len(items or [])
            listings.extend(items or [])
            if entry.company not in multi:
                fetched.add(name)
        if not listings and not fetched:
            continue
        with MERGE_LOCK:
            new_ids = merge_listings(conn, listings, fetched, report, deactivate=bool(fetched))
            old = [j for j in new_ids if _first_poll_backlog(conn, cfg, j, first)]
            if old:
                screen_and_ping(conn, cfg, old, notify=False, seed=True, report=report, enqueue=None)
            rest = [j for j in new_ids if j not in set(old)]
            if rest:
                screen_and_ping(conn, cfg, rest, notify=notify, seed=False, report=report, enqueue=enqueue)
    report.finished_at = now_iso()
    if report.new or report.errors:
        log.info("watch %s: %d board(s) new=%d screened_out=%d released=%d pinged=%d deferred=%d errors=%d",
                 "/".join(ats), len(due), report.new, report.screened_out, report.released, report.pinged,
                 report.deferred, len(report.errors))
    return report


def _first_poll_backlog(conn: sqlite3.Connection, cfg: Config, jid: int, first: set[str]) -> bool:
    """A job from a board's first poll that is older than the fresh window: history, not a release."""
    if not first:
        return False
    job = db.job_by_id(conn, jid)
    if job is None or not (set(job.sources) & first):
        return False
    from datetime import date
    try:
        posted = date.fromisoformat(str(job.date_posted or "")[:10])
    except ValueError:
        return True
    max_age = int(cfg.get("fresh", {}).get("max_age_days", 4))
    return (_util.today() - posted).days > max_age


class WatchThread(threading.Thread):
    """Polls watchlist boards outside the 15-minute collector cycle (Alex 2026-12-02: find postings as soon as they
    go up). kind "api": every API reader (`watchlist.api_ats()`), a pass every `api_tick_s` over whatever is due,
    fetched on `api_workers` threads. kind "workday": the paced readers (`watchlist.paced_ats()`), one board per host
    per pass with the hosts in parallel (each host paced by `workday_min_gap_s`, a host backing off after a 429 is
    skipped until it is free), passes back to back, best tiers first."""

    def __init__(self, cfg: Config, db_path, kind: str, *, enqueue=None):
        super().__init__(name=f"watch-{kind}", daemon=True)
        self.cfg, self.db_path, self.kind, self.enqueue = cfg, db_path, kind, enqueue
        self.stop_event = threading.Event()
        self.last_report: CollectReport | None = None
        self.last_error: str | None = None

    def pass_once(self, conn: sqlite3.Connection) -> CollectReport:
        wl = self.cfg.get("watchlist", {})
        if self.kind == "api":
            return watch_pass(conn, self.cfg, ats=watchlist.api_ats(), enqueue=self.enqueue,
                              workers=int(wl.get("api_workers", 8)))
        return watch_pass(conn, self.cfg, ats=watchlist.paced_ats(), enqueue=self.enqueue, one_per_host=True,
                          limit=int(wl.get("workday_hosts_parallel", 16)),
                          workers=int(wl.get("workday_hosts_parallel", 16)))

    def run(self) -> None:
        conn = db.thread_conn(self.db_path)
        wl = self.cfg.get("watchlist", {})
        tick = float(wl.get("api_tick_s", 30))
        self.stop_event.wait(20)  # let the first collector pass seed and score first
        while not self.stop_event.is_set():
            if self.kind != "api" and watchlist.smartapply_workday_busy():
                self.stop_event.wait(60)   # Smart Apply is on Workday: wait, do not spin (2026-12-03: 795 skips in 10 min)
                continue
            try:
                rep = self.pass_once(conn)
                self.last_report, self.last_error = rep, None
                idle = not rep.fetched_per_source and not rep.errors
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.exception("watch thread %s failed", self.kind)
                idle = True
            self.stop_event.wait(tick if (self.kind == "api" or idle) else 0.5)

    def stop(self) -> None:
        self.stop_event.set()
