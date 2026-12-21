"""Initech referral rule (Alex, 2026-11-20): every Initech job goes to his do-it-yourself pile, never a fill."""
import sqlite3

from smartapply import intake


def test_initech_names_and_links_are_referrals():
    for company in ("Initech", "Initech Global", "Initech Global Corporation"):
        assert intake.referral_reason(company)
    assert intake.referral_reason("ESPN", "https://jobs.initechcareers.com/job/123")


def test_other_companies_are_not_referrals():
    for company in ("Discover", "Netflix", "Blizzard Entertainment", ""):
        assert intake.referral_reason(company, "https://boards.greenhouse.io/x") is None


def test_referral_company_is_tier_s_whatever_its_score():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE company_scores (company TEXT, score INT, tier TEXT)")
    c.execute("INSERT INTO company_scores VALUES ('Initech Global', 58, 'C')")
    assert intake.job_tier(c, "Initech Global", 58) == "S"
    c.execute("INSERT INTO company_scores VALUES ('Acme', 58, 'C')")
    assert intake.job_tier(c, "Acme", 58) == "C"
