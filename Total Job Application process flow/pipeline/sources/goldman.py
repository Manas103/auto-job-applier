"""Goldman Sachs campus roles (higher.gs.com): the public GraphQL gateway behind the site's search page (query
GetCampusRoles, experiences CAMPUS, newest first). No login. Watch row: ats "goldman" (one row).

Goldman names its internship "Summer Analyst" / "Summer Associate" and its job titles read
"2027 | Americas | Bellevue | Engineering | Summer Analyst". The title is rebuilt the way the community lists write it
("Summer Analyst Intern - Engineering") so the watchlist title filter and the term screen see an internship."""

from __future__ import annotations

import json

from ..models import Listing
from . import pacing
from .base import html_to_text, normalize_category

_http_post_json = pacing.post_json  # monkeypatch target

API = "https://api-higher.gs.com/gateway/api/v1/graphql"
PAGE = 20
QUERY = """query GetCampusRoles($searchQueryInput: RoleSearchQueryInput!) {
  roleSearch(searchQueryInput: $searchQueryInput) {
    totalCount
    items { roleId corporateTitle jobTitle locations { primary state country city } division startDate descriptionHtml }
  }
}"""


def title_of(role: dict) -> str:
    raw = (role.get("jobTitle") or "").strip()
    corp = (role.get("corporateTitle") or "").strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3 or not corp:
        return raw
    year, area = parts[0], parts[-2] if len(parts) >= 5 else ""
    if corp.lower().startswith("summer") or "intern" in corp.lower():
        name = corp if "intern" in corp.lower() else f"{corp} Intern"
        when = f"Summer {year}" if corp.lower().startswith("summer") and year.isdigit() else year
        return f"{name} - {area} ({when})" if area else f"{name} ({when})"
    return f"{corp} - {area} ({year})" if area else raw


def _locations(role: dict) -> list[str]:
    out = []
    for loc in role.get("locations") or []:
        if isinstance(loc, dict):
            s = ", ".join(str(x) for x in (loc.get("city"), loc.get("state"), loc.get("country")) if x)
            if s and s not in out:
                out.append(s)
    return out


def _to_listing(role: dict) -> Listing:
    rid = str(role.get("roleId") or "")
    num = rid.split("_")[0]
    title = title_of(role)
    return Listing(
        source="watch:goldman",
        source_id=rid,
        company="Goldman Sachs",
        title=title,
        url=f"https://higher.gs.com/roles/{num}?type=students",  # the form the community lists use
        locations=_locations(role),
        category=normalize_category("", title),
        date_posted=str(role.get("startDate") or "")[:10],
        active=True,
        jd_text=html_to_text(role.get("descriptionHtml") or "") or None,
        ats=None,
        ats_id=None,
    )


def list_jobs(*, search_text: str = "", max_pages: int = 3, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    headers = {"Origin": "https://higher.gs.com", "Referer": "https://higher.gs.com/"}
    for page in range(max_pages):
        variables = {"searchQueryInput": {
            "page": {"pageSize": PAGE, "pageNumber": page},
            "sort": {"sortStrategy": "POSTED_DATE", "sortOrder": "DESC"},
            "filters": [], "experiences": ["CAMPUS"],
            "searchTerm": "" if search_text.lower() == "intern" else search_text}}
        raw = _http_post_json(API, {"operationName": "GetCampusRoles", "query": QUERY, "variables": variables},
                              timeout=timeout, headers=headers)
        data = ((json.loads(raw.decode("utf-8")) or {}).get("data") or {}).get("roleSearch") or {}
        items = [r for r in data.get("items") or [] if isinstance(r, dict)]
        out.extend(_to_listing(r) for r in items)
        if not items or (page + 1) * PAGE >= int(data.get("totalCount") or 0):
            break
    return out
