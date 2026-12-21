"""Daily random review PDF (Alex, 2026-12-16: "are jobs chosen at random throughout the day to be in the review pdf
... If not, then do so")."""
from __future__ import annotations

from datetime import datetime

from smartapply import daily_review, db, home


def _sent(conn, tmp_path, n, day="2026-12-16", state="applied", base=100):
    ids = []
    for i in range(n):
        wd = tmp_path / f"a{base + i}"
        wd.mkdir(exist_ok=True)
        app_id = db.insert_application(conn, job_id=base + i, company=f"Co{i}", title="SWE Intern", url="https://x",
                                       ats="greenhouse", ats_id="1", role_folder="r", slug=f"a{i}", workdir=str(wd))
        db.add_event(conn, app_id, "auto_submit_click", detail={})
        conn.execute("UPDATE app_events SET ts_local=? WHERE app_id=? AND event='auto_submit_click'",
                     (f"{day}T{8 + i // 3:02d}:{(i % 3) * 20:02d}:00", app_id))
        conn.execute("UPDATE applications SET state=? WHERE id=?", (state, app_id))
        ids.append(app_id)
    return ids


def test_pick_takes_one_from_each_part_of_the_day():
    ids = list(range(1, 31))
    got = daily_review.pick(ids, 5, seed="2026-12-16")
    assert len(got) == 5
    for k, g in enumerate(got):                    # one from each sixth of the day, in order
        assert 6 * k + 1 <= g <= 6 * k + 6
    assert got == daily_review.pick(ids, 5, seed="2026-12-16")          # the same day picks the same
    assert daily_review.pick([3, 4], 5, seed="x") == [3, 4]


def test_only_sent_applications_of_that_day_count(conn, tmp_path):
    ok = _sent(conn, tmp_path, 4)
    held = _sent(conn, tmp_path, 1, state="needs_human", base=200)
    _sent(conn, tmp_path, 1, day="2026-12-15", base=300)
    assert daily_review.sent_on(conn, "2026-12-16") == ok
    assert held[0] not in daily_review.sent_on(conn, "2026-12-16")


def test_evening_tick_makes_saves_and_toasts_once(cfg, conn, tmp_path, monkeypatch):
    monkeypatch.setattr(daily_review, "REPORTS", tmp_path / "reports")
    _sent(conn, tmp_path, 12)
    made, toasts = [], []
    to_pdf = lambda html, out: made.append((html, out)) or out          # noqa: E731
    toast = lambda *a, **kw: toasts.append((a, kw)) or True             # noqa: E731
    assert not daily_review.tick(cfg, conn, now=datetime(2026, 12, 16, 20, 0), to_pdf=to_pdf, toast=toast)
    assert daily_review.tick(cfg, conn, now=datetime(2026, 12, 16, 21, 5), to_pdf=to_pdf, toast=toast)
    assert not daily_review.tick(cfg, conn, now=datetime(2026, 12, 16, 22, 0), to_pdf=to_pdf, toast=toast)
    assert len(made) == 1 and len(toasts) == 1
    v = daily_review.saved(conn, "2026-12-16")
    assert len(v["ids"]) == 5 and v["sent"] == 12 and not v["read"]
    assert "5 of 12 sent applications" in made[0][0]
    todo = home._review_todos(conn)
    assert len(todo) == 1 and todo[0].links[0][1] == "/daily-review/2026-12-16.pdf"
    daily_review.mark_read(conn, "2026-12-16")
    assert home._review_todos(conn) == []


def test_a_day_with_nothing_sent_makes_nothing(cfg, conn, tmp_path):
    made = []
    assert not daily_review.tick(cfg, conn, now=datetime(2026, 12, 16, 21, 5), to_pdf=lambda h, o: made.append(o))
    assert made == [] and home._review_todos(conn) == []
