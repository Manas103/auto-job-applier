"""Claude in Chrome trial (Alex, 2026-12-15): routing every released job to the Chrome lane, where each one runs,
the helpers that do the one step the session cannot, and the stricter checks."""

from __future__ import annotations

import json
from types import SimpleNamespace

from playwright.sync_api import sync_playwright

from smartapply import chrome_lane, chrome_trial, cic_help, db, release, tracker
from smartapply.models import AppState


def _app(conn, tmp_path, job_id, ats="greenhouse", company="Acme"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url="https://x", ats=ats,
                                   ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


def _cfg(cfg, **trial):
    cfg.chrome_trial = {"enabled": True, "size": 2, "device_id": "SA-DEV", **trial}
    cfg.chrome_lane = {**chrome_lane.DEFAULTS, "device_id": "MAIN-DEV"}
    return cfg


def test_device_lever_stays_in_his_chrome(cfg):
    _cfg(cfg)
    assert chrome_trial.device_for(cfg, "lever") == ("MAIN-DEV", "main")
    assert chrome_trial.device_for(cfg, "icims") == ("MAIN-DEV", "main")
    assert chrome_trial.device_for(cfg, "workday") == ("SA-DEV", "sa")
    cfg.chrome_trial = {"enabled": True, "size": 2, "device_id": ""}
    assert chrome_trial.device_for(cfg, "workday") == ("MAIN-DEV", "main")      # no SmartApply extension: his Chrome


def test_trial_counts_to_size_then_ends(cfg, conn, tmp_path, monkeypatch):
    _cfg(cfg)
    toasts = []
    monkeypatch.setattr("smartapply.notify.toast", lambda *a, **k: toasts.append(a))
    a, b = _app(conn, tmp_path, 1, "workday"), _app(conn, tmp_path, 2, "lever")
    assert chrome_trial.active(cfg, conn)
    d = chrome_trial.enroll(cfg, conn, a.id, "workday")
    assert d["where"] == "sa" and d["n"] == 1
    chrome_trial.enroll(cfg, conn, b.id, "lever")
    assert not chrome_trial.active(cfg, conn) and len(toasts) == 1
    assert not chrome_trial.active(cfg, conn) and len(toasts) == 1           # the toast fires once
    assert chrome_lane.device(cfg, conn, a) == ("SA-DEV", "sa")
    assert chrome_lane.device(cfg, conn, b) == ("MAIN-DEV", "main")
    other = _app(conn, tmp_path, 3, "lever")
    assert chrome_lane.device(cfg, conn, other) == ("MAIN-DEV", "main")      # not in the trial: his Chrome as before


def test_release_tick_routes_every_job_to_the_chrome_lane(cfg, conn, pipeline, tmp_path, monkeypatch):
    _cfg(cfg, size=30)
    cfg.release = {"enabled": True, "max_queued": 2}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    rows = [{"id": 105, "ats": "greenhouse", "company": "Acme", "priority": 1, "url": "https://x"},
            {"id": 106, "ats": "workday", "company": "Beta", "priority": 1, "url": "https://y"},
            {"id": 107, "ats": "ashby", "company": "Gamma", "priority": 1, "url": "https://z"}]
    monkeypatch.setattr("smartapply.batch.pick_candidates", lambda *a, **k: rows)
    made = {}

    def enqueue_job(conn_, cfg_, r, profile_resume_name=None):
        if r["id"] not in made:
            made[r["id"]] = _app(conn, tmp_path, r["id"], r["ats"], r["company"])
        return made[r["id"]]
    monkeypatch.setattr("smartapply.intake.enqueue_job", enqueue_job)
    monkeypatch.setattr("smartapply.intake.job_tier", lambda *a, **k: "S")
    fills, chrome = [], []
    out = release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append,
                       enqueue_chrome=chrome.append, chrome_busy=1)
    assert fills == [] and len(chrome) == 1 and out == [105]                 # one slot: the lane runs one at a time
    ev = conn.execute("SELECT detail FROM app_events WHERE event='release_queued'").fetchone()[0]
    assert json.loads(ev)["lane"] == "chrome" and json.loads(ev)["trial"]["where"] == "sa"
    cfg.chrome_trial = {"enabled": False}
    out = release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append,
                       enqueue_chrome=chrome.append, chrome_busy=1)
    assert fills and len(chrome) == 1                                       # trial off: the SmartApply worker again


def test_release_tick_skips_a_paused_company(cfg, conn, pipeline, tmp_path, monkeypatch):
    # Alex 2026-12-15: CoBot paused for now after 8 roles went out in 35 minutes
    cfg.chrome_trial = {"enabled": False}
    cfg.release = {"enabled": True, "max_queued": 2, "paused_companies": ["CoBot"]}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    rows = [{"id": 201, "ats": "ashby", "company": "Cobot", "priority": 1, "url": "https://x"},
            {"id": 202, "ats": "greenhouse", "company": "Acme", "priority": 1, "url": "https://y"}]
    monkeypatch.setattr("smartapply.batch.pick_candidates", lambda *a, **k: rows)
    monkeypatch.setattr("smartapply.intake.enqueue_job",
                        lambda conn_, cfg_, r, profile_resume_name=None: _app(conn, tmp_path, r["id"], r["ats"], r["company"]))
    monkeypatch.setattr("smartapply.intake.job_tier", lambda *a, **k: "S")
    fills = []
    out = release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append)
    assert out == [202]


def test_runner_refills_follow_the_lane(cfg, conn, tmp_path):
    from smartapply.daemon import Runner
    a, b = _app(conn, tmp_path, 1), _app(conn, tmp_path, 2)
    db.add_event(conn, a.id, "release_queued", detail={"lane": "chrome"})
    r = Runner.__new__(Runner)
    import queue
    r.q, r.chrome_q = queue.Queue(), queue.Queue()
    r.conn = lambda: conn
    r.enqueue_fill(a.id)
    r.enqueue_fill(b.id)
    assert r.chrome_q.get_nowait() == a.id and r.q.get_nowait() == b.id


def test_merge_keeps_earlier_pages_and_prefers_the_page_read():
    lane = {"fields": [["a", "First name", "text", "Alex"], ["b", "School", "text", "SU (from page 1)"]], "lines": ["x"]}
    own = {"url": "u", "fields": {"k1": {"label": "First Name", "type": "text", "value": "Alex V"}}, "lines": ["page"]}
    got = chrome_lane._merge(lane, own)
    assert got["fields"][0] == ["k1", "First Name", "text", "Alex V"]
    assert ["b", "School", "text", "SU (from page 1)"] in got["fields"] and len(got["fields"]) == 2
    assert chrome_lane._merge(lane, None) is lane


def test_check_holds_doubtful_and_reroll(cfg, conn, tmp_path, monkeypatch):
    _cfg(cfg)
    app = _app(conn, tmp_path, 5, "lever")
    (app.workdir / "fill_snapshot.json").write_text(json.dumps({"fields": [["s", "Skills", "text", "C"]], "lines": []}))
    monkeypatch.setattr(chrome_lane.form_check, "problems", lambda *a, **k: [])
    monkeypatch.setattr(chrome_lane, "_audit_fill", lambda *a, **k: [])

    def pre(cfg_, conn_, app_, page, snap, notes=None):
        notes.append({"field": "Skills", "value": "C", "problem": "only one skill", "severity": "doubtful"})
        return []
    monkeypatch.setattr("smartapply.submit._prechecks", pre)
    held = chrome_lane.check(cfg, conn, app, SimpleNamespace())
    assert held and held[0]["severity"] == "doubtful"


def test_blocked_reason_maps_kinds():
    assert chrome_lane._blocked_reason({"blocked": {"kind": "login"}}, "") == "login"
    assert chrome_lane._blocked_reason({"blocked": {"kind": "code"}}, "") == "verification_pending"
    assert chrome_lane._blocked_reason({"reason": "upload"}, "") == "adapter_error"


def test_help_needs_the_smartapply_chrome_for_page_steps(cfg, conn, tmp_path):
    app = _app(conn, tmp_path, 8, "workday")
    ok, msg = cic_help.help_once(cfg, conn, app, SimpleNamespace(), {"kind": "login"}, where="main", since=0)
    assert not ok and "own Chrome" in msg
    ok, msg = cic_help.help_once(cfg, conn, app, SimpleNamespace(), {"kind": "captcha"}, where="sa", since=0)
    assert not ok and "no helper" in msg


def test_upload_reaches_a_closed_shadow_root(chrome, fixture_server, tmp_path):
    """SmartRecruiters' resume dropzone sits in a closed shadow root no browser tool reaches (2026-12-02); CDP's
    pierced document does."""
    wd = tmp_path / "w"
    wd.mkdir()
    (wd / "Alex_Resume.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    app = SimpleNamespace(id=7, workdir=wd, url=fixture_server.url("shadow_upload.html"))
    prof = SimpleNamespace(resume_filename="Alex_Resume.pdf", transcript_path=str(tmp_path / "none.pdf"))
    with sync_playwright() as pw:
        b = chrome.attach(pw)
        chrome.open_background_tab(b, app.url)
        b.close()
        b = chrome.attach(pw)
        page = cic_help._find_page(b, "[SA-7]", app.url)
        assert page is not None
        assert page.evaluate("window.__picked()") == ""
        ok, msg = cic_help._upload(app, prof, page, "resume")
        assert ok, msg
        assert page.evaluate("window.__picked()") == "Alex_Resume.pdf"
        page.close()
        b.close()


def test_merge_keeps_a_long_answer_the_page_read_cut_at_400():
    essay = "word " * 170
    lane = {"fields": [["q", "Why Planet?", "textarea", essay.strip()]]}
    own = {"fields": {"q1": {"label": "Why Planet?", "type": "textarea", "value": essay.strip()[:400]}}}
    assert chrome_lane._merge(lane, own)["fields"][0][3] == essay.strip()
    own["fields"]["q1"]["value"] = "something else entirely " * 20
    assert chrome_lane._merge(lane, own)["fields"][0][3].startswith("something else")


def test_workday_capped_in_trial(cfg, conn, tmp_path):
    """Alex, 2026-12-15: at most 5 Workday jobs in the trial (RTX: 151 turns, 0.6% of the week, unfinished)."""
    _cfg(cfg, size=30, ats_caps={"workday": 2})
    for i in range(2):
        chrome_trial.enroll(cfg, conn, _app(conn, tmp_path, 10 + i, "workday").id, "workday")
    assert not chrome_trial.takes(cfg, conn, "workday")
    assert chrome_trial.takes(cfg, conn, "greenhouse") and chrome_trial.active(cfg, conn)


def test_workday_gets_more_turns(cfg, tmp_path, monkeypatch):
    _cfg(cfg)
    seen = {}
    monkeypatch.setattr(chrome_lane, "run_claude", lambda cfg, **k: seen.update(k))
    from types import SimpleNamespace as NS
    chrome_lane._run(cfg, NS(workdir=str(tmp_path), ats="workday"), "p", "fill")
    assert seen["max_turns"] == 300 and seen["timeout_s"] == 75 * 60
    chrome_lane._run(cfg, NS(workdir=str(tmp_path), ats="greenhouse"), "p", "fill")
    assert seen["max_turns"] == 150


def test_release_sends_capped_workday_to_smartapply(cfg, conn, pipeline, tmp_path, monkeypatch):
    _cfg(cfg, size=30, ats_caps={"workday": 0})
    cfg.release = {"enabled": True, "max_queued": 2}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    rows = [{"id": 206, "ats": "workday", "company": "Beta", "priority": 1, "url": "https://y"},
            {"id": 205, "ats": "greenhouse", "company": "Acme", "priority": 1, "url": "https://x"}]
    monkeypatch.setattr("smartapply.batch.pick_candidates", lambda *a, **k: rows)
    made = {}
    monkeypatch.setattr("smartapply.intake.enqueue_job", lambda c_, cf_, r, profile_resume_name=None:
                        made.setdefault(r["id"], _app(conn, tmp_path, r["id"], r["ats"], r["company"])))
    monkeypatch.setattr("smartapply.intake.job_tier", lambda *a, **k: "S")
    fills, chrome = [], []
    out = release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append,
                       enqueue_chrome=chrome.append, chrome_busy=1)
    assert sorted(out) == [205, 206] and fills == [made[206].id] and chrome == [made[205].id]
    assert chrome_trial.count_ats(conn, "workday") == 0 and chrome_trial.count_ats(conn, "greenhouse") == 1


def test_restart_cut_checks_resume_from_the_gate(cfg, conn, tmp_path, monkeypatch):
    """Figure AI 2026-12-15: filled, then a service restart killed the checks; no decision, never a second click."""
    _cfg(cfg)
    a = _app(conn, tmp_path, 301)
    db.add_event(conn, a.id, "release_queued", detail={"lane": "chrome"})
    db.update_application(conn, a.id, state="ready_for_review")
    db.add_event(conn, a.id, "ready_for_review", detail={"lane": "chrome"})
    (tmp_path / "a301" / "chrome_snapshot.json").write_text(json.dumps({"status": "ready_for_review", "fields": []}))
    assert chrome_lane.undecided(conn, a.id)
    got = []
    assert release.requeue_after_restart(conn, lambda i: None, got.append) == [a.id] and got == [a.id]
    seen = []
    monkeypatch.setattr(chrome_lane, "_gate_and_submit", lambda cfg, conn, app, profile, snap: seen.append(app.id) or "dry")
    assert chrome_lane.run_one(cfg, conn, None, a.id) == "dry" and seen == [a.id]
    db.add_event(conn, a.id, "auto_submit_click", detail={})
    assert not chrome_lane.undecided(conn, a.id)
    assert chrome_lane.run_one(cfg, conn, None, a.id) == "skipped" and seen == [a.id]


def test_chrome_lane_runs_jobs_in_parallel_never_one_twice(cfg, conn, tmp_path, monkeypatch):
    """Alex, 2026-12-15: run the Claude in Chrome jobs side by side like Smart Apply's parallel fills."""
    import threading
    import time as _t
    from smartapply import daemon
    cfg.chrome_lane = {**chrome_lane.DEFAULTS, "device_id": "MAIN-DEV", "workers": 3}
    monkeypatch.setattr(daemon, "Chrome", lambda cfg: None)
    r = daemon.Runner(cfg, None)
    assert r.chrome_workers == 3
    running, peak, runs = set(), [0], []
    lock = threading.Lock()

    def fake_run(cfg_, conn_, profile, app_id):
        with lock:
            assert app_id not in running
            running.add(app_id)
            peak[0] = max(peak[0], len(running))
            runs.append(app_id)
        _t.sleep(0.4)
        with lock:
            running.discard(app_id)
    monkeypatch.setattr(chrome_lane, "run_one", fake_run)
    monkeypatch.setattr(r, "stop", threading.Event())
    for t in r._chrome_threads:
        t.start()
    for aid in (1, 2, 3, 1):          # app 1 twice: the second waits for the first
        r.chrome_q.put(aid)
    monkeypatch.setattr(r.stop, "wait", lambda s: _t.sleep(0.05))
    deadline = _t.time() + 5
    while len(runs) < 4 and _t.time() < deadline:
        _t.sleep(0.05)
    r.stop.set()
    assert peak[0] == 3 and sorted(runs) == [1, 1, 2, 3]


def test_duplicate_role_skipped_before_the_fill(cfg, conn, tmp_path, monkeypatch):
    _cfg(cfg)
    a = _app(conn, tmp_path, 401, "workday", "Salesforce")
    b = _app(conn, tmp_path, 402, "workday", "Salesforce")
    db.update_application(conn, a.id, state="needs_human")
    monkeypatch.setattr(chrome_lane, "prepare", lambda *a, **k: (_ for _ in ()).throw(AssertionError("filled")))
    assert chrome_lane.run_one(cfg, conn, None, b.id) == "duplicate"
    assert db.application_by_id(conn, b.id)["state"] == "skipped"


def test_confirm_text_knows_thank_you_for_submitting():
    """Skydio (Ashby) 2026-12-15: "Thank you for submitting your application" counted as unconfirmed."""
    from smartapply.submit import CONFIRM_TEXT
    assert CONFIRM_TEXT.search("Success: Thank you for submitting your application. We are thrilled")
    # Intel (Workday) 2026-12-15: the modal has no "!", and a Candidate Home status line is not a confirmation
    assert CONFIRM_TEXT.search("modal reading 'Application Submitted', 'Search for More Jobs', 'You have no more tasks.'")
    assert CONFIRM_TEXT.search("URL changed to https://intel.wd1.myworkdayjobs.com/en-US/External/jobTasks/completed/application")
    assert not CONFIRM_TEXT.search("Application Submitted 12/01/2025 Status: In review")
    assert CONFIRM_TEXT.search("Success\n\nThank you! Your submission has been received!")       # Ashby
    assert not CONFIRM_TEXT.search("Your submission has been received")                            # no Success banner
    # Genentech (Workday) 2026-12-15: "Thank you so much for applying!" in the Application Submitted dialog
    assert CONFIRM_TEXT.search("Application Submitted dialog: 'Thank you so much for applying! Your application will be")



def test_interest_line_is_not_a_thank_you_page(cfg, conn, tmp_path):
    """AMETEK 2026-12-15: 'Thank you for your interest in a career at AMETEK' on the form read as submitted."""
    _cfg(cfg)
    a = _app(conn, tmp_path, 501)
    (tmp_path / "a501" / "chrome_snapshot.json").write_text(json.dumps(
        {"status": "ready_for_review", "fields": [["f", "Name", "text", "x"]],
         "lines": ["AI Automation Intern", "Thank you for your interest in a career at AMETEK. Please complete"]}))
    res = SimpleNamespace(ok=True, subtype="success", num_turns=3, cost_usd=0.1, result_text="", permission_denials=[],
                          session_id="s")
    snap = chrome_lane._snapshot_after(cfg, conn, a, res, "fill")
    assert snap["status"] == "ready_for_review"


def test_two_jobs_on_one_site_never_run_at_once(cfg, conn, tmp_path, monkeypatch):
    import threading
    import time as _t
    from smartapply import daemon
    cfg.chrome_lane = {**chrome_lane.DEFAULTS, "device_id": "MAIN-DEV", "workers": 3}
    monkeypatch.setattr(daemon, "Chrome", lambda cfg: None)
    ids = []
    for i, url in enumerate(["https://career4.successfactors.com/a", "https://career4.successfactors.com/b",
                             "https://boards.greenhouse.io/x"]):
        ids.append(db.insert_application(conn, job_id=600 + i, company=f"C{i}", title="Intern", url=url, ats="x",
                                         ats_id="1", role_folder="r", slug=f"s{i}", workdir=str(tmp_path / f"w{i}")))
    r = daemon.Runner(cfg, None)
    monkeypatch.setattr(r, "conn", lambda: conn)
    # the daemon gives each thread its own connection; this test's single one, shared by three threads, could fail a
    # lookup now and then (blank host = no site guard), so the sites are looked up up front
    import urllib.parse
    hosts = {aid: urllib.parse.urlsplit(conn.execute("SELECT url FROM applications WHERE id=?", (aid,)).fetchone()[0]).netloc
             for aid in ids}
    monkeypatch.setattr(r, "_host_of", lambda aid: hosts[aid])
    from smartapply import release as _release
    monkeypatch.setattr(_release, "caps_exempt_for", lambda conn_, aid: False)   # same shared-connection reason
    running, overlap, done = set(), [], []
    lock = threading.Lock()

    def fake_run(cfg_, conn_, profile, app_id):
        with lock:
            if {app_id, *running} >= {ids[0], ids[1]}:
                overlap.append(app_id)
            running.add(app_id)
        _t.sleep(0.3)
        with lock:
            running.discard(app_id)
            done.append(app_id)
    monkeypatch.setattr(chrome_lane, "run_one", fake_run)
    monkeypatch.setattr(r, "stop", threading.Event())
    monkeypatch.setattr(r.stop, "wait", lambda s: _t.sleep(0.05))
    for t in r._chrome_threads:
        t.start()
    for aid in ids:
        r.chrome_q.put(aid)
    deadline = _t.time() + 5
    while len(done) < 3 and _t.time() < deadline:
        _t.sleep(0.05)
    r.stop.set()
    assert sorted(done) == sorted(ids) and not overlap
