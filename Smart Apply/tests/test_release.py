"""Apply-on-release pieces (2026-12-02): presence pop-up queue, email codes, the Chrome-lane guard, outcome rules,
the release tick."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from smartapply import db, mail, outcomes, presence, release, submit, tracker
from smartapply.models import AppState

ROOT = Path(__file__).resolve().parents[1]


def _app(conn, tmp_path, job_id, ats="greenhouse", company="Acme"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url="https://x", ats=ats,
                                   ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


# ---------------------------------------------------------------- presence

def test_presence_pops_one_at_a_time_and_waits_while_away(cfg, conn, tmp_path, monkeypatch):
    from smartapply import auto_code
    monkeypatch.setattr(auto_code, "enabled", lambda cfg: False)     # with codes entered by us off (2026-12-16)
    a, b = _app(conn, tmp_path, 1), _app(conn, tmp_path, 2)
    popped: list[int] = []

    def popper(need):
        popped.append(need.app_id)
        return True
    open_ = {a.id, b.id}
    resolved = lambda app_id: app_id not in open_
    presence.set_mode(conn, "away")
    assert presence.request(cfg, conn, presence.Need(a.id, "captcha", 0.0), popper, idle=lambda: 0) == "waiting"
    assert presence.request(cfg, conn, presence.Need(b.id, "code", 0.0), popper, idle=lambda: 0) == "waiting"
    assert popped == [] and [n.app_id for n in presence.waiting(conn)] == [a.id, b.id]
    presence.set_mode(conn, "here")
    # idle longer than idle_away_s counts as away even in "here" mode
    assert presence.tick(cfg, conn, popper, resolved, idle=lambda: 10_000) is None and popped == []
    assert presence.tick(cfg, conn, popper, resolved, idle=lambda: 5) == a.id
    assert presence.tick(cfg, conn, popper, resolved, idle=lambda: 5) is None     # a is still open: b waits
    open_.discard(a.id)
    assert presence.tick(cfg, conn, popper, resolved, idle=lambda: 5) == b.id
    assert popped == [a.id, b.id] and presence.waiting(conn) == []


def test_presence_gives_up_on_a_pop_up_left_open(cfg, conn, tmp_path):
    a, b = _app(conn, tmp_path, 3), _app(conn, tmp_path, 4)
    presence.set_mode(conn, "here")
    pop = lambda need: True
    assert presence.request(cfg, conn, presence.Need(a.id, "captcha", 0.0), pop, idle=lambda: 0) == "popped"
    assert presence.request(cfg, conn, presence.Need(b.id, "captcha", 0.0), pop, idle=lambda: 0) == "waiting"
    t0 = float(presence.current(conn)["popped_at"])
    assert presence.tick(cfg, conn, pop, lambda i: False, idle=lambda: 0, now=t0 + 60) is None
    assert presence.tick(cfg, conn, pop, lambda i: False, idle=lambda: 0, now=t0 + 10_000) == b.id


# ---------------------------------------------------------------- email codes

def test_extract_code_finds_one_time_codes_only():
    assert mail.extract_code("Your verification code is 482913. It expires in 10 minutes.") == "482913"
    assert mail.extract_code("Copy and paste this code into the security code field on your application: Xk3pQ9Lm") == "Xk3pQ9Lm"
    assert mail.extract_code("Thanks for applying to Acme. Job ID 2026-12345.") is None


# ---------------------------------------------------------------- Chrome-lane guard

def _guard():
    spec = importlib.util.spec_from_file_location("chrome_lane_guard", ROOT / "hooks" / "chrome_lane_guard.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _allowed(g, tool, inp, phase, wd):
    out = g.decide({"tool_name": tool, "tool_input": inp}, {"SA_CHROME_PHASE": phase, "SA_WORKDIR": str(wd)})
    return out["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_chrome_lane_guard_fences(tmp_path):
    g, C = _guard(), "mcp__claude-in-chrome__"
    assert _allowed(g, C + "form_input", {"ref": "e1", "value": "Alex"}, "fill", tmp_path)
    assert not _allowed(g, "Bash", {"command": "dir"}, "fill", tmp_path)
    assert _allowed(g, "Write", {"file_path": str(tmp_path / "chrome_snapshot.json")}, "fill", tmp_path)
    assert not _allowed(g, "Write", {"file_path": str(tmp_path.parent / "x.json")}, "fill", tmp_path)
    assert _allowed(g, C + "javascript_tool", {"text": 'document.title = "[SA-7] Acme"'}, "fill", tmp_path)
    assert not _allowed(g, C + "javascript_tool", {"text": "document.forms[0].submit()"}, "fill", tmp_path)
    assert not _allowed(g, C + "computer", {"action": "key", "text": "Return"}, "fill", tmp_path)
    assert not _allowed(g, C + "computer", {"action": "type", "text": "hi\n"}, "fill", tmp_path)
    assert not _allowed(g, C + "navigate", {"url": "https://accounts.google.com/o/oauth2"}, "fill", tmp_path)
    assert not _allowed(g, C + "file_upload", {"paths": ["C:/Windows/win.ini"]}, "fill", tmp_path)
    assert not _allowed(g, C + "browser_batch", {"actions": [{"tool": C + "computer",
                                                              "input": {"action": "key", "text": "Enter"}}]}, "fill", tmp_path)
    # submit step: exactly one click, no typing, no form_input
    assert not _allowed(g, C + "form_input", {"ref": "e1", "value": "x"}, "submit", tmp_path)
    assert not _allowed(g, C + "computer", {"action": "type", "text": "x"}, "submit", tmp_path)
    assert _allowed(g, C + "computer", {"action": "left_click", "ref": "e9"}, "submit", tmp_path)
    assert not _allowed(g, C + "computer", {"action": "left_click", "ref": "e9"}, "submit", tmp_path)


def test_lane_may_close_its_tab_only_after_the_submit_click(tmp_path):
    """Alex, 2026-12-16 ("exit them when we don't need them"): in his own Chrome only the session can close the
    finished tab; never while filling, never before the click, once."""
    g, C = _guard(), "mcp__claude-in-chrome__"
    assert not _allowed(g, C + "tabs_close_mcp", {"tabId": 1}, "fill", tmp_path)
    assert not _allowed(g, C + "tabs_close_mcp", {"tabId": 1}, "submit", tmp_path)        # no click yet
    assert _allowed(g, C + "computer", {"action": "left_click", "ref": "e9"}, "submit", tmp_path)
    assert _allowed(g, C + "tabs_close_mcp", {"tabId": 1}, "submit", tmp_path)
    assert not _allowed(g, C + "tabs_close_mcp", {"tabId": 2}, "submit", tmp_path)        # one tab only


# ---------------------------------------------------------------- outcomes

def test_outcome_rules():
    assert outcomes.classify("Your HackerRank assessment for Acme", "Please complete within 7 days") == "assessment"
    assert outcomes.classify("Interview invitation: Acme", "We'd like to schedule an interview") == "interview"
    assert outcomes.classify("Update on your application", "Unfortunately we will not be moving forward") == "rejection"
    assert outcomes.classify("Thank you for applying to Acme", "We received your application") == "confirmation"
    assert outcomes.classify("Acme newsletter", "New roles this week") is None
    # real mails from the 2026-12-02 scan
    assert outcomes.classify("Thank you for applying to Samsung Semiconductor",
                             "If your experience aligns, we'll be in touch to schedule an interview.") == "confirmation"
    assert outcomes.classify("Lyft Update - Data Analyst Intern", "there wasn't a strong enough alignment") == "rejection"
    assert outcomes.classify("IMC Trading| Application Update", "we will be no longer considering additional applicants") == "rejection"
    assert outcomes.classify("Security code for your application to Coinbase", "Thank you for applying") == "skip"


def test_outcome_company_match_needs_more_than_a_common_word():
    from datetime import datetime, timezone
    from smartapply.confirm_mail import Confirmation
    mk = lambda subj, frm="no-reply@greenhouse.io": Confirmation("k", datetime.now(timezone.utc), frm, subj, "")
    assert not outcomes._names("General Motors", mk("Next Step: Complete the Airbnb General Coding Assessment"))
    assert outcomes._names("Samsung Semiconductor", mk("Thank you for applying to Samsung Semiconductor"))
    assert outcomes._names("Uber", mk("Your application", "Uber Careers <careers@uber.com>"))


# ---------------------------------------------------------------- gate + release tick

def test_release_tick_is_off_or_paused_by_default(cfg, conn, pipeline, tmp_path, monkeypatch):
    monkeypatch.setattr(release, "paused", lambda: False)
    queued: list[int] = []
    assert release.tick(cfg, conn, None, busy=0, enqueue_fill=queued.append) == []
    cfg.release = {"enabled": True}
    monkeypatch.setattr(release, "paused", lambda: True)
    assert release.tick(cfg, conn, None, busy=0, enqueue_fill=queued.append) == []
    assert queued == []


def test_requeue_after_restart_only_takes_release_jobs(conn, tmp_path):
    lever = _app(conn, tmp_path, 11, ats="lever")
    gh = _app(conn, tmp_path, 12)
    other = _app(conn, tmp_path, 13)
    for a, lane in ((lever, "chrome"), (gh, "smartapply")):
        db.add_event(conn, a.id, "release_queued", detail={"lane": lane})
    fills, chrome = [], []
    release.requeue_after_restart(conn, fills.append, chrome.append)
    assert fills == [gh.id] and chrome == [lever.id] and other.id not in fills
    # a worker took it as far as prefetched, then the restart: it comes back while the release is recent
    tracker.transition(conn, gh.id, AppState.PREFETCHED, "x")
    fills.clear()
    release.requeue_after_restart(conn, fills.append, lambda i: None)
    assert fills == [gh.id]
    # one that started filling is not a lost queue entry
    tracker.transition(conn, gh.id, AppState.DRAFTED, "x")
    tracker.transition(conn, gh.id, AppState.FILLING, "x")
    tracker.transition(conn, gh.id, AppState.READY_FOR_REVIEW, "x")
    tracker.transition(conn, gh.id, AppState.DRAFTED, "refill")
    fills.clear()
    release.requeue_after_restart(conn, fills.append, lambda i: None)
    assert fills == []
    # an old release a restart dropped long ago does not wake
    old = _app(conn, tmp_path, 14)
    tracker.transition(conn, old.id, AppState.PREFETCHED, "x")
    conn.execute("INSERT INTO app_events (app_id, ts, ts_local, event, detail) VALUES (?, '2026-01-01T00:00:00+00:00', "
                 "'2025-12-31T19:00:00-05:00', "
                 "'release_queued', '{\"lane\": \"smartapply\"}')", (old.id,))
    fills.clear()
    release.requeue_after_restart(conn, fills.append, lambda i: None)
    assert fills == []
    # a health retry 23 hours old was a decision, not an old release: it comes back (2026-12-16, 21 lost retries)
    from datetime import datetime, timedelta, timezone
    retry = _app(conn, tmp_path, 15)
    tracker.transition(conn, retry.id, AppState.PREFETCHED, "x")
    tracker.transition(conn, retry.id, AppState.DRAFTED, "x")
    ts = (datetime.now(timezone.utc) - timedelta(hours=23)).isoformat(timespec="seconds")
    conn.execute("INSERT INTO app_events (app_id, ts, ts_local, event, detail) VALUES (?, ?, ?, 'release_queued', "
                 "'{\"lane\": \"smartapply\", \"after\": \"infra_retry\"}')", (retry.id, ts, ts))
    fills.clear()
    release.requeue_after_restart(conn, fills.append, lambda i: None)
    assert fills == [retry.id]


def test_chrome_lane_gate_needs_no_audit_when_nothing_was_drafted(cfg, conn, tmp_path, monkeypatch):
    monkeypatch.setattr(submit, "PAUSE_FILE", tmp_path / "PAUSE")
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"]}
    app = _app(conn, tmp_path, 21, ats="workable")
    for st in (AppState.PREFETCHED, AppState.DRAFTED, AppState.FILLING, AppState.READY_FOR_REVIEW):
        tracker.transition(conn, app.id, st, st.value)
    app = tracker.load(conn, app.id)
    (app.workdir / "answers.json").write_text(json.dumps({"answers": [], "unanswered_required": []}))
    why = submit.gate(cfg, conn, app, lane="chrome")
    assert not any("answer check" in w for w in why), why
    # the SmartApply lane (and a drafted Chrome-lane packet) still need it
    assert any("answer check before typing" in w for w in submit.gate(cfg, conn, app))


def test_workday_completed_redirect_counts_when_encoded():
    # Applied Materials, 2026-12-02: the session ended right after Submit, so the tab sat on a login redirect
    from smartapply.applied import url_confirms
    assert url_confirms("workday", "https://amat.wd1.myworkdayjobs.com/en-US/External/login?redirect="
                                   "%2Fen-US%2FExternal%2FjobTasks%2Fcompleted%2Fapplication")
    assert not url_confirms("workday", "https://amat.wd1.myworkdayjobs.com/en-US/External/login")


def test_lever_custom_confirmation_wording():
    from smartapply.submit import CONFIRM_TEXT
    assert CONFIRM_TEXT.search("Application Received! Subscribe to the Zoox Newsletter")
    assert not CONFIRM_TEXT.search("Submit application")


def test_chrome_gate_ignores_draft_questions_the_form_never_showed(cfg, conn, tmp_path, monkeypatch):
    """Workday 1030 (2026-12-15): the posting's question list had citizenship follow-ups the form never showed; the
    filled Review page is what counts. A question that IS on the page still holds."""
    monkeypatch.setattr(submit, "PAUSE_FILE", tmp_path / "PAUSE")
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"]}
    app = _app(conn, tmp_path, 31, ats="workday")
    for st in (AppState.PREFETCHED, AppState.DRAFTED, AppState.FILLING, AppState.READY_FOR_REVIEW):
        tracker.transition(conn, app.id, st, st.value)
    app = tracker.load(conn, app.id)
    (app.workdir / "questions.json").write_text(json.dumps([
        {"id": "q1", "label": "Is the additional country/region the most recently acquired form of citizenship?"},
        {"id": "q2", "label": "Expected Graduation Date"}]))
    (app.workdir / "answers.json").write_text(json.dumps({"answers": [{"question_id": "q3", "value": "x"}],
                                                          "unanswered_required": ["q1"]}))
    (app.workdir / "audit.json").write_text(json.dumps({"status": "flagged", "flagged": [
        {"label": "Is the additional country/region the most recently acquired form of citizenship?"}]}))
    (app.workdir / "chrome_snapshot.json").write_text(json.dumps({
        "fields": [["g", "Expected Graduation Date", "date", "05/01/2028"]], "lines": [],
        "notes": ["no citizenship-chain follow-up: Is the additional country/region the most recently acquired"]}))
    why = submit.gate(cfg, conn, app, lane="chrome")
    assert not any("unanswered" in w or "before typing" in w for w in why), why
    (app.workdir / "answers.json").write_text(json.dumps({"answers": [], "unanswered_required": ["q1", "q2"]}))
    assert any("1 required question(s) unanswered" in w for w in submit.gate(cfg, conn, app, lane="chrome"))
    # the SmartApply lane is unchanged
    assert any("2 required question(s) unanswered" in w for w in submit.gate(cfg, conn, app))
