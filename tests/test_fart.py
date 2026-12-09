"""D76: pages kept between clicks until the data changes, slow computations kept per key, Plotly only where needed."""

from __future__ import annotations

import time

from osloquant.dashboard import render as rd
from osloquant.dashboard import speed


def test_the_data_stamp_changes_when_a_watched_file_changes(home):
    a = speed.data_stamp(home)
    assert speed.data_stamp(home) == a                                    # nothing changed: the same stamp
    (home / "feeds").mkdir(exist_ok=True)
    (home / "feeds" / "news.json").write_text("{}", encoding="utf-8")
    b = speed.data_stamp(home)
    assert b != a
    time.sleep(0.01)
    (home / "researchbook.yaml").write_text("entries: []\n", encoding="utf-8")
    assert speed.data_stamp(home) != b


def test_the_page_cache_keeps_a_page_until_the_stamp_or_the_clock_moves():
    c = speed.PageCache(size=2, ttl=60)
    c.put("/a", ("s1",), b"A", "text/html")
    assert c.get("/a", ("s1",)) == (b"A", "text/html")
    assert c.get("/a", ("s2",)) is None                                    # newer data: rebuilt
    c.put("/b", ("s1",), b"B", "text/html")
    c.put("/c", ("s1",), b"C", "text/html")
    assert len(c) == 2 and c.get("/a", ("s1",)) is None                    # least recently used dropped
    c.clear()
    assert len(c) == 0
    old = speed.PageCache(ttl=0)
    old.put("/a", ("s1",), b"A", "text/html")
    assert old.get("/a", ("s1",)) is None                                  # too old


def test_memo_computes_once_per_key(monkeypatch):
    monkeypatch.setattr(speed, "ENABLED", True)
    speed.clear_memo()
    calls = []
    f = lambda: calls.append(1) or len(calls)                            # noqa: E731
    assert speed.memo("x", 1, f) == 1 and speed.memo("x", 1, f) == 1 and calls == [1]
    assert speed.memo("x", 2, f) == 2                                      # a new key computes again
    monkeypatch.setattr(speed, "ENABLED", False)
    assert speed.memo("x", 2, f) == 3                                      # switched off: always computes


def test_plotly_is_loaded_only_on_pages_with_a_chart():
    with_chart = rd.page("t", "today", '<div id="x"></div><script>Plotly.newPlot("x", [])</script>')
    without = rd.page("t", "today", "<p>ingen graf</p>")
    assert "/static/plotly.min.js" in with_chart and "/static/plotly.min.js" not in without


def test_the_app_serves_a_page_from_the_cache_and_a_post_clears_it(monkeypatch):
    from osloquant.dashboard import server

    monkeypatch.setattr(speed, "ENABLED", True)
    app = server.create_app()
    n = {"calls": 0}

    @app.get("/probe")
    def probe():
        n["calls"] += 1
        return f"<p>{n['calls']}</p>"

    @app.post("/probe")
    def probe_post():
        return "ok"

    c = app.test_client()
    r1, r2 = c.get("/probe"), c.get("/probe")
    assert r1.headers["X-Page-Cache"] == "miss" and r2.headers["X-Page-Cache"] == "hit" and n["calls"] == 1
    assert r2.get_data(as_text=True) == "<p>1</p>"
    c.post("/probe")
    assert c.get("/probe").get_data(as_text=True) == "<p>2</p>"              # a posted form: rebuilt
    assert c.get("/probe?fresh=1").get_data(as_text=True) == "<p>3</p>"       # ?fresh skips the cache
    assert "X-Page-Cache" not in c.get("/ping").headers                      # not cached: the launcher's ping


def test_a_front_page_visit_does_not_empty_the_cache(home):
    a = speed.data_stamp(home)
    (home / "dashboard_state.json").write_text('{"last_seen_session": "2026-12-08"}', encoding="utf-8")
    assert speed.data_stamp(home) == a


def test_warming_builds_the_common_pages_into_the_cache(monkeypatch):
    from osloquant.dashboard import server

    monkeypatch.setattr(speed, "ENABLED", True)
    app = server.create_app()

    @app.get("/probe-warm")
    def probe():
        return "<p>warm</p>"

    n = server.warm_pages(app, extra=["/probe-warm"])
    assert n >= 1 and app.test_client().get("/probe-warm").headers["X-Page-Cache"] == "hit"
