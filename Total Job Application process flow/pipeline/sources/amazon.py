"""Amazon jobs (www.amazon.jobs/en/search.json): public JSON, U.S. postings matching the search text, newest first.
Watch row: ats "amazon" (one row covers every Amazon legal entity)."""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime

from ..models import Listing
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

BASE = "https://www.amazon.jobs"
PAGE = 100


def _date(s: str) -> str:
    try:
        return datetime.strptime((s or "").strip(), "%B %d, %Y").date().isoformat()
    except ValueError:
        return ""


def _to_listing(j: dict) -> Listing:
    title = (j.get("title") or "").strip()
    jid = str(j.get("id_icims") or j.get("id") or "")
    loc = (j.get("normalized_location") or j.get("location") or "").strip()
    parts = [html_to_text(j.get("description") or "")]
    for head, key in (("Basic qualifications", "basic_qualifications"),
                      ("Preferred qualifications", "preferred_qualifications")):
        body = html_to_text(j.get(key) or "")
        if body:
            parts.append(f"{head}\n{body}")
    jd = "\n\n".join(p for p in parts if p).strip()
    return Listing(
        source="watch:amazon",
        source_id=jid,
        company=j.get("company_name") or "Amazon",
        title=title,
        url=BASE + (j.get("job_path") or f"/en/jobs/{jid}"),
        locations=[loc] if loc else [],
        category=normalize_category("", title),
        date_posted=_date(j.get("posted_date") or ""),
        active=True,
        jd_text=jd or None,
        ats=None,
        ats_id=None,
    )


def list_jobs(*, search_text: str = "intern", max_pages: int = 3, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    for page in range(max_pages):
        q = urllib.parse.urlencode({"base_query": search_text, "result_limit": PAGE, "offset": page * PAGE,
                                    "sort": "recent", "country": "USA"})
        raw = _http_get(f"{BASE}/en/search.json?{q}", timeout=timeout, headers={"Accept": "application/json"})
        data = json.loads(raw.decode("utf-8"))
        jobs = [j for j in data.get("jobs") or [] if isinstance(j, dict)]
        out.extend(_to_listing(j) for j in jobs)
        if not jobs or (page + 1) * PAGE >= int(data.get("hits") or 0):
            break
    return out
