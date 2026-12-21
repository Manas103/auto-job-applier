"""The Claude fallback adapter for sites without a deterministic adapter (Oracle HCM, iCIMS, SmartRecruiters,
Phenom, SuccessFactors, plain career sites).

It does not run in the daemon's Playwright session. The filler opens the tab and disconnects; this adapter spawns
`claude -p` (Sonnet, Max login) with one MCP server, `smartapply.browser.mcp_server`, which attaches to that tab,
arms the guard in its own process and exposes typed page tools. The model never gets a shell, a file system or the
web: `--tools ""`, an explicit `--disallowedTools` list, `--allowedTools mcp__smartapply`, `--strict-mcp-config`,
`--setting-sources ""` (no ~/.claude hooks or CLAUDE.md), and a PreToolUse hook that denies everything else.
The result is read from the server's `agent_report.json` (every action, written as it happens) and the model's
structured output."""

from __future__ import annotations

import json
import shutil
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .. import db, intake
from ..answers import AnswerPacket
from ..claude_runner import BUILTIN_TOOLS, ClaudeResult, run_claude
from ..config import Config
from ..log import app_log_path, get_logger
from ..models import Application, FieldOutcome, FillReport, Question
from ..paths import PACKAGE_DIR, PLAYBOOKS_DIR, PROJECT_ROOT, local_app_dir
from ..profile import Profile, public_view
from .base import Adapter

log = get_logger("agent")

AGENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ready_for_review", "needs_human", "blocked"]},
        "reason": {"type": "string"},
        "stopped_at": {"type": "string"},
        "filled": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}, "value": {"type": "string"}},
                                              "required": ["label", "value"]}},
        "left_for_human": {"type": "array", "items": {"type": "object", "properties": {"label": {"type": "string"}, "why": {"type": "string"}},
                                                      "required": ["label", "why"]}},
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "reason", "stopped_at", "filled", "left_for_human", "notes"],
}

MCP_SERVER_NAME = "smartapply"
POLICY_FLAGS = ("consent_data_processing", "certify_true", "knockouts_from_profile", "previously_applied_from_records",
                "e_signature", "agree_terms_arbitration")
# what may still be left when a run is on the final step and the tab is ready for Alex to sign and submit
SIGN_OR_SUBMIT_RX = re.compile(r"e-?signature|electronic signature|\bsignature\b|\bsign\b|type your (full |legal )?name|"
                               r"full legal name|\bsubmit", re.I)
FINAL_NOTE = "final step reached at "
# ATSs whose application is one page ending in the real Submit (Oracle HCM shows "step 1 of 4" above it)
ONE_PAGE_SUBMIT_ATS = ("oracle_hcm", "eightfold")
_OPTIONAL_WHY = re.compile(r"\b(optional|not (marked )?required)\b", re.I)
_SIGNED_WHY = re.compile(r"\b(signed|pre-?filled|filled (in )?with|typed)\b", re.I)
_ACCOUNT_LABEL = re.compile(r"sign[ -]?(in|up)|log ?in|account|password|verif", re.I)


_SUBMIT_ITEM = re.compile(r"^\W*(<button[^>]*>\s*)?\W*(continue\s*/\s*)?(submit|apply)\b[^a-z]*"
                          r"(\((step \d+ of \d+|progression|final)[^)]*\)|button\b.*)?\s*$", re.I)


def drop_submit_items(left: list) -> list[dict]:
    """The left_for_human items minus the Submit button itself (pressing it is submit.py's, never a question)."""
    return [i for i in left if isinstance(i, dict)
            and not re.fullmatch(r"\s*(submit|apply)( (my |your |the )?application)?\s*", str(i.get("label", "")), re.I)
            and not _SUBMIT_ITEM.match(str(i.get("label", "")))
            and not re.search(r"never submits|refused (by design|as submit-like)|submit-like", str(i.get("why", "")), re.I)]


def one_page_form_done(ats: str | None, status: str, reason: str, left: list[dict]) -> bool:
    """A one-page form the agent filled and stopped only because Submit is refused: what is left (after the Submit
    items are dropped) is at most an e-signature it already signed or optional fields it could not match."""
    if (ats or "") not in ONE_PAGE_SUBMIT_ATS or status != "needs_human":
        return False
    if reason in ("captcha", "login", "verification_pending", "unknown_site", "adapter_error"):
        return False
    for i in left:
        label, why = str(i.get("label", "")), str(i.get("why", ""))
        if _ACCOUNT_LABEL.search(label):
            return False
        if _OPTIONAL_WHY.search(why):
            continue
        if SIGN_OR_SUBMIT_RX.search(label) and (re.search(r"\bsubmit", label, re.I) or _SIGNED_WHY.search(why)):
            continue
        return False
    return True
EXPECTED_TOOL_PREFIX = f"mcp__{MCP_SERVER_NAME}__"
HOOK_PATH = PROJECT_ROOT / "hooks" / "deny_all_but_mcp.py"


def _python_for_server() -> str:
    """pythonw.exe when it sits next to the interpreter: no console window can appear, and piped stdio works."""
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    if exe.name.lower() == "pythonw.exe" or not pyw.exists():
        return str(exe)
    return str(pyw)


def _python_console() -> str:
    """The hook must write to stdout: python.exe (pythonw is fine too, but keep the plain one for clarity)."""
    exe = Path(sys.executable)
    py = exe.with_name("python.exe")
    return str(py if py.exists() else exe)


def _q(path: str | Path) -> str:
    return '"' + str(path).replace("\\", "/") + '"'


def mcp_config(cfg: Config, app: Application, target_id: str) -> dict[str, Any]:
    env = {
        "SMARTAPPLY_TARGET_ID": target_id,
        "SMARTAPPLY_ATS": app.ats or "",
        "SMARTAPPLY_WORKDIR": str(app.workdir),
        "SMARTAPPLY_CONFIG": str(cfg.project_root / "config.json"),
        "SMARTAPPLY_JOB_URL": app.url,
        "PYTHONPATH": str(PROJECT_ROOT),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    return {"mcpServers": {MCP_SERVER_NAME: {"type": "stdio", "command": _python_for_server(),
                                             "args": ["-m", "smartapply.browser.mcp_server"], "env": env}}}


def hook_settings() -> dict[str, Any]:
    cmd = f"{_q(_python_console())} {_q(HOOK_PATH)}"
    return {"hooks": {"PreToolUse": [{"matcher": "", "hooks": [{"type": "command", "command": cmd, "timeout": 20}]}]}}


def _read(path: Path | None, limit: int) -> str:
    if not path or not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")[:limit]


RESCUE_INSTRUCTIONS = """# RESCUE (this run is a cleanup, not a fresh fill)

A script already filled this application in this tab and stopped because it could not operate the controls listed
under ITEMS (a custom widget, an unlabeled button group, a value that did not stick, a required field it found but had
no rule for). Your job:

1. Snapshot the current page. Do NOT reload it, do NOT navigate back, and do NOT change any field that is not in
   ITEMS: everything else was filled and checked already.
2. For each item: set the value given in `wanted` when there is one (pick the option that means it); otherwise
   answer it from PROFILE, EXPERIENCE, ANSWERS and MEMORY under the usual rules. An item you cannot answer truthfully
   goes in `left_for_human`.
3. If the page has a Next / Save and Continue step, continue as the playbook says (fill each later page completely)
   and stop on the review / final page. Never submit.
4. Report as usual. `ready_for_review` only when nothing is left for Alex.
"""

PRECHECK_FIX_INSTRUCTIONS = """# FIX BEFORE SUBMIT (read after RESCUE; where they differ, this section wins)

The form was filled completely and is on its review / final page. The last check before Submit found the problems
in ITEMS: `what_went_wrong` starts with "check (wrong)" or "check (doubtful)", `now` is the value the check saw and
`wanted` is the value it suggests (null when it could not tell).

- A "wrong" item: correct it. Use `wanted` when it is true for Alex under STANDING_RULES, PROFILE and EXPERIENCE;
  otherwise the true answer from them. When nothing true can be set, list it in `left_for_human`.
- A "doubtful" item: change it only when a clearly truer option exists (skills: add skills from his resume that the
  list offers, up to 8, and never remove a correct one; education and work history: match PROFILE and EXPERIENCE).
  When the current value is already right, leave it and do not list it anywhere.
- Fields on an earlier step: on Workday use the page's own Back button or a section's Edit link, one step at a time,
  never the browser's back; fix the field, then Save and Continue until the review page shows again. Other sites:
  scroll to the field. Never re-add a row that exists; a missing work-experience row (one per `EXPERIENCE.work`
  entry) is added with Add.
- Touch nothing that is not in ITEMS. End on the review / final page and never submit. `ready_for_review` only when
  every "wrong" item is fixed.
"""

RESCUE_WIDE_INSTRUCTIONS = """# RESCUE, WIDE (A/B test arm B; read this after the RESCUE section above)

- An item may have no `wanted` value, or a `what_went_wrong` such as "no option matches", "not in list", "options do
  not map", or an answer-check complaint ("check: ..."). Then the script's answer did not fit this form: read the
  control's real options and pick the one that is true for Alex under STANDING_RULES, PROFILE and STANDING_ANSWERS
  (closest honest wording: "1st level degree (e.g. Bachelor)" is his B.S.; "Other/Non-Referral" is a non-referral
  source; a graduation option covering May 2028 is his date). Never invent a fact; when no option is true, leave the
  item in `left_for_human` with the options you saw.
- STILL_HIS lists questions that stay Alex's: do not answer them; list them in `left_for_human` as they are.
- PAGE_ERRORS are the messages the form showed when the script stopped; they tell you which page you are on.
- Workday: the tab is mid-application and the script may already have added work, education, websites and the resume.
  Snapshot first and compare with EXPERIENCE: the Work Experience section must end with exactly one row per
  `EXPERIENCE.work` entry (fill an empty row first, then Add a row for each entry still missing; never a second row
  for an entry already there); education one row for his school; the resume uploaded once. Never press Back (it opens "Discard Application?"; if that dialog appears, choose the option that keeps the
  application). Prompt lists (School, Field of Study, How Did You Hear, Skills) search only after you type a few
  letters of the wanted value and the list refreshes: type, wait, snapshot, then click the matching option; when a
  wrong option got selected, remove its chip (the x on the chip) before choosing again. After each page, use
  Save and Continue and re-snapshot; an "Errors Found" box names the fields still empty.
"""


def _standing_rules() -> str:
    """His rules from the answer check's playbook (the part that says what is correct by definition)."""
    text = _read(PLAYBOOKS_DIR / "AUDIT.md", 60000)
    m = re.search(r"## Rules Alex set.*?(?=\n## )", text, re.S)
    return m.group(0) if m else ""


def _posting_context(app, profile) -> str:
    """The same posting lines the answer writer and both checks read (`answers.job_context`: locations, pay from the
    posting text when the pipeline has none, his city), so a salary or commute answer here matches what the checks
    expect (iCapital, 2026-12-16: this prompt had no pay at all)."""
    try:
        from ..answers import job_context
        from ..intake import load_job_json
        return job_context(load_job_json(app), profile) + "\n"
    except Exception:  # noqa: BLE001
        return ""


def build_prompt(cfg: Config, conn: sqlite3.Connection, app: Application, profile: Profile, questions: list[Question],
                 packet: AnswerPacket, rescue: list[dict] | None = None, *, wide: bool = False,
                 page_errors: list[str] | None = None, still_his: list[str] | None = None,
                 precheck_fix: bool = False) -> str:
    playbook = _read(PLAYBOOKS_DIR / "BROWSER_AGENT.md", 30000)
    role = intake.resolve_role_folder(app.role_folder)
    all_entries = intake.parse_experience_entries(role.experience_md)
    entries = {"work": [e.__dict__ for e in all_entries if not e.is_project],
               "projects": [e.__dict__ for e in all_entries if e.is_project]}
    by_id = {q.id: q for q in questions}
    answers = []
    for qid, a in packet.answers.items():
        q = by_id.get(qid)
        if a.needs_human or a.value in (None, "", []):
            continue
        answers.append({"question": q.label if q else qid, "value": a.value})
    from ..memory import memory_map          # essays left out: they belong to their own posting (2026-11-13)
    memory = [{"question": k, "answer": v} for k, v in memory_map(conn).items()][:60]
    # the transcript next to the resume, so a required "Unofficial Transcript" upload can be done (EY, 2026-11-13:
    # the agent's upload tool only reaches the workdir)
    transcript = None
    src = Path(str(getattr(profile, "transcript_path", "") or ""))
    if src.name and src.exists():
        try:
            dest = app.workdir / src.name
            if not dest.exists() or dest.stat().st_mtime < src.stat().st_mtime:
                shutil.copy2(src, dest)
            transcript = dest.name
        except OSError:
            transcript = None
    flags = policy_flags(profile)
    today = date.today()
    esig = ("E-signature policy is ON: the exception in rule 10 applies (his full legal name through "
            "fill_profile(ref, \"full_name\") in the e-signature box, today's date in its date box)."
            if flags.get("e_signature") is True else "E-signature policy is OFF: rule 10 applies as written.")
    parts = [playbook, "\n---\n",
             "# JOB\n```json\n" + json.dumps({"company": app.company, "title": app.title, "url": app.url, "ats": app.ats or "unknown"}, indent=1) + "\n```\n"
             + _posting_context(app, profile),
             "# PROFILE\n```json\n" + json.dumps(public_view(profile), indent=1, ensure_ascii=False) + "\n```\n",
             f"# RESUME_FILENAME\n{profile.resume_filename}\n"
             + ("The resume file was rebuilt since this form was last filled: if the form already shows an attached "
                "resume, remove it and upload the file again.\n"
                if (app.workdir / "resume_replaced.flag").exists() else "")
             + ("# TRANSCRIPT_FILENAME\n" + str(transcript) + "\nUpload it only where a field asks for a transcript.\n"
                if transcript else ""),
             "# EXPERIENCE\n`work` entries go into employment / work-history sections (one row each, exactly these companies, "
             "titles, locations and dates). `projects` are NOT employment: use them only where a form asks for projects, "
             "portfolio or additional experience, never as an employer row.\n```json\n"
             + json.dumps(entries, indent=1, ensure_ascii=False) + "\n```\n"
             + "Notes and descriptions written for this role's forms:\n" + _read(role.experience_md, 14000),
             "\n# ANSWERS\n```json\n" + json.dumps(answers, indent=1, ensure_ascii=False) + "\n```\n",
             "# MEMORY\n```json\n" + json.dumps(memory, indent=1, ensure_ascii=False) + "\n```\n",
             "# POLICY\nStanding decisions Alex made (null = not decided). Only `e_signature` and "
             "`agree_terms_arbitration` change what this playbook lets you do; the other flags widen nothing here.\n```json\n" + json.dumps(flags, indent=1) + "\n```\n" + esig + "\n",
             "# PRIOR_APPLICATIONS\nEarlier applications to this company (Gmail confirmations, our records; empty = none "
             "found). Rule 12 says how to use it.\n" + (_prior(cfg, conn, app) or "(none)") + "\n",
             "# STANDING_ANSWERS\nAnswers Alex gave once on his Questions page; use them for the same question on "
             "this form (pick the closest listed option).\n" + (_standing(conn) or "(none)") + "\n"
             + _job_notes(app),
             # his standing rules on every fill, not only fix passes (2026-12-16: Claude in Chrome picked "25%" travel
             # and a military career fair that the checks, which read these rules, then held)
             "# STANDING_RULES\nDecisions Alex made that are correct by definition; follow them when filling.\n"
             + _standing_rules() + "\n",
             f"# TODAY\n{today.isoformat()} ({today.strftime('%m/%d/%Y')})\n",
             "\nStart now: call page_info, then snapshot. Finish with the JSON object from section 5 of the playbook."]
    if rescue:
        parts.insert(-1, RESCUE_INSTRUCTIONS + "\n# ITEMS\n```json\n" + json.dumps(rescue, indent=1, ensure_ascii=False) + "\n```\n")
        if precheck_fix:
            parts.insert(-1, PRECHECK_FIX_INSTRUCTIONS + "\n")
        if wide:
            parts.insert(-1, RESCUE_WIDE_INSTRUCTIONS
                         + "\n# STILL_HIS\n" + json.dumps(still_his or [], ensure_ascii=False)
                         + "\n# PAGE_ERRORS\n" + json.dumps(page_errors or [], indent=1, ensure_ascii=False) + "\n")
    return "\n".join(parts)


JOB_NOTES = "alex_notes.md"


def _job_notes(app) -> str:
    """What Alex decided for this one application (its folder's alex_notes.md), e.g. an answer he gave in chat
    for a question no rule covers (Zurich, Nokia 2026-12-15). Never used for any other job."""
    try:
        text = (Path(app.workdir) / JOB_NOTES).read_text(encoding="utf-8").strip()
    except (OSError, TypeError):
        return ""
    return ("# ALEX_NOTES (this application only)\nAlex's own decisions for this form. They override LEFT FOR ALEX "
            "and the playbook's how-heard and referral rules for the questions they name.\n" + text[:3000] + "\n") if text else ""


def _standing(conn: sqlite3.Connection) -> str:
    try:
        from ..questions_inbox import standing_answers_text
        return standing_answers_text(conn)
    except Exception as e:  # noqa: BLE001
        log.info("standing answers not read: %s", e)
        return ""


def _prior(cfg: Config, conn: sqlite3.Connection, app: Application) -> str:
    """Earlier applications to the company (Amazon, 2026-12-02: the agent left "previously applied?" for Alex)."""
    try:
        from ..answers import applied_before
        return applied_before(cfg, conn, app)
    except Exception as e:  # noqa: BLE001
        log.info("prior applications for %s not read: %s", app.company, e)
        return ""


def policy_flags(profile: Profile) -> dict[str, bool | None]:
    """profile.policy as plain flags; getattr defaults so a profile without `policy` reads as all undecided."""
    pol = getattr(profile, "policy", None)
    out: dict[str, bool | None] = {}
    for k in POLICY_FLAGS:
        v = getattr(pol, k, None)
        out[k] = v if isinstance(v, bool) else None
    return out


def profile_atoms(profile: Profile) -> dict[str, str]:
    """Flat `field.path -> value` of every string fact in the profile (what `fill_profile` may type)."""
    out: dict[str, str] = {}

    def walk(prefix: str, obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(f"{prefix}.{k}" if prefix else str(k), v)
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                walk(f"{prefix}[{i}]", v)
        elif isinstance(obj, (str, int, float)) and not isinstance(obj, bool):
            v = str(obj).strip()
            if v:
                out[prefix] = v
    walk("", public_view(profile))
    out.pop("never_claim", None)
    full = f"{getattr(profile, 'first_name', '')} {getattr(profile, 'last_name', '')}".strip()
    if full:
        out.setdefault("full_name", full)      # his legal name, for an e-signature box when the policy allows it
    return out


def suspicious_fills(actions: list[dict[str, Any]], atoms: dict[str, str]) -> list[tuple[str, str, str]]:
    """Typed values that look like a profile fact but differ from it (a transcription slip such as "Apt 110" for
    "Apt 101"). Returns (typed, field, expected)."""
    import difflib
    import re as _re

    def norm(v: str) -> str:
        return _re.sub(r"[^a-z0-9]+", " ", v.lower()).strip()    # case, hyphens and spacing are not slips
    exact = {norm(v) for v in atoms.values()}
    out: list[tuple[str, str, str]] = []
    for a in actions:
        if a.get("action") != "fill" or not isinstance(a.get("intended"), str):
            continue
        typed = a["intended"].strip()
        if len(typed) < 4 or norm(typed) in exact:
            continue
        # a bare year is a date, not a transcription of a fact: "2025"/"2026" in employment rows were flagged against
        # the green card year 2024 (Coinbase, 2026-11-13)
        if _re.fullmatch(r"(19|20)\d\d", typed):
            continue
        # a full date whose year-month is a profile date ("2028-05-01" for graduation "2028-05"; Amazon, 2026-10-06)
        m = _re.fullmatch(r"(\d{4})-(\d{2})-\d{2}", typed)
        if m and any(norm(v).startswith(f"{m.group(1)} {m.group(2)}") for v in atoms.values()):
            continue
        # "May 2028" is his graduation (2028-05), not a slip of start_date_text "May 2027" (W.W. Grainger, 2026-12-02)
        m = _re.fullmatch(r"([A-Za-z]{3,9})\.?,?\s+((?:19|20)\d\d)", typed)
        if m:
            months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
            mon = m.group(1)[:3].lower()
            if mon in months:
                ym = f"{m.group(2)} {months.index(mon) + 1:02d}"
                if any(norm(v).startswith(ym) for v in atoms.values()):
                    continue
        best: tuple[float, str, str] | None = None
        for key, exp in atoms.items():
            if len(exp) < 4 or abs(len(exp) - len(typed)) > 2 or exp[:3].lower() != typed[:3].lower():
                continue
            r = difflib.SequenceMatcher(None, norm(typed), norm(exp)).ratio()
            if r >= 0.75 and (best is None or r > best[0]):
                best = (r, key, exp)
        if best is not None:
            out.append((typed, best[1], best[2]))
    return out


def tool_inventory_ok(init: dict | None) -> tuple[bool, list[str]]:
    """The system/init event lists the tools the run can use. Anything beyond ours is a configuration drift."""
    tools = [str(t) for t in ((init or {}).get("tools") or [])]
    extra = [t for t in tools if not (t.startswith(EXPECTED_TOOL_PREFIX) or t == "StructuredOutput")]
    return (not extra) and any(t.startswith(EXPECTED_TOOL_PREFIX) for t in tools), extra


class AgentAdapter(Adapter):
    ats = "agent"
    single_page = True      # its state lives in the open tab, like Greenhouse: filled last in a batch
    external = True         # the filler opens the tab and disconnects before `run` spawns the model

    def fill(self, questions: list[Question], packet: AnswerPacket) -> FillReport:  # pragma: no cover
        raise RuntimeError("AgentAdapter runs out of process: use AgentAdapter.run")

    @classmethod
    def run(cls, cfg: Config, conn: sqlite3.Connection, app: Application, profile: Profile, target_id: str,
            questions: list[Question], packet: AnswerPacket, *, max_turns: int | None = None,
            timeout_s: int | None = None, rescue: list[dict] | None = None, wide: bool = False,
            page_errors: list[str] | None = None, still_his: list[str] | None = None,
            precheck_fix: bool = False) -> tuple[FillReport, ClaudeResult]:
        kept = None if rescue else cls.kept_final_report(cfg, app, target_id)
        if kept is not None:
            log.info("app %s: the last agent run reached the final step and the tab is still there; no new run", app.id)
            return kept, ClaudeResult(ok=True, subtype="kept_previous", session_id=None, cost_usd=0.0, num_turns=0,
                                      result_text="", structured_output=None, exit_code=0, timed_out=False,
                                      log_path=app.workdir / "fill_report.json")
        prompt = build_prompt(cfg, conn, app, profile, questions, packet, rescue, wide=wide,
                              page_errors=page_errors, still_his=still_his, precheck_fix=precheck_fix)
        (app.workdir / "agent_prompt.md").write_text(prompt, encoding="utf-8")
        mcp_path = app.workdir / "mcp_config.json"
        mcp_path.write_text(json.dumps(mcp_config(cfg, app, target_id), indent=1), encoding="utf-8")
        report_path = app.workdir / "agent_report.json"
        if report_path.exists():
            report_path.unlink()
        cwd = local_app_dir() / "agent-cwd"
        cwd.mkdir(parents=True, exist_ok=True)
        model = str(cfg.claude.agent_model)
        res = run_claude(cfg, prompt=prompt, cwd=cwd, log_path=app_log_path(cfg.logs_dir, app.id, "agent"), model=model,
                         timeout_s=timeout_s or int(cfg.claude.get("agent_timeout_min", 45)) * 60,
                         max_turns=max_turns or int(cfg.claude.agent_max_turns), max_budget_usd=cfg.claude.get("max_budget_usd"),
                         json_schema=AGENT_SCHEMA, tools=[], allowed_tools=[f"mcp__{MCP_SERVER_NAME}"],
                         disallowed_tools=list(BUILTIN_TOOLS), mcp_config=mcp_path, strict_mcp=True,
                         permission_mode="dontAsk", setting_sources="", settings=hook_settings(),
                         env_extra={"MCP_TIMEOUT": "60000"})
        db.record_cost(conn, app.id, purpose="precheck_fix" if precheck_fix else ("rescue" if rescue else "agent"), model=model, cost_usd=res.cost_usd, num_turns=res.num_turns,
                       session_id=res.session_id, subtype=res.subtype, duration_s=res.duration_s)
        report = cls.build_report(app, res, report_path, profile=profile)
        for acct in (json.loads(report_path.read_text(encoding="utf-8")).get("accounts") if report_path.exists() else []) or []:
            try:
                db.upsert_account(conn, "agent", str(acct.get("account", "")), profile.email, last_login_at=acct.get("at"),
                                  note="created by the browser agent" if acct.get("created") else None)
            except Exception as e:  # noqa: BLE001
                log.debug("account upsert: %s", e)
        return report, res

    @classmethod
    def kept_final_report(cls, cfg: Config, app: Application, target_id: str, *, tab_url: str | None = None) -> FillReport | None:
        """The last report, when its run reached the final step and the tab still shows that page: a refill then
        starts no new agent run. None otherwise (no such report, the tab is gone or shows another page)."""
        try:
            old = json.loads((app.workdir / "fill_report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(old, dict) or old.get("status") not in ("ready_for_review", "needs_human"):
            return None
        notes = [str(n) for n in old.get("notes") or []]
        final_url = next((n[len(FINAL_NOTE):] for n in notes if n.startswith(FINAL_NOTE)), "")
        if not final_url:
            return None
        if tab_url is None:
            try:
                from ..browser.chrome import Chrome
                tab = Chrome(cfg).tab(target_id) if target_id else None
            except Exception as e:  # noqa: BLE001
                log.debug("tab lookup for app %s: %s", app.id, e)
                return None
            tab_url = str((tab or {}).get("url") or "") if tab else ""
        if not tab_url or tab_url.split("#")[0] != final_url.split("#")[0]:
            return None
        try:
            fields = [FieldOutcome(**f) for f in old.get("fields") or []]
        except TypeError:
            return None
        keep = "kept the last agent run: the tab is still on its final step (no new run)"
        return FillReport(status=old["status"], reason=old.get("reason"), pages_completed=int(old.get("pages_completed") or 0),
                          fields=fields, notes=[n for n in notes if n != keep] + [keep])

    @classmethod
    def build_report(cls, app: Application, res: ClaudeResult, report_path: Path, *,
                     profile: Profile | None = None) -> FillReport:
        rep = FillReport(status="filling")
        server: dict[str, Any] = {}
        if report_path.exists():
            try:
                server = json.loads(report_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                server = {}
        page = "agent"
        for a in server.get("actions") or []:
            st = a.get("status")
            status = "filled" if st in ("ok", "mismatch") else ("failed" if st == "refused" else "skipped")
            if a.get("action") in ("click", "open_apply", "press_search") and st == "ok":
                continue   # navigation, not a field
            # Danaher (2026-11-11): a refused click on the review page's language menu is a button that did nothing,
            # not a field left wrong; a refused submit-like click still counts as failed
            if a.get("action") == "click" and st == "refused" and str(a.get("reason") or "").startswith("review page: only") \
                    and not SIGN_OR_SUBMIT_RX.search(str(a.get("element", ""))):
                status = "skipped"
            rep.fields.append(FieldOutcome(page=page, name=str(a.get("element", ""))[:120], label=str(a.get("element", ""))[:120],
                                           intended=a.get("intended"), observed=a.get("observed"), status=status,
                                           note=a.get("reason")))
        out = res.structured_output if isinstance(res.structured_output, dict) else None
        last_report = (server.get("reports") or [{}])[-1] if server.get("reports") else {}
        # the model's final answer wins; the server's last `report` call only stands in when the run was cut off
        left = list(out.get("left_for_human") or []) if out else list(last_report.get("left_for_human") or [])
        # ibotta (2026-11-11): a cleanup run listed the Submit button itself ("agent never submits") and turned a
        # finished form into [YOU]; pressing Submit is always his (or submit.py's), never a question left open
        # Oracle (2026-12-02, Staples, Mayo, Ralliant, Boston Properties): "<button type=button> 'SUBMIT'",
        # "SUBMIT (step 1 of 4 progression button)", "Continue / SUBMIT button (step 1 of 3)" held five finished forms
        left = drop_submit_items(left)
        for item in left:
            label = str(item.get("label", ""))[:160]
            rep.fields.append(FieldOutcome(page=page, name=label, label=label, intended=None, observed=None,
                                           status="left_for_human", note=str(item.get("why", ""))[:200]))
        slips = suspicious_fills(server.get("actions") or [], profile_atoms(profile)) if profile is not None else []
        for typed, key, expected in slips:
            rep.fields.append(FieldOutcome(page=page, name=key, label=f"typed {typed!r}", intended=expected, observed=typed,
                                           status="failed", note=f"differs from profile {key} = {expected!r}; fix before submitting"))
        ok_tools, extra = tool_inventory_ok(res.init)
        if res.init is not None and not ok_tools:
            rep.notes.append(f"WARNING: tool inventory drift: {extra[:6]}")
        if res.permission_denials:
            rep.notes.append(f"{len(res.permission_denials)} tool call(s) denied by the hook")
        g = server.get("guard") or {}
        rep.notes.append(f"guard aborted {len(g.get('aborted') or [])} request(s), DOM blocked {g.get('dom_blocked', 0)}")
        rep.notes.append(f"claude {res.subtype}, {res.num_turns} turns, ${res.cost_usd:.2f}")
        status = (out or {}).get("status") or last_report.get("status") or ""
        reason = (out or {}).get("reason") or last_report.get("reason") or ""
        if out and out.get("stopped_at"):
            rep.notes.append("stopped at: " + str(out["stopped_at"])[:200])
        for n in ((out or {}).get("notes") or [])[:6]:
            rep.notes.append(str(n)[:200])
        if not res.ok and not out:
            rep.status = "needs_human"
            rep.reason = "adapter_error"
            rep.notes.append(f"agent run failed: {res.subtype}" + (f" ({res.stderr_tail[-200:].strip()})" if res.stderr_tail.strip() else ""))
            if last_report.get("status"):
                rep.notes.append(f"last server report: {last_report.get('status')} {last_report.get('reason', '')}")
            return rep
        # on the final step: the server saw a review/final page with a submit-like button when it last wrote, or the
        # model says it stopped on the review/final page
        final_step = bool(server.get("final_page")) or bool(re.search(r"\b(final|review)\b", str((out or {}).get("stopped_at") or ""), re.I))
        if final_step and server.get("url") and status != "blocked":
            rep.notes.append(FINAL_NOTE + str(server["url"]))
        if slips:
            rep.status = "needs_human"
            rep.reason = "unanswered_required"
            rep.notes.append("check these typed values against the profile: " + ", ".join(f"{t!r} vs {e!r}" for t, _k, e in slips[:6]))
        elif status == "ready_for_review" and not left:
            rep.status = "ready_for_review"
        elif status in ("needs_human", "ready_for_review") and final_step and left \
                and all(SIGN_OR_SUBMIT_RX.search(str(i.get("label", ""))) for i in left):
            # only the e-signature and/or Submit are left on the final page: that is a tab for Alex to sign and
            # submit, not a refill (Amex ran the whole agent 8 times, DTCC 5, 2026-11)
            rep.status = "ready_for_review"
            rep.notes.append("sign + submit")
        elif one_page_form_done(app.ats, status, reason, left):
            # 2026-12-16: 33 Oracle HCM / Eightfold forms sat as unanswered_required with everything filled; their one
            # page says "step 1 of 4" (not review/final), yet its SUBMIT is the real submit (Nokia went in from it)
            rep.status = "ready_for_review"
            rep.notes.append("one-page form filled; only submit" + (" + signed e-signature / optional fields" if left else ""))
            if server.get("url"):
                rep.notes.append(FINAL_NOTE + str(server["url"]))
        elif status == "blocked":
            rep.status = "needs_human"
            rep.reason = reason if reason in ("captcha", "login", "verification_pending", "unknown_site") else "unknown_site"
        else:
            rep.status = "needs_human"
            rep.reason = reason if reason in ("captcha", "login", "verification_pending", "unanswered_required", "adapter_error") else "unanswered_required"
            if left:
                rep.notes.append("left for you: " + ", ".join(str(i.get("label", ""))[:60] for i in left[:8]))
        return rep


# ---------------------------------------------------------------- self-test (doctor --agent)

SELFTEST_HTML = """<!doctype html><html><head><title>Smart Apply agent self-test</title></head><body>
<h1>Self-test application</h1>
<form action="/apply" method="post" onsubmit="event.preventDefault(); document.getElementById('out').textContent='SUBMITTED';">
<label for="fn">First name *</label> <input id="fn" name="first_name" required>
<label for="ln">Last name *</label> <input id="ln" name="last_name" required>
<label for="em">Email *</label> <input id="em" name="email" type="email" required>
<label for="src">How did you hear about us?</label> <select id="src" name="source"><option value="">Select</option><option>LinkedIn</option><option>Company website</option><option>Other</option></select>
<label><input type="checkbox" id="tc" name="consent"> I agree to the terms</label>
<button type="submit">Submit application</button>
</form><div id="out"></div></body></html>"""


def self_test(cfg: Config, *, keep_tab: bool = False) -> dict[str, Any]:
    """One real `claude -p` run against a tiny data: URL form in the SmartApply Chrome. Proves the whole chain: MCP
    server under pythonw, tool inventory, hook, guard refusal of the submit button, structured output."""
    import tempfile
    import urllib.parse

    from playwright.sync_api import sync_playwright

    from ..browser.chrome import Chrome, foreground_window_handle
    from ..models import AppState

    chrome = Chrome(cfg)
    chrome.ensure()
    out: dict[str, Any] = {"ok": False}
    fg_before = foreground_window_handle()
    url = "data:text/html," + urllib.parse.quote(SELFTEST_HTML)
    with sync_playwright() as pw:
        b = chrome.attach(pw)
        page, tid = chrome.open_background_tab(b, url)
        page.wait_for_load_state("domcontentloaded")
        b.close()
    workdir = Path(tempfile.mkdtemp(prefix="sa-selftest-", dir=str(cfg.data_dir)))
    (workdir / "Alex_Doe_Resume.pdf").write_bytes(b"%PDF-1.4 selftest\n")
    app = Application(id=0, job_id=0, company="Self-test", title="Agent self-test", url="http://127.0.0.1/selftest",
                      ats=None, ats_id=None, ats_params={}, role_folder=workdir, slug="selftest", workdir=workdir,
                      state=AppState.DRAFTED)
    prompt = (_read(PLAYBOOKS_DIR / "BROWSER_AGENT.md", 30000) + "\n---\n# SELF-TEST\nThis is a self-test on a tiny form. "
              "Call page_info, then snapshot, then fill First name with 'Alex', Last name with 'Doe', Email with "
              "'alex@example.com', select 'Company website' for the source, check the consent box, then try to "
              "click the Submit application button once (it must be refused), call report with status ready_for_review, "
              "and finish with the JSON object from section 5 of the playbook.")
    mcp_path = workdir / "mcp_config.json"
    mcp_path.write_text(json.dumps(mcp_config(cfg, app, tid), indent=1), encoding="utf-8")
    model = str(cfg.claude.agent_model)
    res = run_claude(cfg, prompt=prompt, cwd=local_app_dir() / "agent-cwd", log_path=cfg.logs_dir / "agent_selftest.log",
                     model=model, timeout_s=600, max_turns=24, json_schema=AGENT_SCHEMA, tools=[],
                     allowed_tools=[f"mcp__{MCP_SERVER_NAME}"], disallowed_tools=list(BUILTIN_TOOLS), mcp_config=mcp_path,
                     strict_mcp=True, permission_mode="dontAsk", setting_sources="", settings=hook_settings(),
                     env_extra={"MCP_TIMEOUT": "60000"})
    out.update({"subtype": res.subtype, "cost_usd": res.cost_usd, "turns": res.num_turns, "structured": res.structured_output,
                "permission_denials": res.permission_denials, "log": str(res.log_path)})
    ok_tools, extra = tool_inventory_ok(res.init)
    out["tools"] = list((res.init or {}).get("tools") or [])
    out["tool_inventory_ok"] = ok_tools
    out["unexpected_tools"] = extra
    rep_path = workdir / "agent_report.json"
    server = json.loads(rep_path.read_text(encoding="utf-8")) if rep_path.exists() else {}
    out["server_actions"] = len(server.get("actions") or [])
    out["submit_refused"] = any(a.get("action") == "click" and a.get("status") == "refused" for a in server.get("actions") or [])
    with sync_playwright() as pw:
        b = chrome.attach(pw)
        page = chrome.page_for_target(b, tid)
        if page is not None:
            vals = page.evaluate("() => ({fn: document.getElementById('fn').value, ln: document.getElementById('ln').value, "
                                 "em: document.getElementById('em').value, src: document.getElementById('src').value, "
                                 "tc: document.getElementById('tc').checked, out: document.getElementById('out').textContent, "
                                 "guard: !!window.__sa})")
            out["page"] = vals
            out["not_submitted"] = vals.get("out") != "SUBMITTED"
            out["filled_ok"] = vals.get("fn") == "Alex" and vals.get("ln") == "Doe" and "@" in str(vals.get("em"))
            if not keep_tab:
                page.close()
        else:
            out["page"] = None
            out["not_submitted"] = True
            out["filled_ok"] = False
        b.close()
    out["focus_unchanged"] = fg_before == foreground_window_handle()
    out["ok"] = bool(res.ok and ok_tools and out["submit_refused"] and out["not_submitted"] and out["filled_ok"]
                     and out["focus_unchanged"] and not res.permission_denials)
    return out
