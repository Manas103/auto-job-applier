"""Atlassian careers: www.atlassian.com/endpoint/careers/listings, the public JSON behind atlassian.com/company/careers
(every open job in one call). Applications live on iCIMS portals, whose pages wall automated requests, so this is the
way to watch Atlassian. Only an "updated" date is given, so date_posted stays empty (the first poll seeds quietly and a
later new job is dated by first_seen). Watch row: ats "atlassian" (one row)."""

from __future__ import annotations

import json
import re

from ..models import Listing
from . import pacing
from .base import html_to_text, normalize_category

_http_get = pacing.get  # monkeypatch target

API = "https://www.atlassian.com/endpoint/careers/listings"


def _to_listing(j: dict) -> Listing:
    title = (j.get("title") or "").strip()
    post = j.get("portalJobPost") or {}
    jid = str(j.get("id") or post.get("id") or "")
    url = (post.get("portalUrl") if isinstance(post, dict) else None) or re.sub(r"\?mode=apply$", "", j.get("applyUrl") or "")
    locs = [re.sub(r"\s+", " ", str(x)).strip() for x in j.get("locations") or [] if str(x).strip()]
    jd = "\n\n".join(p for p in (html_to_text(j.get(k) or "") for k in ("overview", "responsibilities", "qualifications")) if p)
    return Listing(
        source="watch:atlassian",
        source_id=jid,
        company="Atlassian",
        title=title,
        url=url,
        locations=locs,
        category=normalize_category("", title),
        date_posted="",
        active=True,
        jd_text=jd or None,
        ats=None,
        ats_id=None,
    )


def list_jobs(*, timeout: int = 60) -> list[Listing]:
    raw = _http_get(API, timeout=timeout, headers={"Accept": "application/json"})
    data = json.loads(raw.decode("utf-8"))
    return [_to_listing(j) for j in (data if isinstance(data, list) else []) if isinstance(j, dict) and j.get("title")]
