"""Daily review sample (Alex, 2026-12-16: "are jobs chosen at random throughout the day to be in the review pdf, so at
the end of the day, I can read the pdf and make sure that you are applying properly? If not, then do so").

Each evening after `daily_review.hour` (21 local), `n` applications Smart Apply sent that day are picked at random:
the day's sent applications in the order they were sent are cut into `n` equal slices and one is drawn from each, so
morning, midday and evening are all in it, whichever lane or site sent them. The pick is saved (setting
`daily_review:<day>`), so the PDF never changes under him, and written as one PDF of every question and the answer put
down (`trial_review.document_html`: the form as it stood at the end of the fill, where each answer came from, what a
check flagged) to `data/reports/daily_review_<day>.pdf`. A toast opens it; the home page lists it under To do until
it is marked read; `/daily-review` lists every day and can make today's so far.
"""

from __future__ import annotations

import logging
import random
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from . import db
from .config import Config

log = logging.getLogger(__name__)

DEFAULTS = {"enabled": True, "n": 5, "hour": 21}
REPORTS = Path(__file__).resolve().parent.parent / "data" / "reports"
KEY = "daily_review:"            # + day: {"ids": [...], "made": iso, "read": bool}


def settings(cfg: Config) -> dict:
    d = dict(DEFAULTS)
    sec = cfg.get("daily_review")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def sent_on(conn: sqlite3.Connection, day: str) -> list[int]:
    """Applications Smart Apply clicked Submit on that local day and that ended applied, in click order."""
    rows = conn.execute(
        "SELECT e.app_id, MIN(e.ts_local) t FROM app_events e JOIN applications a ON a.id = e.app_id "
        "WHERE e.event = 'auto_submit_click' AND substr(e.ts_local, 1, 10) = ? AND a.state = 'applied' "
        "GROUP BY e.app_id ORDER BY t", (day,)).fetchall()
    return [int(r[0]) for r in rows]


def pick(ids: list[int], n: int, seed: str) -> list[int]:
    """One at random from each of `n` equal slices of `ids` (kept in order). Fewer than `n`: all of them."""
    if len(ids) <= n:
        return list(ids)
    rng = random.Random(seed)
    out = []
    for k in range(n):
        lo, hi = k * len(ids) // n, (k + 1) * len(ids) // n
        out.append(ids[rng.randrange(lo, hi)])
    return out


def pdf_path(day: str) -> Path:
    return REPORTS / f"daily_review_{day}.pdf"


def saved(conn: sqlite3.Connection, day: str) -> dict | None:
    import json
    raw = db.get_setting(conn, KEY + day)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _save(conn: sqlite3.Connection, day: str, value: dict) -> None:
    import json
    db.set_setting(conn, KEY + day, json.dumps(value))


def days(conn: sqlite3.Connection) -> list[dict]:
    """Every saved day, newest first."""
    import json
    out = []
    for k, v in conn.execute("SELECT key, value FROM settings WHERE key LIKE ? ORDER BY key DESC", (KEY + "%",)):
        try:
            out.append({"day": k[len(KEY):], **json.loads(v)})
        except ValueError:
            continue
    return out


def title_for(day: str, n_picked: int, n_sent: int, *, so_far: bool = False) -> str:
    d = datetime.strptime(day, "%Y-%m-%d")
    return (f"Daily review, {d:%a %b} {d.day}: {n_picked} of {n_sent} sent applications"
            f"{' so far' if so_far else ''}, picked at random across the day")


def build(cfg: Config, conn: sqlite3.Connection, day: str, *, so_far: bool = False, to_pdf=None) -> tuple[Path, list[int]]:
    """Make the day's PDF. A saved pick is reused; `so_far` picks from what was sent until now without saving it."""
    from . import trial_review
    sent = sent_on(conn, day)
    have = None if so_far else saved(conn, day)
    ids = have["ids"] if have else pick(sent, int(settings(cfg)["n"]), seed=day)
    out = REPORTS / f"daily_review_{day}{'_so_far' if so_far else ''}.pdf"
    html = trial_review.document_html(conn, ids, title=title_for(day, len(ids), len(sent), so_far=so_far))
    (to_pdf or trial_review._html_to_pdf)(html, out)
    if not so_far and not have:
        _save(conn, day, {"ids": ids, "sent": len(sent), "made": datetime.now().isoformat(timespec="seconds"),
                          "read": False})
    return out, ids


def mark_read(conn: sqlite3.Connection, day: str) -> None:
    v = saved(conn, day)
    if v is not None:
        _save(conn, day, {**v, "read": True})


def tick(cfg: Config, conn: sqlite3.Connection, *, now: datetime | None = None, to_pdf=None, toast=None) -> bool:
    """Once a day after `hour`: pick, write the PDF, toast. Nothing sent that day: nothing made."""
    s = settings(cfg)
    if not bool(s["enabled"]):
        return False
    now = now or datetime.now()
    day = now.strftime("%Y-%m-%d")
    if now.hour < int(s["hour"]) or saved(conn, day) is not None:
        return False
    if not sent_on(conn, day):
        _save(conn, day, {"ids": [], "sent": 0, "made": now.isoformat(timespec="seconds"), "read": True})
        return False
    try:
        out, ids = build(cfg, conn, day, to_pdf=to_pdf)
    except Exception as e:  # noqa: BLE001
        log.warning("daily review not made: %s", e)
        return False
    log.info("daily review %s: %s (%s)", day, ids, out)
    from . import notify
    (toast or notify.toast)(cfg, "Today's review is ready",
                            f"{len(ids)} applications picked at random from today's. Every question and answer, "
                            f"about {max(5, 3 * len(ids))} min to read.",
                            tag="daily_review", actions=[("Open", notify.dashboard_url(cfg, f"/daily-review/{day}.pdf"))],
                            launch=notify.dashboard_url(cfg, f"/daily-review/{day}.pdf"))
    return True


def todo(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Unread saved reviews of the last 7 days, for the home page's To do."""
    out = []
    for d in days(conn)[:7]:
        if d.get("ids") and not d.get("read"):
            out.append(d)
    return out
