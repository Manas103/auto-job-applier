"""SmartRecruiters public postings API (LinkedIn, ServiceNow, Bosch, NBCUniversal, LLNL, ...). No key needed.
Watch row: ats "smartrecruiters", board = the company identifier in jobs.smartrecruiters.com/<identifier>/<id>."""

from __future__ import annotations

import json
import urllib.parse

from ..models import Listing
from ..util import HttpError
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

API = "https://api.smartrecruiters.com/v1/companies/{company}/postings"
PAGE = 100


def _location(p: dict) -> str:
    loc = p.get("location") or {}
    if not isinstance(loc, dict):
        return ""
    if loc.get("fullLocation"):
        return str(loc["fullLocation"]).strip()
    parts = [loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()]
    out = ", ".join(str(x) for x in parts if x)
    if loc.get("remote"):
        out = (out + " (Remote)").strip()
    return out


def _to_listing(company: str, p: dict) -> Listing:
    title = (p.get("name") or "").strip()
    pid = str(p.get("id") or "")
    loc = _location(p)
    return Listing(
        source=f"watch:smartrecruiters:{company}",
        source_id=pid,
        company=((p.get("company") or {}).get("name") if isinstance(p.get("company"), dict) else None) or company,
        title=title,
        url=f"https://jobs.smartrecruiters.com/{company}/{pid}",
        locations=[loc] if loc else [],
        category=normalize_category("", title),
        date_posted=(p.get("releasedDate") or "")[:10],
        active=True,
        jd_text=None,
        ats="smartrecruiters",  # the name Smart Apply's intake.detect_ats gives this host
        ats_id=f"{company}:{pid}" if pid else None,
    )


def list_jobs(company: str, *, search_text: str = "intern", max_pages: int = 5, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    for page in range(max_pages):
        q = urllib.parse.urlencode({"q": search_text, "limit": PAGE, "offset": page * PAGE})
        raw = _http_get(API.format(company=urllib.parse.quote(company)) + "?" + q, timeout=timeout,
                        headers={"Accept": "application/json"})
        data = json.loads(raw.decode("utf-8"))
        content = [p for p in data.get("content") or [] if isinstance(p, dict)]
        out.extend(_to_listing(company, p) for p in content)
        if not content or (page + 1) * PAGE >= int(data.get("totalFound") or 0):
            break
    return out


def job_text(data: dict) -> str:
    sections = ((data.get("jobAd") or {}).get("sections") or {}) if isinstance(data, dict) else {}
    parts = []
    for key in ("jobDescription", "qualifications", "additionalInformation", "companyDescription"):
        sec = sections.get(key) or {}
        body = html_to_text(sec.get("text") or "") if isinstance(sec, dict) else ""
        if body:
            head = (sec.get("title") or "").strip()
            parts.append(f"{head}\n{body}" if head else body)
    return "\n\n".join(parts).strip()


def get_job_text(company: str, posting_id: str, *, timeout: int = 30) -> str | None:
    if not company or not posting_id:
        return None
    try:
        raw = _http_get(API.format(company=urllib.parse.quote(company)) + f"/{posting_id}", timeout=timeout,
                        headers={"Accept": "application/json"})
        return job_text(json.loads(raw.decode("utf-8"))) or None
    except (HttpError, json.JSONDecodeError):
        return None
