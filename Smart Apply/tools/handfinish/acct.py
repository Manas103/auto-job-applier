"""Type a vault password into a SmartApply Chrome field without ever printing it.
usage: acct.py has  <ats> <tenant>
       acct.py type <title-substr> <css> <ats> <tenant> [--new]   (--new: create+store one if the vault has none)"""
import sys
sys.path.insert(0, r"C:\Users\Alex\Downloads\Auto Job Applier\Smart Apply")
from smartapply import vault
cmd, rest = sys.argv[1], sys.argv[2:]
if cmd == "has":
    print("vault password:", "yes" if vault.get_password(rest[0], rest[1]) else "no",
          "| default set:", "yes" if vault.get_default_password() else "no")
    sys.exit()
title, css, ats, tenant = rest[:4]
pw = vault.get_password(ats, tenant)
if not pw:
    if "--new" not in rest:
        sys.exit("no vault password for %s/%s" % (ats, tenant))
    rules = [{"name": "MIN_LENGTH", "value": 8}, {"name": "MAX_LENGTH", "value": 20}, {"name": "MUST_UPPERCASE", "value": 1},
             {"name": "MUST_LOWERCASE", "value": 1}, {"name": "MUST_NUMERIC", "value": 1}, {"name": "MUST_SPECIAL", "value": 1}]
    pw = vault.new_account_password(rules)
    vault.set_password(ats, tenant, pw)
    from smartapply import db
    from smartapply.config import load_config
    from pathlib import Path
    conn = db.connect(Path(r"C:\Users\Alex\Downloads\Auto Job Applier\Smart Apply\data\smartapply.sqlite3"))
    if conn is not None:
        db.upsert_account(conn, ats, tenant, "alex.doe@example.com", note="created by smartapply (hand finish)")
        conn.commit()
    print("new password created and stored in vault")
from playwright.sync_api import sync_playwright
with sync_playwright() as p_:
    b = p_.chromium.connect_over_cdp("http://127.0.0.1:%d" % int(open(__import__("os").path.join(__import__("os").environ["LOCALAPPDATA"], "SmartApply", "ChromeProfile", "DevToolsActivePort")).read().split()[0]) + "")
    pg = [p for c in b.contexts for p in c.pages if title.lower() in ((p.title() or "") + p.url).lower()][0]
    loc = pg.locator(css).first
    loc.click(); loc.press("Control+A"); loc.press("Delete"); pg.keyboard.type(pw, delay=20)
    print("typed %d chars into %s" % (len(pw), css))
