"""D80: a foreign-currency dividend at the rate of its ex-date, from the dividend check (D78).

Yahoo converted every USD dividend of a company at one rate (about 9.82) instead of the rate on each ex-date; the
check found it for seven stocks, off by up to 13 %. Rule 0b uses the issuer's own notice and Norges Bank's rate."""

from __future__ import annotations

import numpy as np
import pandas as pd

from osloquant.recorders.yahoo.cleaning import clean_history, dividend_corrections, fix_dividend_rates


def _history(dividend_nok: float, close_before: float = 100.0) -> pd.DataFrame:
    ts = pd.to_datetime(["2024-12-06", "2024-12-09", "2024-12-10", "2024-12-11"])
    close = np.array([close_before, close_before, close_before - dividend_nok, close_before - dividend_nok])
    step = 1 - dividend_nok / close_before
    adj = close * np.array([step, step, 1.0, 1.0])                     # Yahoo's adjustment with its own NOK amount
    return pd.DataFrame({"timestamp": ts, "open": close, "high": close + 1, "low": close - 1, "close": close, "adj_close": adj,
                         "volume": [1000] * 4, "dividend": [0.0, 0.0, dividend_nok, 0.0], "split": [0.0] * 4})


def _row(code="FRO", yahoo=3.339, nok=3.789, implied=9.82, nb=11.1442, ccy="USD", issues=("ulikt beløp",)):
    return {"code": code, "notice": {"amount": 0.34, "currency": ccy, "ex_date": "2024-12-10", "url": "https://newsweb.oslobors.no/message/1"},
            "yahoo": {"date": "2024-12-10", "amount": yahoo}, "rate": {"ccy": ccy, "value": nb, "date": "2024-12-09"} if ccy != "NOK" else None,
            "nw_nok": nok, "implied_rate": implied, "issues": list(issues)}


def test_only_a_difference_of_rate_on_a_foreign_dividend_becomes_a_correction():
    doc = {"items": [_row(), _row(code="AAA", ccy="NOK", implied=None), _row(code="BBB", issues=()),
                     _row(code="CCC", implied=2.0), {"code": "DDD", "notice": None, "yahoo": {"date": "2024-12-10", "amount": 1.0}, "issues": ["NewsWeb mangler melding"]}]}
    c = dividend_corrections(doc)
    assert list(c) == ["FRO"]                                      # NOK-declared, agreeing, implausible rate, unmatched: left alone
    assert c["FRO"]["2024-12-10"]["nok"] == 3.789 and c["FRO"]["2024-12-10"]["currency"] == "USD"


def test_the_dividend_and_the_adjusted_prices_follow_the_ex_date_rate():
    h = _history(3.339)
    fixed, n = fix_dividend_rates(h, {"2024-12-10": {"nok": 3.789}})
    assert n == 1 and abs(fixed.loc[2, "dividend"] - 3.789) < 1e-12
    factor = (fixed["adj_close"] / fixed["close"]).to_numpy()
    assert abs(factor[1] / factor[2] - (1 - 3.789 / 100.0)) < 1e-12     # the step on the ex-date is the corrected dividend
    assert (fixed.loc[2:, "adj_close"] == h.loc[2:, "adj_close"]).all()  # after the ex-date nothing moves
    same, n0 = fix_dividend_rates(h, {"2025-01-01": {"nok": 1.0}})
    assert n0 == 0 and same is h


def test_clean_history_counts_the_rule():
    _, counts = clean_history(_history(3.339), dividend_rates={"2024-12-10": {"nok": 3.789}})
    assert counts["dividend_rate"] == 1
    _, none = clean_history(_history(3.339))
    assert none["dividend_rate"] == 0


def test_the_dividend_table_gets_the_same_correction_as_the_prices(monkeypatch):
    from osloquant.contract.schema import EntityRef
    from osloquant.recorders.yahoo import action_recorder as ar
    from osloquant.recorders.yahoo import client

    monkeypatch.setattr(client, "fetch_history", lambda symbol, start, end=None: _history(3.339))
    rec = ar.YahooStockActionRecorder.__new__(ar.YahooStockActionRecorder)
    rec._fx, rec._div_rates = {}, {"FRO": {"2024-12-10": {"nok": 3.789}}}
    out = rec.record(EntityRef("stock_ol_FRO", "stock", "ol", "FRO", symbol="FRO.OL"), pd.Timestamp("2024-12-01"), None)
    assert list(out["dividend"]) == [3.789]
