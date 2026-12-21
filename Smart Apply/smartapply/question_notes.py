"""Answers that are notes to Claude, turned into form answers (Alex, 2026-12-16: "most of the time I'm talking to
you and not actually filling out the answer to the question").

On the Questions page he often writes what he means rather than the value the form takes: "I have a green card. This
question does not apply to me." in a date box, "You choose this number" for hours per week, "Just do August 16th."
for an end date. Saved as typed, those strings would go into the form. `looks_like_note` spots them (cheap rules);
`interpret` asks one Sonnet call to turn the note into the value the box takes, a blank, or "unclear" (the card stays
open with the reason). Plain answers ("Yes", "Computing Club") never reach the model.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import date, datetime
from typing import Any

log = logging.getLogger(__name__)

# words that address me or describe the answer instead of being it
_NOTE = re.compile(
    r"\b(you|your|claude)\b|^\s*(just|use|put|pick|choose|select|go with|answer|say|write|enter|type|leave|skip|"
    r"whatever|any(thing)?|best|same as)\b|does ?n[o']t apply|not applicable to me|doesn'?t apply|does not apply|"
    r"this question|that question|i have a green card|i'?m a (green card|permanent resident)|\bas (needed|appropriate)\b|"
    r"\b(figure|decide|guess)\b|\?\s*$", re.I)


def _parses_as_date(s: str) -> bool:
    s = s.strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%Y", "%m-%d-%Y", "%B %d, %Y", "%b %d, %Y", "%B %Y", "%b %Y", "%d %B %Y"):
        try:
            datetime.strptime(s, fmt)
            return True
        except ValueError:
            continue
    return False


def looks_like_note(value: Any, qtype: str | None) -> bool:
    """Is this saved text a note to Claude rather than the form value itself?"""
    if not isinstance(value, str) or not value.strip():
        return False
    v = value.strip()
    if qtype == "date" and not _parses_as_date(v):
        return True
    if qtype == "number" and not re.fullmatch(r"\$?\s*[\d,]+(\.\d+)?\s*%?", v):
        return True
    if qtype in ("select", "radio", "multiselect"):
        return False        # option picks come from the buttons
    return bool(_NOTE.search(v))


SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["answer", "leave_blank", "unclear"]},
        "value": {"type": "string", "description": "the exact text, number, date or option to put in the box"},
        "explain": {"type": "string", "description": "one short plain sentence for Alex: what was saved and why"},
    },
    "required": ["action", "value", "explain"],
}

PROMPT = """Alex answered a job-application question on his dashboard, but he wrote a note to you (Claude) rather than
the value the form takes. Turn his note into what goes in the box, following his note exactly.

Question: {label}
Field type: {qtype}{options}
Jobs asking it: {jobs}
Today: {today}

His note: {note}

Facts about him (use only these, never invent): {facts}

Rules:
- action "answer": value is exactly what to type or pick. A date box gets MM/DD/YYYY. A number box gets digits only.
  A choice gets one option's exact text. Without a year, take the next such date that fits the internship (2027).
- action "leave_blank": he says it does not apply and the box should stay empty (a date or number box cannot take
  "N/A"; a plain text box may take "N/A" as an answer instead when the note says it does not apply).
- When he asks you to choose, pick the sensible value for a full-time student intern from the facts and the jobs
  (for hours per week: 40 for a summer or full-time internship, 20 for a part-time or school-term one).
- action "unclear" only when the note cannot be turned into a value; explain what is missing.
- No em dashes."""


def _facts(cfg: Any) -> str:
    try:
        from .profile import load_profile
        p = load_profile(cfg.profile_path)
        wa, s, d = p.work_auth, p.school, p.defaults
        return json.dumps({"work_authorization": wa.status, "needs_sponsorship": wa.sponsorship_required,
                           "school": s.name, "graduation": s.graduation, "availability": d.availability,
                           "summer_start": d.summer_start, "spring_start": d.spring_start, "fall_start": d.fall_start,
                           "full_time_availability": d.full_time_availability})
    except Exception:  # noqa: BLE001
        return "{}"


def interpret(cfg: Any, conn: sqlite3.Connection, key: str, note: str) -> dict | None:
    """{action, value, explain} for his note, or None when the model call did not run."""
    q = conn.execute("SELECT label, qtype, options FROM inbox_questions WHERE key=?", (key,)).fetchone()
    if q is None:
        return None
    opts = json.loads(q["options"] or "[]")
    jobs = [f"{r['company']}: {r['title']}" for r in conn.execute(
        "SELECT a.company, a.title FROM inbox_waiting w JOIN applications a ON a.id=w.app_id WHERE w.key=? "
        "AND w.status='open' LIMIT 6", (key,)).fetchall()]
    prompt = PROMPT.format(label=q["label"][:1500], qtype=q["qtype"] or "text",
                           options=("\nOptions: " + " | ".join(opts)) if opts else "", jobs="; ".join(jobs) or "(none)",
                           today=date.today().isoformat(), note=note[:1000], facts=_facts(cfg))
    from .claude_runner import run_claude
    work = cfg.data_dir / "question_notes"
    work.mkdir(parents=True, exist_ok=True)
    try:
        res = run_claude(cfg, prompt=prompt, cwd=work, log_path=work / "interpret.log",
                         model=str(cfg.claude.get("audit_model") or "claude-sonnet-5"), timeout_s=120, max_turns=3,
                         json_schema=SCHEMA, tools=[], permission_mode="dontAsk", setting_sources="")
    except Exception as e:  # noqa: BLE001
        log.warning("question note interpret failed: %s", e)
        return None
    out = res.structured_output if res.ok else None
    if not isinstance(out, dict) or out.get("action") not in ("answer", "leave_blank", "unclear"):
        return None
    out["value"] = str(out.get("value") or "").replace("—", ", ").strip()
    if out["action"] == "answer" and opts:
        from .answers import match_option
        picked = match_option(opts, out["value"])
        if picked is None:
            return {"action": "unclear", "value": "", "explain": f"{out['value']!r} is not one of the options."}
        out["value"] = picked
    if out["action"] == "answer" and not out["value"]:
        out["action"] = "unclear"
    with open(work / "notes.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "key": key, "note": note,
                            **out}) + "\n")
    return out
