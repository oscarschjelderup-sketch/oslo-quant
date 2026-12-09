"""Tests never touch the network or the real store: each one gets an empty home in a temp directory."""

from __future__ import annotations

import pytest

import osloquant.domain  # noqa: F401  registers schemas and recorders
import osloquant.factors  # noqa: F401
import osloquant.trader  # noqa: F401
from osloquant import init_env
from osloquant.contract.storage import dispose_engines


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("FRED_API_KEY", raising=False)           # the owner's key never reaches a test
    from osloquant.dashboard import feeds

    monkeypatch.setattr(feeds, "fetch_ssb_calendar", lambda: [])  # SSB's calendar page is never asked from a test
    monkeypatch.setattr(feeds, "_ecb_history", lambda today=None: {"t": ["2026-09-16", "2026-09-17"], "v": [2.5, 2.5]})  # nor the ECB
    from osloquant.dashboard import listings

    def _offline(*a, **k):
        raise ConnectionError("no network in tests")

    for name in ("_query", "_foreign_closes", "_usdnok"):                   # nor ESMA FIRDS, Yahoo or Norges Bank for the listings (D77)
        monkeypatch.setattr(listings, name, _offline)
    from osloquant.dashboard import speed

    monkeypatch.setattr(speed, "ENABLED", False)                  # fixtures change data without touching files (D76)
    speed.clear_memo()
    init_env(tmp_path)
    yield tmp_path
    dispose_engines()
