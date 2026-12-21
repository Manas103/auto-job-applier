"""PreToolUse hook for the Claude in Chrome lane (chrome_lane.py; Lever, Workable, SmartRecruiters, iCIMS filled in
Alex's own Chrome, 2026-12-02).

Fences, decided here and not by the model:
- only Claude in Chrome browser tools, plus Read/Write inside this application's workdir (SA_WORKDIR) and
  StructuredOutput; everything else is denied (no shell, no web fetch, no other files);
- javascript_tool only to set document.title (the tab label Smart Apply finds the window by), or the exact text
  `SA_READ_FORM`, which this hook swaps for Smart Apply's own read-only form script (review_watch.SNAPSHOT_JS; speed
  test 2026-12-15: one call reads the whole page instead of field by field). Run as `post`, the hook saves every
  such read to SA_WORKDIR/page_reads.jsonl straight from the tool's response, so the checks get the page's own read
  even in his Chrome, not the session's copy of it;
- never the Enter/Return key, never a newline typed into a field, never a password or OAuth page;
- phase "fill" (SA_CHROME_PHASE): no tab closing beyond the lane's own, no browser switching;
- phase "submit": no typing, no form_input, no uploads, no navigation, no javascript beyond the title, and at most
  one click (counted in SA_WORKDIR/.submit_clicks): the click on the form's submit button that the gate allowed.

Exit code 0 always; the decision is in the JSON on stdout (a hook crash must not become an allow).
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

CHROME = "mcp__claude-in-chrome__"
FILL_TOOLS = {"select_browser", "list_connected_browsers", "tabs_context_mcp", "tabs_create_mcp", "navigate",
              "computer", "find", "form_input", "get_page_text", "read_page", "file_upload", "javascript_tool",
              "browser_batch"}
SUBMIT_TOOLS = {"select_browser", "tabs_context_mcp", "computer", "find", "get_page_text", "read_page",
                "javascript_tool", "tabs_close_mcp"}
# the code step (Alex, 2026-12-16): only the emailed code (SA_CODE) may be typed, at most three clicks
CODE_TOOLS = {"select_browser", "tabs_context_mcp", "computer", "find", "get_page_text", "read_page",
              "javascript_tool", "form_input"}
CODE_CLICKS = 3
TITLE_JS = re.compile(r"""^\s*document\.title\s*=\s*(['"])[^'"\\]{1,160}\1\s*;?\s*$""")
READ_TOKEN = "SA_READ_FORM"
READ_MARK = "__SA_READ__"
READ_END = "__SA_END__"
READ_RX = re.compile(r"^SA_READ_FORM(?:\s+(\d{1,2}))?$")
# Claude in Chrome cuts every javascript_tool result at 1000 characters (Meta 2026-12-15: the read came back
# "...Acceptable f[TRUNCATED]"), so a read is returned in parts: SA_READ_FORM = part 1 of N (a fresh read),
# SA_READ_FORM 2 .. N = the rest of that same read, kept in the page. Fields only; the page's text lines are added
# only when the page has almost no fields (Workday's Review page), up to 3000 characters.
READ_PART = 900


SEARCH_TOKEN = "SA_SEARCH_ENTER"
# Workday prompt lists (School, Skills, ...) search only on Enter, which the guard never allows (Intel 2026-12-15:
# "No Items" for every school query). SA_SEARCH_ENTER sends Enter key events to the focused element only when it is
# an <input> outside any <form> marked as a search box (Actions.press_search's rule), so it can never submit a form
# (a script's key events do not submit forms in any case). Measured on Intel's tab: the school list appeared.
SEARCH_JS = ("(() => { const e = document.activeElement;"
             " if (!e || e.tagName !== 'INPUT' || e.closest('form')) return '__SA_ENTER__ refused: the focused element is"
             " not a search box outside a form (click the search box first)';"
             " const s = (e.getAttribute('enterkeyhint') || '').toLowerCase() === 'search' ||"
             " /search/i.test(e.getAttribute('placeholder') || '') || (e.getAttribute('type') || '') === 'search';"
             " if (!s) return '__SA_ENTER__ refused: the focused input is not marked as a search box';"
             " for (const t of ['keydown', 'keypress', 'keyup']) e.dispatchEvent(new KeyboardEvent(t, {key: 'Enter',"
             " code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}));"
             " return '__SA_ENTER__ ok: results load in about 2 s'; })()")


def read_part(code: str) -> int | None:
    """The part number a javascript text asks for (1 for plain SA_READ_FORM), or None when it is not a read."""
    m = READ_RX.match(str(code or "").strip())
    return int(m.group(1) or 1) if m else None


def read_script(part: int = 1) -> str:
    """review_watch.SNAPSHOT_JS (read from the source file: no package import in a hook that runs on every call),
    wrapped to return one part: `__SA_READ__<id>:<k>/<n>:<json slice>__SA_END__`."""
    src = (Path(__file__).resolve().parent.parent / "smartapply" / "review_watch.py").read_text(encoding="utf-8")
    m = re.search(r'SNAPSHOT_JS = r"""(.*?)"""', src, re.S)
    if not m:
        raise RuntimeError("SNAPSHOT_JS not found")
    k = max(1, int(part))
    fresh = ("const o = JSON.parse(" + m.group(1).strip() + ");"
             " if (o.fields.length >= 3) { o.lines = []; } else { let c = 0;"
             " o.lines = o.lines.filter(x => (c += x.length + 3) <= 3000); }"
             " window.__saRead = {id: Math.random().toString(36).slice(2, 7), s: JSON.stringify(o)};")
    return ("(() => {"
            + (fresh if k == 1 else "")
            + f" const r = window.__saRead; if (!r) return '{READ_MARK}none:{k}/0:{READ_END}';"
            + f" const n = Math.max(1, Math.ceil(r.s.length / {READ_PART}));"
            + f" return '{READ_MARK}' + r.id + ':{k}/' + n + ':' + r.s.slice({(k - 1) * READ_PART}, {k * READ_PART})"
            + f" + '{READ_END}'; }})()")


ENTER = re.compile(r"^(enter|return|kp_enter)$", re.I)
SENSITIVE_URL = re.compile(r"accounts\.google\.com|login\.microsoftonline|appleid\.apple|/oauth|/authorize\?", re.I)
CLICKS = {"left_click", "double_click", "triple_click", "right_click", "left_click_drag"}


def _out(allow: bool, why: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow" if allow else "deny",
                                   "permissionDecisionReason": why}}


def _inside(path: str, root: str) -> bool:
    try:
        return bool(root) and Path(path).resolve().is_relative_to(Path(root).resolve())
    except (OSError, ValueError):
        return False


def _check_code_step(short: str, inp: dict, workdir: str, code: str) -> str | None:
    if not code:
        return "no code was given to this step"
    if short == "form_input":
        v = str(inp.get("value") if inp.get("value") is not None else "")
        if v != code and not (len(v) == 1 and v in code):
            return "only the emailed code may be entered"
    if short == "computer":
        action = str(inp.get("action") or "")
        text = str(inp.get("text") or "")
        if action == "type" and text != code and not (len(text) == 1 and text in code):
            return "only the emailed code may be typed"
        if action == "key":
            return "no keys in the code step"
        if action in CLICKS:
            counter = Path(workdir) / ".code_clicks"
            n = int(counter.read_text() or "0") if counter.exists() else 0
            if n >= CODE_CLICKS:
                return f"the code step allows {CODE_CLICKS} clicks"
            counter.write_text(str(n + 1))
    return None


def _check_action(name: str, inp: dict, phase: str, workdir: str, code: str = "") -> str | None:
    """Reason to deny one browser action, or None."""
    short = name[len(CHROME):] if name.startswith(CHROME) else name
    allowed = SUBMIT_TOOLS if phase == "submit" else CODE_TOOLS if phase == "code" else FILL_TOOLS
    if short not in allowed:
        return f"{short} is not allowed in the {phase} step"
    if short == "tabs_close_mcp":
        # Alex, 2026-12-16 ("exit them when we don't need them"): in his own Chrome only Claude in Chrome can close
        # the finished tab. Only in the submit step, only after its one click, and only once.
        clicks = Path(workdir) / ".submit_clicks"
        closes = Path(workdir) / ".tab_closes"
        if phase != "submit" or not clicks.exists() or int(clicks.read_text() or "0") < 1:
            return "a tab may be closed only after the submit click"
        if closes.exists():
            return "only one tab may be closed"
        closes.write_text("1")
    if short == "javascript_tool":
        code = str(inp.get("text") or inp.get("code") or inp.get("script") or "")
        if not TITLE_JS.match(code) and read_part(code) is None and code.strip() != SEARCH_TOKEN:
            return "javascript may only set document.title or run SA_READ_FORM (or SA_READ_FORM <part>) or SA_SEARCH_ENTER"
    if phase == "code" and short in ("form_input", "computer"):
        why = _check_code_step(short, inp, workdir, code)
        if why:
            return why
        if short == "form_input":
            return None
    if short == "navigate" and SENSITIVE_URL.search(str(inp.get("url") or "")):
        return "sign-in / OAuth pages are Alex's"
    if short == "file_upload":
        paths = inp.get("paths") or inp.get("files") or ([inp.get("path")] if inp.get("path") else [])
        if not paths or not all(_inside(str(p), workdir) for p in paths):
            return "uploads only from this application's folder"
    if short == "computer":
        action = str(inp.get("action") or "")
        text = str(inp.get("text") or "")
        if action == "key" and any(ENTER.match(k.strip()) for k in re.split(r"[+\s]", text) if k.strip()):
            return "never press Enter"
        if action == "type" and ("\n" in text or "\r" in text):
            return "never type a newline"
        if phase == "submit":
            if action == "type" or action == "key":
                return "no typing in the submit step"
            if action in CLICKS:
                counter = Path(workdir) / ".submit_clicks"
                n = int(counter.read_text() or "0") if counter.exists() else 0
                if n >= 1:
                    return "the submit step allows exactly one click"
                counter.write_text(str(n + 1))
    if short == "browser_batch":
        for step in inp.get("actions") or inp.get("steps") or []:
            if isinstance(step, dict):
                why = _check_action(str(step.get("tool") or step.get("name") or ""), step.get("input") or step.get("args") or {},
                                    phase, workdir, code)
                if why:
                    return f"in batch: {why}"
    return None


def decide(data: dict, env: dict) -> dict:
    name = str(data.get("tool_name") or "")
    inp = data.get("tool_input") or {}
    phase = env.get("SA_CHROME_PHASE", "fill")
    workdir = env.get("SA_WORKDIR", "")
    if name == "StructuredOutput":
        return _out(True, "result")
    if name in ("Read", "Write"):
        path = str(inp.get("file_path") or "")
        if _inside(path, workdir):
            return _out(True, "application folder")
        return _out(False, f"{name} only inside this application's folder")
    if not name.startswith(CHROME):
        return _out(False, f"the Chrome lane may not use {name}")
    why = _check_action(name, inp, phase, workdir, env.get("SA_CODE", ""))
    out = _out(why is None, why or "browser tool")
    if why is None:
        swapped = _swap_read(name, inp)
        if swapped is not None:
            out["hookSpecificOutput"]["updatedInput"] = swapped
    return out


def _swap_read(name: str, inp: dict) -> dict | None:
    """The tool input with every `SA_READ_FORM [k]` javascript replaced by the read script (top level or in a batch)."""
    short = name[len(CHROME):] if name.startswith(CHROME) else name
    if short == "javascript_tool":
        if str(inp.get("text") or "").strip() == SEARCH_TOKEN:
            return {**inp, "text": SEARCH_JS}
        k = read_part(inp.get("text"))
        return {**inp, "text": read_script(k)} if k else None
    if short == "browser_batch":
        steps, changed = [], False
        for st in inp.get("actions") or []:
            if isinstance(st, dict) and str(st.get("name") or "").replace(CHROME, "") == "javascript_tool":
                if str((st.get("input") or {}).get("text") or "").strip() == SEARCH_TOKEN:
                    st = {**st, "input": {**st["input"], "text": SEARCH_JS}}
                    changed = True
                    steps.append(st)
                    continue
                k = read_part((st.get("input") or {}).get("text"))
                if k:
                    st = {**st, "input": {**st["input"], "text": read_script(k)}}
                    changed = True
            steps.append(st)
        if changed:
            return {**inp, "actions": steps}
    return None


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, (list, tuple)):
        for v in x:
            yield from _strings(v)


PART_RX = re.compile(re.escape(READ_MARK) + r"([a-z0-9]+):(\d+)/(\d+):(.*?)" + re.escape(READ_END), re.S)


def capture(data: dict, env: dict) -> int:
    """PostToolUse: the parts of page reads in this tool's response, kept in SA_WORKDIR/page_read_parts.json until a
    read is whole, then appended to SA_WORKDIR/page_reads.jsonl. Returns the number of whole reads saved."""
    workdir = env.get("SA_WORKDIR", "")
    if not workdir:
        return 0
    resp = data.get("tool_response")
    if isinstance(resp, str):
        try:
            resp = json.loads(resp)
        except ValueError:
            pass
    found = []
    for s in _strings(resp):
        for m in PART_RX.finditer(s):
            if m.group(1) != "none" and int(m.group(3)) > 0:
                found.append((m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)))
    if not found:
        return 0
    import time
    store = Path(workdir) / "page_read_parts.json"
    try:
        parts = json.loads(store.read_text(encoding="utf-8")) if store.exists() else {}
    except ValueError:
        parts = {}
    for rid, k, n, body in found:
        if body.startswith('"') and body.endswith('"') and k == n == 1:
            try:                                   # a whole read returned as a JSON string
                body = json.loads(body)
            except ValueError:
                pass
        e = parts.setdefault(rid, {"n": n, "parts": {}, "ts": time.time()})
        e["parts"][str(k)] = body
    saved = 0
    for rid in list(parts):
        e = parts[rid]
        if len(e["parts"]) >= e["n"] and all(str(i) in e["parts"] for i in range(1, e["n"] + 1)):
            try:
                obj = json.loads("".join(e["parts"][str(i)] for i in range(1, e["n"] + 1)))
            except ValueError:
                obj = None
            del parts[rid]
            if isinstance(obj, dict) and "fields" in obj:
                obj["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
                obj["phase"] = env.get("SA_CHROME_PHASE", "fill")
                with open(Path(workdir) / "page_reads.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps(obj, ensure_ascii=False) + "\n")
                saved += 1
        elif time.time() - float(e.get("ts") or 0) > 3600:
            del parts[rid]                         # a read whose rest was never fetched
    store.write_text(json.dumps(parts, ensure_ascii=False), encoding="utf-8")
    return saved


def main() -> int:
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        data = {}
    if len(sys.argv) > 1 and sys.argv[1] == "post":
        try:
            capture(data, dict(os.environ))
        except Exception:  # noqa: BLE001  (a failed capture never blocks the session)
            pass
        return 0
    try:
        out = decide(data, dict(os.environ))
    except Exception as e:  # noqa: BLE001
        out = _out(False, f"guard error: {e}")
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
