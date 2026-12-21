"""Walk a Workday tab forward to the Review page (never clicks Submit).
usage: wd_finish.py <title-substr> [<css> <exact option text>]...   (picks applied on the current page first)
Fills Voluntary Disclosures (gender/hispanic/ethnicity/veteran + terms box) and the disability self-identify page
from Alex's profile facts; stops at Review, at errors, or at any page it does not know."""
import re, sys, time
from playwright.sync_api import sync_playwright

import os as _os
PORT = int(open(_os.path.join(_os.environ["LOCALAPPDATA"], "SmartApply", "ChromeProfile", "DevToolsActivePort")).read().split()[0])
WANT = {
    "gender": [r"^(\d+\.\s*)?man$", r"^male$"],   # Cisco numbers its options ("2. Man")
    "hispanic": [r"^no\b"],
    "ethnicity": [r"south asian", r"^asian"],
    # He is not a veteran at all. "I identify as a veteran, just not a protected veteran" also contains
    # "not a protected veteran" (Fiserv 2026-11-20 got it), so every pattern refuses an option claiming veteran status.
    "veteran": [r"^i am not a veteran", r"^(?!.*identify as a veteran)i am not", r"^(?!.*identify as a veteran).*not a (protected )?veteran"],
}


def body(p):
    return p.evaluate("document.body.innerText")


def step(p):
    m = re.search(r"current step (\d+) of (\d+)\s*\n+([^\n]+)", body(p))
    return (m.group(3).strip(), int(m.group(1)), int(m.group(2))) if m else ("?", 0, 0)


def pick(p, css, opt):
    btn = p.locator(css).first
    btn.scroll_into_view_if_needed(); btn.click(timeout=10000); p.wait_for_timeout(700)
    p.locator("[role=option]").filter(has_text=re.compile("^\\s*" + re.escape(opt) + "\\s*$")).first.click(timeout=10000)
    p.wait_for_timeout(500)
    return (btn.inner_text() or "").strip()


def pick_rx(p, css, patterns):
    btn = p.locator(css).first
    if not btn.count():
        return None
    cur = (btn.inner_text() or "").strip()
    if cur and cur != "Select One":
        return cur + " (kept)"
    btn.scroll_into_view_if_needed(); btn.click(timeout=10000); p.wait_for_timeout(700)
    opts = [o.strip() for o in p.locator("[role=option]").all_inner_texts()]
    for pat in patterns:
        for o in opts:
            if re.search(pat, o, re.I):
                p.locator("[role=option]").filter(has_text=re.compile("^\\s*" + re.escape(o) + "\\s*$")).first.click()
                p.wait_for_timeout(500)
                return o
    p.keyboard.press("Escape")
    return "NO MATCH in " + str(opts[:8])


def disclosures(p):
    out = {}
    try:
        p.wait_for_selector("#personalInfoUS--gender, [id$=ethnicityMulti], #personalInfoUS--veteranStatus", timeout=10000)
    except Exception:
        out["warn"] = "no disclosure fields found"
    multi = p.locator("input[type=checkbox][id$=ethnicityMulti]")
    for i in range(multi.count()):
        lab = p.evaluate("e => { const l = document.querySelector('label[for=\"' + CSS.escape(e.id) + '\"]'); return l ? l.innerText : ''; }", multi.nth(i).element_handle())
        if re.match(r"\s*asian", lab, re.I) and not multi.nth(i).is_checked():
            multi.nth(i).click(force=True); out["ethnicity"] = lab.strip()
    for key, sel in (("gender", "#personalInfoUS--gender"), ("hispanic", "#personalInfoUS--hispanicOrLatino"),
                     ("ethnicity", "#personalInfoUS--ethnicity"), ("veteran", "#personalInfoUS--veteranStatus")):
        r = pick_rx(p, sel, WANT[key])
        if r is not None:
            out[key] = r
    terms = p.locator("input[type=checkbox][id*=erms], input[type=checkbox][id*=agree]")
    for i in range(terms.count()):
        if not terms.nth(i).is_checked():
            terms.nth(i).click(force=True)
        out["terms"] = terms.nth(i).is_checked()
    return out


def self_identify(p):
    # disability form: name, date, and "No, I do not have a disability"
    out = {}
    lab = p.get_by_text(re.compile(r"^\s*No, I do not have a disability", re.I))
    if lab.count():
        lab.first.click(); out["disability"] = "No, I do not have a disability"
    name = p.locator("[id*=selfIdentifiedDisabilityData--name], input[id$='--name']")
    if name.count() and not name.first.input_value():
        name.first.fill("Alex Doe"); out["name"] = "Alex Doe"
    date = p.locator("[id*=dateSignedOn] [data-automation-id=dateIcon], [id*=dateSignedOn-dateIcon]")
    if date.count():
        try:
            date.first.click(); p.wait_for_timeout(500)
            p.locator("[data-automation-id=datePickerSelectedToday], [aria-current=date]").first.click(); out["date"] = "today"
        except Exception as e:
            out["date"] = f"failed {e.__class__.__name__}"
    return out


def main():
    sub = sys.argv[1]
    picks = sys.argv[2:]
    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}", timeout=30000)
        pages = [pg for c in b.contexts for pg in c.pages if sub.lower() in (pg.title() or "").lower()]
        if not pages:
            sys.exit("no tab")
        p = pages[0]
        for i in range(0, len(picks), 2):
            print("pick", picks[i], "->", pick(p, picks[i], picks[i + 1]))
        for _ in range(6):
            name, n, tot = step(p)
            print(f"step {n}/{tot}: {name}")
            if name.lower().startswith("review"):
                print("REVIEW REACHED; errors:", "Errors Found" in body(p))
                return
            if "voluntary disclosures" in name.lower():
                print("  disclosures:", disclosures(p))
            elif "self identify" in name.lower():
                print("  self-identify:", self_identify(p))
            p.locator("[data-automation-id=pageFooterNextButton]").click()
            for _ in range(20):
                time.sleep(1)
                if step(p)[1] != n or "Errors Found" in body(p) or "Something went wrong" in body(p):
                    break
            t = body(p)
            if "Something went wrong" in t or "Errors Found" in t:
                errs = re.findall(r"Error[^\n]*\n?[^\n]*", t)[:6]
                print("STOPPED:", errs)
                return
        print("gave up after 6 pages")


if __name__ == "__main__":
    main()
