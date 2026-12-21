"""Pre-submit check findings traced to their cause, grouped into repeat mistakes (Alex, 2026-12-16).

The checks (form_check, the after-typing answer check, final_check) catch a real mistake on about one form in four,
and the fix pass repairs the tab, not the rule, so the same mistake came back on the next job. Every finding is
already logged (`precheck_form`, `precheck_model`, `precheck_fix_done` events); this module reads them back, tags each
with a topic (what the field asks) and a producer (which part of the system wrote the value), and groups findings
that share both across two or more applications into one "repeat mistake". A repeat is fixed in the rule with tests
from its real cases; rules never change themselves. Plain bugs are fixed without asking; anything about Alex's facts
or preferences waits for his OK (status `needs_you`). Decisions live in table `repeat_fixes` (migration 0007).
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .util import read_json

CHECK_EVENTS = ("precheck_form", "precheck_model")
FIX_PURPOSES = ("precheck_fix", "chrome_lane_fix")
STATUSES = ("open", "fixed", "needs_you", "checker_wrong", "ignore")

# what the field asks, first match wins (race before hispanic: "your race if not Hispanic / Latino")
TOPICS: list[tuple[str, re.Pattern]] = [(k, re.compile(rx, re.I)) for k, rx in (
    ("account", r"password|create (an )?account|sign[ -]?in"),
    ("how_heard", r"how (did |do )?you (first )?(hear|learn|find)|hear(d)? about|referral source|\bsource\b|"
                  r"where did you (hear|find|learn)"),
    ("email", r"e-?mail"),
    ("phone", r"phone|mobile|country/region code|dialing code"),
    ("sms", r"text message|\bsms\b|texting|whatsapp"),
    ("race", r"\brace\b|ethnic"),
    ("hispanic", r"hispanic|latin[oax]"),
    ("orientation", r"orientation|lgbt|transgender"),
    ("gender", r"gender|\bsex\b|pronoun"),
    ("veteran", r"veteran|military|armed forces"),
    ("disability", r"disab"),
    ("salary", r"salary|compensation|\bpay\b|pay (range|rate)|hourly rate|\bwages?\b"),
    ("skills", r"\bskills?\b"),
    ("education_level", r"highest|level of education|education level"),
    ("gpa", r"\bgpa\b|grade point"),
    ("grad_date", r"graduat"),
    ("degree", r"degree|\bmajor\b|field of study|discipline"),
    ("school", r"school|universit|college|institution"),
    ("travel", r"travel"),
    ("sponsorship", r"sponsor|visa|work authori[sz]|authori[sz]ed to work|eligible to work|h-?1b|\bopt\b|\bcpt\b"),
    ("citizenship", r"citizen|export|\bitar\b|permanent resident"),
    ("prior_applied", r"applied|previously|former employee|worked (for|at)|employed (by|with)"),
    ("relatives", r"relative|family|related to|spouse|domestic partner"),
    ("work_history", r"employer|company|job title|position title|work experience|from date|to date|end date|"
                     r"currently work|role description|^\W*(professional |work )?experiences?\W*$|type of business"),
    ("start_date", r"\bstart|availab|when can you|notice period"),
    ("relocation", r"relocat|commut|on-?site|hybrid|in[- ]office|located|reside|live in|based in|location"),
    ("consent", r"consent|agree|acknowledg|terms|privacy|certif|attest|arbitration"),
    ("signature", r"signature|\bsign\b"),
    ("name", r"\bname\b"),
    ("address", r"address|street|\bcity\b|\bstate\b|\bzip\b|postal|county|\bapt\b|country"),
    ("links", r"linkedin|github|website|portfolio|\burl\b"),
    ("files", r"resume|\bcv\b|cover letter|transcript|upload|attach"),
    ("language", r"language|proficien|fluen"),
    ("essay", r"\bwhy\b|describe|tell us|explain|what (excites|interests|motivates)|curious|inspired"),
)]

TOPIC_WORDS = {
    "account": "account sign-up", "how_heard": "how you heard", "email": "email", "phone": "phone", "sms": "text messages",
    "race": "race", "hispanic": "Hispanic / Latino", "orientation": "orientation", "gender": "gender",
    "veteran": "veteran / military", "disability": "disability", "salary": "salary / pay", "skills": "skills",
    "education_level": "highest education", "gpa": "GPA", "grad_date": "graduation date", "degree": "degree / major",
    "school": "school", "travel": "travel", "sponsorship": "work authorization", "citizenship": "citizenship / export",
    "prior_applied": "applied or worked here before", "relatives": "relatives", "work_history": "work history",
    "start_date": "start date / availability", "relocation": "location / on-site", "consent": "consents and terms",
    "signature": "signature", "name": "name", "address": "address", "links": "links", "files": "resume / files",
    "language": "languages", "essay": "written answers", "page_error": "page errors", "other": "other",
}

PRODUCER_LABELS = {
    "rule": "Smart Apply answer rule",
    "writer": "Smart Apply answer writer (Claude)",
    "memory": "answer memory",
    "standing": "your standing answer",
    "audit": "answer check correction",
    "agent": "Smart Apply browser agent",
    "cic_draft": "Claude in Chrome, following our draft",
    "cic_own": "Claude in Chrome, its own choice",
    "page": "page error banner",
}
_SRC = {"profile": "rule", "claude": "writer", "memory": "memory", "standing": "standing", "audit": "audit"}


def _norm(x: Any) -> str:
    if isinstance(x, list):
        x = " ".join(str(v) for v in x)
    return re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()


def topic_of(field_label: str, problem: str = "") -> str:
    if re.fullmatch(r"\W*(page|error|banner|alert)s?\W*", field_label or "", re.I):
        return "page_error"
    lab = re.sub(r"^\W*voluntary self[- ]identification\W*", "", field_label or "", flags=re.I)
    for name, rx in TOPICS:
        if rx.search(lab):
            return name
    for name, rx in TOPICS:          # a generic label ("Answer", "Select One"): the problem text names the topic
        if rx.search(problem or ""):
            return name
    return "other"


@dataclass
class AppFiles:
    lane: str
    ats: str
    questions: dict[str, str] = field(default_factory=dict)       # norm label -> question id
    answers: dict[str, dict] = field(default_factory=dict)        # question id -> answer row
    report: dict[str, dict] = field(default_factory=dict)         # norm label -> fill_report row


def load_app_files(workdir: Path | str | None, lane: str, ats: str) -> AppFiles:
    out = AppFiles(lane=lane, ats=ats or "")
    if not workdir:
        return out
    wd = Path(workdir)
    qs = read_json(wd / "questions.json", []) or []
    qs = qs if isinstance(qs, list) else qs.get("questions") or []
    for q in qs:
        if isinstance(q, dict) and q.get("label"):
            out.questions[_norm(q["label"])] = q.get("id")
    ans = read_json(wd / "answers.json", {}) or {}
    for a in (ans.get("answers") if isinstance(ans, dict) else ans) or []:
        if isinstance(a, dict) and a.get("question_id"):
            out.answers[a["question_id"]] = a
    rep = read_json(wd / "fill_report.json", {}) or {}
    for r in rep.get("fields") or [] if isinstance(rep, dict) else []:
        if isinstance(r, dict):
            for k in (r.get("label"), r.get("name")):
                if k:
                    out.report.setdefault(_norm(k), r)
    return out


def _best(label: str, keys: dict[str, Any]) -> Any:
    n = _norm(label)
    if not n:
        return None
    if n in keys:
        return keys[n]
    best, score = None, 0.0
    for k, v in keys.items():
        if not k:
            continue
        s = 0.92 if (len(n) > 12 and (n in k or k in n)) else SequenceMatcher(None, n, k).ratio()
        if s > score:
            best, score = v, s
    return best if score >= 0.85 else None


def producer_of(files: AppFiles, field_label: str, value: Any) -> str:
    """Which part wrote the value: our answer rule / writer / memory / standing answer / answer-check correction, the
    site filler, the browser agent, or Claude in Chrome (following our draft, or its own choice)."""
    if re.fullmatch(r"\W*(page|error|banner|alert)s?\W*", field_label or "", re.I):
        return "page"
    qid = _best(field_label, files.questions)
    ans = files.answers.get(qid) if qid else None
    src = _SRC.get(str((ans or {}).get("source") or ""), "")
    drafted = ans is not None and ans.get("value") not in (None, "", [])
    if files.lane == "chrome":
        if drafted and _norm(ans.get("value")) and (_norm(ans.get("value")) == _norm(value)
                                                    or _norm(ans.get("value")) in _norm(value)):
            return "cic_draft"
        return "cic_own"
    if drafted and src:
        return src
    from .adapters import is_agent
    try:
        if files.ats and is_agent(files.ats):
            return "agent"
    except Exception:  # noqa: BLE001
        pass
    return f"adapter:{files.ats or 'unknown'}"


def producer_label(producer: str) -> str:
    if producer.startswith("adapter:"):
        site = producer.split(":", 1)[1]
        if site in ("", "unknown", "none"):
            return "Smart Apply filler (site not detected)"
        return f"Smart Apply {site.replace('_', ' ').title().replace('Hcm', 'HCM')} filler"
    return PRODUCER_LABELS.get(producer, producer)


def _parse_ts(ts: str) -> datetime:
    try:
        d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


@dataclass
class Finding:
    app_id: int
    company: str
    ts: str
    check: str                 # form | answer_check | model
    field: str
    value: str
    problem: str
    severity: str
    topic: str
    producer: str
    outcome: str = "pending"   # fixed_by_fix_pass | held_again | pending

    @property
    def key(self) -> str:
        return f"{self.topic}|{self.producer}"


def findings(conn: sqlite3.Connection, *, since: datetime | None = None) -> list[Finding]:
    """Every check finding since `since`, with topic, producer and what happened next."""
    since = since or datetime.now(timezone.utc) - timedelta(days=14)
    rows = conn.execute(
        "SELECT e.id, e.app_id, e.event, e.detail, e.ts, a.company, a.ats, a.workdir FROM app_events e "
        "JOIN applications a ON a.id=e.app_id WHERE e.event IN ('precheck_form','precheck_model','precheck_fix_done') "
        "ORDER BY e.id").fetchall()
    files: dict[int, AppFiles] = {}
    lanes: dict[int, str] = {}
    by_app: dict[int, list[tuple[int, str, dict, str]]] = {}
    for r in rows:
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            d = {}
        by_app.setdefault(r["app_id"], []).append((r["id"], r["event"], d, r["ts"]))
    out: list[Finding] = []
    for r in rows:
        if r["event"] not in CHECK_EVENTS or _parse_ts(r["ts"]) < since:
            continue
        d = json.loads(r["detail"] or "{}")
        probs = [p for p in d.get("problems") or [] if isinstance(p, dict)]
        if not probs:
            continue
        aid = r["app_id"]
        if aid not in files:
            from .health import lane_of
            lanes[aid] = lane_of(conn, aid)
            files[aid] = load_app_files(r["workdir"], lanes[aid], r["ats"] or "")
        check = "model" if r["event"] == "precheck_model" else ("answer_check" if d.get("check") == "audit_fill" else "form")
        later = [x for x in by_app[aid] if x[0] > r["id"]]
        for p in probs:
            fld, val = str(p.get("field") or ""), str(p.get("value") or "")
            prob = re.sub(r"^check:\s*", "", str(p.get("problem") or ""))
            f = Finding(app_id=aid, company=r["company"] or "", ts=r["ts"], check=check, field=fld, value=val,
                        problem=prob, severity=str(p.get("severity") or "wrong"), topic=topic_of(fld, prob),
                        producer=producer_of(files[aid], fld, val))
            f.outcome = _outcome(later, fld, val)
            out.append(f)
    return out


def _outcome(later: list[tuple[int, str, dict, str]], fld: str, val: str) -> str:
    """After the finding: a fix pass ran and no later check flagged the field again = fixed_by_fix_pass; a later
    check flagged the same field with the same value = held_again."""
    fixed = False
    for _id, ev, d, _ts in later:
        if ev == "precheck_fix_done":
            fixed = True
            continue
        for p in d.get("problems") or []:
            if isinstance(p, dict) and _norm(p.get("field")) == _norm(fld):
                return "held_again" if _norm(p.get("value")) == _norm(val) else "pending"
    return "fixed_by_fix_pass" if fixed else "pending"


# ------------------------------------------------------------------------------------------------ decisions

def decisions(conn: sqlite3.Connection) -> dict[str, dict]:
    try:
        return {r["group_key"]: dict(r) for r in conn.execute("SELECT * FROM repeat_fixes")}
    except sqlite3.OperationalError:
        return {}


def set_status(conn: sqlite3.Connection, key: str, status: str, *, commit: str = "", note: str = "") -> None:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute("INSERT INTO repeat_fixes(group_key, status, commit_sha, note, ts) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(group_key) DO UPDATE SET status=excluded.status, commit_sha=excluded.commit_sha, "
                 "note=excluded.note, ts=excluded.ts", (key, status, commit, note, now))
    conn.commit()


# ------------------------------------------------------------------------------------------------ repeats

def _usage_pct(cost_usd: float) -> float:
    from .rescue_ab import _usage_pct as pct
    return pct(cost_usd)


def repeats(conn: sqlite3.Connection, *, days: int = 14, min_apps: int = 2, include_closed: bool = False) -> list[dict]:
    """Findings sharing a topic and a producer on `min_apps`+ applications. A group marked fixed comes back as
    `came_back` when it shows up after the fix. Sorted: came back, open, needs you; then most applications."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    fs = findings(conn, since=since)
    dec = decisions(conn)
    groups: dict[str, list[Finding]] = {}
    for f in fs:
        groups.setdefault(f.key, []).append(f)
    out = []
    for key, items in groups.items():
        apps = sorted({f.app_id for f in items})
        d = dec.get(key) or {}
        status = d.get("status") or "open"
        fixed_at = _parse_ts(d["ts"]) if d.get("ts") else None
        after = [f for f in items if fixed_at and _parse_ts(f.ts) > fixed_at]
        if status == "fixed" and after:
            status = "came_back"
        if len(apps) < min_apps and status != "came_back":
            continue
        if not include_closed and status in ("fixed", "checker_wrong", "ignore"):
            continue
        topic, producer = key.split("|", 1)
        q = ",".join("?" * len(apps))
        cost = conn.execute(f"SELECT COALESCE(SUM(cost_usd),0) FROM costs WHERE app_id IN ({q}) AND purpose IN "
                            f"({','.join('?' * len(FIX_PURPOSES))}) AND ts>=?",
                            (*apps, *FIX_PURPOSES, since.isoformat())).fetchone()[0]
        seen, examples = set(), []
        for f in sorted(items, key=lambda f: f.ts, reverse=True):
            k = (_norm(f.field), _norm(f.value))
            if k not in seen:
                seen.add(k)
                examples.append({"app_id": f.app_id, "company": f.company, "field": f.field[:120], "value": f.value[:120],
                                 "problem": f.problem[:220], "check": f.check, "outcome": f.outcome})
        out.append({"key": key, "topic": topic, "topic_label": TOPIC_WORDS.get(topic, topic), "producer": producer,
                    "producer_label": producer_label(producer), "apps": len(apps), "app_ids": apps,
                    "findings": len(items), "companies": sorted({f.company for f in items})[:8],
                    "fixed_by_fix_pass": sum(f.outcome == "fixed_by_fix_pass" for f in items),
                    "held_again": sum(f.outcome == "held_again" for f in items),
                    "fix_usage_pct": round(_usage_pct(float(cost)), 2), "last": max(f.ts for f in items),
                    "status": status, "commit": d.get("commit_sha") or "", "note": d.get("note") or "",
                    "examples": examples[:4]})
    rank = {"came_back": 0, "open": 1, "needs_you": 2}
    out.sort(key=lambda g: (rank.get(g["status"], 3), -g["apps"], g["key"]))
    return out


# ------------------------------------------------------------------------------------------------ weekly measure

def weekly(conn: sqlite3.Connection, *, weeks: int = 4) -> list[dict]:
    """Per week (Monday start, local): forms checked, held by the checks, findings, all per 100 forms, and the usage
    of the model check and the fix passes in % of the week. Both rates should fall as repeats get fixed."""
    now = datetime.now().astimezone()
    start = (now - timedelta(days=now.weekday() + 7 * (weeks - 1))).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = conn.execute("SELECT app_id, event, detail, ts FROM app_events WHERE event IN "
                        "('precheck_form','precheck_model','needs_human') AND ts>=?",
                        (start.astimezone(timezone.utc).isoformat(),)).fetchall()
    fix = conn.execute(f"SELECT cost_usd, ts FROM costs WHERE purpose IN ({','.join('?' * len(FIX_PURPOSES))}) "
                       "AND ts>=?", (*FIX_PURPOSES, start.astimezone(timezone.utc).isoformat())).fetchall()
    out = []
    for i in range(weeks):
        a = start + timedelta(days=7 * i)
        b = a + timedelta(days=7)
        checked, held, n_find, model_cost = set(), set(), 0, 0.0
        for r in rows:
            t = _parse_ts(r["ts"]).astimezone()
            if not (a <= t < b):
                continue
            try:
                d = json.loads(r["detail"] or "{}")
            except ValueError:
                d = {}
            if r["event"] == "needs_human":
                if d.get("reason") == "precheck":
                    held.add(r["app_id"])
                continue
            if r["event"] == "precheck_model":
                checked.add(r["app_id"])
                model_cost += float(d.get("cost_usd") or 0)
            n_find += len(d.get("problems") or [])
        fix_cost = sum(float(c["cost_usd"] or 0) for c in fix if a <= _parse_ts(c["ts"]).astimezone() < b)
        n = len(checked)
        out.append({"week": a.date().isoformat(), "forms_checked": n, "held": len(held), "findings": n_find,
                    "held_per_100": round(100 * len(held) / n, 1) if n else None,
                    "findings_per_100": round(100 * n_find / n, 1) if n else None,
                    "check_usage_pct": round(_usage_pct(model_cost), 2),
                    "fix_usage_pct": round(_usage_pct(fix_cost), 2)})
    return out
