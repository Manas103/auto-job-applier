"""Applied detection from confirmation mails (2026-11-12).

The daemon used to learn of a submit only by seeing a confirmation URL in a still-open tab, polled every 10 s. On
2026-11-11 Alex submitted 21 applications and it saw 4: Ashby never changes the URL, embedded Greenhouse forms and
some boards confirm without a /confirmation URL, and he closes each tab right after submitting. Every one of the 21
sent a confirmation mail, so the mail is the signal.

Read-only like the rest of `mail.py`: All Mail selected with `readonly=True`, every fetch `BODY.PEEK`. A mail is matched
to an open application (ready_for_review or needs_human) only when it arrived after that application's last fill
started, names its company (subject, sender or body; a Workday mail may name only the tenant in the sender address),
and, when the company has more than one open application, names one title better than the others. Anything ambiguous
is left alone and logged.
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from . import db
from .config import Config
from .log import get_logger
from .mail import IMAP_HOST, _decode, _parts, credentials, dedupe_key

log = get_logger("confirm_mail")

SEARCH = ('("thank you for applying" OR "thanks for applying" OR "thank you for your application" OR '
          '"received your application" OR "application received" OR "application submitted" OR "online submission" '
          'OR "submission received" OR "your application to" OR "application is in" OR "thank you for your interest")')
CONFIRM_RX = re.compile(r"thank(s| you)\b.{0,20}\b(for )?(applying|your application|your interest|submitting)|"
                        r"received your application|application (received|submitted|is in)|submission received|"
                        r"online submission|your application (to|for)\b", re.I)
# "Continue to apply" (Oracle, Harmonic / Mayo 2026-11-12), "Complete your job application" (BNY): not a submit
NOT_CONFIRM_RX = re.compile(r"continue to apply|complete your (job )?application|incomplete|finish your application|"
                            r"verify|verification|security code|passcode|one[- ]time|reset your password|"
                            # "Welcome to the Hyundai Talent Community!" (SuccessFactors, 2026-12-02) is a profile,
                            # not a submit: it marked an unfinished Hyundai form applied
                            r"talent (community|network|pool)|pending completion|"
                            # "Your Ametek Candidate Profile" (SuccessFactors account mail, 2026-12-15) marked an
                            # unsubmitted AMETEK form applied
                            r"candidate profile|your profile|account (has been |was )?created|new account|"
                            r"welcome to (the |our )?(careers?|candidate|talent)|"
                            r"activate your account|confirm your (email|account)|"
                            # a status mail about an earlier application ("An update on your Coinbase application",
                            # 2026-11-13: it marked the open Coinbase form applied 12 minutes after the fill)
                            r"\bupdate (on|about|regarding) your\b|status (of|update on) your|your application status|"
                            r"regarding your application", re.I)
# a rejection thanks him for applying too; it never confirms a new submit
REJECTION_RX = re.compile(r"unfortunately|not (to )?(be )?mov(e|ing) forward|decided to (pursue|move forward with) other|"
                          r"other candidates|will not be (moving|proceeding)|not been selected|position has been filled|"
                          r"no longer (under consideration|being considered)|regret to inform", re.I)
STOP = {"the", "inc", "llc", "ltd", "co", "corp", "corporation", "group", "company", "technologies", "technology",
        "tech", "digital", "capital", "financial", "systems", "solutions", "holdings", "partners", "labs", "ai", "and",
        "of", "us", "usa", "global", "international"}
TITLE_STOP = {"intern", "internship", "summer", "2026", "2027", "2028", "software", "engineer", "engineering", "the",
              "and", "for", "with", "team", "teams", "multiple", "program", "co", "op", "coop"}


@dataclass
class Confirmation:
    key: str
    received_at: datetime
    from_addr: str
    subject: str
    body: str

    @property
    def text(self) -> str:
        return _norm(f"{self.from_addr} {self.subject} {self.body[:4000]}")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


# mail services and applicant systems that send for many employers; any other sender domain is the employer itself
SENDER_HOSTS = re.compile(r"greenhouse|lever|ashby|workday|icims|smartrecruiters|successfactors|sap\.com|taleo|oracle|"
                          r"eightfold|jobvite|workable|phenom|avature|brassring|hire|ultipro|ukg|paylocity|bamboohr|"
                          r"dayforce|ceridian|recruitee|jazz|breezy|gem\.com|beamery|radancy|talent|careers|jobs|"
                          r"recruit|gmail|outlook|hotmail|sendgrid|mailgun|amazonses|mandrill|myworkday", re.I)


def _other_company_sender(name: str, from_addr: str) -> bool:
    """A mail from another employer's own domain confirms this company only when its subject names it: Waymo's "Essential Information for
    F-1 Student Applicants" (no-reply@waymo.com) marked the open Visa application applied because the body says
    "visa" (2026-12-09)."""
    m = re.search(r"@([a-z0-9.-]+)", (from_addr or "").lower())
    if not m or SENDER_HOSTS.search(m.group(1)):
        return False
    domain = re.sub(r"[^a-z0-9]", "", ".".join(m.group(1).split(".")[-3:]))
    toks = [t for t in (name or "").split() if len(t) >= 3 and t not in STOP]
    if not toks:
        return False
    return not any(t in domain for t in toks) and "".join(name.split()) not in domain


def company_matches(company: str, tenant: str | None, mail: Confirmation) -> bool:
    text = f" {mail.text} "
    # a Workday mail names its tenant in the sender: it confirms that tenant only ("Hewlett Packard" mails from hp@
    # must not confirm the HPE application, whose tenant is hpe)
    wd = re.search(r"([a-z0-9_.-]+)@myworkday\.com", mail.from_addr.lower())
    if wd and tenant:
        return wd.group(1) == tenant.lower()
    name = _norm(re.sub(r"\(.*?\)", " ", company or ""))
    if name.startswith("the "):
        name = name[4:]
    if _other_company_sender(name, mail.from_addr):
        # from a domain that is not an applicant system and not named like this company: the subject must name it
        subj = f" {_norm(mail.subject)} "
        toks = [t for t in name.split() if t not in STOP]
        return bool(name) and (f" {name} " in subj or (len(toks) >= 2 and f" {toks[0]} {toks[1]} " in subj)
                               or (bool(toks) and len(toks[0]) >= 4 and f" {toks[0]} " in subj))
    if name and f" {name} " in text:
        return True
    toks = [t for t in name.split() if t not in STOP]
    # the first two distinctive words ("new york" for The New York Times, "allen control"), or one long one
    if len(toks) >= 2 and f" {toks[0]} {toks[1]} " in text:
        return True
    # one word alone only in the sender or subject: "Match Group" matched "if your background is a match" in a
    # Geneva Trading body (replay, 2026-11-12)
    head = f" {_norm(mail.from_addr + ' ' + mail.subject)} "
    if toks and len(toks[0]) >= 4 and f" {toks[0]} " in head:
        return True
    return False


ROLE_RX = re.compile(r"\b(intern|internship|engineer|analyst|developer|scientist|co-?op|associate|researcher|fellow)\b",
                     re.I)


def title_words(title: str) -> set[str]:
    return {w for w in _norm(title).split() if len(w) >= 3 and w not in TITLE_STOP}


def title_score(title: str, mail: Confirmation) -> int:
    text = f" {mail.text} "
    return sum(1 for w in title_words(title) if f" {w} " in text)


def is_confirmation(mail: Confirmation) -> bool:
    return bool(CONFIRM_RX.search(f"{mail.subject} {mail.body[:2000]}")) and not NOT_CONFIRM_RX.search(mail.subject) \
        and not REJECTION_RX.search(f"{mail.subject} {mail.body[:3000]}")


def fetch_confirmations(cfg: Config, since: datetime, *, limit: int = 80, query: str | None = None) -> list[Confirmation]:
    user, password = credentials(cfg)
    out: list[Confirmation] = []
    m = imaplib.IMAP4_SSL(IMAP_HOST, timeout=30)
    try:
        m.login(user, password)
        m.select('"[Gmail]/All Mail"', readonly=True)
        q = f"after:{since.strftime('%Y/%m/%d')} {query or SEARCH}"
        typ, data = m.uid("SEARCH", "X-GM-RAW", '"' + q.replace('"', '\\"') + '"')
        uids = (data[0] or b"").split()[-limit:] if typ == "OK" and data else []
        for raw in uids:
            uid = raw.decode()
            typ, payload = m.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not payload or not isinstance(payload[0], tuple):
                continue
            msg = email.message_from_bytes(payload[0][1])
            try:
                received = email.utils.parsedate_to_datetime(msg.get("Date"))
            except (TypeError, ValueError):
                continue
            if received.tzinfo is None:
                received = received.replace(tzinfo=timezone.utc)
            body, _html = _parts(msg)
            out.append(Confirmation(key=dedupe_key(msg.get("Message-ID"), uid), received_at=received,
                                    from_addr=_decode(msg.get("From")), subject=_decode(msg.get("Subject")), body=body))
    finally:
        for fn in (m.close, m.logout):
            try:
                fn()
            except (imaplib.IMAP4.error, OSError):
                pass
    return out


def _fill_started(conn, app_id: int) -> datetime | None:
    """When the last fill of this application started (a confirmation must come after it)."""
    for e in reversed(db.events_for_app(conn, app_id)):
        if e.get("to_state") in ("filling", "ready_for_review"):
            try:
                return datetime.fromisoformat(e["ts"])
            except (TypeError, ValueError):
                return None
    return None


def match(open_apps: list[dict], mails: list[Confirmation]) -> list[tuple[dict, Confirmation]]:
    """Pairs (application, confirmation). Each mail confirms at most one application and each application takes the
    earliest mail that fits. `open_apps` rows carry `started` (datetime)."""
    pairs: list[tuple[dict, Confirmation]] = []
    taken: set[int] = set()
    for mail in sorted(mails, key=lambda m: m.received_at):
        if not is_confirmation(mail):
            continue
        cands = [a for a in open_apps if a["id"] not in taken and a.get("started") is not None
                 and mail.received_at > a["started"] and company_matches(a["company"], a.get("tenant"), mail)]
        if not cands:
            continue
        if len(cands) > 1:
            scored = sorted(((title_score(a["title"], mail), a) for a in cands), key=lambda x: -x[0])
            if scored[0][0] == 0 or scored[0][0] == scored[1][0]:
                log.info("confirmation %r fits %d applications equally; left alone", mail.subject[:80], len(cands))
                continue
            cands = [scored[0][1]]
        a = cands[0]
        # a subject that names a role must share a word with this application's title (GM, 2026-11-12: the "AI &
        # Hardware Analytics" confirmation was given to the open "AI/ML Engineer Intern - Mapping")
        if ROLE_RX.search(mail.subject) and title_words(a["title"]) and title_score(a["title"], mail) == 0:
            continue
        taken.add(a["id"])
        pairs.append((a, mail))         # an applied one is only recorded by check(), never marked again
    return pairs


def check(conn, cfg: Config, *, max_days: int = 10) -> list[int]:
    """Mark applied every open application a confirmation mail proves was submitted. Returns the app ids marked."""
    from . import applied
    floor = datetime.now(timezone.utc) - timedelta(days=max_days)
    open_apps = []
    for r in map(dict, db.applications_in_states(conn, ("ready_for_review", "needs_human"))):
        started = _fill_started(conn, r["id"])
        if started is not None and started > floor:
            r["started"] = started
            open_apps.append(r)
    # applications already marked applied in the window take their own confirmations, so a mail for one of them is
    # never handed to another open application at the same company
    for r in map(dict, db.applications_in_states(conn, ("applied",))):
        started = _fill_started(conn, r["id"])
        if started is not None and started > floor:
            r["started"], r["applied"] = started, True
            open_apps.append(r)
    if not open_apps:
        return []
    since = min(a["started"] for a in open_apps) - timedelta(days=1)
    try:
        mails = fetch_confirmations(cfg, since)
    except Exception as e:  # noqa: BLE001
        log.warning("confirmation mail check failed: %s", e)
        return []
    marked = []
    for app, mail in match(open_apps, mails):
        if app.get("applied"):
            # already applied (an automatic submit): record its confirmation once, for the 24 h check (outcomes.py)
            if not conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event='confirmation_mail'", (app["id"],)).fetchone():
                db.add_event(conn, app["id"], "confirmation_mail", detail={"subject": mail.subject[:200],
                                                                           "from": mail.from_addr[:120],
                                                                           "received": mail.received_at.isoformat()})
            continue
        log.info("confirmation mail for app %s (%s): %s", app["id"], app["company"], mail.subject[:100])
        db.add_event(conn, app["id"], "confirmation_mail", detail={"subject": mail.subject[:200], "from": mail.from_addr[:120],
                                                                   "received": mail.received_at.isoformat()})
        applied.mark_applied(conn, cfg, app["id"], source="confirmation_mail")
        marked.append(app["id"])
    return marked
