""""N Locations" resolved from the posting's detail, still-open checks, and the low-priority release order
(Alex 2026-12-14/15: S > A > B > C > older still-open > D; D and older postings only when nothing better waits)."""

from __future__ import annotations

import itertools
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from pipeline import collector, fresh, locations, postings, usage
from pipeline import db as dbmod
from pipeline.collector import CollectReport, screen_and_ping
from pipeline.models import JobState, Listing
from pipeline.util import HttpError, now_iso

WD_URL = "https://intel.wd1.myworkdayjobs.com/external/job/US-California-Santa-Clara/GPU-Compiler-Intern_JR0001"


def _detail(location, additional=(), country="United States of America", can_apply=True):
    return {"jobPostingInfo": {"location": location, "additionalLocations": list(additional),
                               "country": {"descriptor": country}, "canApply": can_apply,
                               "jobDescription": "<p>Build compilers.</p>"}}


def _fake_get(payload=None, status=None, calls=None):
    def get(url, timeout=0, headers=None):
        if calls is not None:
            calls.append(url)
        if status is not None:
            raise HttpError(url, status, f"HTTP {status}")
        return json.dumps(payload).encode()
    return get


@pytest.fixture(autouse=True)
def _no_pacing(monkeypatch):
    monkeypatch.setattr(locations, "MIN_GAP_S", 0.0)
    monkeypatch.setattr(locations, "RETRY_429_S", ())


# ----------------------------------------------------------------------------- N Locations

def test_workday_detail_resolves_n_locations():
    calls: list[str] = []
    job = SimpleNamespace(id=1, url=WD_URL, locations=["2 Locations"], jd_text=None)
    got = locations.resolve(job, get=_fake_get(_detail("US, California, Santa Clara", ["Toronto, Canada"]), calls=calls))
    assert calls == ["https://intel.wd1.myworkdayjobs.com/wday/cxs/intel/external/job/US-California-Santa-Clara/"
                     "GPU-Compiler-Intern_JR0001"]
    assert got == ["US, California, Santa Clara", "Toronto, Canada"]
    assert locations.location_flags(got) == []                       # any U.S. location: U.S.
    assert locations.location_flags(["Toronto, Canada", "Mexico City"]) == ["non_us_location"]
    assert locations.location_flags(["Terneuzen-NLD"]) == ["location_unknown"]
    # a terse primary site gets its country from the API
    got = locations.resolve(job, get=_fake_get(_detail("Terneuzen-NLD", country="Netherlands")))
    assert got == ["Terneuzen-NLD, Netherlands"] and locations.location_flags(got) == ["non_us_location"]


def test_plain_locations_are_left_alone_and_jd_is_the_fallback(monkeypatch):
    assert locations.resolve(SimpleNamespace(id=1, url=WD_URL, locations=["Austin, TX"], jd_text=None)) is None
    jd = "About the role\n\nLocations:\n- Austin, TX\n- Toronto, ON\n\nWhat you will do\nThings."
    job = SimpleNamespace(id=2, url="https://careers.example.com/job/1", locations=["3 Locations"], jd_text=jd)
    assert locations.resolve(job, fetch=False) == ["Austin, TX", "Toronto, ON"]
    assert locations.jd_locations("Location: Remote (US) | New York, NY") == ["Remote (US)", "New York, NY"]
    # the Workday call failing falls back to the JD
    job.url = WD_URL
    assert locations.resolve(job, get=_fake_get(status=500)) == ["Austin, TX", "Toronto, ON"]
    # a 429 is tried once more
    seq = iter([HttpError("u", 429, "HTTP 429"), _detail("Austin, TX")])

    def flaky(url, timeout=0, headers=None):
        x = next(seq)
        if isinstance(x, Exception):
            raise x
        return json.dumps(x).encode()
    monkeypatch.setattr(locations, "RETRY_429_S", (0.0,))
    assert locations.resolve(SimpleNamespace(id=3, url=WD_URL, locations=["2 Locations"], jd_text=None), get=flaky) == \
        ["Austin, TX"]
    # Smart Apply busy on Workday: no call at all
    calls: list[str] = []
    assert locations.resolve(job, get=_fake_get(_detail("X"), calls=calls), workday_busy=lambda: True) == \
        ["Austin, TX", "Toronto, ON"] and calls == []


def test_collector_screens_n_locations_with_the_real_list(cfg, conn, monkeypatch):
    monkeypatch.setattr(locations, "workday_detail",
                        lambda url, timeout=20, get=None: _detail("US, Oregon, Hillsboro", ["Toronto, Canada"])["jobPostingInfo"])
    monkeypatch.setattr(locations, "_workday_busy", lambda: False)
    monkeypatch.setattr(collector, "fetch_jd", lambda job, cfg, allow_browser: SimpleNamespace(ok=False))
    jid = dbmod.insert_job(conn, Listing(source="watch:workday:intel", company="Intel", title="GPU Compiler Engineering Intern",
                                         url=WD_URL, locations=["2 Locations"], category="Software",
                                         terms=["Summer 2027"]), "wd:intel:JR0001", "fz1")
    rep = CollectReport(started_at=now_iso())
    screen_and_ping(conn, cfg, [jid], notify=False, seed=False, report=rep)
    job = dbmod.job_by_id(conn, jid)
    assert job.locations == ["US, Oregon, Hillsboro", "Toronto, Canada"]
    assert "location_unknown" not in job.flags and job.state != JobState.SCREENED_OUT
    assert "locations_resolved" in [e["event"] for e in dbmod.events_for_job(conn, jid)]


# ----------------------------------------------------------------------------- still open

def test_still_open_per_ats():
    gh = SimpleNamespace(url="https://job-boards.greenhouse.io/acme/jobs/123")
    assert postings.still_open(gh, get=_fake_get({"id": 123})) is True
    assert postings.still_open(gh, get=_fake_get(status=404)) is False
    assert postings.still_open(gh, get=_fake_get(status=429)) is None
    lever = SimpleNamespace(url="https://jobs.lever.co/acme/fee9965c-8040-4614-8fd1-10bddfe3b911")
    assert postings.still_open(lever, get=_fake_get(status=404)) is False
    ashby = SimpleNamespace(url="https://jobs.ashbyhq.com/acme/ce3d4b73-461e-4128-a6f1-f933897e8119")
    assert postings.still_open(ashby, get=_fake_get({"jobs": [{"id": "CE3D4B73-461e-4128-a6f1-f933897e8119"}]})) is True
    assert postings.still_open(ashby, get=_fake_get({"jobs": [{"id": "other"}]})) is False
    wd = SimpleNamespace(url=WD_URL)
    assert postings.still_open(wd, get=_fake_get(_detail("Austin, TX"))) is True
    assert postings.still_open(wd, get=_fake_get(_detail("Austin, TX", can_apply=False))) is False
    assert postings.still_open(wd, get=_fake_get(status=403)) is False            # Workday S22: closed
    assert postings.still_open(SimpleNamespace(url="https://careers.example.com/1")) is None


def test_confirm_open_falls_back_to_recent_listing():
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    job = SimpleNamespace(id=1, url="https://careers.example.com/1", active=True,
                          last_seen=(now - timedelta(days=1)).isoformat())
    assert postings.confirm_open(job, now=now, check=lambda j: None) == (True, "listed")
    job.last_seen = (now - timedelta(days=9)).isoformat()
    assert postings.confirm_open(job, now=now, check=lambda j: None) == (False, "not listed recently")
    assert postings.confirm_open(job, now=now, check=lambda j: True) == (True, "api")
    assert postings.confirm_open(job, now=now, check=lambda j: False) == (False, "api")


# ----------------------------------------------------------------------------- low priority release order

_SEQ = itertools.count(1)


def _score(conn, company, tier):
    score = {"S": 95, "A": 80, "B": 60, "C": 40, "D": 10}[tier]
    conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, scored_at) VALUES (?,?,?,?)",
                 (company, score, tier, now_iso()))


def _job(conn, tier, age_days, state=JobState.PINGED, flags=None, ignore_event=None):
    n = next(_SEQ)
    company = f"{tier} Low {n}"
    _score(conn, company, tier)
    url = f"https://careers.example.com/{n}"
    jid = dbmod.insert_job(conn, Listing(source="s", company=company, title="SWE Intern", url=url, locations=["NYC"],
                                         category="Software", terms=["Summer 2027"]), url, f"low{n}")
    seen = (datetime.now(timezone.utc) - timedelta(days=age_days)).isoformat()
    dbmod.update_job(conn, jid, state=state, first_seen=seen, last_seen=now_iso(), flags=flags or [])
    if ignore_event:
        dbmod.add_event(conn, jid, ignore_event, "pinged", "ignored")
    return jid


@pytest.fixture
def low_cfg(cfg, monkeypatch):
    cfg.fresh = {"enabled": True, "auto_tiers": ["S", "A", "B", "C", "D"], "capped_tiers": [], "older_enabled": True}
    monkeypatch.setattr(postings, "still_open", lambda job, **k: True)
    monkeypatch.setattr(usage, "check", lambda cfg_, conn_, kind="full": (True, None))
    return cfg


def _state(conn, jid):
    return dbmod.job_by_id(conn, jid).state


def _finish(conn, *jids):
    for j in jids:
        dbmod.update_job(conn, j, state=JobState.DONE, flags=dbmod.job_by_id(conn, j).flags + ["applied"])


def test_order_fresh_then_older_then_d(low_cfg, conn):
    cfg = low_cfg
    s_fresh = _job(conn, "S", 1)
    c_fresh = _job(conn, "C", 2)
    older_a = _job(conn, "A", 40, state=JobState.NEW, flags=["seed"])
    older_b = _job(conn, "B", 20)
    stale_b = _job(conn, "B", 25, state=JobState.IGNORED, ignore_event="ignored_stale")
    his_no = _job(conn, "A", 30, state=JobState.IGNORED, ignore_event="ignored_dashboard")
    d_fresh = _job(conn, "D", 1, state=JobState.IGNORED, ignore_event="ignored_tier")
    d_old = _job(conn, "D", 30, state=JobState.IGNORED, ignore_event="ignored_tier")
    c_old = _job(conn, "C", 10)                       # C is not an older tier unless it is a seed
    queued: list[int] = []

    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append)
    assert rep["approved"] == [s_fresh, c_fresh] and rep["older"] == [] and rep["d"] == []   # fresh first, alone
    assert "waiting" in (rep["low_reason"] or "")

    _finish(conn, s_fresh, c_fresh)
    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append)
    assert rep["older"] == [older_a, older_b] and rep["d"] == []        # older still-open, best tier first, 2 a cycle
    assert "older_release" in dbmod.job_by_id(conn, older_a).flags
    assert "approved_older" in [e["event"] for e in dbmod.events_for_job(conn, older_a)]

    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append)
    assert rep["older"] == [] and rep["d"] == []                        # those two are waiting now
    _finish(conn, older_a, older_b)
    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append)
    assert rep["older"] == [stale_b] and rep["d"] == []
    _finish(conn, stale_b)
    rep = fresh.run_cycle(conn, cfg, enqueue=queued.append)
    assert rep["older"] == [] and rep["d"] == [d_fresh]                 # D last, fresh only
    assert queued == [s_fresh, c_fresh, older_a, older_b, stale_b, d_fresh]
    assert _state(conn, his_no) == _state(conn, d_old) == JobState.IGNORED and _state(conn, c_old) == JobState.PINGED
    assert "d_release" in dbmod.job_by_id(conn, d_fresh).flags
    # low-priority releases never skip the caps, whatever the tier
    assert not fresh.cap_exempt(conn, cfg, dbmod.job_by_id(conn, older_a).company, dbmod.job_by_id(conn, older_a).flags)
    assert fresh.cap_exempt(conn, cfg, dbmod.job_by_id(conn, older_a).company)


def test_closed_older_posting_is_not_released(low_cfg, conn, monkeypatch):
    gone = _job(conn, "A", 40)
    unlisted = _job(conn, "S", 40)
    dbmod.update_job(conn, unlisted, last_seen=(datetime.now(timezone.utc) - timedelta(days=10)).isoformat())
    monkeypatch.setattr(postings, "still_open", lambda job, **k: False if job.id == gone else None)
    rep = fresh.release_low_priority(conn, low_cfg)
    assert rep["older"] == []
    g = dbmod.job_by_id(conn, gone)
    assert not g.active and "posting_gone" in g.flags and g.state == JobState.PINGED
    assert "not_open" in dbmod.job_by_id(conn, unlisted).flags
    assert fresh.older_candidates(conn, low_cfg) == []


def test_low_priority_needs_leftover_capacity_and_switches(cfg, conn, monkeypatch):
    d = _job(conn, "D", 1, state=JobState.IGNORED, ignore_event="ignored_tier")
    old = _job(conn, "A", 30)
    monkeypatch.setattr(postings, "still_open", lambda job, **k: True)
    # defaults: neither older postings nor D
    assert fresh.release_low_priority(conn, cfg) == {"older": [], "d": [], "reason": None}
    cfg.fresh = {"enabled": True, "auto_tiers": ["S", "A", "B", "C", "D"], "older_enabled": True}
    monkeypatch.setattr(usage, "check", lambda cfg_, conn_, kind="full": (False, "daily cap"))
    rep = fresh.release_low_priority(conn, cfg)
    assert rep["older"] == rep["d"] == [] and rep["reason"] == "daily cap"
    monkeypatch.setattr(usage, "check", lambda cfg_, conn_, kind="full": (True, None))
    monkeypatch.setattr(fresh, "paused", lambda: True)
    assert fresh.low_priority_open(conn, cfg) == (False, "paused")
    monkeypatch.setattr(fresh, "paused", lambda: False)
    assert fresh.release_low_priority(conn, cfg)["older"] == [old]
    assert _state(conn, d) == JobState.IGNORED


def test_release_pick_holds_d_while_better_jobs_wait(low_cfg, conn):
    cfg = low_cfg
    d = _job(conn, "D", 1, state=JobState.NEW)
    job = dbmod.job_by_id(conn, d)
    better = _job(conn, "B", 1, state=JobState.APPROVED)
    assert fresh.release_pick(conn, cfg, job, "D") is None
    _finish(conn, better)
    assert fresh.release_pick(conn, cfg, job, "D")["tier"] == "D"
    cfg.fresh = {"enabled": True, "auto_tiers": ["S", "A", "B", "C"], "capped_tiers": []}
    assert fresh.release_pick(conn, cfg, job, "D") is None             # D off: never


def test_waiting_reads_smart_apply_queue(low_cfg, conn, tmp_project):
    cfg = low_cfg
    done = _job(conn, "B", 1, state=JobState.DONE)
    assert fresh.waiting(conn, cfg) == [done]                          # no Smart Apply DB: finished counts as waiting
    sa = tmp_project.parent / "Smart Apply" / "data"
    sa.mkdir(parents=True)
    c = sqlite3.connect(sa / "smartapply.sqlite3")
    c.execute("CREATE TABLE applications (id INTEGER PRIMARY KEY, job_id INTEGER, state TEXT)")
    c.execute("INSERT INTO applications(job_id, state) VALUES (?, 'queued')", (done,))
    c.commit()
    assert fresh.waiting(conn, cfg) == [done]                          # queued there: still waiting
    c.execute("UPDATE applications SET state='filling'")
    c.commit()
    c.close()
    assert fresh.waiting(conn, cfg) == []                              # Smart Apply has it
    stuck = _job(conn, "A", 1, state=JobState.APPROVED)
    conn.execute("UPDATE jobs SET state_updated_at=? WHERE id=?",
                 ((datetime.now(timezone.utc) - timedelta(days=3)).isoformat(), stuck))
    assert fresh.waiting(conn, cfg) == []                              # stuck for days: does not block
