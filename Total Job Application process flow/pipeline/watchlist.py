"""Company watchlist polled directly on the ATS (tier 2).

Boards are added automatically: when a job is approved, and (2026-12-15, "find and apply within an hour") when any job
from any source, at a company of any tier (D and unscored included), carries an ATS identity, so the company's next
posting is seen minutes after it goes up instead of hours later through the community lists. `backfill` does the
same in one batch for every job ever stored plus every scored company with a findable board.

Each ATS kind has a `BoardReader` in READERS (register new platforms with `register_reader`). API readers are polled
by the API watch thread through a small thread pool; paced readers (Workday) by their own thread, one board per host
per pass, each host paced on its own (sources/workday.py). Poll intervals come from `watchlist.poll_minutes_by_tier`:
API boards S/A every 5 min, B/C 15, D/unscored 30; Workday S/A every 20 min, the rest hourly."""

from __future__ import annotations

import logging
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from . import db
from .config import Config
from .models import Job, Listing, WatchlistEntry
from .sources import ashby, greenhouse, lever, watch_readers, workday
from .urlnorm import detect_ats
from .util import HttpError, now_iso

log = logging.getLogger("pipeline.watchlist")

UNSCORED = "unscored"
TIER_ORDER = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4, UNSCORED: 5}


# ----------------------------------------------------------------------------- readers

@dataclass(frozen=True)
class BoardReader:
    """One ATS platform the watcher can poll.

    fetch(entry, cfg)       -> every posting on the board (no title filter; poll_entry filters). Network only, no DB.
    identity(params, company, network) -> the watchlist columns {board, host, tenant, site} for a job URL's
                               `detect_ats` params, or None when the board cannot be named (network=False forbids
                               any lookup).
    api                     -> True: polled by the API thread pool. False: polled by the paced thread, one board
                               per `pace_key` per pass (Workday: per host).
    pace_key(entry)         -> the throttle group (Workday host); None for API readers.
    blocked(entry)          -> True while its throttle group is backing off after a 429 (skipped, not polled).
    total(entry, cfg)       -> how many postings the board lists (backfill's cheap check); default len(fetch).
    """
    ats: str
    fetch: Callable[[WatchlistEntry, Config], list[Listing]]
    identity: Callable[[dict, str, bool], dict | None]
    api: bool = True
    pace_key: Callable[[WatchlistEntry], str] | None = None
    blocked: Callable[[WatchlistEntry], bool] | None = None
    total: Callable[[WatchlistEntry, Config], int] | None = None


READERS: dict[str, BoardReader] = {}


def register_reader(reader: BoardReader) -> BoardReader:
    """Add or replace the reader for one ATS kind. New platform readers (sources/<platform>.py) register here."""
    READERS[reader.ats] = reader
    return reader


def api_ats() -> tuple[str, ...]:
    return tuple(k for k, r in READERS.items() if r.api)


def paced_ats() -> tuple[str, ...]:
    return tuple(k for k, r in READERS.items() if not r.api)


def _wl(cfg: Config | None) -> dict:
    if cfg is None:
        return {}
    w = cfg.get("watchlist", {})
    return w.to_dict() if hasattr(w, "to_dict") else dict(w or {})


def _wd_kw(cfg: Config | None) -> dict:
    w = _wl(cfg)
    return {"min_gap_s": float(w.get("workday_min_gap_s", 5.0)),
            "retry_waits": tuple(float(x) for x in w.get("workday_retry_waits_s", [20, 60]))}


def _gh_identity(params: dict, company: str, network: bool) -> dict | None:
    board = params.get("board")
    if not board and network:
        board = greenhouse.guess_board(company, params["job_id"])
    return {"board": board} if board else None


def _wd_fetch(e: WatchlistEntry, cfg: Config) -> list[Listing]:
    return workday.list_jobs(e.host or "", e.tenant or "", e.site or "", search_text=e.search_text or "intern",
                             max_pages=int(_wl(cfg).get("workday_max_pages", workday.MAX_PAGES)), **_wd_kw(cfg))


register_reader(BoardReader(
    "greenhouse", fetch=lambda e, cfg: greenhouse.list_jobs(e.board or "", content=False), identity=_gh_identity))
register_reader(BoardReader(
    "lever", fetch=lambda e, cfg: lever.list_postings(e.board or ""),
    identity=lambda p, c, n: {"board": p["company"]} if p.get("company") else None))
register_reader(BoardReader(
    "ashby", fetch=lambda e, cfg: ashby.list_jobs(e.board or ""),
    identity=lambda p, c, n: {"board": p["org"]} if p.get("org") else None))
register_reader(BoardReader(
    "workday", fetch=_wd_fetch, api=False,
    identity=lambda p, c, n: {"host": p["host"], "tenant": p["tenant"], "site": p["site"]} if p.get("site") else None,
    pace_key=lambda e: workday.host_of(e.host or ""),
    blocked=lambda e: workday.host_wait(e.host or "") > 0,
    total=lambda e, cfg: workday.board_total(e.host or "", e.tenant or "", e.site or "", **_wd_kw(cfg))))

# platform and single-company readers from the 2026-12 watch survey (sources/watch_readers.py), all API-polled
for _kind, _fn in watch_readers.READERS.items():
    register_reader(BoardReader(
        _kind, fetch=lambda e, cfg, _kind=_kind: watch_readers.READERS[_kind](e),
        identity=lambda p, c, n, _kind=_kind: (lambda f: {**f, "tenant": None} if f else None)(
            watch_readers.board_fields(_kind, p))))

API_ATS = ("greenhouse", "lever", "ashby") + tuple(watch_readers.READERS)   # api_ats() is the live list


def board_identity(url: str, company: str, *, network: bool = True) -> tuple[str | None, dict | None]:
    """(ats, {board, host, tenant, site}) for a job URL; (kind, None) when the ATS is known but its board is not;
    (None, None) when no registered reader handles the URL."""
    kind, params = detect_ats(url)
    if kind is None or kind not in READERS:
        return None, None
    try:
        ident = READERS[kind].identity(params, company, network)
    except Exception as ex:  # noqa: BLE001
        log.info("watchlist: board lookup failed for %s (%s): %s", company, kind, ex)
        ident = None
    if ident is None:
        return kind, None
    return kind, {k: ident.get(k) for k in ("board", "host", "tenant", "site")}


def _key(kind: str, ident: dict) -> tuple:
    return (kind, ident.get("board"), ident.get("host"), ident.get("tenant"), ident.get("site"))


def auto_add_from_url(conn: sqlite3.Connection, cfg: Config, job: Job, *, added_by: str = "auto") -> WatchlistEntry | None:
    kind, ident = board_identity(job.url, job.company)
    if kind is None or ident is None:
        if kind:
            log.info("watchlist: %s board unknown for %s", kind, job.company)
        return None
    existing = db.watchlist_find(conn, kind, ident["board"], ident["host"], ident["tenant"], ident["site"])
    if existing:
        return existing
    search_text = str(_wl(cfg).get("workday_search_text", "intern")) if kind == "workday" else "intern"
    wid = db.watchlist_insert(conn, company=job.company, ats=kind, search_text=search_text, added_by=added_by,
                              poll_minutes=int(_wl(cfg).get("default_poll_minutes", 60)), **ident)
    return db.watchlist_by_id(conn, wid)


def auto_add_seen(conn: sqlite3.Connection, cfg: Config, job: Job, tier: str | None = None) -> WatchlistEntry | None:
    """A job with an ATS identity was seen: watch its board (once). Every tier by default (2026-12-15: D and unscored
    companies too; `watchlist.auto_add_tiers` can narrow it). Network only for a Greenhouse job on a company domain
    (board token guessed); errors never stop the collector."""
    wl = _wl(cfg)
    if not bool(wl.get("auto_add_seen", False)):
        return None
    tiers = wl.get("auto_add_tiers") or "all"
    if tiers != "all" and tier is not None and tier not in tiers and not (tier == UNSCORED and "C" in tiers):
        return None
    try:
        return auto_add_from_url(conn, cfg, job, added_by="auto_seen")
    except Exception as ex:  # noqa: BLE001
        log.info("watchlist: auto-add failed for %s: %s", job.company, ex)
        return None


# ----------------------------------------------------------------------------- tiers and intervals

def tier_map(conn: sqlite3.Connection, cfg: Config | None, companies: Iterable[str]) -> dict[str, str]:
    """Company -> S/A/B/C/D, or "unscored" when the company has no score yet (one query for all)."""
    if cfg is None:
        return {}
    from .rank import is_referral_company, tier_for_score
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT company, score, tier FROM company_scores")}
    out: dict[str, str] = {}
    for c in companies:
        if c in out:
            continue
        if is_referral_company(c):
            out[c] = "S"
        elif c in rows:
            score, tier = rows[c]
            tier = str(tier or "").strip().upper()
            out[c] = tier if tier in ("S", "A", "B", "C", "D") else tier_for_score(cfg, int(score))
        else:
            out[c] = UNSCORED
    return out


DEFAULT_TIER_MINUTES = {
    "api": {"S": 5, "A": 5, "B": 15, "C": 15, "D": 30, UNSCORED: 30},
    "workday": {"S": 20, "A": 20, "B": 60, "C": 60, "D": 60, UNSCORED: 60},
}


def poll_interval(cfg: Config | None, entry: WatchlistEntry, tier: str | None = None) -> int:
    """Minutes between polls. `watchlist.poll_minutes_by_tier` (2026-12-15) maps a group (an ATS kind, or "api" for
    every API reader) to minutes per tier. Without it: a fast tier (`fast_tiers`) uses `fast_poll_minutes_by_ats`,
    then `poll_minutes_by_ats`, then the row's own poll_minutes."""
    if cfg is not None:
        wl = _wl(cfg)
        by_tier = wl.get("poll_minutes_by_tier")
        if by_tier:
            reader = READERS.get(entry.ats)
            group = by_tier.get(entry.ats) or (by_tier.get("api") if reader is None or reader.api else None)
            t = tier or UNSCORED
            if group and t in group:
                return int(group[t])
        if tier and tier in (wl.get("fast_tiers") or []):
            fast = wl.get("fast_poll_minutes_by_ats") or {}
            if entry.ats in fast:
                return int(fast[entry.ats])
        by_ats = wl.get("poll_minutes_by_ats") or {}
        if entry.ats in by_ats:
            return int(by_ats[entry.ats])
    return int(entry.poll_minutes)


def is_rate_limited(error: str | None) -> bool:
    return bool(error) and "HTTP 429" in str(error)


def due_entries(conn: sqlite3.Connection, now: datetime | None = None, cfg: Config | None = None, *,
                ats: tuple[str, ...] | None = None) -> list[WatchlistEntry]:
    """Entries due for a poll: best tier first, then the longest-waiting. A 429 is the host throttling us, not a
    broken board, so it never counts toward the failure backoff; a board whose host is backing off is left out
    until the host is free. `ats` limits it to those ATS kinds."""
    now = now or datetime.now(timezone.utc)
    out = []
    entries = [e for e in db.watchlist_all(conn) if e.enabled and (ats is None or e.ats in ats)]
    tiers = tier_map(conn, cfg, (e.company for e in entries))
    for e in entries:
        reader = READERS.get(e.ats)
        if reader is not None and reader.blocked is not None and reader.blocked(e):
            continue
        if not e.last_polled_at:
            out.append(e)
            continue
        try:
            last = datetime.fromisoformat(e.last_polled_at)
        except ValueError:
            out.append(e)
            continue
        base = poll_interval(cfg, e, tiers.get(e.company))
        interval = base * (2 ** min(e.consecutive_failures, 5)) if e.consecutive_failures >= 3 else base
        interval = min(interval, 24 * 60)
        if now - last >= timedelta(minutes=interval):
            out.append(e)
    out.sort(key=lambda e: (TIER_ORDER.get(tiers.get(e.company, "C"), 3), e.last_polled_at or ""))
    return out


def one_per_pace_key(entries: list[WatchlistEntry], limit: int | None = None) -> list[WatchlistEntry]:
    """The first due board of each throttle group (Workday host), in due order."""
    seen: set[str] = set()
    out = []
    for e in entries:
        reader = READERS.get(e.ats)
        k = reader.pace_key(e) if reader is not None and reader.pace_key is not None else f"{e.ats}:{e.id}"
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
        if limit is not None and len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------- polling

def smartapply_workday_busy(now: float | None = None) -> bool:
    """Smart Apply writes an expiry time to this file while it fills a Workday application. Workday rate-limits
    (2,383 429s on 2026-12-03, nearly all on wd3), so the watcher waits instead of competing with the fill."""
    import os
    import time
    path = os.path.join(os.environ.get("LOCALAPPDATA", ""), "SmartApply", "workday_busy")
    try:
        with open(path, encoding="utf-8") as f:
            return float(f.read().strip() or 0) > (now or time.time())
    except (OSError, ValueError):
        return False


def fetch_entry(cfg: Config, entry: WatchlistEntry) -> list[Listing]:
    """Network only (safe on a pool thread): the board's intern postings, labelled with the watched company.
    Raises on any error."""
    reader = READERS.get(entry.ats)
    if reader is None:
        raise ValueError(f"unknown ats {entry.ats}")
    title_re = re.compile(str(_wl(cfg).get("title_regex", r"\bintern")), re.I)
    kept = [it for it in reader.fetch(entry, cfg) if title_re.search(it.title or "")]
    for it in kept:
        it.company = entry.company or it.company
        it.source = f"watch:{entry.company}"
    return kept


def record_poll(conn: sqlite3.Connection, entry: WatchlistEntry, items: list[Listing] | None,
                error: str | None) -> None:
    """DB side of a poll. A 429 never counts as a failure; on a paced reader (Workday) it does not even stamp the
    poll time, so the board is tried again as soon as its host's backoff ends (never given up)."""
    if error is not None:
        limited = is_rate_limited(error)
        fields: dict = {"last_error": error[:300],
                        "consecutive_failures": entry.consecutive_failures if limited else entry.consecutive_failures + 1}
        reader = READERS.get(entry.ats)
        if not (limited and reader is not None and not reader.api):
            fields["last_polled_at"] = now_iso()
        db.watchlist_update(conn, entry.id, **fields)
        log.warning("watchlist poll failed for %s (%s): %s", entry.company, entry.ats, error)
        return
    db.watchlist_update(conn, entry.id, last_polled_at=now_iso(), last_ok_at=now_iso(), last_error=None,
                        last_count=len(items or []), consecutive_failures=0)


def _skip_busy(entry: WatchlistEntry) -> bool:
    if entry.ats == "workday" and smartapply_workday_busy():
        log.info("watchlist: %s skipped this round, Smart Apply is filling a Workday application", entry.company)
        return True
    return False


def poll_entry(conn: sqlite3.Connection, cfg: Config, entry: WatchlistEntry) -> list[Listing]:
    if _skip_busy(entry):
        return []           # not polled: last_polled_at unchanged, so it is due again next round
    try:
        items = fetch_entry(cfg, entry)
    except Exception as e:  # noqa: BLE001
        record_poll(conn, entry, None, str(e))
        return []
    record_poll(conn, entry, items, None)
    return items


def fetch_many(cfg: Config, entries: list[WatchlistEntry], *, workers: int = 8
               ) -> list[tuple[WatchlistEntry, list[Listing] | None, str | None]]:
    """Fetch boards on a small thread pool (network only). Returns (entry, items, error) in the input order;
    boards skipped while Smart Apply is on Workday are left out."""
    todo = [e for e in entries if not _skip_busy(e)]

    def one(e: WatchlistEntry):
        try:
            return e, fetch_entry(cfg, e), None
        except Exception as ex:  # noqa: BLE001
            return e, None, str(ex) or ex.__class__.__name__

    if len(todo) <= 1 or workers <= 1:
        return [one(e) for e in todo]
    with ThreadPoolExecutor(max_workers=min(workers, len(todo)), thread_name_prefix="watch-fetch") as ex:
        return list(ex.map(one, todo))


# ----------------------------------------------------------------------------- one-time backfill

_SUFFIX = {"inc", "llc", "ltd", "corp", "corporation", "co", "the", "company", "group", "holdings", "plc", "lp",
           "technologies", "technology"}


def _norm_name(s: str | None) -> str:
    toks = re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split()
    core = [t for t in toks if t not in _SUFFIX] or toks
    return "".join(core)


def _names_match(a: str | None, b: str | None) -> bool:
    x, y = _norm_name(a), _norm_name(b)
    if not x or not y:
        return False
    return x == y or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x)))


def _board_total(cfg: Config, kind: str, ident: dict, company: str) -> int:
    reader = READERS[kind]
    e = WatchlistEntry(id=0, company=company, ats=kind, board=ident.get("board"), host=ident.get("host"),
                       tenant=ident.get("tenant"), site=ident.get("site"), search_text="", enabled=True,
                       added_by="probe", added_at="", poll_minutes=60)
    if reader.total is not None:
        return int(reader.total(e, cfg))
    return len(reader.fetch(e, cfg))


def probe_board(cfg: Config, kind: str, ident: dict, company: str) -> tuple[bool, str | None]:
    """The cheap check before a board is enabled: it answers and lists at least one posting. A 429 counts as an
    answer (Workday throttles per host cluster; a busy cluster is no reason to give a board up)."""
    try:
        n = _board_total(cfg, kind, ident, company)
    except HttpError as e:
        if e.status == 429:
            return True, None      # the board answered; the host is throttling us (the watcher backs off per host)
        return False, f"backfill check: {e}"[:300]
    except Exception as e:  # noqa: BLE001
        return False, f"backfill check: {e.__class__.__name__}: {e}"[:300]
    return (True, None) if n > 0 else (False, "backfill check: board lists no jobs")


def _gh_board_name(slug: str) -> str | None:
    import json
    try:
        raw = greenhouse._http_get(f"https://boards-api.greenhouse.io/v1/boards/{slug}", timeout=15,
                                   headers={"Accept": "application/json"})
        return (json.loads(raw.decode("utf-8")) or {}).get("name")
    except Exception:  # noqa: BLE001
        return None


def guess_board(company: str) -> tuple[str, dict] | None:
    """A scored company with no job URL on a known board: try its name as a Greenhouse, Ashby and Lever board. Only a
    board that proves it is this company is kept (Greenhouse: the board's own name; Ashby/Lever, which publish no
    name: the company's name appears in a posting), so a same-slug stranger is never watched under its name."""
    cands = greenhouse._board_candidates(company)[:2]
    want = _norm_name(company)
    if not cands or len(want) < 3:
        return None
    for slug in cands:
        name = _gh_board_name(slug)
        if name and _names_match(name, company):
            try:
                if greenhouse.list_jobs(slug, content=False):
                    return "greenhouse", {"board": slug, "host": None, "tenant": None, "site": None}
            except Exception:  # noqa: BLE001
                pass
    slug = cands[0]
    for kind, fn in (("ashby", ashby.list_jobs), ("lever", lever.list_postings)):
        try:
            items = fn(slug)
        except Exception:  # noqa: BLE001
            continue
        if any(want in re.sub(r"[^a-z0-9]+", "", (it.jd_text or "").lower()) for it in items[:10]):
            return kind, {"board": slug, "host": None, "tenant": None, "site": None}
    return None


def backfill(conn: sqlite3.Connection, cfg: Config, *, days: int | None = None, apply: bool = False,
             guess: bool = True, guess_tiers: Iterable[str] | None = None, workers: int = 8,
             progress: Callable[[str], None] | None = None) -> dict:
    """Watch the board of every job ever stored (any state, any tier; `days` limits it to recent jobs) and of every
    company in company_scores with a findable board (Alex 2026-12-15: grow the watch list in one batch).

    Dry run (apply=False): no network, counts only. apply=True: every new board gets the cheap check first
    (`probe_board`: answers and lists jobs); a board that fails is stored disabled with the reason in last_error.
    Greenhouse jobs on a company domain have their board read from the page or guessed (network, apply only);
    scored companies with no board are guessed (`guess_board`) for the tiers in `guess_tiers` (default all)."""
    say = progress or (lambda s: None)
    q = "SELECT company, url FROM jobs"
    args: tuple = ()
    if days:
        q += " WHERE first_seen>=?"
        args = ((datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat(),)
    rows = conn.execute(q + " ORDER BY first_seen DESC", args).fetchall()
    existing = {_key(e.ats, {"board": e.board, "host": e.host, "tenant": e.tenant, "site": e.site})
                for e in db.watchlist_all(conn)}
    watched_companies = {e.company for e in db.watchlist_all(conn)}
    new: dict[tuple, tuple[str, dict, str]] = {}            # key -> (kind, ident, company)
    unknown_board: dict[str, str] = {}                      # company -> url (Greenhouse on a company domain)
    covered: set[str] = set(watched_companies)
    out = {"jobs": len(rows), "no_ats": 0, "boards_seen": 0, "already": 0, "new_by_ats": {}, "added": [],
           "disabled": [], "gh_unknown": 0, "guess_candidates": 0, "guess_by_tier": {}, "guessed": []}
    seen_keys: set[tuple] = set()
    for r in rows:
        company, url = r[0] or "", r[1] or ""
        kind, ident = board_identity(url, company, network=False)
        if kind is None:
            out["no_ats"] += 1
            continue
        if ident is None:
            if company not in covered:
                unknown_board.setdefault(company, url)
            continue
        covered.add(company)
        k = _key(kind, ident)
        if k in seen_keys:
            continue
        seen_keys.add(k)
        if k in existing:
            out["already"] += 1
            continue
        new[k] = (kind, ident, company)
    out["boards_seen"] = len(seen_keys)
    for kind, _, _ in new.values():
        out["new_by_ats"][kind] = out["new_by_ats"].get(kind, 0) + 1
    unknown_board = {c: u for c, u in unknown_board.items() if c not in covered}
    out["gh_unknown"] = len(unknown_board)
    tiers = tier_map(conn, cfg, [r[0] for r in conn.execute("SELECT company FROM company_scores")])
    want_tiers = set(guess_tiers) if guess_tiers else {"S", "A", "B", "C", "D"}
    to_guess = [c for c, t in sorted(tiers.items(), key=lambda kv: (TIER_ORDER.get(kv[1], 9), kv[0]))
                if guess and c not in covered and c not in unknown_board and t in want_tiers]
    out["guess_candidates"] = len(to_guess)
    for c in to_guess:
        t = tiers[c]
        out["guess_by_tier"][t] = out["guess_by_tier"].get(t, 0) + 1
    if not apply:
        out["added"] = [(c, kind) for kind, _, c in new.values()]
        return out

    # Greenhouse on a company domain: the board token from the page, else guessed from the job id.
    from .jd import board_from_html
    from .util import http_get

    def gh_lookup(item):
        company, url = item
        kind, params = detect_ats(url)
        board = None
        try:
            board = board_from_html(http_get(url, timeout=15).decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            board = None
        if not board:
            try:
                board = greenhouse.guess_board(company, params["job_id"])
            except Exception:  # noqa: BLE001
                board = None
        return company, board

    if unknown_board:
        say(f"reading {len(unknown_board)} Greenhouse board token(s) from company pages")
        with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            for company, board in ex.map(gh_lookup, unknown_board.items()):
                if board:
                    ident = {"board": board, "host": None, "tenant": None, "site": None}
                    k = _key("greenhouse", ident)
                    if k not in existing and k not in new:
                        new[k] = ("greenhouse", ident, company)

    if to_guess:
        say(f"guessing boards for {len(to_guess)} scored compan(ies) with no board")
        with ThreadPoolExecutor(max_workers=max(1, min(workers, 4))) as ex:
            for company, hit in zip(to_guess, ex.map(guess_board, to_guess)):
                if hit:
                    kind, ident = hit
                    k = _key(kind, ident)
                    if k not in existing and k not in new:
                        new[k] = (kind, ident, company)
                        out["guessed"].append((company, kind))

    items = list(new.values())
    say(f"checking {len(items)} new board(s) before enabling them")

    def check(item):
        kind, ident, company = item
        return item, probe_board(cfg, kind, ident, company)

    wl = _wl(cfg)
    guessed = {(c, k) for c, k in out["guessed"]}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i, ((kind, ident, company), (ok, reason)) in enumerate(ex.map(check, items), 1):
            search_text = str(wl.get("workday_search_text", "intern")) if kind == "workday" else "intern"
            by = "backfill_guess" if (company, kind) in guessed else "backfill"
            if db.watchlist_find(conn, kind, ident["board"], ident["host"], ident["tenant"], ident["site"]):
                out["already"] += 1
                continue
            wid = db.watchlist_insert(conn, company=company, ats=kind, search_text=search_text, added_by=by,
                                      poll_minutes=int(wl.get("default_poll_minutes", 60)), **ident)
            if ok:
                out["added"].append((company, kind))
            else:
                db.watchlist_update(conn, wid, enabled=False, last_error=reason)
                out["disabled"].append((company, kind, reason))
            if i % 100 == 0:
                say(f"  {i}/{len(items)} checked")
    return out
