"""2026-12-15 (Alex, approved plan items 3.5 and 4.3): company names fold to one score row; unscored companies are
queued for scoring; the big D names are rescored; software titles beat the list's category; AI/cyber title words;
"Full-time Internship" and an in-progress degree pass."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import db as dbmod
from pipeline import rank
from pipeline.company_names import ALIASES, company_key, fold
from pipeline.models import JobState, Listing
from pipeline.screen import screen_metadata
from pipeline.sources.base import normalize_category, title_category
from pipeline.util import now_iso

ROOT = Path(__file__).resolve().parents[1]


# ----------------------------------------------------------------------------- names

@pytest.mark.parametrize("a,b", [
    ("KLA", "KLA Corporation"), ("KLA", "KLA-Tencor"), ("HP", "HP Inc."), ("HP", "Hewlett Packard (HP)"),
    ("HP", "Hewlett-Packard"), ("Palantir", "Palantir Technologies"), ("Johnson & Johnson", "J&J"),
    ("Johnson & Johnson", "Johnson and Johnson"), ("Cigna", "Cigna Group"), ("Centene", "Centene Corporation"),
    ("Docusign", "DocuSign, Inc."), ("Initech Global Corporation", "Initech"), ("D. E. Shaw & Co.", "DE Shaw"),
    ("Qube Research & Technologies", "Qube Research and Technologies"), ("Emerson", "Emerson Electric Co."),
    ("JPMorgan Chase & Co.", "JP Morgan"), ("Procter & Gamble (P&G)", "P&G"), ("Nestlé", "Nestle"),
])
def test_same_company_same_key(a, b):
    assert company_key(a) == company_key(b)


@pytest.mark.parametrize("a,b", [
    ("HP", "Hewlett Packard Enterprise"), ("Emerson Electric", "Emerson Collective"),
    ("Johnson & Johnson", "Johnson Controls"), ("GM Financial", "General Motors"), ("Citadel", "Citadel Securities"),
    ("Group", "Inc"),
])
def test_different_companies_stay_apart(a, b):
    assert company_key(a) != company_key(b)


def test_fold_keeps_a_one_word_name():
    assert fold("Group") == "group" and fold("The") == "the" and fold("") == ""
    assert all(company_key(v) == v for v in ALIASES.values())          # every alias target is its own key


def test_smart_apply_has_the_same_name_rules():
    sa = ROOT.parent / "Smart Apply" / "smartapply" / "company_names.py"
    if not sa.exists():
        pytest.skip("Smart Apply is not next to this project")
    mine = (ROOT / "pipeline" / "company_names.py").read_text(encoding="utf-8").replace("\r\n", "\n")
    assert sa.read_text(encoding="utf-8").replace("\r\n", "\n") == mine


def _score(conn, company, score, tier):
    conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, scored_at) VALUES (?,?,?,?)",
                 (company, score, tier, now_iso()))


def test_tier_lookup_uses_any_spelling_and_the_best_row(cfg, conn):
    _score(conn, "KLA", 55, "C")
    _score(conn, "KLA Corporation", 55, "B")
    _score(conn, "Palantir Technologies", 85, "A")
    for name in ("KLA", "KLA Corp.", "KLA Corporation"):
        assert rank.company_tier(conn, cfg, name) == "B"
    assert rank.company_tier(conn, cfg, "Palantir") == "A" and rank.get_score(conn, "Palantir") == 85
    assert rank.company_tier(conn, cfg, "Unknown Startup") == "C"            # unscored: default stays C
    assert rank.unscored(conn, ["KLA Inc", "Palantir", "Unknown Startup", "Unknown Startup, Inc."]) == ["Unknown Startup"]
    _score(conn, "KLA", 80, "A")                                             # the index follows table changes
    assert rank.company_tier(conn, cfg, "KLA Corporation") == "A"


def _job(conn, company, state, flags=None, n=[0]):
    n[0] += 1
    url = f"https://example.com/q{n[0]}"
    jid = dbmod.insert_job(conn, Listing(source="s", company=company, title="SWE Intern", url=url), url, f"q{n[0]}")
    dbmod.update_job(conn, jid, state=state, flags=flags or [])
    return jid


def test_scoring_queue_takes_every_unscored_company_past_the_screen(cfg, conn, monkeypatch):
    _score(conn, "Scored Co", 60, "B")
    _job(conn, "Seed Co", JobState.NEW, ["seed"])
    _job(conn, "Pinged Co", JobState.PINGED)
    _job(conn, "Scored Co, Inc.", JobState.PINGED)
    _job(conn, "Out Co", JobState.SCREENED_OUT)
    assert sorted(rank.scoring_queue(conn)) == ["Pinged Co", "Seed Co"]
    asked = []

    def fake_ask(cfg_, names, model):
        asked.append(list(names))
        return {n: {"score": 70, "tier": "B", "reason": "test"} for n in names}
    monkeypatch.setattr(rank, "_ask", fake_ask)
    assert rank.ensure_scores(conn, cfg, rank.scoring_queue(conn)) == 2
    assert rank.scoring_queue(conn) == [] and rank.company_tier(conn, cfg, "Seed Co") == "B"


def test_rescore_big_names_with_a_floor(cfg, conn):
    _score(conn, "Johnson & Johnson", 38, "D")
    _score(conn, "Leidos", 32, "D")
    seen = []

    def fake_ask(cfg_, names, model):
        seen.extend(names)
        return {"Johnson & Johnson": {"score": 62, "tier": "B", "reason": "big medtech"},
                "Leidos": {"score": 33, "tier": "D", "reason": "defense IT"}}
    rows = rank.rescore(conn, cfg, ["J&J", "Leidos"], floor="C", apply=False, ask=fake_ask)
    assert seen == ["Johnson & Johnson", "Leidos"]                        # stored spellings are rescored
    assert rank.company_tier(conn, cfg, "Leidos") == "D"                  # dry run wrote nothing
    by = {r["company"]: r for r in rows}
    assert by["Johnson & Johnson"]["new"] == (62, "B") and by["Leidos"]["new"] == (35, "C")
    rank.rescore(conn, cfg, ["J&J", "Leidos"], floor="C", apply=True, ask=fake_ask)
    assert rank.company_tier(conn, cfg, "Johnson & Johnson") == "B" and rank.company_tier(conn, cfg, "Leidos") == "C"
    assert set(rank.RESCORE_BIG_NAMES) >= {"Johnson & Johnson", "Leidos", "Elevance Health"}


# ----------------------------------------------------------------------------- screening

def J(**kw):
    base = dict(sponsorship="", terms=["Summer 2027"], title="Software Engineer Intern", category="Software",
                degrees=["Bachelor's"], locations=["Chicago, IL"])
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("cat,title,verdict", [
    ("Hardware", "Software Engineer Intern", "pass"), ("Other", "Deep Learning Intern", "pass"),
    ("Other", "NLP Research Intern", "pass"), ("Other", "LLM Inference Intern", "pass"),
    ("Hardware", "Cybersecurity Intern", "pass"), ("Other", "Cyber Operations Intern", "pass"),
    ("Other", "AI/ML Intern", "pass"), ("Other", "Computer Vision Intern", "pass"),
    ("Hardware", "AI Hardware Engineering Intern", "screen_out"), ("Product", "AI Product Manager Intern", "screen_out"),
    ("Business", "Software Sales Intern", "screen_out"), ("Other", "Mechanical Engineering Intern", "screen_out"),
    ("Hardware", "FPGA Design Intern", "screen_out"), ("Hardware", "Optical Sensing Hardware Developer Co-op", "screen_out"),
    ("Hardware", "Hardware Security Engineering Intern", "screen_out"), ("Product", "Software Product Intern", "screen_out"),
    ("Other", "E-Risk Cyber Underwriting Intern", "screen_out"), ("Hardware", "Hardware/Software Test Engineer Intern", "pass"),
    ("Hardware", "Embedded Software Engineer Intern", "pass"),
])
def test_title_beats_list_category(cfg, cat, title, verdict):
    assert screen_metadata(J(category=cat, title=title), cfg).verdict == verdict


@pytest.mark.parametrize("cat,title,expect", [
    ("Hardware", "Software Engineer Intern", "Software"), ("", "Deep Learning Intern", "AI/ML/Data"),
    ("", "NLP Intern", "AI/ML/Data"), ("", "LLM Agents Intern", "AI/ML/Data"), ("", "Cyber Intern", "Software"),
    ("Data Science, AI & Machine Learning", "Software Engineer Intern", "AI/ML/Data"), ("Quant", "Software Intern", "Quant"),
    ("", "Firmware Intern", "Hardware"), ("", "Marketing Analytics Intern", "Business"),
    ("Product Management", "Product Manager Intern", "Product"),
])
def test_normalize_category(cat, title, expect):
    assert normalize_category(cat, title) == expect
    assert title_category("Account Executive Intern") is None


@pytest.mark.parametrize("title,verdict", [
    ("Software Engineering Intern - Full-time Internship - Jan - June 2027", "pass"),
    ("Summer Intern, Software Engineer (Full-Time)", "pass"),
    ("Full-time Software Engineering Co-op", "pass"),
    ("OCI Intern Conversion - Undergrad Software Engineer Full-Time", "screen_out"),
    ("Full-Time Software Engineer", "screen_out"),
    ("Software Engineer, New Grad", "screen_out"),
])
def test_full_time_internship_is_an_internship(cfg, title, verdict):
    assert screen_metadata(J(title=title, terms=["Spring 2027"]), cfg).verdict == verdict


@pytest.mark.parametrize("deg,verdict", [(["Incomplete"], "pass"), (["Bachelor's", "Incomplete"], "pass"),
                                         (["Degree in progress"], "pass"), (["PhD"], "screen_out"),
                                         (["Master's"], "screen_out")])
def test_in_progress_degree_passes(cfg, deg, verdict):
    assert screen_metadata(J(degrees=deg), cfg).verdict == verdict


def test_rescreen_moves_wrongly_screened_jobs_back(cfg, conn, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone
    from pipeline import __main__ as cli
    monkeypatch.setattr(cli, "_cfg", lambda args: cfg)
    now = datetime.now(timezone.utc)

    def screened(title, category, reason, age_days, degrees=None, n=[0]):
        n[0] += 1
        url = f"https://example.com/r{n[0]}"
        jid = dbmod.insert_job(conn, Listing(source="s", company=f"R Co {n[0]}", title=title, url=url, category=category,
                                             locations=["Austin, TX"], terms=["Summer 2027"],
                                             degrees=degrees or ["Bachelor's"]), url, f"r{n[0]}")
        dbmod.update_job(conn, jid, state=JobState.SCREENED_OUT, screen_reason=reason,
                         first_seen=(now - timedelta(days=age_days)).isoformat())
        return jid
    fresh_one = screened("Software Engineer Intern", "Hardware", "category:Hardware", 2)
    older = screened("Deep Learning Intern", "Other", "category:Other", 12)
    deg = screened("Software Engineer Intern", "Software", "degree_mismatch:['incomplete']", 5, ["Incomplete"])
    too_old = screened("Software Engineer Intern", "Hardware", "category:Hardware", 45)
    still_out = screened("Mechanical Design Intern", "Engineering (other)", "category:Engineering (other)", 3)
    args = SimpleNamespace(days=30, apply=False)
    assert cli.cmd_rescreen(args) == 0
    assert dbmod.job_by_id(conn, fresh_one).state == JobState.SCREENED_OUT          # dry run
    args.apply = True
    cli.cmd_rescreen(args)
    st = lambda j: dbmod.job_by_id(conn, j)
    assert st(fresh_one).state == st(older).state == st(deg).state == JobState.NEW
    assert "ping_deferred" in st(fresh_one).flags and st(fresh_one).category == "Software"
    assert "rescreened" in st(older).flags and st(older).category == "AI/ML/Data"
    assert st(too_old).state == st(still_out).state == JobState.SCREENED_OUT
