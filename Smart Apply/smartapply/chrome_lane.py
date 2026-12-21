"""The Claude in Chrome lane (Alex, 2026-12-02, apply-on-release).

Lever's hCaptcha rejects submits from the SmartApply (debug-port) browser, Workable answers "Something went wrong",
and SmartRecruiters / iCIMS show bot walls. Claude in Chrome in Alex's own Chrome passes them (Protective and
Tinder x2, 2026-11-13, submitted by him and confirmed by mail). So for those ATSs:

1. prepare: questions read over HTTP where a prefetcher exists (Lever), answers drafted and checked by the same
   answer writer and answer check as every other fill (answers.json, audit.json);
2. fill: one `claude -p --chrome` session (Sonnet) in his own Chrome (config `chrome_lane.device_id`), fenced by
   hooks/chrome_lane_guard.py, fills the form and stops before Submit, then writes `chrome_snapshot.json` (fields
   and page text) and labels its tab "[SA-<app id>] <company>";
3. check: the same gate (lane "chrome") and the same two prechecks as a SmartApply submit: form_check (exact facts)
   and final_check (one model pass; text only here, since no screenshots can be taken of his browser from outside);
4. submit (mode "live"): the SAME session is resumed (a Claude in Chrome tab belongs to the session that opened it)
   and allowed exactly one click, on the submit button it named; it reports what the page shows afterwards.
   Confirmed -> applied + toast. A CAPTCHA or an email code -> presence.py brings that Chrome window up while he is
   at the computer (the code on his clipboard). Anything else -> held for him with a toast.

Mode "dry" stops after step 3 with the tab left on the filled form. Off unless `release.chrome_lane` is on.
"""

from __future__ import annotations

import ctypes
import json
import re
import sqlite3
import sys
import time
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any

from . import applied, db, form_check, notify, presence, tracker
from .claude_runner import run_claude
from .config import Config
from .log import get_logger
from .models import AppState
from .paths import PLAYBOOKS_DIR, PROJECT_ROOT
from .profile import Profile
from .util import read_json, write_json

log = get_logger("chrome_lane")

# max_turns_by_ats: Workday asks ~70 fields over ~7 pages with custom dropdowns (RTX 2026-12-15 ran out at 151)
DEFAULTS = {"device_id": "", "model": "", "max_turns": 150, "timeout_min": 40, "submit_timeout_min": 8,
            "max_turns_by_ats": {"workday": 300}, "timeout_min_by_ats": {"workday": 75},
            # sessions at once (Alex, 2026-12-15: "you used to parallelize the applications"); each session works in
            # its own tab group, and one application is never run by two workers
            "workers": 1}
CHROME = "mcp__claude-in-chrome__"
FILL_TOOLS = ["select_browser", "list_connected_browsers", "tabs_context_mcp", "tabs_create_mcp", "navigate",
              "computer", "find", "form_input", "get_page_text", "read_page", "file_upload", "javascript_tool",
              "browser_batch"]   # no tabs_close_mcp: sessions closed their own form tab (Workday 1030 split,
                                  # 2026-12-15); Smart Apply closes lane tabs itself (close_lane_tabs, tabs.py)
SUBMIT_TOOLS = ["select_browser", "tabs_context_mcp", "computer", "find", "get_page_text", "read_page",
                "javascript_tool", "tabs_close_mcp"]   # closes the finished tab in his own Chrome (guard: after the click)
# the code step (auto_code.py, Alex 2026-12-16): the emailed code typed into its box, then one more click
CODE_TOOLS = ["select_browser", "tabs_context_mcp", "computer", "find", "get_page_text", "read_page",
              "javascript_tool", "form_input"]
from .submit import CONFIRM_TEXT  # noqa: E402  (one list of thank-you wordings for both submit paths)
MAX_HELPS = 4          # sign-in, upload and code helpers, plus the split's prefill (speed test setup B)
SPLIT_START = ("# SPLIT (this application)\nSmart Apply fills part of this form with its own code (speed test, setup B). "
               "Do section 1 only (open START_URL in your tab and set the title), fill NOTHING, then `Write` "
               "chrome_snapshot.json with `\"status\": \"blocked\"`, `\"reason\": \"prefill\"`, `\"blocked\": {\"kind\": "
               "\"prefill\", \"detail\": \"split start\"}` and finish, leaving the tab open (Smart Apply fills it next). You "
               "will be resumed with what Smart Apply filled and what is left for you.\n")


def settings(cfg: Config) -> dict[str, Any]:
    d = dict(DEFAULTS)
    sec = cfg.get("chrome_lane")
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def device(cfg: Config, conn: sqlite3.Connection, app) -> tuple[str, str]:
    """(device id, where) for this app: the trial's routing (chrome_trial.py) or his own Chrome."""
    from .cic_help import lane_device
    d = lane_device(conn, app.id)
    if d.get("device"):
        return str(d["device"]), str(d.get("where") or "main")
    return str(settings(cfg)["device_id"] or ""), "main"


def tab_title(app) -> str:
    return f"[SA-{app.id}] {app.company}"[:80].replace('"', "'")


def _hook_settings(phase: str) -> dict:
    cmd = f'"{sys.executable}" "{PROJECT_ROOT / "hooks" / "chrome_lane_guard.py"}"'
    # PostToolUse: the page reads (SA_READ_FORM) saved from the tool's own response (page_reads.jsonl)
    return {"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd}]}],
                      "PostToolUse": [{"matcher": f"{CHROME}javascript_tool|{CHROME}browser_batch",
                                       "hooks": [{"type": "command", "command": cmd + " post"}]}]}}


def _rules() -> str:
    text = (PLAYBOOKS_DIR / "BROWSER_AGENT.md").read_text(encoding="utf-8")
    m = re.search(r"## 4\. Rules that do not bend(.*?)## 5\.", text, re.S)
    body = m.group(1) if m else ""
    return ("## 4. Rules that do not bend\n" + body.strip() + "\n\nWhere a rule above names a Smart Apply tool "
            "(`fill_profile`, `report`, `snapshot`), use the Claude in Chrome tools instead: type the PROFILE value "
            "exactly as written there.\n")


def build_prompt(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, questions, packet) -> str:
    from .adapters.agent import build_prompt as agent_prompt
    full = agent_prompt(cfg, conn, app, profile, questions, packet)
    # the context only: BROWSER_AGENT.md has "---" lines of its own, so cut at the first context header
    # (2026-12-02 dry run: splitting on "---" left its sections 1-5 and their other output format in the prompt)
    ctx = full[full.index("# JOB\n"):] if "# JOB\n" in full else full.split("\n---\n", 1)[-1]
    ctx = re.sub(r"\nStart now: call page_info.*$", "", ctx, flags=re.S)
    by_id = {q.id: q for q in questions or []}
    # only REQUIRED questions are his; an optional one nobody can answer stays blank (Planet spike 2026-12-15: an
    # optional "which conference?" follow-up held a finished form)
    req = {qid for qid, q in by_id.items() if q.required}
    mine = [{"question": by_id[qid].label if qid in by_id else qid, "why": a.needs_human}
            for qid, a in packet.answers.items() if a.needs_human and (qid in req or qid not in by_id)]
    blank = [by_id[qid].label for qid, a in packet.answers.items() if a.needs_human and qid in by_id and qid not in req]
    mine += [{"question": by_id[qid].label if qid in by_id else qid, "why": "no answer"}
             for qid in packet.unanswered_required if qid not in packet.answers]
    left = ("# LEFT FOR ALEX\nThese questions are his. Leave each untouched, list it in `left_for_human`, and finish "
            "with status `needs_human` (2026-12-02 dry run: the citizenship / export-control pair was answered "
            "from PROFILE although the draft left it for him).\n```json\n"
            + json.dumps(mine, indent=1, ensure_ascii=False) + "\n```\n") if mine else ""
    if blank:
        left += ("# LEAVE BLANK\nThese questions are optional and nobody can answer them truthfully: leave them empty "
                 "and do not list them in `left_for_human` (they never hold the application).\n```json\n"
                 + json.dumps(blank, indent=1, ensure_ascii=False) + "\n```\n")
    dev, where = device(cfg, conn, app)
    from . import cic_plan, cic_test
    head = (PLAYBOOKS_DIR / "CHROME_LANE.md").read_text(encoding="utf-8").replace("<TAB_TITLE>", tab_title(app))
    browser = (f"# BROWSER\ndeviceId: {dev}\n" + ("This is the SmartApply Chrome: Smart Apply can sign in, set a "
               "file input it can reach and read email codes for you (section 3b).\n" if where == "sa" else
               "This is Alex's own Chrome: Smart Apply can only read email codes for you (section 3b).\n"))
    notes = cic_plan.site_notes(app.ats, app.url)
    member = cic_test.member(conn, app.id)
    plan = cic_plan.build(app, profile, questions, packet)
    if plan:        # the plan carries every drafted answer with its page, type and exact option: no second copy
        ctx = re.sub(r"\n# ANSWERS\n```json\n.*?\n```\n", "\n# ANSWERS\nIn the PAGE PLAN below.\n", ctx, count=1,
                     flags=re.S)
    parts = [head, notes, _rules(), "\n---\n", ctx, plan, left, browser,
             f"# START_URL\n{_start_url(app, questions)}\n",
             f"# APPLICATION FOLDER\n{Path(app.workdir).resolve()}\n",
             f"# TAB_TITLE\n{tab_title(app)}\n"]
    if member.get("setup") == "B":
        parts.append(SPLIT_START)
    if member.get("measure"):
        parts.append(cic_plan.measure_block())
    parts.append("\nStart now with section 1 of the playbook.")
    return "\n".join(p for p in parts if p)


def _start_url(app, questions) -> str:
    """The form's URL: the deterministic adapter's own start URL where one exists (Workday applyManually, Greenhouse
    embed or hosted board, Lever /apply, Ashby /application), else the site rule in cic_plan."""
    from . import cic_plan
    from .adapters import is_agent, for_ats
    try:
        if app.ats and not is_agent(app.ats):
            return for_ats(app.ats).start_url(app, questions or [])
    except Exception:  # noqa: BLE001
        pass
    return cic_plan.start_url(app.ats, app.url)


def _env(app, phase: str, code: str = "") -> dict:
    env = {"SA_CHROME_PHASE": phase, "SA_WORKDIR": str(Path(app.workdir).resolve())}
    if code:
        env["SA_CODE"] = code          # the guard lets the code step type exactly this
    return env


def _run(cfg: Config, app, prompt: str, phase: str, *, resume: str | None = None, code: str = ""):
    s = settings(cfg)
    model = s["model"] or str(cfg.claude.agent_model)
    tools = FILL_TOOLS if phase == "fill" else CODE_TOOLS if phase == "code" else SUBMIT_TOOLS
    ats = str(getattr(app, "ats", "") or "")
    turns = int((s.get("max_turns_by_ats") or {}).get(ats, s["max_turns"]))
    timeout = int((s.get("timeout_min_by_ats") or {}).get(ats, s["timeout_min"]) if phase == "fill"
                  else s["submit_timeout_min"]) * 60
    return run_claude(cfg, prompt=prompt, cwd=Path(app.workdir), log_path=Path(app.workdir) / "chrome_lane.log",
                      model=model, timeout_s=timeout, max_turns=turns if phase == "fill" else 25,
                      tools=["Read", "Write"], allowed_tools=[CHROME + t for t in tools] + ["Read", "Write"],
                      permission_mode="dontAsk", setting_sources="", add_dirs=[Path(app.workdir)],
                      settings=_hook_settings(phase), env_extra=_env(app, phase, code), resume_session=resume,
                      extra_args=["--chrome"])


def _parse_json(text: str) -> dict | None:
    for m in reversed(list(re.finditer(r"\{.*\}", text or "", re.S))):
        try:
            return json.loads(m.group(0))
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- steps

def prepare(cfg: Config, conn: sqlite3.Connection, app, profile: Profile):
    from .filler import stage_draft, stage_prefetch
    from .intake import ensure_clean_resume, refresh_job_json
    refresh_job_json(cfg, app)
    ensure_clean_resume(cfg, app, profile.resume_filename)
    app = tracker.load(conn, app.id)
    if app.state == AppState.QUEUED:
        qs = stage_prefetch(cfg, conn, app) or []
        app = tracker.load(conn, app.id)
    else:
        from .filler import load_questions
        qs = load_questions(app)
    packet = stage_draft(cfg, conn, app, profile, qs)
    if qs:
        # the same answer check as a SmartApply fill (filler.fill_application): before anything is typed
        from . import audit
        try:
            res = audit.audit_packet(cfg, conn, app, profile, qs, packet, packet.job)
            tracker.note(conn, app.id, "audit", {k: res.get(k) for k in ("status", "items", "fixed", "flagged")})
        except Exception as e:  # noqa: BLE001
            log.warning("answer check failed for app %s: %s", app.id, e)
    return tracker.load(conn, app.id), qs, packet


def _record(cfg: Config, conn: sqlite3.Connection, app, res, purpose: str) -> None:
    db.record_cost(conn, app.id, purpose=purpose, model=settings(cfg)["model"] or str(cfg.claude.agent_model),
                   cost_usd=res.cost_usd, num_turns=res.num_turns, session_id=res.session_id,
                   subtype=res.subtype, duration_s=res.duration_s)


def _infra(res) -> str | None:
    """A session stopped by the login or the machine, not by the form: retried by health.py, never held for him."""
    from . import health
    text = f"{res.subtype} {res.result_text or ''}"[:2000]
    # usage_brake: the project's cap stopped the session before it started (Intel, Meta 2026-12-15: 0 turns, then
    # held as "unanswered" for him); retried by health.py once the cap allows, never held
    if res.subtype in ("auth_down", "usage_brake") or (not res.ok and (health.is_auth_failure(text) or health.is_infra(text))):
        return f"{res.subtype}: {(res.result_text or '')[:160]}"
    return None


def _snapshot_after(cfg: Config, conn: sqlite3.Connection, app, res, phase: str) -> dict:
    snap_path = Path(app.workdir) / "chrome_snapshot.json"
    snap = read_json(snap_path, None) or _parse_json(res.result_text) or {}
    snap.setdefault("status", "needs_human")
    snap = with_split_rows(app, snap)
    if not res.ok and snap.get("status") == "ready_for_review" and not snap.get("fields"):
        snap["status"] = "needs_human"
    last_read = _last_page_read(app)
    if last_read and not snap.get("lines"):
        snap["lines"] = list(last_read.get("lines") or [])
    if last_read:
        _note_read_mismatches(conn, app, snap, last_read)
    page_text = "\n".join(str(x) for x in snap.get("lines") or [])
    # a job page that opens "Thank you for your interest in a career at AMETEK" is not a thank-you page (2026-12-15)
    page_text = re.sub(r"thank(s| you) for your interest in (a career|working|joining|our|the|this|[A-Z])[^.\n]*", " ",
                       page_text, flags=re.I)
    if CONFIRM_TEXT.search(page_text):
        # the fill step must never send the application; if the page already says it was received, record it
        snap["status"], snap["reason"] = "needs_human", "submitted_during_fill"
    tracker.note(conn, app.id, "chrome_lane_fill", {"ok": res.ok, "subtype": res.subtype, "turns": res.num_turns,
                                                    "cost_usd": res.cost_usd, "status": snap.get("status"),
                                                    "reason": snap.get("reason"), "blocked": snap.get("blocked"),
                                                    "phase": phase, "denials": len(res.permission_denials)})
    write_json(Path(app.workdir) / "fill_snapshot.json",
               {"url": snap.get("url", ""), "fields": snap.get("fields") or [], "lines": snap.get("lines") or [],
                "ts": datetime.now().astimezone().isoformat(), "lane": "chrome"})
    # the gate reads fill_report.json: this fill's, never an older SmartApply fill's failed rows (2026-12-14 audit)
    left = snap.get("left_for_human") or []
    write_json(app.fill_report_path, {"status": snap.get("status"), "reason": snap.get("reason"), "lane": "chrome",
                                      "fields": [{"page": "chrome", "name": str(x.get("label"))[:80], "label": str(x.get("label")),
                                                  "intended": None, "observed": None, "status": "left_for_human",
                                                  "note": str(x.get("why"))[:200]} for x in left if isinstance(x, dict)],
                                      "notes": snap.get("notes") or []})
    return snap


def _last_page_read(app) -> dict | None:
    """The newest page read the guard hook saved (page_reads.jsonl), as {url, fields: [[key, label, type, value]],
    lines}."""
    p = Path(app.workdir) / "page_reads.jsonl"
    if not p.exists():
        return None
    last = None
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        try:
            last = json.loads(line)
        except ValueError:
            continue
    return last if isinstance(last, dict) else None


def with_split_rows(app, snap: dict) -> dict:
    """Split runs (setup B): the fields Smart Apply's adapter filled (prefill_report.json) added to the session's rows,
    so the checks and the review sheet see the whole form, not only Claude in Chrome's part."""
    pre = read_json(Path(app.workdir) / "prefill_report.json", None) or {}
    extra = [f for f in pre.get("fields") or [] if isinstance(f, dict) and f.get("status") == "filled"
             and (f.get("label") or f.get("name")) != "page"]
    if not extra:
        return snap
    norm = lambda x: re.sub(r"\W+", "", str(x or "").lower())  # noqa: E731
    have = {norm(r[1]) for r in snap.get("fields") or [] if isinstance(r, (list, tuple)) and len(r) >= 4}
    rows = list(snap.get("fields") or [])
    for f in extra:
        lab = str(f.get("label") or f.get("name"))
        if norm(lab) in have:
            continue
        val = f.get("observed") if f.get("observed") not in (None, "") else f.get("intended")
        val = "; ".join(map(str, val)) if isinstance(val, list) else ("" if val is None else str(val))
        rows.append([f"sa:{f.get('page')}:{f.get('name')}", lab, "smartapply", val])
        have.add(norm(lab))
    return {**snap, "fields": rows}


def _note_read_mismatches(conn: sqlite3.Connection, app, snap: dict, read: dict) -> None:
    """Fields the session reported with a value the page's own read (same label) does not show: logged per fill."""
    norm = lambda x: re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()  # noqa: E731
    truth: dict[str, str] = {}
    for f in read.get("fields") or []:
        if isinstance(f, list) and len(f) >= 4:
            truth.setdefault(norm(f[1]), str(f[3]))
    rows = []
    for r in snap.get("fields") or []:
        if isinstance(r, (list, tuple)) and len(r) >= 4 and norm(r[1]) in truth:
            seen, real = norm(r[3]), norm(truth[norm(r[1])])
            if seen != real and not (len(real) > 3 and (real in seen or seen in real)):
                rows.append({"label": str(r[1])[:80], "reported": str(r[3])[:80], "page": truth[norm(r[1])][:80]})
    if rows:
        tracker.note(conn, app.id, "cic_read_mismatch", {"n": len(rows), "rows": rows[:10]})


def fill(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, questions, packet) -> dict:
    """The fill session. Returns the snapshot dict (status, fields, lines, ...)."""
    from .util import InfraError
    tracker.transition(conn, app.id, AppState.FILLING, "fill_started", detail={"lane": "chrome"})
    if device(cfg, conn, app)[1] == "sa":
        close_lane_tabs(cfg, app)       # an earlier session's tab: this session opens its own
        db.update_application(conn, app.id, target_id=None)
    (Path(app.workdir) / "chrome_snapshot.json").unlink(missing_ok=True)
    (Path(app.workdir) / ".submit_clicks").unlink(missing_ok=True)
    for name in ("page_reads.jsonl", "reading_check.json", "prefill_report.json"):
        old = Path(app.workdir) / name
        if old.exists():        # one fill's reads only; the earlier ones kept beside it
            old.replace(old.with_name(old.stem + f".{int(time.time())}" + old.suffix))
    prompt = build_prompt(cfg, conn, app, profile, questions, packet)
    (Path(app.workdir) / "chrome_prompt.md").write_text(prompt, encoding="utf-8")
    res = _run(cfg, app, prompt, "fill")
    _record(cfg, conn, app, res, "chrome_lane_fill")
    (Path(app.workdir) / "chrome_session.txt").write_text(res.session_id or "", encoding="utf-8")
    bad = _infra(res)
    if bad:
        raise InfraError(f"chrome lane: {bad}")
    return _snapshot_after(cfg, conn, app, res, "fill")


def resume_fill(cfg: Config, conn: sqlite3.Connection, app, done: str) -> dict:
    """After a helper did the blocked step: the same session continues the form."""
    from .util import InfraError
    session = (Path(app.workdir) / "chrome_session.txt").read_text(encoding="utf-8").strip()
    (Path(app.workdir) / "chrome_snapshot.json").unlink(missing_ok=True)
    prompt = (f"Smart Apply did the step you were blocked on: {done}\n"
              f"Read your tab (read_page interactive, or SA_READ_FORM), check it worked, and continue the playbook from "
              f"section 3 where you stopped (do not redo fields already filled). Then finish with section 4: set the title "
              f"\"{tab_title(app)}\", read the form back and write chrome_snapshot.json in the APPLICATION FOLDER "
              f"({Path(app.workdir).resolve()}). If you are blocked again, report it the same way (section 3b).")
    res = _run(cfg, app, prompt, "fill", resume=session or None)
    _record(cfg, conn, app, res, "chrome_lane_fill")
    bad = _infra(res)
    if bad:
        raise InfraError(f"chrome lane: {bad}")
    return _snapshot_after(cfg, conn, app, res, "resume")


FIX_PROMPT = ("The checks before Submit found these problems on the form (JSON: label, value now, wanted value if "
              "known, what went wrong):\n{items}\n\nFix ONLY these fields, nothing else. Workday: reach the step with "
              "the field through the progress bar or the page's Back button (never the browser's back), fix it, then Save "
              "and Continue through every step to Review. A problem that is not a field (or that needs Alex) stays as it "
              "is. Then finish with section 4: set the title \"{title}\", read the form back (SA_READ_FORM, all parts) and "
              "write chrome_snapshot.json in the APPLICATION FOLDER ({folder}). Never click Submit.")


def _fix_once(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, held: list[dict]) -> list[dict]:
    """The lane's one fix pass, as Smart Apply's own fills get (submit.precheck_fix, Alex 2026-12-04): the same
    session fixes the fields the checks named, once per fill, then the checks run again. Returns what still holds
    (Intel 2026-12-15: a Workday address without its apartment was held with nothing to fix it)."""
    from .submit import _fix_settings, _fixed_already, fix_items
    fs = _fix_settings(cfg)
    items = fix_items(held, int(fs["max_items"]))
    session = (Path(app.workdir) / "chrome_session.txt")
    if not fs["enabled"] or not items or _fixed_already(conn, app.id) or not session.exists():
        return held
    from .util import InfraError
    prompt = FIX_PROMPT.format(items=json.dumps(items, ensure_ascii=False, indent=1), title=tab_title(app),
                               folder=Path(app.workdir).resolve())
    keep = Path(app.workdir) / "chrome_snapshot.json"
    before = keep.read_bytes() if keep.exists() else None
    keep.unlink(missing_ok=True)
    res = _run(cfg, app, prompt, "fill", resume=session.read_text(encoding="utf-8").strip() or None)
    _record(cfg, conn, app, res, "chrome_lane_fix")
    if _infra(res):        # stopped before it did anything (usage cap, login): not the fill's one fix
        if before is not None and not keep.exists():
            keep.write_bytes(before)
        raise InfraError(f"chrome lane: {_infra(res)}")
    tracker.note(conn, app.id, "precheck_fix_start", {"items": items, "lane": "chrome"})
    snap = _snapshot_after(cfg, conn, app, res, "fix")
    tracker.note(conn, app.id, "precheck_fix_done", {"status": snap.get("status"), "lane": "chrome"})
    if snap.get("status") != "ready_for_review":
        return held
    return check(cfg, conn, app, profile)


def _merge(lane: dict, own: dict | None) -> dict:
    """The page's own read (current page) plus the session's rows for earlier pages it does not show."""
    if not own or not own.get("fields"):
        return lane
    norm = lambda x: re.sub(r"\W+", "", str(x).lower())  # noqa: E731
    full = {norm(r[1]): str(r[3]) for r in lane.get("fields") or [] if isinstance(r, (list, tuple)) and len(r) >= 4}
    rows = []
    for k, v in own["fields"].items():
        val = str(v.get("value", ""))
        longer = full.get(norm(v.get("label", "")), "")
        # the page read keeps 400 characters of a value (review_watch.SNAPSHOT_JS): an essay that starts the same
        # is the session's full text, not a cut-off answer (Planet spike 2026-12-15: a false "cut off" hold)
        if len(val) >= 390 and len(longer) > len(val) and norm(longer).startswith(norm(val)[:-12]):
            val = longer
        rows.append([k, v.get("label", ""), v.get("type", ""), val])
    seen = {norm(r[1]) for r in rows}
    rows += [r for r in lane.get("fields") or [] if isinstance(r, (list, tuple)) and len(r) >= 4
             and re.sub(r"\W+", "", str(r[1]).lower()) not in seen]
    return {**lane, "url": own.get("url") or lane.get("url", ""), "fields": rows,
            "lines": own.get("lines") or lane.get("lines") or [], "independent": True}


def _audit_fill(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, snap: dict) -> list[dict]:
    """The after-typing answer check (Smart Apply fills get it too) over the filled values."""
    from . import audit
    from .answers import AnswerPacket
    from .models import FieldOutcome, FillReport
    rep = FillReport(status="ready_for_review")
    for r in snap.get("fields") or []:
        if isinstance(r, (list, tuple)) and len(r) >= 4 and str(r[3]).strip():
            rep.fields.append(FieldOutcome("chrome", str(r[0]), str(r[1]), None, str(r[3]), "filled"))
    try:
        packet = AnswerPacket.load(app.answers_path)
    except Exception:  # noqa: BLE001
        packet = None
    from .intake import load_job_json
    res = audit.audit_fill(cfg, conn, app, profile, rep, packet, load_job_json(app))
    if res.get("status") == "not_run":
        return [{"field": "answer check after typing", "value": "", "problem": "did not run", "severity": "wrong"}]
    return [{"field": f["label"][:80], "value": f.get("value"), "problem": f"check: {f.get('problem')}", "severity": "wrong"}
            for f in res.get("flagged") or []]


def check(cfg: Config, conn: sqlite3.Connection, app, profile: Profile) -> list[dict]:
    """The checks on the lane's form. Empty = nothing wrong found. Holds on wrong AND doubtful notes (no fix pass
    here) and on an answer held before with the same value (re-rolled checks)."""
    from .cic_help import independent_read, with_tab
    from .submit import _prechecks, role_work_rows, same_answer_as_last_hold
    _, where = device(cfg, conn, app)
    # the session's own report (never overwritten here; fill_snapshot.json is replaced by the merged read below)
    lane_snap = with_split_rows(app, read_json(Path(app.workdir) / "chrome_snapshot.json", None) or
                                read_json(Path(app.workdir) / "fill_snapshot.json", None) or {})
    if where == "sa":
        snap = _merge(lane_snap, independent_read(cfg, app))
    else:
        # his own Chrome: the page's own read the guard hook saved from the session's last SA_READ_FORM
        from .review_watch import _parse
        last = _last_page_read(app)
        snap = _merge(lane_snap, _parse(json.dumps(last)) if last else None)
    if snap is not lane_snap:
        write_json(Path(app.workdir) / "fill_snapshot.json", {**snap, "ts": datetime.now().astimezone().isoformat(),
                                                              "lane": "chrome"})
    found = form_check.problems(profile, snap, work_rows=role_work_rows(app))
    if found:
        tracker.note(conn, app.id, "precheck_form", {"problems": found[:8]})
        return found
    held = _audit_fill(cfg, conn, app, profile, snap)
    if held:
        tracker.note(conn, app.id, "precheck_form", {"problems": held[:8], "check": "audit_fill"})
        return held
    notes: list[dict] = []
    if where == "sa":
        got = with_tab(cfg, app, lambda page: _prechecks(cfg, conn, app, page, snap, notes), app.url)
        held = got if got is not None else _prechecks(cfg, conn, app, None, snap, notes)
    else:
        held = _prechecks(cfg, conn, app, None, snap, notes)
    held = list(held) + [{**n, "severity": "doubtful"} for n in notes]
    try:
        held += same_answer_as_last_hold(conn, app, snap)
    except Exception as e:  # noqa: BLE001
        log.info("re-roll guard skipped for app %s: %s", app.id, e)
    return held


def _dry_checks(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, snap: dict, why: list[str]) -> None:
    """Dry mode: the double checks on a form the gate held or the fill left unfinished; recorded, nothing clicked."""
    try:
        problems = check(cfg, conn, app, profile)
        tracker.note(conn, app.id, "dry_run", {"gate": why[:6], "problems": problems[:8], "lane": "chrome",
                                               "submit_button": snap.get("submit_button")})
    except Exception as e:  # noqa: BLE001
        log.warning("dry checks failed for app %s: %s", app.id, e)
        tracker.note(conn, app.id, "dry_run", {"gate": why[:6], "error": f"{type(e).__name__}: {str(e)[:200]}"})


def submit(cfg: Config, conn: sqlite3.Connection, app, snap: dict) -> str:
    session = (Path(app.workdir) / "chrome_session.txt").read_text(encoding="utf-8").strip()
    if not session:
        return "not_submitted"
    button = str(snap.get("submit_button") or "Submit application")[:60]
    # his own Chrome: Smart Apply cannot close tabs there (no debug port), so the session closes its finished tab;
    # the SmartApply Chrome's tabs are closed by tabs.lifecycle_tick
    mine = device(cfg, conn, app)[1] != "sa"
    prompt = (f"The independent checks passed and Alex allows this application to be sent now.\n"
              f"1. Take a screenshot of the tab you filled. If the form no longer shows what you filled (a field "
              f"changed or emptied, a different page), click nothing and report outcome \"changed\".\n"
              f"2. Click the button whose text is exactly \"{button}\", once. The guard allows one click only.\n"
              f"3. Wait about 5 seconds (computer action wait), then take a screenshot and get_page_text.\n"
              f"4. Write chrome_submit.json in the APPLICATION FOLDER ({Path(app.workdir).resolve()}): "
              f"{{\"outcome\": \"confirmed | captcha | code | error | unconfirmed | changed\", \"evidence\": \"the "
              f"page text that shows it\"}}. A CAPTCHA challenge: do not touch it (captcha). A box asking for a code "
              f"from email: type nothing (code).\n"
              f"5. Run javascript_tool: document.title = \"{tab_title(app)}\"\n"
              + (f"6. Only if the outcome is \"confirmed\": close the tab you filled with tabs_close_mcp (its tabId; "
                 f"never any other tab). For any other outcome leave it open.\n" if mine else "")
              + f"Final answer: the same JSON.")
    (Path(app.workdir) / ".submit_clicks").unlink(missing_ok=True)
    (Path(app.workdir) / ".tab_closes").unlink(missing_ok=True)
    tracker.note(conn, app.id, "auto_submit_click", {"lane": "chrome", "button": button})
    clicked_at = time.time()
    res = _run(cfg, app, prompt, "submit", resume=session)
    db.record_cost(conn, app.id, purpose="chrome_lane_submit", model=settings(cfg)["model"] or str(cfg.claude.agent_model),
                   cost_usd=res.cost_usd, num_turns=res.num_turns, session_id=res.session_id,
                   subtype=res.subtype, duration_s=res.duration_s)
    out = read_json(Path(app.workdir) / "chrome_submit.json", None) or _parse_json(res.result_text) or {}
    outcome = str(out.get("outcome") or "unconfirmed")
    if outcome == "confirmed" and not CONFIRM_TEXT.search(str(out.get("evidence") or "")):
        outcome = "unconfirmed"      # "confirmed" needs the page's own words, not the model's judgment
    log.info("chrome lane submit app %s (%s): %s", app.id, app.company, outcome)
    if outcome == "confirmed":
        db.add_event(conn, app.id, "auto_submitted", detail={"lane": "chrome", "evidence": str(out.get("evidence"))[:200]})
        applied.mark_applied(conn, cfg, app.id, source="auto_submit")
        notify.submitted_toast(cfg, app)
        return outcome
    if tracker.load(conn, app.id).state == AppState.APPLIED:
        # the confirmation was seen elsewhere meanwhile (the tab's URL watch or a mail): applied it is (Intel
        # 2026-12-15: the session reported "unconfirmed" after the daemon had marked it applied)
        db.add_event(conn, app.id, "auto_submit_confirmed_elsewhere", detail={"outcome": outcome, "lane": "chrome"})
        return "confirmed"
    reason = {"captcha": "captcha", "code": "email_code", "error": "submit_error"}.get(outcome, "submit_unconfirmed")
    tracker.needs_human(conn, app.id, reason, {"auto_submit": outcome, "lane": "chrome", "evidence": str(out.get("evidence"))[:200]})
    db.add_event(conn, app.id, "auto_submit_clicked_unconfirmed", detail={"outcome": outcome, "lane": "chrome"})
    if outcome in ("captcha", "code"):
        presence.request(cfg, conn, presence.Need(app.id, "captcha" if outcome == "captcha" else "code", clicked_at,
                                                  lane="chrome"), popper(cfg, conn))
    else:
        notify.held_toast(cfg, app, f"Chrome lane: {outcome}: {str(out.get('evidence') or '')[:80]}")
    return outcome


def enter_code(cfg: Config, conn: sqlite3.Connection, app, code: str) -> str:
    """The form asked for an emailed code (after Submit, or mid-form after a refill stopped on it): resume the lane's
    session to type it and click the button that sends it (auto_code.py, Alex 2026-12-16). Returns the outcome."""
    session = (Path(app.workdir) / "chrome_session.txt").read_text(encoding="utf-8").strip() \
        if (Path(app.workdir) / "chrome_session.txt").exists() else ""
    if not session:
        return "no_session"
    prompt = (f"The form asked for a verification code sent by email. The code is {code}\n"
              f"1. get_page_text of the tab you filled. If it does not ask for a code, click nothing and report "
              f"outcome \"no_code_box\".\n"
              f"2. Enter the code into the code box with form_input (value exactly \"{code}\"). If the code has one box "
              f"per character, put one character in each box, in order. Type nothing else.\n"
              f"3. Click the button that sends the code or the application (Submit, Verify or Continue), once.\n"
              f"4. Wait about 5 seconds (computer action wait), then get_page_text.\n"
              f"5. Write chrome_submit.json in the APPLICATION FOLDER ({Path(app.workdir).resolve()}): "
              f"{{\"outcome\": \"confirmed | code | captcha | error | unconfirmed | no_code_box\", \"evidence\": \"the page "
              f"text that shows it\"}}. Still asking for a code: code. A CAPTCHA: do not touch it (captcha).\n"
              f"6. Run javascript_tool: document.title = \"{tab_title(app)}\"\n"
              f"Final answer: the same JSON.")
    for f in (".code_clicks", "chrome_submit.json"):
        (Path(app.workdir) / f).unlink(missing_ok=True)
    res = _run(cfg, app, prompt, "code", resume=session, code=code)
    db.record_cost(conn, app.id, purpose="chrome_lane_code", model=settings(cfg)["model"] or str(cfg.claude.agent_model),
                   cost_usd=res.cost_usd, num_turns=res.num_turns, session_id=res.session_id,
                   subtype=res.subtype, duration_s=res.duration_s)
    out = read_json(Path(app.workdir) / "chrome_submit.json", None) or _parse_json(res.result_text) or {}
    outcome = str(out.get("outcome") or "unconfirmed")
    if outcome == "confirmed" and not CONFIRM_TEXT.search(str(out.get("evidence") or "")):
        outcome = "unconfirmed"
    if outcome == "confirmed":
        db.add_event(conn, app.id, "auto_submitted", detail={"lane": "chrome", "after_code": True,
                                                            "evidence": str(out.get("evidence"))[:200]})
        applied.mark_applied(conn, cfg, app.id, source="auto_submit")
        notify.submitted_toast(cfg, app)
    elif outcome in ("captcha", "error"):
        tracker.needs_human(conn, app.id, "captcha" if outcome == "captcha" else "submit_error",
                            {"lane": "chrome", "after_code": True, "evidence": str(out.get("evidence"))[:200]})
    return outcome


def _blocked_reason(snap: dict, why: str) -> str:
    kind = str((snap.get("blocked") or {}).get("kind") or snap.get("reason") or "")
    return {"login": "login", "code": "verification_pending", "captcha": "captcha"}.get(kind, "adapter_error")


def _lane_tabs(cfg: Config, app) -> list[dict]:
    """Every SmartApply Chrome tab titled for this application ([SA-<id>] ...)."""
    from .browser.chrome import Chrome
    return [t for t in Chrome(cfg).list_tabs() if t.get("type", "page") == "page" and f"[SA-{app.id}]" in (t.get("title") or "")]


def close_lane_tabs(cfg: Config, app, keep: str | None = None) -> int:
    """Close this application's lane tabs except `keep`. Every new Claude in Chrome session opens its own tab and never
    closes the last one (Rivian 2026-12-15: 22 copies of one sign-in page; the memory they took got a held Meta tab
    closed)."""
    from .browser.chrome import Chrome
    try:
        ch = Chrome(cfg)
        return sum(1 for t in _lane_tabs(cfg, app) if t["id"] != keep and ch.close_tab(t["id"]))
    except Exception as e:  # noqa: BLE001
        log.info("lane tabs of app %s not closed: %s", app.id, e)
        return 0


def _point_row_at_tab(cfg: Config, conn: sqlite3.Connection, app) -> None:
    """In the SmartApply Chrome the lane's tab is an ordinary tab: point the row at it so tab labels, lifecycle and
    the pop-up for a CAPTCHA find it. With several, the one on the URL the session reported; the rest are closed."""
    try:
        tabs = _lane_tabs(cfg, app)
        if not tabs:
            log.info("lane tab of app %s not found by its [SA-%s] title", app.id, app.id)
            return
        url = str((read_json(Path(app.workdir) / "chrome_snapshot.json", None) or {}).get("url") or "")
        t = next((x for x in tabs if url and x.get("url") == url), tabs[0])
        db.update_application(conn, app.id, target_id=t["id"], tab_url=t.get("url"))
        close_lane_tabs(cfg, app, keep=t["id"])
    except Exception as e:  # noqa: BLE001
        log.info("lane tab not found for app %s: %s", app.id, e)


def posting_closed(url: str | None, *, timeout: float = 15.0) -> str | None:
    """A cheap look before a session opens the page: why the posting is closed, or None (open or unknown).
    Follows redirects (list short links such as go.vansh.nyc), then asks an Eightfold career site's position API
    (`/careers/job/<id>` -> `/api/pcsx/position_details`: 404 "Position not found" = closed, measured on NVIDIA
    2026-12-16 against an open posting's 200). Any error means unknown, never closed."""
    import json as _json
    import urllib.request
    from urllib.parse import urlparse
    if not url:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            final = r.geturl()
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"/careers/job/(\d{6,})", final)
    if not m:
        return None
    host = urlparse(final).hostname or ""
    domain = host.split(".", 1)[1] if host.count(".") >= 2 else host
    api = f"https://{host}/api/pcsx/position_details?position_id={m.group(1)}&domain={domain}"
    try:
        with urllib.request.urlopen(urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout) as r:
            body = _json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = _json.loads(e.read().decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None
    if isinstance(body, dict) and body.get("status") == 404 and "not found" in str(body.get("error")).lower():
        return f"Eightfold position {m.group(1)} not found ({host})"
    return None


def run_one(cfg: Config, conn: sqlite3.Connection, profile: Profile, app_id: int) -> str:
    """The whole lane for one application. Returns a short outcome word."""
    from .submit import gate, is_dry, settings as submit_settings
    app = tracker.load(conn, app_id)
    if app.state in (AppState.APPLIED, AppState.SKIPPED, AppState.SELF_APPLY):
        return "skipped"
    dev, where = device(cfg, conn, app)
    if not dev:
        tracker.needs_human(conn, app.id, "adapter_error", {"note": "chrome_lane.device_id not set"})
        return "not_configured"
    if app.state == AppState.READY_FOR_REVIEW:
        # filled, but a restart cut the checks off before any decision (Figure AI, 2026-12-15): go on from the gate
        snap = read_json(Path(app.workdir) / "chrome_snapshot.json", None) or {}
        if undecided(conn, app.id) and snap.get("status") == "ready_for_review":
            return _gate_and_submit(cfg, conn, app, profile, snap)
        return "skipped"
    dup = duplicate_of(conn, app)
    if dup is not None:     # Salesforce 2026-12-15: one role on two career sites, a whole Workday fill thrown away
        tracker.transition(conn, app.id, AppState.SKIPPED, "duplicate", detail={"why": f"same role as application {dup}",
                                                                                "reason": "duplicate"})
        return "duplicate"
    gone = posting_closed(app.url)
    if gone:    # NVIDIA 2026-12-16: two short links led to closed Eightfold postings; a session only read the banner
        tracker.fail(conn, app.id, "posting_gone", {"lane": "chrome", "stage": "precheck", "why": gone})
        return "posting_gone"
    app, qs, packet = prepare(cfg, conn, app, profile)
    started = time.time()
    snap = fill(cfg, conn, app, profile, qs, packet)
    # Smart Apply helps only on the step the session could not do (sign-in, an unreachable file input, an email
    # code), then the same session goes on (Alex, 2026-12-15; cic_help.py)
    asked: list[tuple[str, str]] = []
    for _ in range(MAX_HELPS):
        if snap.get("status") != "blocked":
            break
        want = (str((snap.get("blocked") or {}).get("kind") or snap.get("reason") or ""), str(snap.get("url") or ""))
        if want[0] == "login" and want in asked:
            # the same sign-in help on the same page again: it failed once already (UltiPro 2026-12-15: four identical
            # sign-ins, "Invalid email or password", then a Cloudflare block for the whole network)
            snap["status"], snap["reason"] = "needs_human", "login"
            snap.setdefault("left_for_human", []).append({"label": "sign-in", "why": "the same sign-in help was asked twice"})
            break
        asked.append(want)
        from .cic_help import help_once
        ok, done = help_once(cfg, conn, app, profile, snap.get("blocked") or {"kind": snap.get("reason")},
                             where=where, since=started, questions=qs, packet=packet)
        if not ok:
            snap["status"], snap["reason"] = "needs_human", _blocked_reason(snap, done)
            break
        snap = resume_fill(cfg, conn, app, done)
    if snap.get("status") == "blocked":
        snap["status"], snap["reason"] = "needs_human", _blocked_reason(snap, "still blocked after helping")
    if where == "sa":
        _point_row_at_tab(cfg, conn, app)
    if snap.get("status") != "ready_for_review" and (snap.get("reason") == "posting_gone" or re.search(
            r"posting (appears to have been |was |is )?(pulled|removed|closed|expired)|page you are looking for doesn.t exist|"
            r"no longer accepting", json.dumps(snap.get("left_for_human") or []) + json.dumps(snap.get("notes") or []), re.I)):
        tracker.fail(conn, app.id, "posting_gone", {"lane": "chrome", "notes": (snap.get("notes") or [])[:3]})
        return "posting_gone"
    if snap.get("status") != "ready_for_review":
        reason = snap.get("reason") or "unanswered_required"
        tracker.needs_human(conn, app.id, reason, {"lane": "chrome", "left": snap.get("left_for_human")})
        if is_dry(cfg) and reason not in ("captcha", "login") and snap.get("fields"):
            _dry_checks(cfg, conn, app, profile, snap, [f"fill ended needs_human: {reason}"])
        if reason == "captcha" and where == "sa":
            presence.request(cfg, conn, presence.Need(app.id, "captcha", time.time()), lambda n: False)   # waits; the daemon pops it
        elif reason == "captcha":
            presence.request(cfg, conn, presence.Need(app.id, "captcha", time.time(), lane="chrome"), popper(cfg, conn))
        else:
            left = ", ".join(str(x.get("label"))[:40] for x in (snap.get("left_for_human") or [])[:2]) or reason
            notify.held_toast(cfg, app, f"left for you: {left}")
        return "needs_human"
    app = tracker.transition(conn, app.id, AppState.READY_FOR_REVIEW, "ready_for_review", detail={"lane": "chrome"})
    if where == "sa" and not tracker.load(conn, app.id).target_id:
        _point_row_at_tab(cfg, conn, app)      # the session retitled its tab at the end: look again
    from . import cic_test
    if cic_test.member(conn, app.id).get("measure") and not cic_test.measured(conn, app.id):
        # the speed test's measure run stops before the gate until I have read every answer (smartapply cic-test --go)
        tracker.note(conn, app.id, cic_test.HOLD_EVENT, {"why": "measure run: read before the gate"})
        return "measure_hold"
    return _gate_and_submit(cfg, conn, app, profile, snap)


def duplicate_of(conn: sqlite3.Connection, app) -> int | None:
    """An application to the same role already applied, or an earlier one still open (the gate's rule, checked
    before the fill instead of after it)."""
    from .submit import same_role
    for r in conn.execute("SELECT id, company, title, state FROM applications WHERE id != ? AND state IN ('applied',"
                          "'queued','prefetched','drafted','filling','ready_for_review','needs_human','self_apply')",
                          (app.id,)):
        if (r["state"] == "applied" or r["id"] < app.id) and same_role(r["company"], r["title"], app.company, app.title):
            return int(r["id"])
    return None


def undecided(conn: sqlite3.Connection, app_id: int) -> bool:
    """On Review with no gate decision since (held, dry, clicked, submitted, error): never true after any click."""
    last = conn.execute("SELECT MAX(id) FROM app_events WHERE app_id=? AND event='ready_for_review'", (app_id,)).fetchone()[0]
    if last is None:
        return False
    return conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND id>? AND (event LIKE 'auto_submit%' OR "
                        "event IN ('needs_human','applied','failed','skipped','cic_test_hold')) LIMIT 1",
                        (app_id, last)).fetchone() is None


def _gate_and_submit(cfg: Config, conn: sqlite3.Connection, app, profile: Profile, snap: dict) -> str:
    from .submit import gate, is_dry, settings as submit_settings
    why = gate(cfg, conn, app, None, lane="chrome")
    if why:
        tracker.note(conn, app.id, "auto_submit_held", {"why": why[:6], "lane": "chrome"})
        if not any(w.startswith(("paused", "automatic submit is off")) for w in why):
            notify.held_toast(cfg, app, why[0])
            if is_dry(cfg):
                _dry_checks(cfg, conn, app, profile, snap, why)
        return "held"
    held = check(cfg, conn, app, profile)
    if held:
        held = _fix_once(cfg, conn, app, profile, held)
    if held:
        tracker.needs_human(conn, app.id, "precheck", {"problems": held[:8], "lane": "chrome"})
        first = held[0]
        notify.held_toast(cfg, app, f"check {first['field'][:40]}: {first['problem'][:70]}")
        return "held"
    if str(submit_settings(cfg).get("mode", "dry")) != "live":
        tracker.note(conn, app.id, "auto_submit_dry", {"lane": "chrome", "submit_button": snap.get("submit_button")})
        return "dry"
    return submit(cfg, conn, tracker.load(conn, app.id), snap)


# ---------------------------------------------------------------- pop-up (presence)

def find_window(title_part: str) -> int | None:
    """The visible top-level window whose title contains `title_part` (Chrome titles a window by its active tab)."""
    user32 = ctypes.windll.user32
    hits: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _lp):
        if user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            if title_part in buf.value:
                hits.append(int(hwnd))
        return True
    user32.EnumWindows(visit, 0)
    return hits[0] if hits else None


def popper(cfg: Config, conn: sqlite3.Connection, *, code_wait_s: float = 150):
    """Bring the Chrome window holding the lane's tab to the front (his own window: raised, never moved). For an
    email code, the code goes on his clipboard first."""
    from . import mail
    from .browser.chrome import _raise

    def pop(need) -> bool:
        app = tracker.load(conn, need.app_id)
        hwnd = find_window(f"[SA-{app.id}]")
        if hwnd is None:
            return False
        if need.kind == "code":
            got = mail.find_code(cfg, app.company, since=datetime.fromtimestamp(need.since).astimezone(),
                                 timeout_s=code_wait_s)
            if not got or not presence.copy_to_clipboard(got[0]):
                return False
            tracker.note(conn, app.id, "code_on_clipboard", {"mail": got[1].subject[:120]})
        _raise([hwnd])
        notify.need_you_toast(cfg, app, need.kind)
        return True
    return pop
