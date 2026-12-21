"""Find and apply within an hour (2026-12-15): watch list grown from every job and scored company, API boards on a
thread pool with tier intervals, Workday paced per host with every page read, needs_jd retries, WAL, health toasts."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from pipeline import collector, db as dbmod, upkeep, watchlist as wl
from pipeline.models import JobState, Listing
from pipeline.sources import workday
from pipeline.urlnorm import canonical_key
from pipeline.util import HttpError

NOW = datetime(2026, 8, 22, 15, 0, tzinfo=timezone.utc)


def _tier(conn, company, tier, score=50):
    conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, reason, scored_at, model) "
                 "VALUES(?,?,?,?,?,?)", (company, score, tier, "", "2026-08-22", "test"))


def _job(conn, company, url, source="simplify", title="Software Engineer Intern", terms=("Summer 2027",)):
    jid = dbmod.insert_job(conn, Listing(source=source, company=company, title=title, url=url,
                                         locations=["Austin, TX"], terms=list(terms)),
                           canonical_key(url), f"{company}|{title}|{url}")
    return dbmod.job_by_id(conn, jid)


@pytest.fixture
def fake_clock(monkeypatch):
    clock = [1000.0]
    sleeps: list[float] = []

    def sleep(s):
        sleeps.append(round(s, 3))
        clock[0] += s

    monkeypatch.setattr(workday, "_clock", lambda: clock[0])
    monkeypatch.setattr(workday, "_sleep", sleep)
    monkeypatch.setattr(workday, "_hosts", {})
    return clock, sleeps


# ----------------------------------------------------------------------------- 4. Workday per-host pacing

def test_workday_pacing_is_per_host(monkeypatch, fake_clock):
    clock, sleeps = fake_clock
    hosts = []
    monkeypatch.setattr(workday, "_http_post_json", lambda url, body, **kw: hosts.append(url) or b"{}")
    kw = dict(timeout=5, headers={}, min_gap_s=5.0, retry_waits=())
    workday._paced_post("https://a.wd1.myworkdayjobs.com/wday/cxs/a/x/jobs", {}, **kw)
    workday._paced_post("https://b.wd5.myworkdayjobs.com/wday/cxs/b/x/jobs", {}, **kw)   # other host: no wait
    assert sleeps == []
    workday._paced_post("https://a.wd1.myworkdayjobs.com/wday/cxs/a/y/jobs", {}, **kw)   # same host: paced
    assert sleeps == [5.0]
    clock[0] += 2
    workday._paced_post("https://a.wd1.myworkdayjobs.com/wday/cxs/a/y/jobs", {}, **kw)
    assert sleeps == [5.0, 3.0]


def test_workday_429_backs_off_only_that_host_and_never_fails_the_board(monkeypatch, fake_clock, cfg, conn):
    clock, sleeps = fake_clock

    def post(url, body, **kw):
        if "wd1" in url:
            raise HttpError(url, 429, "HTTP 429")
        return b'{"jobPostings": [], "total": 0}'

    monkeypatch.setattr(workday, "_http_post_json", post)
    with pytest.raises(HttpError):
        workday.list_jobs("a.wd1.myworkdayjobs.com", "a", "ext", min_gap_s=5, retry_waits=(20,))
    assert 20.0 in sleeps                                       # retried once after the host wait
    assert workday.host_wait("a.wd1.myworkdayjobs.com") > 0     # then the host is blocked
    assert workday.host_wait("https://zzz.wd1.myworkdayjobs.com/x") > 0   # same cluster, other tenant
    assert workday.host_of("acme.wd1.myworkdayjobs.com") == "wd1.myworkdayjobs.com"
    assert workday.host_wait("b.wd5.myworkdayjobs.com") == 0    # other hosts untouched
    workday.list_jobs("b.wd5.myworkdayjobs.com", "b", "ext", min_gap_s=5)

    a = dbmod.watchlist_insert(conn, company="A", ats="workday", host="a.wd1.myworkdayjobs.com", tenant="a",
                               site="ext", added_by="auto")
    b = dbmod.watchlist_insert(conn, company="B", ats="workday", host="b.wd5.myworkdayjobs.com", tenant="b",
                               site="ext", added_by="auto")
    assert [e.id for e in wl.due_entries(conn, NOW, cfg=cfg, ats=("workday",))] == [b]   # blocked host skipped
    wl.record_poll(conn, dbmod.watchlist_by_id(conn, a), None, "HTTP 429 (https://a.wd1...)")
    e = dbmod.watchlist_by_id(conn, a)
    assert e.consecutive_failures == 0 and e.last_polled_at is None    # due again as soon as the host is free
    clock[0] += 3600
    assert workday.host_wait("a.wd1.myworkdayjobs.com") == 0
    assert a in [x.id for x in wl.due_entries(conn, NOW, cfg=cfg, ats=("workday",))]


def test_workday_reads_every_page_up_to_the_safety_cap(monkeypatch, fake_clock):
    def board(total):
        offsets = []

        def post(url, body, **kw):
            offsets.append(body["offset"])
            n = max(0, min(body["limit"], total - body["offset"]))
            jobs = [{"title": f"SWE Intern {body['offset'] + i}", "externalPath": f"/job/x_R{body['offset'] + i}"}
                    for i in range(n)]
            return json.dumps({"jobPostings": jobs, "total": total}).encode()
        return post, offsets

    post, offsets = board(250)
    monkeypatch.setattr(workday, "_http_post_json", post)
    out = workday.list_jobs("a.wd1.myworkdayjobs.com", "a", "ext")
    assert len(out) == 250 and len(offsets) == 13          # the old 5-page cap stopped at 100
    post, offsets = board(5000)
    monkeypatch.setattr(workday, "_http_post_json", post)
    assert len(workday.list_jobs("a.wd1.myworkdayjobs.com", "a", "ext")) == 1000 and len(offsets) == 50
    assert workday.MAX_PAGES == 50


def test_workday_config_reads_all_pages(cfg):
    assert int(cfg.watchlist.workday_max_pages) == 50


# ----------------------------------------------------------------------------- 3. tier intervals + thread pool

def test_poll_intervals_by_tier(cfg, conn):
    rows = {}
    for company, tier in (("S1", "S"), ("A1", "A"), ("B1", "B"), ("C1", "C"), ("D1", "D"), ("U1", None)):
        rows[company] = dbmod.watchlist_insert(conn, company=company, ats="greenhouse", board=company.lower(),
                                               added_by="auto")
        rows[company + "w"] = dbmod.watchlist_insert(conn, company=company, ats="workday", host="x.wd1.myworkdayjobs.com",
                                                     tenant="x", site=company, added_by="auto")
        if tier:
            _tier(conn, company, tier)
    tiers = wl.tier_map(conn, cfg, ["S1", "D1", "U1"])
    assert tiers == {"S1": "S", "D1": "D", "U1": "unscored"}

    def due_after(minutes):
        for wid in rows.values():
            dbmod.watchlist_update(conn, wid, last_polled_at=(NOW - timedelta(minutes=minutes)).isoformat())
        return {(e.company, e.ats) for e in wl.due_entries(conn, NOW, cfg=cfg)}

    assert due_after(4) == set()
    assert due_after(6) == {("S1", "greenhouse"), ("A1", "greenhouse")}
    assert due_after(16) == {(c, "greenhouse") for c in ("S1", "A1", "B1", "C1")}
    assert due_after(21) == {(c, "greenhouse") for c in ("S1", "A1", "B1", "C1")} | {("S1", "workday"), ("A1", "workday")}
    assert due_after(31) >= {("D1", "greenhouse"), ("U1", "greenhouse")}
    assert ("D1", "workday") not in due_after(59) and ("U1", "workday") in due_after(61)
    order = [e.company for e in wl.due_entries(conn, NOW, cfg=cfg, ats=("greenhouse",))]
    assert order == ["S1", "A1", "B1", "C1", "D1", "U1"]          # best tiers first


def test_new_api_reader_registers_and_boards_poll_on_the_pool(monkeypatch, cfg, conn):
    cfg.screen.fetch_jd_before_ping = False
    threads: set[str] = set()
    barrier = threading.Barrier(3, timeout=5)

    def fetch(e, cfg):
        threads.add(threading.current_thread().name)
        barrier.wait()                       # three boards in flight at once, or this times out
        return [Listing(source="x", company=e.board, title="Software Engineer Intern", url=f"https://fake.example/{e.board}/1",
                        locations=["Austin, TX"], date_posted="2026-08-21")]

    monkeypatch.setitem(wl.READERS, "fakeats", wl.BoardReader("fakeats", fetch=fetch,
                                                              identity=lambda p, c, n: {"board": "x"}))
    assert "fakeats" in wl.api_ats() and "workday" in wl.paced_ats()
    for b in ("one", "two", "three"):
        dbmod.watchlist_insert(conn, company=b.title(), ats="fakeats", board=b, added_by="auto")
    rep = collector.watch_pass(conn, cfg, ats=wl.api_ats(), workers=3, notify=False)
    assert len(threads) == 3 and all(t.startswith("watch-fetch") for t in threads)
    assert rep.new == 3 and not rep.errors
    assert all(e.last_ok_at and e.last_count == 1 for e in dbmod.watchlist_all(conn))
    assert wl.due_entries(conn, cfg=cfg, ats=("fakeats",)) == []


def test_workday_pass_takes_one_board_per_host(cfg, conn):
    for i, host in enumerate(("a.wd1", "b.wd1", "c.wd5", "d.wd3")):
        dbmod.watchlist_insert(conn, company=f"Co{i}", ats="workday", host=f"{host}.myworkdayjobs.com",
                               tenant=host.split(".")[0], site="ext", added_by="auto")
    due = wl.due_entries(conn, NOW, cfg=cfg, ats=("workday",))
    picked = wl.one_per_pace_key(due)
    assert [e.host.split(".")[1] for e in picked] == ["wd1", "wd5", "wd3"]


# ----------------------------------------------------------------------------- 1. auto-add every tier

def test_auto_add_for_d_tier_and_unscored(cfg, conn):
    cfg.watchlist.auto_add_seen = True
    cfg.watchlist.auto_add_tiers = "all"
    _tier(conn, "Dco", "D", 20)
    d = _job(conn, "Dco", "https://jobs.lever.co/dco/11111111-2222-3333-4444-555555555555")
    u = _job(conn, "Newco", "https://jobs.ashbyhq.com/newco/11111111-2222-3333-4444-666666666666")
    w = _job(conn, "Wco", "https://wco.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/SWE-Intern_R123")
    rep = collector.CollectReport()
    collector.screen_and_ping(conn, cfg, [d.id, u.id, w.id], notify=False, seed=False, report=rep)
    got = {(e.company, e.ats, e.board or e.site) for e in dbmod.watchlist_all(conn)}
    assert got == {("Dco", "lever", "dco"), ("Newco", "ashby", "newco"), ("Wco", "workday", "Careers")}
    assert rep.watch_added == 3


def test_screened_out_job_still_adds_its_board(cfg, conn):
    cfg.watchlist.auto_add_seen = True
    j = _job(conn, "Oldco", "https://jobs.lever.co/oldco/11111111-2222-3333-4444-777777777777", terms=("Summer 2025",))
    rep = collector.CollectReport()
    collector.screen_and_ping(conn, cfg, [j.id], notify=False, seed=False, report=rep)
    assert dbmod.job_by_id(conn, j.id).state == JobState.SCREENED_OUT
    assert [e.board for e in dbmod.watchlist_all(conn)] == ["oldco"]


def test_board_jobs_and_seed_do_not_auto_add(cfg, conn):
    cfg.watchlist.auto_add_seen = True
    j = _job(conn, "Acme", "https://jobs.lever.co/acme/11111111-2222-3333-4444-888888888888", source="watch:Acme")
    collector.screen_and_ping(conn, cfg, [j.id], notify=False, seed=False, report=collector.CollectReport())
    k = _job(conn, "Beta", "https://jobs.lever.co/beta/11111111-2222-3333-4444-999999999999")
    collector.screen_and_ping(conn, cfg, [k.id], notify=False, seed=True, report=collector.CollectReport())
    assert dbmod.watchlist_all(conn) == []


# ----------------------------------------------------------------------------- 2. backfill

def test_backfill_dry_run_counts_without_network(cfg, conn):
    _job(conn, "Lev", "https://jobs.lever.co/lev/11111111-2222-3333-4444-555555555555")
    _job(conn, "Lev", "https://jobs.lever.co/lev/11111111-2222-3333-4444-555555555556", title="Data Intern")
    _job(conn, "Wd", "https://wd.wd1.myworkdayjobs.com/External/job/X/Intern_R1")
    _job(conn, "Embed", "https://embed.example.com/careers?gh_jid=12345")
    _job(conn, "Icims", "https://careers-x.icims.com/jobs/1/job")
    dbmod.watchlist_insert(conn, company="Wd", ats="workday", host="wd.wd1.myworkdayjobs.com", tenant="wd",
                           site="External", added_by="auto")
    _tier(conn, "Bigco", "S", 95)
    _tier(conn, "Lev", "B", 60)
    out = wl.backfill(conn, cfg)
    assert out["jobs"] == 5 and out["no_ats"] == 1 and out["already"] == 1
    assert out["new_by_ats"] == {"lever": 1} and out["added"] == [("Lev", "lever")]
    assert out["gh_unknown"] == 1
    assert out["guess_candidates"] == 1 and out["guess_by_tier"] == {"S": 1}
    assert len(dbmod.watchlist_all(conn)) == 1          # dry run writes nothing


def test_backfill_apply_checks_boards_before_enabling(monkeypatch, cfg, conn):
    _job(conn, "Good", "https://jobs.lever.co/good/11111111-2222-3333-4444-555555555555")
    _job(conn, "Empty", "https://jobs.ashbyhq.com/empty/11111111-2222-3333-4444-555555555556")
    _job(conn, "Dead", "https://jobs.lever.co/dead/11111111-2222-3333-4444-555555555557")
    _job(conn, "Busy", "https://jobs.lever.co/busy/11111111-2222-3333-4444-555555555558")
    _tier(conn, "Guessco", "A", 80)
    _tier(conn, "Nothing", "D", 10)

    def total(cfg, kind, ident, company):
        if ident["board"] == "dead":
            raise HttpError("u", 404, "HTTP 404")
        if ident["board"] == "busy":
            raise HttpError("u", 429, "HTTP 429")
        return {"good": 12, "empty": 0, "guessco": 3}[ident["board"]]

    monkeypatch.setattr(wl, "_board_total", total)
    monkeypatch.setattr(wl, "guess_board", lambda c: ("greenhouse", {"board": "guessco", "host": None, "tenant": None,
                                                                     "site": None}) if c == "Guessco" else None)
    out = wl.backfill(conn, cfg, apply=True, workers=2)
    rows = {e.board: e for e in dbmod.watchlist_all(conn)}
    assert rows["busy"].enabled                     # a 429 is the host throttling, never a reason to disable
    assert rows["good"].enabled and rows["guessco"].enabled and rows["guessco"].added_by == "backfill_guess"
    assert not rows["empty"].enabled and "no jobs" in rows["empty"].last_error
    assert not rows["dead"].enabled and "404" in rows["dead"].last_error
    assert sorted(out["added"]) == [("Busy", "lever"), ("Good", "lever"), ("Guessco", "greenhouse")]
    assert len(out["disabled"]) == 2
    again = wl.backfill(conn, cfg, apply=True)
    assert again["added"] == [] and len(dbmod.watchlist_all(conn)) == 5


def test_guess_board_needs_proof_of_identity(monkeypatch):
    from pipeline.sources import ashby, greenhouse, lever
    monkeypatch.setattr(wl, "_gh_board_name", lambda slug: {"acme": "Acme Robotics"}.get(slug))
    monkeypatch.setattr(greenhouse, "list_jobs", lambda slug, content=False: [object()])
    assert wl.guess_board("Acme") == ("greenhouse", {"board": "acme", "host": None, "tenant": None, "site": None})
    monkeypatch.setattr(wl, "_gh_board_name", lambda slug: "Someone Else")

    def posts(text):
        return lambda slug: [Listing(source="x", company=slug, title="Intern", url="u", jd_text=text)]

    monkeypatch.setattr(ashby, "list_jobs", posts("Join Two Sigma's engineering team"))
    monkeypatch.setattr(lever, "list_postings", posts("unrelated"))
    assert wl.guess_board("Two Sigma")[0] == "ashby"
    monkeypatch.setattr(ashby, "list_jobs", posts("We are Twosomething Inc"))
    assert wl.guess_board("Two Sigma") is None            # same slug, different company: never watched


# ----------------------------------------------------------------------------- 5. needs_jd retry

def test_needs_jd_retry_schedule(cfg):
    waits = [upkeep.retry_wait_hours(cfg, n) for n in range(10)]
    assert waits[:6] == [1, 1, 1, 1, 1, 1] and waits[6:] == [2, 4, 8, 16]
    assert upkeep.retry_wait_hours(cfg, 30) == 24


def _needs_jd(conn, url, company="Acme", hours_ago=2):
    j = _job(conn, company, url)
    dbmod.update_job(conn, j.id, state=JobState.NEEDS_JD.value,
                     state_updated_at=(NOW - timedelta(hours=hours_ago)).isoformat())
    return j.id


JD = ("About the role: Software Engineer Intern, Summer 2027, Austin TX. Responsibilities: build backend services "
      "in Python and Go. Qualifications: pursuing a Bachelor's degree in computer science. " * 5)


def test_needs_jd_retry_hourly_then_ready_and_queued(monkeypatch, cfg, conn):
    from pipeline.jd import JDResult
    jid = _needs_jd(conn, "https://careers-x.icims.com/jobs/1/job")
    young = _needs_jd(conn, "https://careers-x.icims.com/jobs/2/job", company="Young", hours_ago=0.5)
    assert upkeep.jd_retry_due(conn, cfg, NOW) == [jid]
    calls = []

    def miss(job, cfg, *, allow_browser):
        calls.append(allow_browser)
        return JDResult(None, "none", job.url, error="nothing")

    rep = upkeep.retry_needs_jd(conn, cfg, now=NOW, fetch=miss)
    assert rep["still_missing"] == [jid] and calls == [True]          # browser allowed
    # the retry event is stamped now (real clock); relative to it the next try is an hour later
    last = upkeep._retry_state(conn, jid)[1]
    assert upkeep.jd_retry_due(conn, cfg, last + timedelta(minutes=59)) == [young]
    assert jid in upkeep.jd_retry_due(conn, cfg, last + timedelta(minutes=61))
    queued = []
    rep = upkeep.retry_needs_jd(conn, cfg, now=last + timedelta(minutes=61), enqueue=queued.append,
                                fetch=lambda job, cfg, allow_browser: JDResult(JD, "browser", job.url))
    assert jid in rep["ready"] and jid in queued
    job = dbmod.job_by_id(conn, jid)
    assert job.state == JobState.JD_READY and job.jd_text and job.role_folder


def test_needs_jd_retry_resolves_short_links(monkeypatch, cfg, conn):
    from pipeline.jd import JDResult
    jid = _needs_jd(conn, "https://go.vansh.nyc/1xf")
    seen = []

    def fetch(job, cfg, *, allow_browser):
        seen.append(job.url)
        return JDResult(None, "none", job.url, error="x")

    upkeep.retry_needs_jd(conn, cfg, now=NOW, fetch=fetch,
                          resolve=lambda u: "https://job-boards.greenhouse.io/acme/jobs/777")
    job = dbmod.job_by_id(conn, jid)
    assert seen == ["https://job-boards.greenhouse.io/acme/jobs/777"]
    assert job.url == seen[0] and job.ats == "greenhouse" and job.ats_id == "777"


def test_needs_jd_retry_backs_off_after_hourly_tries(cfg, conn):
    jid = _needs_jd(conn, "https://careers-x.icims.com/jobs/1/job")
    t = NOW
    for n in range(7):
        dbmod.add_event(conn, jid, "jd_retry", detail={"try": n + 1})
    conn.execute("UPDATE job_events SET ts=? WHERE event='jd_retry'", (t.isoformat(),))
    assert upkeep.jd_retry_due(conn, cfg, t + timedelta(hours=3)) == []     # 7 tries: wait 4 h
    assert upkeep.jd_retry_due(conn, cfg, t + timedelta(hours=4, minutes=1)) == [jid]


# ----------------------------------------------------------------------------- 6. WAL

def test_every_connection_uses_wal_and_a_busy_timeout(cfg, conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) >= 30000
    other = dbmod.thread_conn(cfg.db_path)
    assert other.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert int(other.execute("PRAGMA busy_timeout").fetchone()[0]) >= 30000


# ----------------------------------------------------------------------------- 7. health alerts

def test_health_alerts_are_throttled_per_condition(cfg, conn):
    old = (NOW - timedelta(hours=7)).isoformat()
    conn.execute("INSERT INTO source_runs(ts, source, count, ok, error) VALUES(?,?,?,?,?)", (old, "simplify", 9, 1, None))
    conn.execute("INSERT INTO source_runs(ts, source, count, ok, error) VALUES(?,?,?,?,?)",
                 ((NOW - timedelta(minutes=5)).isoformat(), "simplify", 0, 0, "HTTP 500"))
    conn.execute("INSERT INTO source_runs(ts, source, count, ok, error) VALUES(?,?,?,?,?)",
                 ((NOW - timedelta(minutes=5)).isoformat(), "vanshb03", 9, 1, None))
    toasts = []
    toast = lambda cfg, lines: toasts.append(lines) or True     # noqa: E731
    weekday_noon = datetime(2026, 8, 21, 12, 0)                  # a Friday
    keys = upkeep.check_health(conn, cfg, now=NOW, local_now=weekday_noon, toast=toast)
    assert keys == ["source:simplify"] and "simplify" in toasts[0][0]
    assert upkeep.check_health(conn, cfg, now=NOW + timedelta(hours=1), local_now=weekday_noon, toast=toast) == []
    assert len(toasts) == 1
    later = upkeep.check_health(conn, cfg, now=NOW + timedelta(hours=6, minutes=1), local_now=weekday_noon, toast=toast)
    assert later == ["source:simplify"] and len(toasts) == 2
    cfg.health.enabled = False
    assert upkeep.check_health(conn, cfg, now=NOW + timedelta(hours=20), local_now=weekday_noon, toast=toast) == []


def test_health_board_group_failure_and_quiet_discovery(cfg, conn):
    gh = dbmod.watchlist_insert(conn, company="G", ats="greenhouse", board="g", added_by="auto")
    lv = dbmod.watchlist_insert(conn, company="L", ats="lever", board="l", added_by="auto")
    conn.execute("UPDATE watchlist SET added_at=?", ((NOW - timedelta(days=2)).isoformat(),))
    dbmod.watchlist_update(conn, gh, last_ok_at=(NOW - timedelta(hours=8)).isoformat(),
                           last_polled_at=NOW.isoformat(), last_error="HTTP 503")
    dbmod.watchlist_update(conn, lv, last_ok_at=(NOW - timedelta(minutes=8)).isoformat(), last_polled_at=NOW.isoformat())
    j = _job(conn, "Acme", "https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555")
    conn.execute("UPDATE jobs SET first_seen=? WHERE id=?", ((NOW - timedelta(hours=4)).isoformat(), j.id))
    keys = {k for k, _ in upkeep.health_conditions(conn, cfg, now=NOW, local_now=datetime(2026, 8, 20, 14, 0))}
    assert keys == {"boards:greenhouse", "quiet_discovery"}
    sat = {k for k, _ in upkeep.health_conditions(conn, cfg, now=NOW, local_now=datetime(2026, 8, 22, 14, 0))}
    night = {k for k, _ in upkeep.health_conditions(conn, cfg, now=NOW, local_now=datetime(2026, 8, 20, 23, 30))}
    assert sat == night == {"boards:greenhouse"}            # weekends and nights: no quiet-discovery alert


def test_health_toast_xml_has_no_job_buttons(cfg):
    xml = upkeep._health_toast_xml(cfg, ["Feed simplify has failed for 7 h"])
    assert "Job pipeline health" in xml and "simplify" in xml and "<action" not in xml
