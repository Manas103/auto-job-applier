"""Questions for you (2026-12-02, Alex: "is there a better way ... instead of me having to come back to this chat
every single time").

Every required question that only Alex can answer is recorded here once, grouped across jobs by its normalized
label (the same question at three companies is one card on the dashboard's /questions page). He answers it there:
"always" makes it a standing answer every later form reuses (`standing_answer`, read by `answers.build_packet` before
the answer writer runs), "just this job" answers only the applications waiting on it. Saving refills those
applications through the daemon queue, and the usual gate and double checks decide the submit.

Only real questions come here: the reasons `answers.py` gives when a question is Alex's (a decision, a knock-out
with no profile fact, a file only he has). Option mismatches and page or tool failures are system problems and never
enter the inbox."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable

from . import db
from .log import get_logger

log = get_logger("questions")

# NeedsHuman reasons that are ours, not his: an option list without the profile's value, an unexpected control
SYSTEM_REASON = re.compile(r"^\s*(no option matches|no prompt option|unexpected control|timeout|error|answer writer failed|auth_down|follow-up shown though)", re.I)
BLOCKED_TOAST_EVERY = timedelta(hours=12)     # per application
DAILY_TOAST_HOUR = 9                            # local; config notify.questions_hour
BLOCKING_TIERS = ("S", "A")
# minutes to answer one card, by control (a pick is quick, an essay box is not); the toast's "about M min"
MINUTES_BY_TYPE = {"select": 0.5, "radio": 0.5, "checkbox": 0.5, "multiselect": 1.0, "text": 1.0, "textarea": 3.0,
                   "file": 2.0}
OPEN_APP_STATES = ("queued", "prefetched", "drafted", "filling", "ready_for_review", "needs_human", "failed")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def norm_key(label: str) -> str:
    """The grouping key: lower case, no required-star, no punctuation runs, single spaces."""
    s = (label or "").lower().replace("*", " ")
    s = re.sub(r"[^a-z0-9$%/&+#.,?' -]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .:?")
    return s[:400]


# a follow-up the form shows although its parent answer does not ask for it: our form handling, not his question
# (Booz Allen, Moderna, Parsons, NLR follow-ups on 2026-12-14 were all on his page)
FOLLOWUP_NOT_TRIGGERED = re.compile(r"should not (appear|be shown)|should disappear|not triggered|only applies if|"
                                    r"only (shown|visible|appears) (to|if|when)|follow-up (shown )?only|untriggered|"
                                    # Snap 2026-12-15: visa branches (OPT end date, I-140, I-485) under F-1 / H-1B
                                    # questions answered No; the form never shows them
                                    r"follow-up to .{0,160}answered (no|yes)|branch that does not apply|"
                                    r"does not apply to a green card", re.I)


def is_his(reason: str | None) -> bool:
    return bool(reason) and not SYSTEM_REASON.search(reason or "") and not FOLLOWUP_NOT_TRIGGERED.search(reason or "")


# ---------------------------------------------------------------- recording

# a label that means nothing alone ("Title", "Email", "Relationship To You" under "Reference 2"): the card carries its
# section, so it is readable and an "always" answer never lands on another form's plain "Email" (2026-12-15,
# Emerson Collective's two references showed as bare "Title" / "Email" cards)
GENERIC_SECTIONS = re.compile(r"^(application|profile|my information|personal information|questions?|"
                              r"application questions?|additional questions|voluntary.*|self.?identify|eeo.*)$", re.I)


def card_label(q: Any) -> str:
    label = str(getattr(q, "label", "") or "").strip()
    section = re.sub(r"\s+", " ", str(getattr(q, "section", "") or "")).strip(" |")
    if section and len(label.split()) <= 4 and not GENERIC_SECTIONS.match(section) \
            and section.lower() not in label.lower():
        return f"{section}: {label}"
    return label


def record(conn: sqlite3.Connection, app_id: int, q: Any, why: str) -> bool:
    """Put one question on the list (or add this application to an existing card). True when the card is new."""
    label = card_label(q)
    key = norm_key(label)
    if not key:
        return False
    now = _now()
    row = conn.execute("SELECT status FROM inbox_questions WHERE key=?", (key,)).fetchone()
    new = row is None
    if new:
        conn.execute("INSERT INTO inbox_questions(key, label, qtype, options, why, first_seen, last_seen) VALUES (?,?,?,?,?,?,?)",
                     (key, label, q.type, json.dumps(list(q.options or [])), why[:300], now, now))
    else:
        # a card he answered "always" that still matched nothing here (new options) opens again
        conn.execute("UPDATE inbox_questions SET label=?, qtype=?, options=?, why=?, last_seen=?, "
                     "status=CASE WHEN status='skipped' THEN 'skipped' ELSE 'open' END WHERE key=?",
                     (label, q.type, json.dumps(list(q.options or [])), why[:300], now, key))
    conn.execute("INSERT INTO inbox_waiting(key, app_id, question_id, added) VALUES (?,?,?,?) "
                 "ON CONFLICT(key, app_id) DO UPDATE SET question_id=excluded.question_id, "
                 "status=CASE WHEN inbox_waiting.status='skipped' THEN 'skipped' ELSE 'open' END",
                 (key, int(app_id), str(q.id), now))
    return new


def record_packet(cfg: Any, conn: sqlite3.Connection, app_id: int, questions: Iterable[Any], answers: dict) -> int:
    """After a packet is built: record every required question left for Alex; close this application's earlier
    rows whose question is answered now. Returns the number of new cards. An S/A application left waiting gets one
    toast right away (`maybe_toast_blocked`); the rest are in the one daily toast (`daily_toast`)."""
    new = 0
    left = set()
    for q in questions:
        a = answers.get(q.id)
        if not q.required or a is None or not a.needs_human or not is_his(a.needs_human):
            continue
        left.add(norm_key(card_label(q)))
        try:
            new += record(conn, app_id, q, a.needs_human)
        except sqlite3.Error as e:      # the inbox never breaks a fill
            log.warning("inbox record failed for app %s: %s", app_id, e)
    try:
        for r in conn.execute("SELECT key FROM inbox_waiting WHERE app_id=? AND status='open'", (int(app_id),)).fetchall():
            if r["key"] not in left:
                conn.execute("UPDATE inbox_waiting SET status='done' WHERE key=? AND app_id=?", (r["key"], int(app_id)))
    except sqlite3.Error as e:
        log.warning("inbox cleanup failed for app %s: %s", app_id, e)
    if left and cfg is not None:
        try:        # an S/A job stopped on his question: one toast now (everything else waits for the daily one)
            maybe_toast_blocked(cfg, conn, app_id)
        except Exception as e:  # noqa: BLE001
            log.warning("blocked toast failed for app %s: %s", app_id, e)
    return new


# ---------------------------------------------------------------- answers

# his answer "none of these / leave it empty" (2026-12-15): the question is answered, and the box stays blank
LEAVE_BLANK = "__leave_blank__"


def _fit(q: Any, value: Any) -> Any:
    """His answer, fitted to this form's control: an option of the list, or None when nothing fits."""
    if value == LEAVE_BLANK:
        return LEAVE_BLANK
    if value in (None, "", []):
        return None
    if q.type in ("select", "multiselect", "radio") and q.options:
        from .answers import match_option
        vals = value if isinstance(value, list) else [value]
        picked = [match_option(q.options, v) for v in vals]
        if any(p is None for p in picked):
            return None
        return picked if q.type == "multiselect" else picked[0]
    if q.type == "file":
        return None
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return value


def standing_answer(conn: sqlite3.Connection, q: Any, app_id: int | None = None) -> Any:
    """His answer for this question: a "just this job" answer for this application first, then an "always" one."""
    key = norm_key(card_label(q))
    if not key:
        return None
    try:
        if app_id is not None:
            r = conn.execute("SELECT answer FROM inbox_waiting WHERE key=? AND app_id=? AND answer IS NOT NULL",
                             (key, int(app_id))).fetchone()
            if r is not None:
                v = _fit(q, json.loads(r["answer"]))
                if v is not None:
                    return v
        # an "always" answer stays in force even when its card reopened for a form whose options it did not fit
        r = conn.execute("SELECT answer FROM inbox_questions WHERE key=? AND answer IS NOT NULL", (key,)).fetchone()
    except sqlite3.Error:
        return None
    return _fit(q, json.loads(r["answer"])) if r is not None else None


def standing_answers_text(conn: sqlite3.Connection) -> str:
    """Every "always" answer as plain lines, for prompts (answer writer, browser agent, answer checks)."""
    try:
        rows = conn.execute("SELECT label, answer FROM inbox_questions WHERE answer IS NOT NULL ORDER BY answered_at").fetchall()
    except sqlite3.Error:
        return ""
    return "\n".join(f"- {r['label'][:200]} -> "
                     + ("(none of these; leave it empty)" if json.loads(r['answer']) == LEAVE_BLANK else str(json.loads(r['answer'])))
                     for r in rows)


def answer(conn: sqlite3.Connection, key: str, value: Any, scope: str) -> list[int]:
    """Save his answer. scope "always" (standing) or "job" (only the applications waiting now). Returns the waiting
    application ids to refill."""
    if scope not in ("always", "job"):
        raise ValueError(f"scope {scope!r}")
    blob = json.dumps(value)
    now = _now()
    with db.tx(conn):
        apps = [int(r["app_id"]) for r in conn.execute(
            "SELECT app_id FROM inbox_waiting WHERE key=? AND status='open'", (key,)).fetchall()]
        if scope == "always":
            conn.execute("UPDATE inbox_questions SET status='answered', answer=?, answered_at=? WHERE key=?", (blob, now, key))
        else:
            conn.execute("UPDATE inbox_questions SET status='answered', answered_at=? WHERE key=? AND answer IS NULL",
                         (now, key))
        conn.execute("UPDATE inbox_waiting SET status='answered', answer=? WHERE key=? AND status='open'", (blob, key))
    return apps


def skip_jobs(conn: sqlite3.Connection, key: str) -> list[int]:
    """He would rather not apply to the jobs that ask this (OpenSesame's video, John Deere's course schedule)."""
    with db.tx(conn):
        apps = [int(r["app_id"]) for r in conn.execute(
            "SELECT app_id FROM inbox_waiting WHERE key=? AND status='open'", (key,)).fetchall()]
        conn.execute("UPDATE inbox_waiting SET status='skipped' WHERE key=? AND status='open'", (key,))
        conn.execute("UPDATE inbox_questions SET status='skipped' WHERE key=? AND answer IS NULL", (key,))
    return apps


# ---------------------------------------------------------------- listing

def open_questions(conn: sqlite3.Connection) -> list[dict]:
    """Open cards with the open applications waiting on each, most-waited-on first."""
    marks = ",".join("?" * len(OPEN_APP_STATES))
    out = []
    for q in conn.execute("SELECT * FROM inbox_questions ORDER BY last_seen DESC").fetchall():
        if not is_his(q["why"]):
            continue        # ours (a failed tool, an untriggered follow-up): retried or fixed, never shown to him
        apps = [dict(r) for r in conn.execute(
            f"SELECT a.id, a.job_id, a.company, a.title, a.state, w.question_id FROM inbox_waiting w "
            f"JOIN applications a ON a.id=w.app_id WHERE w.key=? AND w.status='open' AND a.state IN ({marks}) "
            f"ORDER BY a.id", (q["key"], *OPEN_APP_STATES)).fetchall()]
        if not apps:
            continue
        d = dict(q)
        d["options"] = json.loads(d.get("options") or "[]")
        d["answer"] = json.loads(d["answer"]) if d.get("answer") else None
        d["apps"] = apps
        out.append(d)
    out.sort(key=lambda d: -len(d["apps"]))
    return out


def app_waiting_on_question(conn: sqlite3.Connection, app_id: int) -> bool:
    """Is this application waiting on an open card of the Questions page? (tabs.py asks: such a job is never
    popped up for him; the page is where it gets answered.)"""
    r = conn.execute("SELECT 1 FROM inbox_waiting w JOIN inbox_questions q ON q.key=w.key "
                     "WHERE w.app_id=? AND w.status='open' AND q.status='open' LIMIT 1", (int(app_id),)).fetchone()
    return r is not None


def open_count(conn: sqlite3.Connection) -> int:
    try:
        return len(open_questions(conn))
    except sqlite3.Error:
        return 0


# ---------------------------------------------------------------- toasts (2026-12-15: one a day, plus S/A blocks)

def minutes_estimate(cards: list[dict]) -> int:
    """About how many minutes the open cards take to answer (at least 1 when there is any)."""
    if not cards:
        return 0
    return max(1, round(sum(MINUTES_BY_TYPE.get(str(c.get("qtype") or "text"), 1.0) for c in cards)))


def app_tier(cfg: Any, conn: sqlite3.Connection, app_id: int) -> str | None:
    """The pipeline's company tier of this application (S/A/B/C/D), read-only; None when it cannot be read."""
    row = conn.execute("SELECT job_id, company FROM applications WHERE id=?", (int(app_id),)).fetchone()
    if row is None:
        return None
    from . import intake
    try:
        with intake.open_pipeline_db(cfg) as p:
            j = p.execute("SELECT priority FROM jobs WHERE id=?", (int(row["job_id"]),)).fetchone()
            return intake.job_tier(p, row["company"], j["priority"] if j else None)
    except (OSError, sqlite3.Error):
        return None


# Alex, 2026-12-16: "for most of the jobs, there's no need to retry them unless they are an S, A, or B tier job ...
# for the jobs that I answered questions about." His answer still counts for every later job (a standing answer); only
# the C/D applications that waited on it are closed instead of refilled. An unknown tier is retried.
RETRY_TIERS = ("S", "A", "B")


def worth_retrying(cfg: Any, conn: sqlite3.Connection, app_id: int) -> tuple[bool, str | None]:
    """(retry?, tier) for an application whose question he just answered."""
    tier = app_tier(cfg, conn, app_id)
    return (tier is None or tier in RETRY_TIERS), tier


def close_unretried(conn: sqlite3.Connection, app_id: int, tier: str | None) -> None:
    """A C/D application whose question he answered: closed (skipped), not refilled."""
    from . import tracker
    from .models import AppState
    try:
        tracker.transition(conn, app_id, AppState.SKIPPED, "not_retried_tier",
                           detail={"tier": tier, "why": "question answered; only S/A/B jobs are retried"})
    except Exception:  # noqa: BLE001
        pass


def maybe_toast_blocked(cfg: Any, conn: sqlite3.Connection, app_id: int, *, now: datetime | None = None,
                        tier_of=None) -> bool:
    """An S or A application stopped on one of his questions gets one toast now (at most once per application every
    12 h); B/C/D ones wait for the daily toast. Opens the home page."""
    if not app_waiting_on_question(conn, app_id):
        return False
    now = now or datetime.now()
    last = conn.execute("SELECT ts_local FROM app_events WHERE app_id=? AND event='question_toast' ORDER BY id DESC "
                        "LIMIT 1", (int(app_id),)).fetchone()
    if last:
        try:
            when = datetime.fromisoformat(last[0])
            when = when.astimezone().replace(tzinfo=None) if when.tzinfo else when
            if now - when < BLOCKED_TOAST_EVERY:
                return False
        except ValueError:
            pass
    tier = (tier_of or app_tier)(cfg, conn, app_id)
    if tier not in BLOCKING_TIERS:
        return False
    app = conn.execute("SELECT company, title FROM applications WHERE id=?", (int(app_id),)).fetchone()
    q = conn.execute("SELECT q.label FROM inbox_waiting w JOIN inbox_questions q ON q.key=w.key WHERE w.app_id=? AND "
                     "w.status='open' AND q.status='open' ORDER BY q.first_seen LIMIT 1", (int(app_id),)).fetchone()
    db.add_event(conn, int(app_id), "question_toast", detail={"tier": tier})
    from . import notify
    return notify.blocked_question_toast(cfg, app["company"], app["title"], tier, q["label"] if q else "")


def daily_toast(cfg: Any, conn: sqlite3.Connection, *, now: datetime | None = None) -> bool:
    """One toast a day, after `notify.questions_hour` (9) and outside quiet hours: "N questions waiting, about M
    min", opening the home page. A day with nothing open sends nothing (and is checked again later that day)."""
    now = now or datetime.now()
    hour = DAILY_TOAST_HOUR
    try:
        hour = int((cfg.notify.get("questions_hour") if cfg is not None else None) or DAILY_TOAST_HOUR)
    except (AttributeError, TypeError, ValueError):
        pass
    day = now.strftime("%Y-%m-%d")
    if now.hour < hour or db.get_setting(conn, "questions_daily_toast") == day:
        return False
    from . import notify
    if cfg is not None and notify.in_quiet_hours(cfg, now):
        return False
    try:
        cards = open_questions(conn)
    except sqlite3.Error:
        return False
    if not cards:
        return False
    db.set_setting(conn, "questions_daily_toast", day)      # once a day, even when the toast itself fails
    try:
        return notify.questions_toast(cfg, len(cards), minutes_estimate(cards))
    except Exception as e:  # noqa: BLE001
        log.warning("questions toast failed: %s", e)
        return False
