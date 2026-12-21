"""Company ranking for work-queue order (Alex, 2026-10-03): the best companies for a software internship get
their resumes built first, the weakest last.

Each company gets one 0-100 score, cached in `company_scores`. Scores come from one batched `claude -p` call per
group of unscored companies (a few cents), made when the collector pings a job, so a score already exists by the
time Alex clicks Yes. An unscored company falls back to DEFAULT_SCORE so it is never starved or skipped.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
import sys

from .company_names import company_key
from .config import Config
from .util import now_iso

log = logging.getLogger("pipeline.rank")

DEFAULT_SCORE = 50
BATCH = 25

PROMPT = """You rank companies by how good a SOFTWARE ENGINEERING INTERNSHIP there is for a strong U.S. computer
science undergraduate (green-card holder, graduating May 2028) whose goal is the best possible new-grad software
career. Weigh, in roughly this order: engineering bar and caliber of the people they would work with; how much the
name on a resume opens doors afterward; intern pay; quality of the intern program and mentorship; real return-offer
value. A top quant/trading firm or frontier AI lab is near 100; FAANG-level big tech about 85-95; strong well-known
tech, fintech and unicorns about 65-85; large non-tech enterprises with real software teams about 40-65; small or
little-known companies, government contractors with routine IT work, and non-software roles at non-tech firms lower.
Judge the company as an employer of software interns, not its stock or consumer brand.

Answer from your own knowledge without using any tools; if a company is unfamiliar, score it conservatively
from its name and industry. Score every company below. Respond with ONLY a JSON object mapping each company name, exactly as written, to
{"score": <integer 0-100>, "tier": "S"|"A"|"B"|"C"|"D", "reason": "<under 15 words>"}.

Companies:
"""


_TIER_RANK = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
_INDEX: dict = {}


def _index(conn: sqlite3.Connection) -> dict[str, tuple[int, str, str]]:
    """company_key -> (score, tier, scored name) of the best-scored row among a company's spellings. Rebuilt when
    the table changes (row count, newest rowid, score and name sums)."""
    try:
        sig = tuple(conn.execute("SELECT COUNT(*), MAX(rowid), SUM(score), SUM(LENGTH(company)), "
                                 "SUM(LENGTH(COALESCE(tier, ''))) FROM company_scores").fetchone())
    except sqlite3.Error:
        return {}
    hit = _INDEX.get(id(conn))
    if hit is not None and hit[0] == sig:
        return hit[1]
    idx: dict[str, tuple[int, str, str]] = {}
    for company, score, tier in conn.execute("SELECT company, score, tier FROM company_scores"):
        k = company_key(company)
        if not k:
            continue
        t = str(tier or "").strip().upper()
        cand = (int(score), t, company)
        cur = idx.get(k)
        # a company's spellings share one row: the best score wins, then the better stored tier letter
        if cur is None or (cand[0], -_TIER_RANK.get(t, 9)) > (cur[0], -_TIER_RANK.get(cur[1], 9)):
            idx[k] = cand
    if len(_INDEX) > 64:
        _INDEX.clear()
    _INDEX[id(conn)] = (sig, idx)
    return idx


def score_row(conn: sqlite3.Connection, company: str | None) -> tuple[int, str] | None:
    """(score, stored tier letter) for a company under any of its spellings (company_names.company_key), or None
    when no spelling is scored. Alex 2026-12-15: an exact-name lookup left "KLA Corporation", "HP Inc." and others
    with a different tier from their other spelling, or unscored (default C)."""
    if not company:
        return None
    hit = _index(conn).get(company_key(company))
    return (hit[0], hit[1]) if hit else None


def get_score(conn: sqlite3.Connection, company: str) -> int:
    row = score_row(conn, company)
    return int(row[0]) if row else DEFAULT_SCORE


def job_priority(conn: sqlite3.Connection, job_id: int) -> int:
    row = conn.execute("SELECT company FROM jobs WHERE id=?", (job_id,)).fetchone()
    return get_score(conn, row[0]) if row and row[0] else DEFAULT_SCORE


def unscored(conn: sqlite3.Connection, companies) -> list[str]:
    out = []
    keys: set[str] = set()
    for c in sorted({c for c in companies if c}):
        k = company_key(c)
        if not k or k in keys or score_row(conn, c) is not None:
            continue
        keys.add(k)          # one spelling per company is enough
        out.append(c)
    return out


# Jobs in these states are past the screen and may be released; their companies are scored even when they were
# never pinged (seeds, deferred pings, jobs found while the scorer was capped). Alex 2026-12-15: "unscored companies
# get scored on first sight instead of defaulting to C".
_QUEUE_STATES = ("new", "pinged", "ignored", "approved", "needs_jd", "jd_ready", "tailoring", "done")


def scoring_queue(conn: sqlite3.Connection, limit: int = 100) -> list[str]:
    """Companies with an active job past the screen and no score under any spelling, newest sighting first.
    The collector scores these every cycle (`ensure_scores`) until each has a row; until then a company keeps the
    default score (C)."""
    marks = ",".join("?" * len(_QUEUE_STATES))
    rows = conn.execute(f"SELECT company, MAX(first_seen) AS seen FROM jobs WHERE active=1 AND state IN ({marks}) "
                        "AND company != '' GROUP BY company ORDER BY seen DESC", _QUEUE_STATES).fetchall()
    return unscored(conn, [r[0] for r in rows])[:max(0, int(limit))]


def _ask(cfg: Config, names: list[str], model: str) -> dict:
    # One turn, no tools: a web search on an unfamiliar company would burn the only turn and return nothing.
    cmd = [*[str(x) for x in cfg.claude.cmd], "-p", "--model", model, "--output-format", "json", "--max-turns", "1",
           "--tools", "", "--strict-mcp-config"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    proc = subprocess.run(cmd, input=PROMPT + "\n".join(f"- {n}" for n in names), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600, creationflags=flags)
    env = json.loads(proc.stdout)
    m = re.search(r"\{.*\}", env.get("result") or "", re.S)
    if not m:
        raise ValueError(f"no JSON in ranking reply (subtype={env.get('subtype')}, turns={env.get('num_turns')}): "
                         f"{(env.get('result') or '')[:200]}")
    return json.loads(m.group(0))


def ensure_scores(conn: sqlite3.Connection, cfg: Config, companies) -> int:
    """Score any companies not yet in company_scores. Returns how many were scored. Never raises."""
    todo = unscored(conn, companies)
    if not todo:
        return 0
    from . import usage
    ok, why = usage.check(cfg, conn, "light")
    if not ok:
        log.info("company scoring skipped: %s", why)
        return 0
    model = str(cfg.get("rank", {}).get("model") or "claude-sonnet-5") if hasattr(cfg, "get") else "claude-sonnet-5"
    n = 0
    for i in range(0, len(todo), BATCH):
        names = todo[i:i + BATCH]
        try:
            got = _ask(cfg, names, model)
        except Exception as e:  # noqa: BLE001
            log.warning("company scoring failed for %d companies: %s", len(names), e)
            continue
        for name in names:
            v = got.get(name)
            if not isinstance(v, dict) or not isinstance(v.get("score"), (int, float)):
                continue
            conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, reason, scored_at, model) "
                         "VALUES (?,?,?,?,?,?)", (name, max(0, min(100, int(v["score"]))), str(v.get("tier") or ""),
                                                  str(v.get("reason") or "")[:200], now_iso(), model))
            n += 1
    log.info("scored %d of %d companies", n, len(todo))
    return n


# Alex 2026-12-14: big employers the first scoring put in D (Johnson & Johnson 38, Emerson Electric 38, Leidos 32,
# Elevance Health 38, Westinghouse Electric Company 35) are rescored "to C first" before D applying starts.
RESCORE_BIG_NAMES = ("Johnson & Johnson", "Emerson Electric", "Leidos", "Elevance Health", "Westinghouse Electric Company")


def rescore(conn: sqlite3.Connection, cfg: Config, names, *, floor: str | None = None, apply: bool = False,
            ask=None) -> list[dict]:
    """Score these companies again through the same model call as `ensure_scores` (every stored spelling of each).
    `floor` (a tier letter) lifts a result below it to that tier and its cutoff score. Writes only with `apply`.
    Returns one dict per spelling: company, old (score, tier), new (score, tier), reason."""
    floor = (floor or "").strip().upper() or None
    if floor and floor not in _TIER_RANK:
        raise ValueError(f"floor must be one of S A B C D, not {floor!r}")
    spellings: list[str] = []
    for n in names:
        k = company_key(n)
        rows = [r[0] for r in conn.execute("SELECT company FROM company_scores") if company_key(r[0]) == k]
        for c in rows or [n]:
            if c not in spellings:
                spellings.append(c)
    if not spellings:
        return []
    model = str(cfg.get("rank", {}).get("model") or "claude-sonnet-5") if hasattr(cfg, "get") else "claude-sonnet-5"
    got = (ask or _ask)(cfg, spellings, model)
    cut = float(_tiers_cfg(cfg)["score_cutoffs"][floor]) if floor and floor != "D" else 0.0
    out = []
    for c in spellings:
        old = conn.execute("SELECT score, tier FROM company_scores WHERE company=?", (c,)).fetchone()
        v = got.get(c)
        if not isinstance(v, dict) or not isinstance(v.get("score"), (int, float)):
            out.append({"company": c, "old": tuple(old) if old else None, "new": None, "reason": "no answer"})
            continue
        score = max(0, min(100, int(v["score"])))
        tier = str(v.get("tier") or "").strip().upper()
        if tier not in _TIER_RANK:
            tier = tier_for_score(cfg, score)
        reason = str(v.get("reason") or "")[:180]
        if floor and _TIER_RANK[tier] > _TIER_RANK[floor]:
            tier, score = floor, max(score, int(cut))
            reason = (reason + f" (floor {floor}, Alex 2026-12-14)").strip()
        out.append({"company": c, "old": tuple(old) if old else None, "new": (score, tier), "reason": reason})
        if apply:
            conn.execute("INSERT OR REPLACE INTO company_scores(company, score, tier, reason, scored_at, model) "
                         "VALUES (?,?,?,?,?,?)", (c, score, tier, reason[:200], now_iso(), model))
    return out


# ----------------------------------------------------------------------------- tiers and lanes

def _tiers_cfg(cfg: Config):
    from .config import DEFAULTS
    t = cfg.get("tiers") if hasattr(cfg, "get") else None
    return t if t is not None else DEFAULTS["tiers"]


def tier_for_score(cfg: Config, score: int) -> str:
    cuts = _tiers_cfg(cfg)["score_cutoffs"]
    for t in ("S", "A", "B", "C"):
        if score >= float(cuts[t]):
            return t
    return "D"


# Alex, 2026-11-20: a family member works at Initech and refers him, so every Initech company ("Initech", "Initech Global",
# "Initech Global Corporation", ...) is tier S whatever its score: full lane (the most tailored resume), pinged, and
# auto-approved while fresh. Smart Apply never fills these; they go to his do-it-yourself pile
# (Smart Apply intake.referral_reason).
REFERRAL_COMPANY_RX = re.compile(r"\binitech\b", re.I)


def is_referral_company(company: str | None) -> bool:
    return bool(company and REFERRAL_COMPANY_RX.search(company))


def company_tier(conn: sqlite3.Connection, cfg: Config, company: str) -> str:
    """The stored tier when it is a real tier letter, else the score mapped through tiers.score_cutoffs. The row is
    found under any spelling of the name (`score_row`). An unscored company maps DEFAULT_SCORE (C with the default
    cutoffs). A referral company is always S."""
    if is_referral_company(company):
        return "S"
    row = score_row(conn, company)
    if row is None:
        return tier_for_score(cfg, DEFAULT_SCORE)
    tier = str(row[1] or "").strip().upper()
    return tier if tier in ("S", "A", "B", "C", "D") else tier_for_score(cfg, int(row[0]))


def job_tier(conn: sqlite3.Connection, cfg: Config, job_id: int) -> str:
    row = conn.execute("SELECT company FROM jobs WHERE id=?", (job_id,)).fetchone()
    return company_tier(conn, cfg, row[0] if row else "")


def lane_override(flags) -> str | None:
    """A `lane:<x>` flag forces a lane (set from the dashboard, e.g. Upgrade to full)."""
    for f in flags or []:
        if isinstance(f, str) and f.startswith("lane:") and f[5:] in ("full", "light", "archetype", "library"):
            return f[5:]
    return None


def job_lane(conn: sqlite3.Connection, cfg: Config, job_id: int) -> str:
    """full | light | archetype | library. With tiers disabled every job runs the full pipeline."""
    row = conn.execute("SELECT flags FROM jobs WHERE id=?", (job_id,)).fetchone()
    forced = lane_override(json.loads(row[0]) if row and row[0] else [])
    if forced:
        return forced
    t = _tiers_cfg(cfg)
    if not bool(t["enabled"]):
        return "full"
    return str(t["lanes"][job_tier(conn, cfg, job_id)])


def tier_pings(cfg: Config, tier: str) -> bool:
    t = _tiers_cfg(cfg)
    return (not bool(t["enabled"])) or bool(t["ping"].get(tier, True))
