"""Keyword vocabulary, the project library registry, and resume-vs-JD keyword coverage (2026-11-17).

Data lives in `playbooks/library/`:
  keywords.yaml  canonical tech terms and the JD wordings that mean them
  projects.yaml  the fixed project library: stack, keywords with evidence, numbers with sources, bullet bank
  skills.yaml    skills-line terms, each with the evidence that lets the resume claim it

Everything here is deterministic. `validate()` is the gate that keeps the registry honest (every keyword has a
file that shows it, every number has an output file, every bullet is 30 words or fewer); tests call it.
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

MAX_BULLET_WORDS = 30
SKILL_GROUPS = ("Languages", "Frameworks & Libraries", "ML & Data", "Cloud & DevOps", "Databases", "Systems & Concepts")
EVIDENCE_KINDS = ("project", "experience", "opensource", "research", "coursework")
EXPERIENCE_IDS = ("acme_labs", "genai_lab", "vision_lab")
OPENSOURCE_IDS = ("pytorch", "triton")
RESEARCH_IDS = ("cache-semantics", "tzarith")
AREAS = ("backend", "ml", "data", "quant", "systems")
STATUSES = ("active", "draft", "retired")


def library_dir(root: Path) -> Path:
    return Path(root) / "playbooks" / "library"


# ---------------------------------------------------------------- vocabulary

@dataclass(frozen=True)
class Term:
    name: str
    group: str
    patterns: tuple[re.Pattern, ...]

    def found_in(self, text: str) -> bool:
        return any(p.search(text) for p in self.patterns)


def _literal(phrase: str, flags: int) -> re.Pattern:
    return re.compile(r"(?<![\w+#])" + re.escape(phrase) + r"(?![\w+#])", flags)


def _compile(entry: str) -> re.Pattern:
    if entry.startswith("rcs:"):
        return re.compile(entry[4:])
    if entry.startswith("re:"):
        return re.compile(entry[3:], re.I)
    if entry.startswith("cs:"):
        return _literal(entry[3:], 0)
    return _literal(entry, re.I)


def parse_vocab(data: dict) -> dict[str, Term]:
    terms: dict[str, Term] = {}
    for group, entries in data.items():
        if group == "version" or not isinstance(entries, dict):
            continue
        for name, aliases in entries.items():
            aliases = list(aliases or [])
            only = "only" in aliases
            pats = [_compile(a) for a in aliases if a != "only"]
            if not only:
                pats.insert(0, _literal(name, re.I))
            if name in terms:
                raise ValueError(f"keywords.yaml: {name} defined twice")
            terms[name] = Term(name, group, tuple(pats))
    return terms


@lru_cache(maxsize=8)
def _vocab_cached(path: str, mtime: float) -> dict[str, Term]:
    return parse_vocab(yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {})


def load_vocab(root: Path) -> dict[str, Term]:
    p = library_dir(root) / "keywords.yaml"
    return _vocab_cached(str(p), p.stat().st_mtime)


def find_terms(text: str, vocab: dict[str, Term]) -> set[str]:
    return {name for name, t in vocab.items() if t.found_in(text or "")}


# ---------------------------------------------------------------- LaTeX to text

_CMD_WITH_ARG = re.compile(r"\\(?:textbf|textit|emph|underline|small|large|Large|scshape|resumeItem|resumeSubItem)\s*\{")


def tex_to_text(s: str) -> str:
    """Plain text of a LaTeX resume fragment, good enough for keyword matching and word counts."""
    s = re.sub(r"(?<!\\)%.*", "", s)
    s = re.sub(r"\\href\{[^{}]*\}\{([^{}]*)\}", r"\1", s)
    for _ in range(4):
        s = re.sub(r"\\(?:textbf|textit|emph|underline|texttt|mbox)\{([^{}]*)\}", r"\1", s)
    s = s.replace(r"\&", "&").replace(r"\%", "%").replace(r"\#", "#").replace(r"\_", "_").replace(r"\$", "$")
    s = s.replace("--", "-").replace("~", " ").replace(r"\\", " ")
    s = re.sub(r"\$([^$]*)\$", r"\1", s)
    s = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", " ", s)
    s = s.replace("{", " ").replace("}", " ")
    return re.sub(r"\s+", " ", s).strip()


def resume_body(tex: str) -> str:
    """Resume text from \\begin{document} on (the preamble defines macros, not content)."""
    i = tex.find(r"\begin{document}")
    return tex_to_text(tex[i:] if i >= 0 else tex)


def word_count(text: str) -> int:
    return len(tex_to_text(text).split())


# ---------------------------------------------------------------- registry

@dataclass
class Bullet:
    text: str
    keywords: list[str]


@dataclass
class Project:
    id: str
    repo: str
    title: str
    kind: str
    areas: list[str]
    month: str
    stack: list[str]
    status: str
    path: Path | None
    keywords: dict[str, str]
    numbers: list[dict]
    bullets: list[Bullet]
    url: str = ""
    raw: dict = field(default_factory=dict)

    def terms(self) -> set[str]:
        return set(self.keywords)


@dataclass
class Registry:
    root: Path
    vocab: dict[str, Term]
    projects: dict[str, Project]
    skills: dict[str, dict]
    version: str

    def active(self) -> list[Project]:
        return [p for p in self.projects.values() if p.status == "active"]

    def claimable(self, include_draft: bool = False) -> set[str]:
        """Terms the resume may carry: skills with evidence plus keywords of usable library projects."""
        out = {s for s, v in self.skills.items() if v.get("evidence")}
        for p in self.projects.values():
            if p.status == "active" or (include_draft and p.status == "draft"):
                out |= p.terms()
        return out


def _load_yaml(p: Path) -> Any:
    return yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else None


def load_registry(root: Path) -> Registry:
    root = Path(root)
    d = library_dir(root)
    vocab = load_vocab(root)
    pdata = _load_yaml(d / "projects.yaml") or {}
    projects: dict[str, Project] = {}
    for e in pdata.get("projects") or []:
        path = Path(e["path"]) if e.get("path") else root / "projects" / e.get("repo", e["id"])
        if not path.is_absolute():
            path = root / path
        projects[e["id"]] = Project(
            id=e["id"], repo=e.get("repo", e["id"]), title=e.get("title", ""), kind=e.get("kind", "project"),
            areas=list(e.get("areas") or []), month=str(e.get("month", "")), stack=list(e.get("stack") or []),
            status=e.get("status", "draft"), path=path, keywords=dict(e.get("keywords") or {}),
            numbers=list(e.get("numbers") or []),
            bullets=[Bullet(b["text"], list(b.get("keywords") or [])) for b in (e.get("bullets") or [])],
            url=e.get("url", f"https://github.com/alexdoe-dev/{e.get('repo', e['id'])}"), raw=e)
    sdata = _load_yaml(d / "skills.yaml") or {}
    return Registry(root=root, vocab=vocab, projects=projects, skills=dict(sdata.get("skills") or {}),
                    version=str(pdata.get("version", "0")))


_NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*")


_EXT_TERMS = {
    ".py": {"Python"}, ".cpp": {"C++"}, ".cc": {"C++"}, ".hpp": {"C++"}, ".cu": {"CUDA", "C++", "GPU Programming"},
    ".go": {"Go"}, ".java": {"Java"}, ".ts": {"TypeScript"}, ".tsx": {"TypeScript", "React", "Frontend"}, ".jsx": {"JavaScript", "React", "Frontend"},
    ".js": {"JavaScript"}, ".sql": {"SQL"}, ".proto": {"Protocol Buffers"}, ".tf": {"Terraform"}, ".sh": {"Bash"},
    ".ipynb": {"Python", "Jupyter"},
}


def _implied(f: Path) -> set[str]:
    """Terms a file shows by what it is: its language, or being a test or CI workflow."""
    out = set(_EXT_TERMS.get(f.suffix.lower(), set()))
    s = str(f).replace("\\", "/").lower()
    if "/tests/" in s or "/test/" in s or re.search(r"(^|/)test_[^/]+$|_test\.\w+$|test\.\w+$", s):
        out.add("Unit Testing")
    if "/.github/workflows/" in s:
        out |= {"CI/CD", "GitHub Actions"}
    if f.name.lower() == "dockerfile" or f.name.lower().endswith(".dockerfile") or "docker-compose" in f.name.lower():
        out.add("Docker")
    return out


def _mentions(f: Path, term: Term) -> bool:
    """Whether an evidence file (or any file under an evidence folder) shows the term: by its type, its path or its text."""
    files = [f] if f.is_file() else [x for x in f.rglob("*") if x.is_file()][:200]
    if any(term.name in _implied(x) for x in files):
        return True
    for x in files:
        try:
            text = str(x).replace("\\", "/") + "\n" + x.read_text(encoding="utf-8", errors="ignore")[:400_000]
        except OSError:
            continue
        if term.found_in(text):
            return True
    return False


def evidence_warnings(reg: Registry) -> list[str]:
    """Draft entries whose evidence file never mentions the term: fix these before marking a project active."""
    out = []
    for p in reg.projects.values():
        if p.status == "active" or p.path is None or not p.path.exists():
            continue
        for term, ev in p.keywords.items():
            evp, _, note = (s.strip() for s in str(ev).partition("::"))
            f = p.path / evp
            if term in reg.vocab and f.exists() and not note and not _mentions(f, reg.vocab[term]):
                out.append(f"{p.id}: {evp} does not mention {term!r}")
    return out


def _free_number(tok: str) -> bool:
    """Small whole counts (4 providers, 12 tools) need no source file; anything measured does."""
    return "." not in tok and "," not in tok and int(tok) <= 20


def validate(reg: Registry) -> list[str]:
    """Every problem with the registry, as readable lines. Empty means the library is sound."""
    errs: list[str] = []
    V = reg.vocab
    for pid, p in reg.projects.items():
        where = f"projects.yaml[{pid}]"
        if p.status not in STATUSES:
            errs.append(f"{where}: status {p.status!r} not in {STATUSES}")
        for a in p.areas:
            if a not in AREAS:
                errs.append(f"{where}: area {a!r} not in {AREAS}")
        if not p.title or "—" in p.title:
            errs.append(f"{where}: title missing or has an em dash")
        if not re.fullmatch(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\. \d{4}", p.month):
            errs.append(f"{where}: month {p.month!r} must look like 'Oct. 2026'")
        if p.path is None or not p.path.exists():
            errs.append(f"{where}: repo folder {p.path} does not exist")
            continue
        for term, ev in p.keywords.items():
            if term not in V:
                errs.append(f"{where}: keyword {term!r} is not in keywords.yaml")
                continue
            evp, _, note = (s.strip() for s in str(ev).partition("::"))
            f = p.path / evp
            if not evp or not f.exists():
                errs.append(f"{where}: keyword {term!r} evidence {evp!r} not found in the repo")
            elif p.status == "active" and not note and not _mentions(f, V[term]):
                errs.append(f"{where}: evidence {evp!r} never mentions {term!r} (pick a file that does, "
                            f"or explain with '{evp} :: why')")
        sourced = " ".join(str(n.get("value", "")) for n in p.numbers)
        for i, n in enumerate(p.numbers):
            src = str(n.get("source", ""))
            if not n.get("value") or not src:
                errs.append(f"{where}: numbers[{i}] needs value and source")
            elif not (p.path / src).exists():
                errs.append(f"{where}: numbers[{i}] source {src!r} not found in the repo")
            else:
                raws = n.get("raw") or []
                raws = [raws] if isinstance(raws, str) else list(raws)
                if not raws and p.status == "active":
                    errs.append(f"{where}: numbers[{i}] needs raw: the exact line(s) from {src} that show it")
                if raws:
                    body = " ".join((p.path / src).read_text(encoding="utf-8", errors="ignore").split())
                    for r in raws:
                        if " ".join(str(r).split()) not in body:
                            errs.append(f"{where}: numbers[{i}] raw {r!r} does not appear in {src}")
        if p.status == "active" and len(p.bullets) < 3:
            errs.append(f"{where}: an active project needs at least 3 bullets (has {len(p.bullets)})")
        for i, b in enumerate(p.bullets):
            bw = f"{where}.bullets[{i}]"
            n = word_count(b.text)
            if n > MAX_BULLET_WORDS:
                errs.append(f"{bw}: {n} words (max {MAX_BULLET_WORDS})")
            if "—" in b.text or "–" in b.text:
                errs.append(f"{bw}: em/en dash")
            plain = tex_to_text(b.text)
            for k in b.keywords:
                if k not in V:
                    errs.append(f"{bw}: keyword {k!r} is not in keywords.yaml")
                elif k not in p.keywords:
                    errs.append(f"{bw}: keyword {k!r} has no evidence in this project's keywords")
                elif not V[k].found_in(plain):
                    errs.append(f"{bw}: tagged {k!r} but the text does not say it")
            for tok in _NUM.findall(plain):
                if not _free_number(tok) and tok not in sourced:
                    errs.append(f"{bw}: number {tok} is not in this project's sourced numbers")
    for name, s in reg.skills.items():
        where = f"skills.yaml[{name}]"
        if name not in V:
            errs.append(f"{where}: not a term in keywords.yaml")
        if s.get("group") not in SKILL_GROUPS:
            errs.append(f"{where}: group {s.get('group')!r} not in {SKILL_GROUPS}")
        ev = s.get("evidence") or []
        if not ev:
            errs.append(f"{where}: no evidence")
        for ref in ev:
            kind, _, ident = str(ref).partition(":")
            if kind not in EVIDENCE_KINDS:
                errs.append(f"{where}: evidence {ref!r} kind not in {EVIDENCE_KINDS}")
            elif kind == "project":
                pr = reg.projects.get(ident)
                if pr is None:
                    errs.append(f"{where}: evidence {ref!r} names no project")
                elif name not in pr.keywords:
                    errs.append(f"{where}: project {ident} does not list {name!r} among its evidenced keywords")
            elif kind == "experience" and ident not in EXPERIENCE_IDS:
                errs.append(f"{where}: evidence {ref!r} not in {EXPERIENCE_IDS}")
            elif kind == "opensource" and ident not in OPENSOURCE_IDS:
                errs.append(f"{where}: evidence {ref!r} not in {OPENSOURCE_IDS}")
            elif kind == "research" and ident not in RESEARCH_IDS:
                errs.append(f"{where}: evidence {ref!r} not in {RESEARCH_IDS}")
    return errs


# ---------------------------------------------------------------- coverage and selection

@dataclass
class Coverage:
    jd: set[str]
    covered: set[str]
    missing: set[str]
    claimable_missing: set[str]

    @property
    def ratio(self) -> float:
        return len(self.covered) / len(self.jd) if self.jd else 1.0


def coverage(resume_text: str, jd_text: str, vocab: dict[str, Term], claimable: set[str] | None = None) -> Coverage:
    J = find_terms(jd_text, vocab)
    R = find_terms(resume_text, vocab)
    cov = J & R
    miss = J - R
    return Coverage(J, cov, miss, miss & (claimable or set()))


def select_projects(reg: Registry, jd_text: str, *, title: str = "", k: int = 3,
                    base_text: str = "", include_draft: bool = False) -> list[tuple[Project, set[str]]]:
    """Greedy pick of k library projects by new JD terms each adds over what the rest of the resume
    (`base_text`) already says. Ties go to the project whose areas include the role's archetype."""
    from .index import classify_archetype
    J = find_terms(jd_text, reg.vocab)
    have = find_terms(base_text, reg.vocab) & J
    area = classify_archetype(title, jd_text)
    pool = [p for p in reg.projects.values()
            if p.status == "active" or (include_draft and p.status == "draft")]
    out: list[tuple[Project, set[str]]] = []
    for _ in range(min(k, len(pool))):
        def score(p: Project) -> tuple:
            gain = (p.terms() & J) - have
            return (len(gain) + (0.5 if area in p.areas else 0.0), len(p.terms() & J), p.id)
        best = max((p for p in pool if p not in [o[0] for o in out]), key=score)
        gain = (best.terms() & J) - have
        out.append((best, gain))
        have |= gain
    return out


def select_bullets(p: Project, jd_terms: set[str], n: int = 2) -> list[Bullet]:
    """Up to n bullets that together carry the most JD terms (first bullet in the bank wins ties)."""
    chosen: list[Bullet] = []
    got: set[str] = set()
    for _ in range(min(n, len(p.bullets))):
        best = max((b for b in p.bullets if b not in chosen),
                   key=lambda b: (len((set(b.keywords) & jd_terms) - got), -p.bullets.index(b)))
        chosen.append(best)
        got |= set(best.keywords)
    return chosen


# ---------------------------------------------------------------- gaps report

def recent_jds(conn: sqlite3.Connection, days: int, tiers: Iterable[str] = ("S", "A", "B")) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = conn.execute(
        "SELECT j.id, j.title, j.company, j.jd_text, s.tier FROM jobs j "
        "LEFT JOIN company_scores s ON s.company = j.company "
        "WHERE j.jd_text IS NOT NULL AND length(j.jd_text) > 400 AND j.first_seen >= ?", (since,)).fetchall()
    tiers = set(tiers)
    return [dict(id=r[0], title=r[1], company=r[2], jd=r[3], tier=r[4]) for r in rows if (r[4] or "") in tiers]


def gaps(reg: Registry, jds: list[dict], *, min_share: float = 0.03) -> dict[str, list[tuple[str, float, int]]]:
    """Per area: terms in at least `min_share` of that area's postings that the library cannot claim yet."""
    from .index import classify_archetype
    claim = reg.claimable(include_draft=True)
    by_area: dict[str, list[set[str]]] = defaultdict(list)
    for j in jds:
        by_area[classify_archetype(j["title"], j["jd"])].append(find_terms(j["jd"], reg.vocab))
    out: dict[str, list[tuple[str, float, int]]] = {}
    for area, sets in sorted(by_area.items()):
        c = Counter(t for s in sets for t in s)
        n = len(sets)
        out[area] = [(t, k / n, k) for t, k in c.most_common() if k / n >= min_share and t not in claim]
    return out


def gaps_markdown(result: dict[str, list[tuple[str, float, int]]], jds: list[dict], days: int) -> str:
    from .index import classify_archetype
    counts = Counter(classify_archetype(j["title"], j["jd"]) for j in jds)
    lines = [
        "# GAPS: posting keywords the library cannot claim yet",
        "",
        f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} by `python -m pipeline keywords gaps --days {days}` "
        f"from {len(jds)} S/A/B postings first seen in the last {days} days. Never edit by hand.",
        "",
        "Extension rule (Alex, 2026-11-17): extend a library project, or add one, for a term at about 3% or more "
        "of an area's postings, never for a single company. Real work only: the term must end up with evidence "
        "in a repo before it goes into projects.yaml or skills.yaml.",
        "",
    ]
    for area, rows in result.items():
        lines.append(f"## {area} ({counts.get(area, 0)} postings)")
        lines.append("")
        if not rows:
            lines.append("Nothing above the threshold.")
        else:
            lines.append("| Term | Share of postings | Postings |")
            lines.append("|---|---|---|")
            lines += [f"| {t} | {s:.0%} | {k} |" for t, s, k in rows]
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- evidence helper

_SKIP_DIRS = {".git", "venv", ".venv", "node_modules", "build", "dist", "__pycache__", ".pytest_cache", "target"}
_CODE_EXT = {".py", ".cpp", ".cc", ".hpp", ".h", ".c", ".cu", ".go", ".java", ".ts", ".tsx", ".js", ".jsx", ".sql",
             ".yaml", ".yml", ".toml", ".json", ".txt", ".cmake", ".sh", ".tf", ".proto", ".gradle", ".xml"}


def tracked_files(repo: Path) -> list[Path]:
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(repo), "ls-files"], capture_output=True, text=True, timeout=30).stdout
        files = [repo / f for f in out.splitlines() if f]
    except (OSError, subprocess.SubprocessError):
        files = []
    if not files:
        files = [p for p in repo.rglob("*") if p.is_file() and not (set(p.relative_to(repo).parts) & _SKIP_DIRS)]
    return files


def find_evidence(repo: Path, vocab: dict[str, Term]) -> dict[str, list[str]]:
    """For authoring projects.yaml: which tracked files mention each term. Code and config files come
    before docs, because a README saying a word is weaker evidence than code using it."""
    hits: dict[str, list[str]] = defaultdict(list)
    files = sorted(tracked_files(repo), key=lambda p: (p.suffix.lower() not in _CODE_EXT, len(p.parts), str(p)))
    for f in files:
        if f.stat().st_size > 2_000_000 or f.suffix.lower() in {".pdf", ".png", ".jpg", ".parquet", ".bin", ".gz"}:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        text = f.name + "\n" + text
        for name, t in vocab.items():
            if len(hits[name]) < 3 and t.found_in(text):
                hits[name].append(str(f.relative_to(repo)).replace("\\", "/"))
    return {k: v for k, v in hits.items() if v}
