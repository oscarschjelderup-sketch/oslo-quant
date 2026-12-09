"""Listing periods from ESMA FIRDS (D77): «not listed in Oslo» is told apart from «missing price». The register is
never asked: every FIRDS answer here is a fixture shaped like the real one (Borr Drilling, read 9 Dec 2026)."""

from __future__ import annotations

import json
import re

import numpy as np
import pandas as pd
import pytest

from osloquant.dashboard import datahealth as dh
from osloquant.dashboard import feeds as fd
from osloquant.dashboard import listings as ls
from osloquant.dashboard import market as mk
from osloquant.dashboard import pricechart as pc
from osloquant.dashboard import sources as src

LEI = "213800J2JPCTXLHQ5R78"


def _doc(isin, mic, start, end=None, lei=LEI, cfi="ESVUFR", name="BORR DRILLING LIMITED"):
    d = {"isin": isin, "mic": mic, "gnr_full_name": name, "gnr_cfi_code": cfi, "lei": lei, "mrkt_trdng_start_date": f"{start}T00:01:00Z",
         "status": "TERM" if end else "UNCH"}
    if end:
        d["mrkt_trdng_trmination_date"] = f"{end}T23:59:59Z"
    return d


BORR_DOCS = [
    _doc("BMG575071086", "XOSL", "2017-08-30", "2017-12-28"), _doc("BMG1466R1088", "XOSL", "2017-12-29", "2019-06-25"),
    _doc("BMG1466R2078", "XOSL", "2019-06-26", "2021-12-13"), _doc("BMG1466R1732", "MERK", "2025-12-19", "2026-05-20"),
    _doc("BMG1466R1732", "XOSL", "2026-05-21"),
]
TABLE = {"BORR": {"isins": ["BMG1466R1732", "BMG1466R2078", "BMG1466R1088", "BMG575071086"], "source": "test", "found": "2026-12-09", "note": "",
                  "substitute": {"symbol": "BORR", "venue": "NYSE", "currency": "USD"}},
         "AAA": {"isins": ["NO0000000001"], "source": "test", "found": "2026-12-09", "note": "", "substitute": None}}


def _borr_doc() -> dict:
    recs = ls.records(BORR_DOCS)
    return {"items": ls.build(TABLE, ["BORR"], recs, recs)}


def _sessions(a, b):
    return pd.DatetimeIndex([d for d in pd.bdate_range(a, b) if src.is_session(d)])


def _borr_traded():
    """Borr's Oslo prices as the store has them: to 30 Dec 2024, then from 19 Dec 2025."""
    days = _sessions("2024-06-03", "2026-12-08")
    return days[(days <= "2024-12-30") | (days >= "2025-12-19")]


# ------------------------------------------------------------------------------------------------ the register's records
def test_records_join_per_venue_and_a_new_isin_continues_the_line():
    recs = ls.records(BORR_DOCS + [{"isin": "X", "mic": "XSTO", "mrkt_trdng_start_date": "2020-01-01T00:00:00Z"}])
    assert {r["mic"] for r in recs} == {"XOSL", "MERK"}                       # other venues are not Oslo
    ps = ls.periods(recs)
    assert [(p["mic"], p["start"], p["end"]) for p in ps] == [("XOSL", "2017-08-30", "2021-12-13"), ("MERK", "2025-12-19", "2026-05-20"),
                                                               ("XOSL", "2026-05-21", None)]
    assert ps[0]["isins"] == ["BMG575071086", "BMG1466R1088", "BMG1466R2078"]
    assert ls.period_text(ps[1]) == "Euronext Growth Oslo 19. des. 2025 – 20. mai 2026" and ls.period_text(ps[2]) == "Oslo Børs fra 21. mai 2026"


def test_a_successor_isin_is_found_by_lei_only_when_it_continues_the_line():
    own = ls.records([_doc("OLD", "XOSL", "2010-01-04", "2024-10-04", lei="L1")])
    pool = own + ls.records([_doc("NEW", "XOSL", "2024-10-07", lei="L1"),                    # starts the next session: the same line
                             _doc("BSHARE", "XOSL", "2012-01-02", lei="L1", cfi="ESNUFR"),    # the B share: another kind of share
                             _doc("OTHER", "XOSL", "2024-10-07", lei="L2")])                  # another issuer
    assert [r["isin"] for r in ls.successors(own, pool)] == ["NEW"]


def test_fetch_asks_twice_and_a_failed_lei_request_keeps_the_known_periods(monkeypatch):
    asked = []

    def fake(q):
        asked.append(q)
        if q.startswith("lei:"):
            raise ConnectionError("down")
        return BORR_DOCS

    monkeypatch.setattr(ls, "_query", fake)
    doc = ls.fetch(TABLE, ["BORR", "AAA", "ZZZ"], sleep=lambda s: None)
    assert asked[0].startswith("isin:(") and "BMG1466R1732" in asked[0] and asked[1] == f"lei:({LEI})" and len(asked) == 2
    it = doc["items"]["BORR"]
    assert it["state"] == "ok" and len(it["periods"]) == 3 and it["isin_source"] == "test"
    assert doc["items"]["AAA"]["state"] == "unknown" and "ingen post" in doc["items"]["AAA"]["why"]       # an ISIN FIRDS does not know
    assert doc["items"]["ZZZ"]["state"] == "unknown" and "ingen ISIN" in doc["items"]["ZZZ"]["why"]       # no ISIN: never guessed
    assert "LEI-søket: ConnectionError" in doc["errors"] and "ukjent for 2: AAA, ZZZ" in doc["errors"]
    assert doc["terms"] == ls.TERMS and "esma" in doc["url"]


def test_the_isin_table_covers_the_universe_with_valid_isins():
    def valid(isin: str) -> bool:            # ISO 6166: letters to numbers, then the Luhn check digit
        digits = "".join(str(int(ch, 36)) for ch in isin[:-1])
        total = 0
        for i, ch in enumerate(reversed(digits)):
            n = int(ch) * (2 if i % 2 == 0 else 1)
            total += n - 9 if n > 9 else n
        return (10 - total % 10) % 10 == int(isin[-1])

    table = ls.isin_table()
    codes = ls.universe_codes()
    assert set(codes) <= set(table) and len(codes) >= 60
    for code in codes:
        assert table[code]["isins"] and table[code]["source"] and table[code]["found"] == "2026-12-09", code
        for isin in table[code]["isins"]:
            assert re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", isin) and valid(isin), (code, isin)
    assert table["BORR"]["substitute"]["symbol"] == "BORR" and sum(bool(t["substitute"]) for t in table.values()) == 1


# ------------------------------------------------------------------------------------------------ the classification
def test_borr_2025_is_not_listed_in_oslo_and_not_a_gap():
    doc = _borr_doc()
    st = ls.stretches(_borr_traded(), ls.periods_for("BORR", doc), pd.Timestamp("2026-12-08"))
    nl = [s for s in st if s["kind"] == "not_listed"]
    assert len(nl) == 1 and f'{nl[0]["from"]:%Y-%m-%d}' == "2025-01-02" and f'{nl[0]["to"]:%Y-%m-%d}' == "2025-12-18"
    assert nl[0]["n"] == len(_sessions("2025-01-02", "2025-12-18")) and "Euronext Growth Oslo fra 19. des. 2025" in nl[0]["why"]
    assert not [s for s in st if s["kind"] != "not_listed"]
    assert ls.listed_on("BORR", "2025-06-02", doc) is False and ls.listed_on("BORR", "2026-06-02", doc) is True
    assert ls.listed_on("AAA", "2025-06-02", doc) is None                    # not known: never claimed either way


def test_a_gap_inside_a_listed_period_stays_a_missing_price_and_silence_stays_unknown():
    doc = _borr_doc()
    traded = _borr_traded()
    holes = _sessions("2026-08-03", "2026-08-07")                  # listed on Oslo Børs, no prices: a real gap
    st = ls.stretches(traded.difference(holes), ls.periods_for("BORR", doc), pd.Timestamp("2026-12-08"))
    miss = [s for s in st if s["kind"] == "missing"]
    assert len(miss) == 1 and miss[0]["n"] == 5 and "notert på Oslo Børs" in miss[0]["why"]
    quiet = _sessions("2024-08-05", "2024-08-09")                  # FIRDS has no record for 2024 and nothing starts or ends there
    st = ls.stretches(traded.difference(quiet), ls.periods_for("BORR", doc), pd.Timestamp("2026-12-08"))
    assert [s["kind"] for s in st if s["n"] == 5] == ["unknown"]
    assert {s["kind"] for s in ls.stretches(traded, None)} == {"unknown"}    # no periods: every run is a gap, as before


def test_a_share_that_left_every_oslo_venue_is_not_listed_after_its_last_day():
    recs = ls.records([_doc("NO1", "XOSL", "2010-01-04", "2026-10-30", lei="L9")])
    doc = {"items": ls.build({"GONE": {"isins": ["NO1"], "source": "t", "found": "", "note": ""}}, ["GONE"], recs, recs)}
    traded = _sessions("2026-01-02", "2026-10-30")
    st = ls.stretches(traded, ls.periods_for("GONE", doc), pd.Timestamp("2026-12-08"))
    assert len(st) == 1 and st[0]["kind"] == "not_listed" and "sluttet 30. okt. 2026" in st[0]["why"]


def test_days_with_prices_the_register_no_longer_covers_are_named():
    un = ls.unregistered(_borr_traded(), ls.periods_for("BORR", _borr_doc()))
    assert len(un) == 1 and f'{un[0]["from"]:%Y-%m-%d}' == "2024-06-03" and f'{un[0]["to"]:%Y-%m-%d}' == "2024-12-30"


# ------------------------------------------------------------------------------------------------ data health, the sources, the desk
def _closes():
    days = _sessions("2024-06-03", "2026-12-08")
    closes = pd.DataFrame(40.0, index=days, columns=["BORR", "AAA"])
    closes.loc[(days > "2024-12-30") & (days < "2025-12-19"), "BORR"] = np.nan
    closes.loc[_sessions("2026-03-02", "2026-04-02"), "AAA"] = np.nan          # AAA: periods unknown, a real gap
    return closes


def test_data_health_does_not_call_the_non_listed_year_a_gap_but_keeps_the_real_one(home):
    doc = _borr_doc()
    ph = dh.price_health(_closes(), listing=doc)
    by = {r["code"]: r for r in ph["rows"]}
    assert by["BORR"]["gaps"] == [] and by["BORR"]["missing_250"] == 0 and by["BORR"]["not_listed"][0]["n"] == 245
    assert by["AAA"]["gaps"] and by["AAA"]["not_listed"] == [] and ph["with_gaps"] == ["AAA"] and ph["not_listed"] == ["BORR"]
    without = dh.price_health(_closes(), listing={})                          # no cache: as before, the year is a gap
    assert {r["code"]: r for r in without["rows"]}["BORR"]["gaps"]
    lh = dh.listing_health(ph, doc)
    html = dh.listing_html(lh)
    assert 'id="noteringer"' in html and "ESMA FIRDS, bearbeidet; ESMA står ikke bak dashbordet" in html
    assert "2. jan. 2025 – 18. des. 2025 (245 børsdager)" in html and "ukjent" in html and "AAA" in lh["unknown"]
    assert "Kurser uten Oslo-post i FIRDS" in html and ls.TERMS in html
    assert "Ikke hentet ennå" in dh.listing_html(dh.listing_health(ph, {}))


def test_a_stock_not_listed_on_the_newest_session_is_no_missing_close(home):
    recs = ls.records([_doc("NO1", "XOSL", "2010-01-04", "2026-10-30", lei="L9")])
    fd.write(ls.FEED, {"items": ls.build({"GONE": {"isins": ["NO1"], "source": "t", "found": "", "note": ""}}, ["GONE"], recs, recs)})
    assert src.not_listed_on(["GONE", "OTHER"], pd.Timestamp("2026-12-08")) == ["GONE"]
    assert src.not_listed_on(["GONE"], pd.Timestamp("2026-10-29")) == []
    days = _sessions("2026-01-02", "2026-12-08")
    closes = pd.DataFrame({"GONE": 10.0, "OTHER": 20.0}, index=days)
    closes.loc[days > "2026-10-30", "GONE"] = np.nan
    ph = dh.price_health(closes, days[-1])
    assert ph["stale"] == [] and ph["left"] == ["GONE"]


def test_the_listings_source_is_registered_weekly_with_its_terms(home):
    s = src.BY_KEY["listings"]
    assert s.kind == "feed" and s.cadence == "weekly" and "ESMA FIRDS" in s.origin and "listings" in fd.FEEDS
    assert {x["key"]: x for x in src.status()}["listings"]["state"] == "never"


# ------------------------------------------------------------------------------------------------ the weekly refresh
def test_the_register_is_asked_at_most_weekly_and_a_failure_keeps_the_old_cache(home, monkeypatch):
    calls = []
    monkeypatch.setattr(ls, "fetch_feed", lambda: calls.append(1) or {"items": {"BORR": {"state": "ok", "periods": []}}, "errors": []})
    for mod, names in ((fd, ("fetch_announcements", "fetch_rates", "fetch_fx", "fetch_salmon", "fetch_brent", "fetch_news", "fetch_macro")),):
        for n in names:
            monkeypatch.setattr(mod, n, lambda *a, **k: {"items": []})
    from osloquant.dashboard import calendar as cal
    from osloquant.dashboard import insiders as ins

    monkeypatch.setattr(ins, "fetch_shorts", lambda: {"items": []})
    monkeypatch.setattr(ins, "fetch", lambda *a, **k: {"items": []})
    monkeypatch.setattr(cal, "fetch_financial_calendars", lambda codes: {"items": []})
    assert fd.refresh([])["listings"] == "ok" and calls == [1]
    assert fd.refresh([])["listings"].startswith("fersk") and calls == [1]            # the second evening leaves FIRDS alone
    stamp = ls.load()["fetched_at"]

    def down():
        raise ConnectionError("register down")

    monkeypatch.setattr(ls, "fetch_feed", down)
    monkeypatch.setattr(ls, "REFRESH_DAYS", 0)
    assert fd.refresh([])["listings"].startswith("ConnectionError")
    assert ls.load()["fetched_at"] == stamp and "BORR" in ls.load()["items"]            # the old cache stands


def test_fetch_feed_adds_the_substitute_only_for_a_non_listed_stretch(home, monkeypatch):
    monkeypatch.setattr(ls, "fetch", lambda: {"items": _borr_doc()["items"], "errors": [], "source": ls.SOURCE})
    monkeypatch.setattr(ls, "_store_dates", lambda code: _borr_traded())
    monkeypatch.setattr(ls, "_foreign_closes", lambda sym, a, b: {"2025-06-02": 3.0, "2025-06-03": 3.1})
    monkeypatch.setattr(ls, "_usdnok", lambda a, b: {"2025-05-30": 10.0, "2025-06-03": 10.5})
    doc = ls.fetch_feed()
    sub = doc["substitutes"]["BORR"]
    assert sub["symbol"] == "BORR" and sub["close"]["2025-06-02"] == 3.0 and "Norges Banks USD/NOK" in sub["src"]
    s = ls.substitute_series("BORR", list(_sessions("2025-06-02", "2025-06-04")), 0.5, doc)
    assert s["t"] == ["2025-06-02", "2025-06-03"] and s["v"] == [pytest.approx(15.0), pytest.approx(3.1 * 10.5 * 0.5)]   # the last rate before a day
    assert s["label"] == ls.SUBST_LABEL and "aldri i signaler" in s["src"]

    def down(*a, **k):
        raise ConnectionError("yahoo down")

    fd.write(ls.FEED, doc)
    monkeypatch.setattr(ls, "_foreign_closes", down)
    again = ls.fetch_feed()
    assert again["substitutes"]["BORR"]["close"] == sub["close"] and "erstatningslinje BORR: ConnectionError" in again["errors"]


# ------------------------------------------------------------------------------------------------ the price chart
def _borr_snapshot() -> mk.Snapshot:
    days = _borr_traded()
    close = pd.DataFrame({"BORR": np.linspace(40, 50, len(days)), "AAA": 100.0, "DDD": 50.0}, index=days)
    panel = dict(open=close, high=close * 1.01, low=close * 0.99, close=close, volume=pd.DataFrame(1000.0, index=days, columns=close.columns))
    return mk.Snapshot(panel, {c: c for c in close.columns}, {"BORR": "Oil service & drilling", "AAA": "Seafood", "DDD": "Seafood"}, days[-1])


def test_the_chart_shades_the_non_listed_year_and_labels_the_substitute(home, monkeypatch):
    doc = _borr_doc()
    days = list(_sessions("2025-01-02", "2025-12-18"))
    doc["substitutes"] = {"BORR": {"symbol": "BORR", "venue": "NYSE", "currency": "USD", "close": {f"{d:%Y-%m-%d}": 4.0 for d in days},
                                   "fx": {"2024-12-30": 11.0}, "src": "BORR (NYSE) test"}}
    fd.write(ls.FEED, doc)
    snap = _borr_snapshot()
    monkeypatch.setattr(pc, "_store_bars", lambda code, key: (_ for _ in ()).throw(RuntimeError("no store")))
    monkeypatch.setattr(pc, "_raw_close", lambda code, day: 39.5 / 0.98)      # the Oslo series' dividend factor after the gap: 0.98
    d = pc.payload(snap, "BORR")
    assert len(d["t"]) == len(_borr_traded()) and not set(d["t"]) & {f"{x:%Y-%m-%d}" for x in days}   # the store's prices are untouched
    assert len(d["bands"]) == 1 and d["bands"][0]["from"] == "2025-01-02" and d["bands"][0]["to"] == "2025-12-18" and len(d["bands"][0]["t"]) == 245
    assert "ESMA FIRDS" in d["bands"][0]["src"] and d["bands"][0]["txt"].startswith("Ikke notert i Oslo 2. jan. 2025")
    first_after = float(snap.panel["close"]["BORR"].loc["2025-12-19"])
    assert d["subst"]["label"] == "NYSE-kurs × USD/NOK (erstatning, ikke Oslo-kurs)" and len(d["subst"]["t"]) == 245
    assert d["subst"]["v"][0] == pytest.approx(4.0 * 11.0 * first_after / (39.5 / 0.98), rel=1e-3)
    html = pc.card_html(d)
    assert 'class="pc-bands"' in html and "Grått felt: ikke notert i Oslo 2. jan. 2025 – 18. des. 2025" in html and "data-subst" in html
    blob = json.loads(re.search(r'id="pc-data">(.*?)</script>', html, re.S).group(1).replace("<\\/", "</"))
    assert blob["bands"] and blob["subst"]


def test_without_the_register_the_chart_is_as_before(home, monkeypatch):
    snap = _borr_snapshot()
    monkeypatch.setattr(pc, "_store_bars", lambda code, key: (_ for _ in ()).throw(RuntimeError("no store")))
    d = pc.payload(snap, "BORR")
    assert d["bands"] == [] and d["subst"] is None and 'class="pc-bands"' not in pc.card_html(d) and "data-subst" not in pc.card_html(d)


def test_the_chart_script_maps_payload_indices_around_the_gap():
    js = (pc.STATIC / pc.SCRIPT).read_text(encoding="utf-8")
    assert "var T = D.t.concat(Object.keys(gapDay)).sort();" in js and "setVisibleLogicalRange({ from: L[i0] - 0.5, to: L[i1] + 0.5 })" in js
    assert "priceScaleId: 'band'" in js and "lineStyle: LC.LineStyle.Dashed" in js and "Erstatning (ikke Oslo-kurs)" in js
