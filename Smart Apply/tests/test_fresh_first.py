"""Fresh-first fills (Alex 2026-11-15): postings no older than 4 days go first, `--fresh` drops the backlog, and S/A
fills skip the project/daily caps (hard cap only)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from smartapply import intake, usage
from tests.conftest import make_pipeline

NOW = datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc)


def _jobs(tmp_project):
    dbp = make_pipeline(tmp_project / "pipeline", [
        {"id": 1, "url": "https://job-boards.greenhouse.io/a/jobs/1", "company": "Old Top", "ats": "greenhouse", "ats_id": "1",
         "folder": "A_1", "slug": "a"},
        {"id": 2, "url": "https://job-boards.greenhouse.io/b/jobs/2", "company": "New B", "ats": "greenhouse", "ats_id": "2",
         "folder": "B_2", "slug": "b"},
        {"id": 3, "url": "https://job-boards.greenhouse.io/c/jobs/3", "company": "New A", "ats": "greenhouse", "ats_id": "3",
         "folder": "C_3", "slug": "c"},
        {"id": 4, "url": "https://job-boards.greenhouse.io/d/jobs/4", "company": "Seen New Posted Old", "ats": "greenhouse",
         "ats_id": "4", "folder": "D_4", "slug": "d"},
    ])
    c = sqlite3.connect(dbp)
    seen = lambda d: (NOW - timedelta(days=d)).isoformat()
    c.execute("UPDATE jobs SET priority=95, first_seen=? WHERE id=1", (seen(30),))
    c.execute("UPDATE jobs SET priority=60, first_seen=? WHERE id=2", (seen(1),))
    c.execute("UPDATE jobs SET priority=80, first_seen=? WHERE id=3", (seen(3),))
    c.execute("UPDATE jobs SET priority=99, first_seen=?, date_posted=? WHERE id=4", (seen(1), (NOW - timedelta(days=10)).date().isoformat()))
    c.commit()
    c.close()
    return dbp


def test_fresh_jobs_come_first_then_backlog(cfg, tmp_project):
    _jobs(tmp_project)
    with intake.open_pipeline_db(cfg) as p:
        assert [r["id"] for r in intake.candidate_jobs(p, now=NOW)] == [3, 2, 4, 1]
        assert [r["id"] for r in intake.candidate_jobs(p, now=NOW, fresh_only=True)] == [3, 2]


def test_tier_from_scores_table_or_priority(cfg, tmp_project):
    dbp = _jobs(tmp_project)
    with intake.open_pipeline_db(cfg) as p:          # no company_scores table: priority decides
        assert intake.job_tier(p, "New A", 80) == "A" and intake.job_tier(p, "New B", 60) == "B"
    c = sqlite3.connect(dbp)
    c.execute("CREATE TABLE company_scores (company TEXT PRIMARY KEY, score INTEGER, tier TEXT, reason TEXT, scored_at TEXT, model TEXT)")
    c.execute("INSERT INTO company_scores VALUES ('New B', 60, 'S', '', '', '')")
    c.commit()
    c.close()
    with intake.open_pipeline_db(cfg) as p:
        assert intake.job_tier(p, "New B", 60) == "S"


def test_caps_exempt_skips_project_caps_but_not_hard_cap(cfg, monkeypatch):
    monkeypatch.setattr(usage, "project_shares", lambda cfg_, now=None: (99.0, 99.0))
    monkeypatch.setattr(usage, "pipeline_caps", lambda cfg_: {"enabled": True, "daily_cap_pct": 12, "project_cap_pct": 50,
                                                              "dollars_per_percent": 11.0})
    monkeypatch.setattr(usage, "hard_cap_reached", lambda cfg_: None)
    assert usage.brake_reason(cfg)
    with usage.caps_exempt():
        assert usage.brake_reason(cfg) is None
    assert usage.brake_reason(cfg)                    # restored after the block
    monkeypatch.setattr(usage, "hard_cap_reached", lambda cfg_: "hard cap")
    with usage.caps_exempt():
        assert usage.brake_reason(cfg) == "hard cap"
