from __future__ import annotations

import time

from smartapply import workday_busy


def test_marker_nests_and_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    outer = workday_busy.mark()                     # a fill: 30 min
    assert outer and float(open(workday_busy.path()).read()) > time.time() + 25 * 60
    with workday_busy.busy(10 * 60):                # a prefetch inside it: does not shorten or remove the fill's
        pass
    assert open(workday_busy.path()).read().strip() == outer
    workday_busy.clear(outer)
    with workday_busy.busy(60):
        assert float(open(workday_busy.path()).read()) > time.time()
    import os
    assert not os.path.exists(workday_busy.path())
