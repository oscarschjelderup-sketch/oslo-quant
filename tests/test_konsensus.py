"""The companies' own consensus with Yahoo as the fallback (DECISIONS D79): the registry covers the universe, a parser
per format reads the page structures (fixtures made from the real pages' markup, numbers changed), fetching is at most
weekly and around reports, a failed fetch keeps the old cache, and the stock page prefers the company's own and shows
Yahoo beside it where they differ by more than 5 %. No network: every request is stubbed."""

from __future__ import annotations

import io
import json
import urllib.error
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from osloquant.dashboard import calendar as cal
from osloquant.dashboard import consensus as cs
from osloquant.dashboard import feeds as fd
from osloquant.dashboard import sources as src

from .test_dashboard import app  # noqa: F401  the synthetic store, book and home

FIX = Path(__file__).parent / "fixtures" / "consensus"
NOW = datetime(2026, 12, 9, 18, 0, tzinfo=UTC)


def fx(name: str) -> bytes:
    return (FIX / name).read_bytes()


def entry(code: str) -> dict:
    return cs.entries()[code]


def by_key(doc: dict, key: str) -> dict:
    return cs.merged(doc, key)["values"]


# ------------------------------------------------------------------------------------------------ the registry
def test_every_company_in_the_universe_has_one_line_and_the_fetched_ones_say_where_and_on_what_terms():
    from importlib import resources

    uni = yaml.safe_load(resources.files("osloquant").joinpath("resources/universe.yaml").read_text(encoding="utf-8"))
    codes = {s.split(".")[0] for members in uni.values() for s in members}
    reg = cs.entries()
    assert set(reg) == codes                                   # not one more, not one less: the universe is not expanded
    assert cs.registry()["checked"] == "2026-12-09"
    for code, e in reg.items():
        assert e["status"] in ("fetch", "listed", "none"), code
        if e["status"] == "fetch":
            assert e["parser"] in cs.PARSERS and e["url"].startswith("https://") and e["source"] and e["terms"] and e["page_date"], code
            assert e["format"] in ("html", "xlsx", "pdf") and e.get("currency"), code
        elif e["status"] == "listed":
            assert e.get("why") and e.get("url"), code
        else:
            assert e.get("checked"), code
    fetched = sorted(cs.entries("fetch"))
    assert fetched == sorted(["EQNR", "AKRBP", "VAR", "SATS", "BWLPG", "TEL", "AUTO", "DNB", "GJF", "TOM", "SCATC", "YAR"])
    assert "robots.txt" in reg["OKEA"]["why"] and "network computer" in reg["TGS"]["terms"]


# ------------------------------------------------------------------------------------------------ numbers and periods
@pytest.mark.parametrize("text,decimal,value", [("3 979", ".", 3979), ("1,419", ".", 1419), ("(1 816)", ".", -1816), ("-0.04", ".", -0.04),
                                                ("47,95", ",", 47.95), ("1 112", ",", 1112), ("0.2 %", ".", 0.2), ("", ".", None),
                                                ("–", ".", None), ("−155", ".", -155), ("n.a.", ".", None)])
def test_numbers_as_the_pages_write_them(text, decimal, value):
    assert cs.num(text, decimal) == (pytest.approx(value) if value is not None else None)


@pytest.mark.parametrize("label,p", [("Q4 2026E ", "Q4 2026"), ("Q4-26", "Q4 2026"), ("4Q 2026 Consensus", "Q4 2026"), ("4Q2026e", "Q4 2026"),
                                     ("Q4_2026", "Q4 2026"), ("Current Quarter (4Q 26)", "Q4 2026"), ("2026E", "2026"), ("FY 2026", "2026"),
                                     ("Full year 2026", "2026"), ("Q3 2026A", None), ("Actuals for Q3 2026", None), (2027, "2027"), ("Mean", None)])
def test_periods(label, p):
    assert cs.period(label) == p


def test_line_keys_and_the_registry_overrides():
    assert cs.line_key("Total income") == "revenue" and cs.line_key("Revenues") == "revenue" and cs.line_key("Service revenues") is None
    assert cs.line_key("Operating profit (EBIT)") == "ebit" and cs.line_key("Profit/loss before taxes") == "pretax"
    assert cs.line_key("Adj. earnings per share (USD)") == "eps_adj" and cs.line_key("Basic earnings per share (USD)") == "eps"
    assert cs.line_key("EBITDA margin (%)") is None and cs.line_key("Payout ratio %") is None
    assert cs.line_key("Profit after tax", {"Profit after tax": None}) is None          # BW LPG: the line to shareholders is the one
    assert cs.line_key("Equity holders of Telenor ASA", entry("TEL")["keys"]) == "net_income"


# ------------------------------------------------------------------------------------------------ the parsers
def test_aker_bp_reads_the_table_its_caption_date_and_participants():
    d = cs.parse_akerbp(fx("akerbp.html"), entry("AKRBP"))
    assert d["periods"] == ["Q4 2026", "2026", "2027", "2028"] and d["date"] == "2026-12-06" and d["analysts"] == 5
    assert by_key(d, "revenue") == {"Q4 2026": 3900, "2026": 14500, "2027": 14600, "2028": 14200}
    assert by_key(d, "eps")["2026"] == 4.5 and by_key(d, "dps")["2028"] == 3.04
    cf = next(ln for ln in d["lines"] if ln["label"].startswith("Net cash flow"))
    assert cf["values"]["Q4 2026"] == -1816                     # parentheses are negative
    assert not any(ln["label"] in ("", "—") for ln in d["lines"])  # spacer rows skipped
    assert all("Q1 2026" not in ln["values"] for ln in d["lines"])  # the key-figures table above is not the consensus


def test_var_energi_stops_before_the_actuals_and_reads_the_analyst_count():
    d = cs.parse_varenergi(fx("varenergi.html"), entry("VAR"))
    assert d["date"] == "2026-10-15" and d["analysts"] == 10 and d["periods"] == ["Q3 2026", "2026"]
    assert by_key(d, "revenue") == {"Q3 2026": 3583, "2026": 13558}
    assert not any(ln["label"] == "Crude production" for ln in d["lines"])


def test_equinor_reads_the_quarter_and_the_year_block_with_its_decimal_comma():
    d = cs.parse_equinor(fx("equinor.html"), entry("EQNR"))
    assert d["analysts"] == 21 and d["date"] == "2026-10" and d["periods"] == ["Q3 2026", "2026"]
    assert by_key(d, "ebit_adj") == {"Q3 2026": 12189, "2026": pytest.approx(47950)}        # the year's bn USD on the quarter's millions
    assert by_key(d, "eps_adj") == {"Q3 2026": 1.37, "2026": 5.85}
    fy = next(ln for ln in d["lines"] if ln["label"].startswith("Adjusted operating income FY26"))
    assert fy["scale"] == 1e9 and fy["unit"] == "USD bn"
    assert next(ln for ln in d["lines"] if ln["label"].startswith("Equity oil"))["values"]["2026"] == 1112
    assert next(ln for ln in d["lines"] if ln["label"] == "PWR")["values"]["Q3 2026"] == -2


def test_modular_finance_takes_the_mean_columns_the_dates_and_the_target_as_written():
    d = cs.parse_modular_finance(fx("modular_finance.html"), entry("SATS"))
    assert d["periods"] == ["Q4 2026", "2026", "2027"] and d["date"] == "2026-11-19" and d["analysts"] == 7
    assert by_key(d, "revenue") == {"Q4 2026": 1419, "2026": 5668, "2027": 5950}               # mean, not median
    assert by_key(d, "net_income")["2027"] == 687
    assert d["target"] == {"value": 51.86, "currency": "NOK", "stat": "mean", "text": "Mean target price: 51.86 NOK"}
    assert "Buy" not in json.dumps(d)                          # the recommendation counts are never stored


def test_modular_finance_with_one_header_row_skips_the_actual_column():
    d = cs.parse_modular_finance(fx("modular_finance_one_header.html"), entry("BWLPG"))
    assert d["periods"] == ["Q4 2026", "2026", "2027"] and d["analysts"] == 8 and d["unit"] == "MUSD, unless otherwise specified"
    assert by_key(d, "revenue") == {"Q4 2026": 401, "2026": 1504, "2027": 840}
    assert by_key(d, "net_income")["2026"] == 921 and by_key(d, "eps")["Q4 2026"] == 2.14 and by_key(d, "eps_adj")["2026"] == 5.46
    assert next(ln for ln in d["lines"] if ln["label"] == "Profit after tax")["key"] is None
    assert cs.merged(d, "eps")["unit"] == "USD/aksje" and cs.merged(d, "revenue")["unit"] == "MUSD"   # per share under a «MUSD» head


def test_telenor_quarter_average_and_year_medians():
    d = cs.parse_telenor(fx("telenor.html"), entry("TEL"))
    assert d["stat"] == {"Q4 2026": "average", "2026": "median", "2027": "median"} and d["date"] == "2026-11" and d["analysts"] == 4
    assert by_key(d, "revenue") == {"Q4 2026": 18524, "2026": 73324, "2027": 71812}
    assert by_key(d, "ebitda") == {"Q4 2026": 7916} and by_key(d, "net_income")["2027"] == 11895
    assert d["edition"] == "Telenor consensus POST Q3 2026"


def test_autostore():
    d = cs.parse_autostore(fx("autostore.html"), entry("AUTO"))
    assert d["date"] == "2026-11-02" and d["analysts"] == 3 and by_key(d, "revenue") == {"Q3 2026": 169, "2026": 712}


def _xlsx(rows_by_sheet: dict[str, list[list]]) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in rows_by_sheet.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_dnb_reads_each_period_sheet_from_the_english_column():
    def sheet(per, nii, eps, dps=None):
        rows = [[datetime(2026, 11, 4), None, None, "DNB", "DNB"], [], [None, None, None, "sv", "en"], [None, None, None, "Q120", per], [],
                [None, None, None, "Amounts in NOK million", "Amounts in NOK million", "Low", "Average", "High", "Est"],
                [None, None, None, "Net interest income", "Net interest income", nii - 300, nii, nii + 300, 16],
                [None, None, None, "Total income", "Total income", 22000, 23000.4, 23500, 16],
                [None, None, None, "EPS", "EPS", eps - 0.2, eps, eps + 0.3, 16],
                [None, None, None, None, "Loans to customers (NOK billion) ", 2000, 2248.8, 2400, 16]]
        if dps:
            rows.append([None, None, None, None, "DPS", 18.2, dps, 19, 17])
        return rows
    d = cs.parse_dnb(_xlsx({"Q4 2026e": sheet("4Q2026e", 15795, 6.67), "2026e": sheet("2026e", 61725, 26.42, 18.58)}), entry("DNB"))
    assert d["periods"] == ["Q4 2026", "2026"] and d["date"] == "2026-11-04" and d["analysts"] == 17     # not Q1 2020 from the stale column
    assert by_key(d, "revenue")["Q4 2026"] == pytest.approx(23000.4) and by_key(d, "eps") == {"Q4 2026": 6.67, "2026": 26.42}
    assert by_key(d, "dps") == {"2026": 18.58}
    loans = next(ln for ln in d["lines"] if ln["label"].startswith("Loans"))
    assert loans["unit"] == "NOK bn" and loans["n"]["Q4 2026"] == 16


def test_gjensidige_tomra_and_scatec_excel_layouts():
    g = cs.parse_gjensidige(_xlsx({"GJF Consensus Q4 2026": [
        [], [None, "GJENSIDIGE FORSIKRING ASA", None, None, None, None, "# Est"], [None, "CONSENSUS ESTIMATES*", "AVERAGE", "MEDIAN", "HIGH", "LOW"],
        [None, None, "Q4_2026", "Q4_2026", "Q4_2026", "Q4_2026", None, 2026, "# Est", 2027, "# Est"], [None, "NOK million"],
        [None, "Insurance service result Baltics", 0, 0, 0, 0, 0, 0, 0, 0, 0],
        [None, "Profit or loss before tax expense", 2388.9, 2373.3, 2713.4, 1881.6, 9, 10014.3, 9, 11439.5, 9],
        [None, "Insurance revenue from general insurance, NOK million", 11377.8, 11316.9, 11634.6, 11229.9, 9, 45007.1, 9, 46873.7, 9],
        [None, "Combined ratio ", 0.81, 0.80, 0.85, 0.79, 9, 0.78, 9, 0.78, 9]]}), entry("GJF"))
    assert g["periods"] == ["Q4 2026", "2026", "2027"] and g["analysts"] == 9
    assert by_key(g, "pretax") == {"Q4 2026": 2388.9, "2026": 10014.3, "2027": 11439.5} and by_key(g, "revenue")["2027"] == 46873.7
    assert not any("Baltics" in ln["label"] for ln in g["lines"])                 # an all-zero line is not an estimate
    assert next(ln for ln in g["lines"] if ln["label"].startswith("Combined"))["key"] is None

    t = cs.parse_tomra(_xlsx({"NEW EXTERNAL": [
        ["Profit and Loss", None, "4Q 2026 Consensus", None, None, None, None, None, "FY 2026 Consensus"],
        ["Figures in EUR million", None, "Average", "Median", "Max", "Min", "#", None, "Average", "Median", "Max", "Min", "#"],
        ["Operating revenues ", None, 377.8, 377.8, 382, 372, 11, None, 1483.4, 1482.8, 1487, 1477, 11],
        ["GM %", None, 0.44, 0.45, 0.45, 0.43, 11, None, 0.42, 0.42, 0.43, 0.42, 11],
        ["Earnings per share (EPS), adj.", None, 0.10, 0.11, 0.12, 0, 11, None, 0.27, 0.31, 0.33, 0, 11],
        [], ["Segment"], ["Total revenues", None, 205.7, 206, 209, 202, 11]]}), entry("TOM"))
    assert by_key(t, "revenue") == {"Q4 2026": 377.8, "2026": 1483.4} and by_key(t, "eps_adj")["2026"] == 0.27
    assert len([ln for ln in t["lines"] if ln["key"] == "revenue"]) == 1                     # the segments after «Segment» are not read

    s = cs.parse_scatec(_xlsx({"Consensus (Q3 2026E)": [
        ["MNOK (unless otherwise specified)", "Q3 2026E", "Q3 2026E", "Q3 2026E", "Q3 2026E", "Contr.", "", "2026E", "2026E", "2026E", "2026E", "Contr."],
        ["", "Mean", "Median", "Min", "Max", "", "", "Mean", "Median", "Min", "Max", ""],
        ["Consolidated financials", "", "", "", "", "", "", "", "", "", "", ""],
        ["Total revenues and other income", 1539.8, 1529, 1418.5, 1667, 6, "", 5453.4, 5445.7, 4946.8, 5823, 7],
        ["EBITDA", 1188.0, 1148, 1079.1, 1379, 6, "", 3931.0, 3914.0, 3466.9, 4307, 8],
        ["", "", "", "", "", "", "", "", "", "", "", ""], ["Proportionate - Power Production", "", "", "", "", "", "", "", "", "", "", ""],
        ["Total revenues and other income", 1370.4, 1364, 1300, 1453, 9, "", 4663.5, 4709, 4371, 4872, 9]]}), entry("SCATC"))
    assert by_key(s, "revenue") == {"Q3 2026": 1539.8, "2026": 5453.4} and s["analysts"] == 9
    prop = next(ln for ln in s["lines"] if ln["label"].startswith("Proportionate"))
    assert prop["key"] is None and prop["label"] == "Proportionate - Power Production: Total revenues and other income"


def test_yara_reads_the_pdf_text_rows_and_keeps_only_the_average_target():
    d = cs.parse_yara(fx("yara_layout.txt").decode("utf-8"), entry("YAR"))
    assert d["periods"] == ["Q4 2026", "2026", "2027", "2028"] and d["date"] == "2026-11-05" and d["analysts"] == 13
    assert by_key(d, "revenue") == {"Q4 2026": 4471, "2026": 17617, "2027": 17627, "2028": 16488}
    assert by_key(d, "eps")["2027"] == 4.18 and by_key(d, "dps") == {"Q4 2026": 0, "2026": 24, "2027": 21, "2028": 20}
    assert d["lines"][0]["n"]["Q4 2026"] == 13
    assert cs.merged(d, "dps")["unit"] == "NOK/aksje" and cs.merged(d, "eps")["unit"] == "USD/aksje"
    assert d["target"]["value"] == 438 and d["target"]["currency"] is None


def test_a_page_without_the_table_raises_instead_of_storing_nothing():
    for parser in (cs.parse_akerbp, cs.parse_equinor, cs.parse_modular_finance, cs.parse_varenergi):
        with pytest.raises(ValueError):
            parser(b"<html><body><p>Maintenance</p></body></html>", {"keys": {}})


def test_file_links_are_found_by_pattern_and_dated():
    page = fx("links_dnb.html")
    url, d, _ = cs.find_link(page, entry("DNB"))
    assert url == "https://ir.dnb.no/sites/default/files/dnb_consensus_20261104.xlsx" and d is None
    assert cs._file_date(entry("DNB"), page, url, d) == ("2026-11-04", "2026-11-04")          # the date in the file name
    page = fx("links_gjf.html")
    url, _, text = cs.find_link(page, entry("GJF"))
    assert url.endswith("GJF%20Consensus%20Q4%202026.xlsx") and text == "Consensus estimates Q4 2026"   # the Excel, not the PDF
    assert cs._file_date(entry("GJF"), page, url, None) == ("November 2026", "2026-11")
    url, d, text = cs.find_link(fx("links_tom.html"), entry("TOM"))
    assert url == "https://media.example.com/download/a1" and d == "2026-11-06" and text == "2026 Q3 Consensus - post results"
    page = fx("links_scatc.html")
    url, _, _ = cs.find_link(page, entry("SCATC"))
    assert url.endswith("Consensus-pre-Q326.xlsx") and cs._file_date(entry("SCATC"), page, url, None)[1] == "2026-10"
    url, d, _ = cs.find_link(fx("links_yar.html"), entry("YAR"))
    assert url == "https://www.yara.com/siteassets/other/2026/yara-consensus-estimates---5-november-2026.pdf" and d == "5 November 2026"


# ------------------------------------------------------------------------------------------------ when, robots, failures
def test_due_weekly_and_every_other_day_around_a_report():
    stamp = lambda days: (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    today = NOW.date()
    assert cs.due(None, today, [], NOW) == (True, "aldri hentet")
    assert cs.due(stamp(0.5), today, [today], NOW)[0] is False                           # never twice the same day
    assert cs.due(stamp(3), today, [], NOW)[0] is False and cs.due(stamp(7), today, [], NOW)[0] is True
    report = today + timedelta(days=8)                                                   # inside the ten days before it
    assert cs.due(stamp(3), today, [report], NOW) == (True, f"rapport {report:%Y-%m-%d}")
    assert cs.due(stamp(1.2), today, [report], NOW)[0] is False                          # every other day, not daily
    assert cs.due(stamp(3), today, [today + timedelta(days=20)], NOW)[0] is False        # far from the report: weekly


def test_report_dates_come_from_the_calendar_feed_or_the_cache():
    fd.write("calendar", {"companies": {"AKRBP": {"events": [{"date": "2027-02-10", "what": "Quarterly Report - Q4"}, {"date": "2027-04-20", "what": "AGM"}]}}})
    assert cs.report_dates("AKRBP") == [date(2027, 2, 10)]
    assert cs.report_dates("DNB", {"calendar": {"companies": {"DNB": {"events": [{"date": "2027-02-05", "what": "Q4 results"}]}}}}) == [date(2027, 2, 5)]


class _Web:
    """A stub internet: URL -> bytes, or an exception to raise."""

    def __init__(self, pages: dict):
        self.pages, self.asked = pages, []

    def __call__(self, url: str) -> bytes:
        self.asked.append(url)
        for k, v in self.pages.items():
            if url == k or (k.endswith("*") and url.startswith(k[:-1])):
                if isinstance(v, Exception):
                    raise v
                return v
        raise urllib.error.HTTPError(url, 404, "not found", {}, None)


@pytest.fixture
def quiet(monkeypatch):
    monkeypatch.setattr(cs.time, "sleep", lambda s: None)
    monkeypatch.setattr(cal, "fetch_financial_calendars", lambda codes: {"companies": {c: {"events": []} for c in codes}, "source": "stub"})


def test_robots_404_is_open_a_502_or_a_disallow_is_not(monkeypatch):
    web = _Web({"https://a.example/robots.txt": urllib.error.HTTPError("x", 404, "nf", {}, None),
                "https://b.example/robots.txt": urllib.error.HTTPError("x", 502, "bad", {}, None),
                "https://c.example/robots.txt": b"User-agent: *\nDisallow: /investors/\n"})
    monkeypatch.setattr(cs, "_fetch", web)
    cache: dict = {}
    assert cs.robots_ok("https://a.example/x", cache) == (True, "ingen robots.txt")
    assert cs.robots_ok("https://b.example/x", cache) == (False, "robots.txt svarte HTTP 502")
    assert cs.robots_ok("https://c.example/investors/consensus", cache)[0] is False and cs.robots_ok("https://c.example/other", cache)[0] is True
    assert web.asked.count("https://c.example/robots.txt") == 1                        # once per host per run


def test_refresh_stores_with_source_and_time_and_a_failure_keeps_the_old_cache(home, monkeypatch, quiet):
    akrbp = entry("AKRBP")
    web = _Web({"https://akerbp.com/robots.txt": b"User-agent: *\nDisallow: /wp-admin/\n", akrbp["url"]: fx("akerbp.html")})
    monkeypatch.setattr(cs, "_fetch", web)
    doc = cs.refresh_companies(["AKRBP"], now=NOW, log=lambda m: None)
    a = doc["companies"]["AKRBP"]
    assert a["fetched_at"] and a["source"] == akrbp["source"] and a["url"] == akrbp["url"] and a["date"] == "2026-12-06" and a["why"] == "aldri hentet"
    assert fd.read(cs.COMPANY_FEED)["companies"]["AKRBP"]["lines"]
    first = a["fetched_at"]
    # a week later the page is down: the numbers stay, the error and the attempt are stored beside them
    web.pages[akrbp["url"]] = urllib.error.HTTPError(akrbp["url"], 503, "down", {}, None)
    later = NOW + timedelta(days=8)
    doc = cs.refresh_companies(["AKRBP"], now=later, log=lambda m: None)
    a = doc["companies"]["AKRBP"]
    assert a["fetched_at"] == first and a["lines"] and "503" in a["last_error"] and a["last_attempt"] > first
    run = src.runs()["consensus_company"]
    assert run["runs"][-1]["ok"] is False and "AKRBP" in run["last_error"]
    html = cs.card_html("AKRBP", today=later.date())
    assert "feilet" in html and "3 900" in html                                         # the old numbers, marked
    # the next day it is not due again (the failed attempt does not reset the weekly clock, but the same day is skipped)
    assert cs.due(a["fetched_at"], later.date(), [], later + timedelta(hours=1))[0] is True


def test_a_path_robots_disallows_is_not_fetched(home, monkeypatch, quiet):
    akrbp = entry("AKRBP")
    web = _Web({"https://akerbp.com/robots.txt": b"User-agent: *\nDisallow: /en/investor/\n", akrbp["url"]: fx("akerbp.html")})
    monkeypatch.setattr(cs, "_fetch", web)
    doc = cs.refresh_companies(["AKRBP"], now=NOW, log=lambda m: None)
    assert akrbp["url"] not in web.asked and "robots.txt stenger stien" in doc["companies"]["AKRBP"]["last_error"]
    assert cs.company("AKRBP") is None


def test_a_file_edition_takes_its_link_text_and_date(home, monkeypatch, quiet):
    gjf = entry("GJF")
    book = _xlsx({"GJF Consensus Q4 2026": [[], [None, "X", None, None, None, None, "# Est"], [None, "CONSENSUS ESTIMATES*", "AVERAGE"],
                                            [None, None, "Q4_2026", None, None, None, None, 2026, "# Est"], [None, "NOK million"],
                                            [None, "Profit or loss before tax expense", 2388.9, None, None, None, 9, 10014.3, 9]]})
    web = _Web({"https://www.gjensidige.com/robots.txt": b"User-agent: *\nDisallow:\n", gjf["url"]: fx("links_gjf.html"),
                "https://www.gjensidige.com/_/attachment/download/*": book})
    monkeypatch.setattr(cs, "_fetch", web)
    d = cs.refresh_companies(["GJF"], now=NOW, log=lambda m: None)["companies"]["GJF"]
    assert d["edition"] == "Consensus estimates Q4 2026" and d["date"] == "2026-11" and d["file_url"].endswith(".xlsx")
    assert by_key(d, "pretax") == {"Q4 2026": 2388.9, "2026": 10014.3}


def test_a_new_edition_keeps_the_previous_one_for_the_report_analysis(home, monkeypatch, quiet):
    akrbp = entry("AKRBP")
    web = _Web({"https://akerbp.com/robots.txt": b"", akrbp["url"]: fx("akerbp.html")})
    monkeypatch.setattr(cs, "_fetch", web)
    cs.refresh_companies(["AKRBP"], now=NOW, log=lambda m: None)
    web.pages[akrbp["url"]] = fx("akerbp.html").replace(b"Q4-26", b"Q1-27").replace(b"Updated 6 December 2026", b"Updated 20 February 2027")
    cs.refresh_companies(["AKRBP"], now=NOW + timedelta(days=8), log=lambda m: None)
    q4 = cs.for_quarter("AKRBP", 2026, 4)
    assert q4["values"]["revenue"] == 3900 and q4["published"] == "2026-12-06" and q4["contributors"] == 5 and "Aker BP" in q4["source"]
    assert cs.for_quarter("AKRBP", 2027, 1)["published"] == "2027-02-20"
    assert cs.for_quarter("AKRBP", 2025, 1) is None


# ------------------------------------------------------------------------------------------------ Yahoo and the comparison
def _raw(rev_2026=14.0e9, eps_2026=4.26, ccy="USD"):
    def item(period, end, rev, eps, n=12):
        return {"period": period, "endDate": end, "revenueEstimate": {"avg": {"raw": rev}, "numberOfAnalysts": {"raw": n}, "revenueCurrency": ccy},
                "earningsEstimate": {"avg": {"raw": eps}, "numberOfAnalysts": {"raw": n}, "earningsCurrency": ccy}}
    return {"trend": [item("0q", "2026-12-31", 3.89e9, 1.21, 6), item("+1q", "2027-03-31", 0, None, 0), item("0y", "2026-12-31", rev_2026, eps_2026, 16),
                      item("+1y", "2027-12-31", 13.94e9, 3.34, 16)],
            "targets": {"mean": 365.1, "median": 366.4, "high": 460.5, "low": 233.9, "n": 19, "currency": "USD"}}


def test_yahoo_periods_come_from_the_period_end_and_revenue_is_in_millions():
    y = cs.yahoo_doc("AKRBP", _raw())
    rev = cs.merged(y, "revenue")
    assert rev["values"] == {"Q4 2026": 3890.0, "2026": 14000.0, "2027": 13940.0} and rev["n"]["2026"] == 16 and rev["currency"] == "USD"
    assert "Q1 2027" not in rev["values"]                                                # zero analysts is no estimate
    assert y["target"]["value"] == 365.1 and y["target"]["n"] == 19


def test_compare_flags_lines_more_than_five_percent_apart_and_skips_other_currencies():
    comp = cs.parse_akerbp(fx("akerbp.html"), entry("AKRBP"))
    rows = cs.compare(comp, cs.yahoo_doc("AKRBP", _raw()), entry("AKRBP"))
    got = {(r["key"], r["period"]): (round(r["diff"], 4), r["over"]) for r in rows}
    assert got[("revenue", "2026")] == (round(14500 / 14000 - 1, 4), False)
    assert got[("eps", "Q4 2026")] == (round(1.00 / 1.21 - 1, 4), True)                  # 17 % apart: both shown
    assert got[("eps", "2026")] == (round(4.50 / 4.26 - 1, 4), True)
    assert cs.compare(comp, cs.yahoo_doc("AKRBP", _raw(ccy="NOK")), entry("AKRBP")) == []
    assert "NOK" in cs.currency_note(comp, cs.yahoo_doc("AKRBP", _raw(ccy="NOK")), entry("AKRBP"))


def test_refresh_yahoo_keeps_old_entries_on_failure(home, monkeypatch, quiet):
    monkeypatch.setattr(cs, "yahoo_raw", lambda sym: _raw())
    cs.refresh_yahoo(["AKRBP", "SATS"], now=NOW, log=lambda m: None)
    first = cs.yahoo("AKRBP")["fetched_at"]

    def down(sym):
        raise ConnectionError("Yahoo svarer ikke")
    monkeypatch.setattr(cs, "yahoo_raw", down)
    cs.refresh_yahoo(["AKRBP"], now=NOW + timedelta(days=8), log=lambda m: None)
    assert cs.yahoo("AKRBP")["fetched_at"] == first and "Yahoo svarer ikke" in cs.yahoo("AKRBP")["last_error"]
    assert src.runs()["consensus_yahoo"]["runs"][-1]["ok"] is False


# ------------------------------------------------------------------------------------------------ the pages
def _seed(monkeypatch, code="AAA", company=True, yahoo_raw=None, status="fetch"):
    e = {**entry("AKRBP"), "url": "https://example.com/consensus"}
    reg = {"checked": "2026-12-09", "companies": {code: e if status == "fetch" else {"status": status, "url": "https://example.com/c", "format": "image",
                                                                                     "why": "the table is a picture"}}}
    monkeypatch.setattr(cs, "registry", lambda: reg)
    if company:
        d = cs.parse_akerbp(fx("akerbp.html"), e) | {"code": code, "fetched_at": "2026-12-09T17:00:00Z"}
        fd.write(cs.COMPANY_FEED, {"companies": {code: d}})
    if yahoo_raw is not None:
        fd.write(cs.YAHOO_FEED, {"companies": {code: cs.yahoo_doc(code, yahoo_raw)}})


def test_the_stock_page_prefers_the_company_and_shows_yahoo_beside_it_where_they_differ(app, monkeypatch):  # noqa: F811
    client, _ = app
    _seed(monkeypatch, yahoo_raw=_raw())
    page = client.get("/aksje/AAA/verdsettelse").get_data(as_text=True)
    card = page[page.index('id="konsensus"'):]
    card = card[:card.index("</div></div>") + 12] if "</div></div>" in card else card
    assert "Selskapets egen konsensus" in page and "Aker BP Investor Relations" in page and "6. des. 2026" in page
    assert "5 deltakende meglerhus navngitt" in page and "Hentet 9. des. 2026 18:00" in page
    assert "linjer som skiller mer enn 5" in page and "Yahoo (reserve)" not in page
    assert "Kursmål, snitt (Yahoo)" in page and "som Yahoo oppgir det" in page
    for word in ("BUY", "SELL", "HOLD", "Kjøp", "Selg", "kjøpsanbefaling"):
        assert word not in card, word


def test_without_the_companys_own_yahoo_is_the_fallback_and_the_reason_is_given(app, monkeypatch):  # noqa: F811
    client, _ = app
    _seed(monkeypatch, company=False, yahoo_raw=_raw(), status="listed")
    page = client.get("/aksje/AAA/verdsettelse").get_data(as_text=True)
    assert "Yahoo (reserve)" in page and "the table is a picture" in page and "hentes ikke automatisk" in page
    assert "Selskapets egen konsensus" not in page


def test_the_sources_list_names_both_with_their_terms(home):
    keys = {s.key: s for s in src.SOURCES}
    assert keys["consensus_company"].kind == "estimates" and keys["consensus_company"].cadence == "weekly" and keys["consensus_company"].terms
    assert "privat" in keys["consensus_yahoo"].terms and "robots" in keys["consensus"].terms
    sts = {s["key"]: s for s in src.status()}
    assert sts["consensus_company"]["state"] == "never"
    fd.write(cs.COMPANY_FEED, {"companies": {}})
    src.record_run("consensus_company", True)
    assert {s["key"]: s for s in src.status()}["consensus_company"]["state"] == "ok"
    assert "Vilkår: hvert nettsted har egne vilkår" in src.table_html(src.status())


def test_the_screen_gets_next_years_revenue_growth_company_first(home, monkeypatch):
    _seed(monkeypatch, yahoo_raw=_raw())
    g = cs.revenue_growths(["AAA", "ZZZ"])
    assert set(g) == {"AAA"} and g["AAA"]["which"] == "company" and g["AAA"]["from"] == "2026" and g["AAA"]["to"] == "2027"
    assert g["AAA"]["g"] == pytest.approx(14600 / 14500 - 1)
    fd.write(cs.COMPANY_FEED, {"companies": {}})
    assert cs.revenue_growths(["AAA"])["AAA"]["which"] == "yahoo"
