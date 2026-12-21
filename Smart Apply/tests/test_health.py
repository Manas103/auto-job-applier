"""health.py: login outage detection, skipped runs while down, infrastructure retries (2026-12-15)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from smartapply import health


class Cfg(SimpleNamespace):
    pass


@pytest.fixture()
def cfg(tmp_path, monkeypatch):
    c = Cfg(data_dir=tmp_path, logs_dir=tmp_path / "logs", claude=SimpleNamespace(get=lambda k, d=None: d))
    monkeypatch.setattr("smartapply.notify.toast", lambda *a, **k: True)
    return c


def test_auth_failure_marks_down_and_success_marks_up(cfg):
    bad = SimpleNamespace(ok=False, subtype="success", result_text="Failed to authenticate: this login reached its "
                          "time limit and cannot be renewed", stderr_tail="")
    health.note_result(cfg, bad)
    assert health.auth_down(cfg)
    health.note_result(cfg, SimpleNamespace(ok=True, subtype="success", result_text="OK", stderr_tail=""))
    assert not health.auth_down(cfg)


def test_ordinary_failure_does_not_mark_down(cfg):
    health.note_result(cfg, SimpleNamespace(ok=False, subtype="error_max_turns", result_text="ran out", stderr_tail=""))
    assert not health.auth_down(cfg)


def test_run_claude_skips_while_down(cfg, tmp_path):
    from smartapply.claude_runner import run_claude
    health.mark(cfg, "down", "test")
    full = SimpleNamespace(**vars(cfg))
    full.claude = SimpleNamespace(cmd=["does-not-exist.exe"], get=lambda k, d=None: d)
    res = run_claude(full, prompt="x", cwd=tmp_path, log_path=tmp_path / "l.log", model="m", timeout_s=5)
    assert res.subtype == "auth_down" and not res.ok


@pytest.mark.parametrize("reason,infra", [
    ("crash: HttpError: HTTP 429 (https://asml.wd3.myworkdayjobs.com/x)", True),
    ("crash: TimeoutError: BrowserType.connect_over_cdp: Timeout 15000ms exceeded.", True),
    ("crash: InfraError: auth_down: the Claude login expired", True),
    ("answer writer failed: success", True),
    ("crash: HttpError: HTTP 403 (https://centene.wd5.myworkdayjobs.com/x)", False),
    ("crash: PostingGone: not found", False),
    ("unanswered_required", False),
])
def test_is_infra(reason, infra):
    assert health.is_infra(reason) is infra


def test_requeue_ladder(tmp_path, cfg, monkeypatch):
    from smartapply import db
    conn = db.connect(tmp_path / "t.sqlite3")
    monkeypatch.setattr("smartapply.submit.paused", lambda: False)
    aid = db.insert_application(conn, job_id=1, company="ASML", title="Intern", url="https://x", ats="workday", role_folder="r", slug="s1",
                                workdir=str(tmp_path / "w"), state="failed",
                                reason="crash: HttpError: HTTP 429 (https://asml.wd3.myworkdayjobs.com/x)")
    got = []
    now = datetime.now() + timedelta(minutes=11)
    assert health.requeue_stranded(cfg, conn, got.append, now=now) == [aid]
    assert got == [aid]
    row = db.application_by_id(conn, aid)
    assert row["state"] == "queued"
    # the next retry waits for the second rung (30 min)
    db.update_application(conn, aid, state="failed", reason="crash: HttpError: HTTP 429 (x)")
    assert health.requeue_stranded(cfg, conn, got.append, now=datetime.now() + timedelta(minutes=5)) == []
    assert health.requeue_stranded(cfg, conn, got.append, now=datetime.now() + timedelta(minutes=31)) == [aid]


def test_tab_gone_is_stranded(tmp_path, cfg):
    from smartapply import db
    conn = db.connect(tmp_path / "t.sqlite3")
    aid = db.insert_application(conn, job_id=2, company="X", title="Intern", url="https://x", ats="greenhouse", role_folder="r", slug="s2",
                                workdir=str(tmp_path / "w"), state="ready_for_review")
    db.add_event(conn, aid, "auto_submit_skipped", detail={"why": "tab gone"})
    assert [(a.id, w) for a, w in health.stranded(conn)] == [(aid, "tab gone")]
    db.add_event(conn, aid, "auto_submit_held", detail={"why": ["answer check before typing: flagged"]})
    assert health.stranded(conn) == []


def test_tab_gone_review_app_is_refilled_through_drafted(tmp_path, cfg, monkeypatch):
    """ready_for_review -> queued is not a legal move (2026-12-15 restart: 25 refused); a held Review tab refills."""
    from smartapply import db
    conn = db.connect(tmp_path / "t.sqlite3")
    monkeypatch.setattr("smartapply.submit.paused", lambda: False)
    aid = db.insert_application(conn, job_id=3, company="X", title="Intern", url="https://x", ats="greenhouse", role_folder="r",
                                slug="s3", workdir=str(tmp_path / "w"), state="ready_for_review")
    db.add_event(conn, aid, "auto_submit_skipped", detail={"why": "tab gone"})
    got = []
    assert health.requeue_stranded(cfg, conn, got.append, now=datetime.now() + timedelta(hours=2), ignore_ladder=True) == [aid]
    assert got == [aid] and db.application_by_id(conn, aid)["state"] == "drafted"
