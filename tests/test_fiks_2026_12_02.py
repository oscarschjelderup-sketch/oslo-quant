"""2 Dec 2026: the macro page said «kobber: ingen data fra Yahoo» although Yahoo answered for copper on its own a
moment later. One symbol had dropped out of the shared download; it is now asked for once more on its own."""

from __future__ import annotations

import sys
import types

import pandas as pd

from osloquant.dashboard import feeds as fd


def _fake_yfinance(monkeypatch, alone_ok: bool):
    idx = pd.DatetimeIndex(["2026-11-27", "2026-11-30", "2026-12-01"])
    shared = pd.DataFrame({"BZ=F": [90.0, 91.0, 92.0], "HG=F": [float("nan")] * 3}, index=idx)
    asked = []

    class Ticker:
        def __init__(self, sym):
            self.sym = sym

        def history(self, **kwargs):
            asked.append(self.sym)
            if not alone_ok:
                raise RuntimeError("no data")
            return pd.DataFrame({"Close": [5.5, 5.6, 5.66]}, index=idx.tz_localize("America/New_York"))

    mod = types.SimpleNamespace(download=lambda *a, **k: {"Close": shared}, Ticker=Ticker)
    monkeypatch.setitem(sys.modules, "yfinance", mod)
    return asked


def test_a_symbol_missing_from_the_shared_download_is_asked_for_alone(monkeypatch):
    asked = _fake_yfinance(monkeypatch, alone_ok=True)
    out = fd._yahoo_histories({"brent": "BZ=F", "kobber": "HG=F"})
    assert asked == ["HG=F"]                                   # Brent came in the shared download: not asked again
    assert out["brent"]["v"] == [90.0, 91.0, 92.0]
    assert out["kobber"] == {"t": ["2026-11-27", "2026-11-30", "2026-12-01"], "v": [5.5, 5.6, 5.66]}


def test_a_symbol_that_fails_twice_is_left_out_as_before(monkeypatch):
    _fake_yfinance(monkeypatch, alone_ok=False)
    out = fd._yahoo_histories({"brent": "BZ=F", "kobber": "HG=F"})
    assert "kobber" not in out and "brent" in out


def test_the_app_window_prefers_chrome_and_falls_back_to_edge(tmp_path):
    from osloquant.dashboard import desktop as dt

    assert "chrome.exe" in dt.BROWSERS[0] and "msedge.exe" in dt.BROWSERS[-1]
    edge = tmp_path / "msedge.exe"
    edge.write_text("")
    assert dt.find_browser((str(tmp_path / "chrome.exe"), str(edge))) == str(edge)      # no Chrome: Edge
