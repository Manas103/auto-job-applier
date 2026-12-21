"""Apple jobs (jobs.apple.com): the site's own search API. A CSRF token comes from /api/v1/CSRFToken in a response
header, with session cookies; both go back with the search POST. No login. Watch row: ats "apple" (one row).

Apple's search is loose: "intern" also matches internal/international (1,557 hits), and the U.S. location filter keeps
only postings tagged with the country itself, not its cities. So the reader asks for "internship" worldwide (176 hits,
125 with an intern title on 2026-12-15, Apple titles them "Internship - ...") and reads every page; the watchlist title
filter and the U.S. screen do the rest."""

from __future__ import annotations

import json

from ..models import Listing
from . import pacing
from .base import normalize_category

_new_session = pacing.Session  # monkeypatch target

BASE = "https://jobs.apple.com"
PAGE = 20


def _to_listing(r: dict) -> Listing:
    title = (r.get("postingTitle") or "").strip()
    pid = str(r.get("positionId") or str(r.get("id") or "").split("-")[0])
    locs = []
    for loc in r.get("locations") or []:
        if isinstance(loc, dict):
            # "name" is a city or metro ("Austin"); the country goes with it so the U.S.-only screen can read it
            name = ", ".join(x for x in (loc.get("name") or loc.get("city"), loc.get("stateProvince"),
                                         loc.get("countryName")) if x)
            if name and name not in locs:
                locs.append(name)
    return Listing(
        source="watch:apple",
        source_id=pid,
        company="Apple",
        title=title,
        url=f"{BASE}/en-us/details/{pid}",  # the form the community lists use
        locations=locs,
        category=normalize_category("", title),
        date_posted=str(r.get("postDateInGMT") or "")[:10],
        active=True,
        jd_text=None,  # jobSummary is a teaser; the JD stage reads the page
        ats=None,
        ats_id=None,
    )


def list_jobs(*, search_text: str = "internship", max_pages: int = 12, timeout: int = 60) -> list[Listing]:
    s = _new_session()
    s.get(f"{BASE}/api/v1/CSRFToken", timeout=timeout, headers={"Accept": "application/json"})
    token = s.last_headers.get("x-apple-csrf-token", "")
    headers = {"x-apple-csrf-token": token, "Origin": BASE, "Referer": f"{BASE}/en-us/search"}
    out: list[Listing] = []
    for page in range(1, max_pages + 1):
        body = {"query": search_text, "filters": {}, "page": page,
                "locale": "en-us", "sort": "newest",
                # without "format" the API answers an empty result (2026-12-15)
                "format": {"longDate": "MMMM D, YYYY", "mediumDate": "MMM D, YYYY"}}
        raw = s.post_json(f"{BASE}/api/v1/search", body, timeout=timeout, headers=headers)
        res = (json.loads(raw.decode("utf-8")) or {}).get("res") or {}
        rows = [r for r in res.get("searchResults") or [] if isinstance(r, dict)]
        out.extend(_to_listing(r) for r in rows)
        if not rows or page * PAGE >= int(res.get("totalRecords") or 0):
            break
    return out
