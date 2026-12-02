"""Found in the night session of 30 Nov 2026 (D74): on 27 Nov the signal task ran three minutes after the open and
stored no bar for 26 Nov for any stock; the desk and the digest read the close of 25 Nov and the record step said
nothing. The record step now checks that the newest closed session arrived, tries once more, and says so."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from osloquant import cli
from osloquant.dashboard import sources


class _Schema:
    __name__ = "Stock1dAdjKdata"
    calls = 0

    @classmethod
    def record_data(cls, **kwargs):
        cls.calls += 1
        return "Stock1dAdjKdata <- yahoo: 0 rows"


def _patch(monkeypatch, answers):
    answers = list(answers)
    monkeypatch.setattr(cli, "_missing_closed_session", lambda session: answers.pop(0))
    logged = []
    monkeypatch.setattr(sources, "record_run", lambda key, ok, error=None, *a, **k: logged.append((key, ok, error)))
    _Schema.calls = 0
    return logged


def test_a_complete_session_needs_no_second_try(monkeypatch):
    logged = _patch(monkeypatch, [(["AAA"], 65)])                   # one suspended stock is not a missing session
    assert cli._confirm_closed_session(pd.Timestamp("2026-11-26"), [_Schema], False, wait=0) is True
    assert _Schema.calls == 0 and logged == []


def test_a_missing_session_is_fetched_once_more(monkeypatch):
    logged = _patch(monkeypatch, [([f"S{i}" for i in range(65)], 65), ([], 65)])
    assert cli._confirm_closed_session(pd.Timestamp("2026-11-26"), [_Schema], False, wait=0) is True
    assert _Schema.calls == 1 and logged == []


def test_a_session_still_missing_is_said_in_the_run_log(monkeypatch, capsys):
    logged = _patch(monkeypatch, [([f"S{i}" for i in range(65)], 65), ([f"S{i}" for i in range(60)], 65)])
    assert cli._confirm_closed_session(pd.Timestamp("2026-11-26"), [_Schema], False, wait=0) is False
    assert _Schema.calls == 1
    assert logged == [("prices_adj", False, "sluttkurs for 2026-11-26 mangler for 60 av 65 aksjer etter to forsøk")]
    assert "WARNING: no bar for 2026-11-26" in capsys.readouterr().out.replace("\n", " ")


def test_the_stocks_without_the_session_are_read_from_the_store(monkeypatch):
    from osloquant.domain import Stock1dAdjKdata

    rows = pd.DataFrame({"code": ["AAA", "AAA", "BBB", "CCC"],
                         "timestamp": pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-25", "2026-11-26"])})
    monkeypatch.setattr(Stock1dAdjKdata, "query_data", classmethod(lambda cls, **k: rows))
    assert cli._missing_closed_session(pd.Timestamp("2026-11-26")) == (["BBB"], 3)
    monkeypatch.setattr(Stock1dAdjKdata, "query_data", classmethod(lambda cls, **k: rows.iloc[0:0]))
    assert cli._missing_closed_session(pd.Timestamp("2026-11-26")) == ([], 0)


def test_the_task_scripts_ask_windows_to_stay_awake():
    for name in ("run_signals.ps1", "run_weekly.ps1"):
        text = (Path(__file__).parents[1] / "scripts" / name).read_text(encoding="utf-8")
        assert "SetThreadExecutionState" in text and "0x80000001" in text
