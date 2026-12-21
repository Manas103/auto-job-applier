"""Shared source helpers: category normalization, HTML to text, ATS identity attachment."""

from __future__ import annotations

import html
import re

from ..models import Listing
from ..urlnorm import ats_identity

CATEGORY_ALIASES = {
    "software engineering": "Software",
    "software": "Software",
    "data science, ai & machine learning": "AI/ML/Data",
    "ai/ml/data": "AI/ML/Data",
    "hardware engineering": "Hardware",
    "hardware": "Hardware",
    "product management": "Product",
    "product": "Product",
    "quant": "Quant",
    "quantitative finance": "Quant",
}

# AI and ML terms a title may use (Alex 2026-12-15: "Deep Learning Intern" and "NLP Intern" fell to Other)
_AI_TERMS = (r"deep learning|reinforcement learning|\bnlp\b|natural language|\bllms?\b|large language|"
             r"computer vision|artificial intelligence|\bgen\s?ai\b|generative|\bmlops\b|\bai/ml\b|\bml/ai\b|"
             r"neural|\bagentic\b")

# Company boards list every internship with no category (2026-12-15: ~1,200 boards watched; "Compressor Design
# Engineer", "Creative Assistant ... Studios" (the bare `ios`), "AI Ecosystem Sales", "Platform Campaign Intern" were
# filed as Software/AI and auto-approved). Other engineering disciplines and business roles, matched before the
# Software and AI rules and kept out of title_category.
_OTHER_DISCIPLINE = (r"\bcontrols?\b|equipment|compressor|mechanism|solar|\bcamera\b|optic|\bplant\b|construction|"
                     r"\bproject engineer|field engineer|sales engineer|applications? engineer|data cent(er|re)|"
                     r"industrial|\bpackaging\b|\bpower\b|\bhvac\b|tech ops|operations engineer|"
                     r"\bautomation engineer|\brf\b|antenna|propulsion|thermal|\bmammograph|\bstructures?\b|"
                     r"\bdesign engineer|\bmanufacturing\b")
_BUSINESS = (r"\bsales\b(?! (and|&) trading)|(?<!cyber )(?<!security )(?<!network )\boperations\b|campaign|partnership|project intern|program(me)? manag|\bstrategy\b|"
             r"consult|\bcreative\b|product design|\bpeople\b|transformation|\bdemand\b|engagement manager|"
             r"\bassistant\b|business develop|underwrit|actuar")

TITLE_CATEGORY_RULES = [
    (_BUSINESS, "Business"),
    (r"quant|trading|trader", "Quant"),
    (r"product manag|\bpm\b|product intern", "Product"),
    # Non-software engineering disciplines must be matched BEFORE the Software rule.
    # That rule's bare `engineer` alternative matches "Mechanical Engineering Intern",
    # and with no discipline rule anywhere, every non-software discipline landed in
    # Software and sneaked past the category gate in screen.py. Ordering is the fix:
    # `engineer` stays in the Software rule so an unqualified "Engineering Intern"
    # still reaches Software rather than being screened out.
    (r"\bmechanical\b|civil engineer|\bchemical\b|aerospace|astronautic|structural engineer"
     r"|industrial engineer|manufacturing engineer|process engineer|quality engineer"
     r"|environmental engineer|petroleum|\bnuclear\b|biomedical|materials engineer"
     r"|\bfacilities\b|" + _OTHER_DISCIPLINE, "Engineering (other)"),
    # Business functions, ahead of AI/ML so "Marketing Analytics" is not read as data work.
    (r"\bmarketing\b|human resources|\brecruit(?:ing|er)\b|\blegal\b|paralegal"
     r"|supply chain|logistic|workforce management|\baccounting\b", "Business"),
    (r"machine learning|\bml\b|\bai\b|data scien|data analy|analytics|research scientist|" + _AI_TERMS, "AI/ML/Data"),
    (r"hardware|electrical|fpga|asic|\brtl\b|embedded|firmware|silicon|chip", "Hardware"),
    (r"software|engineer|developer|\bswe\b|\bsde\b|programm(er|ing)|full.?stack|front.?end|back.?end|devops|\bsre\b|"
     r"security engineer|cyber|platform engineer|infrastructure engineer|\bios\b|android|\bweb\b", "Software"),
]

# A title that names software or AI work decides the category, whatever the list called it (Alex 2026-12-15: about
# 50 software postings were screened out because a list filed them under Hardware or Other). Business, product and
# other engineering disciplines never take this path; neither does hardware AI ("AI Hardware Engineering Intern").
_NOT_SOFTWARE_TITLE = re.compile(
    r"product manag|\bproduct (intern|owner|analyst|designer|management)\b|\bpm\b|\bmarketing\b|\bsales\b|"
    r"account (manager|executive)|customer success|human resources|underwrit|actuar|"
    r"\brecruit(?:ing|er)\b|\blegal\b|paralegal|supply chain|logistic|\baccounting\b|\bfinance intern|"
    r"\bmechanical\b|civil engineer|\bchemical\b|aerospace|structural engineer|industrial engineer|"
    r"manufacturing engineer|process engineer|quality engineer|environmental engineer|petroleum|\bnuclear\b|"
    r"biomedical|materials engineer|\bfacilities\b|" + _OTHER_DISCIPLINE + "|" + _BUSINESS, re.I)
_HARDWARE_TITLE = re.compile(r"hardware|electrical|fpga|asic|\brtl\b|silicon|\bchip|analog|circuit|\bpcb\b|"
                             r"physical design|\bsoc\b|semiconductor", re.I)
_STRONG_AI = re.compile(r"machine learning|\bml\b|\bai\b|data scien|" + _AI_TERMS, re.I)
_STRONG_SOFTWARE = re.compile(
    r"software|developer|\bswe\b|\bsde\b|programm|full.?stack|front.?end|back.?end|devops|\bsre\b|"
    r"site reliability|cyber|security engineer|cloud engineer|platform engineer|infrastructure engineer|"
    r"\bios\b|android|web dev|mobile dev|compiler|distributed systems|(qa|test|quality assurance) automation|(information|cyber|\bit|it/ot|network|application|cloud|product) security|security (operations|analyst|engineer)|platform (infrastructure|stability|reliability)|\bit application", re.I)


_NAMES_SOFTWARE = re.compile(r"software|developer|\bswe\b|\bsde\b|full.?stack|back.?end|front.?end|machine learning|"
                             r"data scien|(qa|test|quality assurance) automation|cybersecurity|(information|cyber|\bit|it/ot|network|application|cloud|product) security|security (operations|analyst|engineer)|platform (infrastructure|stability|reliability)|\bit application", re.I)
# business and product roles stay out even when they mention software ("Software Sales Intern")
_CORE_NOT_SOFTWARE = re.compile(r"product manag|\bproduct (intern|owner|analyst|designer|management)\b|\bpm\b|\bmarketing\b|\bsales\b(?! (and|&) trading)|account (manager|executive)|"
                                r"customer success|\brecruit|\blegal\b|\bconsult|\bstrategy\b|campaign|partnership|"
                                r"\bcreative\b|transformation", re.I)


def title_category(title: str) -> str | None:
    """"Software" or "AI/ML/Data" when the title itself names that work, else None."""
    t = title or ""
    # "Motor Control Software Development", "QA Automation Engineer": a title naming software work outright is not
    # sent away by the other-discipline / business words (they only decide titles that never say so)
    names_sw = _NAMES_SOFTWARE.search(t)
    if _NOT_SOFTWARE_TITLE.search(t) and not (names_sw and not _CORE_NOT_SOFTWARE.search(t)):
        return None
    if _STRONG_AI.search(t) and not _HARDWARE_TITLE.search(t):
        return "AI/ML/Data"
    if _STRONG_SOFTWARE.search(t) and (re.search(r"software", t, re.I) or not _HARDWARE_TITLE.search(t)):
        return "Software"          # "Hardware Developer" / "Hardware Security Engineer" stay hardware
    return None


def normalize_category(category: str, title: str) -> str:
    c = (category or "").strip()
    strong = title_category(title)
    if c:
        mapped = CATEGORY_ALIASES.get(c.lower(), c)
        if mapped in ("Software", "AI/ML/Data", "Quant") or not strong:
            return mapped
        return strong
    if strong:
        return strong
    t = (title or "").lower()
    for pattern, cat in TITLE_CATEGORY_RULES:
        if re.search(pattern, t):
            return cat
    return "Other"


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


_BLOCK_TAGS = r"p|div|br|li|ul|ol|h[1-6]|tr|td|th|section|article|header|footer|table|blockquote|pre|dd|dt|dl"


def html_to_text(html_str: str) -> str:
    """Reasonable plain text from HTML without third-party deps."""
    s = html_str or ""
    s = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|head)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<!--.*?-->", " ", s)
    s = re.sub(rf"(?i)</?(?:{_BLOCK_TAGS})\b[^>]*>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s)
    s = s.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    out: list[str] = []
    blank = 0
    for ln in lines:
        if ln:
            out.append(ln)
            blank = 0
        else:
            blank += 1
            if blank == 1:
                out.append("")
    return "\n".join(out).strip()


def attach_ats(listing: Listing) -> Listing:
    if listing.ats is None:
        ats, ats_id = ats_identity(listing.url)
        listing.ats, listing.ats_id = ats, ats_id
    return listing
