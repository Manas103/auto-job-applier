"""Toward submitting without review (2026-11-10): standing policy rules, the answer check, the review diff that
measures what Alex changes, the submit gate, and the one submit path on a fixture page."""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from smartapply import applied, audit, db, intake, review_watch, submit, tracker
from smartapply.answers import AnswerPacket, deterministic_answers, validate_claude_answers
from smartapply.models import Answer, AppState, FieldOutcome, FillReport, Question
from smartapply.profile import Profile
from smartapply.util import write_json


def _policy_profile() -> Profile:
    p = Profile()
    p.policy.consent_data_processing = True
    p.policy.certify_true = True
    p.policy.e_signature = True
    p.policy.previously_applied_from_records = True
    return p


def test_policy_rules_answer_only_when_decided():
    qs = [Question("a", "By checking this box, I consent to Pinterest collecting, storing, and processing my responses "
                        "to the demographic data surveys above.", "checkbox", True),
          Question("b", "I agree to allow Veeam Software to store and process my data for the purpose of considering me", "checkbox", True),
          Question("c", "I certify that the information provided in this application is true, accurate and complete.", "checkbox", True),
          Question("d", "I agree to receive marketing emails and newsletters about future opportunities", "checkbox", False),
          Question("f", "Electronic Signature", "text", True),
          Question("g", "Have you ever applied to a full time or internship position with Akuna in the past?", "select", True, ["Yes", "No"]),
          Question("h", "Have you applied to this role previously?", "select", True, ["Yes", "No"]),
          Question("i", "If you have applied before, when?", "text", False)]
    job = {"company": "Akuna", "_applied_before": ""}
    r = deterministic_answers(qs, _policy_profile(), {}, job)
    assert r["a"].value is True and r["b"].value is True and r["c"].value is True
    assert "d" not in r or r["d"].value in (None, False)                  # marketing is never consent policy
    assert r["f"].value == "Alex Doe"
    assert r["g"].value == "No" and r["h"].value == "No"
    assert "i" not in r or r["i"].value in (None, "")
    # an applied record makes "applied before" his
    r = deterministic_answers(qs[5:7], _policy_profile(), {}, {"company": "Akuna", "_applied_before": "Quant Intern"})
    assert r["g"].value == "Yes"           # Gmail/records show an application to Akuna (Alex, 2026-11-10)
    assert r["h"].value == "No"            # but not to this role
    # undecided policy: nothing is ticked or signed
    r = deterministic_answers(qs[:5], Profile(), {}, job)
    assert all(q.id not in r or r[q.id].value in (None, "", False) for q in qs[:5])


def test_knockouts_need_a_stated_profile_fact():
    q = Question("k", "Will you now or in the future require visa sponsorship?", "select", True, ["Yes", "No"])
    raw = {"answers": [{"question_id": "k", "value": "No", "needs_human": None, "confidence": 0.95,
                        "rationale": "profile", "profile_fact": "work_auth.sponsorship_required"}]}
    assert validate_claude_answers(raw, [q], Profile())["k"].needs_human           # policy off
    p = Profile()
    p.policy.knockouts_from_profile = True
    assert validate_claude_answers(raw, [q], p)["k"].value == "No"
    raw["answers"][0]["profile_fact"] = "work_auth.no_such_fact"
    assert validate_claude_answers(raw, [q], p)["k"].needs_human
    raw["answers"][0]["profile_fact"] = "defaults.offer_deadlines"                   # stated? empty in a fresh profile
    assert validate_claude_answers(raw, [q], p)["k"].needs_human


def _qs():
    return [Question("live", "Do you currently live within commuting distance of our NYC office?", "select", True,
                     ["Yes, I live locally", "No, but willing to relocate to NYC", "No"]),
            Question("pw", "Portfolio password", "text", False),
            Question("visa", "Will you require sponsorship?", "select", True, ["Yes", "No"]),
            Question("why", "Anything else?", "textarea", False)]


def test_audit_corrects_flags_and_blanks():
    qs = _qs()
    packet = AnswerPacket({"live": Answer("live", "Yes, I live locally"), "pw": Answer("pw", "https://github.com/x"),
                           "visa": Answer("visa", "Yes"), "why": Answer("why", "Hello", "claude", confidence=0.7)}, [])
    problems = [{"question_id": "live", "severity": "wrong", "problem": "he lives in Springfield", "better_value": "No, but willing to relocate to NYC"},
                {"question_id": "pw", "severity": "wrong", "problem": "a URL in a password box", "better_value": None},
                {"question_id": "visa", "severity": "wrong", "problem": "profile says no sponsorship", "better_value": "No"},
                {"question_id": "why", "severity": "doubtful", "problem": "vague", "better_value": None}]
    fresh = {k: Answer(a.question_id, a.value, a.source, a.needs_human, a.confidence) for k, a in packet.answers.items()}
    fixed, flagged = audit.apply_problems(problems, qs, packet, Profile())
    assert packet.answers["live"].needs_human and packet.answers["visa"].needs_human   # knock-outs: his unless policy
    assert packet.answers["pw"].source == "skip"                       # optional: blank beats wrong
    assert packet.answers["why"].source == "skip"
    assert not fixed and len(flagged) == 4
    p = Profile()
    p.policy.knockouts_from_profile = True
    packet = AnswerPacket(fresh, [])
    fixed, flagged = audit.apply_problems(problems, qs, packet, p)
    assert packet.answers["live"].value == "No, but willing to relocate to NYC" and packet.answers["live"].source == "audit"
    assert packet.answers["visa"].value == "No"
    assert len(fixed) == 2 and len(flagged) == 2


def test_audit_packet_reuses_its_verdict(cfg, conn, monkeypatch, tmp_path):
    app_id = db.insert_application(conn, job_id=7001, company="NYT", title="SWE Intern", url="https://x", ats="greenhouse",
                                   ats_id="1", role_folder="r", slug="nyt", workdir=str(tmp_path))
    app = tracker.load(conn, app_id)
    calls = []

    def fake_run(cfg_, conn_, app_, profile, job, items, purpose):
        calls.append(items)
        return "problems", [{"question_id": "live", "severity": "wrong", "problem": "not local",
                             "better_value": "No, but willing to relocate to NYC"}], 0.01

    monkeypatch.setattr(audit, "_run", fake_run)
    prof = Profile()
    prof.policy.knockouts_from_profile = True
    for _ in range(2):
        packet = AnswerPacket({"live": Answer("live", "Yes, I live locally")}, [])
        res = audit.audit_packet(cfg, conn, app, prof, _qs()[:1], packet, {"locations": '["New York, NY"]'})
        assert packet.answers["live"].value == "No, but willing to relocate to NYC"
    assert len(calls) == 1 and res["status"] == "fixed" and res["reused"]
    # after typing: only fields the first check never saw are sent
    rep = FillReport(status="ready_for_review", fields=[
        FieldOutcome("application", "live", "Live?", "No, but willing to relocate to NYC", "No, but willing to relocate to NYC", "filled"),
        FieldOutcome("application", "pronounce", "How is your name pronounced?", None, "He/Him", "filled"),
        FieldOutcome("application", "email", "Email", None, "m@x.com", "filled")])
    items = audit.fill_items(rep, packet)
    assert [i["id"] for i in items] == ["application|pronounce"]
    monkeypatch.setattr(audit, "_run", lambda *a: ("problems", [{"question_id": "application|pronounce", "severity": "wrong",
                                                                 "problem": "a pronoun is not a pronunciation", "better_value": None}], 0.0))
    res = audit.audit_fill(cfg, conn, app, Profile(), rep, packet)
    assert res["status"] == "flagged" and rep.status == "needs_human" and rep.fields[1].status == "failed"


def _ready_app(conn, tmp_path, job_id=8001, ats="greenhouse", url="https://x", company="Acme", title="SWE Intern"):
    wd = tmp_path / f"app{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title=title, url=url, ats=ats, ats_id="1",
                                   role_folder="r", slug="a", workdir=str(wd))
    for st in (AppState.PREFETCHED, AppState.DRAFTED, AppState.FILLING, AppState.READY_FOR_REVIEW):
        tracker.transition(conn, app_id, st, st.value)
    return tracker.load(conn, app_id)


def test_review_diff_measures_changes_and_streak(conn, tmp_path):
    fill = {"url": "https://b/form", "page": "b/form", "fields": {
        "first_name": {"label": "First Name", "type": "text", "value": "Alex"},
        "q1": {"label": "Live locally?", "type": "select-one", "value": "Yes, I live locally"}}, "lines": []}
    app = _ready_app(conn, tmp_path)
    review_watch.save_fill_snapshot(app, fill)
    # a thank-you page on the same URL never replaces the real form
    assert not review_watch.update_review_snapshot(app, {**fill, "fields": {}, "ts": "t"})
    after = {**fill, "fields": {**fill["fields"], "q1": {"label": "Live locally?", "type": "select-one", "value": "No, willing to relocate"},
                                "extra": {"label": "Pronouns", "type": "text", "value": "he/him"}}, "ts": "t"}
    assert review_watch.update_review_snapshot(app, after)
    out = review_watch.record_review(conn, app, source="human")
    assert out["measured"] and out["changed"] == 1 and out["added"] == 1
    clean = _ready_app(conn, tmp_path, job_id=8002)
    review_watch.save_fill_snapshot(clean, fill)
    review_watch.update_review_snapshot(clean, {**fill, "ts": "t2"})
    review_watch.record_review(conn, clean, source="confirmation_url")
    st = review_watch.trust_stats(conn)["greenhouse"]
    assert st["measured"] == 2 and st["clean_streak"] == 1 and st["reviews_with_changes"] == 1
    # an unmeasured application (no snapshot) does not count either way
    blind = _ready_app(conn, tmp_path, job_id=8003)
    assert not review_watch.record_review(conn, blind, source="human")["measured"]
    assert review_watch.trust_stats(conn)["greenhouse"]["measured"] == 2


def _clean_files(app):
    write_json(app.fill_report_path, {"status": "ready_for_review", "fields": [
        {"page": "application", "name": "first_name", "label": "First Name", "intended": "Alex", "observed": "Alex", "status": "filled"}]})
    write_json(app.answers_path, {"answers": [{"question_id": "first_name", "value": "Alex", "source": "profile",
                                               "needs_human": None, "confidence": 1.0}], "unanswered_required": []})
    write_json(app.workdir / "audit.json", {"status": "clean"})
    write_json(app.workdir / "audit_fill.json", {"status": "clean"})


def _streak(conn, tmp_path, n, ats="greenhouse"):
    for i in range(n):
        a = _ready_app(conn, tmp_path, job_id=9000 + i, ats=ats, company=f"C{i}")
        conn.execute("INSERT INTO review_outcomes(app_id, ats, measured, changed, added, source, ts) VALUES(?,?,?,?,?,?,?)",
                     (a.id, ats, 1, 0, 0, "human", f"2026-11-{i % 28 + 1:02d}"))


def test_gate_is_off_by_default_and_needs_every_check(cfg, conn, pipeline, tmp_path, monkeypatch):
    monkeypatch.setattr(submit, "PAUSE_FILE", tmp_path / "PAUSE")
    with intake.open_pipeline_db(cfg) as pconn:
        job = intake.pipeline_job(pconn, 101)
    app = _ready_app(conn, tmp_path, job_id=101, company="Acme", title="SWE Intern")
    db.update_application(conn, app.id, target_id="T1")
    app = tracker.load(conn, app.id)
    _clean_files(app)
    why = submit.gate(cfg, conn, app)
    assert any("off for greenhouse" in w for w in why)
    # Alex 2026-12-02: every ATS ("*"), and no clean-streak or spot-check gate (0 measured reviews here)
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"]}
    assert submit.gate(cfg, conn, app) == [], submit.gate(cfg, conn, app)
    write_json(app.workdir / "audit_fill.json", {"status": "not_run"})
    assert any("after typing" in w for w in submit.gate(cfg, conn, app))
    _clean_files(app)
    # Lever cannot be sent from the SmartApply browser: only the Claude in Chrome lane may
    lever = _ready_app(conn, tmp_path, job_id=8100, ats="lever")
    _clean_files(lever)
    assert any("Claude in Chrome lane" in w for w in submit.gate(cfg, conn, lever))
    assert not any("Claude in Chrome lane" in w for w in submit.gate(cfg, conn, lever, lane="chrome"))
    # never_ats still wins over "*"
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"], "never_ats": ["greenhouse"]}
    assert any("off for greenhouse" in w for w in submit.gate(cfg, conn, app))
    # the kill switch
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"]}
    (tmp_path / "PAUSE").write_text("")
    assert any(w.startswith("paused") for w in submit.gate(cfg, conn, app))
    assert job is not None


def _open_fixture(chrome, fixture_server, conn, app, page_name, change=None):
    """Open the fixture form, fill it, take the fill snapshot, optionally change it afterwards; disconnects."""
    with sync_playwright() as pw:
        b = chrome.attach(pw)
        page, tid = chrome.open_background_tab(b, fixture_server.url(page_name))
        page.wait_for_load_state("domcontentloaded")
        page.fill("#first_name", "Alex")
        page.select_option("#q1", "Yes")
        db.update_application(conn, app.id, target_id=tid)
        app = tracker.load(conn, app.id)
        review_watch.save_fill_snapshot(app, review_watch.snapshot_page(page))
        if change:
            change(page)
        b.close()
    return app


def test_submit_clicks_once_and_confirms(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    monkeypatch.setattr(applied, "mark_applied_in_pipeline", lambda cfg, job_id: True)
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: [])
    cfg.auto_submit = {**submit.DEFAULTS, "mode": "live"}
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8200), "submit.html")
    assert submit.submit_now(cfg, conn, app, chrome) == "confirmed"
    assert tracker.load(conn, app.id).state == AppState.APPLIED
    ev = [e["event"] for e in db.events_for_app(conn, app.id)]
    assert "auto_submitted" in ev and ev.count("auto_submit_click") == 1
    row = conn.execute("SELECT source, measured FROM review_outcomes WHERE app_id=?", (app.id,)).fetchone()
    assert row["source"] == "auto_submit" and row["measured"] == 0


def test_submit_refuses_a_changed_form_and_reports_errors(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    monkeypatch.setattr(applied, "mark_applied_in_pipeline", lambda cfg, job_id: True)
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: [])
    cfg.auto_submit = {**submit.DEFAULTS, "confirm_timeout_s": 40, "mode": "live"}   # slack for a loaded machine
    # Alex (or a page reset) changed the form after the fill: nothing is clicked
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8300), "submit.html",
                        change=lambda page: page.fill("#first_name", "Someone Else"))
    assert submit.submit_now(cfg, conn, app, chrome) == "not_submitted"
    assert tracker.load(conn, app.id).state == AppState.READY_FOR_REVIEW
    assert "auto_submit_click" not in [e["event"] for e in db.events_for_app(conn, app.id)]
    app2 = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8301), "submit.html?mode=error")
    assert submit.submit_now(cfg, conn, app2, chrome) == "error"
    a = tracker.load(conn, app2.id)
    assert a.state == AppState.NEEDS_HUMAN and a.reason == "submit_error"


def test_submit_is_held_when_a_precheck_finds_a_problem(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    monkeypatch.setattr(applied, "mark_applied_in_pipeline", lambda cfg, job_id: True)
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: [{"field": "Address", "value": "123 Main Street",
                                                                 "problem": "the address has no Apt 1"}])
    fixes = []
    monkeypatch.setattr(submit, "_run_fix", lambda *a, **k: fixes.append(a[-1]) or None)    # the fix fails
    cfg.auto_submit = {**submit.DEFAULTS, "mode": "live"}
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8400), "submit.html")
    assert submit.submit_now(cfg, conn, app, chrome) == "not_submitted"
    a = tracker.load(conn, app.id)
    assert a.state == AppState.NEEDS_HUMAN and a.reason == "precheck"
    assert "auto_submit_click" not in [e["event"] for e in db.events_for_app(conn, app.id)]
    assert len(fixes) == 1 and fixes[0][0]["label"] == "Address"          # one fix was tried before the hold


def test_a_fixed_problem_is_checked_again_and_submitted(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    # Alex, 2026-12-04: fix instead of hold; the checks run again on the fixed form
    from smartapply.models import FillReport
    monkeypatch.setattr(applied, "mark_applied_in_pipeline", lambda cfg, job_id: True)
    calls = []
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: calls.append(1) or (
        [{"field": "School", "value": "Other > Illinois", "severity": "wrong", "problem": "not his school",
          "better_value": "State University"}] if len(calls) == 1 else []))
    monkeypatch.setattr(submit, "_run_fix", lambda *a, **k: FillReport(status="ready_for_review"))
    cfg.auto_submit = {**submit.DEFAULTS, "mode": "live"}
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8401), "submit.html")
    assert submit.submit_now(cfg, conn, app, chrome) == "confirmed" and len(calls) == 2


def test_fix_items_take_wrong_and_doubtful():
    probs = [{"field": "School", "value": "Other", "severity": "wrong", "problem": "x", "better_value": "SU"},
             {"field": "Skills", "value": "C", "severity": "doubtful", "problem": "only C", "better_value": None},
             {"field": "How did you hear", "value": "Other", "severity": "doubtful", "problem": "y"},
             {"field": "page", "value": "Errors Found", "severity": "wrong", "problem": "the page shows an error"},
             {"field": "final check", "value": "", "problem": "did not run (timeout)"}]
    items = submit.fix_items(probs)
    # every doubtful note is tried too since 2026-12-15 (doubtful holds now); banners and not-run checks never
    assert [i["label"] for i in items] == ["School", "Skills", "How did you hear"]
    assert items[0]["wanted"] == "SU" and items[1]["what_went_wrong"].startswith("check (doubtful)")


def test_same_answer_as_last_hold_holds_again(conn, tmp_path):
    app = _ready_app(conn, tmp_path, job_id=8601)
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": [
        {"field": "Skills", "value": "C", "severity": "wrong", "problem": "only C"}]})
    same = {"fields": {"s": {"label": "Skills", "value": "C"}}}
    changed = {"fields": {"s": {"label": "Skills", "value": "Python, C++, SQL"}}}
    assert submit.same_answer_as_last_hold(conn, app, same)[0]["severity"] == "wrong"
    assert submit.same_answer_as_last_hold(conn, app, changed) == []
    # form_check's exact flags (no severity) are not repeated: form_check itself runs again
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": [
        {"field": "First Name", "value": "Alex", "problem": "name is not Alex Doe"}]})
    assert submit.same_answer_as_last_hold(conn, app, {"fields": {"f": {"label": "First Name", "value": "Alex"}}}) == []
    # a repeat is repeated while the value stays (marked as a model note), without stacking the prefix
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": [
        {"field": "Skills", "value": "C", "severity": "wrong", "problem": "only C"}]})
    rep = submit.same_answer_as_last_hold(conn, app, same)
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": rep})
    again = submit.same_answer_as_last_hold(conn, app, same)
    assert again[0]["problem"] == "unchanged since an earlier check held it: only C"
    # an old repeat of a form_check flag (severity added, no marker) is not repeated
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": [
        {"field": "First Name", "value": "Alex", "severity": "wrong",
         "problem": "unchanged since an earlier check held it: name is not Alex Doe"}]})
    assert submit.same_answer_as_last_hold(conn, app, {"fields": {"f": {"label": "First Name", "value": "Alex"}}}) == []


def test_job_notes_on_the_field_stop_a_repeat_hold(conn, tmp_path):
    # Nokia 2026-12-15: "State/Province Code" = Illinois held as "not IL"; the list only had names and the job's
    # notes said so, the model check passed, and only the repeat rule still held it
    app = _ready_app(conn, tmp_path, job_id=8602)
    db.add_event(conn, app.id, "needs_human", detail={"reason": "precheck", "problems": [
        {"field": "State/Province Code", "value": "Illinois", "severity": "wrong", "problem": "not IL"}]})
    same = {"fields": {"s": {"label": "State/Province Code", "value": "Illinois"}}}
    assert submit.same_answer_as_last_hold(conn, app, same)
    (Path(app.workdir) / "alex_notes.md").write_text(
        '- "State/Province Code": IL if it takes a code; if the list only has names, Illinois is correct.\n',
        encoding="utf-8")
    assert submit.same_answer_as_last_hold(conn, app, same) == []


def test_dry_mode_stops_one_click_short(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: [])
    cfg.auto_submit = {**submit.DEFAULTS, "mode": "dry"}
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8500), "submit.html")
    assert submit.submit_now(cfg, conn, app, chrome) == "dry"
    ev = [e["event"] for e in db.events_for_app(conn, app.id)]
    assert "auto_submit_dry" in ev and "auto_submit_click" not in ev
    assert tracker.load(conn, app.id).state == AppState.READY_FOR_REVIEW


def test_dry_mode_still_checks_a_held_form(cfg, conn, chrome, fixture_server, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(submit, "_prechecks", lambda *a, **k: seen.append(1) or [{"field": "Phone", "value": "1",
                                                                                   "problem": "too short"}])
    monkeypatch.setattr(submit, "PAUSE_FILE", tmp_path / "PAUSE")
    cfg.auto_submit = {**submit.DEFAULTS, "enabled_ats": ["*"], "mode": "dry"}
    app = _open_fixture(chrome, fixture_server, conn, _ready_app(conn, tmp_path, job_id=8600), "submit.html")
    # no answer checks on file: the gate holds it, the double checks still run
    assert submit.maybe_submit(cfg, conn, app, chrome) is None
    ev = {e["event"]: e for e in db.events_for_app(conn, app.id)}
    assert seen and "auto_submit_held" in ev and "dry_run" in ev and "auto_submit_click" not in ev
    assert "Phone" in str(ev["dry_run"]["detail"])
    assert tracker.load(conn, app.id).state == AppState.READY_FOR_REVIEW


def test_rescue_only_when_every_leftover_is_mechanical():
    from smartapply.filler import rescue_items
    pk = AnswerPacket({"sms": Answer("sms", "Yes")}, [])
    rep = FillReport(status="needs_human", reason="adapter_error", fields=[
        FieldOutcome("app", "sms", "Consent to receive text messages", "Yes", None, "failed", "LookupError: no yes/no buttons in this field"),
        FieldOutcome("app", "name", "Name", "Alex", "Alex", "filled")])
    items, his = rescue_items(rep, pk)
    assert [i["wanted"] for i in items] == ["Yes"] and not his
    rep.fields.append(FieldOutcome("app", "visa", "Sponsorship?", None, None, "left_for_human", "knock-out question: answer it yourself"))
    rep.fields.append(FieldOutcome("app", "src", "How did you hear?", "Career fair", "Career fair", "failed", "check: invented"))
    items, his = rescue_items(rep, pk)
    assert len(items) == 1 and len(his) == 2


def test_same_role_under_two_names():
    from smartapply.submit import same_role
    assert same_role("Samsung", "Intern, AI Storage Systems Engineering",
                     "Samsung Semiconductor", "AI Storage Systems Engineering Intern")
    assert same_role("Moloco", "Software Engineer Intern", "Moloco", "Software Engineer Intern - Summer 2027")
    assert not same_role("Samsung", "Compiler Engineer Intern", "Samsung", "Intern, Serdes Analog Design Engineer")
    assert not same_role("Moloco", "Software Engineer Intern", "Moloco", "Machine Learning Engineer Intern")
    assert not same_role("Apple", "Software Engineer Intern", "Applied Materials", "Software Engineer Intern")
