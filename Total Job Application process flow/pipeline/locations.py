"""Postings whose location reads "3 Locations" (Alex, 2026-12-15).

Workday lists a multi-site posting as "N Locations", which `screen.classify_location` cannot place, so the job was
flagged `location_unknown` and waited for Alex (never auto-approved). The posting's own detail has the list: the
Workday job API returns `jobPostingInfo.location`, `additionalLocations` and the primary `country`; other postings
fall back to a "Location(s):" block in the job description. Any U.S. location in the list makes the job U.S.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any, Callable

from . import db
from .urlnorm import detect_ats
from .util import HttpError, http_get

log = logging.getLogger("pipeline.locations")

MULTI = re.compile(r"^\s*\d+\s+locations?\s*$", re.I)
LOCATION_FLAGS = ("location_unknown", "non_us_location")

_pace = threading.Lock()
_last = 0.0
MIN_GAP_S = 2.0          # Workday rate-limits per client IP; detail calls are spaced like the list calls
RETRY_429_S = (20.0,)    # one more try after a 429


def needs_resolution(locations) -> bool:
    return any(MULTI.match(str(l or "")) for l in (locations or []))


def _paced_get(url: str, *, timeout: int, headers: dict, get: Callable = http_get) -> bytes:
    global _last
    with _pace:
        gap = MIN_GAP_S - (time.monotonic() - _last)
        if gap > 0:
            time.sleep(gap)
        _last = time.monotonic()
    return get(url, timeout=timeout, headers=headers)


def workday_detail(url: str, *, timeout: int = 20, get: Callable = http_get) -> dict | None:
    """The Workday job API's jobPostingInfo for a posting URL; None when it is not a Workday posting URL.
    Raises HttpError (404/403/410 = the posting is gone)."""
    kind, p = detect_ats(url)
    if kind != "workday" or not p.get("external_path"):
        return None
    host = p["host"]
    api = f"https://{host}/wday/cxs/{p['tenant']}/{p['site']}{p['external_path']}"
    raw = _paced_get(api, timeout=timeout, get=get,
                     headers={"Accept": "application/json", "Origin": f"https://{host}", "Referer": f"https://{host}/"})
    return (json.loads(raw.decode("utf-8", errors="replace")) or {}).get("jobPostingInfo") or {}


def workday_locations(info: dict) -> list[str]:
    """Every location of a Workday posting. A primary site the screen cannot place gets the country the API names
    ("Terneuzen-NLD, Netherlands")."""
    from .screen import classify_location
    out: list[str] = []
    primary = str(info.get("location") or "").strip()
    country = info.get("country")
    cname = str(country.get("descriptor") or "").strip() if isinstance(country, dict) else ""
    if primary:
        out.append(f"{primary}, {cname}" if cname and classify_location(primary) == "unknown" else primary)
    elif cname:
        out.append(cname)
    for l in info.get("additionalLocations") or []:
        l = str(l or "").strip()
        if l and l not in out:
            out.append(l)
    return [l for l in out if not MULTI.match(l)]


_LOC_HEADER = re.compile(r"^\s*(?:job\s+|work\s+|primary\s+|additional\s+|other\s+)?locations?\s*(?:\(s\))?\s*[:\-]\s*(.*)$",
                         re.I)


def jd_locations(text: str | None) -> list[str]:
    """Locations named under a "Location(s):" line of a job description (on that line, or the short lines that
    follow it). Nothing else in the text counts: a JD names offices it is not hiring for."""
    lines = (text or "").splitlines()
    out: list[str] = []
    for i, line in enumerate(lines):
        m = _LOC_HEADER.match(line)
        if not m:
            continue
        rest = m.group(1).strip()
        found = [rest] if rest else []
        if not rest:
            for nxt in lines[i + 1:i + 16]:
                nxt = nxt.strip(" \t-*•")
                if not nxt:
                    if found:
                        break
                    continue
                if len(nxt) > 80 or nxt.endswith(".") or _LOC_HEADER.match(nxt):
                    break
                found.append(nxt)
        for f in found:
            for part in re.split(r"\s*[;|]\s*|\s+/\s+", f):
                part = part.strip()
                if part and len(part) <= 80 and part not in out and not MULTI.match(part):
                    out.append(part)
    return out


def resolve(job: Any, *, fetch: bool = True, timeout: int = 20, get: Callable = http_get,
            workday_busy: Callable[[], bool] | None = None) -> list[str] | None:
    """The job's real location list when its locations include "N Locations", else None. Other listed locations are
    kept. Workday detail first (unless `fetch` is off or Smart Apply is using Workday), then the JD text."""
    locs = list(getattr(job, "locations", None) or [])
    if not needs_resolution(locs):
        return None
    kept = [l for l in locs if not MULTI.match(str(l or ""))]
    found: list[str] = []
    if fetch and not (workday_busy and workday_busy()):
        for wait in (0.0, *RETRY_429_S):
            if wait:
                time.sleep(wait)
            try:
                info = workday_detail(getattr(job, "url", "") or "", timeout=timeout, get=get)
                if info:
                    found = workday_locations(info)
                break
            except HttpError as e:
                log.info("locations: workday detail for job %s failed: %s", getattr(job, "id", "?"), e)
                if e.status != 429:
                    break
            except (ValueError, OSError) as e:
                log.info("locations: workday detail for job %s failed: %s", getattr(job, "id", "?"), e)
                break
    if not found:
        found = jd_locations(getattr(job, "jd_text", None))
    if not found:
        return None
    return kept + [l for l in found if l not in kept]


def _workday_busy() -> bool:
    try:
        from .watchlist import smartapply_workday_busy
        return bool(smartapply_workday_busy())
    except Exception:  # noqa: BLE001
        return False


def resolve_into(conn: sqlite3.Connection, cfg, job: Any, **kw) -> Any:
    """Collector hook: before a new job is screened, replace "N Locations" with the posting's own list (event
    `locations_resolved`). Returns the (re-read) job; unchanged when nothing was found. Never raises."""
    try:
        if job is None or not needs_resolution(job.locations):
            return job
        timeout = int(cfg.jd.http_timeout_s) if hasattr(cfg, "jd") else 20
        locs = resolve(job, timeout=timeout, workday_busy=kw.pop("workday_busy", _workday_busy), **kw)
        if not locs:
            return job
        db.update_job(conn, job.id, locations=locs)
        db.add_event(conn, job.id, "locations_resolved", detail={"from": list(job.locations), "to": locs})
        return db.job_by_id(conn, job.id)
    except Exception as e:  # noqa: BLE001
        log.warning("locations: job %s not resolved: %s", getattr(job, "id", "?"), e)
        return job


def location_flags(locations) -> list[str]:
    """The screen's location verdict for a list, as flags: [] (U.S.), ["location_unknown"], ["non_us_location"]
    (mixed or certain). Same rules as screen.screen_metadata."""
    from .screen import BARE_REMOTE, classify_location
    locs = [l for l in (locations or []) if l]
    if not locs:
        return []
    kinds = {"remote" if BARE_REMOTE.match(l) else classify_location(l) for l in locs}
    if "remote" in kinds:
        kinds.discard("remote")
        if not kinds:
            kinds = {"us"}
    if "us" in kinds:
        return []
    return ["non_us_location"] if "non_us" in kinds else ["location_unknown"]
