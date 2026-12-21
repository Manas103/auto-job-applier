"""Truthful tab labels and the tab lifecycle (2026-12-02 night): [YOU] only for what is Alex's, [FIX] for our
failures, duplicates and applied tabs closed, waiting tabs closed at their ATS session expiry."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

from smartapply import db, presence, tabs, tracker
from smartapply.models import AppState, FieldOutcome, FillReport


def _app(conn, tmp_path, job_id, ats="greenhouse", company="Acme", title="SWE Intern"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title=title, url="https://x", ats=ats,
                                   ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


def _rep(status, reason, *left):
    r = FillReport(status=status, reason=reason)
    for label, note in left:
        r.fields.append(FieldOutcome(page=None, name=label, label=label, intended=None, observed=None,
                                     status="left_for_human", note=note))
    return r


# ---------------------------------------------------------------- the cause table

def test_his_causes_are_you():
    tabs._ESIG[:] = [False]       # policy off unless a case says otherwise
    assert tabs.classify("needs_human", "captcha").kind == "you"
    c = tabs.classify("needs_human", "email_code")
    assert (c.kind, c.sub) == ("you", "code")
    c = tabs.classify("needs_human", "unanswered_required",
                      _rep("needs_human", "unanswered_required", ("What is your expected salary?", "knock-out question left to Alex")))
    assert (c.kind, c.sub) == ("you", "question")
    c = tabs.classify("needs_human", "unanswered_required",
                      _rep("needs_human", "unanswered_required", ("E-Signature", "his to finalize")))
    assert (c.kind, c.sub) == ("you", "signature")
    # with the e-signature policy on, the box is ours (Boston Properties, 2026-12-02)
    tabs._ESIG[:] = [True]
    c2 = tabs.classify("needs_human", "unanswered_required",
                       _rep("needs_human", "unanswered_required", ("E-Signature", "this box is his to finalize")))
    assert c2.kind == "fix"
    tabs._ESIG[:] = [False]


def test_our_failures_are_fix():
    for reason in ("adapter_error", "unknown_site", "submit_error", "precheck"):
        assert tabs.classify("needs_human", reason).kind == "fix", reason
    c = tabs.classify("needs_human", "unanswered_required",
                      _rep("needs_human", "unanswered_required", ("page", "page did not advance within 25 s")))
    assert c.kind == "fix"
    c = tabs.classify("needs_human", "adapter_error", _rep("needs_human", "adapter_error", ("phoneType", "only a work phone type matched")))
    assert c.kind == "fix"
    assert tabs.classify("needs_human", "login").kind == "fix"
    assert tabs.classify("failed", "crash: HttpError: HTTP 429 (https://x)").sub == "rate"


def test_a_his_question_inside_an_adapter_error_is_his():
    c = tabs.classify("needs_human", "adapter_error",
                      _rep("needs_human", "adapter_error", ("phoneType", "only a work phone type matched"),
                           ("Start date", "The profile only gives a summer start date")))
    assert c.kind == "you"


def test_gate_holds():
    assert tabs.classify("ready_for_review", None, None, ["an application to this company and title is already marked applied"]).kind == "close"
    assert tabs.classify("ready_for_review", None, None, ["application 409 to the same role is still open"]).sub == "duplicate"
    c = tabs.classify("ready_for_review", None, None, ["3 required question(s) unanswered"])
    assert c.kind == "fix" and "unanswered" in c.text
    assert tabs.classify("ready_for_review", None, None, ["paused"]).kind == "held"
    assert tabs.classify("ready_for_review", None).kind == "ok"
    assert tabs.classify("failed", "crash: PostingGone: /wday/x: not found").kind == "close"


def test_labels(cfg, conn, tmp_path):
    a = _app(conn, tmp_path, 1, company="Acme", title="Data Intern - Summer 2027")
    assert tabs.label_for(a, tabs.Cause("you", "captcha", "solve the CAPTCHA")) == "[YOU] Acme Data Intern: ONLY YOU: solve the CAPTCHA"
    assert tabs.label_for(a, tabs.Cause("fix", "filler", "the filler failed")).startswith("[FIX] Acme Data Intern")
    assert tabs.label_for(a, tabs.Cause("close", "applied", "applied")) is None
    assert tabs.label_for(a, tabs.Cause("ok", "review", "")) == "[CHECKING] Acme Data Intern"
    assert "(checks passed)" in tabs.label_for(a, tabs.Cause("ok", "review", ""), dry=True)


def test_filler_tab_label_never_says_submit(cfg, conn, tmp_path):
    from smartapply.filler import tab_label
    a = _app(conn, tmp_path, 1)
    assert tab_label(a, FillReport(status="ready_for_review")).startswith("[CHECKING]")
    assert tab_label(a, _rep("needs_human", "adapter_error")).startswith("[FIX]")
    assert "ONLY YOU" in tab_label(a, _rep("needs_human", "captcha"))


# ---------------------------------------------------------------- closing

class FakeChrome:
    def __init__(self, ids):
        self.ids = set(ids)
        self.closed: list[str] = []

    def is_running(self):
        return True

    def list_tabs(self):
        return [{"id": i, "url": "https://boards.greenhouse.io/x" if i.startswith("S") else "https://x", "type": "page"}
                for i in sorted(self.ids)]

    def tab(self, tid):
        return {"id": tid} if tid in self.ids else None

    def close_tab(self, tid):
        self.closed.append(tid)
        self.ids.discard(tid)
        return True


def _age(conn, app_id, event, minutes):
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    conn.execute("UPDATE app_events SET ts=? WHERE app_id=? AND event=?", (ts, app_id, event))


def test_lifecycle_closes_by_cause_and_expiry(cfg, conn, tmp_path):
    applied_old = _app(conn, tmp_path, 1)
    applied_new = _app(conn, tmp_path, 2)
    waiting_wd = _app(conn, tmp_path, 3, ats="workday")
    waiting_gh = _app(conn, tmp_path, 4, ats="greenhouse")
    shown = _app(conn, tmp_path, 5, ats="workday")
    for a, tid in ((applied_old, "T1"), (applied_new, "T2"), (waiting_wd, "T3"), (waiting_gh, "T4"), (shown, "T5")):
        db.update_application(conn, a.id, target_id=tid)
    for a in (applied_old, applied_new):
        tracker.transition(conn, a.id, AppState.NEEDS_HUMAN, "needs_human", reason="submit_unconfirmed")
        tracker.transition(conn, a.id, AppState.APPLIED, "applied")
    _age(conn, applied_old.id, "applied", 10)
    for a, why in ((waiting_wd, "adapter_error"), (waiting_gh, "captcha"), (shown, "adapter_error")):
        tracker.needs_human(conn, a.id, why)
        _age(conn, a.id, "needs_human", 90)
    _age(conn, waiting_gh.id, "needs_human", 50)      # a CAPTCHA tab is kept an hour (2026-12-16; was 12 h)
    presence.set_mode(conn, "here")
    db.set_setting(conn, presence.KEY_CURRENT, '{"app_id": %d, "kind": "you", "since": 0, "lane": "smartapply", "popped_at": %f}'
                   % (shown.id, time.time()))
    ch = FakeChrome({"T1", "T2", "T3", "T4", "T5", "T9"})
    done = tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 8.0)
    assert sorted(ch.closed) == ["T1", "T3"]           # applied 10 min ago; Workday waiting 90 min (> 60)
    assert tracker.load(conn, waiting_wd.id).target_id in (None, "")
    assert {p.why for p in done} == {"applied", "expired (needs_human)"}
    # low memory: the oldest waiting tab goes even before its expiry; the one on his screen never
    ch2 = FakeChrome({"T2", "T4", "T5"})
    tabs.lifecycle_tick(cfg, conn, ch2, free_gb=lambda: 1.0)
    assert "T4" in ch2.closed and "T5" not in ch2.closed and "T2" not in ch2.closed


def test_fix_tabs_close_soon_and_strays_after_a_while(cfg, conn, tmp_path):
    ours = _app(conn, tmp_path, 1, ats="greenhouse")
    his = _app(conn, tmp_path, 2, ats="greenhouse")
    db.update_application(conn, ours.id, target_id="F1")
    db.update_application(conn, his.id, target_id="Y1")
    tracker.needs_human(conn, ours.id, "adapter_error")
    tracker.needs_human(conn, his.id, "captcha")
    _age(conn, ours.id, "needs_human", 11)
    _age(conn, his.id, "needs_human", 11)
    tabs._STRAY_SEEN.clear()
    ch = FakeChrome({"F1", "Y1", "S1"})
    t0 = time.time()
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 8.0, now=t0)
    assert ch.closed == ["F1"]                       # ours, 11 min > 10; his CAPTCHA stays; the stray is new
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 8.0, now=t0 + 16 * 60)
    assert "S1" in ch.closed and "Y1" not in ch.closed
    # a fill running: strays are left alone
    tabs._STRAY_SEEN.clear()
    assert tabs.plan_stray_closes(cfg, conn, {"S2": {"url": "https://x"}, "Y1": {"url": "https://y"}}, now=t0) == []
    filling = _app(conn, tmp_path, 3)
    conn.execute("UPDATE applications SET state='filling' WHERE id=?", (filling.id,))
    assert tabs.plan_stray_closes(cfg, conn, {"S2": {"url": "https://x"}, "Y1": {"url": "https://y"}},
                                  now=t0 + 3600) == []


def test_duplicate_is_skipped_and_closed(cfg, conn, tmp_path):
    a = _app(conn, tmp_path, 1)
    db.update_application(conn, a.id, target_id="T1")
    conn.execute("UPDATE applications SET state='ready_for_review' WHERE id=?", (a.id,))
    tracker.note(conn, a.id, "auto_submit_held", {"why": ["an application to this company and title is already marked applied"]})
    ch = FakeChrome({"T1"})
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 8.0)
    assert ch.closed == ["T1"]
    assert tracker.load(conn, a.id).state == AppState.SKIPPED


def test_next_for_presence_skips_questions_and_recent(cfg, conn, tmp_path):
    q = _app(conn, tmp_path, 1)
    c = _app(conn, tmp_path, 2)
    tracker.needs_human(conn, q.id, "unanswered_required")
    tracker.needs_human(conn, c.id, "captcha")
    app, cause = tabs.next_for_presence(conn)
    assert app.id == c.id and cause.sub == "captcha"
    tracker.note(conn, c.id, "presence_refill", {})
    assert tabs.next_for_presence(conn) == (None, None)


def test_old_lane_tab_copies_close_even_while_others_fill(cfg, conn, tmp_path):
    """Every Claude in Chrome session opens its own [SA-<id>] tab; the old copies used to wait for an idle moment
    that never came (Rivian 2026-12-15: 22 copies)."""
    done = _app(conn, tmp_path, 1)
    busy = _app(conn, tmp_path, 2)
    db.update_application(conn, done.id, target_id="KEEP")
    tracker.needs_human(conn, done.id, "captcha")
    conn.execute("UPDATE applications SET state='filling' WHERE id=?", (busy.id,))
    tabs._STRAY_SEEN.clear()
    t = {"KEEP": {"url": "https://x", "title": f"[SA-{done.id}] Acme"},
         "OLD1": {"url": "https://x", "title": f"[SA-{done.id}] Acme"},
         "BUSY": {"url": "https://y", "title": f"[SA-{busy.id}] Acme"},
         "S1": {"url": "https://z", "title": "Some page"}}
    assert tabs.plan_stray_closes(cfg, conn, t, now=time.time()) == ["OLD1"]
    # no recorded live tab: its [SA-<id>] tab is never closed at once (it may be the only one)
    db.update_application(conn, done.id, target_id=None)
    tabs._STRAY_SEEN.clear()
    assert tabs.plan_stray_closes(cfg, conn, t, now=time.time()) == []


def test_a_held_measure_run_keeps_its_tab_under_low_memory(cfg, conn, tmp_path):
    from smartapply import cic_test
    held = _app(conn, tmp_path, 1)
    db.update_application(conn, held.id, target_id="H1")
    conn.execute("UPDATE applications SET state='ready_for_review' WHERE id=?", (held.id,))
    tracker.note(conn, held.id, cic_test.HOLD_EVENT, {"why": "measure run"})
    ch = FakeChrome({"H1"})
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 0.5)
    assert ch.closed == []
    tracker.note(conn, held.id, cic_test.MEASURED_EVENT, {"go": False})
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 0.5)
    assert ch.closed == ["H1"]


def test_tabs_not_needed_close_sooner(cfg, conn, tmp_path, monkeypatch):
    """Alex, 2026-12-16: "exit them when we don't need to do them". A tab waiting only on his answer to a question
    closes after 10 min (answering refills it); finished Claude in Chrome tabs and dead pages close after 5 min even
    while other fills run; a code page after a Submit click is kept, one before Submit is not."""
    q = _app(conn, tmp_path, 1)
    db.update_application(conn, q.id, target_id="Q1")
    tracker.needs_human(conn, q.id, "unanswered_required")
    _age(conn, q.id, "needs_human", 11)
    monkeypatch.setattr(tabs, "cause_of", lambda c, a: tabs.Cause("you", "question", "answer the question"))
    plans = tabs.plan_closes(cfg, conn, {"Q1": {"url": "https://x"}}, free_gb=8.0)
    assert [p.target_id for p in plans] == ["Q1"]

    done = _app(conn, tmp_path, 2)
    tracker.transition(conn, done.id, AppState.NEEDS_HUMAN, "needs_human", reason="submit_unconfirmed")
    tracker.transition(conn, done.id, AppState.APPLIED, "applied")
    gate = _app(conn, tmp_path, 3)
    conn.execute("UPDATE applications SET state='ready_for_review' WHERE id=?", (gate.id,))
    busy = _app(conn, tmp_path, 4)
    conn.execute("UPDATE applications SET state='filling' WHERE id=?", (busy.id,))
    t = {"D": {"url": "https://jobs.jobvite.com/x/applyConfirmation", "title": f"[SA-{done.id}] Port Authority"},
         "G": {"url": "https://y", "title": f"[SA-{gate.id}] On its Submit step"},
         "X": {"url": "https://career4.successfactors.com/portalcareer", "title": "Your session has expired."},
         "S": {"url": "https://z", "title": "Some page"}}
    tabs._STRAY_SEEN.clear()
    t0 = time.time()
    assert tabs.plan_stray_closes(cfg, conn, t, now=t0) == []
    assert sorted(tabs.plan_stray_closes(cfg, conn, t, now=t0 + 6 * 60)) == ["D", "X"]    # a fill runs: S waits
    assert tabs.plan_stray_closes(cfg, conn, t, now=t0 + 6 * 60, protected={done.id}) == ["X"]


def test_a_code_page_is_kept_only_after_a_submit_click(cfg, conn, tmp_path):
    before = _app(conn, tmp_path, 1, ats="oracle_hcm")
    after = _app(conn, tmp_path, 2)
    for a, tid in ((before, "B1"), (after, "A1")):
        db.update_application(conn, a.id, target_id=tid)
        tracker.needs_human(conn, a.id, "email_code")
        _age(conn, a.id, "needs_human", 240)
    db.add_event(conn, after.id, "auto_submit_click", detail={"url": "https://x"})
    db.set_setting(conn, presence.KEY_WAITING, json.dumps([
        {"app_id": before.id, "kind": "code", "since": 0, "lane": "smartapply"},
        {"app_id": after.id, "kind": "code", "since": 0, "lane": "smartapply"}]))
    ch = FakeChrome({"B1", "A1", "Z"})
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 8.0)
    assert ch.closed == ["B1"]          # 4 h old, before Submit: refilled fresh when popped; after Submit: kept


def test_his_own_browsing_in_the_smartapply_window_is_never_closed(cfg, conn, tmp_path):
    """2026-12-17: Alex browses in the SmartApply Chrome window (a Google search tab was open there)."""
    tabs._STRAY_SEEN.clear()
    t = {"G": {"url": "https://www.google.com/search?q=knee+pain", "title": "knee pain - Google Search"},
         "Y": {"url": "https://www.youtube.com/watch?v=1", "title": "Video"},
         "J": {"url": "https://careers-mcdean.icims.com/jobs/35906/login", "title": "Login"},
         "K": {"url": "about:blank", "title": ""}}
    t0 = time.time()
    tabs.plan_stray_closes(cfg, conn, t, now=t0)
    assert tabs.plan_stray_closes(cfg, conn, t, now=t0 + 20 * 60) == ["J"]
