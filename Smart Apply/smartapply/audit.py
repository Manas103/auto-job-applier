"""Answer check (2026-11-10, toward submitting without review).

The Claude-in-Chrome comparison showed where Smart Apply's wrong answers come from: a rule matches a question's
wording and picks an option that is false for Alex ("Yes, I live locally", a GitHub URL in a password box, "He/Him"
in a name-pronunciation box). A model reading each question in context does not make those mistakes. So every
application gets two checks by one cheap model call each:

- `audit_packet`, before typing: every answer in answers.json with its options, section, help text, the question
  before it and the posting's location. A sure problem with a listed better option is corrected in the packet;
  anything else is left for Alex (required) or left blank (optional).
- `audit_fill`, after typing: the values read back from the page for fields the first check never saw (the DOM
  sweep's extra questions, everything the browser agent typed). A problem there fails the field.

Results go to `audit.json` / `audit_fill.json` in the workdir; the submit gate requires both to be clean. Identical
inputs reuse the earlier verdict, so a refill costs nothing. A check that could not run (usage brake, error) is
recorded as `not_run`, which never blocks a fill but always blocks an automatic submit.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from . import db
from .answers import (KNOCKOUT, MOOT_IDS, AnswerPacket, job_context, match_option, question_context)
from .claude_runner import run_claude
from .config import Config
from .log import app_log_path, get_logger
from .models import Answer, Application, FillReport, Question
from .paths import PLAYBOOKS_DIR
from .profile import Profile
from .util import read_json, scan_em_dashes, write_json

log = get_logger("audit")

AUDIT_SCHEMA = {
    "type": "object", "required": ["problems"],
    "properties": {"problems": {"type": "array", "items": {
        "type": "object", "required": ["question_id", "severity", "problem", "better_value"],
        "properties": {"question_id": {"type": "string"},
                       "severity": {"type": "string", "enum": ["wrong", "doubtful"]},
                       "problem": {"type": "string"},
                       "better_value": {"type": ["string", "array", "null"], "items": {"type": "string"}}}}}},
}

# verbatim identity facts: nothing to judge, and they would only cost tokens
IDENTITY = re.compile(r"^\s*((legal |preferred |full )?(first|last|middle|full|legal|preferred)?\s*name|e-?mail( address)?|"
                      r"(mobile |cell )?phone( number)?|linkedin( profile| url)?|github( url)?|website|portfolio|"
                      r"(street )?address( line \d)?|city|state|province|zip( code)?|postal code|country)\s*\*?\s*$", re.I)



def _clip(label: str, limit: int = 700) -> str:
    """A long label keeps its start and its end: the question itself is usually the last sentence (Guardian's
    1,190-character AI-tools notice ends "Would you like your resume considered ... for future opportunities?",
    which a plain [:600] cut off, 2026-11-13)."""
    label = label or ""
    return label if len(label) <= limit else label[:280] + " [...] " + label[-(limit - 287):]

def _wanted(q: Question | None, label: str) -> bool:
    if q is not None and q.type in ("file", "hidden"):
        return False
    return not IDENTITY.match(label or "")


def _profile_json(profile: Profile) -> str:
    d = profile.model_dump(mode="json")
    for k in ("transcript_path", "resume_filename"):
        d.pop(k, None)
    return json.dumps(d, indent=1, ensure_ascii=False)


def _run(cfg: Config, conn, app: Application, profile: Profile, job: dict | None, items: list[dict],
         purpose: str) -> tuple[str, list[dict], float]:
    """One model call. Returns (status, problems, cost); status is clean | problems | not_run."""
    playbook = (PLAYBOOKS_DIR / "AUDIT.md").read_text(encoding="utf-8")
    prompt = "\n".join([playbook, "\n---\n",
                        f"# JOB\n{app.company}: {app.title}\n{job_context(job, profile)}\n",
                        _requirements_block(job),
                        "# PROFILE\n```json\n" + _profile_json(profile) + "\n```\n",
                        _truth_sources(app),
                        "# ANSWERS\n```json\n" + json.dumps(items, indent=1, ensure_ascii=False) + "\n```\n",
                        "Return only the JSON object described under Output."])
    model = str(cfg.claude.get("audit_model") or "claude-sonnet-5")
    try:
        res = run_claude(cfg, prompt=prompt, cwd=app.workdir, log_path=app_log_path(cfg.logs_dir, app.id, purpose),
                         model=model, timeout_s=600, max_turns=4, json_schema=AUDIT_SCHEMA, tools=[],
                         permission_mode="dontAsk", setting_sources="")
    except Exception as e:  # noqa: BLE001
        log.warning("%s for app %s crashed: %s", purpose, app.id, e)
        return "not_run", [], 0.0
    db.record_cost(conn, app.id, purpose=purpose, model=model, cost_usd=res.cost_usd, num_turns=res.num_turns,
                   session_id=res.session_id, subtype=res.subtype, duration_s=res.duration_s)
    if not res.ok or not isinstance(res.structured_output, dict):
        log.warning("%s for app %s did not run: %s", purpose, app.id, res.subtype)
        return "not_run", [], res.cost_usd
    problems = [p for p in res.structured_output.get("problems") or [] if isinstance(p, dict)]
    return ("problems" if problems else "clean"), problems, res.cost_usd


REQ_HEAD = re.compile(r"(basic|minimum|required|preferred)\s+qualifications|qualifications|requirements"
                      r"|what you('ll| will)? (need|bring)|who you are|about you|what we('re| are) looking for", re.I)


def requirements_excerpt(job: dict | None, limit: int = 2500) -> str:
    """The posting's qualifications section (the pipeline's `jd_text`), so "after your review of the job
    description, do you meet the basic qualifications?" is judged against what the posting asks instead of being
    flagged as unknowable (NYT Backend, 2026-11-11)."""
    text = str((job or {}).get("jd_text") or "")
    if not text:
        return ""
    m = REQ_HEAD.search(text)
    start = m.start() if m else 0
    return re.sub(r"\n{3,}", "\n\n", text[start:start + limit]).strip()


def _requirements_block(job: dict | None) -> str:
    ex = requirements_excerpt(job)
    return ("# POSTING REQUIREMENTS (excerpt of the job description)\n" + ex + "\n") if ex else ""


def _truth_sources(app: Application) -> str:
    """The role's experience write-ups and reconciliation: what written answers are allowed to say. Without them
    the check called true role descriptions "invented metrics" (HPE, 2026-11-10)."""
    from . import intake
    from .answers import _read
    try:
        role = intake.resolve_role_folder(app.role_folder)
    except Exception:  # noqa: BLE001
        return _job_notes_block(app)
    exp, rec = _read(role.experience_md, 16000), _read(role.reconciliation_md, 8000)
    out = ""
    if exp:
        out += "# EXPERIENCE (write-ups prepared for this role's forms; true)\n" + exp + "\n"
    # the work rows themselves, spelled out (2026-12-16: 13 Workday forms were called "missing State University,
    # Vision Lab" because PROFILE lists it, though this role's file leaves it out on purpose; the fix pass then added a
    # row the resume does not have)
    try:
        rows = [e for e in intake.parse_experience_entries(role.experience_md) if not e.is_project and e.company]
    except Exception:  # noqa: BLE001
        rows = []
    if rows:
        out += ("# WORK ROWS (employment / work-experience rows this application should have, from the file above; a "
                "PROFILE job not listed here is left out on purpose and is never missing; projects are never rows)\n"
                + "\n".join(f"- {e.company} | {e.title}" for e in rows) + "\n")
    if rec:
        out += "# RECONCILIATION (claims removed or reduced from the resume)\n" + rec + "\n"
    # the uploaded resume's Skills section (Simons Video, 2026-12-02: a Workday skill "C" listed there was called
    # unsupported because only the write-ups were shown)
    try:
        skills = intake.resume_skills(role.realistic_tex, limit=60)
    except Exception:  # noqa: BLE001
        skills = []
    if skills:
        out += "# RESUME SKILLS (the Skills section of the resume uploaded with this application; true)\n" + ", ".join(skills) + "\n"
    # answers Alex gave on his Questions page (2026-12-02): true for him
    try:
        from . import db
        from .config import load_config
        from .questions_inbox import standing_answers_text
        text = standing_answers_text(db.connect(load_config().db_path))
    except Exception:  # noqa: BLE001
        text = ""
    if text:
        out += "# STANDING ANSWERS (Alex answered these himself; true)\n" + text + "\n"
    return out + _job_notes_block(app)


def _job_notes_block(app: Application) -> str:
    """Alex's decisions for this one application (agent.JOB_NOTES): what he chose is never a wrong answer."""
    try:
        from .adapters.agent import JOB_NOTES
        text = (Path(app.workdir) / JOB_NOTES).read_text(encoding="utf-8").strip()
    except (OSError, TypeError, ImportError):
        return ""
    return ("# ALEX_NOTES (Alex decided these for this application himself; true, never a problem)\n" + text[:3000]
            + "\n") if text else ""


def _digest(items: list[dict], profile: Profile, job: dict | None) -> str:
    # the playbook is part of the key: a rule change re-checks instead of reusing an old verdict
    blob = json.dumps([items, profile.model_dump(mode="json"), job_context(job, profile), requirements_excerpt(job),
                       (PLAYBOOKS_DIR / "AUDIT.md").read_text(encoding="utf-8")], sort_keys=True,
                      ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def _cached(path, digest: str) -> dict | None:
    prev = read_json(path, None)
    if isinstance(prev, dict) and prev.get("digest") == digest and prev.get("status") in ("clean", "fixed", "flagged"):
        return prev
    return None


# ---------------------------------------------------------------- before typing

def packet_items(questions: list[Question], packet: AnswerPacket) -> list[dict]:
    ctx = question_context(questions, questions, packet.answers)
    items = []
    for q in questions:
        a = packet.answers.get(q.id)
        if a is None or a.needs_human or a.value in (None, "", []) or not _wanted(q, q.label):
            continue
        if isinstance(a.value, str) and a.value.startswith("__"):     # __resume__, __transcript__ markers
            continue
        it: dict[str, Any] = {"id": q.id, "label": _clip(q.label), "type": q.type, "required": q.required,
                              "value": a.value, "source": a.source}
        if q.options:
            it["options"] = q.options[:60]
        it.update(ctx.get(q.id, {}))
        items.append(it)
    return items


_NOT_A_PROBLEM = __import__("re").compile(r"not (actually )?a (real )?problem|dummy|placeholder[^.]*ignore", __import__("re").I)


def _not_a_problem(p: dict) -> bool:
    """Graco (2026-12-02): the check returned "Dummy placeholder - not actually a problem, ignore" for a correct
    sponsorship No, and that alone held the form. A problem whose own text says it is none is dropped."""
    return bool(_NOT_A_PROBLEM.search(str(p.get("problem", ""))))


def apply_problems(problems: list[dict], questions: list[Question], packet: AnswerPacket,
                   profile: Profile) -> tuple[list[dict], list[dict]]:
    """Correct what can be corrected, leave the rest for Alex. Returns (fixed, flagged)."""
    by_id = {q.id: q for q in questions}
    fixed: list[dict] = []
    flagged: list[dict] = []
    for p in problems:
        if _not_a_problem(p):
            continue
        qid = str(p.get("question_id", ""))
        q = by_id.get(qid)
        if q is None or qid not in packet.answers:
            continue
        old = packet.answers[qid].value
        better = p.get("better_value")
        new: Any = None
        knock_ok = not KNOCKOUT.search(q.label) or bool(profile.policy.knockouts_from_profile)
        if p.get("severity") == "wrong" and better not in (None, "", []) and knock_ok:
            if q.type in ("select", "multiselect") and q.options:
                vals = better if isinstance(better, list) else [better]
                picked = [match_option(q.options, v) for v in vals]
                if all(x is not None for x in picked):
                    new = picked if q.type == "multiselect" else picked[0]
            elif q.type in ("text", "textarea", "number") and isinstance(better, str) and not scan_em_dashes(better):
                new = better.strip()
        rec = {"question_id": qid, "label": q.label[:200], "was": old, "problem": str(p.get("problem", ""))[:300]}
        if new not in (None, "", []) and new != old:
            packet.answers[qid] = Answer(qid, new, "audit", confidence=0.8)
            fixed.append({**rec, "now": new})
        elif q.required:
            packet.answers[qid] = Answer(qid, None, "needs_human", needs_human=f"check: {rec['problem']}", confidence=0.0)
            flagged.append(rec)
        else:
            packet.answers[qid] = Answer(qid, None, "skip", needs_human=None, confidence=0.0)
            flagged.append({**rec, "now": "(left blank: optional)"})
    return fixed, flagged


def audit_packet(cfg: Config, conn, app: Application, profile: Profile, questions: list[Question],
                 packet: AnswerPacket, job: dict | None = None, *, use_claude: bool = True) -> dict:
    """Check the drafted answers before typing; corrects `packet` in place and rewrites answers.json."""
    path = app.workdir / "audit.json"
    items = packet_items(questions, packet)
    digest = _digest(items, profile, job)
    if not items:
        result = {"status": "clean", "digest": digest, "items": 0, "fixed": [], "flagged": [], "cost_usd": 0.0}
        write_json(path, result)
        return result
    prev = _cached(path, digest)
    if prev is not None:
        problems, cost, status = prev.get("problems") or [], 0.0, "cached"
    elif not use_claude:
        result = {"status": "not_run", "digest": digest, "items": len(items), "reason": "claude disabled"}
        write_json(path, result)
        return result
    else:
        status, problems, cost = _run(cfg, conn, app, profile, job, items, "audit")
        if status == "not_run":
            result = {"status": "not_run", "digest": digest, "items": len(items), "cost_usd": cost}
            write_json(path, result)
            return result
    fixed, flagged = apply_problems(problems, questions, packet, profile)
    # same rule as answers.build_packet (MOOT_IDS: resume_text and the like are never asked; DoorDash and NYT ended
    # [YOU] with "left for you:" empty because this list counted Resume/CV's paste-in box, 2026-11-10)
    packet.unanswered_required = [q.id for q in questions if q.required and q.type != "hidden" and q.id not in MOOT_IDS
                                  and (q.id not in packet.answers or packet.answers[q.id].needs_human)
                                  and not q.extra.get("dom_optional")]
    write_json(app.answers_path, packet.to_dict())
    result = {"status": "flagged" if flagged else ("fixed" if fixed else "clean"), "digest": digest,
              "items": len(items), "problems": problems, "fixed": fixed, "flagged": flagged,
              "cost_usd": cost, "reused": status == "cached"}
    write_json(path, result)
    if fixed or flagged:
        log.info("audit app %s: %d corrected, %d left for Alex", app.id, len(fixed), len(flagged))
    return result


# ---------------------------------------------------------------- after typing

def fill_items(report: FillReport, packet: AnswerPacket | None) -> list[dict]:
    """Filled fields the first check did not see: no packet answer, or a page value different from the answer."""
    def norm(v: Any) -> str:
        if isinstance(v, (list, tuple)):
            v = "; ".join(str(x) for x in v)
        return re.sub(r"[^a-z0-9]+", " ", str(v or "").lower()).strip()

    answers = packet.answers if packet else {}
    items = []
    for f in report.fields:
        if f.status != "filled" or f.observed in (None, "", []) or not _wanted(None, f.label):
            continue
        if f.name in ("resume", "cover_letter", "transcript") or re.search(r"\.(pdf|docx?)$", str(f.observed), re.I):
            continue
        # the browser agent records element descriptors ("<input type=radio #najz6> 'false'"), not questions: the
        # check cannot judge those and flagged every one as doubtful (CWAN, Q2, Valon, 2026-11-10); the agent read
        # the question in context when it answered
        if re.match(r"\s*<\w+", f.label or f.name or ""):
            continue
        a = answers.get(f.name)
        if a is not None and a.value not in (None, "", []) and norm(a.value) and \
                (norm(a.value) == norm(f.observed) or norm(a.value) in norm(f.observed)):
            continue
        items.append({"id": f"{f.page}|{f.name}", "label": _clip(f.label or f.name), "value": f.observed,
                      "source": "page", "section": f.page})
    return items


def audit_fill(cfg: Config, conn, app: Application, profile: Profile, report: FillReport,
               packet: AnswerPacket | None, job: dict | None = None) -> dict:
    """Check what reached the page and was never checked; a problem fails its field (and the fill)."""
    path = app.workdir / "audit_fill.json"
    items = fill_items(report, packet)
    digest = _digest(items, profile, job)
    if not items:
        result = {"status": "clean", "digest": digest, "items": 0, "flagged": []}
        write_json(path, result)
        return result
    prev = _cached(path, digest)
    if prev is not None:
        problems = prev.get("problems") or []
        cost = 0.0
    else:
        status, problems, cost = _run(cfg, conn, app, profile, job, items, "audit_fill")
        if status == "not_run":
            result = {"status": "not_run", "digest": digest, "items": len(items), "cost_usd": cost}
            write_json(path, result)
            return result
    flagged = []
    by_id = {f"{f.page}|{f.name}": f for f in report.fields}
    for p in problems:
        if _not_a_problem(p):
            continue
        f = by_id.get(str(p.get("question_id", "")))
        if f is None:
            continue
        f.status, f.note = "failed", f"check: {str(p.get('problem', ''))[:200]}"
        flagged.append({"field": f.name, "label": f.label[:200], "value": f.observed, "problem": p.get("problem")})
    if flagged and report.status == "ready_for_review":
        report.status, report.reason = "needs_human", "unanswered_required"
        report.notes.append("answer check: " + "; ".join(x["label"][:60] for x in flagged[:4]))
    result = {"status": "flagged" if flagged else "clean", "digest": digest, "items": len(items),
              "problems": problems, "flagged": flagged, "cost_usd": cost}
    write_json(path, result)
    return result
