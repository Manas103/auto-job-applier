"""Company name keys for the company_scores lookup (Alex, 2026-12-15).

The same company reaches us under several names ("KLA" / "KLA Corporation", "HP" / "HP Inc." / "Hewlett Packard (HP)",
"Palantir" / "Palantir Technologies"), and an exact lookup gave each spelling its own score and tier, or none at all
(an unscored name defaults to C). `company_key` folds legal suffixes, punctuation, case, a leading "The" and
parentheticals, then maps known aliases to one key.

Smart Apply keeps an identical copy of this file (smartapply/company_names.py); a test in each project checks that
the two match. Edit both together.
"""

from __future__ import annotations

import re
import unicodedata

# Trailing words that only say what kind of legal entity it is. Stripped from the end, repeatedly, while at least one
# word is left ("Group" alone stays "group").
SUFFIXES = frozenset({
    "inc", "incorporated", "corp", "corporation", "co", "company", "llc", "ltd", "limited", "plc", "lp", "llp",
    "technologies", "holdings", "holding", "group", "gmbh", "ag", "sa", "nv", "bv", "and",
})

# Folded name -> the key its company is scored under. Only names that are the same employer; "Hewlett Packard
# Enterprise" (HPE) is a different company from HP Inc.
ALIASES = {
    "hewlett packard": "hp",
    "kla tencor": "kla",
    "j and j": "johnson and johnson",
    "jnj": "johnson and johnson",
    "johnson and johnson services": "johnson and johnson",
    "johnson and johnson innovative medicine": "johnson and johnson",
    "johnson and johnson medtech": "johnson and johnson",
    "emerson": "emerson electric",
    "westinghouse electric": "westinghouse",
    "elevance": "elevance health",
    "anthem": "elevance health",
    "meta platforms": "meta",
    "facebook": "meta",
    "alphabet": "google",
    "amazon com": "amazon",
    "amazon web services": "amazon",
    "aws": "amazon",
    "jp morgan": "jpmorgan chase",
    "j p morgan": "jpmorgan chase",
    "jpmorgan": "jpmorgan chase",
    "jp morgan chase": "jpmorgan chase",
    "jpmorganchase": "jpmorgan chase",
    "international business machines": "ibm",
    "d e shaw": "de shaw",
    "two sigma investments": "two sigma",
    "rtx": "raytheon",
    "pwc": "pricewaterhousecoopers",
    "p and g": "procter and gamble",
    "general motors": "gm",
    "susquehanna international": "susquehanna",
    "lockheed": "lockheed martin",
    "northrop": "northrop grumman",
    "booz allen": "booz allen hamilton",
    "capital one financial": "capital one",
    "initech": "initech global",
}


def fold(name: str | None) -> str:
    """Lower case ASCII words: accents dropped, "&" read as "and", parentheticals and punctuation removed, a leading
    "The" and trailing legal suffixes stripped."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii").lower()
    s = re.sub(r"\([^)]*\)", " ", s).replace("&", " and ")
    words = re.sub(r"[^a-z0-9]+", " ", s).split()
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in SUFFIXES:
        words = words[:-1]
    return " ".join(words)


def company_key(name: str | None) -> str:
    """The key a company is scored under: its folded name, through ALIASES."""
    k = fold(name)
    return ALIASES.get(k, k)
