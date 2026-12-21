"""Claude login health and infrastructure retries (2026-12-15).

On 2026-12-11 16:26 the Claude login expired. Every model call after that failed ("Failed to authenticate: this
login reached its time limit"), nobody was told, and the applications it touched were left behind: answer-writer
failures went to his questions inbox, checks that did not run held filled forms, and nothing retried them.

Now:
- every `claude -p` result is classified here (`note_result`); an authentication failure marks the login down,
  any success marks it up again;
- while it is down, model runs are skipped without starting a process (`run_claude` returns "auth_down"), releases
  wait, and one toast tells him to log in again;
- a tiny probe (`probe`) checks the login every 30 minutes, every 5 while it is down;
- applications stranded by infrastructure (login, Workday 429, a dropped Chrome or network connection, a locked
  database, a check that did not run) are put back in the queue: at once when the login comes back, otherwise on a
  growing retry ladder (`requeue_stranded`), never left for Alex.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .log import get_logger

log = get_logger("health")

AUTH_RX = re.compile(r"failed to authenticate|reached its time limit|cannot be renewed|please run /login|"
                     r"invalid api key|not logged in|authentication[_ ]error|oauth token (has )?expired|"
                     r"credit balance is too low|401 unauthorized", re.I)

# failure reasons that say nothing about the application itself
INFRA_RX = re.compile(r"HTTP 429|HTTP 5\d\d|connect_over_cdp|ChromeNotRunning|RemoteDisconnected|WinError 10054|"
                      r"WinError 10060|timed out|Timeout \d+ms exceeded|database is locked|ConnectionResetError|"
                      r"answer writer failed|auth_down|usage_brake|Failed to authenticate|URLError|Connection aborted", re.I)

# minutes before each automatic retry of an application failed by infrastructure (then it stays failed)
RETRY_LADDER_MIN = (10, 30, 90, 240, 720, 1440)
PROBE_EVERY_S = 30 * 60
PROBE_EVERY_DOWN_S = 5 * 60


def _path(cfg: Any) -> Path:
    return Path(cfg.data_dir) / "health.json"


def state(cfg: Any) -> dict:
    try:
        return json.loads(_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(cfg: Any, d: dict) -> None:
    p = _path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(d, indent=2), encoding="utf-8")
    tmp.replace(p)


def auth_down(cfg: Any) -> bool:
    return state(cfg).get("auth") == "down"


def is_auth_failure(text: str) -> bool:
    return bool(AUTH_RX.search(text or ""))


def is_infra(reason: str | None) -> bool:
    return bool(reason) and bool(INFRA_RX.search(reason or ""))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def mark(cfg: Any, auth: str, detail: str = "") -> bool:
    """Record the login state. True when it changed."""
    d = state(cfg)
    changed = d.get("auth") != auth
    d["auth"] = auth
    d["checked_at"] = _now()
    if auth == "ok":
        d["last_ok"] = d["checked_at"]
    if changed:
        d["since"] = d["checked_at"]
        d["detail"] = (detail or "")[:300]
        log.warning("Claude login is now %s%s", auth, f": {detail[:200]}" if detail else "")
    try:
        _save(cfg, d)
    except OSError as e:
        log.warning("health state not saved: %s", e)
    if changed and auth == "down":
        try:
            from . import notify
            notify.toast(cfg, "Claude login expired",
                         "Applications are waiting. Open a terminal and run: claude, then /login. "
                         "Everything stuck is retried by itself once it works.", tag="health")
        except Exception as e:  # noqa: BLE001
            log.warning("login toast failed: %s", e)
    return changed


def note_result(cfg: Any, res: Any) -> None:
    """Called with every finished `claude -p` run: an authentication failure marks the login down, a success up."""
    if getattr(res, "subtype", "") in ("usage_brake", "auth_down", "spawn_error"):
        return
    text = " ".join(str(x or "") for x in (getattr(res, "result_text", ""), getattr(res, "stderr_tail", "")))
    if not getattr(res, "ok", False) and is_auth_failure(text):
        mark(cfg, "down", text.strip())
    elif getattr(res, "ok", False) and auth_down(cfg):
        mark(cfg, "ok")


def probe(cfg: Any) -> bool:
    """One tiny model call: is the login good? Updates the state either way."""
    from .claude_runner import run_claude
    res = run_claude(cfg, prompt="Reply with the single word OK.", cwd=Path(cfg.data_dir),
                     log_path=Path(cfg.logs_dir) / "health_probe.log",
                     model=str(cfg.claude.get("health_model") or "claude-haiku-5-5"), timeout_s=120,
                     max_turns=1, tools=[], permission_mode="dontAsk", setting_sources="", probe=True)
    if res.subtype == "usage_brake":
        return not auth_down(cfg)       # not a login question
    text = f"{res.result_text} {res.stderr_tail}"
    if res.ok:
        mark(cfg, "ok")
        return True
    if is_auth_failure(text):
        mark(cfg, "down", text.strip())
        return False
    log.info("health probe failed without a login error: %s %s", res.subtype, text[-200:])
    return not auth_down(cfg)


# ---------------------------------------------------------------- stranded applications

def _infra_tries(conn: sqlite3.Connection, app_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM app_events WHERE app_id=? AND event='infra_retry'", (app_id,)).fetchone()[0]


def _local(d: datetime) -> datetime:
    """A naive local time (stamps are UTC or local with an offset; naive ones are taken as local)."""
    return d.astimezone().replace(tzinfo=None) if d.tzinfo else d


def _last_event_ts(conn: sqlite3.Connection, app_id: int, event: str) -> datetime | None:
    r = conn.execute("SELECT ts_local FROM app_events WHERE app_id=? AND event=? ORDER BY id DESC LIMIT 1",
                     (app_id, event)).fetchone()
    if not r or not r[0]:
        return None
    try:
        return _local(datetime.fromisoformat(str(r[0])))
    except ValueError:
        return None


def _inbox_only_system(conn: sqlite3.Connection, app_id: int) -> bool:
    """needs_human/unanswered_required where every open inbox row for the app is an answer-writer failure."""
    try:
        rows = conn.execute("SELECT q.why FROM inbox_waiting w JOIN inbox_questions q ON q.key=w.key "
                            "WHERE w.app_id=? AND w.status='open'", (app_id,)).fetchall()
    except sqlite3.Error:
        return False
    return bool(rows) and all(is_infra(r[0]) for r in rows)


def _answered_since(conn: sqlite3.Connection, app: Any) -> bool:
    """Every question this application waited on is answered now, but nothing refilled it (the daemon was down,
    applying was paused, or the answers were saved outside the dashboard)."""
    try:
        rows = conn.execute("SELECT status FROM inbox_waiting WHERE app_id=?", (app.id,)).fetchall()
    except sqlite3.Error:
        return False
    st = [r[0] for r in rows]
    return bool(st) and "answered" in st and "open" not in st and not conn.execute(
        "SELECT 1 FROM app_events WHERE app_id=? AND event IN ('infra_retry','filling','fill_started') AND id > "
        "(SELECT COALESCE(MAX(id),0) FROM app_events WHERE app_id=? AND event='needs_human') LIMIT 1",
        (app.id, app.id)).fetchone()


def _one_page_misread(app: Any) -> bool:
    """An Oracle HCM / Eightfold run that filled the whole one-page form and stopped only at Submit, filed as
    unanswered_required before 2026-12-16 (`agent.one_page_form_done`): read from its last agent report."""
    from .adapters.agent import drop_submit_items, one_page_form_done, ONE_PAGE_SUBMIT_ATS
    if (app.ats or "") not in ONE_PAGE_SUBMIT_ATS or not app.workdir:
        return False
    try:
        rep = json.loads((Path(app.workdir) / "agent_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    last = (rep.get("reports") or [{}])[-1] or {}
    return one_page_form_done(app.ats, str(last.get("status") or ""), str(last.get("reason") or ""),
                              drop_submit_items(list(last.get("left_for_human") or [])))


def _gate_stranded(conn: sqlite3.Connection, app_id: int) -> str | None:
    """A filled form the gate set aside for a reason that is not the form's: its tab was gone (a Chrome restart) or a
    double check could not run (login outage, timeout). Read from the last gate event."""
    r = conn.execute("SELECT event, detail FROM app_events WHERE app_id=? AND event LIKE 'auto_submit%' "
                     "ORDER BY id DESC LIMIT 1", (app_id,)).fetchone()
    if not r or r[0] not in ("auto_submit_held", "auto_submit_skipped"):
        return None
    detail = str(r[1] or "")
    if "tab gone" in detail:
        return "tab gone"
    if "not_run" in detail:
        return "check did not run"
    return None


def stranded(conn: sqlite3.Connection) -> list[tuple[Any, str]]:
    """(application, why) for every open application stopped by infrastructure, not by its own content."""
    from .models import Application
    out = []
    for row in conn.execute("SELECT * FROM applications WHERE state IN ('failed','needs_human','ready_for_review')").fetchall():
        app = Application.from_row(row)
        st = app.state.value if hasattr(app.state, "value") else str(app.state)
        reason = app.reason or ""
        if st == "failed" and is_infra(reason) and "PostingGone" not in reason:
            out.append((app, "failed: " + reason[:80]))
        elif st == "needs_human" and reason == "unanswered_required" and _inbox_only_system(conn, app.id):
            out.append((app, "answer writer failed"))
        elif st == "needs_human" and reason == "unanswered_required" and _answered_since(conn, app):
            out.append((app, "answered on the Questions page"))
        elif st == "needs_human" and reason == "unanswered_required" and _one_page_misread(app):
            out.append((app, "one-page form filled, only Submit left"))
        elif st in ("needs_human", "ready_for_review") and reason in ("", "precheck"):
            why = _gate_stranded(conn, app.id)
            if why:
                out.append((app, why))
    return out


def requeue_stranded(cfg: Any, conn: sqlite3.Connection, enqueue: Callable[[int], None], *,
                     enqueue_chrome: Callable[[int], None] | None = None, now: datetime | None = None,
                     ignore_ladder: bool = False) -> list[int]:
    """Put stranded applications back in the queue, each on its own retry ladder (`ignore_ladder` right after the
    login came back: the outage, not the application, was the problem)."""
    from . import db, tracker
    from .models import AppState
    from .submit import paused
    if paused() or auth_down(cfg):
        return []
    now = now or datetime.now()
    out = []
    from . import questions_inbox
    for app, why in stranded(conn):
        if why == "answered on the Questions page":
            retry, tier = questions_inbox.worth_retrying(cfg, conn, app.id)
            if not retry:       # Alex 2026-12-16: only S/A/B jobs are retried after his answer
                questions_inbox.close_unretried(conn, app.id, tier)
                continue
        tries = _infra_tries(conn, app.id)
        if tries >= len(RETRY_LADDER_MIN):
            continue
        last = _last_event_ts(conn, app.id, "infra_retry")
        if last is None and app.updated_at:
            try:
                last = _local(datetime.fromisoformat(str(app.updated_at)))
            except ValueError:
                last = None
        wait = timedelta(minutes=RETRY_LADDER_MIN[tries])
        if not ignore_ladder and last is not None and now - last < wait:
            continue
        lane = lane_of(conn, app.id)
        try:
            # a held Review tab (tab gone, a check that did not run) is refilled like the Refill button does
            # (ready_for_review -> drafted); everything else goes back to the queue
            to = AppState.DRAFTED if app.state == AppState.READY_FOR_REVIEW else AppState.QUEUED
            tracker.transition(conn, app.id, to, "infra_retry", detail={"why": why, "try": tries + 1})
        except Exception as e:  # noqa: BLE001
            log.info("infra retry of app %s refused: %s", app.id, e)
            continue
        db.add_event(conn, app.id, "release_queued", detail={"lane": lane, "after": "infra_retry"})
        (enqueue_chrome if lane == "chrome" and enqueue_chrome is not None else enqueue)(app.id)
        out.append(app.id)
        log.info("infra retry: app %s (%s) back in the queue (%s, try %s)", app.id, app.company, why, tries + 1)
    return out


def lane_of(conn: sqlite3.Connection, app_id: int) -> str:
    """The lane an application was queued on (stored in its latest release_queued event); 'smartapply' if none."""
    r = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event='release_queued' ORDER BY id DESC LIMIT 1",
                     (app_id,)).fetchone()
    try:
        return str((json.loads(r[0]) if r and r[0] else {}).get("lane") or "smartapply")
    except (ValueError, TypeError):
        return "smartapply"


class Ticker:
    """Daemon helper: probe on schedule, requeue stranded work (immediately after a recovery)."""

    def __init__(self) -> None:
        self._last_probe = 0.0
        self._last_requeue = 0.0

    def tick(self, cfg: Any, conn: sqlite3.Connection, enqueue, enqueue_chrome=None) -> None:
        now = time.time()
        down = auth_down(cfg)
        every = PROBE_EVERY_DOWN_S if down else PROBE_EVERY_S
        recovered = False
        if now - self._last_probe >= every:
            self._last_probe = now
            ok = probe(cfg)
            recovered = down and ok
        if recovered or now - self._last_requeue >= 300:
            self._last_requeue = now
            requeue_stranded(cfg, conn, enqueue, enqueue_chrome=enqueue_chrome, ignore_ladder=recovered)
