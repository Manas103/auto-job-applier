"""TikTok careers (lifeattiktok.com): the public supplier search API, internships only (recruit type 202). The list is
not in date order, so every page is read (about 7 calls of 100). Posting ids are ByteDance snowflake ids whose high 32
bits are the creation time in Unix seconds, which gives date_posted. Watch row: ats "tiktok" (one row).

ByteDance's own sites (jobs.bytedance.com, joinbytedance.com) refuse automated calls (Akamai "Access Denied")."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from ..models import Listing
from . import pacing
from .base import normalize_category

_http_post_json = pacing.post_json  # monkeypatch target

API = "https://api.lifeattiktok.com/api/v1/public/supplier/search/job/posts"
INTERN_RECRUIT_TYPE = "202"
PAGE = 100


def id_date(job_id: str) -> str:
    try:
        return datetime.fromtimestamp(int(job_id) >> 32, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def _location(city: dict | None) -> str:
    names = []
    node = city
    while isinstance(node, dict) and len(names) < 4:
        n = node.get("en_name") or node.get("i18n_name") or node.get("name")
        if n and n not in names:
            names.append(str(n))
        node = node.get("parent")
    return ", ".join(names)


def _to_listing(p: dict) -> Listing:
    title = (p.get("title") or "").strip()
    jid = str(p.get("id") or "")
    loc = _location(p.get("city_info"))
    jd = "\n\n".join(x.strip() for x in (p.get("description") or "", p.get("requirement") or "") if x.strip())
    return Listing(
        source="watch:tiktok",
        source_id=jid,
        company="TikTok",
        title=title,
        url=f"https://lifeattiktok.com/search/{jid}",  # the form the community lists use
        locations=[loc] if loc else [],
        category=normalize_category("", title),
        date_posted=id_date(jid),
        active=True,
        jd_text=jd or None,
        ats=None,
        ats_id=None,
    )


def list_jobs(*, search_text: str = "", max_pages: int = 10, timeout: int = 60) -> list[Listing]:
    out: list[Listing] = []
    headers = {"Origin": "https://lifeattiktok.com", "Referer": "https://lifeattiktok.com/", "website-path": "tiktok"}
    for page in range(max_pages):
        body = {"recruitment_id_list": [INTERN_RECRUIT_TYPE], "job_category_id_list": [], "subject_id_list": [],
                "location_code_list": [], "keyword": "" if search_text.lower() == "intern" else search_text,
                "limit": PAGE, "offset": page * PAGE}
        raw = _http_post_json(API, body, timeout=timeout, headers=headers)
        data = (json.loads(raw.decode("utf-8")) or {}).get("data") or {}
        posts = [p for p in data.get("job_post_list") or [] if isinstance(p, dict)]
        out.extend(_to_listing(p) for p in posts)
        if not posts or (page + 1) * PAGE >= int(data.get("count") or 0):
            break
    return out
