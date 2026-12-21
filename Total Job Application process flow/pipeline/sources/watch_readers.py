"""Watch readers beyond Greenhouse/Lever/Ashby/Workday (survey 2026-12-15, research/watch_survey_2026-12.md).

One table so watchlist.py needs only a dispatch line: `READERS[kind](entry)` lists a board's postings, `board_fields`
turns urlnorm.detect_ats params into a watchlist row's columns (auto-add), `JD_FETCHERS` read one posting's text for
jd.py. Platform readers cover many companies each (SmartRecruiters, Oracle HCM, Eightfold, Jibe, Rippling, Radancy);
the single-company readers (Google, Apple, Amazon, TikTok, Atlassian, Goldman Sachs) take one row each with no
board columns. All are polled by the API watch thread; calls to one host are spaced by `pacing.MIN_GAP_S`."""

from __future__ import annotations

from typing import Callable

from ..models import Listing, WatchlistEntry
from . import (amazon, apple, atlassian, eightfold, google, goldman, jibe, oracle_hcm, radancy, rippling,
               smartrecruiters, tiktok)


def _search(e: WatchlistEntry) -> str:
    return e.search_text or "intern"


READERS: dict[str, Callable[[WatchlistEntry], list[Listing]]] = {
    "smartrecruiters": lambda e: smartrecruiters.list_jobs(e.board or "", search_text=_search(e)),
    "oracle_hcm": lambda e: oracle_hcm.list_jobs(e.host or "", e.site or ""),  # its own keyword, see oracle_hcm.py
    "eightfold": lambda e: eightfold.list_jobs(e.host or "", e.board or None, search_text=_search(e)),
    "jibe": lambda e: jibe.list_jobs(e.host or "", search_text=_search(e)),
    "rippling": lambda e: rippling.list_jobs(e.board or ""),
    "radancy": lambda e: radancy.list_jobs(e.host or "", search_text=_search(e)),
    "google": lambda e: google.list_jobs(search_text=_search(e)),
    "apple": lambda e: apple.list_jobs(),  # its own query ("internship"); see sources/apple.py
    "amazon": lambda e: amazon.list_jobs(search_text=_search(e)),
    "tiktok": lambda e: tiktok.list_jobs(search_text=_search(e)),
    "atlassian": lambda e: atlassian.list_jobs(),
    "goldman": lambda e: goldman.list_jobs(search_text=_search(e)),
}

SINGLE_COMPANY = ("google", "apple", "amazon", "tiktok", "atlassian", "goldman")

# Minutes between polls for rows these readers add (watchlist.poll_interval falls back to the row's poll_minutes
# for kinds missing from config watchlist.poll_minutes_by_ats). TikTok and Apple read ~7-9 pages a poll, so they wait longer.
POLL_MINUTES = {k: 15 for k in READERS}
POLL_MINUTES["tiktok"] = POLL_MINUTES["apple"] = 30


def board_fields(kind: str, params: dict) -> dict | None:
    """Watchlist columns (board, host, site) for an apply URL's detect_ats params; None when it cannot be watched."""
    if kind == "smartrecruiters" and params.get("company"):
        return {"board": params["company"], "host": None, "site": None}
    if kind == "oracle_hcm" and params.get("host") and params.get("site"):
        return {"board": None, "host": params["host"], "site": params["site"]}
    if kind == "eightfold" and params.get("host"):
        return {"board": params.get("domain"), "host": params["host"], "site": None}
    if kind in ("jibe", "radancy") and params.get("host"):
        return {"board": None, "host": params["host"], "site": None}
    if kind == "rippling" and params.get("board"):
        return {"board": params["board"], "host": None, "site": None}
    return None


JD_FETCHERS: dict[str, Callable[[dict, int], str | None]] = {
    "smartrecruiters": lambda p, t: smartrecruiters.get_job_text(p.get("company") or "", p.get("posting_id") or "",
                                                                 timeout=t),
    "oracle_hcm": lambda p, t: oracle_hcm.get_job_text(p.get("host") or "", p.get("site"), p.get("job_id") or "",
                                                       timeout=t),
}
