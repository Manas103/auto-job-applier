"""Smart Apply first, Claude in Chrome from the start when it stops (Alex 2026-12-15, the next 8 stops)."""
from __future__ import annotations

from smartapply import chrome_lane, db, health, sa_fallback, tracker
from smartapply.models import AppState


def _app(conn, tmp_path, job_id, ats="workday", company="Acme"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(parents=True, exist_ok=True)
    app_id = db.insert_application(conn, job_id=job_id, company=company, title="SWE Intern", url="https://x", ats=ats,
                                   ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    return tracker.load(conn, app_id)


def _cfg(cfg, n=2):
    cfg.sa_fallback = {"enabled": True, "max_jobs": n}
    cfg.chrome_trial = {"enabled": False, "device_id": "SA-DEV"}
    cfg.chrome_lane = {**chrome_lane.DEFAULTS, "device_id": "MAIN-DEV"}
    return cfg


def test_stopped_fill_goes_to_claude_in_chrome_in_the_smartapply_chrome(cfg, conn, tmp_path):
    _cfg(cfg)
    a = _app(conn, tmp_path, 1)
    tracker.needs_human(conn, a.id, "unanswered_required")
    sent = []
    assert sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append) and sent == [a.id]
    assert health.lane_of(conn, a.id) == "chrome"                       # refills stay on the Chrome lane
    assert chrome_lane.device(cfg, conn, tracker.load(conn, a.id)) == ("SA-DEV", "sa")
    assert not sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append)   # once per application


def test_only_real_smart_apply_stops_and_only_up_to_the_limit(cfg, conn, tmp_path):
    _cfg(cfg, n=2)
    held = _app(conn, tmp_path, 2)
    tracker.needs_human(conn, held.id, "precheck")                      # a check's hold: not a stop
    cap = _app(conn, tmp_path, 3)
    tracker.needs_human(conn, cap.id, "captcha")
    lever = _app(conn, tmp_path, 4, ats="lever")
    tracker.needs_human(conn, lever.id, "adapter_error")
    review = _app(conn, tmp_path, 5)
    for st in (AppState.PREFETCHED, AppState.DRAFTED, AppState.FILLING, AppState.READY_FOR_REVIEW):
        tracker.transition(conn, review.id, st, "x")
    gone = _app(conn, tmp_path, 6)
    tracker.fail(conn, gone.id, "crash: PostingGone: not found")
    sent = []
    for a in (held, cap, lever, review, gone):
        assert not sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append)
    api = _app(conn, tmp_path, 7)
    tracker.fail(conn, api.id, "crash: HttpError: HTTP 429 (https://x)")
    test_job = _app(conn, tmp_path, 8)
    db.add_event(conn, test_job.id, "cic_test", detail={"group": "workday", "setup": "C"})
    tracker.needs_human(conn, test_job.id, "unanswered_required")
    assert sa_fallback.why_not(cfg, conn, test_job.id) == "speed-test job"
    a, b, c = (_app(conn, tmp_path, 10 + i) for i in range(3))
    for x in (a, b, c):
        tracker.needs_human(conn, x.id, "unknown_site")
    assert sa_fallback.maybe_hand_over(cfg, conn, api.id, sent.append)
    assert sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append)
    assert sa_fallback.why_not(cfg, conn, b.id) == "test full"
    assert sent == [api.id, a.id]
    assert [r["app"] for r in sa_fallback.rows(conn)] == [api.id, a.id]


def test_at_most_three_per_site(cfg, conn, tmp_path):
    _cfg(cfg, n=8)
    sent = []
    apps = []
    for i in range(4):
        a = _app(conn, tmp_path, 40 + i, ats=None)
        db.update_application(conn, a.id, url=f"https://recruiting{i}.ultipro.com/x/OpportunityDetail")
        tracker.needs_human(conn, a.id, "unknown_site")
        apps.append(a)
    for a in apps[:3]:
        assert sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append)
    assert sa_fallback.why_not(cfg, conn, apps[3].id) == "ultipro.com already has 3 today"


def test_other_sites_go_straight_to_claude_in_chrome(cfg, conn, pipeline, tmp_path, monkeypatch):
    # Alex 2026-12-15, all tiers: Workday/Greenhouse/Ashby on Smart Apply first, every other site straight to
    # Claude in Chrome in the SmartApply Chrome, within the Chrome lane's room
    from types import SimpleNamespace
    from smartapply import release
    _cfg(cfg, n=0)
    cfg.sa_fallback = {"enabled": True, "max_jobs": 0, "direct": True}
    cfg.cic_test = {"enabled": False}
    cfg.release = {"enabled": True, "max_queued": 2}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    rows = [{"id": 11, "ats": "workday", "company": "W", "priority": 1, "url": "https://w"},
            {"id": 12, "ats": "oracle_hcm", "company": "O", "priority": 1, "url": "https://o"},
            {"id": 13, "ats": "unknown", "company": "U", "priority": 1, "url": "https://recruiting.ultipro.com/x"},
            {"id": 14, "ats": "eightfold", "company": "E", "priority": 1, "url": "https://e"}]
    monkeypatch.setattr("smartapply.batch.pick_candidates", lambda *a, **k: rows)
    monkeypatch.setattr("smartapply.intake.enqueue_job",
                        lambda conn_, cfg_, r, profile_resume_name=None: _app(conn, tmp_path, r["id"], r["ats"], r["company"]))
    monkeypatch.setattr("smartapply.intake.job_tier", lambda *a, **k: "C")
    monkeypatch.setattr("smartapply.usage.brake_reason", lambda cfg_: None)
    fills, chrome = [], []
    out = release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append,
                       enqueue_chrome=chrome.append, chrome_busy=1, chrome_slots=3)
    assert out == [11, 12, 13]                       # Eightfold waits: the Chrome lane had room for two
    by_job = {tracker.load(conn, i).job_id: i for i in fills + chrome}
    assert [by_job[11]] == fills and chrome == [by_job[12], by_job[13]]
    assert health.lane_of(conn, by_job[12]) == "chrome"
    assert chrome_lane.device(cfg, conn, tracker.load(conn, by_job[13])) == ("SA-DEV", "sa")
    rows_ = sa_fallback.direct_rows(conn)
    assert {r["company"] for r in rows_} == {"O", "U"} and not any(r["sent"] for r in rows_)
    assert sa_fallback.goes_direct("icims") and not sa_fallback.goes_direct("greenhouse")
    assert not sa_fallback.goes_direct("lever")


def test_no_job_limit_but_three_a_day_per_site(cfg, conn, tmp_path):
    _cfg(cfg, n=0)
    sent = []
    apps = [_app(conn, tmp_path, 30 + i) for i in range(5)]
    for a in apps:
        conn.execute("UPDATE applications SET url='https://acme.wd1.myworkdayjobs.com/x' WHERE id=?", (a.id,))
        tracker.needs_human(conn, a.id, "unanswered_required")
    assert [sa_fallback.maybe_hand_over(cfg, conn, a.id, sent.append) for a in apps] == [True, True, True, False, False]
    assert "today" in sa_fallback.why_not(cfg, conn, apps[3].id)
    conn.execute("UPDATE app_events SET ts='2026-01-01T00:00:00+00:00' WHERE event='sa_fallback'")
    assert sa_fallback.maybe_hand_over(cfg, conn, apps[3].id, sent.append)        # a new day
