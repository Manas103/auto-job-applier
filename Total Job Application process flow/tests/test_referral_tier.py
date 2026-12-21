"""Initech referral (Alex, 2026-11-20): every Initech company is tier S, so its jobs run the full lane."""
import sqlite3

from pipeline.config import DEFAULTS
from pipeline.rank import company_tier, is_referral_company


class _Cfg(dict):
    def get(self, k, d=None):
        return DEFAULTS.get(k, d)


def test_initech_companies_are_tier_s_and_others_are_not():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE company_scores (company TEXT, score INT, tier TEXT)")
    c.executemany("INSERT INTO company_scores VALUES (?,?,?)",
                  [("Initech Global", 58, "C"), ("Initech Global Corporation", 58, "B"), ("Acme", 58, "C")])
    for name in ("Initech Global", "Initech Global Corporation", "Initech"):
        assert is_referral_company(name)
        assert company_tier(c, _Cfg(), name) == "S"
    assert company_tier(c, _Cfg(), "Acme") == "C"
    assert not is_referral_company("Discover Financial")
