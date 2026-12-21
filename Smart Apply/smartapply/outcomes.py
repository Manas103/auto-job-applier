"""Outcome tracking (Alex, 2026-12-02): what happened after each application, read from Gmail (read-only).

Every applied pipeline job (Smart Apply's or his own) is matched against employer mail since it was applied:
confirmation, rejection, assessment (HackerRank, CodeSignal, HireVue, ...), interview, offer. Rules decide first;
a mail that names an applied company but fits no rule goes to one Sonnet call per scan (all of them together).
Assessments and interviews get a toast with any deadline in the mail. `smartapply outcomes` reports response rates
per resume cohort (custom full lane / light / Library Apply) against the 0-interviews-in-226 baseline (2026-11-17),
and days from posting to applied.

Every hour (`hourly`, 2026-12-15): the scan of the last 3 days, with the deadline an assessment / interview / offer
mail names stored in `outcomes.due_at` for the home page's to-do list (`parse_due`, read by DEADLINE_RX).
Once a day after 8 PM (`daily`): the 45-day scan, the 24 h check that every automatic submit got its confirmation
mail, and the evening summary toast.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import db, intake, notify
from .config import Config
from .confirm_mail import (CONFIRM_RX, REJECTION_RX, STOP, Confirmation, _norm, company_matches,
                           title_score)
from .log import get_logger
from .util import now_iso

log = get_logger("outcomes")

QUERY = ('-from:linkedin.com -from:handshake.com -from:joinhandshake.com -from:indeed.com -from:glassdoor.com '
         '-from:ziprecruiter.com -from:simplify.jobs -category:promotions '
         '(application OR applying OR interview OR assessment OR hackerrank OR codesignal OR codility OR hirevue '
         'OR "coding challenge" OR "next steps" OR unfortunately OR offer OR "online assessment")')
ASSESSMENT_RX = re.compile(r"hackerrank|codesignal|codility|hirevue|karat|coderpad|online assessment|coding (challenge|"
                           r"assessment|test)|technical assessment|take[- ]home|assessment (invitation|link)|"
                           r"complete (the|this|your) assessment|pymetrics|game[- ]based assessment", re.I)
INTERVIEW_RX = re.compile(r"\binterview (invitation|request|availability|schedul)|schedule (an?|your) (interview|call|"
                          r"conversation|chat)|invite you to (an? )?(interview|phone|video)|phone screen|"
                          r"recruiter (call|screen)|would like to (speak|chat|meet) with you|next round|"
                          r"your availability (for|to)", re.I)
OFFER_RX = re.compile(r"pleased to (extend|offer)|offer letter|extend (you )?an offer|congratulations.{0,40}offer", re.I)
DEADLINE_RX = re.compile(r"(within \d+ (business )?(hours|days)|by (\w+day,? )?\w+ \d{1,2}(st|nd|rd|th)?(,? \d{4})?|"
                         r"expires? (on|in) [^.\n]{3,40}|due (by|on) [^.\n]{3,40})", re.I)
KINDS = ("offer", "interview", "assessment", "rejection", "confirmation")
ACTION_KINDS = ("assessment", "interview", "offer")      # a mail that asks him to do something by a date
SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "object", "properties": {
    "key": {"type": "string"}, "kind": {"type": "string", "enum": list(KINDS) + ["other"]}},
    "required": ["key", "kind"]}}}, "required": ["items"]}


# measured on the 2026-12-02 scan: Lyft "wasn't a strong enough alignment", IMC "no longer considering additional
# applicants" / "business needs ... have been met" were missed by confirm_mail's list
MORE_REJECTION_RX = re.compile(r"(wasn.t|was not|isn.t|is not) a (strong|good|close)( enough)? (alignment|match|fit)|"
                               r"no longer considering|needs? (for (the|this) (position|role) )?ha(ve|s) been met|"
                               r"decided not to (proceed|move|advance)|not be (able to )?(offer|extend|advance)|"
                               r"(chosen|decided) to (proceed|move forward) with (other|another)|filled (the|this) (role|position)",
                               re.I)
CODE_MAIL_RX = re.compile(r"security code|verification code|verify your (email|account)|one[- ]time (pass)?code|"
                          r"\bpasscode\b|reset your password|activate your account", re.I)
RECEIVED_RX = re.compile(r"received your application|have received your|application (has been )?(received|submitted)|"
                         r"thank(s| you) for (applying|your application|submitting)", re.I)


# ---------------------------------------------------------------- deadlines (home page to-do list, 2026-12-15)

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
           "nov": 11, "dec": 12}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_MONTH_DAY_RX = re.compile(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)
_DAY_MONTH_RX = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _MON + r"(?:,?\s+(\d{4}))?", re.I)
_NUM_DATE_RX = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10,
          "fourteen": 14}
_REL_RX = re.compile(r"\b(?:within|in)\s+(\d+|a|an|one|two|three|four|five|six|seven|ten|fourteen)\s+"
                     r"(business days?|hours?|days?|weeks?)", re.I)
_WEEKDAY_RX = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
_TIME_RX = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)", re.I)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def _at_time(d: datetime, seg: str) -> datetime:
    """The day `d` at the time the words name, else at 23:59 (a date alone means by the end of that day)."""
    t = _TIME_RX.search(seg)
    if not t:
        return d.replace(hour=23, minute=59, second=0, microsecond=0)
    h, m = int(t.group(1)) % 12, int(t.group(2) or 0)
    if t.group(3).lower().startswith("p"):
        h += 12
    return d.replace(hour=h, minute=min(m, 59), second=0, microsecond=0)


def _dated(year: int | None, month: int, day: int, received: datetime, seg: str) -> datetime | None:
    try:
        d = datetime(year or received.year, month, day, tzinfo=received.tzinfo)
    except ValueError:
        return None
    if year is None and d < received - timedelta(days=2):
        try:
            d = d.replace(year=d.year + 1)          # "by January 5" in a December mail
        except ValueError:
            return None
    return _at_time(d, seg)


def _resolve(seg: str, received: datetime) -> datetime | None:
    m = _REL_RX.search(seg)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else _WORDS[m.group(1).lower()]
        unit = m.group(2).lower()
        if unit.startswith("business"):
            d, left = received, n
            while left > 0:
                d += timedelta(days=1)
                if d.weekday() < 5:
                    left -= 1
            return d
        return received + {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit[0]]
    m = _MONTH_DAY_RX.search(seg)
    if m:
        return _dated(int(m.group(3)) if m.group(3) else None, _MONTHS[m.group(1).lower()[:3]], int(m.group(2)), received, seg)
    m = _DAY_MONTH_RX.search(seg)
    if m:
        return _dated(int(m.group(3)) if m.group(3) else None, _MONTHS[m.group(2).lower()[:3]], int(m.group(1)), received, seg)
    m = _NUM_DATE_RX.search(seg)
    if m:
        y = int(m.group(3)) if m.group(3) else None
        if y is not None and y < 100:
            y += 2000
        return _dated(y, int(m.group(1)), int(m.group(2)), received, seg)
    m = _WEEKDAY_RX.search(seg)
    if m:
        ahead = (_WEEKDAYS.index(m.group(1).lower()) - received.weekday()) % 7 or 7
        return _at_time(received + timedelta(days=ahead), seg)
    return None


def parse_due(text: str, received_at: datetime) -> tuple[datetime | None, str | None]:
    """The deadline a mail names, found by DEADLINE_RX: (when, the words matched), or (None, None).
    A date without a year is the next one after the mail; a date alone means the end of that day; times are read
    in the mail's received time zone. Dates before the mail or more than 120 days after it are not deadlines."""
    if received_at.tzinfo is None:
        received_at = received_at.replace(tzinfo=timezone.utc)
    received = received_at.astimezone()          # local wall clock: "by Friday" is his Friday
    flat = re.sub(r"\s+", " ", text or "")
    for m in DEADLINE_RX.finditer(flat):
        seg = flat[m.start(): m.end() + 30]       # "by Friday, December 18 at 11:59 PM ET": the time trails the match
        due = _resolve(seg, received)
        if due is None or due < received - timedelta(hours=1) or due > received + timedelta(days=120):
            continue
        return due, m.group(0).strip()[:80]
    return None, None


def gmail_link(msg_key: str | None) -> str | None:
    """A Gmail search link that opens the one mail (by its Message-ID), or None for a key without one."""
    key = (msg_key or "").strip()
    if not key or key.startswith("imapuid:"):
        return None
    import urllib.parse
    return "https://mail.google.com/mail/u/0/#search/" + urllib.parse.quote("rfc822msgid:" + key.strip("<>"), safe="")


def classify(subject: str, body: str) -> str | None:
    """Rule verdict, strongest first; None = ambiguous; "skip" = not an outcome (code / account mail)."""
    if CODE_MAIL_RX.search(subject):
        return "skip"
    text = f"{subject}\n{body[:4000]}"
    if OFFER_RX.search(text):
        return "offer"
    if REJECTION_RX.search(text) or MORE_REJECTION_RX.search(text):
        return "rejection"
    # the subject decides first: a "Thank you for applying" mail says "we'll be in touch to schedule an interview"
    # (Samsung) or "you will receive a HackerRank challenge" (Akuna); the invitation itself comes as its own mail
    if INTERVIEW_RX.search(subject):
        return "interview"
    if ASSESSMENT_RX.search(subject):
        return "assessment"
    if CONFIRM_RX.search(subject):
        return "confirmation"
    if INTERVIEW_RX.search(text):
        return "interview"
    if ASSESSMENT_RX.search(text):
        return "assessment"
    if RECEIVED_RX.search(text):
        return "confirmation"
    return None


def applied_jobs(cfg: Config) -> list[dict[str, Any]]:
    """Applied pipeline jobs with their applied time, posting age and resume lane."""
    out = []
    with intake.open_pipeline_db(cfg) as p:
        rows = p.execute("SELECT id, company, title, date_posted, first_seen, flags FROM jobs "
                         "WHERE flags LIKE '%\"applied\"%'").fetchall()
        for r in rows:
            ev = p.execute("SELECT ts FROM job_events WHERE job_id=? AND event='applied' ORDER BY id DESC LIMIT 1",
                           (r["id"],)).fetchone()
            lane_ev = p.execute("SELECT detail FROM job_events WHERE job_id=? AND event='lite_finished' ORDER BY id DESC "
                                "LIMIT 1", (r["id"],)).fetchone()
            lane = "full"
            if lane_ev:
                try:
                    lane = json.loads(lane_ev["detail"] or "{}").get("lane") or "light"
                except ValueError:
                    lane = "light"
            out.append({"id": int(r["id"]), "company": r["company"] or "", "title": r["title"] or "",
                        "applied_at": ev["ts"] if ev else None, "date_posted": r["date_posted"],
                        "first_seen": r["first_seen"], "lane": lane})
    return out


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _names(company: str, mail: Confirmation) -> bool:
    """company_matches, but one bare word must be in the sender: "General Motors" matched the subject "Airbnb General
    Coding Assessment" on "general" (2026-12-02 scan)."""
    if not company_matches(company, None, mail):
        return False
    name = _norm(re.sub(r"\(.*?\)", " ", company or "")).removeprefix("the ")
    toks = [t for t in name.split() if t not in STOP]
    text = f" {mail.text} "
    if f" {name} " in text or (len(toks) >= 2 and f" {toks[0]} {toks[1]} " in text):
        return True
    return bool(toks) and f" {toks[0]} " in f" {_norm(mail.from_addr)} "


def _match(jobs: list[dict], mail: Confirmation) -> dict | None:
    cands = [j for j in jobs if _parse(j["applied_at"]) and mail.received_at >= _parse(j["applied_at"]) - timedelta(hours=2)
             and _names(j["company"], mail)]
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    scored = sorted(((title_score(j["title"], mail), j) for j in cands), key=lambda x: -x[0])
    if scored[0][0] > scored[1][0]:
        return scored[0][1]
    # several applications at one company and the mail names none of them: the most recent one before the mail
    return max(cands, key=lambda j: _parse(j["applied_at"]))


def _model_classify(cfg: Config, items: list[tuple[str, Confirmation]]) -> dict[str, str]:
    if not items:
        return {}
    from .claude_runner import run_claude
    lines = [f"key: {k}\nfrom: {m.from_addr}\nsubject: {m.subject}\nbody: {m.body[:1200]}\n" for k, m in items[:40]]
    prompt = ("Classify each employer email about a job application Alex sent. kind: confirmation (application "
              "received), rejection, assessment (an online test or coding challenge to take), interview (a call or "
              "interview being arranged), offer, other (newsletter, job alert, marketing, unrelated). Return items "
              "with key and kind.\n\n" + "\n---\n".join(lines))
    work = Path(cfg.data_dir) / "outcomes"
    try:
        res = run_claude(cfg, prompt=prompt, cwd=work, log_path=work / "classify.log",
                         model=str(cfg.claude.get("audit_model") or "claude-sonnet-5"), timeout_s=600, max_turns=3,
                         json_schema=SCHEMA, tools=[], permission_mode="dontAsk", setting_sources="")
    except Exception as e:  # noqa: BLE001
        log.warning("outcome classify failed: %s", e)
        return {}
    if not res.ok or not isinstance(res.structured_output, dict):
        return {}
    return {str(i.get("key")): str(i.get("kind")) for i in res.structured_output.get("items") or []}


def fetch_matching(cfg: Config, since: datetime, jobs: list[dict], *, known: set[str], limit: int = 1500) -> list[Confirmation]:
    """Headers first (batches of 100), full bodies only for mails whose sender or subject names an applied company.
    Fetching every body one by one made Gmail drop the connection (2026-12-02)."""
    import email
    import email.utils
    import imaplib
    from .mail import IMAP_HOST, _decode, _parts, credentials, dedupe_key
    user, password = credentials(cfg)
    m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=60)
    out: list[Confirmation] = []
    try:
        m.login(user, password)
        m.select('"[Gmail]/All Mail"', readonly=True)
        q = f"after:{since.strftime('%Y/%m/%d')} {QUERY}"
        typ, data = m.uid("SEARCH", "X-GM-RAW", '"' + q.replace('"', '\\"') + '"')
        uids = (data[0] or b"").split()[-limit:] if typ == "OK" and data else []
        wanted: list[tuple[bytes, Confirmation]] = []
        for i in range(0, len(uids), 100):
            chunk = b",".join(uids[i:i + 100])
            typ, payload = m.uid("FETCH", chunk, "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE MESSAGE-ID)])")
            if typ != "OK":
                continue
            for part in payload:
                if not isinstance(part, tuple):
                    continue
                uid_m = re.search(rb"UID (\d+)", part[0])
                if not uid_m:
                    continue
                h = email.message_from_bytes(part[1])
                key = dedupe_key(h.get("Message-ID"), uid_m.group(1).decode())
                if key in known:
                    continue
                try:
                    received = email.utils.parsedate_to_datetime(h.get("Date"))
                except (TypeError, ValueError):
                    continue
                if received.tzinfo is None:
                    received = received.replace(tzinfo=timezone.utc)
                head = Confirmation(key=key, received_at=received, from_addr=_decode(h.get("From")),
                                    subject=_decode(h.get("Subject")), body="")
                if _match(jobs, head) is not None:
                    wanted.append((uid_m.group(1), head))
        for uid, head in wanted:
            typ, payload = m.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ == "OK" and payload and isinstance(payload[0], tuple):
                body, html = _parts(email.message_from_bytes(payload[0][1]))
                head.body = (body or re.sub(r"<[^>]+>", " ", html or ""))[:20000]
            out.append(head)
    finally:
        for fn in (m.close, m.logout):
            try:
                fn()
            except (imaplib.IMAP4.error, OSError):
                pass
    return out


def scan(cfg: Config, conn: sqlite3.Connection, *, days: int = 45, use_model: bool = True, fetch=None) -> list[dict]:
    """Read employer mail of the last `days`, store new outcomes. Returns the new rows."""
    jobs = applied_jobs(cfg)
    if not jobs:
        return []
    since = datetime.now(timezone.utc) - timedelta(days=days)
    known = {r[0] for r in conn.execute("SELECT msg_key FROM outcomes")}
    mails = fetch(cfg, since, jobs, known=known) if fetch else fetch_matching(cfg, since, jobs, known=known)
    new: list[dict] = []
    ambiguous: list[tuple[str, Confirmation, dict]] = []
    for m in mails:
        if m.key in known:
            continue
        job = _match(jobs, m)
        if job is None:
            continue
        kind = classify(m.subject, m.body)
        if kind == "skip":
            continue
        if kind is None:
            ambiguous.append((m.key, m, job))
            continue
        new.append(_store(conn, job, m, kind, "rule"))
    verdicts = _model_classify(cfg, [(k, m) for k, m, _ in ambiguous]) if use_model else {}
    for k, m, job in ambiguous:
        new.append(_store(conn, job, m, verdicts.get(k, "other"), "model" if k in verdicts else "rule"))
    for row in new:
        if row["kind"] in ACTION_KINDS:
            due = ""
            if row.get("due_at"):
                due = f"\nDue {datetime.fromisoformat(row['due_at']).strftime('%a %b %d, %I:%M %p')}"
            elif row.get("due_text"):
                due = f"\nDeadline: {row['due_text'][:60]}"
            notify.toast(cfg, f"{row['kind'].title()}: {row['company']}", f"{row['subject'][:120]}{due}",
                         tag=f"out{row['id']}", respect_quiet_hours=True,
                         actions=[("To-do list", notify.dashboard_url(cfg, "/#todo"))])
    return new


def _store(conn: sqlite3.Connection, job: dict, m: Confirmation, kind: str, how: str) -> dict:
    due_at = due_text = None
    if kind in ACTION_KINDS:                   # the to-do list's due date (2026-12-15)
        due, words = parse_due(f"{m.subject}\n{m.body}", m.received_at)
        due_at, due_text = (due.isoformat() if due else None), (words or "")
    cur = conn.execute("INSERT OR IGNORE INTO outcomes(job_id, company, kind, received_at, msg_key, subject, from_addr, how, ts, "
                       "due_at, due_text) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (job["id"], job["company"], kind, m.received_at.isoformat(), m.key, m.subject[:300],
                        m.from_addr[:200], how, now_iso(), due_at, due_text))
    conn.commit()
    return {"id": cur.lastrowid, "job_id": job["id"], "company": job["company"], "kind": kind, "subject": m.subject,
            "body": m.body[:3000], "due_at": due_at, "due_text": due_text}


def report(cfg: Config, conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Per cohort: applied, mails by kind, response rates, median days posting -> applied."""
    jobs = applied_jobs(cfg)
    by_job: dict[int, set[str]] = {}
    for r in conn.execute("SELECT job_id, kind FROM outcomes"):
        by_job.setdefault(int(r["job_id"]), set()).add(r["kind"])
    out: dict[str, dict[str, Any]] = {}
    for j in jobs:
        cohort = "library" if j["lane"] == "library" else ("light" if j["lane"] == "light" else "custom (full)")
        c = out.setdefault(cohort, {"applied": 0, "lags": [], **{k: 0 for k in KINDS}})
        c["applied"] += 1
        for k in by_job.get(j["id"], ()):
            if k in c:
                c[k] += 1
        posted = [d for d in (_parse(j["date_posted"]) if j["date_posted"] and len(str(j["date_posted"])) > 4 else None,
                              _parse(j["first_seen"])) if d]
        applied_at = _parse(j["applied_at"])
        if posted and applied_at:
            c["lags"].append((applied_at - min(posted)).total_seconds() / 86400)
    for c in out.values():
        lags = sorted(c.pop("lags"))
        c["median_days_to_apply"] = round(lags[len(lags) // 2], 1) if lags else None
        n = c["applied"] or 1
        c["interview_rate"] = round(100 * (c["interview"] + c["offer"]) / n, 1)
        c["assessment_rate"] = round(100 * c["assessment"] / n, 1)
        c["rejection_rate"] = round(100 * c["rejection"] / n, 1)
    return out


# ---------------------------------------------------------------- once a day

def unconfirmed_submits(conn: sqlite3.Connection, *, hours: float = 24) -> list[int]:
    """Automatic submits older than `hours` with no confirmation mail recorded (flagged once each)."""
    floor = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    rows = conn.execute("SELECT DISTINCT e.app_id FROM app_events e WHERE e.event='auto_submitted' AND e.ts < ? AND "
                        "NOT EXISTS (SELECT 1 FROM app_events c WHERE c.app_id=e.app_id AND c.event IN "
                        "('confirmation_mail','unconfirmed_24h'))", (floor,)).fetchall()
    return [int(r[0]) for r in rows]


def fetch_bodies(cfg: Config, keys: list[str]) -> dict[str, str]:
    """Subject plus body of each mail by Message-ID (read-only, BODY.PEEK). For rows stored before due dates were
    read (backfill_due)."""
    import email
    import imaplib
    from .mail import IMAP_HOST, _decode, _parts, credentials
    user, password = credentials(cfg)
    m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=60)
    out: dict[str, str] = {}
    try:
        m.login(user, password)
        m.select('"[Gmail]/All Mail"', readonly=True)
        for key in keys:
            mid = key.strip().strip("<>")
            if not mid or key.startswith("imapuid:") or '"' in mid:
                continue
            typ, data = m.uid("SEARCH", "X-GM-RAW", f'"rfc822msgid:{mid}"')
            uids = (data[0] or b"").split() if typ == "OK" and data else []
            if not uids:
                continue
            typ, payload = m.uid("FETCH", uids[-1], "(BODY.PEEK[])")
            if typ == "OK" and payload and isinstance(payload[0], tuple):
                msg = email.message_from_bytes(payload[0][1])
                body, html = _parts(msg)
                out[key] = f"{_decode(msg.get('Subject'))}\n" + (body or re.sub(r"<[^>]+>", " ", html or ""))[:20000]
    finally:
        for fn in (m.close, m.logout):
            try:
                fn()
            except (imaplib.IMAP4.error, OSError):
                pass
    return out


def backfill_due(cfg: Config, conn: sqlite3.Connection, *, days: int = 30, limit: int = 15, fetch=None) -> int:
    """Read the deadline of assessment / interview / offer rows stored before due dates existed (due_text NULL), a
    few per run. Returns the number of rows read."""
    floor = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    marks = ",".join("?" * len(ACTION_KINDS))
    rows = conn.execute(f"SELECT id, msg_key, subject, received_at FROM outcomes WHERE kind IN ({marks}) AND due_text IS NULL "
                        f"AND received_at >= ? ORDER BY received_at DESC LIMIT ?", (*ACTION_KINDS, floor, limit)).fetchall()
    if not rows:
        return 0
    try:
        texts = (fetch or fetch_bodies)(cfg, [r["msg_key"] for r in rows])
    except Exception as e:  # noqa: BLE001
        log.info("due date backfill skipped: %s", e)
        return 0
    for r in rows:
        received = _parse(r["received_at"]) or datetime.now(timezone.utc)
        due, words = parse_due(texts.get(r["msg_key"]) or r["subject"] or "", received)
        conn.execute("UPDATE outcomes SET due_at=?, due_text=? WHERE id=?",
                     (due.isoformat() if due else None, words or "", r["id"]))
    conn.commit()
    return len(rows)


SCAN_EVERY = timedelta(hours=1)
HOURLY_DAYS = 3                 # the hourly scan reads the last few days; the evening one goes back 45


def hourly_due(conn: sqlite3.Connection, now: datetime | None = None) -> bool:
    last = db.get_setting(conn, "outcomes_scan_at")
    if not last:
        return True
    try:
        return (now or datetime.now()) - datetime.fromisoformat(last) >= SCAN_EVERY
    except ValueError:
        return True


def hourly(cfg: Config, conn: sqlite3.Connection, *, now: datetime | None = None, scan_fn=None, backfill_fn=None) -> bool:
    """Every hour (2026-12-15, the home page's to-do list): the mail scan of the last few days, which stores new
    outcomes with their due dates and toasts assessments and interviews, then a few older rows' due dates."""
    now = now or datetime.now()
    if not hourly_due(conn, now):
        return False
    db.set_setting(conn, "outcomes_scan_at", now.isoformat(timespec="seconds"))
    try:
        (scan_fn or scan)(cfg, conn, days=HOURLY_DAYS)
    except Exception as e:  # noqa: BLE001
        log.warning("hourly outcome scan failed: %s", e)
    try:
        (backfill_fn or backfill_due)(cfg, conn)
    except Exception as e:  # noqa: BLE001
        log.info("due date backfill failed: %s", e)
    return True


def daily(cfg: Config, conn: sqlite3.Connection, *, hour: int = 20, now: datetime | None = None, scan_fn=None) -> bool:
    """Once a day after `hour` local time: the long outcome scan (45 days; the hourly one reads 3), the 24 h
    confirmation check, and the summary toast."""
    from . import tracker
    now = now or datetime.now()
    if now.hour < hour or db.get_setting(conn, "outcomes_daily") == now.strftime("%Y-%m-%d"):
        return False
    db.set_setting(conn, "outcomes_daily", now.strftime("%Y-%m-%d"))
    try:
        (scan_fn or scan)(cfg, conn)
    except Exception as e:  # noqa: BLE001
        log.warning("outcome scan failed: %s", e)
    for app_id in unconfirmed_submits(conn):
        db.add_event(conn, app_id, "unconfirmed_24h")
        notify.unconfirmed_toast(cfg, tracker.load(conn, app_id))
    day = now.strftime("%Y-%m-%d")
    n = lambda ev: conn.execute("SELECT COUNT(*) FROM app_events WHERE event=? AND substr(ts_local,1,10)=?", (ev, day)).fetchone()[0]
    lines = [f"Submitted {n('auto_submitted')}, held {n('needs_human')}, dry {n('auto_submit_dry')}"]
    from .questions_inbox import open_count
    if open_count(conn):
        lines.append(f"{open_count(conn)} question(s) for you on the home page")
    # mails stored today by any scan (the hourly ones store most of them)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    kinds = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM outcomes WHERE ts >= ? AND kind != 'other' "
                                              "GROUP BY kind", (midnight,))}
    if kinds:
        lines.append("New mail: " + ", ".join(f"{v} {k}" for k, v in sorted(kinds.items())))
    try:
        from .usage import week_pct
        pct = week_pct(cfg)
        if pct is not None:
            lines.append(f"Week at {pct:.0f}%")
    except Exception:  # noqa: BLE001
        pass
    notify.summary_toast(cfg, lines)
    return True
