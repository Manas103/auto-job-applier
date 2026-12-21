"""Google careers (www.google.com/about/careers/applications). There is no JSON API; the results page carries the
jobs as JSON in its AF_initDataCallback 'ds:1' block, which this reads. Watch row: ats "google" (one row)."""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone

from ..models import Listing
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

RESULTS = "https://www.google.com/about/careers/applications/jobs/results"
_DS1 = re.compile(r"AF_initDataCallback\(\{key: 'ds:1',[^\n]*?data:")


def parse_results(html: str) -> tuple[list[list], int]:
    """(job rows, total hits) from a results page."""
    m = _DS1.search(html or "")
    if not m:
        raise ValueError("google: no ds:1 data block (page layout changed?)")
    data, _ = json.JSONDecoder().raw_decode(html[m.end():])
    rows = [r for r in (data[0] or []) if isinstance(r, list) and len(r) > 12] if data else []
    total = int(data[3]) if len(data) > 3 and isinstance(data[3], int) else len(rows)
    return rows, total


def _html_field(v) -> str:
    return html_to_text(v[1]) if isinstance(v, list) and len(v) > 1 and isinstance(v[1], str) else ""


def _date(v) -> str:
    try:
        return datetime.fromtimestamp(int(v[0]), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, IndexError, OSError):
        return ""


def to_listing(r: list) -> Listing:
    jid, title = str(r[0]), str(r[1] or "").strip()
    locs = [str(x[0]).strip() for x in (r[9] or []) if isinstance(x, list) and x and x[0]]
    jd = "\n\n".join(p for p in (_html_field(r[10]), _html_field(r[3]), _html_field(r[4])) if p).strip()
    return Listing(
        source="watch:google",
        source_id=jid,
        company=str(r[7] or "Google"),
        title=title,
        url=f"{RESULTS}/{jid}",  # the form the community lists use, so the same job keeps one row
        locations=locs,
        category=normalize_category("", title),
        date_posted=_date(r[12]),
        active=True,
        jd_text=jd or None,
        ats=None,
        ats_id=None,
    )


def list_jobs(*, search_text: str = "", max_pages: int = 5, timeout: int = 60) -> list[Listing]:
    """Intern-level postings, newest first. search_text narrows the query (empty: every intern posting)."""
    out: list[Listing] = []
    for page in range(1, max_pages + 1):
        params = {"target_level": "INTERN_AND_APPRENTICE", "sort_by": "date", "page": page}
        if search_text and search_text.lower() != "intern":
            params["q"] = search_text
        raw = _http_get(f"{RESULTS}?{urllib.parse.urlencode(params)}", timeout=timeout, headers={"Accept": "text/html"})
        rows, total = parse_results(raw.decode("utf-8", errors="replace"))
        out.extend(to_listing(r) for r in rows)
        if not rows or len(out) >= total:
            break
    return out
