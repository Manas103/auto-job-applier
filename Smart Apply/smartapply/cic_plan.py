"""The page plan and site notes for a Claude in Chrome session (speed test, Alex 2026-12-15).

Claude in Chrome used about 40 screenshots and 40 to 57 coordinate clicks on a long form because it found each field
and each answer as it went. The plan hands it, per page and in page order, every answer with the exact option text
to pick, so a page becomes one or two batches. Values come only from what Smart Apply already uses: answers.json
(written and checked before the session), PROFILE, the role's EXPERIENCE entries and its resume Skills.

`site_key()` picks the notes file (playbooks/cic_sites/<key>.md); `start_url()` goes straight to the form where the
site has a fixed form URL.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .paths import PLAYBOOKS_DIR

SITES_DIR = PLAYBOOKS_DIR / "cic_sites"


def site_key(ats: str | None, url: str) -> str:
    a = (ats or "").lower()
    if a in ("workday", "greenhouse", "ashby", "lever", "workable", "icims", "successfactors", "oracle"):
        return a
    u = (url or "").lower()
    host = urlparse(u).netloc
    if "myworkdayjobs" in host or ".wd" in host and "myworkday" in host:
        return "workday"
    if "icims" in u:
        return "icims"
    if "oraclecloud" in host:
        return "oracle"
    if "ultipro.com" in host or "ukg.net" in host:
        return "ultipro"
    if "successfactors" in host or re.search(r"/job/[^/]+/\d{5,}/?$", u):
        return "successfactors"
    return "other"


def site_notes(ats: str | None, url: str) -> str:
    p = SITES_DIR / f"{site_key(ats, url)}.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def start_url(ats: str | None, url: str) -> str:
    """The form's own URL where the site has a fixed one (skips the job page and its Apply click)."""
    u = (url or "").split("#")[0]
    key = site_key(ats, u)
    base = u.split("?")[0].rstrip("/")
    if key == "workday" and "/job/" in base and "/apply" not in base:
        return base + "/apply/applyManually"
    if key == "lever" and "jobs.lever.co" in base and not base.endswith("/apply"):
        return base + "/apply"
    if key == "ashby" and "jobs.ashbyhq.com" in base and not base.endswith("/application"):
        return base + "/application"
    if key == "workable" and "apply.workable.com" in base and "/j/" in base and not base.endswith("/apply"):
        return base + "/apply/"
    return u


# ---------------------------------------------------------------- plan

def _ym(v: str | None) -> str:
    """YYYY-MM -> MM/YYYY ('' for None = present)."""
    if not v:
        return ""
    m = re.match(r"(\d{4})-(\d{2})", str(v))
    return f"{m.group(2)}/{m.group(1)}" if m else str(v)


def _answer_rows(questions, packet, prefix: str | None = None) -> list[dict]:
    rows = []
    for q in questions or []:
        if prefix is not None and not str(q.id).startswith(prefix):
            continue
        if q.type == "hidden":
            continue
        a = packet.answers.get(q.id) if packet else None
        if a is None:
            val, src = None, "no answer"
        elif a.needs_human:
            val, src = None, "LEFT FOR ALEX (do not touch)" if q.required else "leave blank"
        elif a.source == "skip" or a.value in (None, "", []):
            val, src = None, "leave blank"
        else:
            val, src = a.value, a.source
        if val in ("__resume__", "__transcript__", "__cover_letter__"):
            val = {"__resume__": "(upload RESUME_FILENAME)", "__transcript__": "(upload TRANSCRIPT_FILENAME)",
                   "__cover_letter__": "(cover letter file)"}[val]
        row = {"question": q.label[:300], "type": q.type, "answer": val}
        if q.required:
            row["required"] = True
        if src in ("leave blank", "LEFT FOR ALEX (do not touch)", "no answer"):
            row["do"] = src
        if q.options and q.type in ("select", "multiselect", "boolean") and val is not None:
            vals = val if isinstance(val, list) else [val]
            exact = [o for o in q.options if any(str(v).strip().lower() == o.strip().lower() for v in vals)]
            if exact:
                row["pick_exactly"] = exact if isinstance(val, list) else exact[0]
        rows.append(row)
    return rows


def _work_rows(entries) -> list[dict]:
    return [{"company": e.company, "title": e.title, "location": e.location, "from": _ym(e.start),
             "to": _ym(e.end) or "(current: tick 'I currently work here')"} for e in entries if not e.is_project]


def workday_plan(profile, entries, skills: list[str], questions, packet) -> list[dict]:
    a, s, eeo = profile.address, profile.school, profile.eeo
    pages: list[dict] = [
        {"page": "My Information", "fill": {
            "Country/Region": a.country, "Previously worked here?": "No, unless PRIOR_APPLICATIONS shows he worked there",
            "First Name": profile.first_name, "Last Name": profile.last_name,
            "Address Line 1": a.street, **({"Address Line 2": a.street2,
                                             "If there is NO Address Line 2 box": f"Address Line 1 = {a.street} {a.street2}"}
                                            if a.street2 else {}),
            "City": a.city, "State": a.state_name, "Postal Code": a.zip,
            "County (only if asked)": a.county, "Phone Device Type": profile.phone_type or "Mobile",
            "Country Phone Code": "United States of America (+1)", "Phone Number": profile.phone_digits,
            "How Did You Hear About Us?": "best non-referral source listed (rule in section 4)"}},
        {"page": "My Experience", "fill": {
            "Work Experience rows (exactly these, one each)": _work_rows(entries),
            "Education": {"School": s.name, "Degree": s.degree_select, "Field of Study": s.major,
                          "From": s.start[:4], "To (expected)": s.graduation[:4], "Overall Result (GPA)": s.gpa},
            "Languages (only if the section is required)": "English, Native / Fluent (strongest level listed)",
            "Skills (exact matches on the list only, up to 8)": [k for k in skills if len(k) > 2 or k in ("C", "R", "Go")][:8],
            "Resume/CV": "upload RESUME_FILENAME",
            "Websites / Social URLs": [profile.linkedin, profile.github]}},
    ]
    for prefix, name in (("primaryQuestionnaire", "Application Questions"),
                         ("secondaryQuestionnaire", "Application Questions (second page)"),
                         ("supplementaryQuestionnaire", "Application Questions (third page)")):
        rows = _answer_rows(questions, packet, prefix)
        if rows:
            pages.append({"page": name, "answers": rows})
    other = [r for r in _answer_rows([q for q in questions or [] if not re.match(
        r"(primary|secondary|supplementary)Questionnaire", str(q.id))], packet)]
    if other:
        pages.append({"page": "Questions on any page (match by label)", "answers": other})
    pages += [
        {"page": "Voluntary Disclosures", "fill": {
            "Gender / Sex": eeo.gender, "Hispanic or Latino": eeo.hispanic_latino, "Race / Ethnicity": eeo.ethnicity,
            "Veteran status": eeo.veteran, "Sexual orientation (if asked)": eeo.sexual_orientation,
            "Transgender (if asked)": eeo.transgender,
            "Terms and Conditions checkbox": "tick it when present (POLICY)"},
         "note": "pick the option whose meaning matches; 'Decline' only where the value says decline"},
        {"page": "Self Identify", "fill": {"Name": profile.full_name() if callable(getattr(profile, "full_name", None))
                                           else f"{profile.first_name} {profile.last_name}",
                                           "Date": date.today().strftime("%m/%d/%Y"),
                                           "Disability status": eeo.disability}},
        {"page": "Review", "fill": "nothing: read it once, then finish (section 4)"},
    ]
    return pages


def one_page_plan(questions, packet) -> list[dict]:
    rows = _answer_rows(questions, packet)
    return [{"page": "The form (one page)", "answers": rows}] if rows else []


def build(app, profile, questions, packet) -> str:
    """The PAGE PLAN prompt block ('' when there is nothing to plan, e.g. a site with no prefetched questions)."""
    key = site_key(getattr(app, "ats", None), getattr(app, "url", ""))
    if key == "workday":
        from .intake import parse_experience_entries, resolve_role_folder, resume_skills
        try:
            role = resolve_role_folder(app.role_folder)
            entries = parse_experience_entries(role.experience_md)
            skills = resume_skills(role.realistic_tex, limit=20)
        except Exception:  # noqa: BLE001
            entries, skills = [], []
        pages = workday_plan(profile, entries, skills, questions, packet)
    else:
        pages = one_page_plan(questions, packet)
    if not pages:
        return ""
    return ("# PAGE PLAN\nEvery page in order with what goes on it. `pick_exactly` is the option text to choose; `do` "
            "says when a field stays untouched. Fill a page from this in one or two batches, then check it once.\n"
            "```json\n" + json.dumps(pages, indent=1, ensure_ascii=False, default=str) + "\n```\n")


def measure_block() -> str:
    """Measure runs only (the first job of each Claude in Chrome cell): every field read twice, before the page's own
    read, so the two ways of reading can be scored against it."""
    return ("# MEASURE (this run only)\nThis run also measures how accurate text reads and screenshots are. On EVERY "
            "page, after filling it and before Next / Continue:\n"
            "1. Read each field's current value from text only (`read_page` / `find` / `get_page_text`).\n"
            "2. Take one screenshot with `scale: 0.5` (scroll and take more only if the page is longer than the screen) "
            "and read each field's value from the image only.\n"
            "3. Then call `javascript_tool` with `SA_READ_FORM`, and its remaining parts if it has more than one (section 2), "
            "and do not change your two readings after seeing it.\n"
            "4. Append the page to `reading_check.json` in the APPLICATION FOLDER (Write the whole file each time):\n"
            "```json\n{\"pages\": [{\"index\": 0, \"page\": \"My Information\", \"url\": \"...\", \"fields\": [\n"
            "  {\"label\": \"Field label as shown\", \"kind\": \"text|dropdown|radio|checkbox|date|file|textarea\",\n"
            "   \"text\": \"value read from text, or '' if the text read did not show one\",\n"
            "   \"screenshot\": \"value read from the screenshot, or '' if not visible\"}]}]}\n```\n"
            "This costs extra turns on purpose; the rest of the playbook is unchanged.\n")
