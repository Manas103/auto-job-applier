"""Fill a SuccessFactors (career site) form by field label. usage: sf_fill.py <title-substr> <answers.json>"""
import json, re, sys, time
from playwright.sync_api import sync_playwright
LABELS = """() => [...document.querySelectorAll('input[id$=":_txtFld"], input[id$=":_input"]')].filter(e=>e.offsetParent).map(e => {
  let l = document.querySelector('label[for="'+CSS.escape(e.id)+'"]'); let t = l ? l.innerText : (e.getAttribute('aria-label')||'');
  if (!t) { let x=e; for (let k=0;k<6&&x;k++){ x=x.parentElement; const lb=x&&x.querySelector('label'); if(lb){t=lb.innerText;break;} } }
  return [e.id, t.replace(/[*\u00a0]/g,' ').replace(/\s+/g,' ').trim()] })"""
PICK = """rx => { const r=new RegExp(rx,'i'); const els=[...document.querySelectorAll('[role=option], [role=listbox] li')].filter(e=>e.offsetParent && r.test(e.innerText.replace(/\s+/g,' ').trim()));
  if(!els.length) return null; const e=els[els.length-1]; e.scrollIntoView({block:'center'});
  ['mouseover','mousedown','mouseup','click'].forEach(t=>e.dispatchEvent(new MouseEvent(t,{bubbles:true}))); return e.innerText.trim() }"""
RADIO = """([q, ans]) => { const r=new RegExp(q,'i'); const anchors=[...document.querySelectorAll('[role=radio]')].filter(e=>e.offsetParent);
  for (const a of anchors) { let x=a; for(let k=0;k<6&&x;k++){ x=x.parentElement; if(x&&x.innerText.length>40) break; }
    if (x && r.test(x.innerText) && a.innerText.trim()===ans) { a.click(); return a.getAttribute('aria-checked'); } } return null }"""
title, spec = sys.argv[1], json.load(open(sys.argv[2], encoding="utf-8"))
with sync_playwright() as pw:
    b = pw.chromium.connect_over_cdp("http://127.0.0.1:%d" % int(open(__import__("os").path.join(__import__("os").environ["LOCALAPPDATA"], "SmartApply", "ChromeProfile", "DevToolsActivePort")).read().split()[0]) + "")
    p = [p for c in b.contexts for p in c.pages if title.lower() in (p.title() or "").lower()][0]
    fields = p.evaluate(LABELS)
    for lab_rx, val in spec.get("fields", {}).items():
        hit = [i for i, t in fields if re.search(lab_rx, t, re.I)]
        if not hit:
            print("NO FIELD", lab_rx); continue
        loc = p.locator(f"[id='{hit[0]}']")
        if hit[0].endswith(":_txtFld"):
            loc.fill(val); loc.dispatch_event("change"); loc.blur(); print(lab_rx, "=", loc.input_value())
        else:
            loc.scroll_into_view_if_needed(); loc.click(); time.sleep(0.5); loc.press("ArrowDown"); time.sleep(1)
            r = p.evaluate(PICK, val); time.sleep(0.6)
            if r is None: p.keyboard.press("Escape")
            print(lab_rx, "->", r, "|", loc.input_value())
    for q, ans in spec.get("radios", {}).items():
        print("radio", q, p.evaluate(RADIO, [q, ans]))
    left = p.evaluate("[...document.querySelectorAll('input[aria-required=true]')].filter(e=>e.offsetParent&&!e.value).map(e=>e.id)")
    print("empty required:", left)
