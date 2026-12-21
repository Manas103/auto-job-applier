"""Fresh-first (pipeline/fresh.py, Alex 2026-11-15): auto-approve fresh S/A always and B under the cap, archive stale
B/C pings, S/A skip the project/daily caps, fresh jobs jump the worker queue."""

from __future__ import annotations

import itertools
import json
import time
from datetime import datetime, timedelta, timezone

from pipeline import db as dbmod
from pipeline import fresh, usage
from pipeline.models import JobState, Listing, Stage
from pipeline.util import now_iso

NOW = datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc)
_SEQ = itertools.count(1)


def _score(conn, company, tier):
    score = {"S": 95, "A": 80, "B": 60, "C": 40, "D": 10}[tier]
    conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, scored_at) VALUES (?,?,?,?)",
                 (company, score, tier, now_iso()))


def _job(conn, tier, age_days, *, state=JobState.PINGED, posted_age=None, flags=None):
    n = next(_SEQ)
    company = f"{tier} Co {n}"
    _score(conn, company, tier)
    url = f"https://example.com/{n}"
    jid = dbmod.insert_job(conn, Listing(source="s", company=company, title="SWE Intern", url=url, locations=["NYC"],
                                         category="Software", terms=["Summer 2027"]), url, f"f{n}")
    seen = (NOW - timedelta(days=age_days)).isoformat()
    posted = (NOW - timedelta(days=posted_age)).date().isoformat() if posted_age is not None else ""
    dbmod.update_job(conn, jid, state=state, first_seen=seen, date_posted=posted, flags=flags or [])
    return jid


def _event(week: float) -> str:
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.1, "resetsAt": int(time.time())},
        "seven_day": {"utilization": week, "resetsAt": int(time.time()) + 86400}}}})


def _hit_project_cap(cfg, conn):
    usage.note_line(cfg, _event(0.30))
    jid = dbmod.insert_job(conn, Listing(source="s", company="Spend", title="x", url="https://x/spend"), "spend", "fs")
    rid = dbmod.start_stage_run(conn, jid, "builder", 1, "x.log")
    dbmod.finish_stage_run(conn, rid, "succeeded", cost_usd=11.0 * 45)   # 45% of the week, over the 40% default


def test_age_uses_the_earlier_of_posted_and_first_seen():
    seen = (NOW - timedelta(days=1)).isoformat()
    assert round(fresh.age_days("", seen, NOW), 1) == 1.0
    assert 5 < fresh.age_days((NOW - timedelta(days=6)).date().isoformat(), seen, NOW) < 6   # date only: end of day
    assert fresh.age_days("", "", NOW) is None
    assert fresh.age_days("garbage", seen, NOW) is not None


def test_cycle_approves_fresh_s_a_b_and_archives_stale_b_c(cfg, conn):
    s, a, b = _job(conn, "S", 1), _job(conn, "A", 3.5), _job(conn, "B", 2)
    c_fresh = _job(conn, "C", 1)
    a_old, b_mid = _job(conn, "A", 30), _job(conn, "B", 8)
    b_old, c_old = _job(conn, "B", 20), _job(conn, "C", 15)
    a_posted_old = _job(conn, "A", 1, posted_age=9)      # seen yesterday, but posted 9 days ago: not fresh
    skip = _job(conn, "S", 1, flags=["do_not_apply"])
    queued: list[int] = []
    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append, now=NOW)
    assert rep["approved"] == [s, a, b] == queued                      # best tier first
    st = lambda j: dbmod.job_by_id(conn, j).state
    assert st(s) == st(a) == st(b) == JobState.APPROVED
    assert st(c_fresh) == st(a_old) == st(b_mid) == st(a_posted_old) == st(skip) == JobState.PINGED
    assert sorted(rep["archived"]) == sorted([b_old, c_old])
    assert st(b_old) == st(c_old) == JobState.IGNORED
    events = [e["event"] for e in dbmod.events_for_job(conn, s)]
    assert "approved_fresh_auto" in events


def test_dry_run_changes_nothing(cfg, conn):
    s, old = _job(conn, "S", 1), _job(conn, "C", 30)
    rep = fresh.run_cycle(conn, cfg, dry_run=True, now=NOW)
    assert rep["approved"] == [s] and rep["archived"] == [old]
    assert dbmod.job_by_id(conn, s).state == dbmod.job_by_id(conn, old).state == JobState.PINGED


def test_b_waits_for_the_cap_but_s_a_do_not(cfg, conn):
    _hit_project_cap(cfg, conn)
    s, a, b = _job(conn, "S", 1), _job(conn, "A", 1), _job(conn, "B", 1)
    rep = fresh.run_cycle(conn, cfg, now=NOW)
    assert rep["approved"] == [s, a]
    assert rep["held_by_cap"] == [b] and "cap" in rep["cap_reason"]
    assert dbmod.job_by_id(conn, b).state == JobState.PINGED


def test_disabled_does_nothing(cfg, conn):
    cfg.fresh = {"enabled": False}
    s = _job(conn, "S", 1)
    assert fresh.run_cycle(conn, cfg, now=NOW)["approved"] == []
    assert dbmod.job_by_id(conn, s).state == JobState.PINGED
    assert fresh.cap_exempt(conn, cfg, dbmod.job_by_id(conn, s).company) is False


def test_s_a_full_stages_skip_project_cap_b_does_not(cfg, conn, monkeypatch):
    from pipeline.worker import JobRunner
    import threading
    kinds: list[str] = []
    monkeypatch.setattr(usage, "wait_until_ok", lambda cfg_, conn_, kind, *a, **k: (kinds.append(kind), False)[1])
    pool = type("P", (), {"stop_event": threading.Event(), "governor": None, "builder_lock": threading.Lock(),
                          "job_object": None})()
    for tier in ("S", "B"):
        jid = _job(conn, tier, 1, state=JobState.JD_READY)
        assert JobRunner(cfg, conn, pool, jid).run_stage(Stage.IDEAMAKER) is False
    assert kinds == ["light", "full"]      # "light" = hard cap only


def test_fresh_jobs_jump_the_worker_queue(cfg, conn):
    from pipeline.worker import WorkerPool
    real_now = datetime.now(timezone.utc)
    old = _job(conn, "A", 0, state=JobState.APPROVED)
    new = _job(conn, "A", 0, state=JobState.APPROVED)
    dbmod.update_job(conn, old, first_seen=(real_now - timedelta(days=20)).isoformat(), priority=99)
    dbmod.update_job(conn, new, first_seen=(real_now - timedelta(hours=5)).isoformat(), priority=50)
    pool = WorkerPool(cfg, cfg.db_path)
    assert pool.enqueue(old, priority=99) and pool.enqueue(new, priority=50)
    assert pool.q.get_nowait()[2] == new


def test_uncertain_or_foreign_locations_are_never_auto_approved(cfg, conn):
    """Alex 2026-12-01: never apply outside the U.S. (HPE Heredia, Costa Rica was auto-approved as 'unknown')."""
    ok = _job(conn, "S", 1)
    unknown = _job(conn, "S", 1, flags=["location_unknown"])
    foreign = _job(conn, "A", 1, flags=["non_us_location"])
    rep = fresh.run_cycle(conn, cfg, enqueue=lambda j: None, now=NOW)
    assert rep["approved"] == [ok]
    assert dbmod.job_by_id(conn, unknown).state == dbmod.job_by_id(conn, foreign).state == JobState.PINGED


def test_release_pick_and_approve_on_discovery(cfg, conn, monkeypatch, tmp_path):
    cfg._data.setdefault("fresh", {}).update({"enabled": True, "auto_tiers": ["S", "A", "B", "C"], "capped_tiers": []})
    monkeypatch.setattr(fresh, "PAUSE_FILE", tmp_path / "PAUSE")
    queued = []
    c = _job(conn, "C", 0.1, state=JobState.NEW)
    job = dbmod.job_by_id(conn, c)
    detail = fresh.release_pick(conn, cfg, job, "C", now=NOW)
    assert detail and detail["tier"] == "C"
    assert fresh.approve_on_release(conn, cfg, c, detail, queued.append)
    assert dbmod.job_by_id(conn, c).state == JobState.APPROVED and queued == [c]
    old = _job(conn, "S", 9, state=JobState.NEW)
    assert fresh.release_pick(conn, cfg, dbmod.job_by_id(conn, old), "S", now=NOW) is None   # stale
    d = _job(conn, "D", 0.1, state=JobState.NEW)
    assert fresh.release_pick(conn, cfg, dbmod.job_by_id(conn, d), "D", now=NOW) is None     # D never
    abroad = _job(conn, "A", 0.1, state=JobState.NEW, flags=["non_us_location"])
    assert fresh.release_pick(conn, cfg, dbmod.job_by_id(conn, abroad), "A", now=NOW) is None
    (tmp_path / "PAUSE").write_text("")
    a = _job(conn, "A", 0.1, state=JobState.NEW)
    assert fresh.release_pick(conn, cfg, dbmod.job_by_id(conn, a), "A", now=NOW) is None      # kill switch
    assert fresh.run_cycle(conn, cfg, enqueue=queued.append, now=NOW)["cap_reason"] == "paused"


def test_sweeper_approves_deferred_new_jobs(cfg, conn, monkeypatch, tmp_path):
    cfg._data.setdefault("fresh", {}).update({"enabled": True, "auto_tiers": ["S", "A", "B", "C"], "capped_tiers": []})
    monkeypatch.setattr(fresh, "PAUSE_FILE", tmp_path / "PAUSE")
    jid = _job(conn, "B", 0.5, state=JobState.NEW, flags=["ping_deferred"])
    queued = []
    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append, now=NOW)
    assert jid in rep["approved"] and queued == [jid]
    job = dbmod.job_by_id(conn, jid)
    assert job.state == JobState.APPROVED and "ping_deferred" not in job.flags
