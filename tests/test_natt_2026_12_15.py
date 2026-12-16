"""The night of 15 December 2026 (DECISIONS D81): the copy of what cannot be fetched again, reasons on failed fetches,
the missed Sunday summary, a recorded restart of the judgement log and statement differences read by their balance."""

from __future__ import annotations

import socket
import ssl
import urllib.error
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from osloquant import backup as bu
from osloquant import cli
from osloquant import judgements as jg
from osloquant.dashboard import crosscheck as ck
from osloquant.dashboard import datahealth as dh
from osloquant.dashboard import desktop as dt
from osloquant.dashboard import feeds as fd
from osloquant.dashboard import sources as src
from osloquant.dashboard import weekly as wk

NOW = datetime(2026, 12, 15, 21, 50)


@pytest.fixture
def filled(home, monkeypatch):
    monkeypatch.delenv("OSLOQUANT_BACKUP", raising=False)
    (home / "judgements.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")
    (home / "researchbook.yaml").write_text("cases: []  # æøå\n", encoding="utf-8")
    for d, name in (("data", "x.db"), ("keys", "fred.txt"), ("logs", "a.log"), ("feeds", "macro.json"), ("desk", "run.json")):
        (home / d).mkdir(exist_ok=True)
        (home / d / name).write_text("innhold", encoding="utf-8")
    return home


# ------------------------------------------------------------------------------------------------ the copy
def test_the_copy_holds_the_book_and_not_the_key_or_the_store(filled, tmp_path_factory):
    dest = tmp_path_factory.mktemp("kopi")
    r = bu.create(dest, NOW)
    assert r["path"].name == "osloquant-2026-12-15.zip" and bu.check(r["path"]) == [] and not list(dest.glob("*.part"))
    names = set(zipfile.ZipFile(r["path"]).namelist())
    assert {"judgements.jsonl", "researchbook.yaml", "feeds/macro.json", "desk/run.json", bu.MANIFEST} <= names
    assert not any(n.startswith(("data/", "keys/", "logs/")) for n in names)
    to = tmp_path_factory.mktemp("ut") / "home"
    assert bu.restore(r["path"], to) == r["files"] and (to / "researchbook.yaml").read_bytes() == (filled / "researchbook.yaml").read_bytes()
    with pytest.raises(ValueError, match="not empty"):                       # never over files that are there
        bu.restore(r["path"], to)
    with pytest.raises(ValueError, match="inside the home"):
        bu.create(filled / "kopi", NOW)


def test_a_damaged_copy_is_found_and_never_takes_the_place_of_a_good_one(filled, tmp_path_factory, monkeypatch):
    dest = tmp_path_factory.mktemp("kopi")
    good = bu.create(dest, NOW)["path"]
    before = good.read_bytes()
    bad = dest / "osloquant-2026-12-14.zip"
    bad.write_bytes(before[: len(before) // 2])
    assert "BadZipFile" in bu.check(bad)[0]
    with pytest.raises(RuntimeError):
        bu.restore(bad, dest / "ut")
    monkeypatch.setattr(bu, "check", lambda p: ["judgements.jsonl: feil innhold"])
    with pytest.raises(RuntimeError, match="did not read back"):
        bu.create(dest, NOW)
    assert good.read_bytes() == before and not list(dest.glob("*.part"))


def test_a_fortnight_of_copies_and_then_one_a_week(tmp_path):
    for k in range(60):
        (tmp_path / f"osloquant-{NOW - timedelta(days=k):%Y-%m-%d}.zip").write_bytes(b"x")
    (tmp_path / "osloquant-2025-01-06.zip").write_bytes(b"x")
    (tmp_path / "ferie.zip").write_bytes(b"x")                                # not ours
    bu.prune(tmp_path, NOW)
    days = [d for d, _ in bu.existing(tmp_path)]
    old = [d for d in days if NOW - d > timedelta(days=bu.KEEP_DAYS)]
    assert len(days) - len(old) == 14 and len({d.isocalendar()[:2] for d in old}) == len(old) >= 6
    assert (tmp_path / "ferie.zip").exists() and datetime(2025, 1, 6) not in days


def test_a_missing_or_old_copy_is_named_on_data_health(filled, tmp_path_factory, monkeypatch):
    dest = tmp_path_factory.mktemp("kopi")
    (filled / "dashboard.yaml").write_text(f"backup: '{dest.as_posix()}'\n", encoding="utf-8")
    assert bu.folder() == dest
    assert "ingen er tatt" in bu.problem_lines(bu.status(NOW))[0] and "Ingen kopi" in dh.backup_html(bu.status(NOW))
    bu.create(None, NOW)
    st = bu.status(NOW + timedelta(days=2))
    assert bu.problem_lines(st) == [] and "samme disk" in dh.backup_html({**st, "off_disk": False}) and "samme disk" not in dh.backup_html({**st, "off_disk": True})
    assert "15. des. 2026" in bu.problem_lines(bu.status(NOW + timedelta(days=9)))[0]
    monkeypatch.setenv("OneDrive", str(dest.parent))
    assert bu.off_this_disk(dest) is True


def test_the_backup_command(filled, tmp_path_factory):
    dest = tmp_path_factory.mktemp("kopi")
    r = CliRunner().invoke(cli.app, ["backup", "--to", str(dest)])
    assert r.exit_code == 0 and "backup ok" in r.output
    (f,) = dest.glob("*.zip")
    assert CliRunner().invoke(cli.app, ["backup", "--check", str(f)]).exit_code == 0
    assert CliRunner().invoke(cli.app, ["backup", "--restore", str(f)]).exit_code != 0          # needs --into
    f.write_bytes(b"not a zip")
    assert CliRunner().invoke(cli.app, ["backup", "--check", str(f)]).exit_code == 1


# ------------------------------------------------------------------------------------------------ failed fetches
def test_a_failed_fetch_says_why_and_never_the_address():
    assert fd.why(urllib.error.HTTPError("https://x/?api_key=abc", 503, "down", {}, None)) == "HTTP 503"
    assert fd.why(urllib.error.URLError(TimeoutError("timed out"))) == "tidsavbrudd" == fd.why(TimeoutError())
    assert fd.why(urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))) == "fant ikke adressen (DNS)"
    assert "certificate" in fd.why(urllib.error.URLError(ssl.SSLError("certificate verify failed")))
    assert "api_key" not in fd.why(urllib.error.URLError("no route to https://x/?api_key=abc")) and fd.why(KeyError("a")) == "KeyError"


def test_many_failures_with_one_reason_are_one_line():
    errs = [f"Brønnøysund {c}: HTTP 503" for c in ("EQNR", "AKRBP", "VAR", "DNO")] + ["Brønnøysund TGS: tidsavbrudd", "esb: tidsavbrudd", "NewsWeb utstederliste: HTTP 500"]
    assert fd.group_errors(errs) == ["Brønnøysund: HTTP 503 for 4 (EQNR, AKRBP, VAR …)", "Brønnøysund TGS: tidsavbrudd", "esb: tidsavbrudd", "NewsWeb utstederliste: HTTP 500"]


def test_a_series_that_never_came_is_said_to_be_missing_not_old(home, monkeypatch):
    def down(*a, **k):
        raise urllib.error.URLError(TimeoutError("timed out"))
    for n in ("_nb_history", "_salmon_history", "_ecb_history", "_yahoo_histories"):
        monkeypatch.setattr(fd, n, down)
    monkeypatch.setattr(fd, "_power_history", lambda old: {"t": ["2026-12-15"], "v": [50.0]})
    fd.write("macro", {"series": {"laks": {"t": ["2026-12-01"], "v": [80.0]}}})
    doc = fd.fetch_macro()
    by = {e.split(":")[0]: e for e in doc["errors"]}
    assert by["laks"] == "laks: tidsavbrudd" and by["esb"].endswith("serien mangler") and "laks" in doc["series"] and "esb" not in doc["series"]


# ------------------------------------------------------------------------------------------------ the statement check
def _rows(**diff):
    return [{"year": y, "to": f"{y}-12-31", "metric": m, "label": m, "yahoo": 1.0, "brreg": 1.0, "currency": "NOK", "yahoo_line": "", "brreg_line": "", "diff": d,
             "over": d is not None and abs(d) > ck.TOLERANCE, "note": "", "journalnr": "J"} for y, ms in diff.pop("years").items() for m, d in ms.items()]


def test_a_result_line_over_an_agreeing_balance_is_not_a_warning():
    doc = {"items": [{"code": "KOG", "org": {}, "rows": _rows(years={"2024": {"revenue": -0.5, "net": 0.9, "assets": 0.0, "equity": 0.01}})},
                     {"code": "WWI", "org": {}, "rows": _rows(years={"2023": {"net": 0.3, "assets": -0.09, "equity": -0.13}, "2024": {"net": 0.1, "assets": None, "equity": 0.0}})}]}
    fl = ck.statement_flags(doc)
    assert {(r["code"], r["year"], r["metric"]): r["balance_ok"] for r in fl} == {
        ("KOG", "2024", "revenue"): True, ("KOG", "2024", "net"): True, ("WWI", "2023", "net"): False, ("WWI", "2023", "assets"): False,
        ("WWI", "2023", "equity"): False, ("WWI", "2024", "net"): False}                     # a balance that is missing is not an agreement
    (line,) = ck.problem_lines({"statements": doc})
    assert "WWI 2023, WWI 2024" in line and "KOG" not in line and "2 årsregnskap" in line
    html = ck.block_html({"statements": {**doc, "items": [{**c, "status": "sammenlignet", "flags": 1} for c in doc["items"]]}})
    assert "Se på disse:</b> WWI 2023, WWI 2024" in html and "avgrenset ulikt" in html and html.index(">WWI<") < html.index(">KOG<")


def test_a_check_is_due_after_a_week_after_an_error_and_after_a_partial_run(home):
    t = datetime(2026, 12, 13, 19, 28, tzinfo=UTC)
    assert ck.due("statements", t)
    src.record_run("check_statements", True, n=65, now=t)
    assert not ck.due("statements", t + timedelta(days=2)) and ck.due("statements", t + timedelta(days=9))
    src.record_run("check_statements", False, "HTTP 500", now=t + timedelta(days=1))
    assert ck.due("statements", t + timedelta(days=2))
    src.record_run("check_statements", True, n=65, note="delvis: Brønnøysund: HTTP 503 for 46", now=t + timedelta(days=2))
    assert ck.due("statements", t + timedelta(days=2))


def test_a_retry_asks_only_for_the_accounts_it_lacks(home, monkeypatch):
    asked = []
    monkeypatch.setattr(ck, "universe", lambda: [{"code": c, "symbol": f"{c}.OL"} for c in ("AAA", "BBB")])
    monkeypatch.setattr(ck, "newsweb_issuers", lambda: {})
    monkeypatch.setattr(ck.time, "sleep", lambda s: None)
    monkeypatch.setattr(ck, "_yahoo_currency", lambda *a: {"ccy": "NOK"})
    monkeypatch.setattr(ck, "fetch_accounts", lambda o: asked.append(o) or [])
    org = {"status": "norsk", "checked_at": "2026-12-13T19:00:00Z"}
    fd.write(ck.STM_FILE, {"orgs": {"AAA": {**org, "orgnr": "1"}, "BBB": {**org, "orgnr": "2"}}, "accounts": {"1": {"fetched_at": "2026-12-15T19:00:00Z", "records": []},
                                                                                                         "2": {"fetched_at": "2026-12-09T19:00:00Z", "records": []}}})
    day = datetime(2026, 12, 16).date()
    ck.check_statements(today=day, missing_only=True)
    assert asked == ["2"]
    ck.check_statements(today=day)
    assert asked == ["2", "1", "2"]


# ------------------------------------------------------------------------------------------------ the log's recorded restart
def test_a_recorded_restart_ends_the_warning_stays_visible_and_hides_no_later_change(home):
    row = {"code": "AAA", "date": "2026-12-12", "text": "start"}
    jg.append("note", row)
    jg.record_head(jg.verify())
    jg.log_path().unlink()                                      # the file is replaced by the recovered one
    jg.append("note", {**row, "text": "gjenfunnet"})
    jg.append("note", {**row, "text": "notat"})
    jg.record_head(jg.verify())
    assert len(jg.heads_consistent(jg.verify())) == 1
    r = CliRunner().invoke(cli.app, ["book", "restarted", "--reason", "Filen gikk tapt med den gamle PC-en"])
    assert r.exit_code == 0 and jg.heads_consistent(jg.verify()) == []
    (x,) = jg.restarts()
    assert x["rows"] == 2 and x["reason"] == "Filen gikk tapt med den gamle PC-en" and dh.log_health()["restarts"] == [x]
    jg.log_path().unlink()                                      # replaced again, and nobody said so
    jg.append("note", {**row, "text": "omskrevet"})
    assert len(jg.heads_consistent(jg.verify())) == 1
    with pytest.raises(ValueError):
        jg.record_restart(jg.verify(), "  ")


# ------------------------------------------------------------------------------------------------ the jobs
def test_the_missed_sunday_summary_is_written_once_the_next_evening(home, monkeypatch):
    wrote = []

    def write(day=None):
        p = wk.path_for(day)
        p.write_text("# Week", encoding="utf-8")
        wrote.append(p.name)
        return p, p.with_suffix(".html"), {"monday": pd.Timestamp("2026-12-07"), "missed": [], "logged": []}
    monkeypatch.setattr(wk, "write", write)
    monkeypatch.setattr(wk, "default_day", lambda now: pd.Timestamp("2026-12-13"))
    for _ in range(2):
        assert CliRunner().invoke(cli.app, ["book", "weekly", "--if-missing"]).exit_code == 0
    assert wrote == ["2026-W50.md"]


def test_the_jobs_put_the_slow_and_the_optional_last():
    d = Path(__file__).resolve().parents[1] / "scripts"
    weekly, evening = (d / "run_weekly.ps1").read_text(encoding="utf-8"), (d / "run_signals.ps1").read_text(encoding="utf-8")
    assert weekly.index("book weekly") < weekly.index("$oq backup") < weekly.index("$oq data check")
    tail = evening[evening.index("signals digest"):]
    assert all(x in tail for x in ('@("backup")', '"--if-missing"', '"--if-due"', '"--ensure"')) and tail.rstrip().endswith("exit $code")


def test_ensure_starts_the_server_only_when_it_is_down_and_opens_nothing(home, monkeypatch):
    started = []
    monkeypatch.setattr(dt, "open_window", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no window")))
    monkeypatch.setattr(dt, "start_server", lambda port: started.append(port))
    monkeypatch.setattr(dt, "wait_up", lambda port, proc=None: True)
    monkeypatch.setattr(dt, "is_up", lambda port=8060: True)
    assert dt.ensure() == "already running" and started == []
    monkeypatch.setattr(dt, "is_up", lambda port=8060: False)
    assert dt.ensure() == "started" and started == [8060]


# ------------------------------------------------------------------------------------------------ what a person reads
def test_signals_are_shown_in_norwegian_and_keep_their_keys():
    import numpy as np

    from osloquant import signals as sg
    from osloquant.dashboard.tall import SIGNALS_NO, norske_signaler, norske_tall

    days = pd.bdate_range("2025-01-01", periods=300)
    c = pd.DataFrame({"AAA": np.linspace(100, 200, 300)}, index=days)
    P = {k: c.copy() for k in ("open", "high", "low", "close", "volume")}
    ind = sg.indicators(P)
    frames = sg.signal_frames(P, ind)
    assert set(frames) == set(SIGNALS_NO)                              # a new signal needs its Norwegian name
    show = lambda s: norske_tall(norske_signaler(f"<p>{s}</p>"))  # noqa: E731
    for name in frames:
        shown = show(f"{name}: {sg._detail(name, 'AAA', days[-1], P, ind)}").replace("\u00a0", " ")
        assert SIGNALS_NO[name] in shown and not any(w in shown for w in ("close", "above", "below", "volume ", "average", "slope", " vs ", "-day")), shown
    assert show("Breakdown below 60d low close 289.00 below the 60-day low 295.60") == "<p>Brudd under 60-dagers lav slutt 289,00 under 60-dagers lav 295,60</p>"
    assert show("120-day channel slope -37%/yr; RSI 45") == "<p>120-dagers kanal, helling −37\u00a0% i året; RSI 45</p>"
    assert show("Volume up as Norway closes the day") == "<p>Volume up as Norway closes the day</p>"
    link = '<a href="/x?s=New 52-week high">Ny</a>'
    assert norske_signaler(link) == link                               # only the text, never an address


@pytest.mark.parametrize(("title", "kind"), [
    ("Outlet Group Holding ASA: Revenue update for November 2026", "driftstall"),
    ("Norwegian Air Shuttle ASA (NAS) - Traffic Figures for November 2026", "driftstall"),
    ("Höegh Autoliners ASA (HAUTO) - November 2026 Trading Update", "driftstall"),
    ("Equinor updates 2026 production guidance following temporary shut-ins", "driftstall"),
    ("Panoro Energy - Trading Statement and Operations Update", "driftstall"),
    ("Status update share buyback program", "børsmelding"),
    ("HAFNIA LIMITED: Updated key information relating to dividend for the third quarter 2026", "børsmelding"),
    ("Equinor ASA: Notifiable trading", "børsmelding"),
    ("OKEA ASA - Trading ex. dividend of NOK 2.00 today", "børsmelding"),
])
def test_monthly_operating_figures_weigh_more_than_a_formality(title, kind):
    from osloquant.dashboard import news as nw

    w, k = nw.kind_of({"title": title, "category": "ADDITIONAL REGULATED INFORMATION REQUIRED TO BE DISCLOSED UNDER THE LAWS OF A MEMBER STATE"})
    assert k == kind and (w == 4) == (kind == "driftstall")


def test_a_months_figures_stay_a_week_on_the_front_page_and_a_formality_three_days(home):
    from types import SimpleNamespace

    from osloquant.dashboard import news as nw

    cat = "ADDITIONAL REGULATED INFORMATION REQUIRED TO BE DISCLOSED UNDER THE LAWS OF A MEMBER STATE"
    item = lambda t, title: {"code": "AAA", "time": t, "title": title, "category": cat, "url": f"https://x/{title[:3]}"}  # noqa: E731
    fd.write("announcements", {"items": [item("2026-12-11T07:00:00Z", "Revenue update for November"), item("2026-12-11T08:00:00Z", "Mandate announcement"),
                                         item("2026-12-15T07:00:00Z", "Change of address"), item("2026-12-05T07:00:00Z", "Trading update for October")]})
    days = pd.bdate_range("2026-06-01", "2026-12-15")
    snap = SimpleNamespace(panel={"close": pd.DataFrame({"AAA": 100.0}, index=days)}, names={"AAA": "Alfa"})
    html = nw.front_html(snap, {"AAA"}, set(), now=datetime(2026, 12, 15, 21, tzinfo=UTC))
    assert html.count("Revenue update for November") == 1 and "Change of address" in html
    assert "Mandate announcement" not in html and "October" not in html and html.index("Revenue update") < html.index("Change of address")


def test_a_dividend_only_yahoo_has_is_listed_and_not_warned_about():
    n, y = {"amount": 1.0}, {"date": "2026-04-22", "amount": 1.0}
    doc = {"items": [{"code": "DNB", "notice": None, "yahoo": y, "flag": True}, {"code": "SOFF", "notice": n, "yahoo": None, "flag": True},
                     {"code": "BWLPG", "notice": n, "yahoo": y, "flag": True}]}
    (line,) = ck.problem_lines({"dividends": doc})
    assert "2 utbytter" in line and "BWLPG, SOFF" in line and "DNB" not in line and len(ck.dividend_flags(doc)) == 3
