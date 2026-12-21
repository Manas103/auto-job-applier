"""Claude in Chrome speed test (Alex, 2026-12-15): setups A (improved Claude in Chrome), B (split: Smart Apply's
adapter first, then the same session) and C (Smart Apply alone), assigned by rotation per site group; measure runs;
the guard's one-call page read; the page plan; the blind review PDFs."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

from smartapply import chrome_lane, cic_plan, cic_test, db, release, tracker, trial_review
from smartapply.answers import AnswerPacket
from smartapply.models import Answer, AppState, Question
from smartapply.profile import Profile

ROOT = Path(__file__).resolve().parent.parent


def _app(conn, tmp_path, job_id, ats="greenhouse", company="Acme", url="https://x"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url=url, ats=ats,
                                   ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


def _cfg(cfg, **kw):
    cfg.cic_test = {"enabled": True, "per_cell": 2, "max_days": 5, "measure_first": False, **kw}
    cfg.chrome_trial = {"enabled": False, "device_id": "SA-DEV"}
    cfg.chrome_lane = {**chrome_lane.DEFAULTS, "device_id": "MAIN-DEV"}
    return cfg


def _guard():
    spec = importlib.util.spec_from_file_location("chrome_lane_guard", ROOT / "hooks" / "chrome_lane_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_groups_and_setups():
    assert cic_test.group_of("workday") == "workday" and cic_test.setups_for("workday") == ("A", "B", "C")
    assert cic_test.group_of("ashby") == "gh_ashby" and cic_test.setups_for("greenhouse") == ("A", "B", "C")
    assert cic_test.setups_for("lever") == ("A",) and cic_test.setups_for("workable") == ("A",)
    assert cic_test.setups_for(None) == ("A", "C")                  # other sites: no split
    assert cic_test.setups_for("icims") == ("A",)                   # his Chrome: never Smart Apply
    assert cic_test.setups_for("smartrecruiters") == ()             # his do-it-yourself pile


def test_rotation_per_group_and_full_cells(cfg, conn, tmp_path):
    _cfg(cfg)
    got = []
    for i in range(8):
        a = _app(conn, tmp_path, 100 + i, "workday")
        cell = cic_test.assign(cfg, conn, "workday")
        if cell is None:
            got.append(None)
            continue
        cic_test.enroll(cfg, conn, a.id, "workday", *cell)
        got.append(cell[1])
    assert got == ["A", "B", "C", "A", "B", "C", None, None]          # 2 per cell, then out of the test
    # a skipped job (duplicate, a posting Alex skipped) gives its slot back
    first_a = cic_test._members(conn)[0][0]
    tracker.transition(conn, first_a, AppState.SKIPPED, "duplicate")
    assert cic_test.cell_counts(conn)[("workday", "A")] == 1
    assert cic_test.assign(cfg, conn, "workday") == ("workday", "A")
    g = _app(conn, tmp_path, 200, "greenhouse")
    assert cic_test.assign(cfg, conn, "greenhouse") == ("gh_ashby", "A")   # each group rotates on its own
    d = cic_test.enroll(cfg, conn, g.id, "greenhouse", "gh_ashby", "A")
    assert d["where"] == "sa" and d["device"] == "SA-DEV" and d["playbook"] == cic_test.PLAYBOOK_VERSION
    assert chrome_lane.device(cfg, conn, g) == ("SA-DEV", "sa")


def test_measure_run_holds_its_cell_until_read(cfg, conn, tmp_path):
    _cfg(cfg, measure_first=True)
    a = _app(conn, tmp_path, 1, "lever")
    d = cic_test.enroll(cfg, conn, a.id, "lever", *cic_test.assign(cfg, conn, "lever"))
    assert d["measure"] is True and d["where"] == "main"
    assert cic_test.assign(cfg, conn, "lever") is None                # waits for my reading of the measure run
    tracker.note(conn, a.id, cic_test.MEASURED_EVENT, {"go": False})
    assert cic_test.assign(cfg, conn, "lever") == ("lever_workable", "A")
    b = _app(conn, tmp_path, 2, "lever")
    assert cic_test.enroll(cfg, conn, b.id, "lever", "lever_workable", "A")["measure"] is False


def test_test_ends_after_max_days(cfg, conn, tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    _cfg(cfg, max_days=1)
    toasts = []
    monkeypatch.setattr("smartapply.notify.toast", lambda *a, **k: toasts.append(a))
    a = _app(conn, tmp_path, 1, "workday")
    cic_test.enroll(cfg, conn, a.id, "workday", "workday", "A")
    assert cic_test.active(cfg, conn)
    later = datetime.now(timezone.utc) + timedelta(days=2)
    assert not cic_test.active(cfg, conn, now=later) and len(toasts) == 1
    assert not cic_test.active(cfg, conn) and len(toasts) == 1        # ended for good, one toast


def test_release_routes_by_setup(cfg, conn, pipeline, tmp_path, monkeypatch):
    _cfg(cfg)
    cfg.release = {"enabled": True, "max_queued": 3}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    rows = [{"id": 300 + i, "ats": "workday", "company": f"C{i}", "priority": 1, "url": f"https://w{i}"} for i in range(3)]
    monkeypatch.setattr("smartapply.batch.pick_candidates", lambda *a, **k: rows)
    made = {}

    def enqueue_job(conn_, cfg_, r, profile_resume_name=None):
        if r["id"] not in made:
            made[r["id"]] = _app(conn, tmp_path, r["id"], r["ats"], r["company"])
        return made[r["id"]]
    monkeypatch.setattr("smartapply.intake.enqueue_job", enqueue_job)
    monkeypatch.setattr("smartapply.intake.job_tier", lambda *a, **k: "S")
    fills, chrome = [], []
    release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append,
                 enqueue_chrome=chrome.append, chrome_busy=0, chrome_slots=3)
    assert len(chrome) == 2 and len(fills) == 1                       # A and B to the lane, C to Smart Apply
    setups = [cic_test.member(conn, a)["setup"] for a in chrome + fills]
    assert setups == ["A", "B", "C"]
    lanes = [json.loads(r[0])["lane"] for r in conn.execute("SELECT detail FROM app_events WHERE event='release_queued' ORDER BY id")]
    assert lanes == ["chrome", "chrome", "smartapply"]


def test_guard_swaps_the_read_token_and_refuses_other_javascript():
    g = _guard()
    js = "mcp__claude-in-chrome__javascript_tool"
    out = g.decide({"tool_name": js, "tool_input": {"action": "javascript_exec", "tabId": 1, "text": "SA_READ_FORM"}}, {})
    h = out["hookSpecificOutput"]
    assert h["permissionDecision"] == "allow" and "window.__saRead = " in h["updatedInput"]["text"]
    part3 = g.decide({"tool_name": js, "tool_input": {"tabId": 1, "text": "SA_READ_FORM 3"}}, {})["hookSpecificOutput"]
    assert "window.__saRead = " not in part3["updatedInput"]["text"] and "':3/' + n" in part3["updatedInput"]["text"]
    assert h["updatedInput"]["tabId"] == 1
    for bad in ("document.querySelector('form').submit()", "SA_READ_FORM; document.forms[0].submit()"):
        assert g.decide({"tool_name": js, "tool_input": {"text": bad}}, {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    batch = {"tool_name": "mcp__claude-in-chrome__browser_batch", "tool_input": {"actions": [
        {"name": "form_input", "input": {"ref": "ref_1", "value": "x", "tabId": 1}},
        {"name": "javascript_tool", "input": {"text": "SA_READ_FORM", "tabId": 1}}]}}
    out = g.decide(batch, {})["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow"
    steps = out["updatedInput"]["actions"]
    assert steps[0]["input"]["value"] == "x" and "__SA_READ__" in steps[1]["input"]["text"]
    plain = g.decide({"tool_name": "mcp__claude-in-chrome__read_page", "tool_input": {"tabId": 1}}, {})
    assert "updatedInput" not in plain["hookSpecificOutput"]
    # a session never closes a tab (Workday 1030 split, 2026-12-15: it closed its own form before Smart Apply's part)
    close = {"tool_name": "mcp__claude-in-chrome__tabs_close_mcp", "tool_input": {"tabId": 1}}
    assert g.decide(close, {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    in_batch = {"tool_name": "mcp__claude-in-chrome__browser_batch", "tool_input": {"actions": [
        {"name": "tabs_close_mcp", "input": {"tabId": 1}}]}}
    assert g.decide(in_batch, {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "tabs_close_mcp" not in chrome_lane.FILL_TOOLS


def test_post_hook_saves_the_page_read(tmp_path):
    """Claude in Chrome cuts a javascript result at 1000 characters: a read comes in parts, stitched by the hook."""
    g = _guard()
    read = {"url": "https://x/form", "title": "t", "fields": [["first", "First Name", "text", "Alex"]] * 40, "lines": []}
    s = json.dumps(read)
    chunks = [s[i:i + g.READ_PART] for i in range(0, len(s), g.READ_PART)]
    n = len(chunks)
    assert n > 1
    part = lambda k: f"__SA_READ__ab12c:{k}/{n}:{chunks[k - 1]}__SA_END__"  # noqa: E731
    env = {"SA_WORKDIR": str(tmp_path)}
    assert g.capture({"tool_response": [{"type": "text", "text": part(1)}]}, env) == 0       # waits for the rest
    rest = "\n".join(part(k) for k in range(2, n + 1))                                        # one batch
    assert g.capture({"tool_response": {"content": [{"text": rest}, {"text": "Tab Context: ..."}]}}, env) == 1
    saved = [json.loads(x) for x in (tmp_path / "page_reads.jsonl").read_text(encoding="utf-8").splitlines()]
    assert saved[0]["fields"][0][3] == "Alex" and len(saved[0]["fields"]) == 40 and saved[0]["url"] == "https://x/form"
    assert json.loads((tmp_path / "page_read_parts.json").read_text(encoding="utf-8")) == {}
    # a cut result (no end marker) is never saved
    assert g.capture({"tool_response": [{"text": "__SA_READ__zz:1/1:{\"fields\": [[\"a\", \"b\", \"c\", \"d[TRUNCATED]"}]}, env) == 0


def test_page_plan_groups_workday_answers_by_page():
    profile = Profile()
    qs = [Question("primaryQuestionnaire--a", "Are you legally authorized to work in the U.S.?", "select", True, ["Yes", "No"]),
          Question("secondaryQuestionnaire--b", "Veteran?", "select", False, ["I am not a veteran", "I am a veteran"]),
          Question("primaryQuestionnaire--c", "Citizenship country", "text", True)]
    pk = AnswerPacket(unanswered_required=[], answers={"primaryQuestionnaire--a": Answer("primaryQuestionnaire--a", "yes", "profile"),
                                         "secondaryQuestionnaire--b": Answer("secondaryQuestionnaire--b", "I am not a veteran", "profile"),
                                         "primaryQuestionnaire--c": Answer("primaryQuestionnaire--c", None, "needs_human",
                                                                           needs_human="his")})
    pages = cic_plan.workday_plan(profile, [], ["Python", "CI", "SQL"], qs, pk)
    names = [p["page"] for p in pages]
    assert names[:2] == ["My Information", "My Experience"] and names[-3:] == ["Voluntary Disclosures", "Self Identify", "Review"]
    q1 = next(p for p in pages if p["page"] == "Application Questions")["answers"]
    assert q1[0]["pick_exactly"] == "Yes"                             # the option's own text, not the drafted case
    assert q1[1]["do"].startswith("LEFT FOR ALEX")
    assert next(p for p in pages if p["page"].startswith("Application Questions (second"))["answers"][0]["answer"] == "I am not a veteran"
    skills = next(p for p in pages if p["page"] == "My Experience")["fill"]["Skills (exact matches on the list only, up to 8)"]
    assert skills == ["Python", "SQL"]                                # fragments like "CI" left out


def test_start_url_goes_to_the_form():
    assert cic_plan.start_url("lever", "https://jobs.lever.co/acme/123") == "https://jobs.lever.co/acme/123/apply"
    assert cic_plan.start_url("ashby", "https://jobs.ashbyhq.com/acme/9?src=x") == "https://jobs.ashbyhq.com/acme/9/application"
    assert cic_plan.start_url("workable", "https://apply.workable.com/acme/j/ABC/") == "https://apply.workable.com/acme/j/ABC/apply/"
    assert cic_plan.start_url("workday", "https://x.wd1.myworkdayjobs.com/en-US/Ext/job/Austin/SWE_R1") \
        == "https://x.wd1.myworkdayjobs.com/en-US/Ext/job/Austin/SWE_R1/apply/applyManually"
    assert cic_plan.site_key(None, "https://careers.rivian.com/jobs/37339?icims=1") == "icims"
    assert cic_plan.site_key(None, "https://abc.fa.us2.oraclecloud.com/hcmUI/x") == "oracle"
    assert cic_plan.site_key(None, "https://recruiting2.ultipro.com/a/JobBoard/b/OpportunityDetail?opportunityId=c") == "ultipro"
    assert cic_plan.site_notes(None, "https://recruiting.ultipro.com/a").startswith("# SITE NOTES: UKG")
    assert cic_plan.site_notes("workable", "").startswith("# SITE NOTES: Workable")


def test_split_rows_join_the_session_rows(tmp_path):
    (tmp_path / "prefill_report.json").write_text(json.dumps({"fields": [
        {"page": "my_information", "name": "firstName", "label": "First Name", "intended": "Alex", "observed": "Alex", "status": "filled"},
        {"page": "my_experience", "name": "school", "label": "School", "intended": "SU", "observed": None, "status": "failed"},
        {"page": "my_information", "name": "page", "label": "page", "intended": None, "observed": None, "status": "left_for_human"}]}),
        encoding="utf-8")
    snap = {"fields": [["q1", "Are you authorized?", "select", "Yes"]]}
    out = chrome_lane.with_split_rows(SimpleNamespace(workdir=tmp_path), snap)
    labels = [r[1] for r in out["fields"]]
    assert labels == ["Are you authorized?", "First Name"]           # Smart Apply's filled rows only, no duplicates


def test_measure_compare_scores_text_and_screenshot(tmp_path):
    (tmp_path / "reading_check.json").write_text(json.dumps({"pages": [{"index": 0, "page": "One", "url": "https://x/form",
        "fields": [{"label": "First Name", "kind": "text", "text": "Alex", "screenshot": "Alex"},
                   {"label": "Degree", "kind": "dropdown", "text": "Select One", "screenshot": "Bachelor's Degree"}]}]}),
        encoding="utf-8")
    (tmp_path / "page_reads.jsonl").write_text(json.dumps({"url": "https://x/form", "fields": [
        ["f", "First Name", "text", "Alex"], ["d", "Degree", "button", "Bachelor's Degree"]], "lines": []}) + "\n",
        encoding="utf-8")
    rows = cic_test.compare_reads(tmp_path)
    by = {r["label"]: r for r in rows}
    assert by["First Name"]["text_ok"] and by["First Name"]["screenshot_ok"]
    assert not by["Degree"]["text_ok"] and by["Degree"]["screenshot_ok"]


def test_measure_compare_skips_a_page_read_taken_before_filling(tmp_path):
    vals = [("Location", "Springfield, IL", ""), ("Company", "State University", "Acme Labs"),
            ("Portfolio", "https://github.com/x", ""), ("Gender", "Male", "Select ..."), ("Name", "Alex", "Alex")]
    (tmp_path / "reading_check.json").write_text(json.dumps({"pages": [{"index": 0, "page": "One", "url": "https://x/form",
        "fields": [{"label": l, "kind": "text", "text": v, "screenshot": v} for l, v, _ in vals]}]}), encoding="utf-8")
    (tmp_path / "page_reads.jsonl").write_text(json.dumps({"url": "https://x/form", "fields": [
        [l, l, "text", t] for l, _, t in vals], "lines": []}) + "\n", encoding="utf-8")
    rows = cic_test.compare_reads(tmp_path)
    assert rows and all(r.get("stale") and r["text_ok"] is None for r in rows)


def test_session_counts_from_the_log(tmp_path):
    lines = ["==== claude run 2026-12-15 13:00:00 cwd=x"]
    msg = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "mcp__claude-in-chrome__computer", "input": {"action": "screenshot"}},
        {"type": "tool_use", "name": "mcp__claude-in-chrome__browser_batch", "input": {"actions": [
            {"name": "form_input", "input": {"ref": "ref_1"}},
            {"name": "computer", "input": {"action": "left_click", "ref": "ref_2"}},
            {"name": "computer", "input": {"action": "left_click", "coordinate": [1, 2]}}]}}]}}
    lines.append(json.dumps(msg))
    (tmp_path / "chrome_lane.log").write_text("\n".join(lines), encoding="utf-8")
    c = cic_test.session_counts(tmp_path)
    assert c["screenshots"] == 1 and c["batches"] == 1 and c["by_ref"] == 2 and c["by_coordinates"] == 1
    assert cic_test.session_counts(tmp_path, since="2026-12-15 14:00:00") == {}


def test_blind_pdfs_and_trial_page(cfg, conn, tmp_path):
    _cfg(cfg)
    key_path = tmp_path / "key.json"
    a = _app(conn, tmp_path, 1, "workday", "Snap")
    b = _app(conn, tmp_path, 2, "workday", "Intel")
    cic_test.enroll(cfg, conn, a.id, "workday", "workday", "A")
    cic_test.enroll(cfg, conn, b.id, "workday", "workday", "C")
    # setup C's every field comes from Smart Apply's fill report
    (Path(b.workdir) / "fill_report.json").write_text(json.dumps({"status": "ready_for_review", "fields": [
        {"page": "my_information", "name": "firstName", "label": "First Name", "intended": "Alex", "observed": "Alex", "status": "filled"}]}),
        encoding="utf-8")
    (Path(a.workdir) / "chrome_snapshot.json").write_text(json.dumps({"status": "ready_for_review",
        "fields": [["x", "Phone", "text", "4075550142"]]}), encoding="utf-8")
    key = trial_review.test_key(key_path)
    assert sorted(key["letters"]["workday"].values()) == ["X", "Y", "Z"]
    assert trial_review.test_key(key_path) == key                     # made once
    cells = trial_review.test_cells(conn, key_path)
    assert [(c["setup"], len(c["ids"])) for c in sorted(cells, key=lambda c: c["setup"])] == [("A", 1), ("C", 1)]
    letter_c = key["letters"]["workday"]["C"]
    html = trial_review.cell_html(conn, "workday", letter_c, key_path)
    assert f"setup {letter_c}" in html and "Intel" in html and "Snap" not in html and "First Name" in html
    assert "Smart Apply alone" not in html and "Claude in Chrome" not in html
    from smartapply.web import views
    page = views.speed_test_page(cells, "tok", key, [])
    assert f"Setup {letter_c}" in page and "Smart Apply alone" not in page   # blind until every PDF is marked read
    for x in (a, b):
        db.update_application(conn, x.id, state="ready_for_review")
    for c in cells:
        trial_review.mark_reviewed(c["group"], c["letter"], key_path)
    done = trial_review.test_cells(conn, key_path)
    page = views.speed_test_page(done, "tok", trial_review.test_key(key_path), [])
    assert "Smart Apply alone" in page and "Claude in Chrome alone" in page


def test_measure_hold_never_resumes_into_the_gate(conn, tmp_path):
    a = _app(conn, tmp_path, 1, "lever")
    db.add_event(conn, a.id, "ready_for_review", detail={"lane": "chrome"})
    assert chrome_lane.undecided(conn, a.id)
    tracker.note(conn, a.id, cic_test.HOLD_EVENT, {"why": "measure"})
    assert not chrome_lane.undecided(conn, a.id)


def test_fresh_sa_release_exemption_carries_into_the_fill(conn, tmp_path):
    from smartapply import usage
    a = _app(conn, tmp_path, 1, "workday")
    b = _app(conn, tmp_path, 2, "workday")
    db.add_event(conn, a.id, "release_queued", detail={"lane": "smartapply", "class": "fresh", "caps_exempt": True})
    db.add_event(conn, b.id, "release_queued", detail={"lane": "smartapply", "class": "d", "caps_exempt": False})
    assert release.caps_exempt_for(conn, a.id) and not release.caps_exempt_for(conn, b.id)
    with usage.caps_exempt(release.caps_exempt_for(conn, a.id)):
        assert usage._caps_exempt.get() is True
    assert usage._caps_exempt.get() is False


def test_a_usage_brake_stop_is_retried_not_held():
    from smartapply import health
    res = SimpleNamespace(subtype="usage_brake", ok=False, result_text="this project used 12.2% of the week today")
    assert chrome_lane._infra(res)
    assert health.is_infra("chrome lane crash: InfraError: chrome lane: usage_brake: this project used 12%")


def test_exemption_survives_a_retry_release(conn, tmp_path):
    a = _app(conn, tmp_path, 1, "workday")
    db.add_event(conn, a.id, "release_queued", detail={"lane": "chrome", "class": "fresh", "caps_exempt": True})
    db.add_event(conn, a.id, "release_queued", detail={"lane": "chrome", "after": "infra_retry"})
    assert release.caps_exempt_for(conn, a.id)


def test_search_enter_runs_only_in_a_formless_search_box():
    """Workday prompt lists search only on Enter (Intel: 'No Items' for every school query without it)."""
    import pytest
    g = _guard()
    js = "mcp__claude-in-chrome__javascript_tool"
    out = g.decide({"tool_name": js, "tool_input": {"tabId": 1, "text": "SA_SEARCH_ENTER"}}, {})["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow" and out["updatedInput"]["text"] == g.SEARCH_JS
    batch = {"tool_name": "mcp__claude-in-chrome__browser_batch", "tool_input": {"actions": [
        {"name": "javascript_tool", "input": {"text": "SA_SEARCH_ENTER", "tabId": 1}}]}}
    assert g.decide(batch, {})["hookSpecificOutput"]["updatedInput"]["actions"][0]["input"]["text"] == g.SEARCH_JS
    assert g.decide({"tool_name": js, "tool_input": {"text": "SA_SEARCH_ENTER; x()"}}, {})["hookSpecificOutput"]["permissionDecision"] == "deny"
    from playwright.sync_api import sync_playwright
    page_file = Path(__file__).parent / "fixtures" / "pages" / "workday_widgets.html"
    with sync_playwright() as pw:
        try:
            b = pw.chromium.launch()
        except Exception:  # noqa: BLE001
            pytest.skip("no Playwright Chromium")
        try:
            page = b.new_page()
            page.goto(page_file.as_uri() + "#prompt")
            page.click("#school_in")
            page.fill("#school_in", "State University")
            assert "ok" in page.evaluate(g.SEARCH_JS)
            opts = page.locator("[data-automation-id=promptOption]").all_inner_texts()
            assert "State University" in opts
            # a form input: refused, nothing sent
            page.set_content("<form><input id='q' placeholder='Search'></form>")
            page.click("#q")
            assert "refused" in page.evaluate(g.SEARCH_JS)
            page.set_content("<input id='n' placeholder='First name'>")
            page.click("#n")
            assert "refused" in page.evaluate(g.SEARCH_JS)
        finally:
            b.close()


def test_lane_gets_one_fix_pass_before_submit(cfg, conn, tmp_path, monkeypatch):
    """Intel 2026-12-15: Workday address without its apartment was held with no fix pass in the lane."""
    a = _app(conn, tmp_path, 1, "workday")
    Path(a.workdir).mkdir(parents=True, exist_ok=True)
    (Path(a.workdir) / "chrome_session.txt").write_text("sess-1", encoding="utf-8")
    tracker.note(conn, a.id, "fill_started", {"lane": "chrome"})
    held = [{"field": "Address", "value": "123 Main Street", "problem": "the address has no Apt 1"}]
    prompts, checks = [], iter([[]])
    monkeypatch.setattr(chrome_lane, "_run", lambda cfg_, app, prompt, phase, resume=None:
                        prompts.append((prompt, resume)) or SimpleNamespace(ok=True, subtype="success", result_text=""))
    monkeypatch.setattr(chrome_lane, "_record", lambda *x, **k: None)
    monkeypatch.setattr(chrome_lane, "_infra", lambda res: None)
    monkeypatch.setattr(chrome_lane, "_snapshot_after", lambda *x, **k: {"status": "ready_for_review"})
    monkeypatch.setattr(chrome_lane, "check", lambda *x, **k: next(checks))
    assert chrome_lane._fix_once(cfg, conn, a, Profile(), held) == []
    assert len(prompts) == 1 and prompts[0][1] == "sess-1" and "Apt 1" in prompts[0][0]
    # once per fill: the next hold stands
    assert chrome_lane._fix_once(cfg, conn, a, Profile(), held) == held and len(prompts) == 1
    # page banners are not fixable
    tracker.note(conn, a.id, "fill_started", {"lane": "chrome"})
    assert chrome_lane._fix_once(cfg, conn, a, Profile(), [{"field": "page", "value": "", "problem": "error banner"}]) \
        == [{"field": "page", "value": "", "problem": "error banner"}] and len(prompts) == 1


def test_split_handoff_says_when_smart_apply_stopped_at_sign_in():
    from smartapply import cic_help
    stuck = SimpleNamespace(status="needs_human", reason="login", pages_completed=0, fields=[],
                            notes=["login: still on the sign-in page"])
    ok, msg, counts = cic_help.split_handoff("workday", stuck, "")
    assert not ok and "stopped early (login" in msg and "filled its part" not in msg and counts["filled"] == 0
    done = SimpleNamespace(status="handoff", reason="questions_primary", pages_completed=3, fields=[], notes=[])
    ok, msg, _ = cic_help.split_handoff("workday", done, "")
    assert ok and "filled its part" in msg
    ok, msg, _ = cic_help.split_handoff("ashby", None, "TimeoutError: x")
    assert not ok and "stopped early (TimeoutError" in msg


def test_alex_notes_reach_the_fill_prompt_and_the_checks(tmp_path):
    """An answer he gave in chat for one job (Zurich, Nokia 2026-12-15) goes into that job's prompt and checks only."""
    from smartapply import audit
    from smartapply.adapters import agent
    app = SimpleNamespace(workdir=tmp_path, role_folder="nope")
    assert agent._job_notes(app) == "" and audit._job_notes_block(app) == ""
    (tmp_path / agent.JOB_NOTES).write_text("- 15-20 hours a week during college: Yes\n", encoding="utf-8")
    assert "ALEX_NOTES" in agent._job_notes(app) and "15-20 hours" in agent._job_notes(app)
    assert "15-20 hours" in audit._truth_sources(app)


def test_status_file_lists_cells_and_jobs_in_plain_words(cfg, conn, tmp_path):
    _cfg(cfg)
    a = _app(conn, tmp_path, 400, "workday")
    cic_test.enroll(cfg, conn, a.id, "workday", *cic_test.assign(cfg, conn, "workday"))
    path = cic_test.write_status(cfg, conn, tmp_path / "status.md")
    text = path.read_text(encoding="utf-8")
    assert "| Workday | A | 1 of 2 |" in text and "In line to fill" in text and "—" not in text
