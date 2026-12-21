"""Read the pipeline's jobs and role folders (read-only) and turn them into applications.

The pipeline DB is opened with `?mode=ro`; its own db.connect() runs DDL and must not be reused.
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from . import db
from .company_names import company_key
from .config import Config
from .log import get_logger
from .models import Application, AppState
from .util import now_iso, read_json, write_json

log = get_logger("intake")

_LOCALE_SEG = re.compile(r"^[a-z]{2}-[A-Za-z]{2}$")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


# ---------------------------------------------------------------- ATS detection (superset of pipeline/urlnorm.py)

def detect_ats(url: str) -> tuple[str | None, dict]:
    """(kind, params). Kinds: workday greenhouse lever ashby smartrecruiters oracle_hcm icims successfactors taleo
    jobvite rippling gem eightfold workable phenom linkedin, or None for an unknown career site."""
    url = (url or "").strip()
    p = urllib.parse.urlsplit(url)
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    segs = [s for s in p.path.split("/") if s]
    q = dict(urllib.parse.parse_qsl(p.query, keep_blank_values=True))

    if host in ("job-boards.greenhouse.io", "boards.greenhouse.io", "job-boards.eu.greenhouse.io", "boards.eu.greenhouse.io"):
        if len(segs) >= 3 and segs[1] == "jobs" and segs[2].isdigit():
            return "greenhouse", {"board": segs[0], "job_id": segs[2], "eu": ".eu." in host}
        if "gh_jid" in q and q["gh_jid"].isdigit():
            return "greenhouse", {"board": segs[0] if segs else None, "job_id": q["gh_jid"], "eu": ".eu." in host}
    if "gh_jid" in q and q["gh_jid"].isdigit():
        return "greenhouse", {"board": None, "job_id": q["gh_jid"], "eu": False}

    if re.fullmatch(r"jobs(\.[a-z]+)?\.lever\.co", host):
        if len(segs) >= 2 and re.fullmatch(_UUID, segs[1]):
            return "lever", {"company": segs[0], "posting_id": segs[1].lower(), "eu": host.startswith("jobs.eu.")}

    if host == "jobs.ashbyhq.com":
        if len(segs) >= 2 and re.fullmatch(_UUID, segs[1]):
            return "ashby", {"org": segs[0], "posting_id": segs[1].lower()}

    m = re.fullmatch(r"([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com", host)
    if m:
        tenant = m.group(1)
        s = list(segs)
        if s and _LOCALE_SEG.match(s[0]):
            s = s[1:]
        if len(s) >= 2 and s[1] == "job":
            tail = s[-1]
            rm = re.search(r"_([A-Za-z0-9-]+)$", tail)
            return "workday", {"host": host, "tenant": tenant, "site": s[0], "external_path": "/" + "/".join(s[1:]),
                               "req_id": rm.group(1) if rm else None}
        if s:
            return "workday", {"host": host, "tenant": tenant, "site": s[0], "external_path": None, "req_id": None}

    # Workday's other public host: wd3.myworkdaysite.com/{locale}/recruiting/{tenant}/{site}/job/... (Brevan Howard)
    if re.fullmatch(r"wd\d+\.myworkdaysite\.com", host):
        s = list(segs)
        if s and _LOCALE_SEG.match(s[0]):
            s = s[1:]
        if len(s) >= 3 and s[0] == "recruiting":
            tenant, site, rest = s[1], s[2], s[3:]
            if rest and rest[0] == "job":
                rm = re.search(r"_([A-Za-z0-9-]+)$", rest[-1])
                return "workday", {"host": host, "tenant": tenant, "site": site, "external_path": "/" + "/".join(rest),
                                   "req_id": rm.group(1) if rm else None}
            return "workday", {"host": host, "tenant": tenant, "site": site, "external_path": None, "req_id": None}

    if host == "jobs.smartrecruiters.com":
        return "smartrecruiters", {"host": host, "path": p.path}
    if host.endswith(".oraclecloud.com") and "hcmUI/CandidateExperience" in p.path:
        return "oracle_hcm", {"host": host, "path": p.path}
    if host.endswith(".icims.com"):
        return "icims", {"host": host, "path": p.path}
    if host.endswith(".successfactors.com") or host.endswith(".successfactors.eu"):
        return "successfactors", {"host": host, "path": p.path}
    if host.endswith(".taleo.net"):
        return "taleo", {"host": host, "path": p.path}
    if host == "jobs.jobvite.com":
        return "jobvite", {"host": host, "path": p.path}
    if host == "ats.rippling.com":
        return "rippling", {"host": host, "path": p.path}
    if host == "jobs.gem.com":
        return "gem", {"host": host, "path": p.path}
    if host.endswith(".eightfold.ai"):
        return "eightfold", {"host": host, "path": p.path}
    if host == "apply.workable.com":
        return "workable", {"host": host, "path": p.path}
    if host.endswith("linkedin.com"):
        return "linkedin", {"host": host, "path": p.path}
    return None, {"host": host, "path": p.path}


# ---------------------------------------------------------------- pipeline DB (read-only)

@contextmanager
def open_pipeline_db(cfg: Config) -> Iterator[sqlite3.Connection]:
    """Read-only connection to the pipeline's SQLite file; closed on exit."""
    path = cfg.pipeline_db_path
    if not path.exists():
        raise FileNotFoundError(f"pipeline DB not found: {path}")
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _when(s: str | None) -> datetime | None:
    s = (s or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10:  # a date only: count from the end of that day (errs fresh), as pipeline/fresh.py does
            return datetime.fromisoformat(s).replace(hour=23, minute=59, tzinfo=timezone.utc)
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def age_days(row, now: datetime | None = None) -> float | None:
    """Days since the earlier of the listing's date_posted and the pipeline's first_seen."""
    now = now or datetime.now(timezone.utc)
    keys = row.keys() if hasattr(row, "keys") else []
    ds = [d for d in (_when(row[k]) for k in ("date_posted", "first_seen") if k in keys) if d is not None]
    return max(0.0, (now - min(ds)).total_seconds() / 86400) if ds else None


def is_fresh(row, max_age_days: float = 4, now: datetime | None = None) -> bool:
    a = age_days(row, now)
    return a is not None and a <= float(max_age_days)


_CUTS = (("S", 90), ("A", 75), ("B", 55), ("C", 35))


# Alex, 2026-11-20: a family member works at Initech and refers him. Every Initech job ("Initech", "Initech Global", "The Walt
# Initech Company", a initechcareers.com link) goes to his do-it-yourself pile with the packet, never to a fill, so the
# referral goes in by his hand. The pipeline treats the same companies as tier S (pipeline/rank.py REFERRAL_COMPANY_RX).
REFERRAL_RX = re.compile(r"\binitech\b", re.I)
REFERRAL_REASON = ("Initech referral: a family member works at Initech. Apply yourself and name him as the referrer "
                   "(or have him submit the referral first) so the application carries it.")


def referral_reason(company: str | None, url: str | None = None) -> str | None:
    """The do-it-yourself reason when this job is at a company where Alex has a referral, else None."""
    if REFERRAL_RX.search(company or "") or "initech" in urllib.parse.urlparse(url or "").netloc.lower():
        return REFERRAL_REASON
    return None


_TIER_RANK = {"S": 0, "A": 1, "B": 2, "C": 3, "D": 4}
_SCORE_INDEX: dict = {}


def _score_index(pconn: sqlite3.Connection) -> dict[str, tuple[int, str]]:
    """company_key -> (score, tier) of the best-scored spelling, as pipeline/rank.py builds it (2026-12-15: an exact
    name lookup gave "KLA Corporation" and "KLA" different tiers)."""
    try:
        sig = tuple(pconn.execute("SELECT COUNT(*), MAX(rowid), SUM(score), SUM(LENGTH(company)), "
                                  "SUM(LENGTH(COALESCE(tier, ''))) FROM company_scores").fetchone())
    except sqlite3.Error:
        return {}
    hit = _SCORE_INDEX.get(id(pconn))
    if hit is not None and hit[0] == sig:
        return hit[1]
    idx: dict[str, tuple[int, str]] = {}
    for company, score, tier in pconn.execute("SELECT company, score, tier FROM company_scores"):
        k = company_key(company)
        if not k or score is None:
            continue
        t = str(tier or "").strip().upper()
        cur = idx.get(k)
        if cur is None or (int(score), -_TIER_RANK.get(t, 9)) > (cur[0], -_TIER_RANK.get(cur[1], 9)):
            idx[k] = (int(score), t)
    if len(_SCORE_INDEX) > 64:
        _SCORE_INDEX.clear()
    _SCORE_INDEX[id(pconn)] = (sig, idx)
    return idx


def job_tier(pconn: sqlite3.Connection, company: str, priority: int | None = None) -> str:
    """The pipeline's company tier: the stored tier letter, else the score through the default cutoffs, else the
    job's priority (the pipeline writes the company score there). The score row is found under any spelling of the
    name (company_names.company_key, the same rule as the pipeline). A referral company is always S."""
    if referral_reason(company):
        return "S"
    score = priority
    r = _score_index(pconn).get(company_key(company)) if company else None
    if r is not None:
        t = str(r[1] or "").strip().upper()
        if t in ("S", "A", "B", "C", "D"):
            return t
        score = r[0]
    for t, cut in _CUTS:
        if score is not None and int(score) >= cut:
            return t
    return "D" if score is not None else "C"


# Release order (Alex, 2026-12-14/15): S > A > B > C (fresh), then older postings the pipeline confirmed still open
# and released (flag `older_release`), then D (fresh, or released by the pipeline with `d_release`), then the rest.
FRESH, OLDER, LOW_D, BACKLOG = 0, 1, 2, 3
RELEASE_CLASSES = (FRESH, OLDER, LOW_D)


def release_class(pconn: sqlite3.Connection, row, max_age_days: float = 4, now: datetime | None = None) -> int:
    """FRESH, OLDER, LOW_D or BACKLOG for a pipeline job row (needs company, priority, flags, date_posted,
    first_seen)."""
    def val(k):
        try:
            return row[k]
        except (KeyError, IndexError):
            return None
    flags = val("flags") or ""
    a = age_days(row, now)
    fresh = a is not None and a <= float(max_age_days)
    if job_tier(pconn, val("company") or "", val("priority")) == "D":
        return LOW_D if (fresh or "d_release" in flags or "older_release" in flags) else BACKLOG
    if fresh:
        return FRESH
    return OLDER if "older_release" in flags else BACKLOG


def candidate_jobs(pconn: sqlite3.Connection, *, include_applied: bool = False, fresh_only: bool = False,
                   max_age_days: float = 4, now: datetime | None = None, release: bool = False) -> list[sqlite3.Row]:
    """Pipeline jobs that have a finished role folder and are not yet marked applied there, in release order
    (`release_class`: fresh, older still-open, D, backlog); within each, best tier, best company score, newest
    posting. `fresh_only` keeps fresh postings only; `release` keeps what apply-on-release fills (fresh, older
    still-open releases, D)."""
    sql = ("SELECT id, url, company, title, locations, ats, ats_id, state, flags, role_folder, priority, decided_at, "
           "date_posted, first_seen "
           "FROM jobs WHERE state='done' AND active=1 AND role_folder IS NOT NULL AND role_folder != ''")
    if not include_applied:
        sql += " AND flags NOT LIKE '%applied%'"
    # set on the pipeline side when an application would be a duplicate (e.g. HRT takes one per cycle)
    sql += " AND flags NOT LIKE '%do_not_apply%'"
    sql += " ORDER BY priority DESC, decided_at DESC"
    now = now or datetime.now(timezone.utc)
    rows = list(pconn.execute(sql))
    aged = [(r, age_days(r, now), release_class(pconn, r, max_age_days, now),
             _TIER_RANK.get(job_tier(pconn, r["company"], r["priority"]), 9)) for r in rows]
    if fresh_only:
        aged = [t for t in aged if t[1] is not None and t[1] <= float(max_age_days)]
    if release:
        aged = [t for t in aged if t[2] in RELEASE_CLASSES]
    # stable sort: equal keys keep the SQL order
    aged.sort(key=lambda t: (t[2], t[3], -int(t[0]["priority"] or 0), t[1] if t[1] is not None else 1e9))
    return [t[0] for t in aged]


def pipeline_job(pconn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return pconn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def pipeline_csrf_token(pconn: sqlite3.Connection) -> str | None:
    row = pconn.execute("SELECT value FROM settings WHERE key='csrf_token'").fetchone()
    return row["value"] if row else None


# ---------------------------------------------------------------- role folders

@dataclass
class RoleFolder:
    path: Path
    slug: str
    realistic_pdf: Path | None
    realistic_tex: Path | None
    experience_md: Path | None
    no_brainer_md: Path | None
    realistic_breakdown_md: Path | None
    reconciliation_md: Path | None
    jd_txt: Path | None
    meta: dict = field(default_factory=dict)
    job: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def resume_skills(tex: Path | None, limit: int = 10) -> list[str]:
    """Skills listed on the role's tailored resume (its Skills section), interleaved across the categories so a short
    list still covers languages, frameworks and tools. Only what the resume already claims (2026-10-13)."""
    if not tex or not Path(tex).exists():
        return []
    src = Path(tex).read_text(encoding="utf-8", errors="replace")
    m = re.search(r"\\section\{Skills\}(.*?)(\\section\{|\\end\{document\})", src, re.S)
    if not m:
        return []
    groups: list[list[str]] = []
    for body in re.findall(r"\\textbf\{[^}]*\}\{:\s*(.*?)\}\s*(?:\\\\|$)", m.group(1), re.M):
        items, depth, cur = [], 0, ""
        for ch in body:
            depth += 1 if ch == "(" else -1 if ch == ")" else 0
            if ch == "," and depth == 0:
                items.append(cur)
                cur = ""
            else:
                cur += ch
        items.append(cur)
        # "TypeScript/JavaScript" is two skills on Workday's list; "CI/CD" (pairs of two-letter acronyms: CI/CD,
        # UI/UX, AI/ML) is one: split, "CD" and "CI" matched "Circular Dichroism (CD)" and "Collective
        # Intelligence (CI)" on 17 applications (2026-12-15/16)
        items = [y for x in items for y in (x.strip().split("/") if re.fullmatch(r"[\w+#.]+(/[\w+#.]+)+", x.strip())
                                            and not re.fullmatch(r"[A-Z]{2}(/[A-Z]{2})+", x.strip()) else [x])]
        clean =[re.sub(r"\\[a-zA-Z]+\s*|[{}]", "", x.replace("\\&", "&")).strip() for x in items]
        groups.append([x for x in clean if x and len(x) <= 40])
    out: list[str] = []
    for i in range(max((len(g) for g in groups), default=0)):
        for g in groups:
            if i < len(g) and g[i] not in out:
                out.append(g[i])
    return out[:limit]


def resolve_role_folder(folder: Path) -> RoleFolder:
    folder = Path(folder)
    meta = read_json(folder / "meta.json", {}) or {}
    job = read_json(folder / "job.json", {}) or {}
    slug = str(meta.get("slug") or job.get("slug") or "")
    problems: list[str] = []
    if not folder.exists():
        problems.append("role folder missing")
    if not slug:
        # Legacy folders have no meta.json; infer from the realistic PDF name.
        pdfs = sorted(folder.glob("ideal_candidate_realistic_*.pdf"))
        if pdfs:
            slug = re.sub(r"^ideal_candidate_realistic_", "", pdfs[0].stem).split("_")[0]
        else:
            problems.append("no slug and no realistic PDF")

    def pick(pattern: str) -> Path | None:
        cands = sorted(folder.glob(pattern))
        if not cands:
            return None
        # Prefer the base file over variants (_nopapers, _preprint).
        base = [c for c in cands if c.stem == pattern.replace("*", slug).rsplit(".", 1)[0]]
        return base[0] if base else cands[0]

    pdf = folder / f"ideal_candidate_realistic_{slug}.pdf"
    if not pdf.exists():
        pdf = pick("ideal_candidate_realistic_*.pdf")
    if pdf is None or not pdf.exists():
        problems.append("realistic PDF missing")
        pdf = None
    tex = folder / f"ideal_candidate_realistic_{slug}.tex"
    exp = folder / f"experience_descriptions_{slug}.md"
    nb = folder / f"no_brainer_hire_{slug}.md"
    bd = folder / f"ideal_candidate_realistic_{slug}_breakdown.md"
    rec = folder / "reconciliation.md"
    jd = folder / "jd.txt"
    return RoleFolder(path=folder, slug=slug, realistic_pdf=pdf, realistic_tex=tex if tex.exists() else None,
                      experience_md=exp if exp.exists() else pick("experience_descriptions_*.md"),
                      no_brainer_md=nb if nb.exists() else pick("no_brainer_hire_*.md"),
                      realistic_breakdown_md=bd if bd.exists() else pick("ideal_candidate_realistic_*_breakdown.md"),
                      reconciliation_md=rec if rec.exists() else None, jd_txt=jd if jd.exists() else None,
                      meta=meta, job=job, problems=problems)


# ---------------------------------------------------------------- enqueue

def resolve_redirect(url: str, *, timeout: float = 15.0) -> str:
    """The address a link finally lands on (short links such as go.vansh.nyc/1cn redirect to the ATS). Returns the
    input on any error. A plain GET with a browser user agent; nothing is submitted."""
    import urllib.request
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.geturl() or url
    except Exception:  # noqa: BLE001
        return url


def detect_ats_resolved(url: str) -> tuple[str | None, dict, str]:
    """detect_ats, following redirects when the link itself names no ATS: 14 of 160 candidates on 2026-11-10 were
    go.vansh.nyc short links to Workday, Greenhouse, Ashby and Lever, and all went to the slower browser agent
    (CWAN and Q2 ran out of turns on Workday; Valon and Mercor's Ashby questions were unreadable to it).
    Returns (kind, params, url it was detected on)."""
    kind, params = detect_ats(url)
    if kind is not None:
        return kind, params, url
    final = resolve_redirect(url)
    if final and final != url:
        k2, p2 = detect_ats(final)
        if k2 is not None:
            return k2, p2, final
    return kind, params, url


def ats_id_from(kind: str | None, params: dict) -> str | None:
    if kind in ("greenhouse",):
        return params.get("job_id")
    if kind in ("ashby", "lever"):
        return params.get("posting_id")
    return None


def enqueue_job(conn: sqlite3.Connection, cfg: Config, job: sqlite3.Row, *, profile_resume_name: str) -> Application:
    """Create (or return) the application row and its workdir for one pipeline job."""
    existing = db.application_by_job(conn, int(job["id"]))
    if existing is not None:
        return Application.from_row(existing)
    role = resolve_role_folder(Path(job["role_folder"]))
    if role.problems:
        raise ValueError(f"job {job['id']} ({job['company']}): " + "; ".join(role.problems))
    # follow a short link even when the pipeline already named the ATS (Arrowstreet, NVIDIA 2026-11-11: "workday" with
    # a go.vansh.nyc URL crashed the Workday prefetch)
    kind, params, url = detect_ats_resolved(job["url"])
    ats = job["ats"] or kind
    workdir = cfg.applications_dir / str(job["id"])
    workdir.mkdir(parents=True, exist_ok=True)
    write_job_json(cfg, workdir, job)
    stage_resume(role, workdir, profile_resume_name)
    app_id = db.insert_application(
        conn, job_id=int(job["id"]), company=job["company"], title=job["title"], url=url, ats=ats,
        ats_id=job["ats_id"] or ats_id_from(kind, params), ats_params=params, role_folder=str(role.path), slug=role.slug, workdir=str(workdir),
        tenant=params.get("tenant"), state=AppState.QUEUED.value)
    db.add_event(conn, app_id, "queued", to_state=AppState.QUEUED.value, detail={"ats": ats})
    return Application.from_row(db.application_by_id(conn, app_id))


def stage_resume(role: RoleFolder, workdir: Path, resume_name: str) -> Path:
    """Copy the realistic PDF under the name a recruiter should see. Never the 'full ideal' PDF."""
    if role.realistic_pdf is None:
        raise FileNotFoundError(f"no realistic PDF in {role.path}")
    dest = workdir / resume_name
    if not dest.exists() or dest.stat().st_mtime < role.realistic_pdf.stat().st_mtime:
        shutil.copy2(role.realistic_pdf, dest)
    # a role PDF built before 2026-11-01 has Type 3 fonts an ATS reads as "PyT orch": rebuild the staged copy from
    # the .tex (resume_fix). A failure here is not fatal; the pre-fill check stops the fill instead.
    from . import resume_fix
    try:
        resume_fix.repair(dest, role.realistic_tex)
    except resume_fix.BrokenResume as e:
        log.warning("staged resume for %s is still broken: %s", role.path.name, e)
    return dest


def ensure_clean_resume(cfg: Config, app, resume_name: str) -> Path:
    """Before a fill: re-stage the resume when the role folder's PDF is newer, rebuild it when its fonts are broken.
    Raises resume_fix.BrokenResume when no readable resume can be produced."""
    import hashlib

    from . import resume_fix
    dest = Path(app.workdir) / resume_name
    before = hashlib.sha256(dest.read_bytes()).hexdigest() if dest.exists() else None
    role = resolve_role_folder(Path(app.role_folder)) if app.role_folder else None
    if role is not None and role.realistic_pdf is not None:
        if not dest.exists() or dest.stat().st_mtime < role.realistic_pdf.stat().st_mtime:
            shutil.copy2(role.realistic_pdf, dest)
    if not dest.exists():
        raise resume_fix.BrokenResume(f"no resume staged in {app.workdir}")
    resume_fix.repair(dest, role.realistic_tex if role else None, pipeline_root=cfg.pipeline_root_path)
    # a form filled earlier may still hold the old file: adapters that keep an existing attachment (Workday's
    # "already uploaded") replace it while this flag exists
    if before is not None and hashlib.sha256(dest.read_bytes()).hexdigest() != before:
        (Path(app.workdir) / resume_fix.REPLACED_FLAG).write_text(before, encoding="utf-8")
    return dest


_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s?[kK]?"
_PAY_WORDS = re.compile(r"\b(pay|salary|salaries|compensation|wages?|hourly|base|rate|per hour|an hour|/\s?h(ou)?r|range)\b", re.I)
_NOT_PAY = re.compile(r"stipend|bonus|reimburs|allowance|relocation|assets|fund|revenue|valuation|raised|invest|"
                      r"trillion|billion|million|\$\s?[\d.,]+\s?(b|bn|m|mm|t)\b", re.I)
_PAY_UNIT = (r"(?:\s?(?:usd|\(usd\)))?(?:\s?(?:/|per|an|a)\s?(?:hour|hr|year|yr|annum|month|week)\b"
             r"|\s?(?:min(?:imum)? )?(?:hourly(?: wage)?|bi-?weekly|weekly|monthly|annually|annual(?: rate)?|per annum)\b)?")
_PAY_SPAN = re.compile(r"\$\s?" + _NUM + _PAY_UNIT + r"(?:\s?(?:-|\u2013|\u2014|~|to|and)\s?\$?\s?" + _NUM + r")?" + _PAY_UNIT, re.I)


def posted_pay(job: dict | None) -> str:
    """What the posting pays, from one place for the fill, Claude in Chrome and both checks (2026-12-16). The
    pipeline's `pay` when it reads as money, else the first "$" amount or range in the posting text next to a pay
    word. iCapital (2026-12-16): `pay` was empty and the JD said "Pay Rate: $55.00 per hour"; the fill wrote our
    estimate and the check flagged it. Asset sizes, stipends, bonuses and placeholder ranges ("$0.00 -
    $10,000,000.00") are never pay. "" = not stated."""
    job = job or {}
    pay = str(job.get("pay") or "").strip()
    if re.search(r"\$\s?\d", pay):
        return pay
    text = str(job.get("jd_text") or "")
    for line in re.split(r"[\n\r]+|(?<=[.;])\s+(?=[A-Z])", text):
        if not _PAY_WORDS.search(line):
            continue
        for m in _PAY_SPAN.finditer(line):
            if not _PAY_WORDS.search(line[max(0, m.start() - 80):m.end() + 40]) \
                    or _NOT_PAY.search(line[max(0, m.start() - 25):m.end() + 12]):
                continue
            nums = [float(x.replace(",", "").rstrip("kK ")) * (1000 if x.strip()[-1:] in "kK" else 1)
                    for x in re.findall(_NUM, m.group(0))]
            if not nums or min(nums) <= 0 or max(nums) >= 1_000_000 or max(nums) < 10:
                continue
            return re.sub(r"\s+", " ", m.group(0)).strip()
    return ""


def write_job_json(cfg: Config, workdir: Path, job: sqlite3.Row | dict) -> dict:
    """job.json = the pipeline's whole job row. The candidate query reads only some columns, so the posted pay and
    the job description were missing and the answer writer and both checks wrote "our estimate" salaries next to a
    posted $25-28/h (Thrivent 539, 2026-12-14)."""
    d = {k: job[k] for k in job.keys()}
    try:
        with open_pipeline_db(cfg) as pconn:
            full = pipeline_job(pconn, int(d["id"]))
        if full is not None:
            d.update({k: full[k] for k in full.keys()})
    except Exception as e:  # noqa: BLE001
        log.info("full pipeline row for job %s not read: %s", d.get("id"), e)
    write_json(Path(workdir) / "job.json", d)
    return d


def refresh_job_json(cfg: Config, app: Application) -> dict:
    """Rewrite an older job.json that lacks the pay and job description (applications queued before 2026-12-15)."""
    d = load_job_json(app)
    if d and "pay" in d and "jd_text" in d:
        return d
    return write_job_json(cfg, app.workdir, d or {"id": app.job_id})


def load_job_json(app: Application) -> dict:
    return read_json(app.job_json_path, {}) or {}


# ---------------------------------------------------------------- experience entries (for Workday's My Experience)

_MONTH_NUM = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def parse_month(text: str) -> str | None:
    """'Feb. 2026' / 'May 2025' / '2026-02' / 'Present' -> 'YYYY-MM' or None (present/unknown)."""
    t = (text or "").strip()
    if not t or re.match(r"(?i)present|current|now", t):
        return None
    m = re.match(r"(\d{4})-(\d{2})", t)
    if m:
        return f"{m.group(1)}-{m.group(2)}"
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{4})", t)
    if m and m.group(1).lower() in _MONTH_NUM:
        return f"{m.group(2)}-{_MONTH_NUM[m.group(1).lower()]:02d}"
    m = re.search(r"\b(\d{4})\b", t)
    return f"{m.group(1)}-01" if m else None


@dataclass
class ExperienceEntry:
    company: str
    title: str
    location: str
    start: str | None          # YYYY-MM
    end: str | None            # YYYY-MM or None = present
    short: str = ""            # the "Short (under 600 characters)" block
    is_project: bool = False


def parse_experience_entries(path: Path | None) -> list[ExperienceEntry]:
    """The role folder's experience_descriptions_<slug>.md: one `Form fields: Company | Title | Location | Start | End`
    line per entry plus a Short block. Every number and date there matches the tailored resume."""
    if path is None or not Path(path).exists():
        return []
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    out: list[ExperienceEntry] = []
    blocks = re.split(r"(?m)^##\s+", text)
    for block in blocks[1:]:
        m = re.search(r"(?m)^Form fields:\s*(.+)$", block)
        if not m:
            continue
        parts = [p.strip() for p in m.group(1).split("|")]
        while len(parts) < 5:
            parts.append("")
        company, title, location, start, end = parts[:5]
        sm = re.search(r"Short[^\n]*\n```\n(.*?)\n```", block, re.S)
        short = sm.group(1).strip() if sm else ""
        out.append(ExperienceEntry(company=company, title=title, location=location, start=parse_month(start),
                                   end=parse_month(end), short=short,
                                   # "Independent Research | Solo-Authored Research Paper" is a write-up, not an
                                   # employer (Proofpoint Workday row, caught by the final check, 2026-12-02)
                                   is_project=bool(re.search(r"(?i)personal project|^project|^independent (research|study)", company)
                                                   or re.search(r"(?i)research paper", title))))
    return out
