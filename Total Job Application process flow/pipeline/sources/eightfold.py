"""Eightfold career sites (Qualcomm, Microsoft, John Deere, Eaton, Boston Scientific, Lockheed Martin, ...): the
PCSX search API behind <host>/careers. Watch row: ats "eightfold", host = the career site host
(qualcomm.eightfold.ai, apply.careers.microsoft.com), board = the Eightfold domain parameter (qualcomm.com); with no
board the domain is read from the careers page.

The careers page is loaded first in the same cookie session: Microsoft's search answers 429 without the session
cookies it sets (2026-12-15), and the old /api/apply/v2/jobs list is closed ("Not authorized for PCSX")."""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone

from ..models import Listing
from . import pacing
from .base import normalize_category

_new_session = pacing.Session  # monkeypatch target

PAGE = 10  # PCSX returns 10 positions per call
_DOMAIN_RX = re.compile(r"domain=([a-z0-9.-]+\.[a-z]{2,})", re.I)


def domain_from_html(html: str) -> str | None:
    m = _DOMAIN_RX.search(html or "")
    return m.group(1).lower() if m else None


def _date(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def _to_listing(host: str, domain: str, p: dict) -> Listing:
    title = (p.get("name") or "").strip()
    pid = str(p.get("id") or "")
    locs = [str(x).strip() for x in (p.get("locations") or []) if str(x).strip()]
    path = p.get("positionUrl") or f"/careers/job/{pid}"
    return Listing(
        source=f"watch:eightfold:{domain}",
        source_id=pid,
        company=domain,
        title=title,
        url=f"https://{host}{path}",
        locations=locs,
        category=normalize_category("", title),
        date_posted=_date(p.get("postedTs") or p.get("creationTs")),
        active=True,
        jd_text=None,  # jd.py reads it from /api/apply/v2/jobs/<id> (the "eightfold_api" strategy)
        # Smart Apply calls only *.eightfold.ai hosts "eightfold"; a custom host (Microsoft) stays unnamed there too.
        ats="eightfold" if host.endswith(".eightfold.ai") else None,
        ats_id=f"{domain}:{pid}" if pid and host.endswith(".eightfold.ai") else None,
    )


def list_jobs(host: str, domain: str | None = None, *, search_text: str = "intern", max_pages: int = 5,
              timeout: int = 60) -> list[Listing]:
    s = _new_session()
    page_html = s.get(f"https://{host}/careers?" + urllib.parse.urlencode({"query": search_text}), timeout=timeout,
                      headers={"Accept": "text/html"}).decode("utf-8", errors="replace")
    domain = domain or domain_from_html(page_html)
    if not domain:
        raise ValueError(f"eightfold: no domain for {host}")
    out: list[Listing] = []
    for page in range(max_pages):
        q = urllib.parse.urlencode({"domain": domain, "query": search_text, "location": "", "start": page * PAGE,
                                    "sort_by": "timestamp"})
        raw = s.get(f"https://{host}/api/pcsx/search?{q}", timeout=timeout,
                    headers={"Accept": "application/json", "Referer": f"https://{host}/careers"})
        data = (json.loads(raw.decode("utf-8")) or {}).get("data") or {}
        positions = [p for p in data.get("positions") or [] if isinstance(p, dict)]
        out.extend(_to_listing(host, domain, p) for p in positions)
        if not positions or (page + 1) * PAGE >= int(data.get("count") or 0):
            break
    return out
