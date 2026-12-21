"""Tab labels that tell the truth, and tabs that close themselves (Alex, 2026-12-02 night).

Before this, every stopped application got a "[YOU]" title and every fill that reached Review got "[SUBMIT]", whatever
the cause: 20 of 24 "unanswered" holds were our own failures, and none of six "[SUBMIT]" tabs needed his click
(duplicates the gate refused, held apps, apps already applied). Now:

- `classify` sorts one application's hold into a cause: "you" (only Alex can do it: CAPTCHA, email code, a password
  reset, e-signature, a file only he has, a question that is his), "fix" (our failure: the filler, the page, an
  upload, the agent, a rate limit, a check that found our answer wrong), "close" (applied, skipped, duplicate role,
  closed posting: nothing to look at), or "held" (the gate held it for a policy reason: paused, a location flag).
- `label_for` builds the title from that cause; `apply_label` sets it on a live page, `relabel` on a tab by id over
  raw CDP (no Playwright attach), for use by hand.
- `lifecycle_tick` (daemon, every minute) closes tabs: applied after `tabs.applied_close_min` (5), skipped / self
  apply / closed postings right away, waiting tabs once their ATS session would have expired anyway
  (`tabs.expiry_min`: SuccessFactors 25, Oracle 30, Workday 60, everything else 720), and the oldest waiting tabs
  first while free memory is under `tabs.min_free_gb` (2). The tab on his screen and tabs no application points at
  are never closed. A closed tab's `target_id` is cleared, so a refill opens a fresh one.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from . import db
from .config import Config
from .log import get_logger
from .models import Application

log = get_logger("tabs")

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "applied_close_min": 5,
    # [FIX] holds are ours: a refill reopens the page, so the tab is not kept for him (2026-12-03, 6 of 14 tabs)
    "fix_close_min": 10,
    # tabs tied to no application (login pop-ups, a second copy of a form, a finished lane page), closed once seen
    # that long with no fill running
    "stray_close_min": 15,
    # Alex, 2026-12-16 ("exit them when we don't need them"): a waiting [YOU] tab is refilled fresh before it is
    # popped for him, so it is kept an hour at most (was 12 h on most sites), and one waiting only on his answer to a
    # question closes like an ours-to-fix tab (answering refills it)
    "expiry_min": {"successfactors": 25, "oracle_hcm": 30, "workday": 60, "default": 60},
    "question_close_min": 10,
    # finished or dead pages no application owns (confirmation, session expired) and Claude in Chrome tabs of
    # applications no longer filling: closed after this long even while other fills run
    "done_stray_close_min": 5,
    # a code or CAPTCHA after a Submit click needs the page itself: protected this long after the click
    "after_submit_keep_min": 120,
    "min_free_gb": 4.0,
    "max_close_per_tick": 6,
}

# ---------------------------------------------------------------- the cause table (one place)

# app.reason -> (kind, subkind, short text). None = decided by the fill report's left fields.
REASON_CAUSES: dict[str, tuple[str, str, str] | None] = {
    "captcha": ("you", "captcha", "solve the CAPTCHA"),
    "email_code": ("you", "code", "paste the emailed code"),
    "verification_pending": ("you", "code", "enter the emailed verification code"),
    "password_reset": ("you", "login", "reset the password"),
    "submit_error": ("fix", "submit", "the form showed errors after Submit"),
    "submit_unconfirmed": ("fix", "submit", "Submit clicked, no confirmation yet"),
    "adapter_error": ("fix", "filler", "the filler failed"),
    "unknown_site": ("fix", "site", "site not handled yet"),
    "broken_resume": ("fix", "resume", "resume rebuild failed"),
    "rate_limited": ("fix", "rate", "rate limited, retrying"),
    "posting_gone": ("close", "closed", "posting closed"),
    "posting_closed": ("close", "closed", "posting closed"),
    "duplicate": ("close", "duplicate", "duplicate role"),
    "precheck": ("fix", "check", "a double check found a wrong answer"),
    "login": None,
    "unanswered_required": None,
}

# a left field is Alex's when its label or note says so (checked before the "ours" patterns)
HIS_RX = re.compile(
    r"captcha|not a robot|verification code|passcode|email code|one-?time code|security code|"
    r"reset (the |your )?password|password reset|e-?signature|youtube|video (link|submission)|creative project|"
    r"course schedule|class schedule|knock-?out question left to alex|must be chosen by alex|left to alex|"
    r"is (yours|his)\b|only (he|alex|you) can|his (decision|call)|your (decision|call)|oauth|consent choices|"
    r"knock-?out|not (set|stated|covered) (in|by) (the )?profile|profile (only|does not|doesn't)|depends on (his|your)|"
    r"for (alex|him|you) to (decide|answer|choose)|(does not|doesn't) say whether",
    re.I)
SUB_RX = [("captcha", re.compile(r"captcha|not a robot", re.I)),
          ("code", re.compile(r"verification code|passcode|email code|one-?time code|security code", re.I)),
          ("login", re.compile(r"reset (the |your )?password|password reset|oauth", re.I)),
          ("signature", re.compile(r"e-?signature", re.I)),
          ("file", re.compile(r"youtube|video|course schedule|class schedule|creative project", re.I))]
# gate "why" lines (submit.gate) that mean the tab is a duplicate: skip it and close
DUP_RX = re.compile(r"already marked applied|to the same role is still open|duplicate", re.I)
UNANSWERED_RX = re.compile(r"unanswered|failed|left for", re.I)


@dataclass
class Cause:
    kind: str          # you | fix | close | held | ok
    sub: str           # captcha | code | login | signature | file | question | filler | ... | duplicate
    text: str          # short, for the tab title


def _left(report: Any) -> list[tuple[str, str]]:
    """(label, note) of every field the report left or failed, from a FillReport or a fill_report.json dict."""
    out = []
    if report is None:
        return out
    fields = report.get("fields", []) if isinstance(report, dict) else [f.__dict__ for f in report.fields]
    for f in fields:
        if f.get("status") not in ("left_for_human", "failed"):
            continue
        note = str(f.get("note") or "")
        if note.startswith("submit-like"):
            continue
        out.append((str(f.get("label") or f.get("name") or ""), note))
    return out


_ESIG: list[bool] = []


def _esig_on() -> bool:
    """profile.policy.e_signature: with it on (Alex, 2026-11-10) a signature box is ours (legal name and date), so an
    agent's "E-Signature: his to finalize" is not a hold for him (Boston Properties, 2026-12-02)."""
    if not _ESIG:
        try:
            from .config import load_config
            from .profile import load_profile
            _ESIG.append(bool(load_profile(load_config().profile_path).policy.e_signature))
        except Exception:  # noqa: BLE001
            _ESIG.append(False)
    return _ESIG[0]


def _his(label: str, note: str) -> bool:
    text = f"{label} {note}"
    if not HIS_RX.search(text):
        return False
    if _esig_on() and (re.search(r"e-?signature|signature", label, re.I)
                       or not HIS_RX.search(re.sub(r"e-?signature|signature", "", text, flags=re.I)))             and re.search(r"e-?signature|signature", text, re.I):
        return False
    return True


def _sub_for(text: str) -> str:
    return next((name for name, rx in SUB_RX if rx.search(text)), "question")


def classify(state: str, reason: str | None, report: Any = None, gate_why: list[str] | None = None,
             notes: list[str] | None = None) -> Cause:
    """The one place a hold's cause is decided."""
    if state in ("applied", "skipped", "self_apply"):
        return Cause("close", state, state)
    if gate_why:
        if any(DUP_RX.search(w) for w in gate_why):
            return Cause("close", "duplicate", "duplicate of a role already applied or open")
        if any(re.match(r"\s*(paused|automatic submit is off)", w, re.I) for w in gate_why):
            return Cause("held", "paused", gate_why[0][:60])
        if not any(UNANSWERED_RX.search(w) for w in gate_why):
            return Cause("held", "gate", gate_why[0][:60])
    if state == "ready_for_review" and not gate_why:
        return Cause("ok", "review", "checking before submit")
    if state == "failed":
        if reason and re.search(r"PostingGone|posting.?gone|HTTP 404|HTTP 403|no longer available", reason, re.I):
            return Cause("close", "closed", "posting closed")
        if reason and "429" in reason:
            return Cause("fix", "rate", "rate limited")
        return Cause("fix", "crash", (reason or "failed").split(":")[0][:50])
    if (reason or "") in REASON_CAUSES:
        fixed = REASON_CAUSES[reason or ""]
    else:
        fixed = ("fix", "filler", (reason or "stopped").replace("_", " ")[:40])
    left = _left(report)
    blob = " ".join(notes or [])
    if fixed is not None and fixed[0] in ("you", "close"):
        return Cause(*fixed)
    if fixed is not None and reason and not any(_his(l, n) for l, n in left):
        return Cause(*fixed)      # a failure of ours (precheck: our answer was wrong)
    # decided by what was left: anything that is his makes it his; otherwise ours
    mine = [(l, n) for l, n in left if _his(l, n)]
    if mine:
        l, n = mine[0]
        sub = _sub_for(f"{l} {n}")
        what = {"captcha": "solve the CAPTCHA", "code": "enter the emailed code", "login": "reset the password",
                "signature": "sign (e-signature)", "file": f"provide {l[:40]}"}.get(sub, l[:50])
        return Cause("you", sub, what)
    if reason == "login":
        if re.search(r"verif|passcode|code", blob + " ".join(f"{l} {n}" for l, n in left), re.I):
            return Cause("you", "code", "enter the emailed verification code")
        if re.search(r"reset|forgot|locked", blob, re.I):
            return Cause("you", "login", "reset the password")
        return Cause("fix", "login", "sign-in did not work")
    if reason == "precheck":
        return Cause("fix", "check", "a double check found a wrong answer")
    if left:
        l, n = left[0]
        return Cause("fix", "filler", (l if l and l != "page" else n)[:50] or "finish the form")
    if re.search(r"captcha", blob, re.I):
        return Cause("you", "captcha", "solve the CAPTCHA")
    if gate_why:
        return Cause("fix", "gate", gate_why[0][:60])
    return Cause("fix", "filler", (reason or "stopped").replace("_", " ")[:40])


def short_name(app: Application) -> str:
    title = re.sub(r"\s*[-\u2013\u2014(,].*$", "", app.title or "")[:40]     # also cuts at en/em dashes (none in labels)
    return f"{app.company} {title}".strip()


def label_for(app: Application, cause: Cause, *, dry: bool = False) -> str | None:
    """The tab title for a cause; None means the tab should close instead."""
    name = short_name(app)
    if cause.kind == "close":
        return None
    if cause.kind == "you":
        return f"[YOU] {name}: ONLY YOU: {cause.text}"
    if cause.kind == "fix":
        return f"[FIX] {name}: {cause.text}"
    if cause.kind == "held":
        return f"[HELD] {name}: {cause.text}"
    if dry:
        return f"[SUBMIT] {name} (checks passed)"
    return f"[CHECKING] {name}"


# ---------------------------------------------------------------- reading an application's cause from the tracker

def _last_detail(conn: sqlite3.Connection, app_id: int, events: tuple[str, ...]) -> dict | None:
    import json
    marks = ",".join("?" for _ in events)
    row = conn.execute(f"SELECT detail FROM app_events WHERE app_id=? AND event IN ({marks}) ORDER BY id DESC LIMIT 1",
                       (app_id, *events)).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0]) if isinstance(row[0], str) else row[0]
    except ValueError:
        return None


def cause_of(conn: sqlite3.Connection, app: Application) -> Cause:
    from .util import read_json
    state = app.state.value if hasattr(app.state, "value") else str(app.state)
    report = None
    try:
        report = read_json(app.workdir / "fill_report.json", None)
    except Exception:  # noqa: BLE001
        report = None
    why = None
    if state == "ready_for_review":
        held = _last_detail(conn, app.id, ("auto_submit_held", "ready_for_review"))
        why = list((held or {}).get("why") or []) or None
    notes = list(((_last_detail(conn, app.id, ("needs_human",)) or {}).get("notes")) or [])
    return classify(state, app.reason, report, why, notes)


def apply_label(page, label: str | None) -> None:
    if label:
        from .filler import _label_tab
        _label_tab(page, label)


LABEL_JS = """(l => { document.title = l; window.__saWant = l; if (!window.__saLabel) {
    window.__saLabel = setInterval(() => { if (document.title !== window.__saWant) document.title = window.__saWant; }, 1500); }
    return true; })"""


def relabel(chrome, conn: sqlite3.Connection, app_id: int, *, label: str | None = None) -> str | None:
    """Set an application's tab title from its tracker state (or `label`), over the tab's own CDP socket."""
    import json
    from . import tracker
    app = tracker.load(conn, app_id)
    label = label or label_for(app, cause_of(conn, app))
    if not label or not app.target_id:
        return label
    t = chrome.tab(app.target_id)
    ws_url = (t or {}).get("webSocketDebuggerUrl")
    if not ws_url:
        return label
    from websockets.sync.client import connect
    with connect(ws_url, max_size=None, open_timeout=10) as ws:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": f"{LABEL_JS}({json.dumps(label)})", "returnByValue": True}}))
        deadline = time.time() + 8
        while time.time() < deadline:
            msg = json.loads(ws.recv(timeout=max(0.1, deadline - time.time())))
            if msg.get("id") == 1:
                break
    return label


# ---------------------------------------------------------------- closing tabs

def settings(cfg: Config) -> dict:
    d = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    sec = cfg.get("tabs")
    if sec is not None:
        given = sec.to_dict() if hasattr(sec, "to_dict") else dict(sec)
        for k, v in given.items():
            if k == "expiry_min" and isinstance(v, dict):
                d["expiry_min"].update(v)
            else:
                d[k] = v
    return d


def _ts(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _last_ts(conn: sqlite3.Connection, app_id: int, events: tuple[str, ...]) -> float | None:
    marks = ",".join("?" for _ in events)
    row = conn.execute(f"SELECT ts FROM app_events WHERE app_id=? AND event IN ({marks}) ORDER BY id DESC LIMIT 1",
                       (app_id, *events)).fetchone()
    return _ts(row[0]) if row else None


def expiry_s(cfg: Config, ats: str | None, url: str = "") -> float:
    exp = settings(cfg)["expiry_min"]
    key = ats or ""
    if "successfactors" in (url or "") or key == "successfactors":
        key = "successfactors"
    elif "oraclecloud.com" in (url or "") or key == "oracle_hcm":
        key = "oracle_hcm"
    elif "myworkdayjobs.com" in (url or "") or key == "workday":
        key = "workday"
    return float(exp.get(key, exp.get("default", 720))) * 60


@dataclass
class Plan:
    app_id: int
    target_id: str
    why: str


def plan_closes(cfg: Config, conn: sqlite3.Connection, tabs: dict[str, dict], *, now: float | None = None,
                protected: set[int] | None = None, free_gb: float | None = None) -> list[Plan]:
    """Which tabs to close now (pure apart from reading the DB; `tabs` = id -> /json/list entry)."""
    s = settings(cfg)
    now = now or time.time()
    protected = protected or set()
    out: list[Plan] = []
    waiting: list[tuple[float, Plan]] = []
    rows = conn.execute("SELECT * FROM applications WHERE target_id IS NOT NULL AND target_id != ''").fetchall()
    for row in rows:
        app = Application.from_row(row)
        if app.id in protected or app.target_id not in tabs:
            continue
        state = app.state.value if hasattr(app.state, "value") else str(app.state)
        if state in ("filling", "queued", "prefetched", "drafted"):
            continue
        url = tabs[app.target_id].get("url", "")
        if state == "applied":
            at = _last_ts(conn, app.id, ("applied", "auto_submitted", "confirmation_mail")) or _ts(app.updated_at) or now
            if now - at >= float(s["applied_close_min"]) * 60:
                out.append(Plan(app.id, app.target_id, "applied"))
            continue
        if state in ("skipped", "self_apply"):
            out.append(Plan(app.id, app.target_id, state))
            continue
        cause = cause_of(conn, app)
        if cause.kind == "close":
            out.append(Plan(app.id, app.target_id, cause.sub))
            continue
        ended = _last_ts(conn, app.id, ("needs_human", "ready_for_review", "auto_submit_held", "failed",
                                        "precheck_model", "auto_submit_clicked_unconfirmed")) or _ts(app.updated_at) or now
        if now - ended >= expiry_s(cfg, app.ats, url):
            out.append(Plan(app.id, app.target_id, f"expired ({state})"))
        elif cause.kind == "fix" and now - ended >= float(s["fix_close_min"]) * 60:
            out.append(Plan(app.id, app.target_id, "ours to fix (refill reopens it)"))
        elif cause.kind == "you" and cause.sub not in ("captcha", "code", "login", "signature", "file") \
                and now - ended >= float(s["question_close_min"]) * 60:
            out.append(Plan(app.id, app.target_id, "waits for his answer (answering refills it)"))
        elif app.id not in _held_for_reading(conn):     # a held measure run waits for me to read it
            waiting.append((ended, Plan(app.id, app.target_id, "low memory")))
    if free_gb is not None and free_gb < float(s["min_free_gb"]):
        waiting.sort(key=lambda x: x[0])
        out.extend(p for _, p in waiting[:3])
    return out[: int(s["max_close_per_tick"])]


def _held_for_reading(conn: sqlite3.Connection) -> set[int]:
    try:
        from .cic_test import held_for_reading
        return held_for_reading(conn)
    except sqlite3.Error:
        return set()


LANE_TITLE_RX = re.compile(r"^\[SA-(\d+)\]")
_STRAY_SEEN: dict[str, float] = {}
KEEP_URL_RX = re.compile(r"^(about:blank|chrome://|chrome-extension://|devtools://|https?://(127\.0\.0\.1|localhost)[:/])", re.I)


DONE_PAGE_RX = re.compile(r"confirmation|thank[- ]?you|application (was )?(submitted|received)|session (has )?expired|"
                          r"session (was )?ended|timed? ?out|no longer (available|accepting)|page not found|"
                          r"something went wrong", re.I)
FINAL_STATES = ("applied", "skipped", "self_apply", "failed", "needs_human")
# Alex browses in the SmartApply Chrome window too (2026-12-17: a Google search tab there): an unowned tab is ours to
# close only when it is a job-application page or carries one of our labels; anything else is his
OURS_RX = re.compile(r"greenhouse|lever\.co|ashbyhq|workday|icims|oraclecloud|successfactors|smartrecruiters|workable|"
                     r"jobvite|rippling|taleo|bamboohr|dover\.com|eightfold|phenom|paylocity|ultipro|ukg|adp\.com|"
                     r"applytojob|recruit|talent|candidate|/careers?\b|careers?\.|/jobs?\b|jobs\.|/apply", re.I)
OUR_TITLE_RX = re.compile(r"^\[(SA-\d+|YOU|FIX|SUBMIT|APPLIED|CHECKING)\b")


def _ours(t: dict) -> bool:
    return bool(OUR_TITLE_RX.match(str(t.get("title") or "")) or OURS_RX.search(str(t.get("url") or "")))


def plan_stray_closes(cfg: Config, conn: sqlite3.Connection, tabs: dict[str, dict], *, now: float | None = None,
                      keep: set[str] | None = None, protected: set[int] | None = None) -> list[str]:
    """Target ids of tabs no application owns, seen for stray_close_min while nothing was filling. Never the last
    tab (closing it would end the window), never a blank/local/chrome page. Two kinds close after
    done_stray_close_min even while other fills run (Alex, 2026-12-16): a Claude in Chrome tab ("[SA-<id>]") whose
    application is done or waiting (never filling or on its gate / Submit step, never a protected one), and a page that
    is visibly finished or dead (confirmation, "session expired")."""
    protected = protected or set()
    now = now or time.time()
    owned = {r[0] for r in conn.execute("SELECT target_id FROM applications WHERE target_id IS NOT NULL AND target_id != ''")}
    owned |= keep or set()
    filling = conn.execute("SELECT COUNT(*) FROM applications WHERE state='filling'").fetchone()[0]
    for tid in list(_STRAY_SEEN):
        if tid not in tabs or tid in owned:
            del _STRAY_SEEN[tid]
    out: list[str] = []
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, state, target_id FROM applications")}
    for tid, t in tabs.items():
        if tid in owned or KEEP_URL_RX.match(str(t.get("url", ""))) or not _ours(t):
            continue
        m = LANE_TITLE_RX.match(str(t.get("title") or ""))
        row = rows.get(int(m.group(1))) if m else None
        if row and row[0] != "filling" and row[1] and row[1] != tid and row[1] in tabs:
            # an older Claude in Chrome session's copy of a tab whose live tab is known and open: closed even while
            # others fill. Without a recorded tab it waits like any stray (Meta 2026-12-15: its only tab was
            # closed 30 s after the submit step because the row pointed nowhere)
            out.append(tid)
            continue
        done_lane = bool(m and row and row[0] in FINAL_STATES and int(m.group(1)) not in protected)
        dead = not m and bool(DONE_PAGE_RX.search(f"{t.get('title') or ''} {t.get('url') or ''}"))
        if done_lane or dead:
            first = _STRAY_SEEN.setdefault(tid, now)
            if now - first >= float(settings(cfg)["done_stray_close_min"]) * 60:
                out.append(tid)
            continue
        first = _STRAY_SEEN.setdefault(tid, now)
        if filling:
            _STRAY_SEEN[tid] = now          # a fill may own a tab it has not recorded yet: start the clock again
            continue
        if now - first >= float(settings(cfg)["stray_close_min"]) * 60:
            out.append(tid)
    room = max(0, len(tabs) - 1)
    return out[:room]


def free_memory_gb() -> float | None:
    try:
        import psutil
        return psutil.virtual_memory().available / 1e9
    except Exception:  # noqa: BLE001
        return None


def lifecycle_tick(cfg: Config, conn: sqlite3.Connection, chrome, *, protected: set[int] | None = None,
                   now: float | None = None, free_gb: Callable[[], float | None] = free_memory_gb) -> list[Plan]:
    if not bool(settings(cfg)["enabled"]) or not chrome.is_running():
        return []
    from . import presence
    prot = set(protected or set())
    cur = presence.current(conn)
    if cur:
        prot.add(int(cur["app_id"]))
    # a code or CAPTCHA after a Submit click needs that page; one before Submit is refilled fresh when popped
    try:                                     # a code Smart Apply is about to enter needs its page (2026-12-16)
        from . import auto_code
        prot.update(int(d["app_id"]) for d in auto_code.pending(conn))
    except Exception:  # noqa: BLE001
        pass
    keep_s = float(settings(cfg)["after_submit_keep_min"]) * 60
    for n in presence.waiting(conn):
        click = _last_ts(conn, n.app_id, ("auto_submit_click",))
        if click and (now or time.time()) - click < keep_s:
            prot.add(n.app_id)
    tabs = {t["id"]: t for t in chrome.list_tabs()}
    done = []
    for p in plan_closes(cfg, conn, tabs, now=now, protected=prot, free_gb=free_gb()):
        if chrome.close_tab(p.target_id):
            db.update_application(conn, p.app_id, target_id=None)
            db.add_event(conn, p.app_id, "tab_closed", detail={"why": p.why})
            if p.why == "duplicate":
                _skip_duplicate(conn, p.app_id)
            done.append(p)
            log.info("closed tab of app %s: %s", p.app_id, p.why)
    tabs = {t["id"]: t for t in chrome.list_tabs()}
    for tid in plan_stray_closes(cfg, conn, tabs, now=now, protected=prot)[: int(settings(cfg)["max_close_per_tick"])]:
        if chrome.close_tab(tid):
            _STRAY_SEEN.pop(tid, None)
            log.info("closed stray tab %s (%s)", tid[:8], str(tabs[tid].get("title", ""))[:60])
    return done


def _skip_duplicate(conn: sqlite3.Connection, app_id: int) -> None:
    from . import tracker
    from .models import AppState
    try:
        tracker.transition(conn, app_id, AppState.SKIPPED, "skipped", reason="duplicate",
                           detail={"why": "same company and role already applied or open"})
    except Exception as e:  # noqa: BLE001
        log.info("app %s not skipped as duplicate: %s", app_id, e)


# ---------------------------------------------------------------- the next job to bring to him while he is here

# kinds worth bringing up on his screen; questions go to the Questions page, files he decides about there too
POP_SUBS = ("captcha", "code", "login", "signature")
RECENT_GIVE_UP_S = 12 * 3600
# only holds from the last few days come back to him (2026-12-02 night: the oldest-first query refilled an Epic
# Games application held since September); newest first
PRESENCE_MAX_AGE_DAYS = 4


def _auto_codes_on(conn: sqlite3.Connection) -> bool:
    try:
        from . import auto_code
        from .config import load_config
        return auto_code.enabled(load_config(None))
    except Exception:  # noqa: BLE001
        return True


def _on_questions_page(conn: sqlite3.Connection, app_id: int) -> bool:
    try:
        from . import questions_inbox   # built by another change; absent = nothing is on the page
    except ImportError:
        return False
    fn = getattr(questions_inbox, "app_waiting_on_question", None)
    try:
        return bool(fn(conn, app_id)) if fn else False
    except Exception:  # noqa: BLE001
        return False


def next_for_presence(conn: sqlite3.Connection, chrome=None, *, now: float | None = None):
    """(app, cause) of the oldest waiting application whose cause is his and fits a pop-up, or (None, None)."""
    now = now or time.time()
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - PRESENCE_MAX_AGE_DAYS * 86400))
    rows = conn.execute("SELECT * FROM applications WHERE state='needs_human' AND updated_at >= ? "
                        "ORDER BY updated_at DESC", (since,)).fetchall()
    for row in rows:
        app = Application.from_row(row)
        cause = cause_of(conn, app)
        if cause.kind != "you" or cause.sub not in POP_SUBS:
            continue
        if cause.sub == "code" and _auto_codes_on(conn):
            continue                # entered by Smart Apply (auto_code.py), never brought to him (2026-12-16)
        gave_up = _last_ts(conn, app.id, ("pop_up_given_up", "presence_refill"))
        if gave_up and now - gave_up < RECENT_GIVE_UP_S:
            continue
        if _on_questions_page(conn, app.id):
            continue
        return app, cause
    return None, None
