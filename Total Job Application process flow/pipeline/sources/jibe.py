"""iCIMS career sites built on Jibe (careers.amd.com, careers.sig.com): the site's own /api/jobs search, which is public
JSON. The *.icims.com job pages themselves answer automated requests with a "Human Verification" wall, so this is the
only way to watch these companies. Watch row: ats "jibe", host = the career site host."""

from __future__ import annotations

import json
import urllib.parse

from ..models import Listing
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

PAGE = 10  # the API's fixed page size


def _url(host: str, d: dict) -> str:
    slug = str(d.get("slug") or d.get("req_id") or "")
    # The community lists link AMD as careers.amd.com/jobs/<id>?icims=1&lang=en-us; the same form keeps one job row.
    q = "icims=1&lang=en-us" if (d.get("ats_code") or "").lower() == "icims" else "lang=en-us"
    return f"https://{host}/jobs/{slug}?{q}"


def _location(d: dict) -> str:
    full = (d.get("full_location") or "").strip()
    if full:
        return full
    parts = [d.get("city"), d.get("state"), d.get("country")]
    return ", ".join(str(x).strip() for x in parts if x and str(x).strip())


def _text(d: dict) -> str:
    parts = [html_to_text(d.get(k) or "") for k in ("description", "responsibilities", "qualifications")]
    return "\n\n".join(p for p in parts if p).strip()


def _to_listing(host: str, d: dict) -> Listing:
    title = (d.get("title") or "").strip()
    rid = str(d.get("req_id") or d.get("slug") or "")
    loc = _location(d)
    return Listing(
        source=f"watch:jibe:{host}",
        source_id=rid,
        company=(d.get("hiring_organization") or d.get("brand") or host),
        title=title,
        url=_url(host, d),
        locations=[loc] if loc else [],
        category=normalize_category("", title),
        date_posted=str(d.get("posted_date") or d.get("create_date") or "")[:10],
        active=True,
        jd_text=_text(d) or None,
        ats=None,  # Smart Apply has no name for these hosts (its agent fills them)
        ats_id=None,
    )


def list_jobs(host: str, *, search_text: str = "intern", max_pages: int = 5, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    for page in range(1, max_pages + 1):
        q = urllib.parse.urlencode({"keywords": search_text, "page": page, "sortBy": "posted_date",
                                    "descending": "true", "internal": "false"})
        raw = _http_get(f"https://{host}/api/jobs?{q}", timeout=timeout, headers={"Accept": "application/json"})
        data = json.loads(raw.decode("utf-8"))
        jobs = [j.get("data") for j in data.get("jobs") or [] if isinstance(j, dict) and isinstance(j.get("data"), dict)]
        out.extend(_to_listing(host, d) for d in jobs)
        if not jobs or page * PAGE >= int(data.get("totalCount") or 0):
            break
    return out

