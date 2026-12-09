"""When was each stock listed in Oslo? Listing periods per venue from ESMA's instrument register FIRDS (D77).

The dashboard used to call every stretch without prices a hole in the data. Some are not: Borr Drilling left Oslo Børs
at the end of 2024 and came back on Euronext Growth Oslo on 19 Dec 2025, so there was no Oslo price to have in 2025.
FIRDS (https://registers.esma.europa.eu) records, per ISIN and trading venue, the first and the last trading day. With
it a stretch without prices is one of three things:

- **ikke notert i Oslo** – FIRDS has no Oslo record for those days, and an admission starts right after them (or a
  listing ended right before them). Not a data fault; the price chart shades it.
- **mangler kurs** – FIRDS says the share was listed, the store has no price. A real gap, and still a warning.
- **ukjent** – FIRDS says nothing either way (its records start in 2018, and a record that is replaced by a newer one
  for the same ISIN and venue is gone from the search index). Treated as a gap, so nothing is hidden.

The register is asked for the universe's ISINs only (``resources/listing_isins.yaml``), at most once a week, in two
requests (the ISINs, then the issuers' LEIs to catch a successor ISIN). The result is cached in the private home as the
feed ``listings``; a failed fetch keeps the old cache. Terms: ESMA's legal notice allows reproduction with the source
acknowledged, and a transformed version must not suggest ESMA endorses it – the pages say «Kilde: ESMA FIRDS,
bearbeidet; ESMA står ikke bak dashbordet». No rate limit is stated; two requests a week is far below anything a free
register should notice.

The optional substitute line (Borr on NYSE × Norges Bank's USD/NOK) is for the chart only: it lives in this feed and is
never written into the price store, so signals, the desk and backtests never see it.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from importlib import resources
from urllib.parse import urlencode

import pandas as pd
import yaml

from osloquant.dashboard import feeds as fd
from osloquant.dashboard.dates import dato

FEED = "listings"
FIRDS = "https://registers.esma.europa.eu/solr/esma_registers_firds/select"
FIRDS_PAGE = "https://registers.esma.europa.eu/publication/searchRegister?core=esma_registers_firds"
TERMS = "https://www.esma.europa.eu/about-esma/legal-notice-and-data-protection"
VENUES = {"XOSL": "Oslo Børs", "XOAS": "Euronext Expand", "MERK": "Euronext Growth Oslo"}
SOURCE = "ESMA FIRDS (EUs register over finansielle instrumenter)"
ATTRIBUTION = "Kilde: ESMA FIRDS, bearbeidet; ESMA står ikke bak dashbordet"
FIELDS = "isin,mic,gnr_full_name,gnr_cfi_code,lei,mrkt_trdng_start_date,mrkt_trdng_trmination_date,status"
REFRESH_DAYS = 7             # the register changes when a company lists, moves or leaves: once a week is plenty
PAUSE = 2.0                  # seconds between the two requests
JOIN_DAYS = 5                # a record that starts this soon after another ends continues it (a new ISIN, a move of venue)
FIRDS_SINCE = pd.Timestamp("2018-01-03")   # MiFID II: FIRDS has nothing from before
KIND_NO = {"not_listed": "ikke notert i Oslo", "missing": "mangler kurs", "unknown": "ukjent"}
SUBST_LABEL = "NYSE-kurs × USD/NOK (erstatning, ikke Oslo-kurs)"


# ------------------------------------------------------------------------------------------------ the ISIN table
def isin_table() -> dict[str, dict]:
    """code -> {isins, source, found, note, substitute} from ``resources/listing_isins.yaml``."""
    text = resources.files("osloquant").joinpath("resources/listing_isins.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text) or {}
    base = doc.get("defaults") or {}
    out = {}
    for code, entry in (doc.get("codes") or {}).items():
        entry = entry or {}
        out[str(code)] = {"isins": [str(i) for i in entry.get("isins") or []], "source": entry.get("source") or base.get("source", ""),
                          "found": str(entry.get("found") or base.get("found", "")), "note": entry.get("note") or "",
                          "substitute": entry.get("substitute")}
    return out


def universe_codes() -> list[str]:
    from osloquant.recorders.yahoo.meta_recorder import load_universe

    return load_universe()["code"].tolist()


# ------------------------------------------------------------------------------------------------ the register
def _query(q: str) -> list[dict]:
    """One request to FIRDS' search index: the equity records on the three Oslo venues that match ``q``."""
    params = [("q", q), ("fq", "mic:(XOSL OR XOAS OR MERK)"), ("fq", "gnr_cfi_code:E*"), ("fq", "latest_received_flag:1"),
              ("fl", FIELDS), ("rows", "1000"), ("wt", "json")]
    doc = json.loads(fd._get(f"{FIRDS}?{urlencode(params)}", timeout=40))
    return (doc.get("response") or {}).get("docs") or []


def _day(s) -> str | None:
    """A FIRDS timestamp as a date; the open end («9999-12-31») as None."""
    if not s or str(s).startswith("9999"):
        return None
    return str(s)[:10]


def records(docs: list[dict]) -> list[dict]:
    out = []
    for d in docs:
        if d.get("mic") not in VENUES or not d.get("isin") or not d.get("mrkt_trdng_start_date"):
            continue
        out.append({"isin": d["isin"], "mic": d["mic"], "venue": VENUES[d["mic"]], "name": d.get("gnr_full_name") or "", "cfi": d.get("gnr_cfi_code") or "",
                    "lei": d.get("lei") or "", "start": _day(d["mrkt_trdng_start_date"]), "end": _day(d.get("mrkt_trdng_trmination_date")),
                    "status": d.get("status") or ""})
    return sorted(out, key=lambda r: (r["start"], r["mic"]))


def _near(a: str | None, b: str | None) -> bool:
    """b starts within JOIN_DAYS after a ends."""
    if not a or not b:
        return False
    gap = (pd.Timestamp(b) - pd.Timestamp(a)).days
    return 0 < gap <= JOIN_DAYS


def successors(own: list[dict], pool: list[dict]) -> list[dict]:
    """Records of the same issuer (LEI) and the same kind of share (CFI) that start right after one of ``own`` ends, or
    end right before one starts: a new ISIN for the same line. Concurrent lines (A and B shares) never qualify."""
    have = {r["isin"] for r in own}
    chain = list(own)
    added: list[dict] = []
    grew = True
    while grew:
        grew = False
        for r in pool:
            if r["isin"] in have or not any(r["lei"] == o["lei"] and r["cfi"] == o["cfi"] for o in chain):
                continue
            if any(_near(o["end"], r["start"]) or _near(r["end"], o["start"]) for o in chain):
                same = [x for x in pool if x["isin"] == r["isin"]]
                chain += same
                added += same
                have.add(r["isin"])
                grew = True
    return added


def periods(recs: list[dict]) -> list[dict]:
    """The records joined per venue: a record that starts within JOIN_DAYS of the previous one's end on the same venue
    continues it (a new ISIN for the same line)."""
    out: list[dict] = []
    for r in sorted(recs, key=lambda r: r["start"]):
        prev = next((p for p in reversed(out) if p["mic"] == r["mic"]), None)
        if prev and prev["end"] and (pd.Timestamp(r["start"]) - pd.Timestamp(prev["end"])).days <= JOIN_DAYS:
            prev["end"] = r["end"] if (r["end"] is None or r["end"] > prev["end"]) else prev["end"]
            if r["isin"] not in prev["isins"]:
                prev["isins"].append(r["isin"])
            continue
        out.append({"mic": r["mic"], "venue": r["venue"], "start": r["start"], "end": r["end"], "isins": [r["isin"]]})
    return sorted(out, key=lambda p: p["start"])


def build(table: dict[str, dict], codes: list[str], recs: list[dict], pool: list[dict]) -> dict[str, dict]:
    """Per universe code: its ISINs, its records and its periods, or «ukjent» with the reason."""
    items = {}
    for code in codes:
        entry = table.get(code)
        if not entry or not entry["isins"]:
            items[code] = {"state": "unknown", "isins": [], "periods": [], "records": [], "why": "ingen ISIN registrert i resources/listing_isins.yaml"}
            continue
        own = [r for r in recs if r["isin"] in entry["isins"]]
        if not own:
            items[code] = {"state": "unknown", "isins": entry["isins"], "periods": [], "records": [], "isin_source": entry["source"], "found": entry["found"],
                           "why": "FIRDS har ingen post på XOSL, XOAS eller MERK for ISIN-ene"}
            continue
        more = successors(own, pool)
        allrec = sorted(own + more, key=lambda r: (r["start"], r["mic"]))
        items[code] = {"state": "ok", "isins": entry["isins"] + sorted({r["isin"] for r in more}), "by_lei": sorted({r["isin"] for r in more}),
                       "name": own[-1]["name"], "lei": own[-1]["lei"], "records": allrec, "periods": periods(allrec),
                       "isin_source": entry["source"], "found": entry["found"], "note": entry["note"]}
    return items


def fetch(table: dict | None = None, codes: list[str] | None = None, pause: float = PAUSE, sleep=time.sleep) -> dict:
    """Ask FIRDS for the universe's records (two requests) and build the feed document. Raises when the first request
    fails, so the caller keeps the old cache; a failed LEI request only means no successor ISINs are found."""
    table = table if table is not None else isin_table()
    codes = codes if codes is not None else universe_codes()
    isins = sorted({i for c in codes for i in (table.get(c) or {}).get("isins", [])})
    if not isins:
        raise ValueError("ingen ISIN-er å spørre etter")
    recs = records(_query("isin:(" + " OR ".join(isins) + ")"))
    if not recs:
        raise ValueError("FIRDS svarte uten en eneste post for universets ISIN-er")
    errors = []
    pool = recs
    leis = sorted({r["lei"] for r in recs if r["lei"]})
    if leis:
        sleep(pause)
        try:
            pool = records(_query("lei:(" + " OR ".join(leis) + ")"))
        except Exception as e:  # noqa: BLE001 – the periods of the known ISINs stand without it
            errors.append(f"LEI-søket: {type(e).__name__}")
    items = build(table, codes, recs, pool)
    unknown = [c for c, it in items.items() if it["state"] != "ok"]
    if unknown:
        errors.append(f"ukjent for {len(unknown)}: {', '.join(unknown)}")
    return {"items": items, "errors": errors, "source": SOURCE, "url": FIRDS_PAGE, "terms": TERMS,
            "asked": {"isins": len(isins), "records": len(recs)}}


def fetch_feed() -> dict:
    """The weekly refresh: FIRDS, then the substitute lines (chart only) for codes that have a non-listed stretch."""
    doc = fetch()
    old = load() or {}
    subs, errs = substitutes(doc["items"], old.get("substitutes") or {})
    doc["substitutes"] = subs
    doc["errors"] = doc["errors"] + errs
    return doc


def load() -> dict | None:
    return fd.read(FEED)


def fresh(now: datetime | None = None, days: int | None = None) -> bool:
    """True when the cache was fetched less than a week ago: the evening job then leaves the register alone."""
    doc = load()
    if not doc or not doc.get("fetched_at"):
        return False
    try:
        t = datetime.strptime(doc["fetched_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return False
    return (now or datetime.now(UTC)) - t < timedelta(days=REFRESH_DAYS if days is None else days)


# ------------------------------------------------------------------------------------------------ reading the periods
def item(code: str, doc: dict | None = None) -> dict | None:
    doc = load() if doc is None else doc
    return ((doc or {}).get("items") or {}).get(code)


def periods_for(code: str, doc: dict | None = None) -> list[dict] | None:
    """The periods with Timestamps, or None when they are not known (no cache, no ISIN, no record)."""
    it = item(code, doc)
    if not it or it.get("state") != "ok":
        return None
    return [{**p, "start": pd.Timestamp(p["start"]), "end": pd.Timestamp(p["end"]) if p.get("end") else None} for p in it["periods"]]


def _cover(day: pd.Timestamp, ps: list[dict]) -> dict | None:
    return next((p for p in ps if p["start"] <= day and (p["end"] is None or day <= p["end"])), None)


def listed_on(code: str, day, doc: dict | None = None) -> bool | None:
    """Was the share listed on an Oslo venue that day? None when the periods are not known. Meant for recent days: for
    an old day a False can also mean the register has replaced the record for that time (see ``stretches``)."""
    ps = periods_for(code, doc)
    if ps is None:
        return None
    return _cover(pd.Timestamp(day).normalize(), ps) is not None


@lru_cache(maxsize=256)
def _year_sessions(year: int) -> tuple[pd.Timestamp, ...]:
    from osloquant.dashboard import sources as src

    closed = src.holidays(year)
    return tuple(d for d in pd.bdate_range(f"{year}-01-01", f"{year}-12-31") if d.date() not in closed)


def _sessions(a: pd.Timestamp, b: pd.Timestamp) -> list[pd.Timestamp]:
    """Oslo Børs' sessions from ``a`` to ``b`` (weekdays less the exchange's holidays)."""
    return [d for y in range(a.year, b.year + 1) for d in _year_sessions(y) if a <= d <= b]


def _why(kind: str, start=None, end=None, venue: str = "") -> str:
    if kind == "not_listed" and start is not None:
        return f"ESMA FIRDS: opptak til handel på {venue} fra {dato(start)}, ingen Oslo-notering i registeret dagene før"
    if kind == "not_listed" and end is not None:
        return f"ESMA FIRDS: handelen på {venue} sluttet {dato(end)}, ingen Oslo-notering i registeret etterpå"
    if kind == "missing":
        return f"notert på {venue} ifølge ESMA FIRDS, men lageret har ingen kurs"
    return "ESMA FIRDS sier ingenting om disse dagene – behandles som et hull"


def stretches(traded, ps: list[dict] | None, asof=None) -> list[dict]:
    """Every run of Oslo sessions without a price between the first price and ``asof``, classified: «not_listed»,
    «missing» (listed, no price) or «unknown». ``traded`` is the dates that have a price; ``ps`` the periods (None:
    not known, so every run is «unknown»). A run is split where a period starts or ends inside it."""
    t = pd.DatetimeIndex(pd.to_datetime(list(traded))).normalize().unique().sort_values()
    if not len(t):
        return []
    asof = pd.Timestamp(asof).normalize() if asof is not None else t[-1]
    days = _sessions(t[0], asof)
    pos = {d: i for i, d in enumerate(days)}
    have = set(t)
    ps = ps or []
    runs: list[tuple[list[pd.Timestamp], dict | None]] = []
    for d in days:
        if d in have:
            continue
        p = _cover(d, ps)
        if runs and pos[runs[-1][0][-1]] == pos[d] - 1 and runs[-1][1] is p:
            runs[-1][0].append(d)
        else:
            runs.append(([d], p))
    out = []
    for run, p in runs:
        a, b = run[0], run[-1]
        nxt = days[pos[b] + 1] if pos[b] + 1 < len(days) else None
        prv = days[pos[a] - 1] if pos[a] > 0 else None
        kind, why, venue = "unknown", _why("unknown"), None
        if not ps:
            why = "noteringsperiodene er ikke kjent (ingen ISIN eller ingen FIRDS-post)"
        elif p is not None:
            kind, why, venue = "missing", _why("missing", venue=p["venue"]), p["venue"]
        else:
            starting = next((q for q in ps if q["start"] > b and (nxt is None or q["start"] <= nxt)), None)
            ending = next((q for q in ps if q["end"] is not None and prv is not None and prv <= q["end"] < a), None)
            if starting is not None:
                kind, why, venue = "not_listed", _why("not_listed", start=starting["start"], venue=starting["venue"]), starting["venue"]
            elif ending is not None:
                kind, why, venue = "not_listed", _why("not_listed", end=ending["end"], venue=ending["venue"]), ending["venue"]
        out.append({"from": a, "to": b, "n": len(run), "kind": kind, "kind_no": KIND_NO[kind], "why": why, "venue": venue, "days": run})
    return out


def unregistered(traded, ps: list[dict] | None) -> list[dict]:
    """Runs of days with a price that no FIRDS record covers, from 2018 on: the share traded, but the register's record
    for that time has been replaced. Said on the data-health page so the periods are not read as complete."""
    if not ps:
        return []
    t = pd.DatetimeIndex(pd.to_datetime(list(traded))).normalize().unique().sort_values()
    t = t[t >= FIRDS_SINCE]
    out: list[dict] = []
    prev = None
    for d in t:
        if _cover(d, ps) is not None:
            prev = None
            continue
        if prev is not None and out:
            out[-1]["to"], out[-1]["n"] = d, out[-1]["n"] + 1
        else:
            out.append({"from": d, "to": d, "n": 1})
        prev = d
    return out


def not_listed_days(code: str, traded, asof=None, doc: dict | None = None) -> set[pd.Timestamp]:
    return {d for s in stretches(traded, periods_for(code, doc), asof) if s["kind"] == "not_listed" for d in s["days"]}


def period_text(p: dict) -> str:
    """«Euronext Growth Oslo 19. des. 2025 – 20. mai 2026» / «Oslo Børs fra 21. mai 2026»."""
    end = p.get("end")
    return f'{p["venue"]} ' + (f'{dato(p["start"])} – {dato(end)}' if end else f'fra {dato(p["start"])}')


# ------------------------------------------------------------------------------------------------ the substitute line (chart only)
def _store_dates(code: str) -> pd.DatetimeIndex:
    from osloquant.domain import Stock1dAdjKdata

    df = Stock1dAdjKdata.query_data(code=code, columns=["timestamp", "close"])
    if df is None or df.empty:
        return pd.DatetimeIndex([])
    return pd.DatetimeIndex(pd.to_datetime(df.dropna(subset=["close"])["timestamp"])).normalize()


def _foreign_closes(symbol: str, start: str, end: str) -> dict[str, float]:
    """Daily closes as quoted (not adjusted) of a line abroad, from Yahoo Finance."""
    import yfinance as yf

    h = yf.Ticker(symbol).history(start=start, end=end, interval="1d", auto_adjust=False)["Close"].dropna()
    idx = pd.DatetimeIndex(h.index)
    idx = idx.tz_localize(None) if idx.tz is not None else idx
    return {f"{d:%Y-%m-%d}": round(float(v), 4) for d, v in zip(idx.normalize(), h.tolist(), strict=True)}


def _usdnok(start: str, end: str) -> dict[str, float]:
    """Norges Bank's USD/NOK fixing (NLOD) for the days between ``start`` and ``end``."""
    import csv
    import io

    text = fd._get(f"{fd.NORGES_BANK}/EXR/B.USD.NOK.SP?format=csv&startPeriod={start}&endPeriod={end}&locale=en").decode("utf-8-sig")
    return {r["TIME_PERIOD"]: float(r["OBS_VALUE"]) for r in csv.DictReader(io.StringIO(text), delimiter=";") if r.get("OBS_VALUE")}


def substitutes(items: dict[str, dict], old: dict, table: dict | None = None) -> tuple[dict, list[str]]:
    """For each code with a substitute line in the ISIN table and a non-listed stretch in the store: the foreign closes
    and Norges Bank's rate for those days. A failure keeps the old line and is named."""
    table = table if table is not None else isin_table()
    out, errors = {}, []
    doc = {"items": items}
    for code, entry in table.items():
        sub = entry.get("substitute")
        if not sub or code not in items:
            continue
        try:
            st = [s for s in stretches(_store_dates(code), periods_for(code, doc)) if s["kind"] == "not_listed"]
            if not st:
                continue
            a = f'{min(s["from"] for s in st) - pd.Timedelta(days=7):%Y-%m-%d}'
            b = f'{max(s["to"] for s in st) + pd.Timedelta(days=7):%Y-%m-%d}'
            closes = _foreign_closes(sub["symbol"], a, b)
            fx = _usdnok(a, b)
            if not closes or not fx:
                raise ValueError("tom serie")
            out[code] = {"symbol": sub["symbol"], "venue": sub.get("venue", ""), "currency": sub.get("currency", "USD"), "close": closes, "fx": fx,
                         "src": f'{sub["symbol"]} ({sub.get("venue", "")}) sluttkurs i {sub.get("currency", "USD")} fra Yahoo Finance × Norges Banks USD/NOK samme dag (NLOD)',
                         "fetched": datetime.now(UTC).strftime("%Y-%m-%d")}
        except Exception as e:  # noqa: BLE001 – the chart shows the shaded band without the line
            errors.append(f"erstatningslinje {code}: {type(e).__name__}")
            if code in old:
                out[code] = old[code]
    return out, errors


def substitute_series(code: str, days: list[pd.Timestamp], factor: float = 1.0, doc: dict | None = None) -> dict | None:
    """The substitute line on the given Oslo sessions: foreign close × the day's USD/NOK (or the last before) × ``factor``
    (the Oslo series' own dividend adjustment where the line joins it). None when there is no line."""
    doc = load() if doc is None else doc
    sub = ((doc or {}).get("substitutes") or {}).get(code)
    if not sub:
        return None
    fx = pd.Series(sub["fx"]).sort_index()
    fx.index = pd.DatetimeIndex(fx.index)
    t, v = [], []
    for d in days:
        c = sub["close"].get(f"{d:%Y-%m-%d}")
        r = fx[fx.index <= d]
        if c is None or not len(r):
            continue
        t.append(f"{d:%Y-%m-%d}")
        v.append(round(c * float(r.iloc[-1]) * factor, 4))
    if not t:
        return None
    return {"label": SUBST_LABEL, "t": t, "v": v, "src": sub["src"] + (f", justert med Oslo-seriens utbyttefaktor {factor:.4f}" if abs(factor - 1) > 1e-6 else "")
            + ". Ikke en Oslo-kurs: brukes bare i grafen, aldri i signaler, desk eller tester."}
