"""Two cross-checks of the Yahoo data the dashboard already uses, for the existing universe only (DECISIONS D78).

1. **Dividends against NewsWeb.** Oslo Børs' NewsWeb ex-date notices (category 1101, «EX DATE») state the amount, its
   currency and the ex-date. They are compared with the dividends Yahoo gave the store (``StockAction``, after cleaning
   rule 0): a dividend Yahoo lacks, one NewsWeb lacks, another ex-date, or an amount more than 2 % off once the notice's
   amount is converted to NOK at Norges Bank's rate for the ex-date.
2. **Annual statements against Brønnøysund.** For the companies registered in Norway, Yahoo's annual revenue, operating
   profit, net profit, total assets and equity against the accounts filed with Regnskapsregisteret (NLOD, no key). The
   organisation number comes from the legal name NewsWeb lists for the ticker, looked up in GLEIF's LEI register and
   confirmed in Enhetsregisteret (or, failing GLEIF, an exact-name hit in Enhetsregisteret). It is never guessed.

The checks only report: nothing in the store is changed. They run weekly (``oq data check`` from the Sunday task) and
on demand, and are cached in the private home (``feeds/check_dividends.json``, ``feeds/check_statements.json``). A failed
run keeps the old cache; a source that fails for one company keeps that company's old figures. From NewsWeb only the
headline, the link, the time and the parsed figures are stored – never the message text.
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
import unicodedata
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote, urlencode

import pandas as pd

from osloquant.dashboard import feeds as fd

DIV_FILE, STM_FILE = "check_dividends", "check_statements"
PARSER = 2                       # notices cached by an older parser are fetched and read again once
TOLERANCE = 0.02                 # 2 %: the limit for an amount or a statement line
DIV_DAYS = 730                   # the dividends of the last two years are checked
MATCH_DAYS = 7                   # a Yahoo dividend this close to a notice's ex-date is the same dividend
YAHOO_GRACE_DAYS = 3             # Yahoo sometimes adds a dividend a day or two after the ex-date
NEWSWEB_PAUSE = 0.6              # seconds between NewsWeb requests, as the dividend audit
BRREG_PAUSE = 0.5                # Brønnøysund states no limit; one request per company a week, gently
GLEIF_PAUSE = 1.1                # GLEIF allows 60 requests a minute
RETRY_DAYS = 3                   # a retry (--if-due) leaves accounts fetched this recently alone
ORG_DAYS = 90                    # an organisation-number lookup is repeated after this many days
CCY_DAYS = 180                   # Yahoo's reporting currency per company, asked again after this many days

BRREG_ACCOUNTS = "https://data.brreg.no/regnskapsregisteret/regnskap"
BRREG_ENTITIES = "https://data.brreg.no/enhetsregisteret/api/enheter"
BRREG_PAGE = "https://virksomhet.brreg.no/nb/oppslag/enheter"
GLEIF = "https://api.gleif.org/api/v1/lei-records"
GLEIF_PAGE = "https://search.gleif.org/#/record"
NB_SOURCE = "Norges Bank, valutakurser (NLOD), fixing 14:15"

TERMS = {
    "dividends": "NewsWeb: privat bruk, ikke publiser innholdet (Oslo Børs' merknad om opphavsrett); Norges Bank: NLOD 2.0",
    "statements": "Brønnøysundregistrene: NLOD 2.0, kilde oppgis; GLEIF: CC0; Enhetsregisteret: NLOD 2.0",
}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def universe() -> list[dict]:
    """The stocks in the hand-kept universe file (code, name, Yahoo symbol). The checks never add one."""
    from osloquant.recorders.yahoo.meta_recorder import load_universe

    u = load_universe()
    return [{"code": r.code, "name": r.name, "symbol": r.symbol} for r in u.itertuples()]


def _days_ago(iso: str | None, today: date) -> int | None:
    try:
        return (today - date.fromisoformat(str(iso)[:10])).days
    except ValueError:
        return None


# ================================================================================================ 1. dividends
CCY = r"(?<![A-Za-z])(NOK|USD|US\$|\$|EUR|DKK|SEK|GBP|kroner|kr\.?)"
CCY_AFTER = r"(NOK|USD|EUR|DKK|SEK|GBP|kroner|kr)\b"
NUM = r"(\d{1,6}(?:[.,]\d{1,6})?)"
_PAIR = re.compile(rf"{CCY}\s?{NUM}|{NUM}\s?{CCY_AFTER}")
_CCY_NAME = {"US$": "USD", "$": "USD", "KR": "NOK", "KR.": "NOK", "KRONER": "NOK"}
_BIG = re.compile(r"(?i)^\s*(?:million|mill\b|mln|billion|bn\b|mrd|milliard)")
_PER_SHARE = re.compile(r"(?i)per (?:common |ordinary )?share|per aksje|dividend|utbytte|distribution|utdeling")
#: Oslo Børs' key-information template: «Ordinary cash dividend amount: 0.35 Extraordinary cash dividend amount: 0.35
#: Announced currency: USD», in Norwegian «Utbyttebeløp: 10,00 per aksje Annonsert valuta: NOK»
_STRUCT_AMOUNT = re.compile(r"(?i)(?:dividend amount|utbyttebeløp)\s*:\s*" + NUM)
_STRUCT_CCY = re.compile(r"(?i)(?:announced|declared|annonsert|erklært)\s+(?:currency|valuta)\s*:\s*([A-Z]{3})\b")
_DIVIDEND = re.compile(r"(?i)dividend|utbytte|distribution|utdeling|return of (?:paid[- ]in )?capital|tilbakebetaling")
_NOT_DIVIDEND = re.compile(r"(?i)\brights?\b|tegningsrett|\bretter\b|warrant|subsequent offering|repair offering|reparasjonsemisjon|share split|"
                           r"aksjesplitt|spleis|merger|fusjon|bonus share|consolidation of shares")
_TODAY = re.compile(r"(?i)\btoday\b|\bi dag\b|fra og med i dag|fra dags dato")
MONTHS = {"january": 1, "januar": 1, "jan": 1, "february": 2, "februar": 2, "feb": 2, "march": 3, "mars": 3, "mar": 3, "april": 4, "apr": 4,
          "may": 5, "mai": 5, "june": 6, "juni": 6, "jun": 6, "july": 7, "juli": 7, "jul": 7, "august": 8, "aug": 8, "september": 9,
          "sept": 9, "sep": 9, "october": 10, "oktober": 10, "oct": 10, "okt": 10, "november": 11, "nov": 11, "december": 12,
          "desember": 12, "dec": 12, "des": 12}
DATE = (r"(?P<iso>\d{4}-\d{2}-\d{2})|(?P<dd>\d{1,2})\.(?P<dm>\d{1,2})\.(?P<dy>\d{4})"
        r"|(?P<d1>\d{1,2})\.?\s+(?P<m1>[A-Za-zæøå]{3,9})\.?\s+(?P<y1>\d{4})|(?P<m2>[A-Za-z]{3,9})\.?\s+(?P<d2>\d{1,2})(?:st|nd|rd|th)?,?\s+(?P<y2>\d{4})")
_EX_LABEL = re.compile(r"(?i)\b(?:ex|eks)\W{0,3}(?:dividend\W{0,2}|utbytte\W{0,2})?dat(?:e|o)\b")
_EX_DIV = re.compile(r"(?i)\b(?:ex|eks)\W{0,3}(?:dividend|utbytte)\b")
_AFTER_LABEL = re.compile(r"\s*(?:is|er|will be|:|-|–)?\s*(?:on\s+|the\s+|den\s+)?(?:" + DATE + ")")
_AFTER_TODAY = re.compile(r"(?i)[,\s]*(?:on\s+|the\s+|den\s+|being\s+)?(?:" + DATE + ")")
_AFTER_EX_DIV = re.compile(r"\s*(?:on\s+)?(?:" + DATE + ")")
_FROM = re.compile(r"(?i)\b(?:as from|from and including|from|fra og med|fra)\s+(?:" + DATE + ")")


def _date(m: re.Match) -> str | None:
    g = m.groupdict()
    try:
        if g.get("iso"):
            return date.fromisoformat(g["iso"]).isoformat()
        if g.get("dd"):
            return date(int(g["dy"]), int(g["dm"]), int(g["dd"])).isoformat()
        if g.get("d1") and (g.get("m1") or "").lower() in MONTHS:
            return date(int(g["y1"]), MONTHS[g["m1"].lower()], int(g["d1"])).isoformat()
        if g.get("m2") and g["m2"].lower() in MONTHS:
            return date(int(g["y2"]), MONTHS[g["m2"].lower()], int(g["d2"])).isoformat()
    except ValueError:
        return None
    return None


def explicit_ex_date(text: str) -> str | None:
    """An ex-date written out: «Ex-date: 4 May 2026», «Ex. date: 13 November 2026», «from today, November 20, 2026»,
    «Ex. dividend 21 March 2025», «ex dividend of NOK 2.50 per share from and including 28 May 2026». A «from <date>»
    after «today» is another exchange's date (BW LPG: «from today and on the New York Stock Exchange from 4 December»)
    and is not read."""
    text = text or ""
    for m in _EX_LABEL.finditer(text):
        d = _AFTER_LABEL.match(text, m.end())
        if d and _date(d):
            return _date(d)
    for m in _TODAY.finditer(text):
        d = _AFTER_TODAY.match(text, m.end())
        if d and _date(d):
            return _date(d)
    for m in _EX_DIV.finditer(text):
        d = _AFTER_EX_DIV.match(text, m.end())
        if d and _date(d):
            return _date(d)
        window = text[m.end():m.end() + 110]
        if _TODAY.search(window):
            continue
        d = _FROM.search(window)
        if d and _date(d):
            return _date(d)
    return None


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def amounts(text: str, need_context: bool) -> list[tuple[str, float]]:
    """(currency, amount) pairs in a text. In a message body only amounts next to «per share» or «dividend» count, and
    never an amount in millions."""
    out = []
    parts, cur = _STRUCT_AMOUNT.findall(text or ""), _STRUCT_CCY.search(text or "")
    if parts and cur:                    # an ordinary and an extraordinary amount on one notice are one payment on the day
        out.append((cur.group(1).upper(), round(sum(_num(x) for x in parts), 6)))
    for m in _PAIR.finditer(text or ""):
        ccy = (m.group(1) or m.group(4) or "").upper()
        ccy = _CCY_NAME.get(ccy, ccy)
        num = m.group(2) or m.group(3)
        if _BIG.match(text[m.end():m.end() + 12]):
            continue
        if need_context and not _PER_SHARE.search(text[max(0, m.start() - 60):m.end() + 40]):
            continue
        try:
            out.append((ccy, _num(num)))
        except ValueError:
            continue
    return out


def _pick_amount(pairs: list[tuple[str, float]]) -> tuple[str | None, float | None]:
    """The NOK amount when the notice gives one (BW LPG states both NOK and USD), otherwise the first."""
    pairs = [p for p in pairs if p[1] > 0]
    if not pairs:
        return None, None
    nok = [p for p in pairs if p[0] == "NOK"]
    return nok[0] if nok else pairs[0]


def oslo_day(published: str) -> str:
    t = pd.Timestamp(published)
    t = t.tz_localize("UTC") if t.tzinfo is None else t
    return f"{t.tz_convert('Europe/Oslo'):%Y-%m-%d}"


def parse_notice(title: str, body: str | None, published: str) -> dict:
    """What an ex-date notice says: kind («utbytte», «annet», «ukjent»), amount, currency and ex-date. The title is read
    first; the body only when the title lacks the amount or the date. The ex-date is the one written out, otherwise the
    Oslo day of publication when the notice says «today»."""
    text = f"{title or ''} {body or ''}"
    kind = "utbytte" if _DIVIDEND.search(text) else ("annet" if _NOT_DIVIDEND.search(text) else "ukjent")
    if _NOT_DIVIDEND.search(title or "") and not _DIVIDEND.search(title or ""):
        kind = "annet"
    ccy, amt = _pick_amount(amounts(title or "", False))
    how = "tittel"
    if amt is None and body:
        ccy, amt = _pick_amount(amounts(body, True))
        how = "melding"
    ex = explicit_ex_date(title or "") or (explicit_ex_date(body) if body else None)
    if ex is None and _TODAY.search(text):
        ex = oslo_day(published)
    return settle_date({"title": title, "time": published, "kind": kind, "amount": amt, "currency": ccy, "ex_date": ex, "how": how},
                       keep=("kind", "amount", "currency", "ex_date", "how", "date_note"))


def settle_date(n: dict, keep: tuple[str, ...] | None = None) -> dict:
    """A notice whose headline says «today» is published on the ex-date. When its text names a date more than three
    days from the day it was published, the text has a typo (SpareBank 1 Sør-Norge, 24 Apr 2026: «i dag» with the
    year 2025): the publication day is used, and the note says so."""
    ex, pub = n.get("ex_date"), oslo_day(n["time"]) if n.get("time") else None
    if ex and pub and _TODAY.search(n.get("title") or "") and abs((date.fromisoformat(ex) - date.fromisoformat(pub)).days) > 3:
        n = {**n, "ex_date": pub, "date_note": f"meldingen sier «i dag», men teksten oppgir {ex}; publiseringsdagen {pub} er brukt"}
    return {k: n.get(k) for k in keep} if keep else n


def needs_body(title: str) -> bool:
    """The body is read only when the title lacks the amount or the ex-date (neither written out nor «today»)."""
    p = parse_notice(title, None, "2000-01-01T00:00:00Z")
    if p["kind"] == "annet":                       # ex rights, a split: not a dividend, nothing to read
        return False
    return p["amount"] is None or p["ex_date"] is None


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def _newsweb_list(code: str, start: date, end: date) -> list[dict]:
    """Every category-1101 message for one issuer between two dates; a window NewsWeb overflows is halved."""
    url = f"{fd.NEWSWEB}/list?issuer={code}&category=1101&fromDate={start:%Y-%m-%d}&toDate={end:%Y-%m-%d}"
    doc = json.loads(fd._get(url, method="POST"))["data"]
    time.sleep(NEWSWEB_PAUSE)
    if doc.get("overflow") and (end - start).days > 1:
        mid = start + (end - start) / 2
        return _newsweb_list(code, start, mid) + _newsweb_list(code, mid + timedelta(days=1), end)
    return doc.get("messages", [])


def _newsweb_body(message_id) -> str:
    full = json.loads(fd._get(f"{fd.NEWSWEB}/message?messageId={message_id}"))["data"]["message"]
    time.sleep(NEWSWEB_PAUSE)
    return _text(full.get("body", ""))


def fetch_nb_rates(ccys: set[str], start: date, end: date) -> dict[str, dict[str, float]]:
    """NOK per unit of each currency by day, from Norges Bank's open exchange-rate series. A rate quoted per 100 (DKK,
    SEK) is divided by its unit multiplier."""
    if not ccys:
        return {}
    flow = "+".join(sorted(ccys))
    text = fd._get(f"{fd.NORGES_BANK}/EXR/B.{flow}.NOK.SP?format=csv&startPeriod={start:%Y-%m-%d}&endPeriod={end:%Y-%m-%d}&locale=en").decode("utf-8-sig")
    out: dict[str, dict[str, float]] = {}
    for r in csv.DictReader(io.StringIO(text), delimiter=";"):
        if r.get("OBS_VALUE") in (None, ""):
            continue
        out.setdefault(r["BASE_CUR"], {})[r["TIME_PERIOD"]] = float(r["OBS_VALUE"]) / 10 ** int(r.get("UNIT_MULT") or 0)
    return out


def nb_link(ccy: str, day: str) -> str:
    d = date.fromisoformat(day)
    return f"{fd.NORGES_BANK}/EXR/B.{ccy}.NOK.SP?format=csv&startPeriod={d - timedelta(days=7):%Y-%m-%d}&endPeriod={d:%Y-%m-%d}&locale=en"


def rate_on(rates: dict[str, dict[str, float]], ccy: str, day: str) -> tuple[float | None, str | None]:
    """The rate fixed on ``day``, or on the last business day before it (a holiday has no fixing)."""
    series = rates.get(ccy) or {}
    earliest = f"{date.fromisoformat(day) - timedelta(days=7):%Y-%m-%d}"
    days = [d for d in series if earliest <= d <= day]
    if not days:
        return None, None
    d = max(days)
    return series[d], d


def yahoo_dividends(codes: list[str], since: date) -> tuple[dict[str, list[tuple[str, float]]], dict[str, list[tuple[str, float]]]]:
    """code -> [(ex-date, NOK per share)] from the store (Yahoo, after cleaning rule 0), and code -> [(day, split ratio)]
    for every split in the store: Yahoo divides the dividends before a split by its ratio."""
    from osloquant.contract.api import get_data
    from osloquant.domain import StockAction

    divs: dict[str, list[tuple[str, float]]] = {}
    splits: dict[str, list[tuple[str, float]]] = {}
    try:
        df = get_data(StockAction, columns=["code", "timestamp", "dividend", "split"])
    except Exception:  # noqa: BLE001 – an empty or missing table is an answer too
        return divs, splits
    if df is None or df.empty:
        return divs, splits
    df = df[df["code"].isin(codes)].sort_values("timestamp")
    for r in df.itertuples():
        day = f"{pd.Timestamp(r.timestamp):%Y-%m-%d}"
        if (r.dividend or 0) > 0 and day >= f"{since:%Y-%m-%d}":
            divs.setdefault(r.code, []).append((day, float(r.dividend)))
        if (r.split or 0) > 0 and r.split != 1:
            splits.setdefault(r.code, []).append((day, float(r.split)))
    return divs, splits


_SPECIAL = re.compile(r"(?i)special|extraordinary|ekstraordin|særskilt|additional|tilleggs")
_REGULAR = re.compile(r"(?i)regular|ordinary|ordinær")


def _rank(n: dict) -> tuple:
    return (n.get("currency") != "NOK", bool(re.search(r"[æøåÆØÅ]", n["title"])), n["id"])


def _events(notices: list[dict]) -> list[dict]:
    """One event per company and ex-date. A notice in two languages, a key-information notice and the ex-date notice
    are one dividend: the notice published on the ex-date with an amount wins (it states the total), a NOK amount
    before another currency, English before Norwegian. When only key-information notices give the amount and they
    name a regular and a special dividend (Gjensidige), the two are summed."""
    groups: dict[tuple, list[dict]] = {}
    for n in notices:
        if n.get("ex_date") and n.get("kind") != "annet":
            groups.setdefault((n["code"], n["ex_date"]), []).append(n)
    out = []
    for (_, ex), ns in sorted(groups.items()):
        with_amount = [n for n in ns if n.get("amount") is not None]
        on_day = [n for n in with_amount if oslo_day(n["time"]) == ex]
        best, summed = None, None
        if on_day:
            best = sorted(on_day, key=_rank)[0]
        elif with_amount:
            special = sorted((n for n in with_amount if _SPECIAL.search(n["title"])), key=_rank)
            regular = sorted((n for n in with_amount if _REGULAR.search(n["title"]) and not _SPECIAL.search(n["title"])), key=_rank)
            if special and regular and special[0]["currency"] == regular[0]["currency"]:
                best = regular[0]
                summed = {"amount": round(regular[0]["amount"] + special[0]["amount"], 6), "parts": [regular[0]["id"], special[0]["id"]]}
            else:
                best = sorted(with_amount, key=_rank)[0]
        else:
            best = sorted(ns, key=_rank)[0]
        ev = {**best, "also": [n["id"] for n in ns if n is not best]}
        if summed:
            ev["amount"], ev["parts"] = summed["amount"], summed["parts"]
        out.append(ev)
    return out


def _split_factor(splits: list[tuple[str, float]], ex: str) -> tuple[float, list[tuple[str, float]]]:
    after = [(d, r) for d, r in splits if d > ex]
    f = 1.0
    for _, r in after:
        f *= r
    return f, after


def _days(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def compare_dividends(notices: list[dict], yahoo: dict[str, list[tuple[str, float]]], rates: dict, codes: list[str], since: date,
                      today: date, splits: dict[str, list[tuple[str, float]]] | None = None) -> list[dict]:
    """One row per dividend in either source: matched or not, and what is off. ``codes`` are the companies whose
    NewsWeb list is known; a Yahoo dividend without a notice is only counted for those. A notice's amount is divided by
    the splits after its ex-date, as Yahoo divides its own. Matching is on the same day first, then the nearest day
    within a week."""
    splits = splits or {}
    events = sorted((e for e in _events(notices) if e["ex_date"] >= f"{since:%Y-%m-%d}"), key=lambda e: (e["code"], e["ex_date"]))
    used: dict[tuple[str, str], int] = {}
    match: dict[int, tuple[str, float]] = {}
    for i, e in enumerate(events):                                     # pass 1: the same day
        for d, a in yahoo.get(e["code"], []):
            if d == e["ex_date"] and (e["code"], d) not in used:
                used[(e["code"], d)], match[i] = i, (d, a)
                break
    for i, e in enumerate(events):                                     # pass 2: the nearest day within a week
        if i in match:
            continue
        cands = [(d, a) for d, a in yahoo.get(e["code"], []) if (e["code"], d) not in used and _days(d, e["ex_date"]) <= MATCH_DAYS]
        if cands:
            d, a = min(cands, key=lambda c: _days(c[0], e["ex_date"]))
            used[(e["code"], d)], match[i] = i, (d, a)
    rows = []
    for i, e in enumerate(events):
        ex = e["ex_date"]
        row = {"code": e["code"], "notice": {k: e.get(k) for k in ("id", "title", "time", "url", "amount", "currency", "ex_date", "how", "also", "parts")},
               "yahoo": None, "rate": None, "nw_nok": None, "diff": None, "issues": [], "note": "", "split": None}
        factor, after = _split_factor(splits.get(e["code"], []), ex)
        notes = [e["date_note"]] if e.get("date_note") else []
        if e.get("amount") is not None:
            amount = e["amount"] / factor
            if after:
                row["split"] = {"factor": factor, "days": [d for d, _ in after]}
                notes.append("beløpet er delt på splitten etter eks-datoen (" + ", ".join(f"{r:g}:1 {d}" for d, r in after) + "), som Yahoo gjør")
            if e.get("parts"):
                notes.append("ordinært og ekstra utbytte fra to meldinger, lagt sammen")
            if e["currency"] == "NOK":
                row["nw_nok"] = amount
            else:
                r, rd = rate_on(rates, e["currency"], ex)
                if r is not None:
                    row["rate"] = {"ccy": e["currency"], "value": r, "date": rd, "source": NB_SOURCE, "url": nb_link(e["currency"], rd)}
                    row["nw_nok"] = amount * r
                else:
                    notes.append(f"ingen Norges Bank-kurs for {e['currency']} ved eks-dato – beløpet er ikke sammenlignet")
        if i not in match:
            twin = next((events[j] for (c, d), j in used.items() if c == e["code"] and _days(d, ex) <= MATCH_DAYS), None)
            if twin is not None and (e.get("amount") is None or twin.get("amount") is None or abs(e["amount"] - twin["amount"]) < 1e-9):
                notes.append(f"trolig samme utbytte som meldingen med eks-dato {twin['ex_date']} (rettet eller meldt to ganger)")
                row["duplicate"] = True
            elif ex > f"{today:%Y-%m-%d}" or (today - date.fromisoformat(ex)).days < YAHOO_GRACE_DAYS:
                notes.append("eks-datoen er ikke passert eller er helt ny – Yahoo legger ofte inn utbyttet en dag eller to etter")
                row["pending"] = True
            else:
                row["issues"].append("Yahoo mangler utbyttet")
            row["note"] = "; ".join(notes)
            rows.append(row)
            continue
        d, a = match[i]
        row["yahoo"] = {"date": d, "amount": a}
        if d != ex:
            row["issues"].append("ulik eks-dato")
        if row["nw_nok"]:
            row["diff"] = a / row["nw_nok"] - 1
            if abs(row["diff"]) > TOLERANCE:
                row["issues"].append("ulikt beløp")
                if row["rate"]:
                    row["implied_rate"] = a * factor / e["amount"]
                    notes.append(f"Yahoos kronebeløp svarer til kurs {row['implied_rate']:.4f} NOK/{e['currency']}, Norges Bank hadde {row['rate']['value']:.4f}")
        elif e.get("amount") is None:
            notes.append("meldingen oppgir ikke beløpet – bare datoen er sammenlignet")
        row["note"] = "; ".join(notes)
        rows.append(row)
    for code in codes:
        for d, a in yahoo.get(code, []):
            if (code, d) in used or d < f"{since + timedelta(days=MATCH_DAYS):%Y-%m-%d}" or d > f"{today:%Y-%m-%d}":
                continue
            rows.append({"code": code, "notice": None, "yahoo": {"date": d, "amount": a}, "rate": None, "nw_nok": None, "diff": None,
                         "issues": ["NewsWeb mangler melding"], "split": None,
                         "note": "ingen eks-dato-melding (kategori 1101) innen en uke – utstederen kan ha meldt utbyttet i en annen kategori"})
    for r in rows:
        r["flag"] = bool(r["issues"])
    return sorted(rows, key=lambda r: (r["code"], (r["notice"] or {}).get("ex_date") or r["yahoo"]["date"]))


def check_dividends(today: date | None = None, codes: list[str] | None = None, log=None) -> dict:
    """Fetch the ex-date notices (incrementally: a code already listed is asked only from a week before its last list),
    parse the new ones, convert with Norges Bank and compare with the store. One issuer that fails keeps its cached
    notices; when NewsWeb answers for no code the run raises, so the old cache is kept as it was."""
    today = today or datetime.now(UTC).date()
    since = today - timedelta(days=DIV_DAYS)
    codes = codes or [u["code"] for u in universe()]
    old = fd.read(DIV_FILE) or {}
    if old.get("parser") != PARSER:
        old = {}
    notices: dict[str, dict] = {str(k): v for k, v in (old.get("notices") or {}).items()}
    listed: dict[str, str] = dict(old.get("listed_to") or {})
    errors, ok_codes, bodies, answered = [], [], 0, 0
    for code in codes:
        start = since
        if listed.get(code) and listed[code] >= f"{since:%Y-%m-%d}":
            start = max(since, date.fromisoformat(listed[code]) - timedelta(days=7))
        try:
            msgs = _newsweb_list(code, start, today)
        except Exception as e:  # noqa: BLE001 – one issuer down keeps its cached notices
            errors.append(f"NewsWeb {code}: {fd.why(e)}")
            if listed.get(code):
                ok_codes.append(code)
            continue
        ok_codes.append(code)
        answered += 1
        listed[code] = f"{today:%Y-%m-%d}"
        for m in msgs:
            mid = str(m["messageId"])
            if mid in notices or m.get("correctedByMessageId"):
                continue
            title, published = m.get("title", ""), m.get("publishedTime", "")
            body = None
            if needs_body(title):
                try:
                    body = _newsweb_body(mid)
                    bodies += 1
                except Exception as e:  # noqa: BLE001
                    errors.append(f"NewsWeb melding {mid}: {fd.why(e)}")
                    continue
            parsed = parse_notice(title, body, published)
            del body                                                # the text is read, never kept
            notices[mid] = {"id": int(mid), "code": code, "title": title, "time": published,
                            "url": f"https://newsweb.oslobors.no/message/{mid}", **parsed}
        if log:
            log(f"{code}: {sum(1 for n in notices.values() if n['code'] == code)} ex-date notices")
    if codes and not answered:                                      # NewsWeb down: the run failed, last week's result stays
        raise RuntimeError("NewsWeb svarte ikke for noen aksje: " + "; ".join(errors[:3]))
    notices = {k: settle_date(n) for k, n in notices.items()}
    notices = {k: n for k, n in notices.items() if (n.get("ex_date") or n["time"][:10]) >= f"{since - timedelta(days=MATCH_DAYS):%Y-%m-%d}"}
    want = {n["currency"] for n in notices.values() if n.get("currency") and n["currency"] != "NOK" and n.get("kind") != "annet"}
    rates: dict = {}
    try:
        rates = fetch_nb_rates(want, since - timedelta(days=14), today)
    except Exception as e:  # noqa: BLE001 – without rates the foreign amounts are listed, not compared
        errors.append(f"Norges Bank: {fd.why(e)}")
    yahoo, splits = yahoo_dividends(codes, since)
    rows = compare_dividends(list(notices.values()), yahoo, rates, ok_codes, since, today, splits)
    return {"items": rows, "notices": notices, "listed_to": listed, "parser": PARSER, "since": f"{since:%Y-%m-%d}", "checked_on": f"{today:%Y-%m-%d}",
            "codes": len(codes), "codes_ok": len(ok_codes), "bodies_read": bodies, "errors": errors,
            "source": "Oslo Børs NewsWeb kategori 1101 (privat bruk; bare tittel, lenke, tid og tallene som er lest ut) mot Yahoo Finance via lageret; "
                      "omregning med Norges Banks valutakurser (NLOD)"}


# ================================================================================================ 2. statements
def _norm(name: str | None) -> str:
    s = unicodedata.normalize("NFKC", str(name or "")).casefold()
    return re.sub(r"\s+", " ", s).strip(" .")


def newsweb_issuers() -> dict[str, str]:
    """ticker -> legal name, from NewsWeb's issuer list (one request)."""
    doc = json.loads(fd._get(f"{fd.NEWSWEB}/issuers", method="POST"))
    out = {}
    for i in (doc.get("data") or {}).get("issuers") or []:
        sign = (i.get("issuerSign") or i.get("symbol") or "").upper()
        if sign and i.get("name") and (sign not in out or i.get("isActive")):
            out[sign] = i["name"]
    return out


def _words(name: str | None) -> frozenset[str]:
    return frozenset(_norm(name).split())


def _gleif_records(doc: dict, accept) -> list[dict]:
    out = []
    for rec in doc.get("data") or []:
        ent = (rec.get("attributes") or {}).get("entity") or {}
        names = [(ent.get("legalName") or {}).get("name")] + [o.get("name") for o in ent.get("otherNames") or []]
        if any(accept(n) for n in names if n):
            out.append({"lei": rec.get("id"), "name": (ent.get("legalName") or {}).get("name"), "jurisdiction": ent.get("jurisdiction"),
                        "registered_as": ent.get("registeredAs"), "status": ent.get("status")})
    return out


def _gleif(name: str) -> list[dict]:
    """GLEIF records whose legal name is the name NewsWeb lists. When the exact filter finds none, GLEIF's full-text
    search is asked once and a record counts only if its name has exactly the same words in another order («Bakkafrost
    P/f» is registered as «P/F BAKKAFROST»)."""
    doc = json.loads(fd._get(f"{GLEIF}?{urlencode({'filter[entity.legalName]': name, 'page[size]': 10})}"))
    time.sleep(GLEIF_PAUSE)
    out = _gleif_records(doc, lambda n: _norm(n) == _norm(name))
    if out:
        return out
    doc = json.loads(fd._get(f"{GLEIF}?{urlencode({'filter[fulltext]': name, 'page[size]': 20})}"))
    time.sleep(GLEIF_PAUSE)
    return _gleif_records(doc, lambda n: _words(n) == _words(name))


def _brreg_entity(orgnr: str) -> dict | None:
    import urllib.error

    try:
        doc = json.loads(fd._get(f"{BRREG_ENTITIES}/{orgnr}"))
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return None
        raise
    finally:
        time.sleep(BRREG_PAUSE)
    return {"orgnr": doc.get("organisasjonsnummer"), "name": doc.get("navn"), "form": (doc.get("organisasjonsform") or {}).get("kode")}


def _brreg_by_name(name: str) -> list[dict]:
    doc = json.loads(fd._get(f"{BRREG_ENTITIES}?{urlencode({'navn': name, 'size': 20})}"))
    time.sleep(BRREG_PAUSE)
    return [{"orgnr": e.get("organisasjonsnummer"), "name": e.get("navn"), "form": (e.get("organisasjonsform") or {}).get("kode")}
            for e in (doc.get("_embedded") or {}).get("enheter") or [] if _norm(e.get("navn")) == _norm(name)
            and (e.get("organisasjonsform") or {}).get("kode") not in ("NUF", "UTLA")]


def resolve_org(code: str, legal_name: str | None) -> dict:
    """Where a company is registered and, for a Norwegian one, its organisation number with the route that found it.
    GLEIF by the exact legal name first (its record carries the jurisdiction and the number it is registered as), the
    number then confirmed by name in Enhetsregisteret; without a GLEIF record, an exact-name hit in Enhetsregisteret.
    Two candidates, or two registers that disagree, give no number: it is never guessed."""
    base = {"code": code, "legal_name": legal_name, "name_source": "Oslo Børs NewsWeb, utstederlisten", "checked_at": _now()}
    if not legal_name:
        return {**base, "status": "ikke funnet", "note": "NewsWeb har ikke selskapets juridiske navn"}
    recs = _gleif(legal_name)
    active = [r for r in recs if r.get("status") == "ACTIVE"] or recs
    if len({(r["jurisdiction"], r["registered_as"]) for r in active}) > 1:
        return {**base, "status": "ikke funnet", "note": f"GLEIF har {len(active)} ulike treff på «{legal_name}» – ikke valgt"}
    if active:
        g = active[0]
        base.update({"lei": g["lei"], "jurisdiction": g["jurisdiction"], "gleif_name": g["name"]})
        if (g["jurisdiction"] or "").upper() != "NO":
            return {**base, "status": "utenlandsk", "route": f"GLEIF (LEI {g['lei']})",
                    "note": f"registrert i {g['jurisdiction']} ifølge GLEIF – ikke i Regnskapsregisteret"}
        orgnr = re.sub(r"\D", "", str(g.get("registered_as") or ""))
        if len(orgnr) != 9:
            return {**base, "status": "ikke funnet", "note": f"GLEIF oppgir ikke et organisasjonsnummer («{g.get('registered_as')}»)"}
        ent = _brreg_entity(orgnr)
        if not ent or _norm(ent["name"]) != _norm(legal_name):
            return {**base, "status": "ikke funnet", "orgnr_candidate": orgnr,
                    "note": f"GLEIF sier {orgnr}, men Enhetsregisteret har {('«' + ent['name'] + '»') if ent else 'ingen enhet'} – ikke brukt"}
        return {**base, "status": "norsk", "orgnr": orgnr, "form": ent["form"], "brreg_name": ent["name"],
                "route": f"GLEIF (LEI {g['lei']}, registeredAs) bekreftet i Enhetsregisteret"}
    hits = _brreg_by_name(legal_name)
    if len(hits) == 1:
        return {**base, "status": "norsk", "orgnr": hits[0]["orgnr"], "form": hits[0]["form"], "brreg_name": hits[0]["name"],
                "route": "Enhetsregisteret, eksakt navnetreff (ingen LEI i GLEIF)"}
    return {**base, "status": "ikke funnet",
            "note": f"verken GLEIF eller Enhetsregisteret har ett eksakt treff på «{legal_name}»" + (f" ({len(hits)} treff)" if hits else "")}


def parse_accounts(records: list[dict]) -> list[dict]:
    """The lines compared, from Regnskapsregisteret's JSON, in whole units of the filing currency."""
    out = []
    for r in records or []:
        res = r.get("resultatregnskapResultat") or {}
        drift = res.get("driftsresultat") or {}
        inn = drift.get("driftsinntekter") or {}
        ek = (r.get("egenkapitalGjeld") or {}).get("egenkapital") or {}
        per = r.get("regnskapsperiode") or {}
        out.append({"type": r.get("regnskapstype"), "from": per.get("fraDato"), "to": per.get("tilDato"), "currency": r.get("valuta"),
                    "journalnr": r.get("journalnr"), "rules": (r.get("regnkapsprinsipper") or r.get("regnskapsprinsipper") or {}).get("regnskapsregler"),
                    "revenue": inn.get("sumDriftsinntekter"), "sales": inn.get("salgsinntekter"), "operating": drift.get("driftsresultat"),
                    "net": res.get("aarsresultat"), "assets": (r.get("eiendeler") or {}).get("sumEiendeler"), "equity": ek.get("sumEgenkapital")})
    return out


class Unsupported(Exception):
    """Regnskapsregisteret's API answers 500 «oppstillingsplan som ikke er støttet (BANK)» for banks and insurers."""


def fetch_accounts(orgnr: str) -> list[dict] | None:
    """The last three filed accounts (group and parent); None when the register has none. Raises ``Unsupported`` for
    a layout the open API does not serve (banks, insurers), which is an answer and is not asked again for 90 days."""
    import urllib.error

    try:
        raw = json.loads(fd._get(f"{BRREG_ACCOUNTS}/{orgnr}", pauses=(2.0,)))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        m = re.search(r"oppstillingsplan som ikke er st\S*ttet \((\w+)\)", body)
        if m:
            raise Unsupported(m.group(1)) from e
        raise
    finally:
        time.sleep(BRREG_PAUSE)
    return parse_accounts(raw if isinstance(raw, list) else [raw])


def yahoo_annual(codes: list[str]) -> dict[str, list[dict]]:
    """code -> Yahoo's annual rows in the store: revenue, operating income (EBIT beside it), net income to the parent's
    shareholders, total assets, and equity with the minority interest added (Brønnøysund's equity includes it)."""
    from osloquant.domain import BalanceSheet, IncomeStatement

    try:
        inc = IncomeStatement.query_data(codes=codes)
        bal = BalanceSheet.query_data(codes=codes)
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, list[dict]] = {}
    if inc is None or inc.empty:
        return out
    inc = inc[inc["report_period"] == "year"]
    bal = bal[bal["report_period"] == "year"] if bal is not None and len(bal) else pd.DataFrame(columns=["code", "report_date"])
    for code, g in inc.groupby("code"):
        b = bal[bal["code"] == code].set_index(pd.to_datetime(bal[bal["code"] == code]["report_date"]))
        for r in g.sort_values("report_date").itertuples():
            day = pd.Timestamp(r.report_date)
            br = b.loc[day] if day in b.index else None
            if isinstance(br, pd.DataFrame):
                br = br.iloc[-1]

            def v(x):
                return None if x is None or pd.isna(x) else float(x)
            eq = v(br["total_equity"]) if br is not None else None
            mi = v(br["minority_interest"]) if br is not None else None
            out.setdefault(code, []).append({"to": f"{day:%Y-%m-%d}", "revenue": v(r.total_revenue), "operating": v(r.operating_income), "ebit": v(r.ebit),
                                             "net": v(r.net_income), "assets": v(br["total_assets"]) if br is not None else None,
                                             "equity": None if eq is None else eq + (mi or 0.0), "equity_parent": eq, "minority": mi})
    return out


#: (key, Norwegian label, Yahoo's line, Brønnøysund's line)
METRICS = (("revenue", "Driftsinntekter", "Total Revenue", "sum driftsinntekter"),
           ("operating", "Driftsresultat", "Operating Income", "driftsresultat"),
           ("net", "Årsresultat", "Net Income Common Stockholders", "årsresultat"),
           ("assets", "Sum eiendeler", "Total Assets", "sum eiendeler"),
           ("equity", "Egenkapital", "Stockholders Equity + Minority Interest", "sum egenkapital"))


def _rel(a: float | None, b: float | None) -> float | None:
    if a is None or b is None or not b:
        return None
    return (a - b) / abs(b)


def compare_company(code: str, org: dict, accounts: list[dict] | None, yahoo: list[dict], yahoo_ccy: str | None, unsupported: str | None = None) -> dict:
    """One company's verdict and its compared lines. Group against group only; another currency is not converted."""
    out = {"code": code, "org": org, "rows": [], "flags": 0, "status": "", "note": ""}
    if org.get("status") == "utenlandsk":
        out.update(status="ikke norskregistrert", note=org.get("note", ""))
        return out
    if org.get("status") != "norsk":
        out.update(status="org.nr. ikke funnet", note=org.get("note", ""))
        return out
    if unsupported:
        out.update(status="ikke i det åpne API-et", note=f"Regnskapsregisterets åpne API gir ikke regnskap med oppstillingsplan {unsupported} (bank og forsikring)")
        return out
    if not accounts:
        out.update(status="ingen regnskap i Brønnøysund", note="Regnskapsregisteret har ingen årsregnskap for organisasjonsnummeret")
        return out
    group = [a for a in accounts if a.get("type") == "KONSERN"]
    if not group:
        out.update(status="bare morselskapet", note="Regnskapsregisteret har bare selskapsregnskapet – ikke sammenlignet med Yahoos konserntall")
        return out
    other = [a for a in group if yahoo_ccy and a.get("currency") and a["currency"] != yahoo_ccy]
    group = [a for a in group if a not in other]
    skipped = "; ".join(f"{(a.get('to') or '')[:4]} levert i {a['currency']}" for a in sorted(other, key=lambda a: a.get("to") or ""))
    if not group:
        out.update(status="ulik valuta", note=f"{skipped} til Brønnøysund, Yahoo rapporterer i {yahoo_ccy} – ikke regnet om")
        return out
    ccys = sorted({a.get("currency") for a in group if a.get("currency")})
    by_end = {y["to"]: y for y in yahoo}
    for a in sorted(group, key=lambda a: a.get("to") or ""):
        y = by_end.get(a.get("to") or "")
        if y is None:
            near = [k for k in by_end if a.get("to") and abs((date.fromisoformat(k) - date.fromisoformat(a["to"])).days) <= 7]
            y = by_end[near[0]] if near else None
        if y is None:
            continue
        for key, label, ylab, blab in METRICS:
            yv, bv = y.get(key), a.get(key)
            d = _rel(yv, bv)
            row = {"year": a["to"][:4], "to": a["to"], "metric": key, "label": label, "yahoo": yv, "brreg": bv, "currency": a.get("currency"),
                   "yahoo_line": ylab, "brreg_line": blab, "diff": d, "over": False, "note": "", "journalnr": a.get("journalnr")}
            if d is None:
                row["note"] = "mangler i én av kildene"
            elif abs(d) > TOLERANCE:
                alt = None
                if key == "revenue" and _rel(yv, a.get("sales")) is not None and abs(_rel(yv, a.get("sales"))) <= TOLERANCE:
                    alt = f"stemmer med salgsinntektene i Brønnøysund ({_rel(yv, a.get('sales')) * 100:+.1f} %)"
                if key == "operating" and _rel(y.get("ebit"), bv) is not None and abs(_rel(y.get("ebit"), bv)) <= TOLERANCE:
                    alt = f"Yahoos EBIT stemmer ({_rel(y.get('ebit'), bv) * 100:+.1f} %)"
                if alt:
                    row["note"] = alt
                else:
                    row["over"] = True
                    if key == "net" and y.get("minority"):
                        row["note"] = "Yahoo: resultat til morselskapets aksjonærer; Brønnøysund: årsresultat inkl. minoritetsinteresser"
            out["rows"].append(row)
    out["flags"] = sum(r["over"] for r in out["rows"])
    compared = [r for r in out["rows"] if r["diff"] is not None]
    if not compared:
        out.update(status="ingen felles år", note="ingen år med tall i begge kilder")
    else:
        years = sorted({r["year"] for r in compared})
        out.update(status="sammenlignet", note=f"konsern, {years[0]}–{years[-1]}, {ccys[0] if ccys else '?'}"
                   + (f"; {skipped}, Yahoo i {yahoo_ccy} – ikke sammenlignet" if skipped else ""))
    return out


def _yahoo_currency(code: str, symbol: str, cache: dict, today: date) -> dict:
    """Yahoo's reporting currency (quote summary, «financialCurrency»), cached; the light cases' cache is used first."""
    hit = cache.get(code)
    if hit and hit.get("ccy") and (_days_ago(hit.get("fetched_at"), today) or 0) < CCY_DAYS:
        return hit
    from osloquant.dashboard import lightcase as lcm

    lc = (lcm.currencies() or {}).get(code)
    if lc and lc.get("reporting"):
        return {"ccy": lc["reporting"], "fetched_at": lc.get("fetched_at") or _now(), "source": "Yahoo quote summary (financialCurrency), lett case-cachen"}
    from osloquant.recorders.yahoo import client

    info = client.fetch_info(symbol)
    return {"ccy": info.get("financialCurrency"), "fetched_at": _now(), "source": "Yahoo quote summary (financialCurrency)"}


def check_statements(today: date | None = None, codes: list[str] | None = None, log=None, missing_only: bool = False) -> dict:
    """Resolve the organisation numbers not resolved in the last 90 days, fetch every Norwegian company's accounts and
    compare. A failed fetch keeps the company's last good accounts. Raises when nothing at all could be compared or
    kept, so a failed run keeps the old cache. ``missing_only``: ask again only for the accounts not fetched in the last
    three days, so a retry after a bad evening is a few requests and not all of them."""
    today = today or datetime.now(UTC).date()
    uni = [u for u in universe() if not codes or u["code"] in codes]
    old = fd.read(STM_FILE) or {}
    orgs: dict = dict(old.get("orgs") or {})
    accounts: dict = dict(old.get("accounts") or {})
    ccys: dict = dict(old.get("yahoo_currency") or {})
    errors = []
    names: dict[str, str] = {}
    try:
        names = newsweb_issuers()
        time.sleep(NEWSWEB_PAUSE)
    except Exception as e:  # noqa: BLE001 – the cached names are used
        errors.append(f"NewsWeb utstederliste: {fd.why(e)}")
    for u in uni:
        code = u["code"]
        prev = orgs.get(code) or {}
        fresh = prev.get("status") in ("norsk", "utenlandsk") and (_days_ago(prev.get("checked_at"), today) or 0) < ORG_DAYS
        if fresh:
            continue
        try:
            orgs[code] = resolve_org(code, names.get(code) or prev.get("legal_name"))
        except Exception as e:  # noqa: BLE001
            errors.append(f"oppslag {code}: {fd.why(e)}")
            orgs.setdefault(code, {"code": code, "status": "feilet", "note": f"oppslaget feilet ({fd.why(e)})", "checked_at": _now()})
    fetched = 0
    for u in uni:
        code = u["code"]
        org = orgs.get(code) or {}
        if org.get("status") != "norsk":
            continue
        try:
            ccys[code] = _yahoo_currency(code, u["symbol"], ccys, today)
        except Exception as e:  # noqa: BLE001
            errors.append(f"Yahoo-valuta {code}: {fd.why(e)}")
        prev = accounts.get(org["orgnr"]) or {}
        if prev.get("unsupported") and (_days_ago(prev.get("fetched_at"), today) or 0) < ORG_DAYS:
            continue
        if missing_only and prev.get("fetched_at") and (_days_ago(prev["fetched_at"], today) or 0) < RETRY_DAYS:
            continue
        try:
            got = fetch_accounts(org["orgnr"])
            accounts[org["orgnr"]] = {"fetched_at": _now(), "records": got}
            fetched += 1
        except Unsupported as e:
            accounts[org["orgnr"]] = {"fetched_at": _now(), "records": [], "unsupported": str(e)}
            fetched += 1
        except Exception as e:  # noqa: BLE001 – the last good accounts are kept
            errors.append(f"Brønnøysund {code}: {fd.why(e)}")
        if log:
            log(f"{code}: {org.get('orgnr')} {len((accounts.get(org['orgnr']) or {}).get('records') or [])} accounts")
    norwegian = [u["code"] for u in uni if (orgs.get(u["code"]) or {}).get("status") == "norsk"]
    if norwegian and not fetched and not any((orgs[c]["orgnr"] in accounts) for c in norwegian):
        raise RuntimeError("Brønnøysund svarte ikke for noe selskap: " + "; ".join(errors[:3]))
    ya = yahoo_annual([u["code"] for u in uni])
    companies = []
    for u in uni:
        org = orgs.get(u["code"]) or {"status": "ikke funnet", "note": "ikke slått opp"}
        acc = accounts.get(org.get("orgnr") or "", {}) if org.get("status") == "norsk" else {}
        res = compare_company(u["code"], org, acc.get("records") if acc else None, ya.get(u["code"], []), (ccys.get(u["code"]) or {}).get("ccy"),
                              unsupported=acc.get("unsupported") if acc else None)
        res["accounts_fetched_at"] = acc.get("fetched_at") if acc else None
        res["yahoo_currency"] = (ccys.get(u["code"]) or {}).get("ccy")
        companies.append(res)
    return {"items": companies, "orgs": orgs, "accounts": accounts, "yahoo_currency": ccys, "checked_on": f"{today:%Y-%m-%d}", "errors": errors,
            "source": "Brønnøysundregistrene, Regnskapsregisteret (NLOD) mot Yahoo Finance via lageret; organisasjonsnummer fra GLEIF (CC0) "
                      "og Enhetsregisteret (NLOD), juridisk navn fra Oslo Børs NewsWeb"}


# ================================================================================================ running
def due(which: str, now: datetime | None = None) -> bool:
    """Has this check not run whole in the last week? A run with sources that failed along the way counts as not whole,
    so it is tried again the next evening instead of standing as «delvis» until Sunday."""
    from osloquant.dashboard import sources as src

    runs = (src.runs().get(f"check_{which}") or {}).get("runs") or []
    good = [r for r in runs if r.get("ok")]
    if not good:
        return True
    if good[-1].get("note") or not runs[-1].get("ok"):
        return True
    at = datetime.strptime(good[-1]["t"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    return (now or datetime.now(UTC)) - at > timedelta(days=src.WEEKLY_DAYS)


def run(which: tuple[str, ...] = ("dividends", "statements"), log=None, missing_only: bool = False) -> dict[str, str]:
    """Run the checks; each result is cached, each attempt is in the run log. A failed check keeps its old cache."""
    from osloquant.dashboard import sources as src

    out = {}
    for key, file, fn in (("dividends", DIV_FILE, check_dividends), ("statements", STM_FILE, check_statements)):
        if key not in which:
            continue
        try:
            kw = {"missing_only": True} if missing_only and key == "statements" else {}
            doc = src.timed(f"check_{key}", lambda fn=fn, kw=kw: fn(log=log, **kw))
            fd.write(file, doc)
            out[key] = "ok" + (f" ({len(doc['errors'])} feil underveis)" if doc.get("errors") else "")
        except Exception as e:  # noqa: BLE001
            out[key] = f"{type(e).__name__}: {e}"[:200]
    return out


# ================================================================================================ reading (pages)
def overview() -> dict:
    return {"dividends": fd.read(DIV_FILE), "statements": fd.read(STM_FILE)}


def dividend_flags(doc: dict | None, code: str | None = None) -> list[dict]:
    return [r for r in (doc or {}).get("items") or [] if r.get("flag") and (code is None or r["code"] == code)]


def statement_flags(doc: dict | None, code: str | None = None) -> list[dict]:
    out = []
    for c in (doc or {}).get("items") or []:
        if code is not None and c["code"] != code:
            continue
        balance = balance_agrees(c["rows"])
        out += [{**r, "code": c["code"], "org": c["org"], "fetched_at": c.get("accounts_fetched_at"), "balance_ok": balance.get(r["year"], False)}
                for r in c["rows"] if r["over"]]
    return out


def balance_agrees(rows: list[dict]) -> dict[str, bool]:
    """Per year: do total assets and equity both agree within the tolerance? The balance sheet has one definition; the
    result lines do not (minority share, discontinued operations taken out, one-off items moved), and Yahoo shows the
    newest restated year while Brønnøysund holds the accounts as filed. So a result line that differs over an agreeing
    balance is the same set of accounts cut differently, and a year whose balance differs is the one to look at (D81)."""
    by: dict[str, dict] = {}
    for r in rows:
        if r["metric"] in ("assets", "equity"):
            by.setdefault(r["year"], {})[r["metric"]] = r["diff"]
    return {y: len(m) == 2 and all(d is not None and abs(d) <= TOLERANCE for d in m.values()) for y, m in by.items()}


def problem_lines(ov: dict) -> list[str]:
    """One line per check with flags. A check that never ran is already a line from the source list (sources.py)."""
    out = []
    d, s = ov.get("dividends"), ov.get("statements")
    df, sf = dividend_flags(d), statement_flags(s)
    df = [r for r in df if r.get("yahoo") is None or r.get("notice") is not None]     # a dividend only Yahoo has is no error in the prices (D81)
    if df:
        out.append(f"kontroll: {len(df)} utbytter som mangler hos Yahoo eller har et annet beløp enn på NewsWeb ({', '.join(sorted({r['code'] for r in df})[:8])}) – se Kontroller")
    if sf:
        bad = sorted({f"{r['code']} {r['year']}" for r in sf if not r["balance_ok"]})
        if bad:
            out.append(f"kontroll: {len(bad)} årsregnskap der også balansen hos Yahoo og Brønnøysund avviker, eller mangler ({', '.join(bad[:8])}) – se Kontroller")
    return out


def _m(x: float | None, ccy: str | None = None) -> str:
    from osloquant.dashboard.tall import heltall

    return "–" if x is None else f"{heltall(x / 1e6)}" + (f" {ccy} m" if ccy else "")


def _a(x: float | None, d: int = 4) -> str:
    if x is None:
        return "–"
    s = f"{x:.{d}f}".rstrip("0")
    return s + "0" if s.endswith(".") else s


def _yahoo_div_link(code: str) -> str:
    return f"https://finance.yahoo.com/quote/{quote(code)}.OL/history/?filter=div"


def _yahoo_fin_link(code: str, which: str = "financials") -> str:
    return f"https://finance.yahoo.com/quote/{quote(code)}.OL/{which}/"


def _a_tag(url: str, text: str) -> str:
    from osloquant.dashboard.render import E

    return f'<a href="{E(url)}" target="_blank" rel="noopener">{E(text)}</a>'


def dividend_cells(r: dict) -> tuple[str, str, str]:
    """The NewsWeb cell, the rate cell and the Yahoo cell of one dividend row."""
    from osloquant.dashboard.dates import dato, stempel
    from osloquant.dashboard.render import E

    n = r.get("notice")
    if n:
        amt = f"{n['currency']} {_a(n['amount'])}" if n.get("amount") is not None else "beløp ikke oppgitt"
        if r.get("split") and n.get("amount") is not None:
            amt += f" (= {_a(n['amount'] / r['split']['factor'])} etter splitt)"
        nw = (f'{E(amt)}, eks-dato {dato(n["ex_date"])} <span class="src">publisert {E(stempel(n["time"]))}, '
              f'{_a_tag(n["url"], "NewsWeb")} – {E(n["title"][:90])}</span>')
    else:
        nw = '<span class="src">ingen melding i kategori 1101</span>'
    rt = r.get("rate")
    rate = (f'{_a(rt["value"])} NOK/{E(rt["ccy"])} <span class="src">{dato(rt["date"])}, {_a_tag(rt["url"], "Norges Bank")}</span>'
            + (f' = NOK {_a(r["nw_nok"])}' if r.get("nw_nok") else "")) if rt else ("ingen omregning (NOK)" if r.get("nw_nok") else "–")
    y = r.get("yahoo")
    ya = (f'NOK {_a(y["amount"])}, eks-dato {dato(y["date"])} <span class="src">{_a_tag(_yahoo_div_link(r["code"]), "Yahoo Finance")} via lageret</span>'
          if y else '<span class="src">ikke i lageret</span>')
    return nw, rate, ya


def statement_cells(r: dict) -> tuple[str, str]:
    from osloquant.dashboard.dates import dato, stempel
    from osloquant.dashboard.render import E

    orgnr = str((r.get("org") or {}).get("orgnr"))
    page = "balance-sheet" if r["metric"] in ("assets", "equity") else "financials"
    fetched = stempel(r["fetched_at"]) if r.get("fetched_at") else "–"
    ya = (f'{_m(r["yahoo"], r["currency"])} <span class="src">{E(r["yahoo_line"])}, år til {dato(r["to"])}, '
          f'{_a_tag(_yahoo_fin_link(r["code"], page), "Yahoo Finance")} via lageret</span>')
    br = (f'{_m(r["brreg"], r["currency"])} <span class="src">{E(r["brreg_line"])}, konsern, år til {dato(r["to"])}, journal {E(str(r.get("journalnr") or "–"))}, '
          f'hentet {E(fetched)}, {_a_tag(BRREG_ACCOUNTS + "/" + orgnr, "Brønnøysund")} (org.nr. {_a_tag(BRREG_PAGE + "/" + orgnr, orgnr)})</span>')
    return ya, br


def block_html(ov: dict) -> str:
    """The data-health page's «Kontroller» card: every flag with both sources, their dates and links, and per company
    what could and could not be compared."""
    from osloquant.dashboard.dates import dato, stempel
    from osloquant.dashboard.render import E, link
    from osloquant.dashboard.tall import prosent

    d, s = ov.get("dividends"), ov.get("statements")
    if d is None and s is None:
        return ('<div class="card" id="kontroller"><h3>Kontroller</h3><p class="empty">Ikke kjørt. <code>oq data check</code> sammenligner Yahoos utbytter med '
                'NewsWebs eks-dato-meldinger og Yahoos årsregnskap med Brønnøysund (søndagsoppgaven kjører den hver uke).</p></div>')
    parts = []
    if d is not None:
        rows = d.get("items") or []
        fl = dividend_flags(d)
        compared = sum(1 for r in rows if r.get("notice") and r.get("yahoo"))
        amounts_cmp = sum(1 for r in rows if r.get("diff") is not None)
        body = "".join(f'<tr><td>{link(r["code"])}</td><td class="l">{E(", ".join(r["issues"]))}</td>'
                       + "".join(f'<td class="l" style="white-space:normal">{c}</td>' for c in dividend_cells(r))
                       + f'<td>{prosent(r["diff"], 1) if r.get("diff") is not None else "–"}</td><td class="l" style="white-space:normal">{E(r.get("note") or "")}</td></tr>'
                       for r in fl)
        div_codes: dict[str, list[dict]] = {}
        for r in fl:
            div_codes.setdefault(r["code"], []).append(r)

        def what(rs: list[dict]) -> str:
            return "; ".join(f"{(r.get('notice') or {}).get('ex_date') or r['yahoo']['date']} {', '.join(r['issues'])}"
                             + (f" ({r['diff'] * 100:+.1f} %)" if r.get("diff") is not None else "") for r in rs)

        def implied(rs: list[dict]) -> str:
            rates = sorted({round(r["implied_rate"], 2) for r in rs if r.get("implied_rate")})
            ccy = next((r['rate']['ccy'] for r in rs if r.get('rate')), 'USD')
            many = sum(1 for r in rs if r.get("implied_rate")) > 1
            other = sorted({r["note"] for r in rs if r.get("note") and not (many and r.get("implied_rate"))})
            head = [f"Yahoos kronebeløp svarer til kurs {rates[0]:.2f} NOK/{ccy} for alle, ikke eks-datoens"] if many and len(rates) == 1 else []
            return "; ".join(head + other)

        div_overview = "".join(f'<tr><td>{link(code)}</td><td>{len(rs)}</td><td class="l" style="white-space:normal">{E(what(rs))}</td>'
                               f'<td class="l" style="white-space:normal">{E(implied(rs))}</td></tr>'
                               for code, rs in sorted(div_codes.items(), key=lambda kv: -len(kv[1])))
        parts.append(f'<h4>Utbytte: Yahoo mot NewsWeb</h4><p>{len(rows)} utbytter med eks-dato fra {dato(d.get("since"))} på {d.get("codes_ok", 0)} av {d.get("codes", 0)} aksjer; '
                     f'{compared} funnet i begge kilder, {amounts_cmp} beløp sammenlignet. <b>{len(fl)} avvik</b> i {len(div_codes)} aksjer.</p>'
                     + (f'<table class="odds"><thead><tr><th>Aksje</th><th>Avvik</th><th class="l">Hva (eks-dato, Yahoo mot NewsWeb)</th><th class="l">Merknad</th></tr></thead>'
                        f'<tbody>{div_overview}</tbody></table>'
                        f'<details><summary>Hvert avvik med begge kilder, kurs, datoer og lenker</summary><table class="odds"><thead><tr><th>Aksje</th><th class="l">Avvik</th>'
                        f'<th class="l">NewsWeb</th><th class="l">Kurs (Norges Bank)</th><th class="l">Yahoo</th><th>Yahoo mot NewsWeb</th><th class="l">Merknad</th></tr></thead>'
                        f'<tbody>{body}</tbody></table></details>' if fl else "")
                     + f'<div class="src">Kontrollert {E(stempel(d.get("fetched_at")) if d.get("fetched_at") else "–")}. {E(d.get("source", ""))}. Beløp i annen valuta er regnet om med Norges Banks kurs '
                     'på eks-datoen (siste fixing før, når dagen ikke har en). Selskaper som erklærer i USD og betaler i NOK fastsetter kronebeløpet med en annen kurs, så et avvik '
                     'litt over 2 % kan komme derfra. Lageret endres ikke av kontrollen.'
                     + (f' Feil underveis: {E("; ".join(fd.group_errors(d["errors"])[:6]))}.' if d.get("errors") else "") + '</div>')
    if s is not None:
        comps = s.get("items") or []
        fl = statement_flags(s)
        by_status: dict[str, list[str]] = {}
        for c in comps:
            by_status.setdefault(c["status"], []).append(c["code"])
        body = "".join(f'<tr><td>{link(r["code"])}</td><td>{E(r["year"])}</td><td class="l">{E(r["label"])}</td>'
                       + "".join(f'<td class="l" style="white-space:normal">{c}</td>' for c in statement_cells(r))
                       + f'<td>{prosent(r["diff"], 1)}</td><td class="l" style="white-space:normal">{E(r.get("note") or "")}</td></tr>' for r in fl)
        comp_rows = "".join(
            f'<tr><td>{link(c["code"])}</td><td class="l">{E(c["status"])}</td><td class="l">{E(str((c["org"] or {}).get("orgnr") or "–"))}</td>'
            f'<td class="l" style="white-space:normal">{E((c["org"] or {}).get("legal_name") or "")}<div class="src">{E((c["org"] or {}).get("route") or "")}</div></td>'
            f'<td>{c["flags"] if c["status"] == "sammenlignet" else "–"}</td><td class="l" style="white-space:normal">{E(c.get("note") or "")}</td></tr>' for c in comps)
        summary = "; ".join(f"{k}: {len(v)}" for k, v in sorted(by_status.items(), key=lambda kv: -len(kv[1])))
        compared = sum(1 for c in comps for r in c["rows"] if r["diff"] is not None)
        per_metric = "; ".join(f"{label} {n}" for _, label, _, _ in METRICS for n in [sum(1 for r in fl if r["label"] == label)] if n)
        by_code: dict[str, list[dict]] = {}
        for r in fl:
            by_code.setdefault(r["code"], []).append(r)
        def lines(rs: list[dict]) -> str:
            out = []
            for _, label, _, _ in METRICS:
                years = [f"{r['year']} ({r['diff'] * 100:+.0f} %)" for r in rs if r["label"] == label]
                if years:
                    out.append(label + " " + ", ".join(years))
            return "; ".join(out)

        overview_rows = "".join(
            f'<tr><td>{link(code)}</td><td>{len(rs)}</td><td class="l" style="white-space:normal">{E(lines(rs))}</td>'
            f'<td class="l" style="white-space:normal">{E("; ".join(([] if all(r["balance_ok"] for r in rs) else ["balansen avviker " + ", ".join(sorted({r["year"] for r in rs if not r["balance_ok"]}))]) + sorted({r["note"] for r in rs if r.get("note")})))}</td></tr>'
            for code, rs in sorted(by_code.items(), key=lambda kv: (all(x["balance_ok"] for x in kv[1]), -len(kv[1]))))
        off = sorted({f"{r['code']} {r['year']}" for r in fl if not r["balance_ok"]})
        same = sum(r["balance_ok"] for r in fl)
        verdict = ((f'<p><b>Se på disse:</b> {E(", ".join(off))} – også balansen avviker eller mangler.</p>' if off else "")
                   + (f'<p>De andre {same} tallene er resultatlinjer i år der sum eiendeler og egenkapital stemmer i begge kilder: samme regnskap, men linjene er '
                      'avgrenset ulikt (minoritetens andel, avviklet virksomhet skilt ut, engangsposter flyttet), eller Yahoo viser omarbeidede tall. Hvilken av dem er ikke undersøkt.</p>' if same else ""))
        parts.append(f'<h4>Årsregnskap: Yahoo mot Brønnøysund</h4><p>{len(comps)} selskaper – {E(summary)}. {compared} tall sammenlignet; '
                     f'<b>{len(fl)} avviker over 2 %</b> i {len(by_code)} selskaper' + (f' ({E(per_metric)})' if per_metric else "") + '.</p>' + verdict
                     + (f'<table class="odds"><thead><tr><th>Aksje</th><th>Avvik</th><th class="l">Tall og år (Yahoo mot Brønnøysund)</th><th class="l">Merknad</th></tr></thead>'
                        f'<tbody>{overview_rows}</tbody></table>'
                        f'<details><summary>Hvert avvik med begge kilder, datoer og lenker</summary><table class="odds"><thead><tr><th>Aksje</th><th>År</th><th class="l">Tall</th>'
                        f'<th class="l">Yahoo</th><th class="l">Brønnøysund</th><th>Yahoo mot Brønnøysund</th><th class="l">Merknad</th></tr></thead><tbody>{body}</tbody></table></details>'
                        if fl else "")
                     + f'<details><summary>Hvert selskap: organisasjonsnummer, kilde og status</summary><table class="odds"><thead><tr><th>Aksje</th><th class="l">Status</th>'
                     f'<th class="l">Org.nr.</th><th class="l">Juridisk navn og oppslag</th><th>Avvik</th><th class="l">Merknad</th></tr></thead><tbody>{comp_rows}</tbody></table></details>'
                     + f'<div class="src">Kontrollert {E(stempel(s.get("fetched_at")) if s.get("fetched_at") else "–")}. {E(s.get("source", ""))}. Konsern mot konsern i samme valuta og enhet '
                     '(Yahoos tall er i hele enheter av rapporteringsvalutaen, som Brønnøysunds); et selskap med bare morselskapets regnskap eller med en annen valuta sammenlignes ikke. '
                     'Egenkapital: Yahoos aksjonærenes egenkapital pluss minoritetsinteresser. Driftsresultat og driftsinntekter godtas når Yahoos EBIT eller Brønnøysunds '
                     'salgsinntekter stemmer, og det står i merknaden. Organisasjonsnummeret gjettes aldri. Lageret endres ikke av kontrollen.'
                     + (f' Feil underveis: {E("; ".join(fd.group_errors(s["errors"])[:6]))}.' if s.get("errors") else "") + '</div>')
    return '<div class="card" id="kontroller"><h3>Kontroller</h3>' + "".join(parts) + '</div>'


def stock_line(code: str, ov: dict | None = None) -> str:
    """One line on the stock page's Regnskap tab when a check flagged something for the stock; the details fold out."""
    from osloquant.dashboard.render import E

    ov = ov if ov is not None else overview()
    df, sf = dividend_flags(ov.get("dividends"), code), statement_flags(ov.get("statements"), code)
    if not df and not sf:
        return ""
    what = []
    if df:
        what.append(f"{len(df)} {'utbytte' if len(df) == 1 else 'utbytter'} der Yahoo og NewsWeb ikke stemmer")
    if sf:
        off = sorted({r["year"] for r in sf if not r["balance_ok"]})
        what.append(f"{len(sf)} tall som avviker over 2 % fra Brønnøysund"
                    + (f", også balansen i {', '.join(off)}" if off else " – balansen stemmer, så det er linjene som er avgrenset ulikt"))
    items = "".join(f'<li>Utbytte – {E(", ".join(r["issues"]))}: NewsWeb {c[0]}; kurs {c[1]}; Yahoo {c[2]}</li>' for r in df for c in [dividend_cells(r)])
    items += "".join(f'<li>{E(r["label"])} {E(r["year"])}: Yahoo {c[0]} mot Brønnøysund {c[1]} ({r["diff"] * 100:+.1f} %)'
                     + (f' – {E(r["note"])}' if r.get("note") else "") + '</li>' for r in sf for c in [statement_cells(r)])
    return (f'<div class="warn" id="kontroll-linje"><details><summary><b>Kontroll mot andre kilder:</b> {E("; ".join(what))}. '
            f'<a href="/health#kontroller">Datahelse</a></summary><ul>{items}</ul></details></div>')
