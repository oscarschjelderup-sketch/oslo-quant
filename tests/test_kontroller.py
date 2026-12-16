"""The two cross-checks of D78: Yahoo's dividends against NewsWeb's ex-date notices, Yahoo's annual statements against
Brønnøysund. Every fetch is stubbed; the store is the test's empty home with a few rows written in."""

from __future__ import annotations

import json
import urllib.error
from datetime import date

import pandas as pd
import pytest
from typer.testing import CliRunner

from osloquant.cli import app as cli_app
from osloquant.contract.storage import df_to_db
from osloquant.dashboard import crosscheck as ck
from osloquant.dashboard import feeds as fd
from osloquant.dashboard import sources as src
from osloquant.domain import BalanceSheet, IncomeStatement, StockAction

from .test_dashboard import app  # noqa: F401  the synthetic store, book and home

TODAY = date(2026, 12, 9)
BODY_SECRET = "Contacts: the full text of the message must never be stored"


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    for name in ("NEWSWEB_PAUSE", "BRREG_PAUSE", "GLEIF_PAUSE"):
        monkeypatch.setattr(ck, name, 0.0)


# ------------------------------------------------------------------------------------------------ reading a notice
@pytest.mark.parametrize(("title", "body", "published", "want"), [
    ("FRO - Ex dividend USD 2.38 today", None, "2026-12-08T07:00:00.000Z", ("utbytte", 2.38, "USD", "2026-12-08")),
    ("Mowi ASA: Eks. utbytte NOK 2,30 i dag", None, "2026-08-28T04:30:00Z", ("utbytte", 2.30, "NOK", "2026-08-28")),
    ("BW LPG Limited – Ex dividend US$ 0.28 on the Oslo Stock Exchange today", None, "2025-05-28T05:00:00Z", ("utbytte", 0.28, "USD", "2025-05-28")),
    ("Equinor ASA: Ex. dividend second quarter 2026 today - OSE",
     "Ex. date: 13 November 2026 Cash dividend amount: 0.39 Announced currency: USD", "2026-11-13T09:49:17Z", ("utbytte", 0.39, "USD", "2026-11-13")),
    ("BW LPG Limited   Ex-dividend Q3 2026", "The shares will be traded ex-dividend on the Oslo Stock Exchange from today. The cash dividend is NOK12.7189 per share for shareholders receiving the dividend in NOK and "
     "US$1.30 per share for shareholders receiving it in USD. A total of USD 170 million.", "2026-12-03T06:00:06Z", ("utbytte", 12.7189, "NOK", "2026-12-03")),
    ("Okeanis Eco Tankers Corp. - Ex Dividend Date", "traded ex dividend USD 7.00 per common share on the Oslo Stock Exchange from today, November 20, 2026",
     "2026-11-20T05:00:00Z", ("utbytte", 7.0, "USD", "2026-11-20")),
    ("Key Information Regarding Cash Dividend", "Dividend amount: 3.45 per share Declared currency: DKK Last day including right: 30 April 2026 "
     "Ex-date: 4 May 2026 Record date: 5 May 2026", "2026-02-09T05:01:06Z", ("utbytte", 3.45, "DKK", "2026-05-04")),
    ("Aksjene noteres eks utbytte i dag", "Aksjene noteres eks utbytte i dag, 23. april 2026. Utbytte NOK 16,75 per aksje.", "2026-04-22T22:30:00Z",
     ("utbytte", 16.75, "NOK", "2026-04-23")),
    ("XYZ ASA - Ex rights in subsequent offering today", None, "2026-12-08T07:00:00Z", ("annet", None, None, "2026-12-08")),
])
def test_a_notice_gives_its_kind_amount_currency_and_ex_date(title, body, published, want):
    p = ck.parse_notice(title, body, published)
    assert (p["kind"], p["amount"], p["currency"], p["ex_date"]) == want


def test_the_body_is_read_only_when_the_title_lacks_a_figure():
    assert not ck.needs_body("FRO - Ex dividend USD 2.38 today")
    assert ck.needs_body("Equinor ASA: Ex. dividend second quarter 2026 today - OSE")       # no amount
    assert ck.needs_body("Okeanis Eco Tankers Corp. – Ex Dividend Date")                     # neither
    assert not ck.needs_body("XYZ ASA - Ex rights today")                                     # not a dividend
    assert ck.amounts("a dividend of USD 300 million in total", True) == []                  # never an amount in millions


def test_the_ex_date_is_the_oslo_day_of_publication():
    assert ck.oslo_day("2026-04-22T22:30:00Z") == "2026-04-23"


# ------------------------------------------------------------------------------------------------ comparing dividends
def _n(mid, code, title, ex, amount, ccy, time=None):
    return {"id": mid, "code": code, "title": title, "time": time or f"{ex}T06:00:00Z", "url": f"https://newsweb.oslobors.no/message/{mid}",
            "kind": "utbytte", "amount": amount, "currency": ccy, "ex_date": ex, "how": "tittel"}


def test_each_kind_of_disagreement_is_flagged_with_both_sources():
    notices = [_n(1, "FRO", "FRO - Ex dividend USD 2.38 today", "2026-12-08", 2.38, "USD"),
               _n(2, "FRO", "FRO - Eks utbytte USD 2,38 i dag", "2026-12-08", 2.38, "USD"),        # the same dividend in Norwegian
               _n(3, "MOWI", "Mowi ASA: Ex-dividend NOK 2.30 today", "2026-08-28", 2.30, "NOK"),
               _n(4, "MOWI", "Mowi ASA: Ex-dividend NOK 1.50 today", "2026-05-22", 1.50, "NOK"),
               _n(5, "OKEA", "OKEA - Ex dividend NOK 2.00 today", "2026-12-02", 2.00, "NOK"),
               _n(6, "DNB", "DNB ex dividend NOK 16.75 today", "2026-04-23", 16.75, "NOK"),
               _n(7, "EQNR", "Equinor ex dividend today", "2026-12-08", None, None)]          # date only
    yahoo = {"FRO": [("2026-12-08", 23.613337)], "MOWI": [("2026-08-28", 2.40), ("2026-05-21", 1.50)],
             "OKEA": [], "DNB": [("2026-04-23", 16.75)], "BWLPG": [("2026-12-03", 12.7189)], "EQNR": [("2026-12-08", 3.7)]}
    rates = {"USD": {"2026-12-07": 9.80, "2026-12-08": 9.9215}}
    rows = ck.compare_dividends(notices, yahoo, rates, ["FRO", "MOWI", "OKEA", "DNB", "BWLPG", "EQNR"], date(2025, 1, 1), TODAY)
    by = {(r["code"], (r["notice"] or {}).get("ex_date") or r["yahoo"]["date"]): r for r in rows}
    fro = by[("FRO", "2026-12-08")]
    assert not fro["flag"] and fro["rate"]["value"] == 9.9215 and fro["rate"]["date"] == "2026-12-08" and fro["notice"]["also"] == [2]
    assert fro["diff"] == pytest.approx(23.613337 / (2.38 * 9.9215) - 1) and "Norges Bank" in fro["rate"]["source"]
    assert by[("MOWI", "2026-08-28")]["issues"] == ["ulikt beløp"]                               # 2.40 against 2.30: +4.3 %
    assert by[("MOWI", "2026-05-22")]["issues"] == ["ulik eks-dato"]
    assert by[("OKEA", "2026-12-02")]["issues"] == ["Yahoo mangler utbyttet"]
    assert by[("BWLPG", "2026-12-03")]["issues"] == ["NewsWeb mangler melding"] and by[("BWLPG", "2026-12-03")]["notice"] is None
    assert not by[("DNB", "2026-04-23")]["flag"]
    assert not by[("EQNR", "2026-12-08")]["flag"] and "bare datoen" in by[("EQNR", "2026-12-08")]["note"]
    assert len(ck.dividend_flags({"items": rows})) == 4


def test_a_notice_too_new_for_yahoo_is_not_a_flag_and_a_missing_rate_is_said():
    rows = ck.compare_dividends([_n(1, "FRO", "t", "2026-12-08", 2.38, "USD")], {}, {}, ["FRO"], date(2025, 1, 1), TODAY)
    assert not rows[0]["flag"] and rows[0]["pending"] and "Yahoo legger ofte inn" in rows[0]["note"]
    rows = ck.compare_dividends([_n(1, "FRO", "t", "2026-09-17", 3.41, "USD")], {"FRO": [("2026-09-17", 33.49)]}, {}, ["FRO"], date(2025, 1, 1), TODAY)
    assert rows[0]["diff"] is None and "ingen Norges Bank-kurs" in rows[0]["note"] and not rows[0]["flag"]


# ------------------------------------------------------------------------------------------------ the dividend run, end to end
def _store_dividends(rows):
    df = pd.DataFrame([{"id": f"stock_ol_{c}_{d}", "entity_id": f"stock_ol_{c}", "provider": "yahoo", "code": c, "name": c,
                        "timestamp": pd.Timestamp(d), "dividend": a, "split": 0.0} for c, d, a in rows])
    df_to_db(df, StockAction, "yahoo")


class FakeWeb:
    """Answers the stubbed fetches by URL and remembers what was asked."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, method="GET", timeout=20, pauses=None):
        self.calls.append(url)
        for key, answer in self.routes.items():
            if key in url:
                if isinstance(answer, Exception):
                    raise answer
                return answer(url) if callable(answer) else answer
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)


def _list(messages):
    return json.dumps({"data": {"messages": messages, "overflow": False}}).encode()


NB_CSV = (b"FREQ;Frequency;BASE_CUR;Base Currency;QUOTE_CUR;Quote Currency;TENOR;Tenor;DECIMALS;CALCULATED;UNIT_MULT;Unit Multiplier;COLLECTION;"
          b"Collection Indicator;TIME_PERIOD;OBS_VALUE\n"
          b"B;Business;USD;US dollar;NOK;Norwegian krone;SP;Spot;4;false;0;Units;C;x;2026-11-13;9.9000\n"
          b"B;Business;DKK;Danish krone;NOK;Norwegian krone;SP;Spot;2;false;2;Hundreds;C;x;2026-05-04;143.10\n")


def test_the_dividend_run_reads_bodies_only_when_needed_stores_no_text_and_keeps_its_cache_on_failure(home, monkeypatch):
    monkeypatch.setattr(ck, "universe", lambda: [{"code": "EQNR", "name": "Equinor", "symbol": "EQNR.OL"},
                                                 {"code": "BAKKA", "name": "Bakkafrost", "symbol": "BAKKA.OL"}])
    _store_dividends([("EQNR", "2026-11-13", 3.7448), ("BAKKA", "2026-05-04", 4.94)])
    eq = [{"messageId": 686467, "title": "Equinor ASA: Ex. dividend second quarter 2026 today - OSE", "publishedTime": "2026-11-13T09:49:17.253Z"}]
    bk = [{"messageId": 672203, "title": "Ex Dividend DKK 3.45 Today", "publishedTime": "2026-05-04T04:00:10Z"}]
    web = FakeWeb({"issuer=EQNR": _list(eq), "issuer=BAKKA": _list(bk),
                   "message?messageId=686467": json.dumps({"data": {"message": {"body": f"<p>Ex. date: 13 November 2026 Cash dividend amount: 0.39 "
                                                                                          f"Announced currency: USD</p> {BODY_SECRET}"}}}).encode(),
                   "EXR/B.DKK+USD.NOK.SP": NB_CSV})
    monkeypatch.setattr(fd, "_get", web)
    doc = ck.check_dividends(today=TODAY)
    assert sum("message?messageId" in c for c in web.calls) == 1 and doc["bodies_read"] == 1
    rows = {r["code"]: r for r in doc["items"]}
    assert rows["EQNR"]["rate"]["value"] == 9.9 and rows["EQNR"]["diff"] == pytest.approx(3.7448 / (0.39 * 9.9) - 1)
    assert rows["EQNR"]["issues"] == ["ulikt beløp"]                                             # 3.7448 against 3.861: −3.0 %
    assert rows["BAKKA"]["rate"]["value"] == pytest.approx(1.431) and not rows["BAKKA"]["flag"]   # per 100 DKK, divided
    fd.write(ck.DIV_FILE, doc)
    text = (fd.cache_dir() / f"{ck.DIV_FILE}.json").read_text(encoding="utf-8")
    assert BODY_SECRET not in text and '"body"' not in text

    web.calls.clear()                                                    # the next run asks only from a week before the last list
    ck.check_dividends(today=date(2026, 12, 16))
    assert any("issuer=EQNR" in c and "fromDate=2026-12-02" in c for c in web.calls)
    assert not any("message?messageId" in c for c in web.calls)          # a notice already read is never fetched again

    monkeypatch.setattr(fd, "_get", FakeWeb({"newsreader": urllib.error.URLError("down")}))
    before = (fd.cache_dir() / f"{ck.DIV_FILE}.json").read_text(encoding="utf-8")
    out = ck.run(("dividends",))
    assert out["dividends"].startswith("RuntimeError") and (fd.cache_dir() / f"{ck.DIV_FILE}.json").read_text(encoding="utf-8") == before
    st = {s["key"]: s for s in src.status()}["check_dividends"]
    assert st["state"] == "failed" and st["kind"] == "check" and "NLOD" in st["terms"]


# ------------------------------------------------------------------------------------------------ the statements
def _gleif(name, juris, reg):
    return json.dumps({"data": [{"id": f"LEI{reg or juris}", "attributes": {"entity": {"legalName": {"name": name.upper()}, "otherNames": [],
                                                                                         "jurisdiction": juris, "registeredAs": reg, "status": "ACTIVE"}}}]}).encode()


def _acc(kind, year, ccy, revenue, sales, operating, net, assets, equity):
    return {"regnskapstype": kind, "journalnr": f"J{year}", "valuta": ccy, "regnskapsperiode": {"fraDato": f"{year}-01-01", "tilDato": f"{year}-12-31"},
            "regnkapsprinsipper": {"regnskapsregler": "IFRS"},
            "resultatregnskapResultat": {"aarsresultat": net, "driftsresultat": {"driftsresultat": operating,
                                                                                "driftsinntekter": {"sumDriftsinntekter": revenue, "salgsinntekter": sales}}},
            "eiendeler": {"sumEiendeler": assets}, "egenkapitalGjeld": {"egenkapital": {"sumEgenkapital": equity}}}


def _store_statements(code, year, revenue, operating, ebit, net, assets, equity, minority):
    day = pd.Timestamp(f"{year}-12-31")
    base = {"id": f"stock_ol_{code}_year_{year}-12-31", "entity_id": f"stock_ol_{code}", "provider": "yahoo", "code": code, "name": code,
            "report_period": "year", "report_date": day, "timestamp": day + pd.Timedelta(days=90)}
    df_to_db(pd.DataFrame([{**base, "total_revenue": revenue, "operating_income": operating, "ebit": ebit, "net_income": net}]), IncomeStatement, "yahoo")
    df_to_db(pd.DataFrame([{**base, "total_assets": assets, "total_equity": equity, "minority_interest": minority}]), BalanceSheet, "yahoo")


def _statement_web():
    issuers = {"data": {"issuers": [{"issuerSign": "EQNR", "name": "Equinor ASA", "isActive": 1}, {"issuerSign": "FRO", "name": "Frontline plc", "isActive": 1},
                                    {"issuerSign": "KIT", "name": "Kitron ASA", "isActive": 1}, {"issuerSign": "MING", "name": "SpareBank 1 SMN", "isActive": 1},
                                    {"issuerSign": "ODD", "name": "Odd Name ASA", "isActive": 1}]}}
    eqnr = [_acc("KONSERN", 2025, "USD", 106_462e6, 105_000e6, 25_353e6, 5_058e6, 131_727e6, 40_497e6),
            _acc("SELSKAP", 2025, "USD", 50e9, 50e9, 1e9, 2e9, 90e9, 30e9),
            _acc("KONSERN", 2024, "USD", 104_000e6, 101_300e6, 29_000e6, 8_850e6, 131_141e6, 42_380e6)]
    return FakeWeb({
        "newsreader/issuers": json.dumps(issuers).encode(),
        "legalName%5D=Equinor": _gleif("Equinor ASA", "NO", "923 609 016"),
        "legalName%5D=Frontline": _gleif("Frontline plc", "CY", "HE 100"),
        "legalName%5D=Kitron": _gleif("Kitron ASA", "NO", "935 000 000"),
        "legalName%5D=SpareBank": json.dumps({"data": []}).encode(),
        "fulltext%5D=SpareBank": json.dumps({"data": []}).encode(),
        "legalName%5D=Odd": _gleif("Odd Name ASA", "NO", "111 222 333"),
        "enheter/923609016": json.dumps({"organisasjonsnummer": "923609016", "navn": "EQUINOR ASA", "organisasjonsform": {"kode": "ASA"}}).encode(),
        "enheter/935000000": json.dumps({"organisasjonsnummer": "935000000", "navn": "KITRON ASA", "organisasjonsform": {"kode": "ASA"}}).encode(),
        "enheter/111222333": json.dumps({"organisasjonsnummer": "111222333", "navn": "ANOTHER COMPANY ASA", "organisasjonsform": {"kode": "ASA"}}).encode(),
        "enheter?navn=SpareBank": json.dumps({"_embedded": {"enheter": [
            {"organisasjonsnummer": "937901003", "navn": "SPAREBANK 1 SMN", "organisasjonsform": {"kode": "SPA"}},
            {"organisasjonsnummer": "999999999", "navn": "SPAREBANK 1 SMN INVEST AS", "organisasjonsform": {"kode": "AS"}}]}}).encode(),
        "regnskap/923609016": json.dumps(eqnr).encode(),
        "regnskap/935000000": json.dumps([_acc("SELSKAP", 2025, "NOK", 1e9, 1e9, 1e8, 1e8, 2e9, 1e9)]).encode(),
        "regnskap/937901003": json.dumps([_acc("KONSERN", 2025, "NOK", 9e9, 9e9, 3e9, 2e9, 2e11, 2e10)]).encode(),
    })


def test_statements_compare_group_to_group_and_never_guess_an_organisation_number(home, monkeypatch):
    uni = [{"code": c, "name": c, "symbol": f"{c}.OL"} for c in ("EQNR", "FRO", "KIT", "MING", "ODD")]
    monkeypatch.setattr(ck, "universe", lambda: uni)
    monkeypatch.setattr(ck, "_yahoo_currency", lambda code, symbol, cache, today: {"ccy": {"EQNR": "USD", "MING": "USD"}.get(code, "NOK"), "fetched_at": "2026-12-09T00:00:00Z"})
    _store_statements("EQNR", 2025, 105_242e6, 24_730e6, 25_350e6, 5_043e6, 131_727e6, 40_424e6, 74e6)
    _store_statements("EQNR", 2024, 101_298e6, 30_354e6, 32_043e6, 8_806e6, 131_141e6, 42_342e6, 38e6)
    web = _statement_web()
    monkeypatch.setattr(fd, "_get", web)
    doc = ck.check_statements(today=TODAY)
    comp = {c["code"]: c for c in doc["items"]}
    eq = comp["EQNR"]
    assert eq["status"] == "sammenlignet" and eq["org"]["orgnr"] == "923609016" and "GLEIF" in eq["org"]["route"] and "Enhetsregisteret" in eq["org"]["route"]
    rows = {(r["year"], r["metric"]): r for r in eq["rows"]}
    assert not rows[("2025", "revenue")]["over"] and not rows[("2025", "equity")]["over"]           # 40 424 + 74 against 40 497
    assert rows[("2025", "operating")]["over"] is False and "EBIT" in rows[("2025", "operating")]["note"]   # 24 730 off, EBIT 25 350 within
    assert rows[("2024", "operating")]["over"] and rows[("2024", "operating")]["diff"] == pytest.approx(30_354 / 29_000 - 1)
    assert not rows[("2024", "revenue")]["over"] and "salgsinntektene" in rows[("2024", "revenue")]["note"]     # −2.6 %, but sales 101 300 match
    assert comp["FRO"]["status"] == "ikke norskregistrert" and "CY" in comp["FRO"]["note"] and not any("regnskap/" in c and "HE" in c for c in web.calls)
    assert comp["KIT"]["status"] == "bare morselskapet"
    assert comp["MING"]["status"] == "ulik valuta" and comp["MING"]["org"]["orgnr"] == "937901003" and "eksakt navnetreff" in comp["MING"]["org"]["route"]
    assert comp["ODD"]["status"] == "org.nr. ikke funnet" and "ikke brukt" in comp["ODD"]["note"] and "orgnr" not in comp["ODD"]["org"]
    assert [(f["code"], f["year"], f["metric"]) for f in ck.statement_flags(doc)] == [("EQNR", "2024", "operating")]

    fd.write(ck.STM_FILE, doc)                                           # next week: Brønnøysund down for Equinor keeps last week's accounts
    web.routes["regnskap/923609016"] = urllib.error.URLError("down")
    n = len(web.calls)
    again = ck.check_statements(today=TODAY)
    assert {c["code"]: c for c in again["items"]}["EQNR"]["status"] == "sammenlignet" and any("Brønnøysund EQNR" in e for e in again["errors"])
    assert not any("legalName%5D=Equinor" in c for c in web.calls[n:])            # a resolved number is not looked up again for 90 days


def test_parse_accounts_reads_the_lines_compared():
    (a,) = ck.parse_accounts([_acc("KONSERN", 2025, "USD", 1.0, 0.9, 0.5, 0.2, 3.0, 1.5)])
    assert a == {"type": "KONSERN", "from": "2025-01-01", "to": "2025-12-31", "currency": "USD", "journalnr": "J2025", "rules": "IFRS",
                 "revenue": 1.0, "sales": 0.9, "operating": 0.5, "net": 0.2, "assets": 3.0, "equity": 1.5}


# ------------------------------------------------------------------------------------------------ the pages and the command
def _flagged_docs():
    fd.write(ck.DIV_FILE, {"items": ck.compare_dividends([_n(3, "AAA", "AAA ASA: Ex-dividend NOK 2.30 today", "2026-08-28", 2.30, "NOK")],
                                                         {"AAA": [("2026-08-28", 2.40)]}, {}, ["AAA"], date(2025, 1, 1), TODAY),
                           "since": "2024-12-09", "codes": 3, "codes_ok": 3, "errors": [], "source": "NewsWeb mot Yahoo"})
    row = {"year": "2025", "to": "2025-12-31", "metric": "operating", "label": "Driftsresultat", "yahoo": 110e6, "brreg": 100e6, "currency": "NOK",
           "yahoo_line": "Operating Income", "brreg_line": "driftsresultat", "diff": 0.10, "over": True, "note": "", "journalnr": "J1"}
    fd.write(ck.STM_FILE, {"items": [{"code": "AAA", "org": {"status": "norsk", "orgnr": "123456789", "legal_name": "Alpha ASA", "route": "GLEIF"},
                                      "rows": [row], "flags": 1, "status": "sammenlignet", "note": "konsern", "accounts_fetched_at": "2026-12-06T18:00:00Z"},
                                     {"code": "BBB", "org": {"status": "utenlandsk", "legal_name": "Beta Ltd", "note": "registrert i BM ifølge GLEIF"},
                                      "rows": [], "flags": 0, "status": "ikke norskregistrert", "note": "registrert i BM ifølge GLEIF"}],
                           "errors": [], "source": "Brønnøysund mot Yahoo"})


def test_data_health_shows_the_checks_and_the_stock_page_one_line(app):  # noqa: F811
    client, _ = app
    html = client.get("/health").get_data(as_text=True)
    assert 'id="kontroller"' in html and "Ikke kjørt" in html and "oq data check" in html
    assert "Utbyttekontroll" not in client.get("/").get_data(as_text=True)          # a check feeds no number: not in the front page's warning
    _flagged_docs()
    html = client.get("/health").get_data(as_text=True)
    assert "Utbytte: Yahoo mot NewsWeb" in html and "ulikt beløp" in html and "https://newsweb.oslobors.no/message/3" in html
    assert "Årsregnskap: Yahoo mot Brønnøysund" in html and "https://data.brreg.no/regnskapsregisteret/regnskap/123456789" in html
    assert "ikke norskregistrert" in html and "registrert i BM" in html and "Vilkår:" in html
    page = client.get("/aksje/AAA/regnskap").get_data(as_text=True)
    assert 'id="kontroll-linje"' in page and "Kontroll mot andre kilder" in page and "Brønnøysund" in page and "NewsWeb" in page
    assert 'id="kontroll-linje"' not in client.get("/aksje/CCC/regnskap").get_data(as_text=True)


def test_a_check_never_run_is_named_on_data_health_but_not_on_the_front_page(home):
    sts = src.status()
    keys = {s["key"]: s for s in sts}
    assert keys["check_dividends"]["state"] == "never" and "oq data check" in keys["check_dividends"]["detail"]
    assert keys["check_statements"]["terms"].startswith("Regnskapsregisteret")
    assert not any(s["kind"] == "check" for s in src.not_ok(sts))
    assert any(line.startswith("Utbyttekontroll") for line in src.problem_lines(sts))


def test_oq_data_check_runs_and_prints_the_flags(home, monkeypatch):
    calls = []

    def run(which, log=None, missing_only=False):
        calls.append(which)
        _flagged_docs()
        return {k: "ok" for k in which}

    monkeypatch.setattr(ck, "run", run)
    res = CliRunner(env={"COLUMNS": "200"}).invoke(cli_app, ["data", "check"])
    assert res.exit_code == 0, res.output
    assert calls == [("dividends", "statements")] and "AAA ulikt beløp" in res.output and "AAA 2025 Driftsresultat" in res.output
    res = CliRunner().invoke(cli_app, ["data", "check", "--only", "prices"])
    assert res.exit_code == 2


def test_splits_duplicates_and_a_regular_plus_special_dividend_are_read_as_yahoo_reads_them():
    notices = [_n(1, "KOG", "Ex utbytte NOK 10/aksje i dag", "2025-05-08", 10.0, "NOK"),                      # before a 5:1 split
               _n(2, "SB1NO", "Aksjene noteres «eks utbytte» i dag", "2025-04-24", None, None),            # a day early, corrected
               _n(3, "SB1NO", "The shares will be quoted ex-dividend today", "2025-04-25", 8.5, "NOK"),
               _n(4, "GJF", "Key information (regular dividend)", "2025-03-21", 9.0, "NOK", time="2025-01-24T06:00:00Z"),
               _n(5, "GJF", "Key information (special dividend)", "2025-03-21", 1.0, "NOK", time="2025-01-24T06:00:01Z"),
               _n(6, "GJF", "Key information (regular dividend)", "2026-03-27", 10.0, "NOK", time="2026-01-29T06:00:00Z"),
               _n(7, "GJF", "Key information (special dividend)", "2026-03-27", 4.5, "NOK", time="2026-01-29T06:00:01Z"),
               _n(8, "GJF", "GJF: Ex. dividend NOK 14.50 today", "2026-03-27", 14.5, "NOK")]
    yahoo = {"KOG": [("2025-05-08", 2.0)], "SB1NO": [("2025-04-25", 8.5)], "GJF": [("2025-03-21", 10.0), ("2026-03-27", 14.5)]}
    rows = ck.compare_dividends(notices, yahoo, {}, ["KOG", "SB1NO", "GJF"], date(2025, 1, 1), TODAY, {"KOG": [("2025-06-02", 5.0)]})
    by = {(r["code"], r["notice"]["ex_date"]): r for r in rows}
    kog = by[("KOG", "2025-05-08")]
    assert not kog["flag"] and kog["diff"] == pytest.approx(0) and kog["split"]["factor"] == 5.0 and "splitt" in kog["note"]
    assert "(= 2.0 etter splitt)" in ck.dividend_cells(kog)[0]
    assert not by[("SB1NO", "2025-04-25")]["flag"] and by[("SB1NO", "2025-04-24")]["duplicate"] and not by[("SB1NO", "2025-04-24")]["flag"]
    gjf25, gjf26 = by[("GJF", "2025-03-21")], by[("GJF", "2026-03-27")]
    assert gjf25["notice"]["amount"] == 10.0 and gjf25["notice"]["parts"] == [4, 5] and not gjf25["flag"] and "lagt sammen" in gjf25["note"]
    assert gjf26["notice"]["id"] == 8 and not gjf26["flag"]                                       # the notice on the day states the total
    assert not ck.dividend_flags({"items": rows})


def test_a_foreign_amount_off_by_the_rate_names_the_rate_yahoo_used():
    rows = ck.compare_dividends([_n(1, "BWO", "BW Offshore: Ex dividend USD 0.0625 today", "2025-06-04", 0.0625, "USD")],
                                {"BWO": [("2025-06-04", 0.6138375)]}, {"USD": {"2025-06-04": 10.1181}}, ["BWO"], date(2025, 1, 1), TODAY)
    (r,) = rows
    assert r["issues"] == ["ulikt beløp"] and r["implied_rate"] == pytest.approx(9.8214) and "9.8214" in r["note"] and "10.1181" in r["note"]


def test_a_year_filed_in_another_currency_is_left_out_and_an_empty_register_answer_is_said():
    org = {"status": "norsk", "orgnr": "927124238"}
    accounts = ck.parse_accounts([_acc("KONSERN", 2023, "NOK", 14_756e6, 14_700e6, 1_172e6, 750e6, 16_513e6, 6_904e6),
                                  _acc("KONSERN", 2024, "EUR", 1_300e6, 1_290e6, 101e6, 99e6, 1_500e6, 620e6)])
    yahoo = [{"to": "2023-12-31", "revenue": 1_287.9e6, "operating": 100.9e6, "ebit": 100.9e6, "net": 59.5e6, "assets": 1_469e6, "equity": 614.1e6, "minority": 0},
             {"to": "2024-12-31", "revenue": 1_301e6, "operating": 101e6, "ebit": 101e6, "net": 93.8e6, "assets": 1_500e6, "equity": 620e6, "minority": 0}]
    res = ck.compare_company("TOM", org, accounts, yahoo, "EUR")
    assert res["status"] == "sammenlignet" and {r["year"] for r in res["rows"]} == {"2024"} and "2023 levert i NOK" in res["note"]
    assert [r["label"] for r in res["rows"] if r["over"]] == ["Årsresultat"]                       # 93.8 against 99: −5.3 %
    assert ck.compare_company("DNB", org, [], [], "NOK")["status"] == "ingen regnskap i Brønnøysund"
    assert ck.compare_company("X", org, accounts[:1], yahoo, "EUR")["status"] == "ulik valuta"


def test_a_bank_layout_is_an_answer_and_a_name_in_another_word_order_is_found(home, monkeypatch):
    import io

    uni = [{"code": "DNB", "name": "DNB", "symbol": "DNB.OL"}, {"code": "BAKKA", "name": "Bakkafrost", "symbol": "BAKKA.OL"}]
    monkeypatch.setattr(ck, "universe", lambda: uni)
    monkeypatch.setattr(ck, "_yahoo_currency", lambda code, symbol, cache, today: {"ccy": "NOK", "fetched_at": "2026-12-09T00:00:00Z"})

    def bank(url):
        body = b'{"status":"500","message":"Regnskapet inneholder en oppstillingsplan som ikke er stottet (BANK)"}'
        raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, io.BytesIO(body))

    web = FakeWeb({
        "newsreader/issuers": json.dumps({"data": {"issuers": [{"issuerSign": "DNB", "name": "DNB Bank ASA", "isActive": 1},
                                                               {"issuerSign": "BAKKA", "name": "Bakkafrost P/f", "isActive": 1}]}}).encode(),
        "legalName%5D=DNB": _gleif("DNB Bank ASA", "NO", "984 851 006"),
        "legalName%5D=Bakkafrost": json.dumps({"data": []}).encode(),
        "fulltext%5D=Bakkafrost": json.dumps({"data": [
            {"id": "LEI1", "attributes": {"entity": {"legalName": {"name": "Bakkafrost Farming P/F"}, "otherNames": [], "jurisdiction": "FO", "registeredAs": "1008", "status": "ACTIVE"}}},
            {"id": "LEI2", "attributes": {"entity": {"legalName": {"name": "P/F BAKKAFROST"}, "otherNames": [], "jurisdiction": "FO", "registeredAs": "1724", "status": "ACTIVE"}}}]}).encode(),
        "enheter/984851006": json.dumps({"organisasjonsnummer": "984851006", "navn": "DNB BANK ASA", "organisasjonsform": {"kode": "ASA"}}).encode(),
        "regnskap/984851006": bank,
    })
    monkeypatch.setattr(fd, "_get", web)
    doc = ck.check_statements(today=TODAY)
    comp = {c["code"]: c for c in doc["items"]}
    assert comp["DNB"]["status"] == "ikke i det åpne API-et" and "BANK" in comp["DNB"]["note"] and not doc["errors"]
    assert comp["BAKKA"]["status"] == "ikke norskregistrert" and comp["BAKKA"]["org"]["lei"] == "LEI2" and "FO" in comp["BAKKA"]["note"]
    fd.write(ck.STM_FILE, doc)
    n = len(web.calls)
    ck.check_statements(today=TODAY)
    assert not any("regnskap/984851006" in c for c in web.calls[n:])          # the layout is not asked about again for 90 days


def test_a_today_notice_with_a_wrong_year_in_its_text_takes_the_day_it_was_published():
    p = ck.parse_notice("Aksjene i SpareBank 1 Sør-Norge ASA noteres «eks utbytte» i dag",
                        "Aksjene noteres eks utbytte i dag, 24. april 2025. Utbytte NOK 12,00 per aksje.", "2026-04-24T06:00:00Z")
    assert p["ex_date"] == "2026-04-24" and "2025-04-24" in p["date_note"] and p["amount"] == 12.0
    assert ck.parse_notice("Key Information Regarding Cash Dividend", "Dividend amount: 3.45 per share Declared currency: DKK Ex-date: 4 May 2026",
                           "2026-02-09T05:01:06Z")["ex_date"] == "2026-05-04"          # no «today»: the date in the text stands
