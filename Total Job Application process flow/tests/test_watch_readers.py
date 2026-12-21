"""Watch readers added by the Dec 2026 watch survey: each parses a trimmed real response (tests/fixtures/watch) into
normalized listings; detect_ats, auto-add, poll dispatch and the survey's offline classification. No network."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pipeline import db as dbmod, jd as jdmod, watch_survey, watchlist as wl
from pipeline.models import Listing
from pipeline.sources import (amazon, apple, atlassian, eightfold, goldman, google, jibe, oracle_hcm, pacing,
                              radancy, rippling, smartrecruiters, tiktok, watch_readers)
from pipeline.urlnorm import canonical_key, detect_ats


@pytest.fixture
def wfx(fixtures_dir):
    return fixtures_dir / "watch"


def _serve(monkeypatch, module, attr, payloads):
    """Monkeypatch module.attr to return each payload in turn (bytes or a JSON-able object); records the calls."""
    calls = []
    queue = list(payloads)

    def fake(url, *a, **k):
        calls.append((url, a, k))
        p = queue.pop(0) if len(queue) > 1 else queue[0]
        return p if isinstance(p, bytes) else json.dumps(p).encode()
    monkeypatch.setattr(module, attr, fake)
    return calls


class FakeSession:
    """Stands in for pacing.Session: answers GETs and POSTs from queues keyed by a URL substring."""

    def __init__(self, routes: dict[str, list], headers: dict | None = None):
        self.routes, self.last_headers, self.calls = routes, headers or {}, []

    def _answer(self, url):
        for key, queue in self.routes.items():
            if key in url:
                p = queue.pop(0) if len(queue) > 1 else queue[0]
                return p if isinstance(p, bytes) else json.dumps(p).encode()
        raise AssertionError(f"unexpected url {url}")

    def get(self, url, **k):
        self.calls.append(("GET", url, k))
        return self._answer(url)

    def post_json(self, url, body, **k):
        self.calls.append(("POST", url, body, k))
        return self._answer(url)


def _check_common(items: list[Listing]):
    for it in items:
        assert it.title and it.url.startswith("https://") and it.source.startswith("watch:")
        assert it.source_id and it.active is True and it.category


# ----------------------------------------------------------------------------- platform readers

def test_smartrecruiters_list_and_text(monkeypatch, wfx):
    calls = _serve(monkeypatch, smartrecruiters, "_http_get", [json.loads((wfx / "smartrecruiters_postings.json").read_text("utf-8"))])
    items = smartrecruiters.list_jobs("LinkedIn3")
    _check_common(items)
    assert "q=intern" in calls[0][0] and "/companies/LinkedIn3/postings" in calls[0][0]
    it = next(i for i in items if "Intern" in i.title)
    assert it.url == f"https://jobs.smartrecruiters.com/LinkedIn3/{it.source_id}"
    assert it.ats == "smartrecruiters" and it.ats_id == f"LinkedIn3:{it.source_id}"
    assert it.date_posted[:4] == "2026" and it.locations and it.company == "LinkedIn"
    detail = json.loads((wfx / "smartrecruiters_posting.json").read_text("utf-8"))
    _serve(monkeypatch, smartrecruiters, "_http_get", [detail])
    text = smartrecruiters.get_job_text("LinkedIn3", "744000166069249")
    assert text and "<" not in text and len(text) > 200


def test_oracle_hcm_list_and_text(monkeypatch, wfx):
    calls = _serve(monkeypatch, oracle_hcm, "_http_get", [json.loads((wfx / "oracle_hcm_reqs.json").read_text("utf-8"))])
    items = oracle_hcm.list_jobs("jpmc.fa.oraclecloud.com", "CX_1001", max_pages=1)
    _check_common(items)
    assert "siteNumber=CX_1001" in calls[0][0] and "POSTING_DATES_DESC" in calls[0][0]
    assert 'keyword=%22internship%22' in calls[0][0] and "keyword" not in calls[1][0]   # then the newest of all
    assert len(items) == len({i.source_id for i in items})                              # both passes, one row each
    it = items[0]
    assert it.url == f"https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/{it.source_id}"
    assert it.ats == "oracle_hcm" and it.ats_id == f"jpmc:{it.source_id}" and len(it.date_posted) == 10
    assert detect_ats(it.url) == ("oracle_hcm", {"host": "jpmc.fa.oraclecloud.com", "site": "CX_1001",
                                                 "job_id": it.source_id})
    _serve(monkeypatch, oracle_hcm, "_http_get", [json.loads((wfx / "oracle_hcm_detail.json").read_text("utf-8"))])
    text = oracle_hcm.get_job_text("jpmc.fa.oraclecloud.com", "CX_1001", "210815383")
    assert text and "Early Careers" in text and "<p>" not in text


def test_eightfold_pcsx_with_session_and_domain_from_page(monkeypatch, wfx):
    s = FakeSession({"/careers?": [b'<html><script>var u="/api/apply?domain=qualcomm.com&x=1"</script></html>'],
                     "/api/pcsx/search": [json.loads((wfx / "eightfold_pcsx.json").read_text("utf-8"))]})
    monkeypatch.setattr(eightfold, "_new_session", lambda: s)
    items = eightfold.list_jobs("qualcomm.eightfold.ai", None, max_pages=1)
    _check_common(items)
    assert s.calls[0][1].startswith("https://qualcomm.eightfold.ai/careers?")   # page first: session cookies
    assert "domain=qualcomm.com" in s.calls[1][1]
    it = items[0]
    assert it.url == f"https://qualcomm.eightfold.ai/careers/job/{it.source_id}" and it.ats == "eightfold"
    assert len(it.date_posted) == 10 and it.locations
    # a custom host (Microsoft) is not named "eightfold": Smart Apply's detect_ats does not call it that either
    s2 = FakeSession({"/careers?": [b"<html></html>"], "/api/pcsx/search": [json.loads((wfx / "eightfold_pcsx.json").read_text("utf-8"))]})
    monkeypatch.setattr(eightfold, "_new_session", lambda: s2)
    ms = eightfold.list_jobs("apply.careers.microsoft.com", "microsoft.com", max_pages=1)
    assert ms[0].ats is None and ms[0].url.startswith("https://apply.careers.microsoft.com/careers/job/")
    with pytest.raises(ValueError):
        monkeypatch.setattr(eightfold, "_new_session", lambda: FakeSession({"/careers?": [b"<html></html>"]}))
        eightfold.list_jobs("nodomain.eightfold.ai", None)


def test_jibe_sig(monkeypatch, wfx):
    _serve(monkeypatch, jibe, "_http_get", [json.loads((wfx / "jibe_jobs.json").read_text("utf-8"))])
    items = jibe.list_jobs("careers.sig.com", max_pages=1)
    _check_common(items)
    it = items[0]
    assert it.url == f"https://careers.sig.com/jobs/{it.source_id}?icims=1&lang=en-us"
    assert it.jd_text and it.date_posted == "2026-11-30" and "Pennsylvania" in it.locations[0]
    assert detect_ats("https://careers.amd.com/jobs/102333?icims=1&lang=en-us") == \
        ("jibe", {"host": "careers.amd.com", "job_id": "102333"})


def test_rippling(monkeypatch, wfx):
    _serve(monkeypatch, rippling, "_http_get", [json.loads((wfx / "rippling_jobs.json").read_text("utf-8"))])
    items = rippling.list_jobs("rippling")
    _check_common(items)
    it = next(i for i in items if "Intern" in i.title)
    assert it.url == f"https://ats.rippling.com/rippling/jobs/{it.source_id}" and it.ats == "rippling"
    assert detect_ats(it.url)[0] == "rippling"


def test_radancy_intuit(monkeypatch, wfx):
    _serve(monkeypatch, radancy, "_http_get", [json.loads((wfx / "radancy_results.json").read_text("utf-8"))])
    items = radancy.list_jobs("jobs.intuit.com", max_pages=1)
    _check_common(items)
    assert items[0].title == "Summer 2027: Design Technologist Intern"
    assert items[0].url == "https://jobs.intuit.com/job/mountain-view/summer-2027-design-technologist-intern/27595/104608918912"
    assert items[0].locations == ["Mountain View, California"]


# ----------------------------------------------------------------------------- single-company readers

def test_google_embedded_json(monkeypatch, wfx):
    calls = _serve(monkeypatch, google, "_http_get", [(wfx / "google_results.html").read_bytes()])
    items = google.list_jobs(search_text="intern")
    _check_common(items)
    assert len(calls) == 1 and "target_level=INTERN_AND_APPRENTICE" in calls[0][0] and "q=" not in calls[0][0]
    it = items[0]
    assert it.url == f"https://www.google.com/about/careers/applications/jobs/results/{it.source_id}"
    assert it.title == "Business Data Scientist Intern, PhD, Summer 2027" and it.date_posted == "2026-09-14"
    assert "Mountain View, CA, USA" in it.locations and it.jd_text and "<li>" not in it.jd_text
    # the same job seen through Simplify keeps one row (same canonical key)
    assert canonical_key(it.url) == canonical_key(
        "https://www.google.com/about/careers/applications/jobs/results/134577198026629830")
    with pytest.raises(ValueError):
        google.parse_results("<html>no data</html>")


def test_apple_csrf_then_search(monkeypatch, wfx):
    s = FakeSession({"CSRFToken": [b""], "/api/v1/search": [json.loads((wfx / "apple_search.json").read_text("utf-8"))]},
                    headers={"x-apple-csrf-token": "tok123"})
    monkeypatch.setattr(apple, "_new_session", lambda: s)
    items = apple.list_jobs(max_pages=1)
    _check_common(items)
    post = s.calls[1]
    assert post[0] == "POST" and post[3]["headers"]["x-apple-csrf-token"] == "tok123"
    assert post[2]["query"] == "internship" and post[2]["sort"] == "newest" and post[2]["format"]
    it = items[0]
    assert it.url == f"https://jobs.apple.com/en-us/details/{it.source_id}" and "-" not in it.source_id
    assert it.date_posted == "2026-12-15" and it.locations == ["Austin, United States of America"]


def test_amazon(monkeypatch, wfx):
    calls = _serve(monkeypatch, amazon, "_http_get", [json.loads((wfx / "amazon_search.json").read_text("utf-8"))])
    items = amazon.list_jobs()
    _check_common(items)
    assert "base_query=intern" in calls[0][0] and "country=USA" in calls[0][0]
    it = items[0]
    assert it.url.startswith("https://www.amazon.jobs/en/jobs/") and it.date_posted == "2026-12-14"
    assert "Basic qualifications" in (it.jd_text or "")
    assert canonical_key(it.url) == canonical_key("https://amazon.jobs" + it.url[len("https://www.amazon.jobs"):])


def test_tiktok_dates_from_id(monkeypatch, wfx):
    calls = []

    def fake(url, body, **k):
        calls.append(body)
        return (wfx / "tiktok_posts.json").read_bytes()
    monkeypatch.setattr(tiktok, "_http_post_json", fake)
    items = tiktok.list_jobs(search_text="intern")
    _check_common(items)
    assert calls[0]["recruitment_id_list"] == ["202"] and calls[0]["keyword"] == ""
    assert tiktok.id_date("7717552744619428101") == "2026-12-10"  # created 06:06 UTC; the lists dated it a day later
    it = items[0]
    assert it.url == f"https://lifeattiktok.com/search/{it.source_id}" and it.date_posted == tiktok.id_date(it.source_id)
    assert it.locations[0].startswith("New York") and it.jd_text


def test_atlassian(monkeypatch, wfx):
    _serve(monkeypatch, atlassian, "_http_get", [json.loads((wfx / "atlassian_listings.json").read_text("utf-8"))])
    items = atlassian.list_jobs()
    _check_common(items)
    assert all(".icims.com/jobs/" in i.url and "mode=apply" not in i.url for i in items)
    assert all(i.date_posted == "" for i in items)  # only an update date exists: first poll seeds quietly


def test_goldman_titles_read_as_internships(monkeypatch, wfx):
    calls = []

    def fake(url, body, **k):
        calls.append(body)
        return (wfx / "goldman_roles.json").read_bytes()
    monkeypatch.setattr(goldman, "_http_post_json", fake)
    items = goldman.list_jobs(search_text="intern")
    _check_common(items)
    v = calls[0]["variables"]["searchQueryInput"]
    assert v["experiences"] == ["CAMPUS"] and v["sort"]["sortStrategy"] == "POSTED_DATE" and v["searchTerm"] == ""
    summer = [i for i in items if "Summer Analyst" in i.title]
    assert summer and all(i.title.startswith("Summer Analyst Intern - ") and "(Summer 20" in i.title for i in summer)
    assert summer[0].url == f"https://higher.gs.com/roles/{summer[0].source_id.split('_')[0]}?type=students"
    assert goldman.title_of({"jobTitle": "2027 | Americas | Bellevue | Engineering | Summer Analyst",
                             "corporateTitle": "Summer Analyst"}) == "Summer Analyst Intern - Engineering (Summer 2027)"
    assert goldman.title_of({"jobTitle": "2027 | EMEA | London | Engineering | Apprentice Programme",
                             "corporateTitle": "Analyst"}) == "Analyst - Engineering (2027)"


# ----------------------------------------------------------------------------- wiring

def test_detect_ats_new_kinds_keep_old_keys():
    assert detect_ats("https://jobs.smartrecruiters.com/ServiceNow/744000162827365-software-engineer-intern") == \
        ("smartrecruiters", {"company": "ServiceNow", "posting_id": "744000162827365"})
    k, p = detect_ats("https://apply.careers.microsoft.com/careers/job/1970393557138196")
    assert k == "eightfold" and p["host"] == "apply.careers.microsoft.com" and p["job_id"] == "1970393557138196"
    assert detect_ats("https://iaziqy.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/304983")[1]["site"] == "CX_1"
    # no new canonical form: rows already in the DB keep matching by their normalized URL
    u = "https://jobs.smartrecruiters.com/ServiceNow/744000162827365"
    assert canonical_key(u) == "jobs.smartrecruiters.com/ServiceNow/744000162827365"
    assert detect_ats("https://www.tesla.com/careers/search/job/291817") == (None, {})


def test_poll_entry_dispatches_new_readers(monkeypatch, cfg, conn):
    wid = dbmod.watchlist_insert(conn, company="JP Morgan Chase", ats="oracle_hcm", host="jpmc.fa.oraclecloud.com",
                                 site="CX_1001", added_by="survey", poll_minutes=15)
    seen = {}

    def fake(entry):
        seen["entry"] = entry
        return [Listing(source="watch:oracle_hcm:jpmc", company="jpmc", title="Software Engineer Program Intern",
                        url="https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/1",
                        source_id="1"),
                Listing(source="watch:oracle_hcm:jpmc", company="jpmc", title="Client Service Analyst",
                        url="https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/2",
                        source_id="2")]
    monkeypatch.setitem(watch_readers.READERS, "oracle_hcm", fake)
    items = wl.poll_entry(conn, cfg, dbmod.watchlist_by_id(conn, wid))
    assert seen["entry"].site == "CX_1001"
    assert [i.title for i in items] == ["Software Engineer Program Intern"]      # title filter still applies
    assert items[0].company == "JP Morgan Chase" and items[0].source == "watch:JP Morgan Chase"
    assert "oracle_hcm" in wl.API_ATS and "google" in wl.API_ATS and "workday" not in wl.API_ATS


def test_auto_add_new_platform_and_skip_unwatchable(cfg, conn):
    job = SimpleNamespace(company="ServiceNow", url="https://jobs.smartrecruiters.com/ServiceNow/744000162827365")
    e = wl.auto_add_from_url(conn, cfg, job)
    assert e and e.ats == "smartrecruiters" and e.board == "ServiceNow"
    assert wl.auto_add_from_url(conn, cfg, job).id == e.id
    o = wl.auto_add_from_url(conn, cfg, SimpleNamespace(
        company="Uber", url="https://iaziqy.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/304983"))
    assert (o.ats, o.host, o.site) == ("oracle_hcm", "iaziqy.fa.ocs.oraclecloud.com", "CX_1")
    # an Oracle link with no site number cannot be polled: no row
    assert wl.auto_add_from_url(conn, cfg, SimpleNamespace(
        company="X", url="https://abc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/job/1")) is None


def test_jd_fetch_uses_new_platform_apis(monkeypatch, cfg, wfx):
    detail = (wfx / "oracle_hcm_detail.json").read_bytes()
    monkeypatch.setattr(oracle_hcm, "_http_get", lambda url, **k: detail)
    job = SimpleNamespace(company="JPMorgan", url="https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210815383")
    r = jdmod.fetch_jd(job, cfg, allow_browser=False)
    assert r.ok and r.source == "oracle_hcm_api" and "Early Careers" in r.text


def test_pacing_spaces_calls_to_one_host(monkeypatch):
    slept = []
    monkeypatch.setattr(pacing, "_sleep", lambda s: slept.append(s))
    monkeypatch.setattr(pacing, "_last", {})
    pacing.wait_turn("https://a.example/x", 2.0)
    pacing.wait_turn("https://b.example/x", 2.0)
    assert slept == []
    pacing.wait_turn("https://a.example/y", 2.0)
    assert len(slept) == 1 and 0 < slept[0] <= 2.0


# ----------------------------------------------------------------------------- survey

def test_aliases():
    assert watch_survey.is_alias("Palantir Technologies", "Palantir")
    assert watch_survey.is_alias("Tower Research", "Tower Research Capital")
    assert watch_survey.is_alias("Qube Research and Technologies", "Qube Research & Technologies")
    assert watch_survey.is_alias("Initech", "Initech Global")
    assert not watch_survey.is_alias("Uber", "Uber Freight")
    assert not watch_survey.is_alias("Meta", "Metalenz")


def test_survey_offline_classification(cfg, conn):
    rows = [("Jane Street", 99, "S"), ("Citadel", 98, "S"), ("Palantir Technologies", 85, "A"), ("LinkedIn", 88, "A"),
            ("Google", 97, "S"), ("Acme", 80, "A"), ("Lowco", 40, "C")]
    for name, score, tier in rows:
        conn.execute("INSERT INTO company_scores(company, score, tier, reason, scored_at) VALUES(?,?,?,?,?)",
                     (name, score, tier, "", "2026-12-15T00:00:00+00:00"))
    dbmod.watchlist_insert(conn, company="Palantir", ats="lever", board="palantir", added_by="auto")
    dbmod.watchlist_insert(conn, company="Acme", ats="greenhouse", board="acme", added_by="auto")
    urls = {"Jane Street": "https://job-boards.greenhouse.io/janestreet/jobs/8498547002",
            "Citadel": "https://www.citadel.com/careers/details/software-engineer-intern-us/",
            "LinkedIn": "https://jobs.smartrecruiters.com/LinkedIn3/744000166069249",
            "Lowco": "https://job-boards.greenhouse.io/lowco/jobs/1"}
    for i, (co, u) in enumerate(urls.items()):
        conn.execute("INSERT INTO jobs(key, url, company, title, fuzzy_key, first_seen, last_seen, state_updated_at) "
                     "VALUES(?,?,?,?,?,?,?,?)", (f"k{i}", u, co, "Intern", f"f{i}", "2026-12-01", "2026-12-01", "2026-12-01"))
    out = {r.company: r for r in watch_survey.run(conn, cfg, network=False)}
    assert set(out) == {"Jane Street", "Citadel", "Palantir Technologies", "LinkedIn", "Google"}   # Acme watched, Lowco C
    assert (out["Jane Street"].kind, out["Jane Street"].cols) == ("greenhouse", {"board": "janestreet"})
    assert out["Citadel"].status == "blocked" and "Cloudflare" in out["Citadel"].note
    assert out["Palantir Technologies"].status == "watched"
    assert out["LinkedIn"].kind == "smartrecruiters" and out["LinkedIn"].cols == {"board": "LinkedIn3"}
    assert out["Google"].kind == "google"
    md = watch_survey.report(list(out.values()))
    assert "| Citadel | S |" in md and "—" not in md
    for r in out.values():
        if r.status == "candidate":
            r.status = "watchable"
    added = watch_survey.apply(conn, list(out.values()))
    assert ("Google", "google") in added and ("LinkedIn", "smartrecruiters") in added
    g = dbmod.watchlist_find(conn, "google", None, None, None, None)
    assert g.company == "Google" and g.added_by == "survey" and g.poll_minutes == 15
    assert watch_survey.apply(conn, list(out.values())) == []      # idempotent


def test_sniff_careers_page():
    assert watch_survey.sniff('<iframe src="https://boards.greenhouse.io/embed/job_board?for=acme"></iframe>') == \
        ("greenhouse", {"board": "acme"})
    assert watch_survey.sniff('<a href="https://jobs.ashbyhq.com/etched">') == ("ashby", {"board": "etched"})
    assert watch_survey.sniff("<html>nothing</html>") is None
