"""Library lane, selection and tailoring (Alex, 2026-12-01).

The 2026-12-01 blind hiring-manager check (experiments/library_blind_check_2026-12-01) found library projects
beat custom ones on depth, credibility and clarity but lost every posting on relevance: the old selector ranked
by raw keyword overlap, so generic terms (Python, SQL, Docker) let a trading project win a driving-research
posting. This module fixes that in two steps:

1. `shortlist`: a deterministic candidate list. Generic terms that the skills line carries anyway count a
   quarter; a project whose areas include the role's archetype gets a bonus; the top `k` (6) go forward.
2. `tailor`: one Claude call (no tools) that picks the 3 projects a hiring manager for this job would find
   most relevant, and rewrites their bullets in the job's vocabulary within the truth. `check_selection`
   then enforces the truth mechanically: every number in a bullet must already be in that project's bank,
   every library term a bullet names must be one the project has evidence for, bullets stay at 30 words or
   fewer, and the first bullet of each project says what the system is. Failures get one fix round; if the
   second answer still fails, `deterministic_pick` is used and the result says so.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import keywords as K

# Terms the skills line covers for almost every posting. They still count toward a project, at a quarter weight,
# so a shared "Python" never outweighs a shared domain term.
GENERIC_TERMS = frozenset({
    "Python", "SQL", "C++", "C", "Java", "Go", "Bash", "Linux", "Git", "Docker", "CI/CD", "GitHub Actions",
    "Unit Testing", "Debugging", "Data Structures", "Algorithms", "REST", "JSON", "Testing", "Agile", "OOP",
})
GENERIC_WEIGHT = 0.25
AREA_BONUS = 2.0
SHORTLIST_K = 6
PICK_N = 3
MAX_WORDS = 30
_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_DASHES = ("–", "—")


@dataclass
class Candidate:
    project: K.Project
    score: float
    matched: set[str]


@dataclass
class Selection:
    projects: list[dict]                      # [{"id", "bullets": [str, ...]}]
    skills: dict[str, list[str]] = field(default_factory=dict)
    source: str = "deterministic"             # "claude" or "deterministic"
    failures: list[str] = field(default_factory=list)
    shortlist: list[str] = field(default_factory=list)
    area: str = ""
    cost_usd: float = 0.0

    def ids(self) -> list[str]:
        return [p["id"] for p in self.projects]

    def to_json(self) -> dict:
        return {"source": self.source, "area": self.area, "shortlist": self.shortlist, "projects": self.projects,
                "skills": self.skills, "failures": self.failures}


# ---------------------------------------------------------------- step 1: deterministic shortlist

def term_weight(term: str) -> float:
    return GENERIC_WEIGHT if term in GENERIC_TERMS else 1.0


def shortlist(reg: K.Registry, jd_text: str, *, title: str = "", k: int = SHORTLIST_K) -> tuple[list[Candidate], str]:
    from .index import classify_archetype
    J = K.find_terms(jd_text, reg.vocab)
    area = classify_archetype(title, jd_text)
    cands = []
    for p in reg.active():
        matched = p.terms() & J
        score = sum(term_weight(t) for t in matched) + (AREA_BONUS if area in p.areas else 0.0)
        cands.append(Candidate(p, score, matched))
    cands.sort(key=lambda c: (-c.score, c.project.id))
    return cands[:k], area


def lead_and_best(p: K.Project, jd_terms: set[str], n: int = 2) -> list[K.Bullet]:
    """The bank's first bullet (what the system is) plus the n-1 bullets carrying the most new posting terms."""
    if not p.bullets:
        return []
    chosen = [p.bullets[0]]
    got = set(p.bullets[0].keywords)
    for _ in range(min(n, len(p.bullets)) - 1):
        best = max((b for b in p.bullets if b not in chosen),
                   key=lambda b: (sum(term_weight(t) for t in (set(b.keywords) & jd_terms) - got), -p.bullets.index(b)))
        chosen.append(best)
        got |= set(best.keywords)
    return chosen


def plain(text: str) -> str:
    """Bank bullets are stored LaTeX-escaped; prompts and checks use plain text."""
    return text.replace("\\%", "%").replace("\\&", "&").replace("\\$", "$").replace("\\#", "#").replace("\\_", "_")


def deterministic_pick(reg: K.Registry, jd_text: str, *, title: str = "", n: int = PICK_N) -> Selection:
    cands, area = shortlist(reg, jd_text, title=title)
    J = K.find_terms(jd_text, reg.vocab)
    projects = [{"id": c.project.id, "bullets": [plain(b.text) for b in lead_and_best(c.project, J)]} for c in cands[:n]]
    return Selection(projects, skills_for(reg, J), "deterministic", [], [c.project.id for c in cands], area)


def skills_for(reg: K.Registry, jd_terms: set[str], per_group: int = 10) -> dict[str, list[str]]:
    """Evidenced skills grouped as skills.yaml groups them; posting terms first, then the most evidenced."""
    groups: dict[str, list[tuple[int, int, str]]] = {}
    for name, s in reg.skills.items():
        ev = s.get("evidence") or []
        if not ev:
            continue
        groups.setdefault(s.get("group") or "Other", []).append((0 if name in jd_terms else 1, -len(ev), name))
    return {g: [n for *_, n in sorted(v)[:per_group]] for g, v in groups.items()}


# ---------------------------------------------------------------- step 2: Claude picks and rewords

PROMPT = """You are writing the Projects section of a student's one-page resume for one job posting.
The student has a fixed library of real, public projects. You may only choose among the candidates below and
only state facts their bullet banks state. A hiring manager will read this in about two minutes.

JOB: {title} at {company}
POSTING (trimmed):
<<<
{jd}
>>>

CANDIDATE PROJECTS (the bank is everything that is true and measured about each one):
{candidates}

EVIDENCED SKILLS you may list, by group:
{skills}

Do this:
1. Choose exactly {n} candidates: the ones a hiring manager for THIS job would find most relevant to the actual
   work the posting describes. Judge by what each system does, not by shared generic tools (Python, SQL, Docker).
   If only two are truly relevant, take the third that shows the strongest depth in the same direction, so the
   three read as one coherent profile rather than three unrelated fields.
2. For each chosen project write 2 or 3 bullets, at most 8 bullets in total.
   - Bullet 1 says plainly what the system is and does, framed toward what this job cares about.
   - Each bullet is {max_words} words or fewer, starts with a past-tense verb, and has one headline result.
   - Reword, merge, reorder and choose emphasis freely, using the posting's common technical words where they
     are true. Never add a fact, number, tool, method, dataset or capability that is not in that project's bank
     or allowed terms. Copy every number exactly as the bank writes it.
   - Do not copy the posting's sentences or its company-specific product names; a screener distrusts a resume
     that mirrors the posting.
   - Credibility beats volume. Screeners distrust stacks of perfect self-graded scores ("500 of 500", "0 of
     600,000"): use at most one such result per project, and prefer bullets that show a real finding, a bug
     found and fixed, a measured comparison against a baseline, or an honest tradeoff. Give a number its
     baseline when the bank has one ("cut X to A from B", "A versus B for the baseline").
   - One idea per bullet. Do not chain three results with semicolons.
   - No em dashes or en dashes. Plain text, no LaTeX.
3. Fill the skills lines: per group, up to 10 skills from the evidenced list, posting terms first.

Answer with ONE JSON object and nothing else:
{{"projects": [{{"id": "<candidate id>", "why": "<one sentence: why this fits the job>", "bullets": ["...", "..."]}}],
  "skills": {{"<group>": ["<skill>", "..."]}}}}
"""


def _candidate_block(reg: K.Registry, c: Candidate) -> str:
    p = c.project
    lines = [f"- id: {p.id}", f"  title: {p.title}", f"  stack: {', '.join(p.stack)}",
             f"  allowed terms: {', '.join(sorted(allowed_terms(reg, p)))}", "  bank:"]
    lines += [f"    * {plain(b.text)}" for b in p.bullets]
    return "\n".join(lines)


def build_prompt(reg: K.Registry, cands: list[Candidate], *, jd_text: str, title: str, company: str) -> str:
    skills = skills_for(reg, K.find_terms(jd_text, reg.vocab), per_group=40)
    return PROMPT.format(title=title or "(untitled)", company=company or "(company)", jd=jd_text.strip()[:7000],
                         candidates="\n".join(_candidate_block(reg, c) for c in cands),
                         skills="\n".join(f"- {g}: {', '.join(v)}" for g, v in skills.items()),
                         n=PICK_N, max_words=MAX_WORDS)


def parse_answer(text: str) -> dict | None:
    """The last top-level JSON object in the answer (tolerates a fenced block or a stray sentence)."""
    text = text or ""
    fence = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    for chunk in reversed(fence or [text[text.find("{"): text.rfind("}") + 1]]):
        try:
            d = json.loads(chunk)
            return d if isinstance(d, dict) else None
        except (json.JSONDecodeError, ValueError):
            continue
    return None


# ---------------------------------------------------------------- the truth check

def _nums(text: str) -> set[str]:
    return {m.replace(",", "") for m in _NUM.findall(text)}


def bank_numbers(p: K.Project) -> set[str]:
    out: set[str] = set()
    for b in p.bullets:
        out |= _nums(plain(b.text))
    for n in p.numbers:
        out |= _nums(str(n.get("value", "")))
    out |= _nums(" ".join(p.stack) + " " + p.title)
    return out


def allowed_terms(reg: K.Registry, p: K.Project) -> set[str]:
    out = set(p.terms())
    for b in p.bullets:
        out |= K.find_terms(plain(b.text), reg.vocab)
    out |= K.find_terms(" ".join(p.stack), reg.vocab)
    return out


def check_selection(reg: K.Registry, answer: dict, shortlist_ids: list[str], *, n: int = PICK_N) -> list[str]:
    fails: list[str] = []
    projects = answer.get("projects") if isinstance(answer, dict) else None
    if not isinstance(projects, list):
        return ["answer has no projects list"]
    ids = [str(p.get("id")) for p in projects if isinstance(p, dict)]
    if len(ids) != n or len(set(ids)) != n:
        fails.append(f"choose exactly {n} different projects (got {ids})")
    total = 0
    for pr in projects:
        if not isinstance(pr, dict):
            continue
        pid = str(pr.get("id"))
        if pid not in shortlist_ids or pid not in reg.projects:
            fails.append(f"{pid}: not one of the candidates")
            continue
        p = reg.projects[pid]
        bullets = pr.get("bullets") or []
        if not (2 <= len(bullets) <= 3):
            fails.append(f"{pid}: write 2 or 3 bullets (got {len(bullets)})")
        total += len(bullets)
        nums, terms = bank_numbers(p), allowed_terms(reg, p)
        for i, b in enumerate(bullets, 1):
            b = str(b)
            wc = len(b.split())
            if wc > MAX_WORDS:
                fails.append(f"{pid} bullet {i}: {wc} words, limit {MAX_WORDS}")
            if any(d in b for d in _DASHES):
                fails.append(f"{pid} bullet {i}: contains an em or en dash")
            if "\\" in b:
                fails.append(f"{pid} bullet {i}: contains LaTeX; write plain text")
            extra_n = sorted(_nums(b) - nums)
            if extra_n:
                fails.append(f"{pid} bullet {i}: numbers not in the bank: {', '.join(extra_n)}")
            extra_t = sorted(K.find_terms(b, reg.vocab) - terms)
            if extra_t:
                fails.append(f"{pid} bullet {i}: names terms this project has no evidence for: {', '.join(extra_t)}")
    if total > 8:
        fails.append(f"at most 8 bullets in total (got {total})")
    skills = answer.get("skills") if isinstance(answer, dict) else None
    if isinstance(skills, dict):
        for g, items in skills.items():
            for s in items or []:
                if s not in reg.skills or not reg.skills[s].get("evidence"):
                    fails.append(f"skills[{g}]: {s!r} is not an evidenced skill")
    return fails


# ---------------------------------------------------------------- the call

def tailor(cfg, reg: K.Registry, *, jd_text: str, title: str, company: str, work_dir: Path,
           log_path: Path, model: str | None = None, budget_usd: float = 1.0) -> Selection:
    from .stages.claude_runner import run_claude
    cands, area = shortlist(reg, jd_text, title=title)
    ids = [c.project.id for c in cands]
    prompt = build_prompt(reg, cands, jd_text=jd_text, title=title, company=company)
    model = model or str(cfg.lite.get("model") or cfg.claude.model)
    session = None
    all_fails: list[str] = []
    cost = 0.0
    for attempt in range(2):
        res = run_claude(cfg, prompt=prompt, cwd=work_dir, log_path=log_path, max_budget_usd=budget_usd,
                         timeout_s=8 * 60, max_turns=3, model=model, tools=["Read"], resume_session=session)
        session = res.session_id
        cost += float(res.cost_usd or 0.0)
        answer = parse_answer(res.result_text) if res.ok else None
        fails = ["no JSON answer"] if answer is None else check_selection(reg, answer, ids)
        if not fails:
            projects = [{"id": str(p["id"]), "why": str(p.get("why", "")), "bullets": [str(b) for b in p["bullets"]]}
                        for p in answer["projects"]]
            skills = {g: list(v) for g, v in (answer.get("skills") or {}).items()} or skills_for(reg, K.find_terms(jd_text, reg.vocab))
            return Selection(projects, skills, "claude", all_fails, ids, area, cost)
        all_fails += [f"attempt {attempt + 1}: {f}" for f in fails]
        if session is None:
            break
        prompt = ("Your answer failed these checks. Fix exactly these problems and answer again with the full JSON "
                  "object only:\n- " + "\n- ".join(fails))
    sel = deterministic_pick(reg, jd_text, title=title)
    sel.failures = all_fails
    sel.cost_usd = cost
    return sel


def render_text(reg: K.Registry, sel: Selection) -> str:
    out = []
    for pr in sel.projects:
        p = reg.projects[pr["id"]]
        out.append(f"{p.title} | {', '.join(p.stack)}")
        out += [f"  - {b}" for b in pr["bullets"]]
    return "\n".join(out)
