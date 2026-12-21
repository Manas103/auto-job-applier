"""Oracle Cloud HCM candidate experience REST API (JPMorgan Chase, Uber, Lazard and many B/C companies).
Watch row: ats "oracle_hcm", host = <pod>.fa.<region>.oraclecloud.com, site = the site number (CX_1001, CX_1, ...).

The finder's keyword "intern" matches nearly everything (JPMorgan: 2,990 of 2,991 jobs, internal/international), while
"internship" filters (234 at JPMorgan, 20 at Uber, 39 at Lazard on 2026-12-15). The reader reads the newest
"internship" matches plus the newest page of all postings; the watchlist title filter keeps the internships."""

from __future__ import annotations

import json
import urllib.parse

from ..models import Listing
from ..util import HttpError
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

PAGE = 25
_REST = "https://{host}/hcmRestApi/resources/latest"


def job_url(host: str, site: str, job_id: str) -> str:
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job_id}"


def _to_listing(host: str, site: str, r: dict) -> Listing:
    title = (r.get("Title") or "").strip()
    jid = str(r.get("Id") or "")
    locs = [str(r.get("PrimaryLocation") or "").strip()]
    for s in r.get("secondaryLocations") or []:
        if isinstance(s, dict) and s.get("Name"):
            locs.append(str(s["Name"]).strip())
    locs = [x for i, x in enumerate(locs) if x and x not in locs[:i]]
    return Listing(
        source=f"watch:oracle_hcm:{host.split('.')[0]}",
        source_id=jid,
        company=host.split(".")[0],
        title=title,
        url=job_url(host, site, jid),
        locations=locs,
        category=normalize_category("", title),
        date_posted=str(r.get("PostedDate") or "")[:10],
        active=True,
        jd_text=None,
        ats="oracle_hcm",  # the name Smart Apply's intake.detect_ats gives these hosts
        ats_id=f"{host.split('.')[0]}:{jid}" if jid else None,
    )


def _page(host: str, site: str, offset: int, keyword: str | None, timeout: int) -> tuple[list[dict], int]:
    finder = f"findReqs;siteNumber={site}," + (f'keyword="{keyword}",' if keyword else "") + \
        f"limit={PAGE},offset={offset},sortBy=POSTING_DATES_DESC"
    url = (_REST.format(host=host) + "/recruitingCEJobRequisitions?onlyData=true"
           "&expand=requisitionList.secondaryLocations&finder=" + urllib.parse.quote(finder, safe=";=,"))
    raw = _http_get(url, timeout=timeout, headers={"Accept": "application/json"})
    data = json.loads(raw.decode("utf-8"))
    items = data.get("items") or []
    head = items[0] if items and isinstance(items[0], dict) else {}
    return [r for r in head.get("requisitionList") or [] if isinstance(r, dict)], int(head.get("TotalJobsCount") or 0)


def list_jobs(host: str, site: str, *, search_text: str = "internship", max_pages: int = 4, latest_pages: int = 1,
              timeout: int = 60) -> list[Listing]:
    """The newest postings matching search_text (up to max_pages of 25), plus the newest `latest_pages` of everything
    so an internship whose text never says the word is still seen when it goes up."""
    out: dict[str, Listing] = {}
    passes = [(search_text, max_pages)] if search_text else []
    passes.append((None, latest_pages if search_text else max_pages))
    for keyword, pages in passes:
        for page in range(pages):
            reqs, total = _page(host, site, page * PAGE, keyword, timeout)
            for r in reqs:
                it = _to_listing(host, site, r)
                out.setdefault(it.source_id, it)
            if not reqs or (page + 1) * PAGE >= total:
                break
    return list(out.values())


def job_text(data: dict) -> str:
    items = data.get("items") or [] if isinstance(data, dict) else []
    if not items or not isinstance(items[0], dict):
        return ""
    d = items[0]
    parts = [html_to_text(d.get(k) or "") for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                                     "ExternalQualificationsStr", "OrganizationDescriptionStr",
                                                     "CorporateDescriptionStr")]
    return "\n\n".join(p for p in parts if p).strip()


def get_job_text(host: str, site: str | None, job_id: str, *, timeout: int = 30) -> str | None:
    if not host or not job_id:
        return None
    finder = f'ById;Id="{job_id}"' + (f",siteNumber={site}" if site else "")
    url = (_REST.format(host=host) + "/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder="
           + urllib.parse.quote(finder, safe=";=,"))
    try:
        raw = _http_get(url, timeout=timeout, headers={"Accept": "application/json"})
        return job_text(json.loads(raw.decode("utf-8"))) or None
    except (HttpError, json.JSONDecodeError):
        return None
