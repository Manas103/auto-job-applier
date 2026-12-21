"""Workday candidate experience (cxs) JSON endpoints."""

from __future__ import annotations

import json
import re
import threading
import time

from ..models import Listing
from ..util import HttpError, http_get, http_post_json
from .base import html_to_text, normalize_category

_http_get = http_get
_http_post_json = http_post_json
_sleep = time.sleep
_clock = time.monotonic

# Workday throttles with HTTP 429 (no Retry-After). Until 2026-12-15 one global 5 s lock paced every tenant, so
# 1,000 boards took hours per round. Now each Workday host cluster (wd1, wd3, wd5, ...) is paced on its own: calls
# to one cluster stay `min_gap_s` apart, and a 429 backs off only that cluster (`host_wait` tells the watcher to
# skip its boards until it is free).
HOST_BACKOFF_S = (60.0, 120.0, 300.0, 900.0)


class _HostPace:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last = -1e9
        self.blocked_until = 0.0
        self.strikes = 0


_hosts: dict[str, _HostPace] = {}
_hosts_lock = threading.Lock()


def _pacer(host: str) -> _HostPace:
    with _hosts_lock:
        hp = _hosts.get(host)
        if hp is None:
            hp = _hosts[host] = _HostPace()
        return hp


def host_of(url_or_host: str) -> str:
    """The Workday cluster a call goes to: "acme.wd5.myworkdayjobs.com" and "beta.wd5.myworkdayjobs.com" are both
    "wd5.myworkdayjobs.com" (the throttle is per cluster, not per tenant). Other hosts pass through."""
    import urllib.parse
    s = (url_or_host or "").strip().lower()
    host = urllib.parse.urlsplit(s).netloc if "://" in s else s.split("/")[0]
    m = re.search(r"(?:^|\.)(wd\d+\.myworkdayjobs\.com)$", host)
    return m.group(1) if m else host


def host_wait(url_or_host: str) -> float:
    """Seconds until this host may be called again after a 429 (0 when it is free)."""
    hp = _hosts.get(host_of(url_or_host))
    return max(0.0, hp.blocked_until - _clock()) if hp else 0.0


def _paced_post(url: str, body: dict, *, timeout: int, headers: dict, min_gap_s: float,
                retry_waits: tuple[float, ...]) -> bytes:
    """POST paced per host. On a 429 the host is blocked for the next wait in `retry_waits` and the call is
    retried after it; when those run out the host is blocked for a growing HOST_BACKOFF_S step and the 429 is
    raised, so the caller leaves the board for later (it never counts as a board failure)."""
    hp = _pacer(host_of(url))
    waits = list(retry_waits)
    while True:
        with hp.lock:
            now = _clock()
            gap = max(min_gap_s - (now - hp.last), hp.blocked_until - now)
            if gap > 0:
                _sleep(gap)
            hp.last = _clock()
        try:
            out = _http_post_json(url, body, timeout=timeout, headers=headers)
        except HttpError as e:
            if e.status != 429:
                raise
            hp.strikes += 1
            if waits:
                hp.blocked_until = _clock() + waits.pop(0)
                continue
            step = HOST_BACKOFF_S[min(hp.strikes, len(HOST_BACKOFF_S)) - 1]
            hp.blocked_until = _clock() + step
            raise
        hp.strikes = 0
        return out


def _headers(host: str) -> dict:
    return {"Accept": "application/json", "Origin": f"https://{host}", "Referer": f"https://{host}/",
            "Content-Type": "application/json"}


def _req_id(posting: dict) -> str | None:
    for b in posting.get("bulletFields") or []:
        if isinstance(b, str) and re.fullmatch(r"[A-Za-z]*[-_]?\d[\w-]*", b):
            return b
    ext = posting.get("externalPath") or ""
    m = re.search(r"_([A-Za-z0-9-]+)$", ext)
    return m.group(1) if m else None


def posted_date(text: str | None, today=None) -> str:
    """Workday's postedOn ("Posted Today", "Posted Yesterday", "Posted 3 Days Ago", "Posted 30+ Days Ago") as an ISO
    date; "" when unreadable."""
    from datetime import date, timedelta
    t = (text or "").lower()
    today = today or date.today()
    if "today" in t:
        days = 0
    elif "yesterday" in t:
        days = 1
    else:
        m = re.search(r"(\d+)\+?\s*days?", t)
        if not m:
            return ""
        days = int(m.group(1))
    return (today - timedelta(days=days)).isoformat()


def _to_listing(host: str, tenant: str, site: str, p: dict) -> Listing:
    title = (p.get("title") or "").strip()
    ext = p.get("externalPath") or ""
    req = _req_id(p) or ""
    loc = (p.get("locationsText") or "").strip()
    return Listing(
        source=f"watch:workday:{tenant}",
        source_id=req,
        company=tenant,
        title=title,
        url=f"https://{host}/{site}{ext}",
        locations=[loc] if loc else [],
        category=normalize_category("", title),
        sponsorship="",
        terms=[],
        degrees=[],
        pay="",
        date_posted=posted_date(p.get("postedOn")),
        active=True,
        jd_text=None,
        ats="workday",
        ats_id=f"{tenant}:{req}" if req else None,
    )


MAX_PAGES = 50       # safety cap: 50 pages of 20 = 1,000 results (the old cap of 5 pages missed postings)


def list_jobs(host: str, tenant: str, site: str, *, search_text: str = "intern", limit: int = 20,
              max_pages: int = MAX_PAGES, timeout: int = 60, min_gap_s: float = 0.0,
              retry_waits: tuple[float, ...] = ()) -> list[Listing]:
    """Every page of the board's search results, up to `max_pages`."""
    out: list[Listing] = []
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    for page in range(max(1, int(max_pages))):
        body = {"appliedFacets": {}, "limit": limit, "offset": page * limit, "searchText": search_text}
        raw = _paced_post(url, body, timeout=timeout, headers=_headers(host), min_gap_s=min_gap_s,
                          retry_waits=retry_waits)
        data = json.loads(raw.decode("utf-8"))
        postings = data.get("jobPostings") or []
        for p in postings:
            if isinstance(p, dict):
                out.append(_to_listing(host, tenant, site, p))
        total = int(data.get("total") or 0)
        if not postings or (page + 1) * limit >= total:
            break
    return out


def board_total(host: str, tenant: str, site: str, *, timeout: int = 30, min_gap_s: float = 0.0,
                retry_waits: tuple[float, ...] = ()) -> int:
    """How many postings the board lists (no search text, one small page): the backfill's cheap check."""
    url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
    raw = _paced_post(url, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""}, timeout=timeout,
                      headers=_headers(host), min_gap_s=min_gap_s, retry_waits=retry_waits)
    data = json.loads(raw.decode("utf-8"))
    return int(data.get("total") or len(data.get("jobPostings") or []))


def get_job_text(host: str, tenant: str, site: str, external_path: str, *, timeout: int = 30) -> str | None:
    if not external_path:
        return None
    url = f"https://{host}/wday/cxs/{tenant}/{site}{external_path}"
    try:
        raw = _http_get(url, timeout=timeout, headers=_headers(host))
        data = json.loads(raw.decode("utf-8"))
    except (HttpError, json.JSONDecodeError):
        return None
    info = data.get("jobPostingInfo") or {}
    text = html_to_text(info.get("jobDescription") or "")
    return text or None
