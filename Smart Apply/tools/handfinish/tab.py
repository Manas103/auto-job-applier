"""Drive one SmartApply Chrome tab over CDP (never submits).
usage: tab.py list
       tab.py snap  <title-substr> [--all]
       tab.py js    <title-substr> <javascript expression>
       tab.py fill  <title-substr> <css> <text>
       tab.py type  <title-substr> <css> <text>        (click + keyboard typing)
       tab.py click <title-substr> <css-or-text=...>
       tab.py press <title-substr> <key>
       tab.py shot  <title-substr> <out.png>
"""
import json, sys, re
from playwright.sync_api import sync_playwright

import os as _os
PORT = int(open(_os.path.join(_os.environ["LOCALAPPDATA"], "SmartApply", "ChromeProfile", "DevToolsActivePort")).read().split()[0])
SNAP_JS = r"""
(all) => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return (r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none') || (e.type==='checkbox'||e.type==='radio'||e.type==='file'); };
  const txt = e => (e ? (e.innerText || e.textContent || '').replace(/\s+/g,' ').trim() : '');
  const labelOf = e => {
    let l = '';
    if (e.getAttribute('aria-label')) l = e.getAttribute('aria-label');
    const lb = e.getAttribute('aria-labelledby');
    if (!l && lb) l = lb.split(/\s+/).map(id => txt(document.getElementById(id))).join(' ');
    if (!l && e.id) { const f = document.querySelector('label[for="'+CSS.escape(e.id)+'"]'); if (f) l = txt(f); }
    if (!l) { const f = e.closest('label'); if (f) l = txt(f); }
    if (!l) { const fs = e.closest('fieldset'); if (fs) l = txt(fs.querySelector('legend')); }
    if (!l) { const g = e.closest('[data-automation-id^="formField"]'); if (g) l = txt(g.querySelector('label')); }
    if (!l) l = e.getAttribute('placeholder') || e.name || '';
    return l.slice(0, 140);
  };
  const out = [];
  const els = document.querySelectorAll('input, textarea, select, button, [role=combobox], [role=radio], [role=checkbox], [role=listbox], [data-automation-id=promptOption], [role=option]');
  for (const e of els) {
    if (!vis(e)) continue;
    if (e.tagName === 'INPUT' && ['hidden'].includes(e.type)) continue;
    const tag = e.tagName.toLowerCase();
    let val = '';
    if (tag === 'select') val = e.options[e.selectedIndex] ? e.options[e.selectedIndex].text : '';
    else if (e.type === 'checkbox' || e.type === 'radio') val = e.checked ? 'CHECKED' : '';
    else if (e.type === 'password') val = e.value ? '<password set, hidden>' : '';
    else if ('value' in e) val = e.value;
    if (e.getAttribute('aria-checked')) val = 'aria-checked=' + e.getAttribute('aria-checked');
    if (tag === 'button' || e.getAttribute('role') === 'option' || e.getAttribute('data-automation-id') === 'promptOption') val = txt(e).slice(0, 80);
    const req = e.required || e.getAttribute('aria-required') === 'true' || /\*/.test(labelOf(e));
    const inv = e.getAttribute('aria-invalid') === 'true';
    if (!all && tag === 'button' && !/next|continue|save|review|submit|apply|sign|create|add|select|upload|yes|no/i.test(val)) continue;
    let sel = '';
    if (e.id) sel = '#' + CSS.escape(e.id);
    else if (e.getAttribute('data-automation-id')) sel = '[data-automation-id="' + e.getAttribute('data-automation-id') + '"]';
    else if (e.name) sel = tag + '[name="' + e.name + '"]';
    out.push([tag + (e.type ? ':' + e.type : '') + (e.getAttribute('role') ? '/' + e.getAttribute('role') : ''), sel, labelOf(e), val ? String(val).slice(0, 80) : '', (req ? 'REQ' : '') + (inv ? ' INVALID' : '')]);
  }
  const errs = [...document.querySelectorAll('[role=alert], [data-automation-id=errorMessage], .error, .field-error, [class*="error-message"], [class*="ErrorMessage"]')]
      .filter(vis).map(txt).filter(Boolean).slice(0, 15);
  const heads = [...document.querySelectorAll('h1,h2,h3,[data-automation-id=progressBarActiveStep]')].filter(vis).map(txt).filter(Boolean).slice(0, 6);
  return {url: location.href, title: document.title, heads, errs, fields: out};
}
"""


LOCK_JS = """t => {
  window.__lockedTitle = t;
  let el = document.querySelector('title'); if (!el) { el = document.createElement('title'); document.head.appendChild(el); }
  el.textContent = t;
  try { Object.defineProperty(document, 'title', {configurable: true, get() { return window.__lockedTitle; }, set(v) {} }); } catch (e) {}
  if (!window.__lockObs) { window.__lockObs = new MutationObserver(() => { const e = document.querySelector('title');
      if (e && e.textContent !== window.__lockedTitle) e.textContent = window.__lockedTitle; });
    window.__lockObs.observe(document.head, {subtree: true, childList: true, characterData: true}); }
}"""


def page_for(b, sub):
    pages = [p for c in b.contexts for p in c.pages]
    m = [p for p in pages if sub.lower() in (p.title() or '').lower() or sub.lower() in p.url.lower()]
    if not m:
        sys.exit(f"no tab matches {sub!r}: " + " | ".join((p.title() or p.url)[:60] for p in pages))
    if len(m) > 1:
        print(f"[{len(m)} tabs match; using the first]", file=sys.stderr)
    return m[0]


def main():
    cmd = sys.argv[1]
    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}", timeout=30000)
        if cmd == "list":
            for c in b.contexts:
                for p in c.pages:
                    print((p.title() or '')[:110], "|", p.url[:90])
            return
        p = page_for(b, sys.argv[2])
        if cmd == "snap":
            all_ = "--all" in sys.argv
            r = p.evaluate(SNAP_JS, all_)
            # include same-origin iframes
            for f in p.frames[1:]:
                try:
                    fr = f.evaluate(SNAP_JS, all_)
                    if fr["fields"]:
                        r["fields"].append(["--frame--", f.url[:80], "", "", ""])
                        r["fields"] += fr["fields"]
                except Exception:
                    pass
            print("URL:", r["url"][:150]); print("TITLE:", r["title"]); print("HEADS:", r["heads"]); print("ERRS:", r["errs"])
            for f in r["fields"]:
                print(" | ".join(f))
        elif cmd == "js":
            print(json.dumps(p.evaluate(sys.argv[3]), indent=1, default=str)[:6000])
        elif cmd == "fill":
            p.locator(sys.argv[3]).first.fill(sys.argv[4]); p.locator(sys.argv[3]).first.dispatch_event("change"); p.locator(sys.argv[3]).first.blur()
            print("ok")
        elif cmd == "type":
            loc = p.locator(sys.argv[3]).first
            loc.click(); loc.press("Control+A"); loc.press("Delete"); p.keyboard.type(sys.argv[4], delay=30)
            print("ok")
        elif cmd == "click":
            t = sys.argv[3]
            loc = p.get_by_text(t[5:], exact=True).first if t.startswith("text=") else p.locator(t).first
            loc.scroll_into_view_if_needed(); loc.click(timeout=10000)
            print("ok")
        elif cmd == "pick":   # Workday-style dropdown: open the button, click the exact option, read back
            for i in range(3, len(sys.argv) - 1, 2):
                css, opt = sys.argv[i], sys.argv[i + 1]
                btn = p.locator(css).first
                btn.scroll_into_view_if_needed(); btn.click(timeout=10000); p.wait_for_timeout(600)
                p.locator("[role=option]").filter(has_text=re.compile("^\\s*" + re.escape(opt) + "\\s*$")).first.click(timeout=10000)
                p.wait_for_timeout(500)
                print(css, "->", (btn.inner_text() or "").strip()[:80])
        elif cmd == "check":
            loc = p.locator(sys.argv[3]).first
            if not loc.is_checked():
                loc.click(force=True)
            print("checked:", loc.is_checked())
        elif cmd == "label":
            t = sys.argv[3]
            p.evaluate(LOCK_JS, t)
            print("labeled", t)
        elif cmd == "press":
            p.keyboard.press(sys.argv[3]); print("ok")
        elif cmd == "shot":
            p.screenshot(path=sys.argv[3]); print(sys.argv[3])


if __name__ == "__main__":
    main()
