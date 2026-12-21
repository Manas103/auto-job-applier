"""Fast watchlist (Alex 2026-12-02: find postings as soon as they go up): tier-aware intervals, auto-add on sight,
quiet first polls, Workday posted dates."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from pipeline import collector, db as dbmod, watchlist as wl
from pipeline.models import Listing
from pipeline.sources import greenhouse
from pipeline.sources.workday import posted_date
from pipeline.urlnorm import canonical_key


def _fast(cfg):
    w = cfg.watchlist
    w.fast_tiers = ["S", "A"]
    w.fast_poll_minutes_by_ats = {"greenhouse": 5, "lever": 5, "ashby": 5, "workday": 30}
    w.auto_add_seen = True
    w.auto_add_tiers = ["S", "A", "B", "C"]


def _tier(conn, company, tier, score=80):
    conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, reason, scored_at, model) "
                 "VALUES(?,?,?,?,?,?)", (company, score, tier, "", "2026-08-22", "test"))
    conn.commit()


def test_fast_tiers_poll_every_five_minutes_and_go_first(cfg, conn):
    _fast(cfg)
    now = datetime.now(timezone.utc)
    s = dbmod.watchlist_insert(conn, company="Stripe", ats="greenhouse", board="stripe", added_by="auto")
    c = dbmod.watchlist_insert(conn, company="Smallco", ats="greenhouse", board="smallco", added_by="auto")
    _tier(conn, "Stripe", "S")
    _tier(conn, "Smallco", "C", 40)
    for wid in (s, c):
        dbmod.watchlist_update(conn, wid, last_polled_at=(now - timedelta(minutes=6)).isoformat())
    assert [e.id for e in wl.due_entries(conn, now, cfg=cfg)] == [s]
    for wid in (s, c):
        dbmod.watchlist_update(conn, wid, last_polled_at=(now - timedelta(minutes=20)).isoformat())
    dbmod.watchlist_update(conn, s, last_polled_at=(now - timedelta(minutes=16)).isoformat())
    assert [e.id for e in wl.due_entries(conn, now, cfg=cfg)] == [s, c]   # S first even though C waited longer
    assert [e.id for e in wl.due_entries(conn, now, cfg=cfg, ats=("lever",))] == []


def test_workday_posted_on_text():
    d = date(2026, 12, 2)
    assert posted_date("Posted Today", d) == "2026-12-02"
    assert posted_date("Posted Yesterday", d) == "2026-12-01"
    assert posted_date("Posted 3 Days Ago", d) == "2026-11-29"
    assert posted_date("Posted 30+ Days Ago", d) == "2026-11-02"
    assert posted_date(None, d) == ""


def test_auto_add_seen_watches_the_board_once(cfg, conn):
    _fast(cfg)
    lid = dbmod.insert_job(conn, Listing(source="simplify", company="Acme", title="SWE Intern",
                                         url="https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555",
                                         locations=["Austin, TX"], terms=["Summer 2027"]),
                           canonical_key("https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555"), "f")
    job = dbmod.job_by_id(conn, lid)
    e = wl.auto_add_seen(conn, cfg, job, "B")
    assert e is not None and e.ats == "lever" and e.board == "acme" and e.added_by == "auto_seen"
    assert wl.auto_add_seen(conn, cfg, job, "B").id == e.id
    assert wl.auto_add_seen(conn, cfg, job, "D") is None
    cfg.watchlist.auto_add_seen = False
    assert wl.auto_add_seen(conn, cfg, job, "S") is None


def _board(monkeypatch, published: str):
    data = {"jobs": [{"id": 9001, "title": "Software Engineer Intern - Summer 2027",
                      "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/9001",
                      "location": {"name": "Chicago, IL"}, "first_published": published}]}
    seen = []

    def fake(url, **kw):
        seen.append(url)
        return json.dumps(data).encode()

    monkeypatch.setattr(greenhouse, "_http_get", fake)
    return seen


def test_first_poll_seeds_old_postings_quietly_and_uses_the_light_list(monkeypatch, cfg, conn):
    _fast(cfg)
    cfg.screen.fetch_jd_before_ping = False
    seen = _board(monkeypatch, "2026-07-01T10:00:00Z")          # TODAY in tests is 2026-08-22: old
    dbmod.watchlist_insert(conn, company="Acme", ats="greenhouse", board="acme", added_by="auto_seen")
    collector.watch_pass(conn, cfg, ats=wl.API_ATS, notify=False)
    assert seen and "content=true" not in seen[0]
    row = conn.execute("SELECT state, flags FROM jobs").fetchone()
    assert row["state"] == "new" and "seed" in json.loads(row["flags"])


def test_first_poll_fresh_posting_is_screened_normally(monkeypatch, cfg, conn):
    _fast(cfg)
    cfg.screen.fetch_jd_before_ping = False
    _board(monkeypatch, "2026-08-21T10:00:00Z")                 # one day old: a release
    dbmod.watchlist_insert(conn, company="Acme", ats="greenhouse", board="acme", added_by="auto_seen")
    collector.watch_pass(conn, cfg, ats=wl.API_ATS, notify=False)
    row = conn.execute("SELECT state, flags FROM jobs").fetchone()
    assert "seed" not in json.loads(row["flags"])


def test_watch_title_filter_is_whole_words(cfg):
    import re
    rx = re.compile(str(cfg.watchlist.title_regex), re.I)
    assert rx.search("Software Engineer Intern") and rx.search("Summer Internship") and rx.search("Co-op, Data")
    # 2026-12-02: a "Staff+ Software Engineer, Internal Tooling Platform" job was approved through "intern"
    assert not rx.search("Staff+ Software Engineer, Internal Tooling Platform")
    assert not rx.search("Applied AI Architect, International Policy")
    assert not rx.search("Security Cooperation Operations Integrator")


def test_short_link_listing_merges_into_the_board_job(monkeypatch, cfg, conn):
    # Moloco, 2026-12-02: the vanshb03 copy (go.vansh.nyc short link) was inserted beside the board job and filled again
    from pipeline.collector import CollectReport, merge_listings
    board = Listing(source="watch:Moloco", source_id="8220100003", company="Moloco", title="Software Engineer Intern",
                    url="https://job-boards.greenhouse.io/moloco/jobs/8220100003", locations=["San Francisco, CA"],
                    ats="greenhouse", ats_id="8220100003")
    rep = CollectReport()
    first = merge_listings(conn, [board], set(), rep, deactivate=False)
    calls = []

    def fake_resolve(url, timeout=10.0):
        calls.append(url)
        return "https://job-boards.greenhouse.io/moloco/jobs/8220100003"

    monkeypatch.setattr(collector, "_resolve", fake_resolve)
    short = Listing(source="vanshb03", source_id="v-1", company="Moloco", title="Software Engineer Intern",
                    url="https://go.vansh.nyc/1NT", locations=["SF"])
    assert merge_listings(conn, [short], set(), rep, deactivate=False) == []
    job = dbmod.job_by_id(conn, first[0])
    assert "vanshb03" in job.sources and job.source_ids.get("vanshb03") == "v-1"
    # next cycle: matched by its source id, no network
    again = Listing(source="vanshb03", source_id="v-1", company="Moloco", title="Software Engineer Intern",
                    url="https://go.vansh.nyc/1NT", locations=["SF"])
    assert merge_listings(conn, [again], set(), rep, deactivate=False) == [] and len(calls) == 1


def test_workday_poll_waits_while_smartapply_fills(tmp_path, monkeypatch):
    import time
    from pipeline import watchlist
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    (tmp_path / "SmartApply").mkdir()
    marker = tmp_path / "SmartApply" / "workday_busy"
    assert not watchlist.smartapply_workday_busy()
    marker.write_text(f"{time.time() + 600:.0f}", encoding="utf-8")
    assert watchlist.smartapply_workday_busy()
    marker.write_text(f"{time.time() - 5:.0f}", encoding="utf-8")       # expired: a crashed fill pauses nothing
    assert not watchlist.smartapply_workday_busy()

    class E:
        ats, company = "workday", "Acme"
    marker.write_text(f"{time.time() + 600:.0f}", encoding="utf-8")
    called = []
    monkeypatch.setattr(watchlist.workday, "list_jobs", lambda *a, **k: called.append(1) or [])
    assert watchlist.poll_entry(None, None, E()) == [] and called == []
