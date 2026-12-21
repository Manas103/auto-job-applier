"""Rippling ATS public job board API (ats.rippling.com/<board>/jobs). Watch row: ats "rippling", board = the slug.
The list has no dates or descriptions; the first poll seeds quietly and the JD stage reads the job page."""

from __future__ import annotations

import json
import urllib.parse

from ..models import Listing
from . import pacing
from .base import normalize_category

_http_get = pacing.get  # monkeypatch target

API = "https://api.rippling.com/platform/api/ats/v1/board/{board}/jobs"


def _to_listing(board: str, j: dict) -> Listing:
    title = (j.get("name") or "").strip()
    jid = str(j.get("uuid") or "").lower()
    wl = j.get("workLocation") or {}
    loc = (wl.get("label") if isinstance(wl, dict) else str(wl or "")) or ""
    return Listing(
        source=f"watch:rippling:{board}",
        source_id=jid,
        company=board,
        title=title,
        url=j.get("url") or f"https://ats.rippling.com/{board}/jobs/{jid}",
        locations=[loc.strip()] if loc.strip() else [],
        category=normalize_category("", title),
        date_posted="",
        active=True,
        jd_text=None,
        ats="rippling",  # the name Smart Apply's intake.detect_ats gives this host
        ats_id=jid or None,
    )


def list_jobs(board: str, *, timeout: int = 60) -> list[Listing]:
    raw = _http_get(API.format(board=urllib.parse.quote(board)), timeout=timeout, headers={"Accept": "application/json"})
    data = json.loads(raw.decode("utf-8"))
    rows = data if isinstance(data, list) else (data.get("items") or data.get("jobs") or [])
    return [_to_listing(board, j) for j in rows if isinstance(j, dict)]
