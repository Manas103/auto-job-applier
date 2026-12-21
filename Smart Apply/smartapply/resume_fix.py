"""Never upload a resume whose text an ATS cannot read (2026-11-12).

Every pipeline resume built before 2026-11-01 used `\\usepackage[T1]{fontenc}` without lmodern, so MiKTeX emitted
Type 3 bitmap fonts with no Unicode map: application systems read "PyT orch", "T riton", "classier" (classifier). The
pipeline templates were fixed on 2026-11-01, but older role folders kept the broken PDF, and on 2026-11-11 9 of 21
submits uploaded one. Before a fill, Smart Apply checks the staged resume; a broken one is rebuilt from the role
folder's .tex with the fixed preamble (content and layout unchanged) in a scratch folder under the workdir, and only a
clean, same-page-count PDF replaces it. `Actions.upload` refuses any resume PDF that still has Type 3 fonts.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from .log import get_logger

log = get_logger("resume_fix")

FIX_LINES = ["\\usepackage{lmodern}", "\\input{glyphtounicode}", "\\pdfgentounicode=1"]
_FONTENC = re.compile(r"^\\usepackage\[T1\]\{fontenc\}[ \t]*$", re.M)
REPLACED_FLAG = "resume_replaced.flag"     # in the workdir: the staged resume changed after a form may have it
DEFAULT_PDFLATEX =r"C:\Users\Alex\AppData\Local\Programs\MiKTeX\miktex\bin\x64\pdflatex.exe"


class BrokenResume(Exception):
    pass


def font_kinds(pdf: Path) -> set[str]:
    import pypdf
    kinds: set[str] = set()
    for page in pypdf.PdfReader(str(pdf)).pages:
        fonts = (page.get("/Resources") or {}).get("/Font") or {}
        for f in fonts.values():
            kinds.add(str(f.get_object().get("/Subtype")))
    return kinds


def has_broken_fonts(pdf: Path) -> bool:
    """True when the PDF uses Type 3 (bitmap) fonts, whose text extracts garbled. A PDF pypdf cannot parse is not
    judged here (test fixtures are stub PDFs)."""
    try:
        return "/Type3" in font_kinds(Path(pdf))
    except Exception as e:  # noqa: BLE001
        log.debug("could not read fonts of %s: %s", pdf, e)
        return False


def page_count(pdf: Path) -> int:
    import pypdf
    return len(pypdf.PdfReader(str(pdf)).pages)


def patch_tex(text: str) -> str | None:
    """The .tex with the fixed font preamble, or None when there is no plain T1 fontenc line to anchor it."""
    if "\\pdfgentounicode=1" in text and "lmodern" in text:
        return text
    m = _FONTENC.search(text)
    if not m:
        return None
    missing = [ln for ln in FIX_LINES if ln not in text]
    return text[:m.end()] + "".join("\n" + ln for ln in missing) + text[m.end():]


def pdflatex_exe(pipeline_root: Path | None = None) -> str:
    if pipeline_root is not None:
        try:
            cfg = json.loads((Path(pipeline_root) / "config.json").read_text(encoding="utf-8"))
            exe = (cfg.get("verify") or {}).get("pdflatex")
            if exe and Path(exe).exists():
                return exe
        except (OSError, ValueError):
            pass
    return shutil.which("pdflatex") or DEFAULT_PDFLATEX


def compile_fixed(tex: Path, build_dir: Path, exe: str, *, timeout_s: int = 180, extra_height_in: float = 0.0) -> Path:
    """Compile a patched copy of `tex` in `build_dir`. Returns the clean PDF or raises BrokenResume.
    `extra_height_in` lengthens the text block at the bottom only (the top margin is left alone: past -1.0in it clips
    the name)."""
    tex = Path(tex)
    patched = patch_tex(tex.read_text(encoding="utf-8", errors="replace"))
    if patched is None:
        raise BrokenResume(f"{tex.name}: no \\usepackage[T1]{{fontenc}} line to fix")
    if extra_height_in:
        patched = patched.replace("\\pdfgentounicode=1",
                                  f"\\pdfgentounicode=1\n\\addtolength{{\\textheight}}{{{extra_height_in}in}}", 1)
    build_dir.mkdir(parents=True, exist_ok=True)
    src = build_dir / tex.name
    src.write_text(patched, encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    cmd = [exe, "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={build_dir}", src.name]
    for _ in range(2):
        try:
            proc = subprocess.run(cmd, cwd=str(build_dir), capture_output=True, text=True, timeout=timeout_s,
                                  creationflags=flags, encoding="utf-8", errors="replace")
        except (OSError, subprocess.SubprocessError) as e:
            raise BrokenResume(f"pdflatex could not run: {e}") from e
        if proc.returncode != 0:
            raise BrokenResume(f"pdflatex failed on {tex.name}: {(proc.stdout or '')[-300:]}")
    pdf = build_dir / (tex.stem + ".pdf")
    if not pdf.exists() or has_broken_fonts(pdf):
        raise BrokenResume(f"{tex.name}: rebuilt PDF still has Type 3 fonts")
    return pdf


def repair(pdf: Path, tex: Path | None, *, pipeline_root: Path | None = None) -> bool:
    """Replace a broken `pdf` in place with a clean rebuild of `tex`. False when it was already clean.
    Raises BrokenResume when it cannot be fixed (no .tex, compile error, page count changed)."""
    pdf = Path(pdf)
    if not has_broken_fonts(pdf):
        return False
    if tex is None or not Path(tex).exists():
        raise BrokenResume(f"{pdf.name} has broken fonts and there is no .tex to rebuild it from")
    build = pdf.parent / "_resume_build"
    try:
        new = rebuild_same_pages(Path(tex), build, pdflatex_exe(pipeline_root), page_count(pdf))
        shutil.copyfile(new, pdf)
    finally:
        shutil.rmtree(build, ignore_errors=True)
    log.info("rebuilt %s from %s with readable fonts", pdf, Path(tex).name)
    return True


def rebuild_same_pages(tex: Path, build_dir: Path, exe: str, pages: int) -> Path:
    """compile_fixed, keeping the page count. Latin Modern wraps a line differently now and then, which pushed the
    last section of 3 of 435 role resumes to page 2 (2026-11-12): retry with up to 0.3in more text height."""
    for extra in (0.0, 0.15, 0.3):
        shutil.rmtree(build_dir, ignore_errors=True)
        new = compile_fixed(tex, build_dir, exe, extra_height_in=extra)
        if page_count(new) == pages:
            return new
    raise BrokenResume(f"rebuild of {tex.name} does not fit in {pages} page(s)")


def is_resume_file(path: Path) -> bool:
    name = Path(path).name.lower()
    return name.endswith(".pdf") and "resume" in name
