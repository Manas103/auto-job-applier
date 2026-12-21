"""Gmail over IMAP, read-only, for the mails an application flow needs: account verification links (Workday,
Eightfold), PINs (Oracle), post-submit security codes (Greenhouse) and confirmations.

Copied in shape from Archon v2's mail.py. Read-only is enforced, not promised: the mailbox is selected with
`readonly=True` and every fetch uses `BODY.PEEK`, which never sets the \\Seen flag. Nothing here appends, flags,
deletes or sends. Credentials are Archon's `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD` read from its `.env` at call time,
never copied anywhere.

Two passes on purpose: headers first for everything since `days` ago, then the body only for messages the caller's
`want(from, subject)` predicate accepts, so polling for one verification mail does not download the whole inbox.
"""

from __future__ import annotations

import email
import email.utils
import html as html_mod
import imaplib
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.header import decode_header, make_header
from typing import Callable

from dotenv import dotenv_values

from .config import Config
from .log import get_logger

log = get_logger("mail")

IMAP_HOST = "imap.gmail.com"
MAX_BODY_CHARS = 20000
HEADERS = "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT DATE)])"


@dataclass(frozen=True)
class RawMail:
    uid: str                     # Message-ID when present, else "imapuid:<uid>" (sequence numbers are never used)
    imap_uid: str
    from_addr: str
    subject: str
    received_at: datetime
    body: str = ""               # text/plain (or tag-stripped HTML)
    html: str = ""               # raw text/html part, for links whose text form is missing
    links: list[str] = field(default_factory=list)


class MailNotConfigured(Exception):
    pass


# ---------------------------------------------------------------- credentials

def credentials(cfg: Config) -> tuple[str, str]:
    env = dotenv_values(cfg.archon_env_path) if cfg.archon_env_path.exists() else {}
    user = (env.get("GMAIL_ADDRESS") or "").strip()
    # Google shows App Passwords in four spaced groups; IMAP LOGIN rejects the spaces.
    password = (env.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not user or not password:
        raise MailNotConfigured(f"GMAIL_ADDRESS / GMAIL_APP_PASSWORD missing in {cfg.archon_env_path}")
    return user, password


# ---------------------------------------------------------------- parsing

def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except (UnicodeDecodeError, LookupError, ValueError):
        return value


def _parts(msg: email.message.Message) -> tuple[str, str]:
    plain: list[str] = []
    htmls: list[str] = []
    walker = msg.walk() if msg.is_multipart() else [msg]
    for part in walker:
        ctype = part.get_content_type()
        if "attachment" in str(part.get("Content-Disposition", "")):
            continue
        if ctype not in ("text/plain", "text/html"):
            continue
        try:
            payload = part.get_payload(decode=True)
            text = payload.decode(part.get_content_charset() or "utf-8", "replace") if payload is not None else str(part.get_payload())
        except (AttributeError, LookupError, ValueError):
            continue
        (plain if ctype == "text/plain" else htmls).append(text)
    html = "\n".join(htmls)
    if plain:
        text = "\n".join(plain)
    else:
        text = html_mod.unescape(re.sub(r"<[^>]+>", " ", html))
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", re.sub(r"[ \t]{2,}", " ", text)).strip()
    return text[:MAX_BODY_CHARS], html[:MAX_BODY_CHARS * 4]


_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_HREF_RE = re.compile(r"href\s*=\s*[\"']([^\"']+)[\"']", re.I)


def extract_links(text: str, html: str = "") -> list[str]:
    out: list[str] = []
    for m in _HREF_RE.finditer(html or ""):
        u = html_mod.unescape(m.group(1)).strip()
        if u.startswith("http") and u not in out:
            out.append(u)
    for m in _URL_RE.finditer(text or ""):
        u = html_mod.unescape(m.group(0)).rstrip(".,;:")
        if u not in out:
            out.append(u)
    return out


def dedupe_key(message_id: str | None, imap_uid: str) -> str:
    mid = (message_id or "").strip()
    return mid if mid else f"imapuid:{imap_uid}"


# ---------------------------------------------------------------- IMAP

def fetch_recent(cfg: Config, *, days: int = 2, limit: int = 60, mailbox: str = "INBOX",
                 want: Callable[[str, str], bool] | None = None) -> list[RawMail]:
    """Headers for everything since `days` ago (newest `limit`); bodies only where `want(from, subject)` is true."""
    user, password = credentials(cfg)
    since = (date.today() - timedelta(days=days)).strftime("%d-%b-%Y")
    out: list[RawMail] = []
    conn = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        conn.login(user, password)
        conn.select(mailbox, readonly=True)
        typ, data = conn.uid("SEARCH", None, f"(SINCE {since})")
        if typ != "OK":
            return []
        uids = (data[0] or b"").split()[-limit:]
        for raw_uid in uids:
            uid = raw_uid.decode()
            typ, payload = conn.uid("FETCH", uid, HEADERS)
            if typ != "OK" or not payload or not isinstance(payload[0], tuple):
                continue
            head = email.message_from_bytes(payload[0][1])
            from_addr = _decode(head.get("From"))
            subject = _decode(head.get("Subject"))
            try:
                received = email.utils.parsedate_to_datetime(head.get("Date"))
            except (TypeError, ValueError):
                received = datetime.now().astimezone()
            if received.tzinfo is None:
                received = received.astimezone()
            body = html = ""
            links: list[str] = []
            if want is None or want(from_addr, subject):
                typ, payload = conn.uid("FETCH", uid, "(BODY.PEEK[])")
                if typ == "OK" and payload and isinstance(payload[0], tuple):
                    body, html = _parts(email.message_from_bytes(payload[0][1]))
                    links = extract_links(body, html)
            out.append(RawMail(uid=dedupe_key(head.get("Message-ID"), uid), imap_uid=uid, from_addr=from_addr,
                               subject=subject, received_at=received, body=body, html=html, links=links))
    finally:
        for fn in (conn.close, conn.logout):
            try:
                fn()
            except (imaplib.IMAP4.error, OSError):
                pass
    return out


def wait_for(cfg: Config, *, sender: str | re.Pattern | None = None, subject: str | re.Pattern | None = None,
             since: datetime | None = None, timeout_s: float | None = None, poll_s: float | None = None,
             body_match: Callable[[RawMail], bool] | None = None,
             fetch: Callable[..., list[RawMail]] | None = None) -> RawMail | None:
    """Poll until a mail matching sender/subject (regex or substring, case-insensitive) that arrived after `since`
    exists; returns the newest one with its body and links, or None on timeout."""
    timeout_s = float(cfg.mail.wait_timeout_s if timeout_s is None else timeout_s)
    poll_s = float(cfg.mail.poll_s if poll_s is None else poll_s)
    fetch = fetch or fetch_recent
    since = since or (datetime.now().astimezone() - timedelta(minutes=10))

    def _rx(x):
        if x is None:
            return None
        return x if isinstance(x, re.Pattern) else re.compile(re.escape(x), re.I)

    s_rx, j_rx = _rx(sender), _rx(subject)

    def want(from_addr: str, subj: str) -> bool:
        return (s_rx is None or bool(s_rx.search(from_addr))) and (j_rx is None or bool(j_rx.search(subj)))

    deadline = time.time() + timeout_s
    while True:
        try:
            mails = fetch(cfg, days=int(cfg.mail.days), limit=int(cfg.mail.limit), want=want)
        except MailNotConfigured:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("mail poll failed: %s", e)
            mails = []
        hits = [m for m in mails if want(m.from_addr, m.subject) and m.received_at >= since - timedelta(minutes=2)
                and (body_match is None or body_match(m))]
        if hits:
            hits.sort(key=lambda m: m.received_at)
            return hits[-1]
        if time.time() >= deadline:
            return None
        time.sleep(min(poll_s, max(0.0, deadline - time.time())))


def pick_link(mail: RawMail, *patterns: str | re.Pattern) -> str | None:
    """First link matching any pattern (regex or substring), in the mail's link order."""
    for p in patterns:
        rx = p if isinstance(p, re.Pattern) else re.compile(re.escape(p), re.I)
        for u in mail.links:
            if rx.search(u):
                return u
    return None


# ---------------------------------------------------------------- earlier applications (2026-11-10)

_CONFIRM_CACHE: dict[str, list[str]] = {}


def application_confirmations(cfg: Config, company: str, *, since: str = "2024/06/01") -> list[str]:
    """Subjects (with dates) of application confirmations from `company` in All Mail: Alex's rule (2026-11-10) is
    that Gmail shows every application he has sent; no confirmation means he has not applied there. Read-only
    (SEARCH plus BODY.PEEK headers). Cached per company for the life of the process."""
    import imaplib
    from email.header import decode_header, make_header
    key = (company or "").strip().lower()
    if not key:
        return []
    if key in _CONFIRM_CACHE:
        return _CONFIRM_CACHE[key]
    user, password = credentials(cfg)
    q = (f'"{company}" after:{since} ("thank you for applying" OR "received your application" OR "application received" '
         f'OR "application submitted" OR "thanks for applying" OR "online submission" OR "submission received" OR "your application to" OR "applying to") '
         f'-subject:"security code" -subject:"verification code"')
    out: list[str] = []
    m = imaplib.IMAP4_SSL("imap.gmail.com", timeout=20)
    try:
        m.login(user, password)
        m.select('"[Gmail]/All Mail"', readonly=True)
        typ, data = m.uid("SEARCH", "X-GM-RAW", '"' + q.replace('"', '\\"') + '"')
        uids = data[0].split()[-8:] if typ == "OK" and data and data[0] else []
        for u in uids:
            t, d = m.uid("FETCH", u, "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])")
            if t != "OK" or not d or not isinstance(d[0], tuple):
                continue
            msg = email.message_from_bytes(d[0][1])
            subj = str(make_header(decode_header(msg.get("Subject", ""))))
            if not re.search(r"appl|received|thank|submission", subj, re.I) or not re.search(re.escape(company.split()[0]), subj + " " + q, re.I):
                continue
            out.append(f"{str(msg.get('Date', ''))[:16]}: {subj[:120]}")
    finally:
        try:
            m.logout()
        except Exception:  # noqa: BLE001
            pass
    _CONFIRM_CACHE[key] = out
    return out


# ---------------------------------------------------------------- post-submit codes (apply-on-release, 2026-12-02)

CODE_MAIL = re.compile(r"\b(security|verification|confirmation|one[- ]time|access)\s+code\b|\bpasscode\b|"
                       r"\bverify your (email|application)\b|\bcode to (verify|complete|submit)", re.I)
_CODE_WORD = re.compile(r"\b(?:code|passcode|pin)\b", re.I)


def _looks_like_code(tok: str) -> bool:
    if tok.isdigit():
        return 4 <= len(tok) <= 8
    has_digit, has_alpha = any(c.isdigit() for c in tok), any(c.isalpha() for c in tok)
    if has_digit and has_alpha:
        return 4 <= len(tok) <= 10
    # all letters: only a code when it is not a word (all caps, or mixed case inside like "XkPqLmTr")
    return len(tok) in (6, 8) and (tok.isupper() or (not tok.islower() and not tok.istitle()))


def extract_code(text: str) -> str | None:
    """The one-time code in a verification mail: the first code-shaped token within 160 characters after "code",
    "passcode" or "PIN" (Greenhouse security codes are 8 letters and digits), else a lone 4-8 digit number. Only
    read here, never typed."""
    text = text or ""
    for m in _CODE_WORD.finditer(text):
        for tok in re.findall(r"\b[A-Za-z0-9]{4,10}\b", text[m.end(): m.end() + 160]):
            if _looks_like_code(tok):
                return tok
    nums = re.findall(r"(?<![\d-])\d{4,8}(?![\d-])", text)
    return nums[0] if len(set(nums)) == 1 else None


def find_code(cfg: Config, company: str, *, since: datetime, timeout_s: float = 180, poll_s: float = 10,
              fetch: Callable[..., list[RawMail]] | None = None) -> tuple[str, RawMail] | None:
    """Wait for the code mail an application sent after Submit (arrived after `since`, mentions a code, and names
    the company in the sender, subject or body). Returns (code, mail) or None."""
    words = [w for w in re.findall(r"[a-z0-9]+", (company or "").lower()) if len(w) > 2 and w not in {"inc", "llc", "the"}]

    def names_company(m: RawMail) -> bool:
        hay = f"{m.from_addr}\n{m.subject}\n{m.body[:3000]}".lower()
        return not words or any(w in hay for w in words)

    mail = wait_for(cfg, since=since, timeout_s=timeout_s, poll_s=poll_s, fetch=fetch,
                    body_match=lambda m: bool(CODE_MAIL.search(f"{m.subject}\n{m.body[:3000]}")) and names_company(m))
    if mail is None:
        return None
    code = extract_code(f"{mail.subject}\n{mail.body}")
    return (code, mail) if code else None
