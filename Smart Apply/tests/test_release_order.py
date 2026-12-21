"""Release order (Alex, 2026-12-14/15): fresh S > A > B > C, then older postings the pipeline confirmed still open
(flag `older_release`), then D, and D only when no better job is left waiting. Company tiers are read under any
spelling of the name (company_names, shared with the pipeline)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from smartapply import db, intake, release, tracker, usage
from smartapply.company_names import company_key
from tests.conftest import make_pipeline

ROOT = Path(__file__).resolve().parents[1]


def test_same_name_rules_as_the_pipeline():
    pf = ROOT.parent / "Total Job Application process flow" / "pipeline" / "company_names.py"
    if not pf.exists():
        pytest.skip("the pipeline is not next to Smart Apply")
    mine = (ROOT / "smartapply" / "company_names.py").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert pf.read_text(encoding="utf-8").replace("\r\n", "\n") == mine
    assert company_key("KLA Corporation") == company_key("KLA") and company_key("HP Inc.") == company_key("Hewlett-Packard")
    assert company_key("HP") != company_key("Hewlett Packard Enterprise")


def _scores(dbp, rows):
    c = sqlite3.connect(dbp)
    c.execute("CREATE TABLE IF NOT EXISTS company_scores (company TEXT PRIMARY KEY, score INTEGER, tier TEXT, reason TEXT, "
              "scored_at TEXT, model TEXT)")
    for company, score, tier in rows:
        c.execute("INSERT OR REPLACE INTO company_scores VALUES (?,?,?,'',?,'')", (company, score, tier, datetime.now().isoformat()))
    c.commit()
    c.close()


def test_job_tier_reads_any_spelling(cfg, tmp_project):
    dbp = make_pipeline(tmp_project / "pipeline", [])
    _scores(dbp, [("KLA", 55, "C"), ("KLA Corporation", 55, "B"), ("Palantir Technologies", 85, "A")])
    with intake.open_pipeline_db(cfg) as p:
        assert intake.job_tier(p, "KLA", 0) == "B" and intake.job_tier(p, "KLA Corp.", 0) == "B"
        assert intake.job_tier(p, "Palantir", 0) == "A"
        assert intake.job_tier(p, "Nobody Inc", None) == "C"


NOW = datetime.now(timezone.utc)
GH = "https://job-boards.greenhouse.io/{b}/jobs/{n}"


def _pipeline(tmp_project):
    spec = [  # id, company, tier, age days, flags
        (1, "Backlog A", "A", 20, "[]"),
        (2, "Fresh C", "C", 1, "[]"),
        (3, "Older A", "A", 30, '["older_release"]'),
        (4, "Fresh D", "D", 1, "[]"),
        (5, "Fresh S", "S", 2, "[]"),
        (6, "Older B", "B", 40, '["older_release"]'),
        (7, "Released D", "D", 3, '["d_release"]'),
        (8, "Backlog D", "D", 20, "[]"),
    ]
    dbp = make_pipeline(tmp_project / "pipeline", [
        {"id": i, "url": GH.format(b=f"b{i}", n=i), "company": co, "ats": "greenhouse", "ats_id": str(i),
         "folder": f"F_{i}", "slug": f"s{i}", "flags": fl} for i, co, _, _, fl in spec])
    _scores(dbp, [(co, {"S": 95, "A": 80, "B": 60, "C": 40, "D": 10}[t], t) for _, co, t, _, _ in spec])
    c = sqlite3.connect(dbp)
    for i, _, _, age, _ in spec:
        c.execute("UPDATE jobs SET first_seen=? WHERE id=?", ((NOW - timedelta(days=age)).isoformat(), i))
    c.commit()
    c.close()
    return dbp


def test_candidate_order_fresh_then_older_then_d(cfg, tmp_project):
    _pipeline(tmp_project)
    with intake.open_pipeline_db(cfg) as p:
        # within a class: best tier, best score, newest posting
        assert [r["id"] for r in intake.candidate_jobs(p, release=True)] == [5, 2, 3, 6, 4, 7]
        assert [r["id"] for r in intake.candidate_jobs(p)] == [5, 2, 3, 6, 4, 7, 1, 8]     # backlog last
        assert [r["id"] for r in intake.candidate_jobs(p, fresh_only=True)] == [5, 2, 4, 7]


def _tick_setup(cfg, conn, tmp_path, monkeypatch):
    cfg.release = {"enabled": True, "max_queued": 2}
    cfg.chrome_trial = {"enabled": False}
    monkeypatch.setattr(release, "paused", lambda: False)
    monkeypatch.setattr("smartapply.batch.route_referrals", lambda *a, **k: None)
    monkeypatch.setattr("smartapply.health.auth_down", lambda cfg_: False)
    made = {}

    def enqueue_job(conn_, cfg_, r, profile_resume_name=None):
        if r["id"] not in made:
            wd = tmp_path / f"a{r['id']}"
            wd.mkdir(parents=True, exist_ok=True)
            app_id = db.insert_application(conn, job_id=int(r["id"]), company=r["company"], title="SWE Intern",
                                           url=r["url"], ats="greenhouse", ats_id=str(r["id"]), role_folder="r",
                                           slug="a", workdir=str(wd))
            made[r["id"]] = tracker.load(conn, app_id)
        return made[r["id"]]
    monkeypatch.setattr("smartapply.intake.enqueue_job", enqueue_job)


def test_tick_takes_d_only_with_leftover_room(cfg, conn, tmp_project, tmp_path, monkeypatch):
    _pipeline(tmp_project)
    _tick_setup(cfg, conn, tmp_path, monkeypatch)
    monkeypatch.setattr(usage, "brake_reason", lambda cfg_: None)
    fills: list[int] = []
    prof = SimpleNamespace(resume_filename="r.pdf")
    assert release.tick(cfg, conn, prof, busy=0, enqueue_fill=fills.append) == [5, 2]        # fresh first
    assert release.tick(cfg, conn, prof, busy=0, enqueue_fill=fills.append) == [3, 6]        # then older still-open
    assert release.tick(cfg, conn, prof, busy=1, enqueue_fill=fills.append) == [4]           # then D, in the room left
    assert release.tick(cfg, conn, prof, busy=0, enqueue_fill=fills.append) == [7]
    assert release.tick(cfg, conn, prof, busy=0, enqueue_fill=fills.append) == []            # backlog never released
    classes = [r[0] for r in conn.execute("SELECT detail FROM app_events WHERE event='release_queued' ORDER BY id")]
    assert [c.split('"class": "')[1].split('"')[0] for c in classes] == ["fresh", "fresh", "older", "older", "d", "d"]


def test_d_waits_while_a_better_job_is_held(cfg, conn, tmp_project, tmp_path, monkeypatch):
    _pipeline(tmp_project)
    _tick_setup(cfg, conn, tmp_path, monkeypatch)
    cfg.release = {"enabled": True, "max_queued": 6}
    # the daily cap holds the non-exempt jobs (C, older A/B, D); fresh S is exempt
    exempt_now = {"on": False}
    monkeypatch.setattr(usage, "caps_exempt", lambda on=True: _Flag(exempt_now, on))
    monkeypatch.setattr(usage, "brake_reason", lambda cfg_: None if exempt_now["on"] else "daily cap")
    monkeypatch.setattr(usage, "hard_cap_reached", lambda cfg_: None)
    fills: list[int] = []
    assert release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=0, enqueue_fill=fills.append) == [5]
    # older S/A are not cap-exempt: only fresh S/A are
    assert 3 not in fills


class _Flag:
    def __init__(self, box, on):
        self.box, self.on = box, on

    def __enter__(self):
        self.prev, self.box["on"] = self.box["on"], self.on

    def __exit__(self, *a):
        self.box["on"] = self.prev


def test_d_skipped_when_room_runs_out_before_it(cfg, conn, tmp_project, tmp_path, monkeypatch):
    _pipeline(tmp_project)
    _tick_setup(cfg, conn, tmp_path, monkeypatch)
    monkeypatch.setattr(usage, "brake_reason", lambda cfg_: None)
    fills: list[int] = []
    # one slot: fresh S takes it; C, the older jobs and D wait (D never jumps the held C)
    assert release.tick(cfg, conn, SimpleNamespace(resume_filename="r.pdf"), busy=1, enqueue_fill=fills.append) == [5]
