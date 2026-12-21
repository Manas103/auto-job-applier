"""Is an older posting still open? (Alex, 2026-12-15: older postings are applied at low priority, but only once
they are confirmed still open.)

The ATS APIs answer directly: Greenhouse, Lever and Workday have a per-posting endpoint (404 = gone; Workday also
answers 403 "S22 permission denied" or `canApply: false` for a closed posting, as Smart Apply's prefetch found),
Ashby lists the board's open postings. Any other site falls back to the collector's own evidence: the job is still
active and a source listed it within the last few days (jobs that vanish from every source are deactivated).
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from .locations import workday_detail
from .urlnorm import detect_ats
from .util import HttpError, http_get

log = logging.getLogger("pipeline.postings")

_GONE = (404, 410)


def still_open(job: Any, *, timeout: int = 20, get: Callable = http_get,
               workday_busy: Callable[[], bool] | None = None) -> bool | None:
    """True (open), False (closed or removed), None (no API answer: not an API site, network trouble, rate limit)."""
    url = getattr(job, "url", "") or ""
    kind, p = detect_ats(url)
    hdr = {"Accept": "application/json"}
    try:
        if kind == "greenhouse" and p.get("board") and p.get("job_id"):
            get(f"https://boards-api.greenhouse.io/v1/boards/{p['board']}/jobs/{p['job_id']}", timeout=timeout,
                headers=hdr)
            return True
        if kind == "lever" and p.get("posting_id"):
            get(f"https://api.lever.co/v0/postings/{p['company']}/{p['posting_id']}", timeout=timeout, headers=hdr)
            return True
        if kind == "ashby" and p.get("posting_id"):
            raw = get(f"https://api.ashbyhq.com/posting-api/job-board/{p['org']}", timeout=timeout, headers=hdr)
            jobs = (json.loads(raw.decode("utf-8", errors="replace")) or {}).get("jobs") or []
            ids = {str(j.get("id") or "").lower() for j in jobs if isinstance(j, dict) and j.get("isListed", True)}
            return p["posting_id"].lower() in ids
        if kind == "workday" and p.get("external_path"):
            if workday_busy and workday_busy():
                return None
            info = workday_detail(url, timeout=timeout, get=get)
            if not info:
                return False
            return info.get("canApply") is not False
    except HttpError as e:
        if e.status in _GONE or (kind == "workday" and e.status == 403):
            return False
        log.info("still_open: %s answered %s for %s", kind, e.status, url)
        return None
    except (ValueError, OSError) as e:
        log.info("still_open: %s for %s", e, url)
        return None
    return None


def _when(s: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def confirm_open(job: Any, *, last_seen_days: float = 3, now: datetime | None = None,
                 check: Callable[[Any], bool | None] | None = None) -> tuple[bool, str]:
    """(open?, how). The API's answer when there is one; otherwise open only when the job is still active and was
    listed by a source within `last_seen_days`."""
    try:
        api = (check or still_open)(job)
    except Exception as e:  # noqa: BLE001
        log.info("still_open check failed for job %s: %s", getattr(job, "id", "?"), e)
        api = None
    if api is not None:
        return bool(api), "api"
    if not bool(getattr(job, "active", True)):
        return False, "inactive"
    seen = _when(getattr(job, "last_seen", None))
    now = now or datetime.now(timezone.utc)
    if seen is not None and (now - seen).total_seconds() <= float(last_seen_days) * 86400:
        return True, "listed"
    return False, "not listed recently"
