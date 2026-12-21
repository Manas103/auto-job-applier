"""Library Apply: turn a library_lane Selection into the role folder Smart Apply uploads (Alex, 2026-12-01).

The base is the approved archetype resume for the role's area (header, education, experience and open source
were reviewed by Alex when he approved the archetypes). This module replaces only its Projects and Skills
sections, adds the GitHub link to the header, compiles to exactly one page (dropping third bullets, then skills,
until it fits), and writes the same three files every other lane writes, so Smart Apply needs no change:
`ideal_candidate_realistic_<slug>.tex/.pdf`, `experience_descriptions_<slug>.md`, `meta.json`.

Choices the blind checks drove (experiments/library_vs_light_2026-12-01): every reviewer called the full stack
lists keyword stuffing, so a project's stack line shows only tools its chosen bullets mention (at most 5); and
reviewers asked for code links, so each project title carries its repo link.

Project write-ups for application forms come from `playbooks/library/descriptions/<id>.md`, written once per
project by `describe_project` and checked against the project's own numbers.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import keywords as K
from . import library_lane as L

GITHUB_URL = "https://github.com/alexdoe-dev"
GITHUB_TEXT = "github.com/alexdoe-dev"
LINKEDIN_LINE = r"\href{https://www.linkedin.com/in/alex-doe/}{linkedin.com/in/alex-doe}"
MAX_STACK = 5
SKILL_LINES = (
    ("Languages", ("Languages",)),
    ("Frameworks \\& Data", ("Frameworks & Libraries", "Databases", "ML & Data")),
    ("Cloud \\& Systems", ("Cloud & DevOps", "Systems & Concepts")),
)
SKILL_LINE_CHARS = 92
KEEP_EXPERIENCE = ("Acme Labs", "State University", "PyTorch", "Independent Research")


# ---------------------------------------------------------------- text helpers

def tex_escape(s: str) -> str:
    out = []
    for ch in s:
        if ch in "&%$#_{}":
            out.append("\\" + ch)
        elif ch == "~":
            out.append("\\textasciitilde{}")
        elif ch == "^":
            out.append("\\textasciicircum{}")
        elif ch == "\\":
            out.append("\\textbackslash{}")
        else:
            out.append(ch)
    return "".join(out)


def _base_name(tool: str) -> str:
    """'Java 21' -> 'java', 'C++20' -> 'c++', 'PostgreSQL 16' -> 'postgresql'."""
    b = re.sub(r"\s*\d+(?:\.\d+)*$", "", tool.strip())
    b = re.sub(r"(?<=\+\+)\d+$", "", b)
    return b.lower()


def stack_line(reg: K.Registry, p: K.Project, bullets: list[str], max_items: int = MAX_STACK) -> list[str]:
    """Tools from the project's stack that the chosen bullets actually show, in stack order; at least the first
    two stack entries so a line is never empty."""
    text = " ".join(bullets)
    low = text.lower()
    bullet_terms = K.find_terms(text, reg.vocab)
    keep = []
    for tool in p.stack:
        base = _base_name(tool)
        hit = bool(K.find_terms(tool, reg.vocab) & bullet_terms) or re.search(
            r"(?<![\w+#])" + re.escape(base) + r"(?![\w+#])", low) is not None
        if hit:
            keep.append(tool)
    for tool in p.stack:
        if len(keep) >= 2:
            break
        if tool not in keep:
            keep.append(tool)
    return [t for t in p.stack if t in keep][:max_items]


def repo_url(p: K.Project) -> str:
    return p.url or f"{GITHUB_URL}/{p.repo}"


# ---------------------------------------------------------------- LaTeX sections

def projects_tex(reg: K.Registry, sel: L.Selection, bullets_per: dict[str, int] | None = None) -> str:
    lines = ["\\section{Projects}", "  \\resumeSubHeadingListStart", ""]
    for pr in sel.projects:
        p = reg.projects[pr["id"]]
        bullets = pr["bullets"][: (bullets_per or {}).get(p.id, len(pr["bullets"]))]
        stack = ", ".join(stack_line(reg, p, bullets))
        lines += [
            "    \\resumeSubheading",
            f"      {{{tex_escape(p.title)}}}{{\\small\\href{{{repo_url(p)}}}{{\\underline{{GitHub}}}}}}",
            f"      {{{tex_escape(stack)}}}{{{tex_escape(p.month)}}}",
            "      \\resumeItemListStart",
        ]
        lines += [f"        \\resumeItem{{{tex_escape(b)}}}" for b in bullets]
        lines += ["      \\resumeItemListEnd", ""]
    lines.append("  \\resumeSubHeadingListEnd")
    return "\n".join(lines)


def skill_lines(reg: K.Registry, sel: L.Selection, chars: int = SKILL_LINE_CHARS) -> list[tuple[str, list[str]]]:
    """Three skills lines from the selection's groups, in the order Claude ranked them, each cut to `chars`."""
    ranked: list[str] = []
    for items in (sel.skills or {}).values():
        ranked += [s for s in items if s in reg.skills and s not in ranked]
    for name in L.skills_for(reg, set()).values():
        ranked += [s for s in name if s not in ranked]
    out = []
    for label, groups in SKILL_LINES:
        picked: list[str] = []
        used = len(label) + 2
        for s in ranked:
            if (reg.skills[s].get("group") or "") in groups and used + len(s) + 2 <= chars:
                picked.append(s)
                used += len(s) + 2
        if picked:
            out.append((label, picked))
    return out


def skills_tex(lines: list[tuple[str, list[str]]]) -> str:
    rows = [f"     \\textbf{{{label}}}{{: {tex_escape(', '.join(items))}}}" for label, items in lines]
    return ("\\section{Skills}\n \\resumeSubHeadingListStart\n   \\item{\n" + " \\\\\n".join(rows)
            + "\n   }\n \\resumeSubHeadingListEnd")


def replace_section(tex: str, name: str, new_tex: str) -> str:
    """Replace `\\section{name}` up to the comment line that introduces the next section (or \\end{document})."""
    start = tex.index(f"\\section{{{name}}}")
    nxt = tex.find("\\section{", start + 9)
    stop = nxt if nxt != -1 else tex.index("\\end{document}", start)
    cut = tex.rfind("\n%", start, stop)
    stop = cut + 1 if cut != -1 else stop
    return tex[:start] + new_tex + "\n\n" + tex[stop:]


def header_of(tex: str) -> str:
    i = tex.find("\\section{")
    return tex[:i] if i != -1 else tex


def add_github(tex: str) -> str:
    if f"{{{GITHUB_TEXT}}}" in header_of(tex):
        return tex
    if LINKEDIN_LINE not in tex:
        raise ValueError("archetype header has no LinkedIn line to extend with the GitHub link")
    return tex.replace(LINKEDIN_LINE, LINKEDIN_LINE + f" \\ $|$ \\ \\href{{{GITHUB_URL}}}{{{GITHUB_TEXT}}}", 1)


def build_tex(archetype_tex: str, reg: K.Registry, sel: L.Selection, *, bullets_per: dict[str, int] | None = None,
              skill_chars: int = SKILL_LINE_CHARS) -> str:
    tex = add_github(archetype_tex)
    tex = replace_section(tex, "Projects", projects_tex(reg, sel, bullets_per))
    return replace_section(tex, "Skills", skills_tex(skill_lines(reg, sel, skill_chars)))


# ---------------------------------------------------------------- experience descriptions

def _sections(md: str) -> list[tuple[str, str]]:
    parts = re.split(r"(?m)^(## .*)$", md)
    out = [("", parts[0])]
    for i in range(1, len(parts), 2):
        out.append((parts[i], parts[i + 1] if i + 1 < len(parts) else ""))
    return out


def descriptions_dir(root: Path) -> Path:
    return K.library_dir(root) / "descriptions"


def project_section(root: Path, p: K.Project) -> str | None:
    f = descriptions_dir(root) / f"{p.id}.md"
    if not f.exists():
        return None
    body = f.read_text(encoding="utf-8").strip()
    return (f"## {p.title} ({p.month})\n\nForm fields: Personal project | {p.title} | Remote | {p.month} | {p.month}\n\n"
            f"Code: {repo_url(p)}\n\n{body}\n\n")


def experience_md(archetype_md: str, root: Path, reg: K.Registry, sel: L.Selection, company: str) -> str:
    """The archetype's experience file with its project sections replaced by the library projects' write-ups."""
    head, *rest = _sections(archetype_md)
    keep = [(h, b) for h, b in rest if any(h[3:].startswith(k) for k in KEEP_EXPERIENCE)]
    work = [s for s in keep if not s[0][3:].startswith(("PyTorch", "Independent Research"))]
    tail = [s for s in keep if s not in work]
    projects = []
    for pr in sel.projects:
        sec = project_section(root, reg.projects[pr["id"]])
        if sec is None:
            raise FileNotFoundError(f"no write-up for {pr['id']}; run: python -m pipeline library describe {pr['id']}")
        projects.append(sec)
    titles = [reg.projects[pr["id"]].title for pr in sel.projects]
    out = [f"# Experience Descriptions: {company or 'role'} (Library Apply)\n\n"
           "Built from the approved archetype's experience entries and the project library's write-ups; every "
           "number matches the resume and the project's committed outputs.\n\n"]
    out += [h + b.rstrip() + "\n\n" for h, b in work]
    out += projects
    out += [h + b.rstrip() + "\n\n" for h, b in tail]
    out.append(f"## Notes\n\nIf the form allows only three experiences, pick Acme Labs, {titles[0]} and {titles[1]}.\n")
    return "".join(out)


# ---------------------------------------------------------------- one-time project write-ups

DESCRIBE_PROMPT = """Write two first-person descriptions of one of my software projects for job application forms.
Use ONLY facts from the bank below; copy every number exactly as written there; add no tool, number or claim.

Project: {title}
Stack: {stack}
Bank:
{bank}

Write:
Short: plain prose, 380 to 560 characters, what I built and the one or two results that matter most.
Long: plain prose, 900 to 1400 characters, two or three paragraphs: what it is, how I verified it, what I learned
or found (a bug, a tradeoff, a negative result) if the bank has one.
No bullets, no markdown, no LaTeX, no em dashes or en dashes. Plain ASCII punctuation.

Answer with ONE JSON object and nothing else: {{"short": "...", "long": "..."}}
"""


def describe_check(p: K.Project, short: str, long: str) -> list[str]:
    fails = []
    nums = L.bank_numbers(p)
    for kind, text, lim in (("short", short, 600), ("long", long, 1500)):
        if not text.strip():
            fails.append(f"{kind} is empty")
        if len(text) > lim:
            fails.append(f"{kind} is {len(text)} characters, limit {lim}")
        if any(d in text for d in L._DASHES):
            fails.append(f"{kind} contains an em or en dash")
        if re.search(r"^\s*[-*]\s|\\[a-zA-Z]+\{|\*\*|```", text, re.M):
            fails.append(f"{kind} contains bullets, markdown or LaTeX")
        extra = sorted(L._nums(text) - nums)
        if extra:
            fails.append(f"{kind} has numbers not in the bank: {', '.join(extra)}")
    return fails


def describe_project(cfg, reg: K.Registry, pid: str, *, log_dir: Path) -> tuple[bool, str]:
    from .stages.claude_runner import run_claude
    p = reg.projects[pid]
    prompt = DESCRIBE_PROMPT.format(title=p.title, stack=", ".join(p.stack),
                                    bank="\n".join(f"- {L.plain(b.text)}" for b in p.bullets))
    log_dir.mkdir(parents=True, exist_ok=True)
    session, fails = None, ["not run"]
    for _ in range(2):
        res = run_claude(cfg, prompt=prompt, cwd=log_dir, log_path=log_dir / f"describe_{pid}.log", max_budget_usd=1.0,
                         timeout_s=6 * 60, max_turns=3, model=str(cfg.lite.get("model") or cfg.claude.model),
                         tools=["Read"], resume_session=session)
        session = res.session_id
        ans = L.parse_answer(res.result_text) if res.ok else None
        if not ans:
            fails = ["no JSON answer"]
        else:
            short, long = str(ans.get("short", "")).strip(), str(ans.get("long", "")).strip()
            fails = describe_check(p, short, long)
            if not fails:
                out = descriptions_dir(reg.root) / f"{pid}.md"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(f"Short (under 600 characters):\n```\n{short}\n```\n\nLong (under 1500 characters):\n```\n{long}\n```\n",
                               encoding="utf-8")
                return True, str(out)
        if session is None:
            break
        prompt = "Your answer failed these checks; fix exactly these and answer with the full JSON only:\n- " + "\n- ".join(fails)
    return False, "; ".join(fails)


# ---------------------------------------------------------------- checks on the finished folder

def pdf_checks(pdf: Path) -> list[str]:
    fails = []
    try:
        fonts = subprocess.run(["pdffonts", str(pdf)], capture_output=True, text=True, timeout=60).stdout
        if "Type 3" in fonts:
            fails.append("PDF uses Type 3 fonts (applicant tracking systems read them as garbled text)")
        text = subprocess.run(["pdftotext", str(pdf), "-"], capture_output=True, text=True, timeout=60,
                              encoding="utf-8", errors="replace").stdout
        head = text.split("Education")[0]
        if GITHUB_TEXT not in head:
            fails.append("PDF header text has no GitHub link")
        for must in ("Alex Doe", "Projects", "Experience"):
            if must not in text:
                fails.append(f"PDF text does not contain {must!r}")
    except (OSError, subprocess.SubprocessError) as e:
        fails.append(f"could not inspect the PDF: {e}")
    return fails


def projects_section_text(tex: str) -> str:
    start = tex.index("\\section{Projects}")
    end = tex.find("\\section{", start + 9)
    return tex[start:end if end != -1 else len(tex)]


def tex_checks(tex: str) -> list[str]:
    fails = []
    if f"{{{GITHUB_TEXT}}}" not in header_of(tex):
        fails.append("header has no GitHub link")
    if re.search(r"arxiv", tex, re.I):
        fails.append("mentions arXiv; the paper has no arXiv ID yet")
    for item in re.findall(r"\\resumeItem\{(.*)\}\s*$", projects_section_text(tex), re.M):
        n = K.word_count(item)
        if n > L.MAX_WORDS:
            fails.append(f"project bullet has {n} words (limit {L.MAX_WORDS}): {K.tex_to_text(item)[:60]}")
    return fails


# ---------------------------------------------------------------- build one role folder

@dataclass
class BuildResult:
    ok: bool
    folder: Path
    selection: L.Selection | None = None
    failures: list[str] = field(default_factory=list)
    pages: int | None = None
    cost_usd: float = 0.0
    trims: list[str] = field(default_factory=list)


def _fit_steps(sel: L.Selection):
    """Trim order when the page overflows: third bullets from the last project first, then narrower skills lines."""
    per = {pr["id"]: len(pr["bullets"]) for pr in sel.projects}
    yield dict(per), None
    for pr in reversed(sel.projects):
        if per[pr["id"]] > 2:
            per[pr["id"]] -= 1
            yield dict(per), f"dropped the third bullet of {pr['id']}"
    for chars in (80, 68):
        yield dict(per), f"skills lines cut to {chars} characters"


def build_folder(cfg, *, folder: Path, slug: str, jd_text: str, title: str, company: str, archetype: str,
                 selection: L.Selection | None = None, today=None) -> BuildResult:
    from .latex import compile_tex
    from .verify import expected_files, scan_dates, scan_em_dashes, scan_experience_blocks
    from . import util as _util
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    reg = K.load_registry(cfg.project_root)
    adir = cfg.project_root / "archetypes" / archetype
    sel = selection or L.tailor(cfg, reg, jd_text=jd_text, title=title, company=company, work_dir=folder,
                                log_path=folder / "library_tailor.log")
    res = BuildResult(False, folder, sel, cost_usd=sel.cost_usd)
    exp = expected_files(slug)
    tex_path = folder / exp["realistic_tex"]
    base = (adir / "resume.tex").read_text(encoding="utf-8")
    cr = None
    for per, note in _fit_steps(sel):
        chars = SKILL_LINE_CHARS
        if note and note.startswith("skills lines cut to"):
            chars = int(re.search(r"(\d+)", note).group(1))
        tex = build_tex(base, reg, sel, bullets_per=per, skill_chars=chars)
        tex_path.write_text(tex, encoding="utf-8")
        cr = compile_tex(tex_path, cfg)
        if note:
            res.trims.append(note)
        if cr.ok and cr.pages == 1 and not cr.warnings:
            break
    # Every record (meta.json claims, selection.json, the result) lists exactly the bullets the PDF carries.
    for pr in sel.projects:
        pr["bullets"] = pr["bullets"][: per.get(pr["id"], len(pr["bullets"]))]
    res.pages = cr.pages if cr else None
    fails: list[str] = []
    if cr is None or not cr.ok:
        fails.append("pdflatex failed: " + ((cr.log_tail or cr.stderr)[-300:] if cr else "not run"))
    else:
        if cr.pages != 1:
            fails.append(f"compiles to {cr.pages} pages after every trim")
        fails += [f"box warning: {w[:120]}" for w in cr.warnings]
        fails += pdf_checks(Path(cr.pdf))
    text = tex_path.read_text(encoding="utf-8")
    fails += tex_checks(text)
    fails += [f.format() for f in scan_em_dashes(text, tex_path.name, is_tex=True)]
    # Library projects are real, built artifacts: their real month may be the current month.
    proj_months = {reg.projects[pr["id"]].month for pr in sel.projects}
    fails += [f.format() for f in scan_dates(text, tex_path.name, today or _util.today(),
                                             set(cfg.verify.allowed_future_dates or []), allowed_current=proj_months)]
    try:
        md = experience_md((adir / "experience_descriptions.md").read_text(encoding="utf-8"), cfg.project_root, reg, sel, company)
        (folder / exp["experience"]).write_text(md, encoding="utf-8")
        fails += [f.format() for f in scan_em_dashes(md, exp["experience"], is_tex=False)]
        fails += [f.format() for f in scan_experience_blocks(md, exp["experience"])]
    except FileNotFoundError as e:
        fails.append(str(e))
    meta = {
        "company": company, "title": title, "slug": slug, "lane": "library", "policy": "library",
        "archetype": archetype, "library_version": reg.version,
        "selection": {k: v for k, v in sel.to_json().items() if k != "projects"},
        "projects": [{
            "title": reg.projects[pr["id"]].title, "library_id": pr["id"],
            "stack": ", ".join(stack_line(reg, reg.projects[pr["id"]], pr["bullets"])),
            "month": reg.projects[pr["id"]].month, "claims": pr["bullets"],
            "existing_repo": repo_url(reg.projects[pr["id"]]), "relationship": "reuse", "why": pr.get("why", ""),
        } for pr in sel.projects],
        "fit_trims": res.trims,
    }
    (folder / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (folder / "selection.json").write_text(json.dumps(sel.to_json(), indent=1), encoding="utf-8")
    for junk in (".aux", ".log", ".out"):
        q = tex_path.with_suffix(junk)
        if q.exists():
            q.unlink()
    res.failures = fails
    res.ok = not fails
    return res
