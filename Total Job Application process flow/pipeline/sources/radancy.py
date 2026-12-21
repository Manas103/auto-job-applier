"""Radancy (TalentBrew) career sites such as jobs.intuit.com: /search-jobs/results answers JSON whose "results" field
is the result list as HTML. Watch row: ats "radancy", host = the career site host. No posting dates in the list (the
first poll seeds quietly); the JD stage reads the job page."""

from __future__ import annotations

import html as _html
import json
import re
import urllib.parse

from ..models import Listing
from . import pacing
from .base import normalize_category, strip_tags

_http_get = pacing.get  # monkeypatch target

PAGE = 50
_ITEM = re.compile(r'<a\s+href="(/job/[^"]+)"[^>]*>(.*?)</a>', re.S | re.I)
_TITLE = re.compile(r"<h2[^>]*>(.*?)</h2>", re.S | re.I)
_LOC = re.compile(r'<span class="job-location"[^>]*>(.*?)</span>', re.S | re.I)


def parse_results(host: str, results_html: str) -> list[Listing]:
    out: list[Listing] = []
    seen: set[str] = set()
    for href, inner in _ITEM.findall(results_html or ""):
        href = _html.unescape(href)
        if href in seen:
            continue
        seen.add(href)
        tm = _TITLE.search(inner)
        title = strip_tags(tm.group(1)) if tm else ""
        if not title:
            continue
        lm = _LOC.search(inner)
        loc = strip_tags(lm.group(1)) if lm else ""
        jid = href.rstrip("/").rsplit("/", 1)[-1]
        out.append(Listing(
            source=f"watch:radancy:{host}",
            source_id=jid,
            company=host,
            title=title,
            url=f"https://{host}{href}",
            locations=[loc] if loc else [],
            category=normalize_category("", title),
            date_posted="",
            active=True,
            jd_text=None,
            ats=None,
            ats_id=None,
        ))
    return out


def list_jobs(host: str, *, search_text: str = "intern", max_pages: int = 3, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    for page in range(1, max_pages + 1):
        q = urllib.parse.urlencode({"ActiveFacetID": 0, "CurrentPage": page, "RecordsPerPage": PAGE, "Distance": 50,
                                    "RadiusUnitType": 0, "Keywords": search_text, "ShowRadius": "False",
                                    "IsPagination": "True" if page > 1 else "False", "FacetType": 0,
                                    "SearchResultsModuleName": "Search Results",
                                    "SearchFiltersModuleName": "Search Filters", "SortCriteria": 0,
                                    "SortDirection": 1, "SearchType": 5})
        raw = _http_get(f"https://{host}/search-jobs/results?{q}", timeout=timeout,
                        headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
        data = json.loads(raw.decode("utf-8"))
        items = parse_results(host, data.get("results") or "")
        new = [i for i in items if i.url not in {o.url for o in out}]
        out.extend(new)
        if len(items) < PAGE or not new:
            break
    return out
