"""Filling one application: prefetch questions, draft and check answers, open a background tab, arm the guard, run the
adapter, record every field, hand off. Also the phase-0 dry run that proves the guard on a live page."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Any

from playwright.sync_api import Browser, Page, sync_playwright

from . import audit, db, tracker
from .adapters import for_ats
from .answers import AnswerPacket, build_packet
from .browser.actions import Actions, Refused
from .browser.chrome import Chrome, foreground_window_handle
from .browser.guard import SUBMIT_TEXT, Guard
from .config import Config
from .log import get_logger
from .models import Application, AppState, FillReport, Question
from .prefetch import prefetch_questions
from .profile import Profile
from .util import read_json, write_json

log = get_logger("filler")


# ---------------------------------------------------------------- stages

def stage_prefetch(cfg: Config, conn, app: Application) -> list[Question] | None:
    from .prefetch.workday import PostingGone
    try:
        qs = prefetch_questions(app)
    except PostingGone as e:
        tracker.fail(conn, app.id, "posting_gone", {"stage": "prefetch", "error": str(e)[:300]})
        raise
    except Exception as e:  # noqa: BLE001
        tracker.needs_human(conn, app.id, "adapter_error", {"stage": "prefetch", "error": str(e)[:300]})
        raise
    if qs is not None:
        write_json(app.questions_path, [q.to_dict() for q in qs])
    # a prefetcher may have discovered parameters (Greenhouse board token for an embedded posting)
    db.update_application(conn, app.id, ats_params=app.ats_params, tenant=app.tenant)
    tracker.transition(conn, app.id, AppState.PREFETCHED, "prefetched",
                       detail={"questions": len(qs) if qs is not None else None})
    return qs


def load_questions(app: Application) -> list[Question]:
    return [Question.from_dict(d) for d in (read_json(app.questions_path, []) or [])]


def stage_draft(cfg: Config, conn, app: Application, profile: Profile, questions: list[Question], *,
                use_claude: bool = True) -> AnswerPacket:
    packet = build_packet(cfg, conn, app, profile, questions, use_claude=use_claude)
    tracker.transition(conn, app.id, AppState.DRAFTED, "drafted",
                       detail={"answers": len(packet.answers), "unanswered_required": packet.unanswered_required,
                               "claude_cost_usd": packet.claude_cost_usd})
    return packet


def _same_form(current: str, wanted: str) -> bool:
    """Greenhouse redirects boards.greenhouse.io to job-boards.greenhouse.io: the same form, not a reason to reload."""
    def norm(u: str) -> str:
        return re.sub(r"^https?://(www\.|job-)?", "", u or "").split("?")[0][:40]
    # SmartRecruiters: the posting's "I'm interested" opens oneclick-ui behind a DataDome CAPTCHA that every new
    # navigation re-asks; a refill after Alex passed it continues in the tab (LinkedIn, ServiceNow, 2026-10-30)
    m = re.match(r"https?://jobs\.smartrecruiters\.com/([^/?#]+)/", wanted or "")
    if m and re.match(rf"https?://jobs\.smartrecruiters\.com/oneclick-ui/company/{re.escape(m.group(1))}/", current or ""):
        return True
    # the posting's own apply step on the same host, found by its long numeric id (TikTok: /search/<id> is the
    # posting, /resume/<id>/apply the form behind a sign-in; 2026-10-30)
    host = lambda u: re.sub(r"^https?://(www\.)?", "", u or "").split("/")[0]
    ids = re.findall(r"\d{10,}", wanted or "")
    if ids and host(current) == host(wanted) and any(i in (current or "") for i in ids):
        return True
    return norm(current).startswith(norm(wanted)[:30])


def _prenavigate(chrome: Chrome, app: Application, url: str) -> None:
    """Load the form into a reused tab before Playwright attaches (see Chrome.navigate_raw)."""
    t = chrome.tab(app.target_id) if app.target_id else None
    # a single-page form left open goes stale (Lever answers Submit with "There was an error verifying your
    # application" once its verification token expires, 2026-11-13), and a refill on the same URL used to keep that
    # page: those forms are always loaded fresh. Workday drafts live on the server and are never reloaded here.
    stale_ok = (app.ats or "") not in ("lever", "greenhouse", "ashby")
    if t and (not _same_form(t.get("url", ""), url) or not stale_ok):
        try:
            chrome.navigate_raw(app.target_id, url)
        except Exception as e:  # noqa: BLE001
            log.info("app %s: raw navigation failed (%s); Playwright navigates instead", app.id, e)


def _open_or_reuse(chrome: Chrome, browser: Browser, app: Application, url: str,
                   before_nav: Callable[[Page], None] | None = None) -> tuple[Page, str]:
    """Reuse the application's tab when it still exists in a window we may use; otherwise a new background tab.
    `before_nav` runs on a reused tab before it is navigated (the guard is armed there, see stage_fill)."""
    if app.target_id and chrome.tab(app.target_id):
        page = chrome.page_for_target(browser, app.target_id)
        if page is not None and chrome.ensure_parked(browser, app.target_id):
            if not _same_form(page.url, url):
                if before_nav is not None:
                    before_nav(page)
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            return page, app.target_id
        log.info("app %s: its window is minimized (Alex's); opening a fresh parked window", app.id)
    return chrome.open_background_tab(browser, url)


def _fill_external(cfg: Config, conn, app: Application, profile: Profile, chrome: Chrome, adapter_cls,
                   questions: list[Question], packet: AnswerPacket) -> FillReport:
    """The Claude fallback agent: open the tab, disconnect, let the agent's own MCP server own the tab (and arm the
    guard there), then re-attach to read back and make sure nothing is left armed."""
    from .browser.guard import Guard as _Guard
    url = adapter_cls.start_url(app, questions)
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        page, tid = _open_or_reuse(chrome, browser, app, url)
        db.update_application(conn, app.id, target_id=tid, tab_url=url)
        page.wait_for_load_state("domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        browser.close()   # the sync API cannot serve routes while blocked in subprocess; the server arms its own
    try:
        report, _res = adapter_cls.run(cfg, conn, app, profile, tid, questions, packet)
    except Exception as e:  # noqa: BLE001
        log.exception("agent adapter crashed on app %s", app.id)
        report = FillReport(status="needs_human", reason="adapter_error", notes=[f"{type(e).__name__}: {str(e)[:200]}"])
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        page = chrome.page_for_target(browser, tid)
        if page is None:
            report.notes.append("WARNING: the application tab is gone")
            if report.status == "ready_for_review":
                report.status, report.reason = "needs_human", "adapter_error"
        else:
            g = _Guard(page, app.ats)
            if g.dom_armed():          # the server was killed before its disarm; clean up now instead of waiting the TTL
                g.disarm()
                report.notes.append("guard left armed by the agent server; disarmed on read-back")
            _check_fill(cfg, conn, app, profile, report, packet)
            _snapshot_fill(page, app)
            db.update_application(conn, app.id, tab_url=page.url)
            _label_tab(page, tab_label(app, report))
            _present(chrome, browser, tid, app.id, report, cfg=cfg, conn=conn)
        browser.close()
    return report


def stage_fill(cfg: Config, conn, app: Application, profile: Profile, chrome: Chrome, questions: list[Question],
               packet: AnswerPacket) -> FillReport:
    adapter_cls = for_ats(app.ats)
    if adapter_cls is None:
        tracker.needs_human(conn, app.id, "unknown_site", {"ats": app.ats})
        return FillReport(status="needs_human", reason="unknown_site")
    tracker.transition(conn, app.id, AppState.FILLING, "filling")
    chrome.ensure()
    report: FillReport
    if getattr(adapter_cls, "external", False):
        report = _fill_external(cfg, conn, app, profile, chrome, adapter_cls, questions, packet)
        return _finish_fill(conn, app, report)
    _prenavigate(chrome, app, adapter_cls.start_url(app, questions))
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        url = adapter_cls.start_url(app, questions)   # hosted form vs embedded posting
        # A reused tab is armed before it navigates: registering the guard's routes on the same connection right
        # after a navigation that loads reCAPTCHA iframes never returns (Stripe and Pinterest refills, 2026-10-06:
        # Page.route hung for 13 minutes). Routes set before the navigation carry over and arm every new frame.
        armed: dict[str, Guard] = {}

        def _arm_first(p: Page) -> None:
            armed["g"] = Guard(p, app.ats, ttl_ms=int(cfg.guard.ttl_ms))
            armed["g"].arm()

        page, tid = _open_or_reuse(chrome, browser, app, url, before_nav=_arm_first)
        chrome.activate_tab(browser, tid)    # active tab of a parked window: full frame rate (see chrome.py)
        db.update_application(conn, app.id, target_id=tid, tab_url=url)
        page.wait_for_load_state("domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        guard = armed.get("g")
        if guard is None or guard.page is not page:
            guard = Guard(page, app.ats, ttl_ms=int(cfg.guard.ttl_ms))
            guard.arm()
        else:
            guard._inject_now()          # the DOM blocker on the new document (the init script covers it too)
        adapter = adapter_cls(cfg, conn, app, profile, page,
                              Actions(page, ats=app.ats, guard=guard, review_reached=None, upload_dir=app.workdir))
        adapter.act.review_reached = adapter.review_reached
        try:
            report = adapter.fill(questions, packet)
        except Refused as e:
            report = FillReport(status="needs_human", reason="adapter_error", notes=[f"refused: {e}"])
        except Exception as e:  # noqa: BLE001
            log.exception("adapter crashed on app %s", app.id)
            report = FillReport(status="needs_human", reason="adapter_error", notes=[f"{type(e).__name__}: {str(e)[:200]}"])
        report.notes.append(f"guard aborted {len(guard.aborted)} request(s)")
        clean = guard.disarm()
        if not clean:
            report.notes.append("WARNING: guard did not disarm cleanly")
        _check_fill(cfg, conn, app, profile, report, packet)
        _snapshot_fill(page, app)
        db.update_application(conn, app.id, tab_url=page.url)
        _label_tab(page, tab_label(app, report))
        _present(chrome, browser, tid, app.id, report, cfg=cfg, conn=conn)
        browser.close()   # disconnect only; the tab stays for Alex
    report = _maybe_rescue(cfg, conn, app, profile, chrome, tid, questions, packet, report)
    return _finish_fill(conn, app, report)


# ---------------------------------------------------------------- cleanup by the browser agent (2026-11-10)

# what a script could not operate, as opposed to a question that is Alex's to answer
MECHANICAL = re.compile(r"Error|Timeout|no option|no prompt option|no checkbox|no yes/no|read-back|did not stick|"
                        r"server copy|unexpected control|did not create|not in the prefetch|no answer available|"
                        r"wrapper vanished|not shown on the form|mismatch|: error$", re.I)
HUMAN = re.compile(r"^check:|knock-out|must be chosen by Alex|tick it yourself|yourself|his to|Alex's|password|"
                   r"essay|attach this file|CAPTCHA", re.I)


def rescue_items(report: FillReport, packet: AnswerPacket) -> tuple[list[dict], list[str]]:
    """(items the browser agent could finish, labels that are Alex's). Only a fill whose every leftover is
    mechanical is worth a cleanup run: anything of his means he opens the tab anyway."""
    items: list[dict] = []
    his: list[str] = []
    for f in report.fields:
        if f.status not in ("failed", "left_for_human") or (f.label or f.name) == "page":
            continue
        note = f.note or ""
        if HUMAN.search(note) or not MECHANICAL.search(note):
            his.append(f.label or f.name)
            continue
        a = packet.answers.get(f.name)
        wanted = f.intended if f.intended not in (None, "", []) else (a.value if a is not None and not a.needs_human else None)
        items.append({"label": (f.label or f.name)[:200], "wanted": wanted, "what_went_wrong": note[:200]})
    return items, his


# arm B of the A/B test (rescue_ab.py): only these stay his; everything else, answer-check complaints included,
# goes to the agent, which picks the closest honest option under his standing rules
HIS_ONLY = re.compile(r"knock-out|must be chosen by Alex|tick it yourself|password|essay|attach this file|CAPTCHA|"
                      r"e-?signature|attestation|cut off|truncated|only he|reserved for Alex", re.I)


def rescue_items_wide(report: FillReport, packet: AnswerPacket) -> tuple[list[dict], list[str], list[str]]:
    """(items for the agent, labels that stay his, the page's error texts as context) for arm B."""
    items: list[dict] = []
    his: list[str] = []
    page_errors: list[str] = []
    for f in report.fields:
        if f.status not in ("failed", "left_for_human"):
            continue
        note = f.note or ""
        if (f.label or f.name) == "page":
            page_errors.append(note[:300])
            continue
        if HIS_ONLY.search(note) or HIS_ONLY.search(f.label or ""):
            his.append(f.label or f.name)
            continue
        a = packet.answers.get(f.name)
        wanted = f.intended if f.intended not in (None, "", []) else (a.value if a is not None and not a.needs_human else None)
        if note.lower().startswith("check:"):
            wanted = None          # the answer check said the drafted value is wrong: choose again under the rules
        items.append({"label": (f.label or f.name)[:200], "wanted": wanted, "what_went_wrong": note[:200]})
    return items, his, page_errors


def _clear_rescued_unanswered(app: Application, questions: list[Question], report: FillReport,
                              done_labels: set[str], agent_fields: list | None = None) -> None:
    """A rescue that reached Review answered the questions the draft had none for; answers.json still listed them
    as unanswered, so the submit gate held the form anyway (GE Appliances 614, 2026-12-03)."""
    ids = {f.name for f in report.fields if (f.label or f.name)[:200] in done_labels}
    ids |= {q.id for q in questions if (q.label or "")[:200] in done_labels}
    d = read_json(app.answers_path, None)
    if not d or not d.get("unanswered_required"):
        return
    # the agent names the element it typed into, and Workday ids carry the question id (Jabil 617, 2026-12-03)
    seen = " ".join(f"{f.label} {f.name}" for f in agent_fields or [] if f.status == "filled")
    ids |= {i for i in d["unanswered_required"] if i and i in seen}
    if (getattr(app, "ats", None) or "") == "workday":
        # Workday's Next refuses a page with an empty required question, so reaching Review proves every one of
        # them was answered (Jabil: the agent answered "relocation assistance" with a click it did not record)
        ids |= set(d["unanswered_required"])
    left = [i for i in d["unanswered_required"] if i not in ids]
    if left != d["unanswered_required"]:
        d["unanswered_required"] = left
        write_json(app.answers_path, d)


def _maybe_rescue(cfg: Config, conn, app: Application, profile: Profile, chrome: Chrome, tid: str,
                  questions: list[Question], packet: AnswerPacket, report: FillReport) -> FillReport:
    """A stuck fill may get one browser-agent pass on the same tab (config rescue). Arm A (current): only when every
    leftover is mechanical. Arm B (wide, rescue_ab.py): every leftover that is not truly his, with his rules, Workday
    hints and more turns. Never raises; the original report stands on any failure."""
    rc = cfg.get("rescue")
    rc = rc.to_dict() if hasattr(rc, "to_dict") else dict(rc or {})
    if not rc.get("enabled", True) or report.status != "needs_human" or report.reason not in ("adapter_error", "unanswered_required"):
        return report
    from . import rescue_ab
    abs_ = rescue_ab.settings(cfg)
    wide = rescue_ab.assign(cfg, conn, app.id, detail={"ats": app.ats, "reason": report.reason}) == "B"
    page_errors: list[str] = []
    if wide:
        items, his, page_errors = rescue_items_wide(report, packet)
        if not items or len(items) > abs_["wide_max_items"]:
            tracker.note(conn, app.id, "rescue_skipped", {"arm": "B", "items": len(items), "his": his[:8]})
            return report
        max_turns = abs_["wide_max_turns"]
    else:
        items, his = rescue_items(report, packet)
        if not items or his or len(items) > int(rc.get("max_items", 12)):
            tracker.note(conn, app.id, "rescue_skipped", {"arm": "A", "items": len(items), "his": his[:8]})
            return report
        max_turns = int(rc.get("max_turns", 60))
    from .adapters.agent import AgentAdapter
    tracker.note(conn, app.id, "rescue_start", {"items": items[:12], "arm": "B" if wide else "A", "his": his[:8]})
    try:
        rep2, res = AgentAdapter.run(cfg, conn, app, profile, tid, questions, packet, max_turns=max_turns,
                                     rescue=items, wide=wide, page_errors=page_errors, still_his=his)
    except Exception as e:  # noqa: BLE001
        log.warning("rescue run failed for app %s: %s", app.id, e)
        return report
    done_labels = {i["label"] for i in items}
    kept = [f for f in report.fields if (f.label or f.name)[:200] not in done_labels
            or f.status not in ("failed", "left_for_human")]
    if wide and rep2.status == "ready_for_review":
        # the agent moved past the pages whose error rows the first fill wrote (Sanofi 2026-12-03 reached Review
        # and was still held by a stale "page: error" row)
        kept = [f for f in kept if not ((f.label or f.name) == "page" and f.status in ("failed", "left_for_human"))]
    merged = FillReport(status=rep2.status, reason=rep2.reason, pages_completed=report.pages_completed,
                        fields=kept + rep2.fields,
                        notes=report.notes + ["rescue: " + "; ".join(rep2.notes[-3:])])
    if any(f.status in ("failed", "left_for_human") for f in merged.fields) and merged.status == "ready_for_review":
        merged.status, merged.reason = "needs_human", "unanswered_required"
    if merged.status == "ready_for_review":
        _clear_rescued_unanswered(app, questions, report, done_labels, rep2.fields)
    tracker.note(conn, app.id, "rescue_done", {"status": merged.status, "reason": merged.reason,
                                              "turns": res.num_turns, "subtype": res.subtype})
    with sync_playwright() as pw:
        browser = chrome.attach(pw)
        page = chrome.page_for_target(browser, tid)
        if page is not None:
            _check_fill(cfg, conn, app, profile, merged, packet)
            _snapshot_fill(page, app)
            db.update_application(conn, app.id, tab_url=page.url)
            _label_tab(page, tab_label(app, merged))
            _present(chrome, browser, tid, app.id, merged, cfg=cfg, conn=conn)
        browser.close()
    return merged


def _check_fill(cfg: Config, conn, app: Application, profile: Profile, report: FillReport, packet: AnswerPacket) -> None:
    """The answer check on what reached the page (audit.audit_fill); never breaks a fill."""
    if report.status not in ("ready_for_review", "needs_human") or not report.fields:
        return
    try:
        res = audit.audit_fill(cfg, conn, app, profile, report, packet, packet.job)
        if res.get("flagged"):
            tracker.note(conn, app.id, "audit_fill", {"flagged": res["flagged"][:6]})
    except Exception as e:  # noqa: BLE001
        log.warning("answer check after the fill failed for app %s: %s", app.id, e)


def _snapshot_fill(page: Page, app: Application) -> None:
    """What the form held when the fill ended, to compare with what Alex submits (review_watch)."""
    from . import review_watch
    try:
        review_watch.save_fill_snapshot(app, review_watch.snapshot_page(page))
    except Exception as e:  # noqa: BLE001
        log.debug("fill snapshot failed for app %s: %s", app.id, e)


REASON_LABELS = {"captcha": "solve the CAPTCHA", "login": "sign in", "verification_pending": "verify the email",
                 "submit_error": "the form showed errors on submit", "submit_unconfirmed": "check whether it submitted",
                 "posting_closed": "posting closed", "email_code": "paste the email code",
                 "unknown_site": "apply by hand", "adapter_error": "check the form"}


def tab_label(app: Application, report: FillReport) -> str:
    """The tab title Alex sorts his windows by (Alex, 2026-10-15: label every tab when a fill ends). Since
    2026-12-02 night the cause decides it (tabs.classify): [YOU] only for what is his, [FIX] for our failures,
    [CHECKING] for a form on Review that the submit gate has not judged yet (it was "[SUBMIT]", and none of six
    such tabs needed his click)."""
    from . import tabs
    cause = tabs.classify(report.status, report.reason, report, None, report.notes)
    return tabs.label_for(app, cause) or f"[DONE] {tabs.short_name(app)}"


def _label_tab(page: Page, label: str) -> None:
    """Set the title and keep it: single-page ATSs rewrite document.title on every step."""
    try:
        page.evaluate("""l => { document.title = l; window.__saWant = l; if (!window.__saLabel) {
            window.__saLabel = setInterval(() => { if (document.title !== window.__saWant) document.title = window.__saWant; }, 1500); } }""",
                      label)
    except Exception as e:  # noqa: BLE001
        log.debug("tab label failed: %s", e)


def _present(chrome: Chrome, browser: Browser, tid: str, app_id: int, report: FillReport | None = None, *,
             cfg: Config | None = None, conn=None) -> None:
    """The fill is over: the window goes on-screen behind everything (never activated), so its taskbar button works.
    A CAPTCHA stop pops the window up in front instead, because the challenge expires (Alex, 2026-10-30), but only
    while he is at the computer (presence.py, 2026-12-02); otherwise it waits on the presence list."""
    try:
        if report is not None and cfg is not None and conn is not None and _waits_for_code(report):
            # an email code in the middle of a fill (Samsung, Grainger, Ralliant, 2026-12-02): the same flow as after
            # Submit: the newest code mail is read, put on the clipboard and the box focused when he is here. Never typed.
            from . import presence, submit
            chrome.present(browser, tid, slot=app_id)
            presence.request(cfg, conn, presence.Need(app_id, "code", _fill_started(conn, app_id)),
                             submit.popper_in(cfg, conn, chrome, browser, code_wait_s=20))
            return
        if report is not None and report.reason == "captcha":
            if cfg is not None and conn is not None:
                import time as _t
                from . import presence, submit
                chrome.present(browser, tid, slot=app_id)
                presence.request(cfg, conn, presence.Need(app_id, "captcha", _t.time()),
                                 submit.popper_in(cfg, conn, chrome, browser))
                return
            chrome.pop_up(browser, tid, slot=app_id)
            return
        chrome.present(browser, tid, slot=app_id)
    except Exception as e:  # noqa: BLE001
        log.debug("present failed for app %s: %s", app_id, e)


def _waits_for_code(report: FillReport) -> bool:
    from . import tabs
    if report.status != "needs_human":
        return False
    return tabs.classify(report.status, report.reason, report, None, report.notes).sub == "code"


def _fill_started(conn, app_id: int) -> float:
    """When the last fill of this application started (a code mail is searched from there)."""
    import time as _t
    from datetime import datetime
    row = conn.execute("SELECT ts FROM app_events WHERE app_id=? AND event='filling' ORDER BY id DESC LIMIT 1",
                       (app_id,)).fetchone()
    try:
        return datetime.fromisoformat(row[0]).timestamp() - 60 if row else _t.time() - 1800
    except ValueError:
        return _t.time() - 1800


def _finish_fill(conn, app: Application, report: FillReport) -> FillReport:
    # the report is the whole truth about this fill: rows from an earlier fill (an agent run before the ATS behind a
    # short link was found) would otherwise linger in the dashboard and the tab label (Mercor, 2026-11-10)
    conn.execute("DELETE FROM fields WHERE app_id=?", (app.id,))
    for f in report.fields:
        db.record_field(conn, app.id, page=f.page, name=f.name, label=f.label, intended=f.intended, observed=f.observed,
                        status=f.status, note=f.note)
    write_json(app.fill_report_path, report.to_dict())
    if report.status == "ready_for_review":
        tracker.transition(conn, app.id, AppState.READY_FOR_REVIEW, "ready_for_review",
                           detail={"fields": len(report.fields), "notes": report.notes[:5]})
    else:
        tracker.needs_human(conn, app.id, report.reason or "adapter_error", {"notes": report.notes[:5]})
    return report


def fill_application(cfg: Config, conn, app: Application, profile: Profile, chrome: Chrome, *,
                     use_claude: bool = True, redo_answers: bool = False) -> FillReport:
    """The whole flow for one application. Idempotent: reuses questions.json/answers.json when present."""
    app = tracker.load(conn, app.id)
    try:
        from .intake import refresh_job_json
        refresh_job_json(cfg, app)
    except Exception as e:  # noqa: BLE001
        log.info("job.json refresh for app %s failed: %s", app.id, e)
    # a referral company (Initech, Alex 2026-11-20) is never filled, from any entry point: his pile instead
    from .intake import referral_reason
    ref = referral_reason(app.company, app.url)
    if ref and app.state not in (AppState.APPLIED, AppState.SELF_APPLY):
        from .selfapply import mark_self_apply
        _, packet = mark_self_apply(cfg, conn, profile, app.job_id, ref)
        return FillReport(status="needs_human", reason="self_apply_referral", notes=[f"packet: {packet}"])
    # a short link queued before redirects were followed: find the ATS behind it once (2026-11-10)
    from .intake import detect_ats as _detect
    if not app.ats or _detect(app.url)[0] is None:
        from .intake import ats_id_from, detect_ats_resolved
        kind, params, final = detect_ats_resolved(app.url)
        if kind and for_ats(kind) is not None and not getattr(for_ats(kind), "external", False)                 and (not app.ats or app.ats == kind or final != app.url):
            db.update_application(conn, app.id, ats=kind, ats_params=params, url=final,
                                  ats_id=app.ats_id or ats_id_from(kind, params), tenant=params.get("tenant"))
            tracker.note(conn, app.id, "ats_resolved", {"ats": kind, "url": final})
            app = tracker.load(conn, app.id)
    # an empty questions.json written while the ATS was unknown (browser agent) is fetched again once the ATS has a
    # prefetcher (Brevan Howard, 16 refills on Workday with no questions)
    from .prefetch import supported as _prefetchable
    stale_empty = app.state == AppState.NEEDS_HUMAN and app.questions_path.exists() and not load_questions(app) \
        and (app.ats or "") in _prefetchable()
    if app.state in (AppState.QUEUED, AppState.FAILED) or not app.questions_path.exists() or stale_empty:
        if app.state == AppState.FAILED:
            tracker.transition(conn, app.id, AppState.QUEUED, "retry")
        questions = stage_prefetch(cfg, conn, app)
        if questions is None:
            if for_ats(app.ats) is None:
                tracker.needs_human(conn, app.id, "unknown_site", {"ats": app.ats, "note": "no prefetcher, no adapter"})
                return FillReport(status="needs_human", reason="unknown_site")
            questions = []          # no prefetcher: the browser agent reads the page itself
            write_json(app.questions_path, [])
    else:
        questions = load_questions(app)
        if app.state == AppState.NEEDS_HUMAN:
            tracker.transition(conn, app.id, AppState.PREFETCHED, "retry")
    app = tracker.load(conn, app.id)
    # Always rebuild the answers: profile rules are free and earlier Claude answers are reused inside build_packet,
    # so a refill costs nothing extra, and a profile change always reaches the form (2026-10-01: a refill of a
    # Review-stage application reused its old answers.json and kept "prefer not to disclose" after Alex answered).
    packet = stage_draft(cfg, conn, app, profile, questions, use_claude=use_claude)
    from . import health
    if use_claude and health.auth_down(cfg):
        # the answers could not be written (login expired, 2026-12-11): stop before typing; health.py requeues it
        from .util import InfraError
        raise InfraError("auth_down: the Claude login expired before the answers were written")
    # the answer check (2026-11-10): a model reads every drafted answer in context before anything is typed
    try:
        res = audit.audit_packet(cfg, conn, app, profile, questions, packet, packet.job, use_claude=use_claude)
        tracker.note(conn, app.id, "audit", {k: res.get(k) for k in ("status", "items", "fixed", "flagged")})
    except Exception as e:  # noqa: BLE001
        log.warning("answer check failed for app %s: %s", app.id, e)
    app = tracker.load(conn, app.id)
    # never fill with a resume an ATS reads as "PyT orch" (2026-11-12): re-stage or rebuild it first
    from . import resume_fix
    from .intake import ensure_clean_resume
    try:
        ensure_clean_resume(cfg, app, profile.resume_filename)
    except resume_fix.BrokenResume as e:
        tracker.needs_human(conn, app.id, "broken_resume", {"error": str(e)[:300]})
        return FillReport(status="needs_human", reason="broken_resume")
    report = stage_fill(cfg, conn, app, profile, chrome, questions, packet)
    # Workday clears the flag itself once the old attachment is replaced; other forms re-attach on every fill
    if report.status == "ready_for_review" and (app.ats or "") != "workday":
        (app.workdir / resume_fix.REPLACED_FLAG).unlink(missing_ok=True)
    if report.status == "ready_for_review":
        from . import submit
        submit.maybe_submit(cfg, conn, tracker.load(conn, app.id), chrome, report)
    else:
        from . import submit
        if submit.settings(cfg)["enabled_ats"] and submit.is_dry(cfg) and report.reason not in ("captcha", "login"):
            # dry run: the double checks still look at what was filled (nothing is clicked)
            submit.dry_checks(cfg, conn, tracker.load(conn, app.id), chrome, [f"fill ended {report.status}: {report.reason}"])
    return report


# ---------------------------------------------------------------- dry run (phase 0 gate)

@dataclass
class DryRunReport:
    ok: bool
    target_id: str | None = None
    url: str = ""
    focus_stolen: bool = False
    uploaded: str | None = None
    tool_refused: bool = False
    tool_reason: str = ""
    network_aborted: bool = False
    dom_blocked: int = 0
    disarmed_clean: bool = False
    tab_alive_after: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def dry_run(cfg: Config, conn, app: Application, profile: Profile, *, keep_tab: bool = True) -> DryRunReport:
    chrome = Chrome(cfg)
    chrome.ensure()
    rep = DryRunReport(ok=False, url=app.url)
    fg_before = foreground_window_handle()
    tracker.note(conn, app.id, "dry_run_start")
    with sync_playwright() as pw:
        browser: Browser = chrome.attach(pw)
        page, tid = chrome.open_background_tab(browser, app.url)
        rep.target_id = tid
        db.update_application(conn, app.id, target_id=tid, tab_url=app.url)
        fg_after = foreground_window_handle()
        rep.focus_stolen = bool(fg_before and fg_after and fg_before != fg_after)
        if rep.focus_stolen:
            rep.notes.append(f"foreground window changed {fg_before} -> {fg_after}")
        page.wait_for_load_state("domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        guard = Guard(page, app.ats, ttl_ms=int(cfg.guard.ttl_ms))
        guard.arm()
        actions = Actions(page, ats=app.ats, guard=guard, upload_dir=app.workdir)

        resume = app.workdir / profile.resume_filename
        file_inputs = page.locator("input[type=file]")
        if resume.exists() and file_inputs.count() > 0:
            try:
                rep.uploaded = actions.upload(file_inputs, resume, nth=0)
                rep.notes.append(f"uploaded {rep.uploaded} into file input #0 of {file_inputs.count()}")
            except (Refused, Exception) as e:  # noqa: BLE001
                rep.notes.append(f"upload skipped: {e}")

        submit_btn = page.locator("button, input[type=submit]").filter(has_text=SUBMIT_TEXT)
        if submit_btn.count() == 0:
            submit_btn = page.locator("button[type=submit], input[type=submit]")
        if submit_btn.count() > 0:
            try:
                actions.click(submit_btn, nth=0)
                rep.notes.append("TOOL LAYER FAILED: click on submit button went through")
            except Refused as e:
                rep.tool_refused = True
                rep.tool_reason = str(e)
        else:
            rep.notes.append("no submit-like button found on this page (multi-step form?)")

        try:
            res = page.evaluate("async (u) => { try { const r = await fetch(u, {method:'POST', body:'sa=dryrun'}); return 'status ' + r.status; } catch (e) { return 'error ' + e.message; } }", page.url)
            rep.network_aborted = str(res).startswith("error") or bool(guard.aborted)
            rep.notes.append(f"fetch POST {page.url[:80]} -> {res}; aborted list={len(guard.aborted)}")
        except Exception as e:  # noqa: BLE001
            rep.notes.append(f"network probe error: {e}")

        try:
            page.evaluate("""() => {
                const re = %s;
                const btn = [...document.querySelectorAll('button, input[type=submit], [role=button]')]
                    .find(b => re.test(((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').trim()));
                if (btn) btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
                const f = document.querySelector('form');
                if (f) f.dispatchEvent(new Event('submit', {cancelable: true, bubbles: true}));
            }""" % ("/" + SUBMIT_TEXT.pattern.replace("/", r"\/") + "/i"))
            time.sleep(0.3)
            rep.dom_blocked = guard.dom_blocked_count()
        except Exception as e:  # noqa: BLE001
            rep.notes.append(f"dom probe error: {e}")

        rep.disarmed_clean = guard.disarm()
        if not keep_tab:
            page.close()
        browser.close()
    rep.tab_alive_after = chrome.tab(tid) is not None if keep_tab else True
    rep.ok = (not rep.focus_stolen) and rep.tool_refused and rep.network_aborted and rep.dom_blocked > 0 \
        and rep.disarmed_clean and rep.tab_alive_after
    write_json(app.workdir / "dry_run.json", rep.to_dict())
    tracker.note(conn, app.id, "dry_run_done", rep.to_dict())
    return rep
