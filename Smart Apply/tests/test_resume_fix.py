"""Resumes with Type 3 fonts (read by an ATS as "PyT orch") are rebuilt or refused (2026-11-12)."""

from smartapply.resume_fix import is_resume_file, patch_tex

PRE = "\\usepackage{fancyhdr}\n\\usepackage[T1]{fontenc}\n\n\\pagestyle{fancy}\n"


def test_patch_adds_readable_font_lines_after_fontenc():
    out = patch_tex(PRE)
    assert out.index("\\usepackage[T1]{fontenc}") < out.index("\\usepackage{lmodern}") \
        < out.index("\\input{glyphtounicode}") < out.index("\\pdfgentounicode=1") < out.index("\\pagestyle")


def test_patch_is_idempotent_and_keeps_fixed_files():
    once = patch_tex(PRE)
    assert patch_tex(once) == once


def test_patch_refuses_without_an_anchor():
    assert patch_tex("\\documentclass{article}\n\\begin{document}x\\end{document}") is None


def test_only_resume_pdfs_are_guarded():
    assert is_resume_file("Alex_Doe_Resume.pdf")
    assert not is_resume_file("Alex_Doe_Unofficial_Transcript.pdf")
    assert not is_resume_file("resume.tex")
