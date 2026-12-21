"""Polite HTTP for the career-site watch readers (SmartRecruiters, Oracle HCM, Eightfold, Jibe, Rippling, Radancy and the
single-company sites): calls to one host are spaced `MIN_GAP_S` apart across threads, and `Session` keeps cookies for
the sites that hand out a session cookie or CSRF token before their search API answers (Eightfold, Apple). No logins,
no CAPTCHA handling: a bot wall is an HttpError like any other and the board backs off."""

from __future__ import annotations

import http.cookiejar
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..util import DEFAULT_UA, HttpError, http_get, http_post_json

MIN_GAP_S = 2.0

_sleep = time.sleep
_lock = threading.Lock()
_last: dict[str, float] = {}


def wait_turn(url: str, min_gap_s: float | None = None) -> None:
    """Block until `min_gap_s` has passed since the last call to this URL's host."""
    gap_s = MIN_GAP_S if min_gap_s is None else float(min_gap_s)
    host = urllib.parse.urlsplit(url).netloc.lower()
    with _lock:
        wait = gap_s - (time.monotonic() - _last.get(host, 0.0))
        if wait > 0:
            _sleep(wait)
        _last[host] = time.monotonic()


def get(url: str, *, headers: dict | None = None, timeout: int = 60) -> bytes:
    wait_turn(url)
    return http_get(url, headers=headers, timeout=timeout)


def post_json(url: str, body: dict, *, headers: dict | None = None, timeout: int = 60) -> bytes:
    wait_turn(url)
    return http_post_json(url, body, headers=headers, timeout=timeout)


def get_json(fetch, url: str, **kw):
    return json.loads(fetch(url, **kw).decode("utf-8", errors="replace"))


class Session:
    """A cookie-keeping client with the same paced get/post as above. Response headers of the last call are kept in
    `last_headers` (Apple sends its CSRF token in one)."""

    def __init__(self) -> None:
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.last_headers: dict[str, str] = {}

    def _open(self, req: urllib.request.Request, url: str, timeout: int) -> bytes:
        wait_turn(url)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                self.last_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.read()
        except urllib.error.HTTPError as e:
            raise HttpError(url, e.code, f"HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise HttpError(url, None, f"URL error: {e.reason}") from e
        except TimeoutError as e:
            raise HttpError(url, None, "timeout") from e

    def get(self, url: str, *, headers: dict | None = None, timeout: int = 60) -> bytes:
        hdrs = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
        hdrs.update(headers or {})
        return self._open(urllib.request.Request(url, headers=hdrs), url, timeout)

    def post_json(self, url: str, body: dict, *, headers: dict | None = None, timeout: int = 60) -> bytes:
        hdrs = {"User-Agent": DEFAULT_UA, "Accept": "application/json", "Content-Type": "application/json"}
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
        return self._open(req, url, timeout)
