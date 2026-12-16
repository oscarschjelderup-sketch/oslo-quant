"""Analyst consensus: what the companies publish themselves, with Yahoo's estimates as the fallback (DECISIONS D79).

Some companies collect the sell-side estimates and publish the average on their IR site – as an HTML table, an Excel
file or a PDF, compiled in-house or by Modular Finance. Which ones, where, in what form and under which terms is in
``resources/consensus_sources.yaml`` (checked by hand for every company in the universe). The ones marked ``fetch``
are read here by a small parser per format; the others are listed with the reason they are not fetched.

Rules:

- One fetch per company at most once a week, plus every other day in the window around a report (ten days before to
  three after), when the companies publish a new edition. The report dates come from the NewsWeb financial calendar
  (dashboard/calendar.py) – the calendar feed where it has the company, otherwise its own fetch, kept a week.
- robots.txt is read for each host before its pages; a path it disallows, or a robots.txt that does not answer, is not
  fetched (RFC 9309: an unreachable robots.txt means disallow all).
- A failed fetch keeps the old cache and its old time; the error and the attempt are stored beside it.
- Each company's consensus is stored with its source, the page's own date, the number of analysts, the edition and
  the time it was fetched («hentet»), in ``~/osloquant-home/feeds/consensus_company.json`` (private). Yahoo's
  estimates for the whole universe are in ``consensus_yahoo.json``.
- Where both exist the company's own is shown; Yahoo is shown beside it on every line where the two differ by more
  than 5 % (that difference is information: different analysts, different dates or a different definition).
- No buy/sell/hold counts are stored or shown. A consensus target price is shown only as the source reports it.
"""

from __future__ import annotations

import html as _html
import io
import json
import re
import time
from datetime import UTC, date, datetime, timedelta
from importlib import resources
from urllib.parse import urljoin, urlsplit

from osloquant import yamltext
from osloquant.dashboard import feeds as fd

REGISTRY = "consensus_sources.yaml"
COMPANY_FEED = "consensus_company"
YAHOO_FEED = "consensus_yahoo"
WEEK = timedelta(days=7)
WINDOW_BEFORE, WINDOW_AFTER = 10, 3          # days around a report in which a new edition is likely
WINDOW_GAP = timedelta(days=2)               # in the window: every other day
MIN_GAP = timedelta(hours=20)                # never twice the same day
PAUSE = 2.0                                  # seconds between two requests to one site
YAHOO_PAUSE = 1.2
DIFF_LIMIT = 0.05                            # company and Yahoo apart by more than this on a line: show both
STALE_DAYS = 100                             # an edition older than this is marked old on the page
KEEP_EDITIONS = 6

E = _html.escape


# ------------------------------------------------------------------------------------------------ the registry
def registry() -> dict:
    text = resources.files("osloquant").joinpath(f"resources/{REGISTRY}").read_text(encoding="utf-8")
    return yamltext.load(text) or {}


def entries(status: str | None = None) -> dict[str, dict]:
    comps = registry().get("companies") or {}
    return {c: e for c, e in comps.items() if status is None or e.get("status") == status}


# ------------------------------------------------------------------------------------------------ numbers, periods, lines
def num(s, decimal: str = ".") -> float | None:
    """A number as a page writes it: «3 979», «1,419», «(1 816)», «-0.04», «47,95» (``decimal=","``), «0.2 %»."""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    t = str(s).strip().replace("\xa0", " ").replace(" ", " ").replace("−", "-").replace("–", "-")
    if t in ("", "-", "n.a.", "n/a", "na", "N/A", "—"):
        return None
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()").rstrip("%").strip()
    if decimal == ",":
        t = t.replace(" ", "").replace(".", "").replace(",", ".")
    else:
        t = t.replace(" ", "").replace(",", "")
    try:
        v = float(t)
    except ValueError:
        return None
    return -v if neg else v


def period(label) -> str | None:
    """«Q4 2026E», «Q4-26», «4Q 2026 Consensus», «4Q2026e», «Q4_2026», «Current Quarter (4Q 26)» → «Q4 2026»;
    «2026E», «FY 2026», «Full year 2026», «Current Year (2026)» → «2026». Actuals («Q3 2026A») → None."""
    s = str(label or "").strip()
    if not s or re.search(r"\d\s?A\b|\bactual", s, re.I):
        return None
    m = re.search(r"\bQ([1-4])[\s_-]?'?(\d{4}|\d{2})(?!\d)", s, re.I) or re.search(r"\b([1-4])Q\s?'?(\d{4}|\d{2})(?!\d)", s, re.I)
    if m:
        y = int(m.group(2))
        return f"Q{m.group(1)} {y + 2000 if y < 100 else y}"
    m = re.search(r"(?<!\d)(20\d{2})(?!\d)", s)
    if m:
        return m.group(1)
    if isinstance(label, (int, float)) and 2000 <= int(label) < 2100:
        return str(int(label))
    return None


def period_sort(p: str) -> tuple:
    """Quarters first (oldest first), then years."""
    m = re.match(r"Q([1-4]) (\d{4})", p)
    return (0, int(m.group(2)), int(m.group(1))) if m else (1, int(p), 0)


#: the general mapping from a row label to a line key; a company's ``keys`` in the registry come first
KEYS: tuple[tuple[str, str], ...] = (
    (r"(total )?(operating )?revenues?( and other income)?$|total revenues? and other income$|total income$|revenue and other income$", "revenue"),
    (r"adj(usted|\.)? ebitda|ebitda,? adj|ebitda ex\.? ?si", "ebitda_adj"),
    (r"ebitda$|ebitda \(reported\)$", "ebitda"),
    (r"adj(usted|\.)? (ebit|operating (profit|income))", "ebit_adj"),
    (r"operating profit( \(ebit\))?$|ebit$|operating income(/\(loss\))?$", "ebit"),
    (r"(profit|income)[ /(]*(loss\)?)? before (income )?tax(es)?$|pre-?tax profit$|profit \(loss\) before tax$", "pretax"),
    (r"net (profit|income|earnings)(/\(?loss\)?)?$|profit/loss for the period$|profit for the period$|profit after tax$", "net_income"),
    (r"adj(usted|\.)? (basic )?(eps|earnings per share)|earnings per share \(eps\),? adj", "eps_adj"),
    (r"(basic )?(earnings per share|eps)\b", "eps"),
    (r"(dividend per share|dps|dividend pr\.? share)", "dps"),
)
KEY_LABEL = {"revenue": "Omsetning", "ebitda": "EBITDA", "ebitda_adj": "EBITDA, justert", "ebit": "EBIT (driftsresultat)",
             "ebit_adj": "EBIT, justert", "ebita": "EBITA", "ebita_adj": "EBITA, justert", "pretax": "Resultat før skatt",
             "net_income": "Årsresultat / resultat til aksjonærene", "net_income_adj": "Justert driftsresultat etter skatt",
             "eps": "Resultat per aksje (EPS)", "eps_adj": "EPS, justert", "dps": "Utbytte per aksje", "dps_usd": "Utbytte per aksje (USD)",
             "members_k": "Medlemmer (tusen)"}
MAIN_KEYS = ("revenue", "ebitda", "ebitda_adj", "ebita", "ebita_adj", "ebit", "ebit_adj", "pretax", "net_income", "net_income_adj", "eps", "eps_adj", "dps")
PER_SHARE = ("eps", "eps_adj", "dps", "dps_usd")


def _clean(label: str) -> str:
    return re.sub(r"\s+", " ", _html.unescape(str(label or "")).replace("\xa0", " ")).strip(" –—-:*").strip()


def line_key(label: str, overrides: dict | None = None) -> str | None:
    lab = _clean(label)
    for pat, key in (overrides or {}).items():
        if re.match(pat, lab, re.I):
            return key
    low = lab.lower()
    if "%" in low or "margin" in low or "ratio" in low:
        return None
    for pat, key in KEYS:
        if re.match(pat, low):
            return key
    return None


def scale_of(label: str, unit: str | None, key: str | None) -> float | None:
    """Multiply by this to get whole currency units (for comparing with Yahoo); per-share lines are 1; None = no amount."""
    if key in PER_SHARE:
        return 1.0
    t = f"{label} {unit or ''}".lower()
    if "%" in t or "ratio" in t or "mbd" in t or "boe" in t or "gwh" in t:
        return None
    if re.search(r"\bbn\b|billion|\bmrd", t):
        return 1e9
    return 1e6


def make_line(label: str, values: dict, entry: dict, unit: str | None = None, n: dict | None = None) -> dict | None:
    vals = {p: v for p, v in values.items() if p and v is not None}
    if not vals:
        return None
    lab = _clean(label)
    key = line_key(lab, entry.get("keys"))
    unit = re.sub(r",?\s*unless otherwise specified", "", unit, flags=re.I).strip() or None if unit else unit
    if key in PER_SHARE and not re.search(r"share|aksje|/", unit or ""):      # a per-share line under a «USDm» table head
        bare = re.fullmatch(r"[A-Z]{3}", unit or "")
        in_label = re.search(r"\((USD|NOK|EUR|DKK|SEK|GBP)\)", lab)
        unit = f"{bare.group(0) if bare else (in_label.group(1) if in_label else entry.get('currency') or '')}/aksje"
    return {"label": lab, "key": key, "unit": unit, "scale": scale_of(lab, unit, key), "values": vals, **({"n": {p: c for p, c in n.items() if c}} if n else {})}


def _iso(text: str | None) -> str | None:
    """«6 December 2026», «November 19, 2026», «15.10.2026», «2026-11-06», «November 2026» → ISO (month only: «2026-11»)."""
    if not text:
        return None
    t = str(text).strip()
    for fmt in ("%d %B %Y", "%B %d, %Y", "%d.%m.%Y", "%Y-%m-%d", "%A, %B %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(t, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    for fmt in ("%B %Y", "%b %Y"):
        try:
            return datetime.strptime(t, fmt).strftime("%Y-%m")
        except ValueError:
            continue
    return None


def _count_names(text: str) -> int | None:
    names = [x for x in re.split(r",|\band\b", text or "") if x.strip(" .")]
    return len(names) or None


def _doc(entry: dict, lines: list, *, edition: str | None, date_text: str | None, stat: dict | str, analysts: int | None = None,
         analysts_note: str | None = None, target: dict | None = None, file_url: str | None = None, unit: str | None = None) -> dict:
    lines = [ln for ln in lines if ln]
    if not lines:
        raise ValueError("no consensus lines found: the page layout may have changed")
    periods = sorted({p for ln in lines for p in ln["values"]}, key=period_sort)
    if isinstance(stat, str):
        stat = {p: stat for p in periods}
    return {"source": entry.get("source"), "url": entry.get("url"), "file_url": file_url, "format": entry.get("format"),
            "edition": edition, "date_text": date_text, "date": _iso(date_text) if date_text and not re.match(r"\d{4}-\d{2}(-\d{2})?$", date_text) else date_text,
            "analysts": analysts, "analysts_note": analysts_note, "currency": entry.get("currency"), "unit": unit or entry.get("unit"),
            "stat": stat, "periods": periods, "lines": lines, "target": target}


# ------------------------------------------------------------------------------------------------ HTML helpers
def _soup(page: bytes | str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(page if isinstance(page, str) else page.decode("utf-8", "ignore"), "html.parser")


def _cells(tr) -> list[str]:
    return [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]


# ------------------------------------------------------------------------------------------------ parsers: HTML
def parse_akerbp(page, entry: dict) -> dict:
    s = _soup(page)
    table = next((t for t in s.find_all("table") if "consensus estimates" in (" ".join(_cells(t.find("tr"))) if t.find("tr") else "").lower()), None)
    if table is None:
        raise ValueError("Aker BP: the consensus table was not found")
    rows = [_cells(tr) for tr in table.find_all("tr")]
    head = rows[0]
    periods = [period(h) for h in head[2:]]
    lines = []
    for r in rows[1:]:
        if len(r) < 3 or not _clean(r[0]):
            continue
        lines.append(make_line(r[0], {p: num(v) for p, v in zip(periods, r[2:], strict=False)}, entry, unit=r[1] or None))
    fig = table.find_parent("figure")
    cap = (fig.find("figcaption") if fig else None) or table.find("caption")
    cap_t = cap.get_text(" ", strip=True) if cap else ""
    m = re.search(r"Updated (\d{1,2} \w+ \d{4})", cap_t)
    parts = re.search(r"Participants?:\s*(.+?)(?:\.\s*$|$)", cap_t)
    n = _count_names(parts.group(1)) if parts else None
    return _doc(entry, lines, edition="Aker BP consensus estimates", date_text=m.group(1) if m else None, stat="average",
                analysts=n, analysts_note=f"{n} deltakende meglerhus navngitt" if n else None)


def parse_varenergi(page, entry: dict) -> dict:
    s = _soup(page)
    anchor = s.find(string=re.compile(r"Last update:\s*\d{2}\.\d{2}\.\d{4}"))
    if anchor is None:
        raise ValueError("Vår Energi: «Last update» was not found")
    date_text = re.search(r"\d{2}\.\d{2}\.\d{4}", str(anchor)).group(0)
    table = anchor.find_next("table")
    rows = table.find_all("tr")
    head = _cells(rows[0])
    unit, periods = head[0], [period(h) for h in head[1:]]
    lines = []
    for tr in rows[1:]:
        cls = tr.get("class") or []
        if "highlight" in cls:          # the volumes and prices after it are actuals and price assumptions, not consensus
            break
        if "row-spacer" in cls:
            continue
        r = _cells(tr)
        if r and _clean(r[0]):
            lines.append(make_line(r[0], {p: num(v) for p, v in zip(periods, r[1:], strict=False)}, entry, unit=unit))
    txt = s.get_text(" ", strip=True)
    m = re.search(r"input from (\d+) sell-?side analyst", txt, re.I)
    return _doc(entry, lines, edition=f"Vår Energi-konsensus ({', '.join(p for p in periods if p)})", date_text=date_text, stat="average (high and low dropped)",
                analysts=int(m.group(1)) if m else None, unit=unit)


def parse_equinor(page, entry: dict) -> dict:
    s = _soup(page)
    h = next((x for x in s.find_all(["h2", "h3"]) if re.search(r"quarter \d{4}.*analysts", x.get_text(" ", strip=True), re.I)), None)
    if h is None:
        raise ValueError("Equinor: the heading «… quarter YYYY – Collected …, N analysts» was not found")
    head = h.get_text(" ", strip=True)
    words = {"1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "first": 1, "second": 2, "third": 3, "fourth": 4}
    mq = re.search(r"(\w+) quarter (\d{4})", head, re.I)
    q = words.get(mq.group(1).lower()) if mq else None
    qp = f"Q{q} {mq.group(2)}" if q else None
    n = re.search(r"(\d+) analysts", head)
    coll = re.search(r"Collected (\w+ \d{4})", head)
    table = h.find_next("table")
    lines, cur, unit = [], qp, "USDm"
    for tr in table.find_all("tr"):
        r = _cells(tr)
        if not r or not _clean(r[0]):
            continue
        lab = _clean(r[0])
        val = r[1] if len(r) > 1 else ""
        if num(val, ",") is None:
            fy = re.search(r"FY (\d{4})", lab)
            if fy:
                cur, unit = fy.group(1), None
            elif lab.lower().startswith("in million"):
                unit = "USDm"
            continue
        u = unit
        if cur and len(cur) == 4:                                   # the year block is in bn USD unless the label says otherwise
            u = "USD/share" if "/share" in lab else ("mbd" if "mbd" in lab else "USD bn")
        elif re.search(r"production|PSA", lab, re.I):
            u = "mbd"
        elif "/share" in lab:
            u = "USD/share"
        lines.append(make_line(lab, {cur: num(val, ",")}, entry, unit=u))
    return _doc(entry, lines, edition=head, date_text=coll.group(1) if coll else None, stat="average (high and low dropped)",
                analysts=int(n.group(1)) if n else None)


def parse_modular_finance(page, entry: dict) -> dict:
    """The Modular Finance widget as a company's site renders it on the server (kpi-table-v2): SATS, BW LPG."""
    s = _soup(page)
    table = s.select_one("table.mf-table")
    if table is None:
        raise ValueError("Modular Finance: table.mf-table was not found (the widget may now be filled in by JavaScript)")
    head_rows = [tr for tr in table.find_all("tr") if tr.find("th")]
    if not head_rows:
        raise ValueError("Modular Finance: no header row")
    cols: list[str | None] = []
    for th in head_rows[0].find_all(["th", "td"])[1:]:
        cols += [th.get_text(" ", strip=True)] * int(th.get("colspan") or 1)
    stats = [c.get_text(" ", strip=True).lower() for c in head_rows[1].find_all(["th", "td"])[1:]] if len(head_rows) > 1 else ["mean"] * len(cols)
    unit_cell = head_rows[0].find(["th", "td"]).get_text(" ", strip=True)
    use = [(i, period(c)) for i, (c, st) in enumerate(zip(cols, stats, strict=False)) if st.startswith("mean") and period(c)]
    lines = []
    for tr in table.find_all("tr"):
        if tr.find("th"):
            continue
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        vals = [td.get_text(" ", strip=True) for td in tds[1:]]
        lines.append(make_line(tds[0].get_text(" ", strip=True), {p: num(vals[i]) for i, p in use if i < len(vals)}, entry, unit=unit_cell or entry.get("unit")))

    def span(sel):
        x = s.select_one(sel)
        return x.get_text(" ", strip=True) if x else None
    last, oldest, contrib = span("#consensus-last-update-date"), span("#consensus-oldest-update-date"), span("#contributing-number")
    block = s.select_one(".mf-kpi-consensus-last-updated")
    target = None
    if block:
        m = re.search(r"Mean target price:\s*\|?\s*([\d.,]+)\s*\|?\s*([A-Z]{3})", block.get_text(" | ", strip=True))
        if m:
            target = {"value": num(m.group(1)), "currency": m.group(2), "stat": "mean", "text": f"Mean target price: {m.group(1)} {m.group(2)}"}
    return _doc(entry, lines, edition=f"Modular Finance-konsensus (eldste estimat {oldest})" if oldest else "Modular Finance-konsensus",
                date_text=last, stat="mean", analysts=int(contrib) if contrib and contrib.isdigit() else None, target=target, unit=unit_cell or None)


def parse_telenor(page, entry: dict) -> dict:
    s = _soup(page)
    tables = s.find_all("table")
    if not tables:
        raise ValueError("Telenor: no table on the page")
    lines_by_label: dict[str, dict] = {}
    stat: dict[str, str] = {}
    for t in tables:
        rows = [_cells(tr) for tr in t.find_all("tr")]
        if not rows or not rows[0]:
            continue
        head = rows[0]
        prev = t.find_previous(["h2", "h3"])
        prev_p = period(prev.get_text(" ", strip=True)) if prev else None
        if "Average" in head and prev_p:                        # the quarter: Group | Average | High | Low | Median
            cols = [(head.index("Average"), prev_p)]
            stat[prev_p] = "average"
        else:                                                   # the years: Group | 2026 | 2027 | ... | CAGR
            cols = [(i, period(h)) for i, h in enumerate(head) if i and period(h) and "cagr" not in h.lower()]
            for _, p in cols:
                stat[p] = "median"
        for r in rows[1:]:
            if not r or not _clean(r[0]):
                continue
            ln = lines_by_label.setdefault(_clean(r[0]), {})
            for i, p in cols:
                if i < len(r) and num(r[i]) is not None:
                    ln[p] = num(r[i])
    lines = [make_line(lab, vals, entry, unit="NOKm") for lab, vals in lines_by_label.items()]
    txt = s.get_text("\n", strip=True)
    asof = re.search(r"As of (\w+ \d{4})", txt)
    ed = re.search(r"Telenor consensus [^\n]+", txt)
    contrib = re.search(r"Contributors:\s*([^\n]+)", txt)
    n = _count_names(contrib.group(1)) if contrib else None
    return _doc(entry, lines, edition=ed.group(0).strip() if ed else None, date_text=asof.group(1) if asof else None, stat=stat,
                analysts=n, analysts_note=f"{n} bidragsytere navngitt" if n else None, unit="NOKm")


def parse_autostore(page, entry: dict) -> dict:
    s = _soup(page)
    h = s.find(id="estimates") or s.find(string=re.compile("Consensus Estimates"))
    table = h.find_next("table") if h is not None else s.select_one("table.as-table")
    if table is None:
        raise ValueError("AutoStore: the consensus table was not found")
    unit, periods, lines = None, [], []
    for tr in table.find_all("tr"):
        r = _cells(tr)
        cls = tr.get("class") or []
        if "row-h1" in cls:
            continue
        if "row-h2" in cls:
            unit, periods = r[0], [period(x) for x in r[1:]]
            continue
        if r and _clean(r[0]):
            lines.append(make_line(r[0], {p: num(v) for p, v in zip(periods, r[1:], strict=False)}, entry, unit=unit))
    txt = s.get_text(" ", strip=True)
    m = re.search(r"Updated as of (?:\w+, )?(\w+ \d{1,2}, \d{4})", txt)
    contrib = re.search(r"Contributors:\s*(.+?)\.\s", txt)
    n = _count_names(contrib.group(1)) if contrib else None
    return _doc(entry, lines, edition="AutoStore consensus estimates", date_text=m.group(1) if m else None, stat="average",
                analysts=n, analysts_note=f"{n} bidragsytere navngitt" if n else None, unit=unit)


# ------------------------------------------------------------------------------------------------ parsers: Excel
def _workbook(data: bytes):
    import openpyxl

    return openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)


def _rows(ws) -> list[list]:
    return [list(r) for r in ws.iter_rows(values_only=True)]


def parse_dnb(data: bytes, entry: dict) -> dict:
    wb = _workbook(data)
    lines: dict[str, dict] = {}
    published, nmax = None, 0
    for ws in wb.worksheets:
        rows = _rows(ws)
        hdr = next((i for i, r in enumerate(rows) if "Average" in [str(c).strip() if c is not None else "" for c in r]), None)
        if hdr is None:
            continue
        cells = [str(c).strip() if c is not None else "" for c in rows[hdr]]
        ca, ce = cells.index("Average"), cells.index("Est") if "Est" in cells else None
        lab_col = ca - 2 if ca >= 2 else 0                     # the English label sits left of «Low»; the column left of it is old
        p = next((period(r[lab_col]) for r in rows[:hdr] if lab_col < len(r) and isinstance(r[lab_col], str) and period(r[lab_col])), None) or period(ws.title)
        if p is None:
            continue
        if isinstance(rows[0][0], datetime):
            published = rows[0][0].strftime("%Y-%m-%d")
        for r in rows[hdr + 1:]:
            lab = r[lab_col] if lab_col < len(r) else None
            v = r[ca] if ca < len(r) else None
            if not isinstance(lab, str) or not isinstance(v, (int, float)):
                continue
            n = r[ce] if ce is not None and ce < len(r) and isinstance(r[ce], (int, float)) else None
            ln = lines.setdefault(_clean(lab), {"values": {}, "n": {}})
            ln["values"][p], ln["n"][p] = float(v), int(n) if n else None
            nmax = max(nmax, int(n or 0))
    out = [make_line(lab, d["values"], entry, unit="NOK bn" if "billion" in lab.lower() else "NOKm", n=d["n"]) for lab, d in lines.items()]
    return _doc(entry, out, edition="DNB-konsensus (" + ", ".join(sorted({p for d in lines.values() for p in d["values"]}, key=period_sort)) + ")", date_text=published, stat="average", analysts=nmax or None,
                analysts_note=f"opptil {nmax} estimater per linje" if nmax else None, unit="NOKm")


def parse_gjensidige(data: bytes, entry: dict) -> dict:
    ws = _workbook(data).worksheets[0]
    rows = _rows(ws)
    hdr = next(i for i, r in enumerate(rows) if any(isinstance(c, str) and c.strip().upper() == "AVERAGE" for c in r))
    per_row = next(i for i in range(hdr, min(hdr + 3, len(rows))) if any(period(c) for c in rows[i] if c is not None))
    pr = rows[per_row]
    cols: dict[str, tuple[int, int | None]] = {}
    for j, c in enumerate(pr):
        p = period(c) if c is not None else None
        if p and p not in cols:
            ncol = next((k for k in range(j + 1, min(j + 6, len(pr) + 1))
                         if any(isinstance(rows[x][k], str) and "est" in rows[x][k].lower() for x in range(max(0, hdr - 1), per_row + 1) if k < len(rows[x]))), None)
            cols[p] = (j, ncol)
    lines, nmax = [], 0
    for r in rows[per_row + 1:]:
        lab = r[1] if len(r) > 1 else None
        if not isinstance(lab, str):
            continue
        vals, ns = {}, {}
        for p, (j, k) in cols.items():
            v = r[j] if j < len(r) else None
            if isinstance(v, (int, float)):
                vals[p] = float(v)
                if k is not None and k < len(r) and isinstance(r[k], (int, float)):
                    ns[p] = int(r[k])
                    nmax = max(nmax, ns[p])
        if vals and not all(v == 0 for v in vals.values()):
            lines.append(make_line(lab, vals, entry, unit=None if re.search(r"ratio", lab, re.I) else "NOKm", n=ns))
    return _doc(entry, lines, edition=ws.title, date_text=None, stat="average", analysts=nmax or None,
                analysts_note=f"opptil {nmax} estimater per linje" if nmax else None, unit="NOKm")


def parse_tomra(data: bytes, entry: dict) -> dict:
    ws = _workbook(data).worksheets[0]
    rows = _rows(ws)
    top, sub = rows[0], rows[1]
    cols: dict[str, tuple[int, int | None]] = {}
    for j, c in enumerate(top):
        p = period(c) if isinstance(c, str) else None
        if p:
            avg = next((k for k in range(j, min(j + 6, len(sub))) if str(sub[k]).strip().lower() == "average"), j)
            ncol = next((k for k in range(j, min(j + 6, len(sub))) if str(sub[k]).strip() == "#"), None)
            cols[p] = (avg, ncol)
    unit = str(sub[0] or "")
    lines, nmax = [], 0
    for r in rows[2:]:
        lab = r[0]
        if isinstance(lab, str) and lab.strip().lower() == "segment":
            break                                               # the group lines only: the segments follow
        if not isinstance(lab, str):
            continue
        vals, ns = {}, {}
        for p, (j, k) in cols.items():
            if j < len(r) and isinstance(r[j], (int, float)):
                vals[p] = float(r[j])
                if k is not None and isinstance(r[k], (int, float)):
                    ns[p] = int(r[k])
                    nmax = max(nmax, ns[p])
        lines.append(make_line(lab, vals, entry, unit=None if "%" in lab else "EURm", n=ns))
    return _doc(entry, lines, edition=ws.title, date_text=None, stat="average", analysts=nmax or None,
                analysts_note=f"opptil {nmax} bidragsytere per linje" if nmax else None, unit=unit or "EURm")


def parse_scatec(data: bytes, entry: dict) -> dict:
    ws = _workbook(data).worksheets[0]
    rows = _rows(ws)
    top, sub = rows[0], rows[1]
    cols: dict[str, tuple[int, int | None]] = {}
    for j, c in enumerate(top):
        p = period(c) if isinstance(c, str) else None
        if p and p not in cols:
            ncol = next((k for k in range(j, min(j + 6, len(top))) if str(top[k]).strip().lower().startswith("contr")), None)
            mean = next((k for k in range(j, min(j + 5, len(sub))) if str(sub[k]).strip().lower() == "mean"), j)
            cols[p] = (mean, ncol)
    lines, section, nmax = [], None, 0
    for r in rows[2:]:
        lab = r[0]
        if not isinstance(lab, str) or not lab.strip():
            continue
        vals, ns = {}, {}
        for p, (j, k) in cols.items():
            if j < len(r) and isinstance(r[j], (int, float)):
                vals[p] = float(r[j])
                if k is not None and isinstance(r[k], (int, float)):
                    ns[p] = int(r[k])
                    nmax = max(nmax, ns[p])
        if not vals:
            section = lab.strip()
            continue
        full = lab if section in (None, "Consolidated financials") else f"{section}: {lab}"
        ln = make_line(full, vals, entry, unit=None if re.search(r"%|GWh", lab) else "NOKm", n=ns)
        if ln and section not in (None, "Consolidated financials"):
            ln["key"] = None                                    # proportionate figures are not the group's lines
        lines.append(ln)
    return _doc(entry, lines, edition=ws.title, date_text=None, stat="mean", analysts=nmax or None,
                analysts_note=f"opptil {nmax} bidragsytere per linje" if nmax else None, unit=str(top[0] or "MNOK"))


# ------------------------------------------------------------------------------------------------ parsers: PDF
def pdf_text(data: bytes) -> str:
    from pypdf import PdfReader

    return "\n".join((p.extract_text(extraction_mode="layout") or "") for p in PdfReader(io.BytesIO(data)).pages)


_NUM = r"-?\(?[\d,]+(?:\.\d+)?\)?"


def parse_yara(data: bytes | str, entry: dict) -> dict:
    text = data if isinstance(data, str) else pdf_text(data)
    blocks = re.findall(r"Current (?:Quarter|Year)[^()]*\(([^)]+)\)", text)
    periods = [period(b) for b in blocks]
    if not periods or None in periods:
        raise ValueError("Yara: the period headings («Current Quarter (4Q 26)» …) were not found")
    width = 5                                                   # Average, Median, High, Low, #
    lines = []
    for raw in text.splitlines():
        m = re.match(rf"\s*([A-Za-z][A-Za-z ./()&\-]+?)\s{{2,}}(MUSD|USD|NOK|EUR|MNOK)\s+((?:{_NUM}\s+)+{_NUM})\s*$", raw)
        if not m:
            continue
        lab, unit, nums = m.group(1).strip(), m.group(2), m.group(3).split()
        if len(nums) != width * len(periods):
            continue
        vals = {p: num(nums[i * width]) for i, p in enumerate(periods)}
        ns = {p: int(num(nums[i * width + 4]) or 0) for i, p in enumerate(periods)}
        name = f"{lab} {unit}" if lab in ("DPS",) else lab
        lines.append(make_line(name, vals, entry, unit=unit if unit != "MUSD" else "USDm", n=ns))
    title = re.search(r"Consensus estimates [^\n]*?(\d?Q ?\d{2})", text)
    dt = re.search(r"\n\s*(\w+ \d{1,2}, \d{4})", text)
    contrib = re.search(r"Contributors\s+(\d+)", text)
    tp = re.search(r"Average target price\s+([\d.,]+)", text)
    target = {"value": num(tp.group(1)), "currency": None, "stat": "average", "text": f"Average target price {tp.group(1)}"} if tp else None
    return _doc(entry, lines, edition=f"Consensus estimates {title.group(1)}" if title else "Yara consensus estimates",
                date_text=dt.group(1) if dt else None, stat="average", analysts=int(contrib.group(1)) if contrib else None, target=target, unit="USDm")


PARSERS = {"akerbp": parse_akerbp, "varenergi": parse_varenergi, "equinor": parse_equinor, "modular_finance": parse_modular_finance,
           "telenor": parse_telenor, "autostore": parse_autostore, "dnb": parse_dnb, "gjensidige": parse_gjensidige, "tomra": parse_tomra,
           "scatec": parse_scatec, "yara": parse_yara}
FILE_PARSERS = {"dnb", "gjensidige", "tomra", "scatec", "yara"}


# ------------------------------------------------------------------------------------------------ fetching
def _fetch(url: str) -> bytes:
    return fd._get(url, timeout=30)


def robots_ok(url: str, cache: dict) -> tuple[bool, str]:
    """May our user agent read ``url``? One robots.txt per host per run. 404 = no rules; another error = disallow all."""
    import urllib.error
    import urllib.robotparser

    parts = urlsplit(url)
    host = f"{parts.scheme}://{parts.netloc}"
    if host not in cache:
        rp = urllib.robotparser.RobotFileParser()
        try:
            rp.parse(_fetch(f"{host}/robots.txt").decode("utf-8", "ignore").splitlines())
            cache[host] = rp
        except urllib.error.HTTPError as e:
            cache[host] = "open" if e.code in (404, 410) else f"robots.txt svarte HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 – an unreachable robots.txt means: do not fetch
            cache[host] = f"robots.txt svarte ikke ({type(e).__name__})"
    rp = cache[host]
    if rp == "open":
        return True, "ingen robots.txt"
    if isinstance(rp, str):
        return False, rp
    ok = rp.can_fetch(fd.UA, url)
    return ok, "tillatt" if ok else "robots.txt stenger stien"


def find_link(page, entry: dict) -> tuple[str, str | None, str]:
    """The newest file the page links to: the first link whose href or text matches the registry's ``link``
    (TOMRA: the first row of the documents table). Returns the absolute URL and the link's date text, if any."""
    s = _soup(page)
    pat = re.compile(entry.get("link") or r"\.(xlsx|pdf)$", re.I)
    if entry.get("parser") == "tomra":
        tr = s.select_one("tr.document-centre__row")
        a = tr.find("a", href=True) if tr else None
        if a:
            d = re.search(r"\d{4}-\d{2}-\d{2}", tr.get_text(" ", strip=True))
            return urljoin(entry["url"], a["href"]), d.group(0) if d else None, a.get_text(" ", strip=True)
    for a in s.find_all("a", href=True):
        text = a.get_text(" ", strip=True).replace("\xa0", " ")
        if pat.search(a["href"]) or pat.search(text):
            m = re.search(r"\d{1,2} \w+ \d{4}", text)
            return urljoin(entry["url"], a["href"].replace("&#038;", "&")), m.group(0) if m else None, text
    raise ValueError(f"no link matching {pat.pattern} on {entry['url']}")


def fetch_one(code: str, entry: dict, robots: dict | None = None, pause: float | None = None) -> dict:
    """One company's consensus, read now. Raises when the page or the file cannot be read or parsed."""
    robots = {} if robots is None else robots
    pause = float(entry.get("pause", PAUSE)) if pause is None else pause
    ok, why = robots_ok(entry["url"], robots)
    if not ok:
        raise PermissionError(f"{why} ({entry['url']})")
    page = _fetch(entry["url"])
    parser = PARSERS[entry["parser"]]
    if entry["parser"] in FILE_PARSERS:
        file_url, link_date, link_text = find_link(page, entry)
        ok, why = robots_ok(file_url, robots)
        if not ok:
            raise PermissionError(f"{why} ({file_url})")
        time.sleep(pause)
        doc = parser(_fetch(file_url), entry)
        doc["file_url"] = file_url
        if entry.get("edition_from_link") and link_text:
            doc["edition"] = link_text
        if not doc.get("date_text"):
            doc["date_text"], doc["date"] = _file_date(entry, page, file_url, link_date)
    else:
        doc = parser(page, entry)
    doc["code"] = code
    doc["fetched_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return doc


def _file_date(entry: dict, page, file_url: str, link_date: str | None) -> tuple[str | None, str | None]:
    """The date the page gives the file: the link's own date (Yara, TOMRA), the collection month the page states
    (Gjensidige), the upload folder of the file (Scatec: /2026/10/), or the date in the file name (DNB)."""
    if link_date:
        return link_date, _iso(link_date) or link_date
    txt = _soup(page).get_text(" ", strip=True)
    m = re.search(r"collected in (\w+ \d{4})", txt, re.I)
    if m:
        return m.group(1), _iso(m.group(1))
    m = re.search(r"/(20\d{2})/(\d{2})/", file_url)
    if m:
        return f"lastet opp {m.group(1)}-{m.group(2)}", f"{m.group(1)}-{m.group(2)}"
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", file_url)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}", f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None, None


# ------------------------------------------------------------------------------------------------ when to fetch
def report_dates(code: str, cache_doc: dict | None = None) -> list[date]:
    """The company's report dates from the NewsWeb financial calendar: the calendar feed first, then the consensus
    cache's own copy."""
    from osloquant.dashboard.today import _REPORT_WORDS

    out = []
    for doc in ((fd.read("calendar") or {}).get("companies") or {}, ((cache_doc or {}).get("calendar") or {}).get("companies") or {}):
        for e in (doc.get(code) or {}).get("events") or []:
            if any(w in str(e.get("what", "")).lower() for w in _REPORT_WORDS):
                try:
                    out.append(date.fromisoformat(e["date"]))
                except (KeyError, ValueError):
                    continue
    return sorted(set(out))


def due(last: str | None, today: date, dates: list[date], now: datetime | None = None) -> tuple[bool, str]:
    """Fetch now? Weekly at most, and every other day from ten days before a report to three days after."""
    if not last:
        return True, "aldri hentet"
    now = now or datetime.now(UTC)
    then = datetime.fromisoformat(last.replace("Z", "+00:00"))
    age = now - then
    if age < MIN_GAP:
        return False, "hentet i dag"
    if age >= WEEK:
        return True, "en uke siden sist"
    for d in dates:
        if d - timedelta(days=WINDOW_BEFORE) <= today <= d + timedelta(days=WINDOW_AFTER) and age >= WINDOW_GAP:
            return True, f"rapport {d:%Y-%m-%d}"
    return False, "ikke forfalt"


def _calendar_for(codes: list[str], old: dict | None, now: datetime) -> dict:
    """NewsWeb financial calendars for codes the calendar feed does not have; kept a week in the consensus cache."""
    from osloquant.dashboard import calendar as cal

    old = old or {}
    have = set((fd.read("calendar") or {}).get("companies") or {})
    stamp = old.get("fetched_at")
    fresh = stamp and now - datetime.fromisoformat(stamp.replace("Z", "+00:00")) < WEEK
    missing = [c for c in codes if c not in have and (not fresh or c not in (old.get("companies") or {}))]
    if not missing:
        return old
    got = cal.fetch_financial_calendars(missing)
    comps = {**(old.get("companies") or {}), **(got.get("companies") or {})}
    return {"companies": comps, "source": got.get("source"), "fetched_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")}


# ------------------------------------------------------------------------------------------------ refresh
def refresh_companies(codes: list[str] | None = None, force: bool = False, now: datetime | None = None, log=print) -> dict:
    """Fetch every registered company that is due. Returns the whole cache (old entries kept); writes it."""
    now = now or datetime.now(UTC)
    regs = entries("fetch")
    codes = [c for c in (codes or list(regs)) if c in regs]
    old = fd.read(COMPANY_FEED) or {}
    comps = dict(old.get("companies") or {})
    try:
        calendar = _calendar_for(codes, old.get("calendar"), now)
    except Exception as e:  # noqa: BLE001 – without the calendar the weekly rule still holds
        calendar = old.get("calendar") or {}
        log(f"  calendar: {type(e).__name__}: {e}")
    robots: dict = {}
    t0, fetched, failed = time.monotonic(), [], []
    for code in codes:
        prev = comps.get(code) or {}
        go, why = (True, "tvunget") if force else due(prev.get("fetched_at"), now.date(), report_dates(code, {"calendar": calendar}), now)
        if not go:
            continue
        attempt = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            doc = fetch_one(code, regs[code], robots)
            if prev.get("lines") and _edition_key(prev) != _edition_key(doc):
                doc["previous"] = ([_compact(prev)] + (prev.get("previous") or []))[:KEEP_EDITIONS]
            else:
                doc["previous"] = prev.get("previous") or []
            doc["fetched_at"], doc["last_attempt"], doc["why"] = attempt, attempt, why       # one clock: the weekly rule compares the two
            comps[code] = doc
            fetched.append(code)
            log(f"  {code:<6} ok   {doc.get('edition') or ''} ({doc.get('date_text') or 'uten dato'}), {len(doc['lines'])} linjer")
        except Exception as e:  # noqa: BLE001 – one site down must not stop the others; the old cache stays
            msg = f"{type(e).__name__}: {e}"[:300]
            comps[code] = {**prev, "code": code, "last_attempt": attempt, "last_error": msg}
            failed.append(code)
            log(f"  {code:<6} FEIL {msg}")
        time.sleep(float(regs[code].get("pause", PAUSE)))
    doc = {"companies": comps, "calendar": calendar, "registry_checked": registry().get("checked"),
           "source": "the companies' own IR pages, files as linked there (see resources/consensus_sources.yaml)"}
    fd.write(COMPANY_FEED, doc)
    _record("consensus_company", fetched, failed, time.monotonic() - t0)
    return doc


def _record(key: str, fetched: list[str], failed: list[str], seconds: float) -> None:
    """All failed: a failed run. Some failed: an ok run marked «delvis». Nothing due: an ok run (the check itself worked)."""
    from osloquant.dashboard import sources as src

    if failed and not fetched:
        src.record_run(key, False, f"feilet: {', '.join(failed[:12])}", seconds)
    else:
        src.record_run(key, True, None, seconds, len(fetched), note=f"delvis: feilet: {', '.join(failed[:12])}" if failed else None)


def _edition_key(doc: dict) -> tuple:
    return (doc.get("edition"), doc.get("date_text"), tuple(doc.get("periods") or []))


def _compact(doc: dict) -> dict:
    keep = [ln for ln in doc.get("lines") or [] if ln.get("key")]
    return {k: doc.get(k) for k in ("edition", "date_text", "date", "analysts", "fetched_at", "url", "file_url", "source", "currency", "stat", "periods")} | {"lines": keep}


def yahoo_raw(symbol: str) -> dict:
    """Yahoo's earnings trend (EPS and revenue per period, with the period end and the currency) and its price
    targets, in one request (yfinance's quote summary)."""
    import yfinance as yf

    t = yf.Ticker(symbol)
    try:
        raw = t._analysis._fetch(["earningsTrend", "financialData"])["quoteSummary"]["result"][0]   # one request, with the period end dates
    except Exception:  # noqa: BLE001 – the private call changed: fall back to the public frames (no period ends)
        raw = None
    if raw is None:
        return {"trend": [], "targets": dict(t.analyst_price_targets or {})}
    fin = raw.get("financialData") or {}
    r = lambda x: x.get("raw") if isinstance(x, dict) else x  # noqa: E731
    return {"trend": raw.get("earningsTrend", {}).get("trend", []),
            "targets": {"mean": r(fin.get("targetMeanPrice")), "median": r(fin.get("targetMedianPrice")), "high": r(fin.get("targetHighPrice")),
                        "low": r(fin.get("targetLowPrice")), "n": r(fin.get("numberOfAnalystOpinions")), "currency": fin.get("financialCurrency")}}


def yahoo_doc(code: str, raw: dict) -> dict | None:
    r = lambda x: x.get("raw") if isinstance(x, dict) else x  # noqa: E731
    lines: dict[str, dict] = {"revenue": {"values": {}, "n": {}}, "eps": {"values": {}, "n": {}}}
    cur = {}
    for it in raw.get("trend") or []:
        end, per = it.get("endDate"), it.get("period", "")
        if not end:
            continue
        d = date.fromisoformat(end)
        p = f"Q{(d.month - 1) // 3 + 1} {d.year}" if per.endswith("q") else (str(d.year) if d.month == 12 else f"FY til {end}")
        for key, mod, ccy in (("revenue", "revenueEstimate", "revenueCurrency"), ("eps", "earningsEstimate", "earningsCurrency")):
            m = it.get(mod) or {}
            avg, n = r(m.get("avg")), r(m.get("numberOfAnalysts"))
            if avg not in (None, 0) and n:
                lines[key]["values"][p] = float(avg) / (1e6 if key == "revenue" else 1)
                lines[key]["n"][p] = int(n)
                cur[key] = m.get(ccy) or cur.get(key)
    out = [{"label": "Revenue" if k == "revenue" else "EPS", "key": k, "unit": f"{cur.get(k) or '?'}{'m' if k == 'revenue' else '/aksje'}",
            "scale": 1e6 if k == "revenue" else 1.0, "currency": cur.get(k), "values": v["values"], "n": v["n"]} for k, v in lines.items() if v["values"]]
    tg = {k: v for k, v in (raw.get("targets") or {}).items() if v is not None}
    if not out and not tg.get("mean"):
        return None
    return {"code": code, "source": "Yahoo Finance (analytikerestimater, quote summary: earningsTrend og financialData)", "lines": out,
            "periods": sorted({p for ln in out for p in ln["values"]}, key=lambda p: period_sort(p) if re.match(r"(Q\d )?\d{4}$", p) else (2, 0, 0)),
            "target": ({"value": tg.get("mean"), "median": tg.get("median"), "high": tg.get("high"), "low": tg.get("low"), "n": tg.get("n"),
                        "stat": "mean"} if tg.get("mean") else None),
            "fetched_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}


def refresh_yahoo(codes: list[str], force: bool = False, now: datetime | None = None, log=print) -> dict:
    """Yahoo's estimates for the universe, each code at most weekly (and around a report). Old entries are kept."""
    now = now or datetime.now(UTC)
    old = fd.read(YAHOO_FEED) or {}
    comps = dict(old.get("companies") or {})
    cal_doc = (fd.read(COMPANY_FEED) or {})
    t0, fetched, failed = time.monotonic(), [], []
    for code in codes:
        prev = comps.get(code) or {}
        go, _ = (True, "") if force else due(prev.get("fetched_at"), now.date(), report_dates(code, cal_doc), now)
        if not go:
            continue
        attempt = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            doc = yahoo_doc(code, yahoo_raw(f"{code}.OL"))
            comps[code] = {**(doc or {"code": code, "lines": [], "periods": [], "target": None, "empty": True}), "fetched_at": attempt, "last_attempt": attempt}
            fetched.append(code)
        except Exception as e:  # noqa: BLE001
            comps[code] = {**prev, "code": code, "last_attempt": attempt, "last_error": f"{type(e).__name__}: {e}"[:300]}
            failed.append(code)
            log(f"  {code:<6} Yahoo FEIL {type(e).__name__}: {e}")
        time.sleep(YAHOO_PAUSE)
    doc = {"companies": comps, "source": "Yahoo Finance via yfinance (quote summary), private use"}
    fd.write(YAHOO_FEED, doc)
    _record("consensus_yahoo", fetched, failed, time.monotonic() - t0)
    return doc


# ------------------------------------------------------------------------------------------------ reading (pages)
def company(code: str) -> dict | None:
    d = ((fd.read(COMPANY_FEED) or {}).get("companies") or {}).get(code)
    return d if d and d.get("lines") else None


def company_attempt(code: str) -> dict | None:
    return ((fd.read(COMPANY_FEED) or {}).get("companies") or {}).get(code)


def yahoo(code: str) -> dict | None:
    d = ((fd.read(YAHOO_FEED) or {}).get("companies") or {}).get(code)
    return d if d and (d.get("lines") or d.get("target")) else None


def _main_line(doc: dict, key: str) -> dict | None:
    """The line for ``key``; for EPS the reported one first, the adjusted one if that is all there is."""
    for k in ((key,) if key != "eps" else ("eps", "eps_adj")):
        ln = merged(doc, k)
        if ln:
            return ln
    return None


def merged(doc: dict, key: str) -> dict | None:
    """Every line with ``key`` as one: a page with one block per period (Equinor: the quarter, then the year) has
    the key twice. Where two lines have the same period, the first wins."""
    found = [x for x in doc.get("lines") or [] if x.get("key") == key]
    if not found:
        return None
    ln = {**found[0], "values": {}, "n": {}}
    for x in found:
        # a block in another scale (Equinor: the year in bn USD under a quarter in USD million) is put on the first's
        f = x["scale"] / ln["scale"] if x.get("scale") and ln.get("scale") and x["scale"] != ln["scale"] else 1.0
        for p, val in x["values"].items():
            ln["values"].setdefault(p, val * f)
        for p, c in (x.get("n") or {}).items():
            ln["n"].setdefault(p, c)
    return ln


def currency_note(comp: dict | None, yh: dict | None, entry: dict | None = None) -> str | None:
    """Why Yahoo cannot be compared line by line: it reports in another currency than the company's own page."""
    if not comp or not yh:
        return None
    ccy = (entry or {}).get("currency") or comp.get("currency")
    other = sorted({ln.get("currency") for ln in yh.get("lines") or [] if ln.get("currency") and ccy and ln.get("currency") != ccy})
    return f"Yahoo oppgir estimatene i {', '.join(other)}, selskapets side i {ccy}: ikke sammenlignet linje for linje." if other else None


def compare(comp: dict | None, yh: dict | None, entry: dict | None = None) -> list[dict]:
    """Company against Yahoo on revenue and EPS, period by period, where both have the period and the currency is the
    same: {key, period, company, yahoo, diff, over, label, n_company, n_yahoo}."""
    if not comp or not yh:
        return []
    out = []
    ccy = (entry or {}).get("currency") or comp.get("currency")
    for key in ("revenue", "eps"):
        c, y = _main_line(comp, key), _main_line(yh, key)
        if not c or not y or c.get("scale") is None:
            continue
        if y.get("currency") and ccy and y["currency"] != ccy:
            continue
        for p, cv in c["values"].items():
            yv = y["values"].get(p)
            if yv is None or not cv:
                continue
            cabs = cv * c["scale"] / (1e6 if key == "revenue" else 1)
            diff = cabs / yv - 1 if yv else None
            out.append({"key": key, "period": p, "company": cabs, "yahoo": yv, "diff": diff, "over": diff is not None and abs(diff) > DIFF_LIMIT,
                        "label": c["label"], "n_company": (c.get("n") or {}).get(p) or comp.get("analysts"), "n_yahoo": (y.get("n") or {}).get(p)})
    return sorted(out, key=lambda r: (r["key"], period_sort(r["period"])))


def view(code: str) -> dict:
    entry = entries().get(code) or {}
    comp, yh = company(code), yahoo(code)
    return {"code": code, "entry": entry, "company": comp, "attempt": company_attempt(code), "yahoo": yh, "compare": compare(comp, yh, entry),
            "preferred": "company" if comp else ("yahoo" if yh else None)}


def age_days(doc: dict, today: date | None = None) -> int | None:
    d = str(doc.get("date") or "")
    try:
        day = date.fromisoformat(d if len(d) == 10 else f"{d}-01")
    except ValueError:
        return None
    return ((today or date.today()) - day).days


def for_quarter(code: str, year: int, q: int) -> dict | None:
    """The company's own consensus for one quarter, from the current edition or a kept earlier one, in the shape the
    report analysis reads (dashboard/reports.py): {values: {revenue, ebitda, profit, eps}, published, contributors, url, source}."""
    comp = company(code)
    if not comp:
        return None
    p = f"Q{q} {year}"
    for ed in [comp] + list(comp.get("previous") or []):
        vals = {}
        for key, name in (("revenue", "revenue"), ("ebitda", "ebitda"), ("ebitda_adj", "ebitda_adj"), ("ebit", "ebit"), ("net_income", "profit"), ("eps", "eps")):
            ln = next((x for x in ed.get("lines") or [] if x.get("key") == key and p in x.get("values", {})), None)
            if ln:
                vals[name] = ln["values"][p]
        if vals:
            d = str(ed.get("date") or "")
            return {"values": vals, "published": d if len(d) == 10 else None, "published_text": ed.get("date_text"), "contributors": ed.get("analysts"),
                    "url": ed.get("file_url") or ed.get("url"), "source": f"{ed.get('source')} – {ed.get('edition') or ''}".strip(" –"),
                    "fetched_at": ed.get("fetched_at")}
    return None


def revenue_growths(codes: list[str]) -> dict[str, dict]:
    """``revenue_growth`` for many codes, reading the two caches once."""
    comps = (fd.read(COMPANY_FEED) or {}).get("companies") or {}
    ys = (fd.read(YAHOO_FEED) or {}).get("companies") or {}
    out = {}
    for c in codes:
        g = revenue_growth(c, comps.get(c), ys.get(c))
        if g:
            out[c] = g
    return out


def revenue_growth(code: str, comp: dict | None = None, yh: dict | None = None) -> dict | None:
    """Next year's revenue growth by the consensus (company first, Yahoo second): {g, from, to, source, n}."""
    pairs = (("company", comp), ("yahoo", yh)) if comp is not None or yh is not None else (("company", company(code)), ("yahoo", yahoo(code)))
    for which, doc in pairs:
        if not doc or not doc.get("lines"):
            continue
        ln = _main_line(doc, "revenue")
        years = sorted(p for p in (ln or {}).get("values", {}) if re.fullmatch(r"\d{4}", p))
        if ln and len(years) >= 2 and ln["values"][years[0]]:
            a, b = ln["values"][years[0]], ln["values"][years[1]]
            n = (ln.get("n") or {}).get(years[1]) or doc.get("analysts")
            return {"g": b / a - 1, "from": years[0], "to": years[1], "which": which, "n": n,
                    "source": (doc.get("source") or "") + (f", {doc.get('date_text')}" if doc.get("date_text") else "")}
    return None


# ------------------------------------------------------------------------------------------------ HTML
def _fmt(v: float | None, key: str | None, unit: str | None) -> str:
    if v is None:
        return "–"
    if key in PER_SHARE or (unit and ("%" in unit or "share" in unit or "aksje" in unit)):
        return f"{v:,.2f}".replace(",", " ")
    if v != int(v) and abs(v) < 10:
        return f"{v:,.2f}".replace(",", " ")
    if v != int(v) and abs(v) < 1000:
        return f"{v:,.1f}".replace(",", " ")
    return f"{v:,.0f}".replace(",", " ")


def _unit_no(unit: str | None) -> str:
    if not unit:
        return ""
    u = str(unit)
    return (u.replace("million", "mill.").replace("USDm", "USD mill.").replace("NOKm", "NOK mill.").replace("EURm", "EUR mill.")
            .replace("USD bn", "USD mrd.").replace("NOK bn", "NOK mrd.").replace("/share", "/aksje").replace("MUSD", "USD mill.").replace("MNOK", "NOK mill."))


def _when(doc: dict) -> str:
    from osloquant.dashboard.dates import dato, maaned

    d = str(doc.get("date") or "")
    if len(d) == 10:
        return dato(d)
    if len(d) == 7:
        return maaned(f"{d}-01")
    return E(str(doc.get("date_text") or "uten dato"))


def _stat_no(stat) -> str:
    words = {"average": "snitt", "mean": "snitt", "median": "median"}
    if isinstance(stat, dict):
        vals = sorted(set(stat.values()))
        return " / ".join(f"{words.get(v.split(' ')[0], v)}" + (" (høyeste og laveste tatt ut)" if "dropped" in v else "") for v in vals)
    return words.get(str(stat).split(" ")[0], str(stat))


def table_html(doc: dict, keys_only: bool = True, max_periods: int = 5) -> str:
    periods = sorted(doc.get("periods") or [], key=period_sort)[:max_periods]
    lines = [x for x in (merged(doc, k) for k in MAIN_KEYS) if x] if keys_only else list(doc["lines"])
    if not lines:
        return '<p class="empty">Ingen av hovedlinjene (omsetning, EBITDA, EBIT, resultat, EPS, utbytte) i tabellen.</p>'
    head = "".join(f"<th>{E(p)}</th>" for p in periods)
    body = []
    for ln in lines:
        name = KEY_LABEL.get(ln.get("key"), "") if keys_only else ""
        lab = f'{E(name)} <span class="src">{E(ln["label"])}</span>' if name else E(ln["label"])
        cells = "".join(f'<td>{_fmt(ln["values"].get(p), ln.get("key"), ln.get("unit"))}'
                        + (f' <span class="src">({ln["n"][p]})</span>' if (ln.get("n") or {}).get(p) else "") + "</td>" for p in periods)
        body.append(f'<tr><td class="l">{lab}</td><td class="l src">{E(_unit_no(ln.get("unit")))}</td>{cells}</tr>')
    return (f'<table class="odds"><thead><tr><th class="l">Linje</th><th class="l">Enhet</th>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>')


def _company_src(doc: dict, entry: dict) -> str:
    from osloquant.dashboard.dates import stempel

    n = doc.get("analysts")
    who = f"{n} {'analytiker' if n == 1 else 'analytikere'}" if n and not doc.get("analysts_note") else (doc.get("analysts_note") or "antall analytikere ikke oppgitt")
    link = f' <a href="{E(doc.get("url") or "")}" target="_blank" rel="noopener">side</a>'
    if doc.get("file_url"):
        link += f' · <a href="{E(doc["file_url"])}" target="_blank" rel="noopener">fil</a>'
    return (f'Kilde: {E(doc.get("source") or "")}. Utgave: {E(doc.get("edition") or "–")}, datert {_when(doc)} ({E(_stat_no(doc.get("stat")))}; {E(who)}). '
            f'Hentet {stempel(doc.get("fetched_at"))}.{link} Tallene er analytikernes, ikke selskapets. Vilkår: {E(str(entry.get("terms") or "ingen funnet"))}.')


def _yahoo_table(yh: dict) -> str:
    periods = [p for p in yh.get("periods") or []][:4]
    rows = []
    for ln in yh.get("lines") or []:
        cells = "".join(f'<td>{_fmt(ln["values"].get(p), ln["key"], ln.get("unit"))}'
                        + (f' <span class="src">({ln["n"][p]})</span>' if (ln.get("n") or {}).get(p) else "") + "</td>" for p in periods)
        rows.append(f'<tr><td class="l">{E(KEY_LABEL.get(ln["key"], ln["label"]))}</td><td class="l src">{E(_unit_no(ln.get("unit")))}</td>{cells}</tr>')
    if not rows:
        return '<p class="empty">Yahoo har ingen omsetnings- eller EPS-estimater for selskapet.</p>'
    return (f'<table class="odds"><thead><tr><th class="l">Linje</th><th class="l">Enhet</th>{"".join(f"<th>{E(p)}</th>" for p in periods)}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def _target_html(t: dict | None, who: str) -> str:
    if not t or t.get("value") is None:
        return ""
    if who == "yahoo":
        extra = ", ".join(f"{lab} {_fmt(t[k], 'eps', None)}" for k, lab in (("median", "median"), ("low", "lavest"), ("high", "høyest")) if t.get(k) is not None)
        n = f", {t['n']} {'analytiker' if t['n'] == 1 else 'analytikere'}" if t.get("n") else ""
        return (f'<p>Kursmål, snitt (Yahoo): <b>{_fmt(t["value"], "eps", None)}</b> '
                f'<span class="src">({E(extra)}{E(n)}; som Yahoo oppgir det, i aksjens handelsvaluta)</span></p>')
    cur = f" {t['currency']}" if t.get("currency") else ""
    return (f'<p>Kursmål, {E(_stat_no(t.get("stat")))} (selskapets side): <b>{_fmt(t["value"], "eps", None)}{E(cur)}</b> '
            f'<span class="src">som kilden oppgir det: «{E(t.get("text") or "")}»{"" if cur else "; valuta ikke oppgitt av kilden"}</span></p>')


def card_html(code: str, v: dict | None = None, today: date | None = None) -> str:
    """The consensus card on the stock page (Verdsettelse): the company's own first, Yahoo as the fallback, and both
    side by side on every line where they differ by more than 5 %."""
    from osloquant.dashboard.dates import stempel

    v = v or view(code)
    entry, comp, yh, att = v["entry"], v["company"], v["yahoo"], v.get("attempt") or {}
    parts = ['<div class="card" id="konsensus"><h3>Analytikerkonsensus</h3>']
    if comp:
        age = age_days(comp, today)
        old = (f'<p class="warn">Utgaven er {age} dager gammel: selskapet har ikke publisert en ny ennå, eller siden er ikke oppdatert.</p>'
               if age is not None and age > STALE_DAYS else "")
        err = (f'<p class="warn">Siste forsøk {stempel(att.get("last_attempt"))} feilet ({E(att["last_error"])}); tallene under er fra forrige henting.</p>'
               if att.get("last_error") and att.get("last_attempt", "") > comp.get("fetched_at", "") else "")
        cur = comp.get("currency") or entry.get("currency") or ""
        parts.append(f'<h4>Selskapets egen konsensus <span class="src">({E(cur)}; antall estimater i parentes der kilden oppgir det)</span></h4>'
                     + err + old + table_html(comp) + _target_html(comp.get("target"), "company")
                     + f'<details><summary>Alle linjer i kilden ({len(comp["lines"])})</summary>{table_html(comp, keys_only=False, max_periods=6)}</details>'
                     + f'<div class="src">{_company_src(comp, entry)}</div>')
        rows = v["compare"]
        over = [r for r in rows if r["over"]]
        if over:
            body = "".join(
                f'<tr><td class="l">{E(KEY_LABEL[r["key"]])} <span class="src">{E(r["label"])}</span></td><td>{E(r["period"])}</td>'
                f'<td>{_fmt(r["company"], r["key"], None)}' + (f' <span class="src">({r["n_company"]})</span>' if r["n_company"] else "") + '</td>'
                f'<td>{_fmt(r["yahoo"], r["key"], None)}' + (f' <span class="src">({r["n_yahoo"]})</span>' if r["n_yahoo"] else "") + '</td>'
                f'<td>{r["diff"] * 100:+.1f}%</td></tr>' for r in over)
            parts.append('<h4>Selskapets konsensus mot Yahoo – linjer som skiller mer enn 5 %</h4>'
                         '<table class="odds"><thead><tr><th class="l">Linje</th><th>Periode</th><th>Selskapets side</th><th>Yahoo</th><th>Selskapet mot Yahoo</th></tr></thead>'
                         f'<tbody>{body}</tbody></table>'
                         '<div class="src">Omsetning i millioner, EPS per aksje. Forskjellen er informasjon: andre analytikere, andre datoer eller en annen definisjon '
                         f'(for eksempel justert mot rapportert EPS). Yahoo hentet {stempel((yh or {}).get("fetched_at"))}.</div>')
        elif rows:
            which = "den ene linjen" if len(rows) == 1 else f"alle {len(rows)} linjene"
            parts.append(f'<div class="src">Yahoo stemmer innenfor 5 % på {which} som kan sammenlignes (omsetning og EPS per periode); '
                         f'Yahoo hentet {stempel((yh or {}).get("fetched_at"))}.</div>')
        elif yh:
            note = currency_note(comp, yh, entry) or "Ingen linje kan sammenlignes med Yahoo (ulike perioder eller linjer)."
            parts.append(f'<div class="src">{E(note)}</div>')
        if yh and yh.get("target"):
            parts.append(_target_html(yh["target"], "yahoo"))
    else:
        if entry.get("status") == "fetch":
            why = (f'Selskapet publiserer konsensus (<a href="{E(entry["url"])}" target="_blank" rel="noopener">side</a>), men den er ikke hentet ennå'
                   + (f': siste forsøk feilet ({E(att["last_error"])})' if att.get("last_error") else " – kjør oq consensus refresh") + ".")
        elif entry.get("status") == "listed":
            why = (f'Selskapet publiserer en konsensus (<a href="{E(entry.get("url") or "")}" target="_blank" rel="noopener">side</a>, {E(entry.get("format") or "")}), '
                   f'men den hentes ikke automatisk: {E(entry.get("why") or "")}.')
        else:
            why = "Selskapet publiserer ingen egen konsensus på sine IR-sider (sjekket " + E(str(registry().get("checked") or "")) + ")."
        parts.append(f'<p class="src">{why}</p>')
        if yh:
            parts.append('<h4>Yahoo (reserve)</h4>' + _yahoo_table(yh) + _target_html(yh.get("target"), "yahoo")
                         + f'<div class="src">{E(yh.get("source") or "")}; antall analytikere i parentes. Hentet {stempel(yh.get("fetched_at"))}. '
                         'Yahoo oppgir ikke hvem analytikerne er eller når estimatene ble satt.</div>')
        else:
            parts.append('<p class="empty">Ingen estimater fra Yahoo i cachen (oq consensus refresh henter dem).</p>')
    parts.append("</div>")
    return "".join(parts)


def coverage_rows() -> list[dict]:
    """Every company in the registry with its status and, for the fetched ones, the cached edition."""
    cache = (fd.read(COMPANY_FEED) or {}).get("companies") or {}
    out = []
    for code, e in sorted(entries().items()):
        c = cache.get(code) or {}
        out.append({"code": code, "status": e.get("status"), "format": e.get("format"), "url": e.get("url"), "why": e.get("why") or e.get("checked"),
                    "edition": c.get("edition"), "date_text": c.get("date_text"), "analysts": c.get("analysts"), "fetched_at": c.get("fetched_at"),
                    "error": c.get("last_error") if c.get("last_attempt", "") > c.get("fetched_at", "") else None, "lines": len(c.get("lines") or [])})
    return out


def dump(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False, indent=1)
