"""Watch survey (Dec 14 audit: 16 S and about 30 A companies had no watched board). For every company of the given
tiers with no enabled watchlist row, find the careers platform it uses, first from its past job URLs in the DB (short
links resolved), then from its careers page, and probe the board with the matching watch reader. Each company gets a
status: watchable (a reader answered), watched (an alias row already covers it), blocked (bot wall or refused API),
custom (own site, no public JSON found) or no board found. `python -m pipeline watch-survey` prints a Markdown report;
`--apply` adds the watchable boards to the watchlist (the only write)."""

from __future__ import annotations

import logging
import re
import sqlite3
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field

from . import db
from .config import Config
from .dedupe import norm_company
from .models import WatchlistEntry
from .sources import ashby, greenhouse, lever, watch_readers, workday
from .urlnorm import detect_ats
from .util import HttpError

log = logging.getLogger("pipeline.watch_survey")

# Companies with a single-company reader (sources/watch_readers.SINGLE_COMPANY), matched on the scored name.
COMPANY_READERS = [
    (re.compile(r"^google\b", re.I), "google"),
    (re.compile(r"^apple\b", re.I), "apple"),
    (re.compile(r"^amazon\b", re.I), "amazon"),
    (re.compile(r"^tiktok\b", re.I), "tiktok"),
    (re.compile(r"^atlassian\b", re.I), "atlassian"),
    (re.compile(r"^goldman sachs\b", re.I), "goldman"),
]

# Boards found by hand (survey 2026-12-15) where the job links do not name them: the company page hides the token
# (Cloudflare in front of hudsonrivertrading.com) or the board token is not guessable (optiverus, a16z).
KNOWN_BOARDS = {
    "hudson river trading": ("greenhouse", {"board": "wehrtyou"}),
    "microsoft": ("eightfold", {"host": "apply.careers.microsoft.com", "domain": "microsoft.com"}),
    "qualcomm": ("eightfold", {"host": "qualcomm.eightfold.ai", "domain": "qualcomm.com"}),
    "susquehanna international group": ("jibe", {"host": "careers.sig.com"}),
    "intuit": ("radancy", {"host": "jobs.intuit.com"}),
    "andreessen horowitz": ("greenhouse", {"board": "a16z"}),
    "optiver": ("greenhouse", {"board": "optiverus"}),   # optiver.com gh_jid links; "optiverprivate" is a test board
}

# Names that norm_company cannot pair (scored name -> watchlist company).
ALIASES = {"initech": "initech global"}

# Career hosts with no reader, and what the survey (2026-12-15) saw there.
HOST_NOTES = [
    (r"(^|\.)icims\.com$", "blocked", "iCIMS", "job pages answer automated requests with a Human Verification wall"),
    (r"(^|\.)tesla\.com$", "blocked", "custom (Tesla)", "Akamai Access Denied on the careers API"),
    (r"(^|\.)citadel\.com$", "blocked", "custom (Citadel)", "Cloudflare challenge on every careers page"),
    (r"(^|\.)metacareers\.com$", "manual", "custom (Meta)", "search is a GraphQL app that needs a browser session (HTTP 400)"),
    (r"(^|\.)(jobs\.bytedance\.com|joinbytedance\.com)$", "blocked", "custom (ByteDance)",
     "Akamai Access Denied / 405 on the search API"),
    (r"(^|\.)(avature\.net|careers\.twosigma\.com)$", "custom", "Avature", "HTML only, no public JSON"),
    (r"(^|\.)tal\.net$", "custom", "Oleeo (tal.net)", "HTML only, no public JSON"),
    (r"(^|\.)dayforcehcm\.com$", "blocked", "Dayforce", "job search API answers 403"),
    (r"(^|\.)shopify\.com$", "custom", "custom (Shopify)", "own site, no public JSON found"),
    (r"(^|\.)x\.ai$", "custom", "custom (xAI)", "client-rendered page; Greenhouse board xai gone since 2026-11-21"),
    (r"(^|\.)careers\.snowflake\.com$", "custom", "Phenom", "Phenom site; Snowflake also posts to Ashby"),
]

SHORT_LINK_HOSTS = ("go.vansh.nyc",)
BOT_WALL = re.compile(r"Just a moment|Human Verification|Access Denied|cf-chl|captcha", re.I)
_SUFFIX = {"capital", "financial", "technologies", "technology", "inc", "llc", "group", "holdings", "corp",
           "corporation", "company", "co", "and", "services", "lp", "llp"}


@dataclass
class Row:
    company: str
    tier: str
    platform: str = ""
    board: str = ""
    how: str = ""
    status: str = "no board found"
    note: str = ""
    kind: str | None = None
    cols: dict = field(default_factory=dict)   # watchlist columns when watchable
    jobs: int = 0


def is_alias(a: str, b: str) -> bool:
    """Same company under two names ("Palantir Technologies" / "Palantir", "Tower Research" / "Tower Research
    Capital"); "Uber" / "Uber Freight" are not."""
    x, y = norm_company(a).replace(" and ", " "), norm_company(b).replace(" and ", " ")
    if not x or not y:
        return False
    if ALIASES.get(x) == y or ALIASES.get(y) == x:
        return True
    if x == y:
        return True
    short, long_ = (x, y) if len(x) < len(y) else (y, x)
    if not long_.startswith(short + " "):
        return False
    return all(t in _SUFFIX for t in long_[len(short):].split())


def target_companies(conn: sqlite3.Connection, cfg: Config, tiers: tuple[str, ...]) -> list[tuple[str, str]]:
    from .rank import company_tier
    out = []
    rows = conn.execute("SELECT company FROM company_scores ORDER BY score DESC, company").fetchall()
    for (name,) in rows:
        t = company_tier(conn, cfg, name)
        if t in tiers:
            out.append((name, t))
    order = {t: i for i, t in enumerate("SABCD")}
    return sorted(out, key=lambda r: order.get(r[1], 9))


def _job_urls(conn: sqlite3.Connection, company: str) -> list[tuple[str, int]]:
    """(url, count of jobs on that host) most common host first, one example URL per host (the newest)."""
    rows = conn.execute("SELECT url FROM jobs WHERE company=? ORDER BY first_seen DESC", (company,)).fetchall()
    hosts: Counter = Counter()
    first: dict[str, str] = {}
    for (u,) in rows:
        h = urllib.parse.urlsplit(u or "").netloc.lower()
        hosts[h] += 1
        first.setdefault(h, u)
    return [(first[h], n) for h, n in hosts.most_common()]


def _board_label(kind: str, cols: dict) -> str:
    bits = [cols.get(k) for k in ("host", "tenant", "site", "board") if cols.get(k)]
    return "/".join(str(b) for b in bits) or kind


def candidate(kind: str | None, params: dict, company: str, *, network: bool) -> dict | None:
    """Watchlist columns for a detect_ats result, or None."""
    if kind == "greenhouse":
        board = params.get("board")
        if not board and network and params.get("job_id"):
            board = greenhouse.guess_board(company, params["job_id"])
        return {"board": board} if board else None
    if kind == "lever":
        return {"board": params["company"]}
    if kind == "ashby":
        return {"board": params["org"]}
    if kind == "workday":
        return {"host": params["host"], "tenant": params["tenant"], "site": params["site"]}
    cols = watch_readers.board_fields(kind or "", params)
    return {k: v for k, v in cols.items() if v} if cols else None


def probe(kind: str, cols: dict) -> int:
    """How many postings the board lists now (raises on any failure)."""
    if kind == "greenhouse":
        return len(greenhouse.list_jobs(cols["board"], content=False))
    if kind == "lever":
        return len(lever.list_postings(cols["board"]))
    if kind == "ashby":
        return len(ashby.list_jobs(cols["board"]))
    if kind == "workday":
        return len(workday.list_jobs(cols["host"], cols["tenant"], cols["site"], max_pages=1, min_gap_s=5.0))
    e = WatchlistEntry(id=0, company="", ats=kind, board=cols.get("board"), host=cols.get("host"),
                       tenant=cols.get("tenant"), site=cols.get("site"), search_text="intern", enabled=True,
                       added_by="survey", added_at="", poll_minutes=15)
    return len(watch_readers.READERS[kind](e))


def _host_note(url: str) -> tuple[str, str, str] | None:
    host = urllib.parse.urlsplit(url or "").netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    for rx, status, platform, note in HOST_NOTES:
        if re.search(rx, host):
            return status, platform, note
    return None


_SNIFF = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9_-]+)", re.I),
     lambda m: {"board": m.group(1).lower()}),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([A-Za-z0-9_.-]+)"), lambda m: {"board": m.group(1)}),
    ("lever", re.compile(r"jobs\.lever\.co/([A-Za-z0-9_.-]+)"), lambda m: {"board": m.group(1)}),
    ("smartrecruiters", re.compile(r"jobs\.smartrecruiters\.com/([A-Za-z0-9_-]+)"), lambda m: {"board": m.group(1)}),
    ("workday", re.compile(r"https?://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)"),
     lambda m: {"host": f"{m.group(1)}.{m.group(2)}.myworkdayjobs.com", "tenant": m.group(1), "site": m.group(3)}),
]


def sniff(html: str) -> tuple[str, dict] | None:
    """An ATS board referenced from a careers page."""
    for kind, rx, cols in _SNIFF:
        m = rx.search(html or "")
        if m and m.group(1).lower() not in ("embed", "js", "job_board"):
            return kind, cols(m)
    return None


def _resolve(url: str) -> str | None:
    from .collector import _resolve as resolve
    return resolve(url)


def _fetch_page(url: str) -> tuple[str | None, str | None]:
    """(html, error). A bot wall is an error."""
    from .sources import pacing
    try:
        raw = pacing.get(url, timeout=20, headers={"Accept": "text/html"})
    except HttpError as e:
        return None, str(e)
    text = raw.decode("utf-8", errors="replace")
    if len(text) < 20000 and BOT_WALL.search(text):
        return None, "bot wall"
    return text, None


def survey_company(conn: sqlite3.Connection, company: str, tier: str, watched: list[WatchlistEntry], *,
                   network: bool) -> Row:
    row = Row(company=company, tier=tier)
    alias = [w for w in watched if is_alias(w.company, company)]
    urls = _job_urls(conn, company)
    row.jobs = sum(n for _, n in urls)
    if alias:
        w = alias[0]
        row.platform, row.board, row.how = w.ats, _board_label(w.ats, w.__dict__), "watchlist"
        row.status, row.note = "watched", f"already watched as \"{w.company}\""
        return row
    for rx, kind in COMPANY_READERS:
        if rx.search(company):
            row.platform, row.kind, row.cols, row.how = kind, kind, {}, "single-company reader"
            return _probe_into(row, network)

    tried: list[tuple[str, dict, str]] = []
    notes: list[tuple[str, str, str, str]] = []
    custom_pages: list[str] = []
    for url, n in urls:
        how = f"job URL ({n} job{'s' if n != 1 else ''})"
        host = urllib.parse.urlsplit(url).netloc.lower()
        if host in SHORT_LINK_HOSTS:
            if not network:
                continue
            real = _resolve(url)
            if not real or urllib.parse.urlsplit(real).netloc.lower() in SHORT_LINK_HOSTS:
                continue
            url, how = real, f"short link ({n}) -> {urllib.parse.urlsplit(real).netloc}"
        kind, params = detect_ats(url)
        cols = candidate(kind, params, company, network=network) if kind else None
        if kind and cols:
            if all((kind, cols) != (k, c) for k, c, _ in tried):
                tried.append((kind, cols, how))
            continue
        hn = _host_note(url)
        if hn:
            notes.append((*hn, how))
        elif not kind:
            custom_pages.append(url)
    known = KNOWN_BOARDS.get(company.lower())
    if known:
        kcols = candidate(known[0], known[1], company, network=False)
        if kcols:
            tried = [t for t in tried if (t[0], t[1]) != (known[0], kcols)]
            tried.insert(0, (known[0], kcols, "known board (survey 2026-12-15)"))
    if not tried and network:
        for page in custom_pages[:2]:
            html, err = _fetch_page(page)
            if err:
                notes.append(("blocked" if err == "bot wall" or "403" in err else "custom",
                              f"custom ({urllib.parse.urlsplit(page).netloc})", f"careers page: {err}", "careers page"))
                continue
            found = sniff(html or "")
            if found:
                tried.append((found[0], found[1], "careers page"))
                break
            notes.append(("custom", f"custom ({urllib.parse.urlsplit(page).netloc})", "no ATS link on the page",
                          "careers page"))

    errors = []
    for kind, cols, how in tried:
        row.platform, row.kind, row.cols, row.how = kind, kind, cols, how
        row.board = _board_label(kind, cols)
        if not network:
            row.status = "candidate"
            return row
        _probe_into(row, network)
        if row.status == "watchable":
            return row
        errors.append(f"{row.board}: {row.note}")
    if errors:
        row.note = "; ".join(errors)
        return row
    if notes:
        status, platform, note, how = notes[0]
        row.status, row.platform, row.note, row.how, row.kind = status, platform, note, how, None
        return row
    row.how = "job URLs" if urls else "no jobs in DB"
    row.status = "no board found"
    return row


def _probe_into(row: Row, network: bool) -> Row:
    if not network:
        row.status = "candidate"
        return row
    try:
        n = probe(row.kind or "", row.cols)
    except HttpError as e:
        row.status = "blocked" if e.status in (401, 403, 405, 429) else "failed"
        row.note = str(e)
        return row
    except Exception as e:  # noqa: BLE001
        row.status, row.note = "failed", f"{type(e).__name__}: {e}"[:160]
        return row
    row.status, row.note = "watchable", f"{n} posting(s) listed now"
    return row


def run(conn: sqlite3.Connection, cfg: Config, *, tiers: tuple[str, ...] = ("S", "A"), network: bool = True,
        only: list[str] | None = None) -> list[Row]:
    watched = [w for w in db.watchlist_all(conn) if w.enabled]
    names = {w.company for w in watched}
    out = []
    for company, tier in target_companies(conn, cfg, tiers):
        if company in names or (only and company not in only):
            continue
        r = survey_company(conn, company, tier, watched, network=network)
        log.info("survey %s (%s): %s %s %s", company, tier, r.status, r.platform, r.board)
        out.append(r)
    return out


def apply(conn: sqlite3.Connection, rows: list[Row]) -> list[tuple[str, str]]:
    """Add a watchlist row for every watchable company (one per board). Returns (company, kind) added."""
    added = []
    for r in rows:
        if r.status != "watchable" or not r.kind:
            continue
        c = r.cols
        if db.watchlist_find(conn, r.kind, c.get("board"), c.get("host"), c.get("tenant"), c.get("site")):
            continue
        minutes = 60 if r.kind == "workday" else watch_readers.POLL_MINUTES.get(r.kind, 15)
        db.watchlist_insert(conn, company=r.company, ats=r.kind, board=c.get("board"), host=c.get("host"),
                            tenant=c.get("tenant"), site=c.get("site"), search_text="intern", added_by="survey",
                            poll_minutes=minutes)
        added.append((r.company, r.kind))
    return added


def report(rows: list[Row], *, title: str = "Watch survey") -> str:
    by_status = Counter(r.status for r in rows)
    watchable = [r for r in rows if r.status == "watchable"]
    by_platform = Counter(r.platform for r in watchable)
    lines = [f"# {title}", "",
             f"{len(rows)} companies without an enabled watched board under their scored name. "
             + ", ".join(f"{k}: {v}" for k, v in sorted(by_status.items())) + ".", "",
             "Watchable by platform: " + ", ".join(f"{k} {v}" for k, v in by_platform.most_common()) + ".", "",
             "| Company | Tier | Platform | Board | How found | Status | Note |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        cells = [r.company, r.tier, r.platform or "-", r.board or "-", r.how or "-", r.status, r.note or ""]
        lines.append("| " + " | ".join(c.replace("|", "/") for c in cells) + " |")
    return "\n".join(lines) + "\n"
