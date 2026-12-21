"""Free, deterministic check of the live form right before Submit (Alex, 2026-12-02).

The reviewer test (experiments/precheck_2026-12-01) showed what the model checks miss: an apartment number missing
from a Workday address (Citi, Intel) was caught by one reviewer of three. Facts Alex never varies can be compared
exactly, at no cost, on every application: names, email, phone, address, zip, LinkedIn. A page that shows its own
error banner is never ready. Input is a `review_watch` snapshot: {fields: [[key, label, type, value], ...] or
{key: {label, type, value}}, lines: [visible text lines]}.
"""

from __future__ import annotations

import re
from typing import Any

from .profile import Profile

# the page's own error banners (Workday "Errors Found", inline "is required" messages)
ERROR_LINE = re.compile(r"^errors? found\b|\bis required and must have a value\b|^this field is required\b|"
                        r"^please (fill|complete|enter|select)\b.*\b(required|field)\b", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
LINKEDIN = re.compile(r"linkedin\.com/in/([A-Za-z0-9_-]+)", re.I)


def _fields(snap: dict[str, Any]) -> list[dict[str, str]]:
    raw = snap.get("fields") or []
    if isinstance(raw, dict):
        return [{"key": k, "label": str(v.get("label") or ""), "type": str(v.get("type") or ""),
                 "value": str(v.get("value") or "")} for k, v in raw.items()]
    return [{"key": str(r[0]), "label": str(r[1] or ""), "type": str(r[2] or ""), "value": str(r[3] or "")}
            for r in raw if isinstance(r, (list, tuple)) and len(r) >= 4]


def _alnum(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def problems(profile: Profile, snap: dict[str, Any] | None, *, work_rows: int | None = None) -> list[dict[str, str]]:
    """Every exact-fact mismatch and page error. Empty = nothing found (not proof the form is right)."""
    if not snap:
        return [{"field": "page", "value": "", "problem": "could not read the form"}]
    out: list[dict[str, str]] = []
    a = profile.address
    fields = [f for f in _fields(snap) if f["value"].strip()]
    lines = [str(x) for x in (snap.get("lines") or [])]

    def bad(field: str, value: str, problem: str) -> None:
        out.append({"field": field[:120], "value": value[:200], "problem": problem})

    for f in fields:
        lab, val, key = f["label"].lower(), f["value"], f["key"].lower()
        if f["type"] in ("checkbox", "radio", "file"):
            continue
        both = f"{lab} {key}"
        # "relatives at the company? If yes, list their full name" asks about someone else (Boston Scientific 2026-12-15)
        if re.search(r"preferred|nick|middle|emergency|reference|referr|manager|recruiter|relative|relationship|"
                     r"related to|family member", both):
            continue
        # a yes/no answer is not a name, even when the question asks for a name "if yes" (Ascend 2026-12-16)
        if re.fullmatch(r"\W*(yes|no|n/?a|none)\W*", val, re.I):
            continue
        # one box for the whole name ("Full Name (First Name & Last Name)", Starfish 2026-12-04 was held on
        # "last name is not Doe" with "Alex Doe" in it)
        # whole words only: "measure first-year ... last" and "surgical" are not name boxes (2026-12-14)
        # a split name box under a legal-name group (Workday "name--legalName--firstName", Intel 2026-12-15) is not
        # a whole-name box
        single = re.search(r"(first|given|last|family|sur)[\s_-]*name\W*$", key) or \
            re.fullmatch(r"\W*(legal\s+)?(first|given|last|family)\s*name\W*", lab) or \
            re.fullmatch(r"\W*(first|given|last|family)\s*name\s*\(\s*(legal|as on [^)]*)\s*(name)?\s*\)\W*", lab)
        if not single and re.search(r"full[\s_-]*name|legal[\s_-]*name|"
                     r"\b(first|given)\b[^,;]{0,25}\b(last[\s_-]*name|family[\s_-]*name|surname)\b|"
                     r"\b(last|family)[\s_-]*name\b[^,;]{0,25}\b(first|given)\b", both):
            firsts = {profile.first_name, profile.preferred_name or profile.first_name}
            ok = {_alnum(f"{f}{profile.last_name}") for f in firsts} | {_alnum(f"{profile.last_name}{f}") for f in firsts}
            if _alnum(val) not in ok and not any(_alnum(val).startswith(_alnum(f)) and _alnum(val).endswith(
                    _alnum(profile.last_name)) for f in firsts):
                bad(f["label"] or f["key"], val, f"name is not {profile.first_name} {profile.last_name}")
            continue
        if re.search(r"\blast[\s_-]*name\b|\bfamily[\s_-]*name\b|\bsurname\b|lastname", both) \
                and _alnum(val) != _alnum(profile.last_name):
            bad(f["label"] or f["key"], val, f"last name is not {profile.last_name}")
        elif re.search(r"\bfirst[\s_-]*name\b|\bgiven[\s_-]*name\b|firstname", both) \
                and _alnum(val) not in {_alnum(profile.first_name), _alnum(profile.preferred_name or profile.first_name)}:
            bad(f["label"] or f["key"], val, f"first name is not {profile.first_name}")
        elif re.search(r"e-?mail", both) and EMAIL.fullmatch(val.strip()) \
                and val.strip().lower() != profile.email.lower():
            bad(f["label"] or f["key"], val, "email is not his")
        elif re.search(r"phone", both) and not re.search(r"type|code|extension|device", both) and _digits(val) \
                and not _digits(val).endswith(_digits(profile.phone_digits)[-10:]):
            bad(f["label"] or f["key"], val, f"phone is not {profile.phone_digits}")
        # "STREET ADDRESS ... Not including City, State & ZIP code" is a street box (Businessolver 2026-12-16)
        elif re.search(r"postal|\bzip", both) and not re.search(r"street|address line", both) and _digits(val) and _digits(val)[:5] != _digits(a.zip)[:5]:
            bad(f["label"] or f["key"], val, f"zip is not {a.zip}")
        elif re.search(r"\bcity\b", both) and not re.search(r"school|college|universit|work|office|prefer|street|address line", both) \
                and _alnum(val) != _alnum(a.city) and _alnum(a.city) not in _alnum(val):
            bad(f["label"] or f["key"], val, f"city is not {a.city}")
        for m in LINKEDIN.finditer(val):
            want = LINKEDIN.search(profile.linkedin or "")
            if want and m.group(1).lower() != want.group(1).lower():
                bad(f["label"] or f["key"], val, f"LinkedIn is not {profile.linkedin}")

    # the street must keep its apartment, whether it sits in one box, two boxes, or a Review page's text
    if a.street and a.street2:
        street_n, apt_n = _alnum(a.street), _alnum(a.street2)
        apt_digits = _digits(a.street2)
        texts = [f["value"] for f in fields] + lines
        holds_street = any(street_n in _alnum(t) for t in texts)
        holds_apt = any(apt_n in _alnum(t) or (apt_digits and re.search(rf"(?<!\d){apt_digits}(?!\d)", t))
                        for t in texts)
        if holds_street and not holds_apt:
            bad("Address", a.street, f"the address has no {a.street2}")

    # on Review pages the answers are text, not fields: check the fact lines there too
    for t in lines:
        for m in EMAIL.finditer(t):
            if m.group(0).lower() != profile.email.lower() and re.search(r"^[\w.+-]*vud|^alex", m.group(0), re.I):
                bad("Email", m.group(0), "email is not his")
        for m in LINKEDIN.finditer(t):
            want = LINKEDIN.search(profile.linkedin or "")
            if want and m.group(1).lower() != want.group(1).lower():
                bad("LinkedIn", t, f"LinkedIn is not {profile.linkedin}")
        if ERROR_LINE.search(t.strip()):
            bad("page", t, "the page shows an error")

    # a work-history section with one row while he has three or more jobs (Jabil 2026-12-03 went in with Acme Labs only:
    # the adapter did not see the section and the cleanup agent filled the one empty row)
    rows = [int(m.group(1)) for t in lines
            if (m := re.fullmatch(r"\s*(?:work(?: or other)? experience|work history|employment(?: history)?)\s+(\d+)\s*",
                                  t, re.I))]
    # every job of the role's EXPERIENCE (`work_rows`, projects excluded) must be there: 2 of 3 is a miss too
    want = work_rows if work_rows else (min(2, len(profile.experiences)) if profile.experiences else 2)
    if rows and max(rows) < want:
        bad("Work Experience", f"{max(rows)} row", f"work history lists {max(rows)} job(s); this role's experience "
                                                   f"has {want}")

    seen: set[tuple[str, str]] = set()
    uniq = []
    for p in out:
        k = (p["field"], p["problem"])
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq
