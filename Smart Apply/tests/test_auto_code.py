"""Email codes entered by Smart Apply, no pop-ups (Alex, 2026-12-16: "stop them because they're kind of irritating
me. I want you to fill out the security codes yourself because most of the time I cannot")."""
from __future__ import annotations

import importlib.util
import time
from types import SimpleNamespace

import pytest

from smartapply import auto_code, db, presence, tracker
from smartapply.paths import PROJECT_ROOT


def _app(conn, tmp_path, job_id=1, reason="email_code"):
    wd = tmp_path / f"a{job_id}"
    wd.mkdir(exist_ok=True)
    aid = db.insert_application(conn, job_id=job_id, company="Acme", title="SWE Intern", url="https://x",
                                ats="greenhouse", ats_id="1", role_folder="r", slug="a", workdir=str(wd))
    db.update_application(conn, aid, target_id="T1")
    tracker.needs_human(conn, aid, reason)
    return aid


def test_a_code_step_never_pops_it_goes_on_the_auto_list(cfg, conn, tmp_path):
    aid = _app(conn, tmp_path)
    popped = []
    presence.set_mode(conn, "here")
    got = presence.request(cfg, conn, presence.Need(aid, "code", time.time()), lambda n: popped.append(n) or True,
                           idle=lambda: 0)
    assert got == "auto" and popped == [] and presence.waiting(conn) == []
    assert [d["app_id"] for d in auto_code.pending(conn)] == [aid]
    # a CAPTCHA still pops for him
    assert presence.request(cfg, conn, presence.Need(aid, "captcha", time.time()), lambda n: True,
                            idle=lambda: 0) == "popped"


def test_tick_enters_the_code_and_finishes(cfg, conn, tmp_path):
    aid = _app(conn, tmp_path)
    auto_code.add(conn, aid, time.time() - 60)
    mail = SimpleNamespace(subject="Your Acme security code")
    seen = []

    def enter(app, code, after):
        seen.append((app.id, code, after))
        return "confirmed"
    out = auto_code.tick(cfg, conn, None, lambda i: None, find_code=lambda c, s: ("AB12CD34", mail), enter=enter)
    assert out == [(aid, "confirmed")] and seen == [(aid, "AB12CD34", False)]
    assert auto_code.pending(conn) == []
    ev = [r[0] for r in conn.execute("SELECT detail FROM app_events WHERE app_id=? AND event='code_auto_result'", (aid,))]
    assert ev and "AB12CD34" not in ev[0]                     # the code itself is never stored


def test_no_mail_waits_then_gives_up_without_a_pop_up(cfg, conn, tmp_path):
    aid = _app(conn, tmp_path)
    auto_code.add(conn, aid, time.time())
    t0 = time.time()
    assert auto_code.tick(cfg, conn, None, lambda i: None, find_code=lambda c, s: None, enter=None, now=t0) == []
    assert auto_code.pending(conn)
    later = t0 + 21 * 60
    assert auto_code.tick(cfg, conn, None, lambda i: None, find_code=lambda c, s: None, enter=None, now=later) == \
        [(aid, "no_mail")]
    assert auto_code.pending(conn) == [] and presence.waiting(conn) == []


def test_mid_form_code_refills_and_a_resolved_one_is_dropped(cfg, conn, tmp_path):
    aid = _app(conn, tmp_path, 1, reason="verification_pending")
    other = _app(conn, tmp_path, 2)
    auto_code.add(conn, aid, time.time())
    auto_code.add(conn, other, time.time())
    conn.execute("UPDATE applications SET state='applied' WHERE id=?", (other,))
    refills = []
    out = auto_code.tick(cfg, conn, None, refills.append, find_code=lambda c, s: ("123456", SimpleNamespace(subject="x")),
                         enter=lambda app, code, after: "sent")
    assert sorted(out) == sorted([(aid, "sent"), (other, "resolved")]) and refills == [aid]


def _guard():
    spec = importlib.util.spec_from_file_location("chrome_lane_guard", PROJECT_ROOT / "hooks" / "chrome_lane_guard.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_guard_lets_the_code_step_type_only_the_code(tmp_path):
    g, C = _guard(), "mcp__claude-in-chrome__"
    env = {"SA_CHROME_PHASE": "code", "SA_WORKDIR": str(tmp_path), "SA_CODE": "AB12CD34"}
    ok = lambda tool, inp: g.decide({"tool_name": C + tool, "tool_input": inp}, env)["hookSpecificOutput"][  # noqa: E731
        "permissionDecision"] == "allow"
    assert ok("form_input", {"ref": "e1", "value": "AB12CD34"})
    assert ok("form_input", {"ref": "e1", "value": "C"})
    assert not ok("form_input", {"ref": "e1", "value": "Alex"})
    assert ok("computer", {"action": "type", "text": "AB12CD34"})
    assert not ok("computer", {"action": "type", "text": "hello"})
    assert not ok("computer", {"action": "key", "text": "Return"})
    assert not ok("navigate", {"url": "https://example.com"})
    assert not ok("file_upload", {"paths": [str(tmp_path / "x.pdf")]})
    for _ in range(3):
        assert ok("computer", {"action": "left_click", "ref": "e9"})
    assert not ok("computer", {"action": "left_click", "ref": "e9"})
    # no code given: nothing may be entered
    env.pop("SA_CODE")
    assert not ok("form_input", {"ref": "e1", "value": "AB12CD34"})


PAGE_ONE = """<form><label for=z>Postal code</label><input id=z name=zip value=32601>
<label for=s>Security code</label><input id=s name=security_code><button type=button>Submit application</button></form>"""
PAGE_SPLIT = """<form><input name=postal_code value=32601><p>Enter the 8-character code</p>""" + "".join(
    f'<input id="security-input-{i}" maxlength=1 aria-label="security code character {i + 1}">' for i in range(8)) + \
    """<button type=button>Submit application</button></form>"""


@pytest.mark.parametrize("html", [PAGE_ONE, PAGE_SPLIT])
def test_type_code_fills_the_code_boxes_and_never_the_zip(html):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch(channel="chrome", headless=True)
        try:
            page = b.new_page()
            page.set_content(html)
            assert auto_code.type_code(page, "AB12CD34")
            assert page.evaluate("() => (document.querySelector('[name=zip],[name=postal_code]')||{}).value") == "32601"
        finally:
            b.close()


def test_a_code_job_whose_tab_is_gone_is_refilled(cfg, conn, tmp_path):
    aid = _app(conn, tmp_path)
    db.update_application(conn, aid, target_id=None)
    auto_code.add(conn, aid, time.time())
    refills = []
    out = auto_code.tick(cfg, conn, None, refills.append, find_code=lambda c, s: pytest.fail("no mail read"), enter=None)
    assert out == [(aid, "refill")] and refills == [aid] and auto_code.pending(conn) == []


def test_tabs_on_the_code_list_are_never_closed(cfg, conn, tmp_path):
    from smartapply import tabs

    class Ch:
        closed: list = []
        def is_running(self): return True
        def list_tabs(self): return [{"id": "T1", "url": "https://x", "type": "page"}]
        def close_tab(self, tid): self.closed.append(tid); return True
    aid = _app(conn, tmp_path)
    conn.execute("UPDATE app_events SET ts='2026-01-01T00:00:00+00:00' WHERE app_id=?", (aid,))   # long expired
    auto_code.add(conn, aid, time.time())
    ch = Ch()
    tabs.lifecycle_tick(cfg, conn, ch, free_gb=lambda: 1.0)
    assert ch.closed == []
