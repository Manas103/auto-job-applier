"""Submitting without review (added 2026-11-10, Alex: "it can just do the application itself and then click apply").

This is the ONLY code in the project that may click a submit button, and only when `gate` finds nothing wrong:

- the ATS is listed in config `auto_submit.enabled_ats` (empty by default: nothing is ever submitted until Alex
  turns an ATS on) and is not in `auto_submit.never_ats` (Lever rejects submits from the automation browser;
  SmartRecruiters and Workable show bot walls);
- that ATS has a measured clean streak of at least `min_clean_streak` reviews in which Alex changed nothing
  (review_watch.trust_stats);
- the fill ended on Review with no field failed or left for him, no required answer missing, the answer check
  (audit.py) ran before and after typing and left nothing flagged, and every answer is confident;
- no application to the same company and title was already marked applied, the pipeline has not flagged the job
  do_not_apply, today's automatic submits are under `max_per_day`, and this is not a spot check (every
  `spot_check_every`-th eligible application stays on Review so the error rate keeps being measured);
- the guard is disarmed on the tab, and the form still holds exactly what the fill left (review_watch.diff);
- right before the click, the exact-fact check (form_check) and the screenshot model check (final_check) find
  nothing wrong (2026-12-02).

Then it clicks the one visible submit button of the application form (never Enter, never form.submit(), never a
model), and waits for proof: the ATS's confirmation URL or a "thank you for applying" page. A CAPTCHA after the
click pops the window up for Alex (never solved here); form errors or no proof leave the tab for him as
[YOU] with the reason. Confirmed submissions are marked applied through the pipeline route (applied.mark_applied).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

from . import applied, db, intake, notify, review_watch, tracker
from .config import Config
from .log import get_logger
from .models import Application, AppState, FillReport
from .util import now_local_iso, read_json

log = get_logger("submit")

# Alex 2026-12-02 (apply-on-release): every ATS may be submitted ("*" in enabled_ats), 30 a day, and the
# 50-review clean streak and spot checks are no longer gates (the trust numbers are still measured); the two
# prechecks right before the click stay on every submit, permanently. mode "dry" runs everything up to the click
# and stops there (the dry-run day); "live" clicks.
DEFAULTS = {"enabled_ats": [], "never_ats": [], "mode": "dry", "max_per_day": 30, "confirm_timeout_s": 60,
            "min_confidence": 0.7}
# The SmartApply (debug-port) browser cannot submit these: Lever's hCaptcha rejects it, Workable answers
# "Something went wrong", SmartRecruiters and iCIMS show bot walls. They are filled and submitted by the Claude
# in Chrome lane in Alex's own Chrome instead (chrome_lane.py).
CHROME_LANE_ATS = {"lever", "workable", "smartrecruiters", "icims"}
PAUSE_FILE = __import__("pathlib").Path(__file__).resolve().parents[2] / "PAUSE"


def paused() -> bool:
    """The kill switch shared with the pipeline (`smartapply pause` / `resume`)."""
    return PAUSE_FILE.exists()


def ats_enabled(s: dict, ats: str) -> bool:
    on = s.get("enabled_ats") or []
    return ats not in (s.get("never_ats") or []) and ("*" in on or ats in on)

# the application form's own submit control, per ATS (text is matched by guard.SUBMIT_TEXT as well)
SUBMIT_SELECTORS: dict[str, list[str]] = {
    "greenhouse": ["#application-form button[type=submit]", "form#application_form #submit_app",
                   "form button[type=submit]"],
    "ashby": ["button.ashby-application-form-submit-button", "button[type=submit]"],
    "workday": ['[data-automation-id="pageFooterNextButton"]', 'button[data-automation-id="submitButton"]'],
}
SUBMIT_WORDS = re.compile(r"^\s*(submit( (my )?application)?|apply)\s*$", re.I)
CONFIRM_TEXT = re.compile(r"thank(s| you)( so much| very much)? for (applying|your application|your interest|submitting your application)|application (has been|was) "
                          r"(successfully )?(submitted|received)|we('ve| have) received your application|"
                          r"successfully (submitted|applied)|your application is (complete|submitted)|"
                          # Zoox Lever, 2026-12-02: "Application Received!" and "Congrats on applying!"
                          r"\bapplication (received|submitted)!|congrat(s|ulations),? on applying|"
                          # Workday's modal (Intel 2026-12-15): "Application Submitted / Search for More Jobs / You
                          # have no more tasks", URL .../jobTasks/completed/application
                          r"\bapplication submitted\b.{0,80}(no more tasks|search for more jobs)|jobtasks/completed/application|"
                          # Ashby (Air Space Intelligence 2026-12-15): "Success / Thank you! Your submission has been received!"
                          r"\bsuccess\b.{0,40}your submission has been received",
                          re.I | re.S)
ERROR_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none'; };
  const errs = [...document.querySelectorAll('[role=alert], .error, .error-message, [class*=error], [data-automation-id=errorMessage], [aria-invalid=true]')]
    .filter(vis).map(e => (e.innerText || e.getAttribute('aria-label') || e.name || '').replace(/\s+/g, ' ').trim())
    // screen-reader announcements are not errors: Workday's "Search for Jobs page is loaded" (Proofpoint, 2026-12-02)
    .filter(t => t && !/page is loaded|loading complete|successfully uploaded/i.test(t));
  const cap = [...document.querySelectorAll('iframe')].some(f => vis(f) && /recaptcha\/(api2|enterprise)\/bframe|hcaptcha.*challenge|challenges\.cloudflare|captcha-delivery|arkoselabs/i.test(f.src || '')
      && f.getBoundingClientRect().height > 100);
  const codeBox = [...document.querySelectorAll('input')].some(i => vis(i) && i.type !== 'hidden' &&
      /code|otp|one.?time|passcode|verif|security/i.test([i.name, i.id, i.placeholder, i.getAttribute('aria-label'),
        i.getAttribute('autocomplete'), (i.labels && i.labels[0] && i.labels[0].innerText) || ''].join(' ')));
  // the start AND the end of the page: Workday's "Congratulations! Thank you for applying" dialog comes after a long
  // job list (Proofpoint, 2026-12-02)
  const body = document.body.innerText || '';
  return {errors: [...new Set(errs)].slice(0, 8), captcha: cap, code_box: codeBox,
          text: body.length > 7000 ? body.slice(0, 4000) + '\n' + body.slice(-3000) : body};
}"""
# A post-submit "we emailed you a code" step (Greenhouse security code and the like): Alex pastes it (presence.py).
CODE_TEXT = re.compile(r"(security|verification|confirmation|one[- ]time) code|enter the (\d+[- ]character )?code|"
                       r"we('ve| have)? (just )?(sent|emailed) (you )?(a|an|the) (code|email)|check your email for", re.I)
FOCUS_CODE_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const i = [...document.querySelectorAll('input')].find(i => vis(i) && i.type !== 'hidden' &&
      /code|otp|one.?time|passcode|verif|security/i.test([i.name, i.id, i.placeholder, i.getAttribute('aria-label'),
        i.getAttribute('autocomplete'), (i.labels && i.labels[0] && i.labels[0].innerText) || ''].join(' ')));
  if (i) { i.scrollIntoView({block: 'center'}); i.focus(); }
  return !!i;
}"""


def settings(cfg: Config) -> dict[str, Any]:
    sec = cfg.get("auto_submit")
    d = dict(DEFAULTS)
    if sec is not None:
        d.update(sec.to_dict() if hasattr(sec, "to_dict") else dict(sec))
    return d


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


_TITLE_NOISE = {"intern", "interns", "internship", "summer", "fall", "spring", "winter", "2026", "2027", "2028",
                "the", "and", "of", "a", "an", "in", "for", "co", "op", "program"}


def same_role(company_a: str, title_a: str, company_b: str, title_b: str) -> bool:
    """The same posting under two names (Samsung "Intern, AI Storage Systems Engineering" and Samsung Semiconductor
    "AI Storage Systems Engineering Intern", 2026-12-02): the company's first word and the title's words in any
    order, internship and season words left out."""
    ca, cb = _norm(company_a).split(), _norm(company_b).split()
    if not ca or not cb or ca[0] != cb[0]:
        return False
    wa = set(_norm(title_a).split()) - _TITLE_NOISE
    wb = set(_norm(title_b).split()) - _TITLE_NOISE
    return bool(wa) and wa == wb


def _today_count(conn: sqlite3.Connection) -> int:
    day = now_local_iso()[:10]
    return int(conn.execute("SELECT COUNT(*) FROM app_events WHERE event='auto_submitted' AND substr(ts_local,1,10)=?",
                            (day,)).fetchone()[0])


_FOREIGN = re.compile(
    r"\b(canada|toronto|vancouver|montr\S*al|ottawa|calgary|waterloo|ontario|british columbia|quebec|"
    r"united kingdom|\buk\b|england|london|ireland|dublin|germany|munich|berlin|france|paris(?!,\s*tx)|"
    r"netherlands|amsterdam|switzerland|zurich|india|bangalore|bengaluru|hyderabad|pune|mexico|brazil|"
    r"israel|tel aviv|singapore|china|shanghai|beijing|japan|tokyo|korea|taiwan|australia|sydney|poland|"
    r"spain|italy|sweden|denmark|costa rica|philippines|vietnam)\b", re.I)
_US_MARK = re.compile(r"united states|\busa?\b|\bu\.s\.|,\s*(A[LKZR]|C[AOT]|D[EC]|FL|GA|HI|I[DLNA]|K[SY]|LA|"
                      r"M[EDAINSOT]|N[EVHJMYCD]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[TA]|W[AVIY])\b", re.I)


def us_job(locations: Any) -> bool:
    """False when the posting lists a foreign place and no U.S. one ("Remote" alone says nothing either way)."""
    try:
        locs = json.loads(locations) if isinstance(locations, str) else list(locations or [])
    except (ValueError, TypeError):
        locs = [str(locations)]
    locs = [str(l) for l in locs if l]
    if not locs:
        return True
    if any(_US_MARK.search(l) for l in locs):
        return True
    return not any(_FOREIGN.search(l) for l in locs)


def _filled_page_text(app: Application) -> str:
    """The filled form's question text, from the lane's field rows and page lines and the independent Review read
    (never the session's own notes, which name questions that are NOT there). "" when nothing was read."""
    parts = []
    snap = read_json(app.workdir / "chrome_snapshot.json", None) or {}
    for r in snap.get("fields") or []:
        parts.append(str(r[1]) if isinstance(r, list) and len(r) > 1 else str((r or {}).get("label") or ""))
    parts += [str(x) for x in snap.get("lines") or []]
    rv = read_json(app.workdir / "review_snapshot.json", None)
    if rv:
        parts.append(json.dumps(rv.get("pages") if isinstance(rv, dict) else rv, ensure_ascii=False, default=str))
    return _norm_words(" ".join(parts)) if any(parts) else ""


def _question_label(app: Application, qid: str) -> str:
    for q in read_json(app.workdir / "questions.json", None) or []:
        if isinstance(q, dict) and q.get("id") == qid:
            return str(q.get("label") or "")
    return ""


def _on_page(label: str, page: str) -> bool:
    """Is this question on the filled form? A question with no known label counts as there (it holds)."""
    key = _norm_words(label)[:80]
    return not key or key in page


def gate(cfg: Config, conn: sqlite3.Connection, app: Application, report: FillReport | None = None, *,
         lane: str = "smartapply") -> list[str]:
    """Every reason this application may not be submitted without review. Empty = it may.
    lane "chrome": filled in Alex's own Chrome by the Claude in Chrome lane (no SmartApply tab, no
    after-typing answer check; its prechecks read the lane's saved snapshot instead)."""
    s = settings(cfg)
    why: list[str] = []
    ats = app.ats or ""
    if paused():
        why.append("paused (smartapply resume)")
    if not ats_enabled(s, ats):
        why.append(f"automatic submit is off for {ats or 'this site'} (config auto_submit.enabled_ats)")
    if lane == "smartapply" and ats in CHROME_LANE_ATS:
        why.append(f"{ats} cannot be submitted from the SmartApply browser (Claude in Chrome lane)")
    if app.state != AppState.READY_FOR_REVIEW:
        why.append(f"state is {app.state.value}, not ready_for_review")
    rep = report.to_dict() if report is not None else (read_json(app.fill_report_path, None) or {})
    # a refused click on an "Apply now" link is the guard working, not a form field (Amazon, 2026-12-02)
    bad = [f for f in rep.get("fields") or [] if f.get("status") in ("failed", "left_for_human")
           and not str(f.get("note") or "").startswith("submit-like label")]
    if bad:
        why.append(f"{len(bad)} field(s) failed or left for Alex")
    packet = read_json(app.answers_path, None) or {}
    unanswered = list(packet.get("unanswered_required") or [])
    page = _filled_page_text(app) if lane == "chrome" else ""
    if page:
        unanswered = [q for q in unanswered if _on_page(_question_label(app, q), page)]
    if unanswered:
        why.append(f"{len(unanswered)} required question(s) unanswered")
    low = [a for a in packet.get("answers") or [] if a.get("value") not in (None, "", []) and a.get("source") != "skip"
           and float(a.get("confidence", 1.0)) < float(s["min_confidence"])]
    if low:
        why.append(f"{len(low)} answer(s) below confidence {s['min_confidence']}")
    a1 = read_json(app.workdir / "audit.json", None) or {}
    # Chrome lane on a site with no question reader (Workable, SmartRecruiters, iCIMS): nothing was drafted ahead,
    # so the screenshot-free final check over the filled form is the answer check
    no_draft = lane == "chrome" and not (packet.get("answers") or packet.get("unanswered_required"))
    a1_status = a1.get("status")
    if page and a1_status == "flagged" and not any(_on_page(str(f.get("label") or ""), page)
                                                   for f in a1.get("flagged") or []):
        a1_status = "clean"     # every flagged draft answer is for a question the form never showed
    if not no_draft and a1_status not in ("clean", "fixed"):
        why.append(f"answer check before typing: {a1_status or 'not run'}")
    a2 = read_json(app.workdir / "audit_fill.json", None) or {}
    if lane == "smartapply" and a2.get("status") != "clean":
        why.append(f"answer check after typing: {a2.get('status') or 'not run'}")
    for r in conn.execute("SELECT id, company, title FROM applications WHERE state='applied' AND id != ?", (app.id,)):
        if (_norm(r["company"]) == _norm(app.company) and _norm(r["title"]) == _norm(app.title)) \
                or same_role(r["company"], r["title"], app.company, app.title):
            why.append("an application to this company and title is already marked applied")
            break
    # the same posting twice in flight (two list entries for one job): the earlier application goes first
    for r in conn.execute("SELECT id, company, title FROM applications WHERE id < ? AND state IN "
                          "('queued','prefetched','drafted','filling','ready_for_review','needs_human','self_apply')",
                          (app.id,)):
        if same_role(r["company"], r["title"], app.company, app.title):
            why.append(f"application {r['id']} to the same role is still open")
            break
            break
    try:
        with intake.open_pipeline_db(cfg) as pconn:
            row = intake.pipeline_job(pconn, app.job_id)
            flags = (row["flags"] or "") if row is not None else ""
            if "do_not_apply" in flags or "applied" in flags.replace("do_not_apply", ""):
                why.append(f"pipeline flags: {flags}")
            # U.S. jobs only (Alex, 2026-12-01): an uncertain location waits for him too
            if "non_us_location" in flags or "location_unknown" in flags:
                why.append(f"location not confirmed U.S.: {flags}")
            elif row is not None and not us_job(row["locations"]):
                # the posting's own locations, not only the pipeline's flags (NVIDIA 429/541 in Canada, 2026-12-08)
                why.append(f"location not U.S.: {row['locations']}")
    except Exception as e:  # noqa: BLE001
        why.append(f"pipeline unreadable: {e}")
    # 0 or null = no daily cap (Alex, 2026-12-02: "we can do it unlimited"); the weekly usage brake still applies
    if int(s.get("max_per_day") or 0) > 0 and _today_count(conn) >= int(s["max_per_day"]):
        why.append(f"{s['max_per_day']} automatic submits already today")
    if lane == "smartapply" and not app.target_id:
        why.append("no tab")
    return why


# Any other site (the browser agent's): a button whose whole text says submit. "Apply" alone is not enough there,
# because on many career sites it opens the form rather than sending it.
GENERIC_SUBMIT = ["button[type=submit]", "input[type=submit]", "button", "[role=button]"]
GENERIC_WORDS = re.compile(r"^\s*submit( (my |your )?application)?\s*$", re.I)


def _submit_button(page: Page, ats: str):
    """The one visible submit control of the application form, or None."""
    known = SUBMIT_SELECTORS.get(ats)
    words = SUBMIT_WORDS if known else GENERIC_WORDS
    for sel in known or GENERIC_SUBMIT:
        loc = page.locator(sel)
        cands = []
        for i in range(min(loc.count(), 40 if not known else 6)):
            el = loc.nth(i)
            try:
                text = el.inner_text(timeout=2000) or el.get_attribute("value", timeout=2000) or ""
                if el.is_visible() and words.match(text):
                    cands.append(el)
            except Exception:  # noqa: BLE001
                continue
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            return None          # ambiguous: never guess which button sends the application
    return None


def _await_outcome(page: Page, ats: str, timeout_s: float) -> tuple[str, dict]:
    deadline = time.time() + timeout_s
    seen_errors: list[str] = []
    t_errors = None
    while time.time() < deadline:
        time.sleep(1.0)
        try:
            url = page.url
            if applied.url_confirms(ats, url):
                return "confirmed", {"url": url}
            st = page.evaluate(ERROR_JS)
        except Exception as e:  # noqa: BLE001  (navigation in progress)
            log.debug("outcome probe: %s", e)
            continue
        if CONFIRM_TEXT.search(st.get("text") or ""):
            return "confirmed", {"url": url, "text": CONFIRM_TEXT.search(st["text"]).group(0)}
        if st.get("captcha"):
            return "captcha", {"url": url}
        if st.get("code_box") and CODE_TEXT.search(st.get("text") or ""):
            return "code", {"url": url}
        if st.get("errors"):
            seen_errors = st["errors"]
            t_errors = t_errors or time.time()
            if time.time() - t_errors > 6:       # errors that stay are real (a spinner's transient ones do not)
                return "error", {"url": url, "errors": seen_errors}
        else:
            t_errors = None
    return "unconfirmed", {"url": page.url, "errors": seen_errors}


def _prechecks(cfg: Config, conn: sqlite3.Connection, app: Application, page: Page, snap: dict | None,
               notes: list[dict] | None = None) -> list[dict]:
    """Right before the click (Alex, 2026-12-02): the free exact-fact check (form_check), then one cheap model pass
    over the whole form with screenshots (final_check; 10 of 13 real problems, 0 false alarms in the 2026-12-01
    reviewer test). Any problem holds the application for Alex; a check that cannot run holds it too."""
    from . import audit, final_check, form_check
    from .answers import job_context
    from .profile import load_profile
    profile = load_profile(cfg.profile_path)
    found = form_check.problems(profile, snap, work_rows=role_work_rows(app))
    if found:
        tracker.note(conn, app.id, "precheck_form", {"problems": found[:8]})
        return [{**p, "severity": "wrong"} for p in found]
    out = app.workdir / "final_check"
    out.mkdir(parents=True, exist_ok=True)
    shots = None
    try:
        png = out / "page.png"
        page.screenshot(path=str(png), full_page=True, timeout=30000)
        shots = final_check.tile(png)
    except Exception as e:  # noqa: BLE001
        log.info("final check screenshot failed for app %s: %s", app.id, e)
    job = intake.load_job_json(app)
    try:   # Micron (2026-12-02): "applied before?" Yes was called wrong because the check could not see the record
        from .answers import applied_before
        job = dict(job or {})
        job["_applied_before"] = applied_before(cfg, conn, app)
    except Exception as e:  # noqa: BLE001
        log.info("prior applications for app %s not read: %s", app.id, e)
    prompt = final_check.build_prompt(company=app.company, title=app.title, job_context=job_context(job, profile),
                                      requirements=audit.requirements_excerpt(job), profile_json=audit._profile_json(profile),
                                      truth=audit._truth_sources(app), snapshot=snap or {}, screenshots=shots,
                                      offered=_offered_options(app))
    res = final_check.run(cfg, prompt=prompt, workdir=out, log_path=out / "check.log", screenshots=shots)
    res["problems"] = _drop_profile_only_rows(app, profile, res.get("problems") or [])
    tracker.note(conn, app.id, "precheck_model", {k: res.get(k) for k in ("status", "problems", "cost_usd", "duration_s")})
    if res["status"] == "not_run":
        return [{"field": "final check", "value": "", "problem": f"did not run ({res.get('error')})"}]
    if notes is not None:   # the doubtful ones, for the one fix before Submit (2026-12-04)
        notes.extend(p for p in res["problems"] if p.get("severity") != "wrong")
    return [p for p in res["problems"] if p.get("severity") == "wrong"]


# ------------------------------------------------------------------ fix before Submit (Alex, 2026-12-04)
# A problem the last check names gets ONE cleanup-agent pass on the tab and the checks run again, instead of a hold.
# "Doubtful" notes are fixed too when they are about skills, education or work history (Bloomberg went in with "C" as
# its only skill). Counted apart from the cleanup A/B test (cost purpose and events "precheck_fix").
FIX_DOUBTFUL = re.compile(r"skill|educat|degree|school|universit|college|major|field of study|discipline|"
                          r"work|employ|experience|job title|employer|company", re.I)


def fix_items(problems: list[dict], max_items: int = 12) -> list[dict]:
    """Check problems -> rescue ITEMS for the agent. Page banners and checks that could not run are not fixable."""
    items: list[dict] = []
    for p in problems:
        field, problem = str(p.get("field") or ""), str(p.get("problem") or "")
        if field in ("page", "final check") or re.search(r"could not read the form|did not run", problem):
            continue
        sev = str(p.get("severity") or "wrong")
        items.append({"label": field[:200], "now": str(p.get("value") or "")[:200], "wanted": p.get("better_value"),
                      "what_went_wrong": f"check ({sev}): {problem}"[:300]})
    return items[:max_items]


REPEAT_PREFIX = "unchanged since an earlier check held it: "


def same_answer_as_last_hold(conn: sqlite3.Connection, app: Application, snap: dict | None) -> list[dict]:
    """A field an earlier check held this application for, still holding the very value it was held with. The model
    checks are not deterministic, so a refill that changed nothing could pass on a second roll (16 of 27 held
    applications went in that way by 2026-12-14). Such a field holds again until its value changes or Alex answers."""
    row = conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event='needs_human' AND detail LIKE "
                       "'%\"precheck\"%' ORDER BY id DESC LIMIT 1", (app.id,)).fetchone()
    if not row or not snap:
        return []
    try:
        problems = (json.loads(row[0]) or {}).get("problems") or []
    except (ValueError, TypeError):
        return []
    raw = snap.get("fields") or {}
    fields = raw.values() if isinstance(raw, dict) else \
        [{"label": r[1], "value": r[3]} for r in raw if isinstance(r, (list, tuple)) and len(r) >= 4]   # Chrome lane rows
    by_label = {_norm_words(str(f.get("label") or "")): _norm_words(str(f.get("value") or "")) for f in fields}
    notes = _job_notes_words(app)
    out = []
    for p in problems:
        text = str(p.get("problem") or "")
        repeat = text.startswith(REPEAT_PREFIX)
        while text.startswith(REPEAT_PREFIX):
            text = text[len(REPEAT_PREFIX):]
        if "severity" not in p or (repeat and not p.get("model_note")):
            # form_check's exact rules (no severity) run again on every check and are not rolls of a model: a value
            # they no longer flag is fine (Intel 2026-12-15: a fixed name-rule bug kept holding as "unchanged", and
            # each repeat, carrying a severity, was repeated again)
            continue
        lab, val = _norm_words(str(p.get("field") or "")), _norm_words(str(p.get("value") or ""))
        if lab and notes and lab in notes:
            # the job's own notes (alex_notes.md) settle this field, and the checks read them: an unchanged value
            # is the answer the notes asked for, not a lucky second roll (Nokia "State/Province Code" 2026-12-15)
            continue
        if lab and val and by_label.get(lab) == val:
            out.append({**p, "severity": "wrong", "model_note": True, "problem": REPEAT_PREFIX + text[:200]})
    return out


def _job_notes_words(app: Application) -> str:
    """The job's alex_notes.md as normalized words ('' when there is none)."""
    from .adapters.agent import JOB_NOTES
    try:
        p = Path(app.workdir) / JOB_NOTES
        return _norm_words(p.read_text(encoding="utf-8")) if app.workdir and p.exists() else ""
    except OSError:
        return ""


def _fix_settings(cfg: Config) -> dict:
    raw = cfg.get("precheck_fix")
    raw = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw or {})
    return {"enabled": True, "max_turns": 60, "max_items": 12, **raw}


def _fixed_already(conn: sqlite3.Connection, app_id: int) -> bool:
    """One fix per fill: a fix since the last fill started means the next hold stands."""
    row = conn.execute("SELECT MAX(id) FROM app_events WHERE app_id=? AND event IN ('filling','fill_started')",
                       (app_id,)).fetchone()
    since = row[0] or 0
    return conn.execute("SELECT 1 FROM app_events WHERE app_id=? AND event='precheck_fix_start' AND id>?",
                        (app_id, since)).fetchone() is not None


def _run_fix(cfg: Config, conn: sqlite3.Connection, app: Application, chrome, items: list[dict]) -> FillReport | None:
    """The cleanup agent fixes the listed fields on the live tab and returns to Review; the guard it armed is
    disarmed and the fill snapshot retaken so the gate's "form unchanged" test compares with the fixed form."""
    from .adapters.agent import AgentAdapter
    from .answers import AnswerPacket
    from .browser.guard import Guard
    from .filler import _snapshot_fill, load_questions
    from .profile import load_profile
    fs = _fix_settings(cfg)
    tracker.note(conn, app.id, "precheck_fix_start", {"items": items})
    try:
        profile = load_profile(cfg.profile_path)
        questions = load_questions(app)
        try:
            packet = AnswerPacket.load(app.answers_path)
        except Exception:  # noqa: BLE001
            packet = AnswerPacket({}, [])
        rep, res = AgentAdapter.run(cfg, conn, app, profile, app.target_id, questions, packet,
                                    max_turns=int(fs["max_turns"]), rescue=items, precheck_fix=True)
    except Exception as e:  # noqa: BLE001
        log.warning("fix before submit failed for app %s: %s", app.id, e)
        tracker.note(conn, app.id, "precheck_fix_done", {"status": "error", "error": f"{type(e).__name__}: {str(e)[:200]}"})
        return None
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        try:
            page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
            if page is not None:
                g = Guard(page, app.ats or "")
                if g.dom_armed():
                    g.disarm()
                _snapshot_fill(page, app)
        finally:
            browser.close()
    left = [f.label or f.name for f in rep.fields if f.status in ("failed", "left_for_human")]
    tracker.note(conn, app.id, "precheck_fix_done", {"status": rep.status, "reason": rep.reason, "left": left[:8],
                                                    "turns": res.num_turns, "subtype": res.subtype})
    return rep


def role_work_rows(app: Application) -> int | None:
    """How many employer rows this role's EXPERIENCE lists (projects excluded); None when unreadable."""
    try:
        role = intake.resolve_role_folder(app.role_folder)
        n = len([e for e in intake.parse_experience_entries(role.experience_md) if not e.is_project])
        return n or None
    except Exception:  # noqa: BLE001
        return None


def _drop_profile_only_rows(app: Application, profile, problems: list[dict]) -> list[dict]:
    """Work rows follow the role's EXPERIENCE, not the profile: a "missing row" for a profile job that this role's
    resume leaves out (Vision Lab: Visa and Saab 2026-12-04, where the fix agent then broke the form) is not a problem."""
    try:
        role = intake.resolve_role_folder(app.role_folder)
        text = _norm_words(role.experience_md.read_text(encoding="utf-8", errors="replace"))
        projects = [_norm_words(e.title) for e in intake.parse_experience_entries(role.experience_md)
                    if e.is_project and len(_norm_words(e.title)) > 8]
    except Exception:  # noqa: BLE001
        return problems
    if not text:
        return problems
    companies = [str(getattr(x, "company", "") or "") for x in (getattr(profile, "experiences", None) or [])]
    out = []
    for p in problems:
        blob = f"{p.get('field') or ''} {p.get('problem') or ''} {p.get('better_value') or ''}"
        if re.search(r"work|experience|employ|job history", f"{p.get('field') or ''} {p.get('problem') or ''}", re.I) \
                and re.search(r"missing|\badd\b|only \w+ (work|row|entr)|fourth|fifth|another row|\brows?\b", blob, re.I):
            named = [c for c in companies if c and _norm_words(c) in _norm_words(blob)]
            if named and all(_norm_words(c) not in text for c in named):
                log.info("app %s: dropped a check note about %s (not in this role's EXPERIENCE)", app.id, named)
                continue
            # a note that also names the rows already there (Intel 2026-12-15: "lists 4 entries (Acme Labs, ...) but
            # State University, Vision Lab is missing"): judged by the row it asks to add
            want = _norm_words(str(p.get("better_value") or ""))
            prob = _norm_words(str(p.get("problem") or ""))
            if want and any(pr in want for pr in projects):
                # "the form allows only three rows, so use the projects" (Intel 2026-12-15, Bracco 2026-11-15):
                # projects never go in a work row (AUDIT.md), whatever the model check rolls
                log.info("app %s: dropped a check note asking for a project in a work row", app.id)
                continue
            asked = [c for c in companies if c and _norm_words(c) in want] if want else \
                [c for c in companies if c and re.search(re.escape(_norm_words(c)) + r" (is |are |was )?(missing|absent|not)",
                                                         prob)]
            if asked and all(_norm_words(c) not in text for c in asked):
                log.info("app %s: dropped a check note asking for %s (not in this role's EXPERIENCE)", app.id, asked)
                continue
        out.append(p)
    return out


def _norm_words(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).split())


def _offered_options(app: Application) -> dict[str, list[str]]:
    """Label -> options of every choice question the prefetcher read (for the final check)."""
    try:
        qs = read_json(app.workdir / "questions.json", None) or []
    except Exception:  # noqa: BLE001
        return {}
    return {str(q.get("label"))[:200]: [str(o)[:120] for o in q.get("options")[:60]]
            for q in qs if isinstance(q, dict) and q.get("options") and q.get("type") in ("select", "multiselect", "radio")}


def submit_now(cfg: Config, conn: sqlite3.Connection, app: Application, chrome) -> str:
    """Click Submit on an application that passed the gate; returns the outcome
    (confirmed | captcha | error | unconfirmed | not_submitted). A check problem gets one fix and a re-check."""
    fs = _fix_settings(cfg)
    out = _submit_once(cfg, conn, app, chrome, may_fix=bool(fs["enabled"]) and not _fixed_already(conn, app.id))
    if isinstance(out, str):
        return out
    items, held = out
    rep = _run_fix(cfg, conn, tracker.load(conn, app.id), chrome, items)
    if rep is not None and rep.status == "ready_for_review":
        return _submit_once(cfg, conn, tracker.load(conn, app.id), chrome, may_fix=False)
    if not held:     # only doubtful notes and the fix did not finish: the checks decide again on the form as it is
        return _submit_once(cfg, conn, tracker.load(conn, app.id), chrome, may_fix=False)
    _hold_precheck(cfg, conn, tracker.load(conn, app.id), chrome, held)
    return "not_submitted"


def _hold_precheck(cfg: Config, conn: sqlite3.Connection, app: Application, chrome, held: list[dict]) -> None:
    from .filler import _label_tab
    from . import tabs
    tracker.needs_human(conn, app.id, "precheck", {"problems": held[:8]})
    first = held[0]
    try:
        with sync_playwright() as pw:
            browser = chrome.attach(pw)
            try:
                page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
                if page is not None:
                    _label_tab(page, tabs.label_for(app, tabs.Cause("fix", "check", f"check {first['field'][:40]}")))
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001
        log.debug("hold label failed for app %s: %s", app.id, e)
    notify.held_toast(cfg, app, f"check {first['field'][:40]}: {first['problem'][:70]}")


def _submit_once(cfg: Config, conn: sqlite3.Connection, app: Application, chrome, *, may_fix: bool):
    """One pass: checks, then the click. Returns the outcome, or (fix items, holding problems) when may_fix and the
    checks found something the cleanup agent can fix (nothing is held or clicked then)."""
    from .browser.guard import Guard
    from .filler import _label_tab, tab_label
    s = settings(cfg)
    ats = app.ats or ""
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        try:
            page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
            if page is None:
                tracker.note(conn, app.id, "auto_submit_skipped", {"why": "tab gone"})
                return "not_submitted"
            if Guard(page, ats).dom_armed():
                tracker.note(conn, app.id, "auto_submit_skipped", {"why": "guard still armed on the tab"})
                return "not_submitted"
            fill = read_json(app.workdir / "fill_snapshot.json", None)
            now = review_watch.snapshot_page(page)
            changed = [c for c in review_watch.diff(fill or {}, now or {}, ats) if c["kind"] != "added"] if fill and now else None
            if changed is None or changed:
                tracker.note(conn, app.id, "auto_submit_skipped",
                             {"why": "the form no longer matches the fill" if changed else "no fill snapshot",
                              "changes": (changed or [])[:5]})
                return "not_submitted"
            doubtful: list[dict] = []
            held = _prechecks(cfg, conn, app, page, now, notes=doubtful)
            # a check that is unsure holds too (2026-12-15: NVIDIA's Canada posting, "C" as the only skill and a
            # Bachelor's "highest education" were all only "doubtful" and went in); the fix pass tries them first
            if not may_fix:
                held = held + [{**p, "severity": "doubtful"} for p in doubtful]
            held = held + same_answer_as_last_hold(conn, app, now)
            if may_fix:
                items = fix_items(held + doubtful, int(_fix_settings(cfg)["max_items"]))
                # fix only when every holding problem is fixable (a page banner or a check that did not run is not)
                if items and (not held or len(fix_items(held, 99)) == len(held)):
                    return items, held
            if held:
                tracker.needs_human(conn, app.id, "precheck", {"problems": held[:8]})
                first = held[0]
                from . import tabs   # our answer was wrong: [FIX], never [YOU] (2026-12-02 night)
                _label_tab(page, tabs.label_for(app, tabs.Cause("fix", "check", f"check {first['field'][:40]}")))
                notify.held_toast(cfg, app, f"check {first['field'][:40]}: {first['problem'][:70]}")
                return "not_submitted"
            btn = _submit_button(page, ats)
            if btn is None:
                tracker.note(conn, app.id, "auto_submit_skipped", {"why": "no single visible submit button"})
                notify.held_toast(cfg, app, "no single submit button found")
                return "not_submitted"
            if paused():
                tracker.note(conn, app.id, "auto_submit_skipped", {"why": "paused"})
                return "not_submitted"
            if str(s.get("mode", "dry")) != "live":
                # dry-run day: every check passed and the button is known; stop one click short
                tracker.note(conn, app.id, "auto_submit_dry", {"url": page.url})
                _label_tab(page, f"[SUBMIT] {app.company} {re.sub(r'[-(,].*$', '', app.title or '')[:40]} (checks passed)")
                return "dry"
            tracker.note(conn, app.id, "auto_submit_click", {"url": page.url})
            clicked_at = time.time()
            btn.click(timeout=10000)
            outcome, detail = _await_outcome(page, ats, float(s["confirm_timeout_s"]))
            log.info("auto submit app %s (%s): %s %s", app.id, app.company, outcome, detail)
            if outcome == "confirmed":
                db.add_event(conn, app.id, "auto_submitted", detail=detail)
                applied.mark_applied(conn, cfg, app.id, source="auto_submit")
                title = re.sub(r"\s*[-(,].*$", "", app.title or "")[:40]
                _label_tab(page, f"[APPLIED] {app.company} {title}")
                notify.submitted_toast(cfg, app)
            else:
                reason = {"captcha": "captcha", "error": "submit_error", "code": "email_code"}.get(outcome, "submit_unconfirmed")
                tracker.needs_human(conn, app.id, reason, {"auto_submit": outcome, **detail})
                db.add_event(conn, app.id, "auto_submit_clicked_unconfirmed", detail={"outcome": outcome})
                rep = FillReport(status="needs_human", reason=reason)
                _label_tab(page, tab_label(app, rep))
                if outcome in ("captcha", "code"):
                    from . import presence
                    need = presence.Need(app.id, "captcha" if outcome == "captcha" else "code", clicked_at)
                    presence.request(cfg, conn, need, popper_in(cfg, conn, chrome, browser))
                else:
                    notify.held_toast(cfg, app, REASON_TEXT.get(reason, reason))
            return outcome
        finally:
            browser.close()


REASON_TEXT = {"submit_error": "the form showed errors after Submit", "submit_unconfirmed": "Submit clicked, no confirmation seen"}


def popper_in(cfg: Config, conn: sqlite3.Connection, chrome, browser, *, code_wait_s: float = 150):
    """A presence popper for SmartApply-browser applications on an attached `browser`: brings the window up on the
    side monitor; for an email code it first reads the newest code mail since the click (Gmail, read-only), puts the
    code on the clipboard and focuses the code box. Alex pastes; nothing here types it."""
    from datetime import datetime

    from . import mail, presence

    def pop(need) -> bool:
        app = tracker.load(conn, need.app_id)
        page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
        if page is None:
            return False
        if need.kind == "code":
            got = mail.find_code(cfg, app.company, since=datetime.fromtimestamp(need.since).astimezone(),
                                 timeout_s=code_wait_s)
            if not got:
                return False          # no mail yet: it stays waiting and is tried again
            if not presence.copy_to_clipboard(got[0]):
                return False
            tracker.note(conn, app.id, "code_on_clipboard", {"mail": got[1].subject[:120]})
        chrome.pop_up(browser, app.target_id, slot=app.id)
        if need.kind == "code":
            try:
                page.evaluate(FOCUS_CODE_JS)
            except Exception as e:  # noqa: BLE001
                log.debug("focus code box failed: %s", e)
        notify.need_you_toast(cfg, app, need.kind)
        return True
    return pop


def is_dry(cfg: Config) -> bool:
    return str(settings(cfg).get("mode", "dry")) != "live"


def dry_checks(cfg: Config, conn: sqlite3.Connection, app: Application, chrome, why: list[str]) -> None:
    """Dry mode only (Alex, 2026-12-02: a dry run shows everything that would have happened): run both double checks
    on a form the gate held, or a fill that left something for him, and record what they found and which button
    would be clicked. Changes no state, clicks nothing; never raises."""
    try:
        with sync_playwright() as pw:
            browser = chrome.attach(pw)
            try:
                page = chrome.page_for_target(browser, app.target_id) if app.target_id else None
                if page is None:
                    tracker.note(conn, app.id, "dry_run", {"gate": why[:6], "checks": "tab gone"})
                    return
                snap = review_watch.snapshot_page(page)
                problems = _prechecks(cfg, conn, app, page, snap)
                btn = _submit_button(page, app.ats or "")
                text = ""
                if btn is not None:
                    try:
                        text = (btn.inner_text(timeout=2000) or btn.get_attribute("value", timeout=2000) or "").strip()
                    except Exception:  # noqa: BLE001
                        text = "?"
                tracker.note(conn, app.id, "dry_run", {"gate": why[:6], "problems": problems[:8],
                                                       "submit_button": text or None})
            finally:
                browser.close()
    except Exception as e:  # noqa: BLE001
        log.warning("dry checks failed for app %s: %s", app.id, e)
        try:
            tracker.note(conn, app.id, "dry_run", {"gate": why[:6], "error": f"{type(e).__name__}: {str(e)[:200]}"})
        except Exception:  # noqa: BLE001
            pass


def maybe_submit(cfg: Config, conn: sqlite3.Connection, app: Application, chrome, report: FillReport | None = None) -> str | None:
    """Called after a fill that ended on Review. Submits only when the gate passes; never raises."""
    try:
        if not settings(cfg)["enabled_ats"]:
            return None                       # off everywhere: no gate bookkeeping at all
        why = gate(cfg, conn, app, report)
        if why:
            tracker.note(conn, app.id, "auto_submit_held", {"why": why[:6]})
            try:   # the tab said "[SUBMIT]" while the gate held it (6 of 6 on 2026-12-02): relabel it by the hold's cause
                from . import tabs
                tabs.relabel(chrome, conn, app.id)
            except Exception as e:  # noqa: BLE001
                log.debug("relabel after hold failed for app %s: %s", app.id, e)
            if not any(w.startswith(("paused", "automatic submit is off")) for w in why):
                notify.held_toast(cfg, app, why[0])
                if is_dry(cfg):
                    dry_checks(cfg, conn, app, chrome, why)
            return None
        return submit_now(cfg, conn, app, chrome)
    except Exception as e:  # noqa: BLE001
        log.exception("auto submit failed for app %s", app.id)
        try:
            tracker.note(conn, app.id, "auto_submit_error", {"error": f"{type(e).__name__}: {str(e)[:200]}"})
        except Exception:  # noqa: BLE001
            pass
        return None
