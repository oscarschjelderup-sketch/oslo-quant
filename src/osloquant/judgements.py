"""The judgement log: every call written down when it is made, never edited afterwards, and scored later.

A judgement is one row: the date, the price, the rating, the 12-month target, the bull and bear values, the
probabilities of the three scenarios and the kill criteria. A changed view is a new row, not an edit. Kill checks
(at a report: was a criterion breached, and what did I do) are rows too, and so are updates of the scenario
probabilities after news (D48) and the answers of the error review (D49).

The log is a JSON-lines file in the home directory (``~/osloquant-home/judgements.jsonl``, private). Each row
carries the SHA-256 of its own content and of the row before it, so ``verify()`` finds any row that was changed,
removed or reordered after it was written. The chain does not stop someone from rewriting the whole file; it
makes doing so visible against any copy kept elsewhere (the head hash is printed after every write, and the
monthly routine records it).

``calibration()`` scores every judgement against what happened: the total return since the call (adjusted
prices, so dividends count), the excess over OSEBX and over the equal-weighted universe, whether the direction
was right, how far the price is from the target, whether it stayed inside the bear-bull band and, with
probabilities, a three-way Brier score of the scenario closest to the outcome. A call younger than its horizon
is scored provisionally and marked so.

Two analysts write to the same log (DECISIONS D31): Oscar and Claude. A row's ``analyst`` field says whose it is; a
row without one is Oscar's, so every row written before the field existed keeps its meaning and its hash. The
research book's "current view" and everything that sizes, warns or nags is Oscar's; Claude's views are scored on
the same terms and shown next to his, never in his place. Oscar's rows record whether he had seen Claude's view on
the company before writing (``saw_claude``), so a view anchored on the model can be told from a blind one.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

LOG_FILE = "judgements.jsonl"
GENESIS = "0" * 64
KINDS = ("judgement", "kill_check", "note", "update", "review", "forecast", "pass")     # update: D48, review: D49, forecast: D52, pass: D54
RATINGS = ("BUY", "HOLD", "SELL")
ANALYSTS = ("oscar", "claude")
DEFAULT_ANALYST = "oscar"
REQUIRED = {
    "judgement": ("code", "date", "price", "rating", "target", "horizon_months"),
    "kill_check": ("code", "date", "criterion", "breached", "action"),
    "note": ("code", "date", "text"),
    "update": ("code", "date", "ref_seq", "trigger", "p_bear", "p_base", "p_bull"),
    "review": ("code", "date", "ref_seq", "quarter", "answers"),
    "forecast": ("code", "date", "report", "metric", "low", "mid", "high"),
    "pass": ("code", "date", "price", "reason"),
}


def home() -> Path:
    from osloquant.env import init_env, oq_env

    if not oq_env:
        init_env()
    return Path(oq_env["home"])


def log_path() -> Path:
    return home() / LOG_FILE


def _canonical(row: dict) -> str:
    body = {k: v for k, v in row.items() if k not in ("hash",)}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _hash(row: dict) -> str:
    return hashlib.sha256(_canonical(row).encode("utf-8")).hexdigest()


def read_log(path: Path | None = None) -> list[dict]:
    path = path or log_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@dataclass
class Verification:
    ok: bool
    rows: int
    head: str
    problems: list[str]


def verify(path: Path | None = None) -> Verification:
    rows = read_log(path)
    problems, prev = [], GENESIS
    for i, row in enumerate(rows):
        if row.get("seq") != i + 1:
            problems.append(f"row {i + 1}: sequence number {row.get('seq')} (rows removed or reordered?)")
        if row.get("prev") != prev:
            problems.append(f"row {i + 1}: does not follow the row before it")
        if row.get("hash") != _hash(row):
            problems.append(f"row {i + 1}: content changed after it was written")
        prev = row.get("hash", "")
    return Verification(not problems, len(rows), prev if rows else GENESIS, problems)


def analyst_of(row: dict) -> str:
    """Whose row this is: the ``analyst`` field, or Oscar for rows written before the field existed."""
    return row.get("analyst") or DEFAULT_ANALYST


def parse_number(v) -> float | None:
    """A number as a person types it: «0,25», «13 500» and «45.5» are numbers; «nan», «inf» and «1e999» are not.
    Empty gives None. Raises ValueError with a message for the form."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        x = float(str(v).replace("\u00a0", "").replace("\u202f", "").replace(" ", "").replace(",", "."))
    except ValueError:
        raise ValueError(f"«{v}» er ikke et tall") from None
    if x != x or x in (float("inf"), float("-inf")):
        raise ValueError(f"«{v}» er ikke et endelig tall")
    return x


def _not_finite(value, path: str = "") -> str | None:
    """The path of the first float in a row that is NaN or infinite, or None."""
    if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
        return path or "value"
    if isinstance(value, dict):
        for k, v in value.items():
            hit = _not_finite(v, f"{path}.{k}" if path else str(k))
            if hit:
                return hit
    if isinstance(value, list | tuple):
        for i, v in enumerate(value):
            hit = _not_finite(v, f"{path}[{i}]")
            if hit:
                return hit
    return None


def _validate(kind: str, fields: dict) -> None:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    bad = _not_finite(fields)
    if bad:       # the log is append-only: a NaN or an infinity written once can never be corrected
        raise ValueError(f"{bad} is not a finite number – nothing was written")
    if fields.get("analyst") is not None and fields["analyst"] not in ANALYSTS:
        raise ValueError(f"analyst must be one of {ANALYSTS}")
    missing = [k for k in REQUIRED[kind] if fields.get(k) in (None, "")]
    if missing:
        raise ValueError(f"a {kind} needs {', '.join(missing)}")
    if kind == "update":
        probs = [float(fields[k]) for k in ("p_bear", "p_base", "p_bull")]
        if abs(sum(probs) - 1) > 0.011:
            raise ValueError("p_bear, p_base and p_bull must sum to 1")
    if kind == "forecast":
        rep = fields["report"]
        if not isinstance(rep, dict) or not str(rep.get("date") or "").strip():
            raise ValueError("a forecast needs report as {date, what, source} with the report's date")
        if not float(fields["low"]) <= float(fields["mid"]) <= float(fields["high"]):
            raise ValueError("a forecast needs low <= mid <= high")
    if kind == "judgement":
        if fields["rating"] not in RATINGS:
            raise ValueError(f"rating must be one of {RATINGS}")
        probs = [fields.get(k) for k in ("p_bear", "p_base", "p_bull")]
        if any(p is not None for p in probs):
            if any(p is None for p in probs) or abs(sum(probs) - 1) > 0.011:
                raise ValueError("p_bear, p_base and p_bull must all be given and sum to 1")
        bear, bull, target = fields.get("bear"), fields.get("bull"), fields["target"]
        if bear is not None and bull is not None and not bear <= target <= bull:
            raise ValueError("the target must lie between the bear and bull values")


def append(kind: str, fields: dict, path: Path | None = None, now: datetime | None = None) -> dict:
    """Write one row at the end of the log and return it. Earlier rows are never touched."""
    path = path or log_path()
    check = verify(path)
    if not check.ok:
        raise RuntimeError("the log does not verify; fix or restore it before writing: " + "; ".join(check.problems[:3]))
    fields = {k: v for k, v in fields.items() if v is not None}
    if "code" in fields:
        fields["code"] = str(fields["code"]).upper().removesuffix(".OL")
    _validate(kind, fields)
    row = {"seq": check.rows + 1, "kind": kind, "logged_at": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
           **fields, "prev": check.head}
    row["hash"] = _hash(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False, sort_keys=False) + "\n")
    return row


def judgements(rows: list[dict] | None = None, analyst: str | None = None) -> list[dict]:
    """Judgement rows, all of them or one analyst's."""
    rows = read_log() if rows is None else rows
    return [r for r in rows if r["kind"] == "judgement" and (analyst is None or analyst_of(r) == analyst)]


def latest_by_code(rows: list[dict] | None = None, analyst: str = DEFAULT_ANALYST) -> dict[str, dict]:
    """The newest judgement per company, by default Oscar's (the research book's current view)."""
    out: dict[str, dict] = {}
    for r in judgements(rows, analyst):
        out[r["code"]] = r
    return out


def from_book_entry(entry: dict, date: str | None = None, price: float | None = None) -> dict:
    """The judgement fields for a research-book entry (researchbook.yaml)."""
    return dict(
        code=entry["code"], name=entry.get("name"), date=str(date or entry.get("valuation_date")),
        price=float(price if price is not None else entry["price_at_valuation"]), rating=entry.get("rating"),
        target=entry.get("target"), horizon_months=int(entry.get("horizon_months", 12)), dcf=entry.get("dcf"),
        bear=entry.get("bear"), base=entry.get("base", entry.get("dcf")), bull=entry.get("bull"),
        p_bear=entry.get("p_bear"), p_base=entry.get("p_base"), p_bull=entry.get("p_bull"),
        kill=list(entry.get("kill", [])) or None, thesis=entry.get("thesis"), source=entry.get("source"),
    )


def _same_view(a: dict, b: dict) -> bool:
    keys = ("rating", "target", "bear", "base", "bull", "p_bear", "p_base", "p_bull", "date")
    return all(a.get(k) == b.get(k) for k in keys)


def sync_book(book: list[dict], path: Path | None = None) -> list[dict]:
    """Log every research-book entry whose view differs from the newest logged judgement for that code."""
    rows = read_log(path)
    latest = latest_by_code(rows)
    written = []
    for entry in book:
        if not entry.get("rating") or not entry.get("target") or not entry.get("price_at_valuation"):
            continue
        fields = from_book_entry(entry)
        if entry["code"] in latest and _same_view(latest[entry["code"]], fields):
            continue
        written.append(append("judgement", fields, path))
    return written


# ------------------------------------------------------------------------------------------------ calibration
@dataclass
class Prices:
    adjusted: pd.DataFrame            # adjusted closes (total-return basis), codes as columns
    raw: pd.DataFrame                 # quoted closes where stored
    index: pd.Series                  # OSEBX close

    def price_on(self, frame: pd.DataFrame, code: str, day: pd.Timestamp) -> tuple[pd.Timestamp, float] | None:
        if code not in frame.columns:
            return None
        s = frame[code].dropna()
        s = s[s.index <= day]
        return (s.index[-1], float(s.iloc[-1])) if len(s) else None


def load_prices(start=None) -> Prices:
    from osloquant.contract.api import get_data
    from osloquant.domain import Index1dKdata, Stock1dAdjKdata, Stock1dKdata

    def wide(schema):
        df = get_data(schema, columns=["code", "timestamp", "close"], start_timestamp=start)
        return df.pivot(index="timestamp", columns="code", values="close") if not df.empty else pd.DataFrame()

    idx = get_data(Index1dKdata, columns=["code", "timestamp", "close"], codes=["OSEBX"], start_timestamp=start)
    return Prices(wide(Stock1dAdjKdata), wide(Stock1dKdata), idx.set_index("timestamp")["close"] if not idx.empty else pd.Series(dtype=float))


def _ret(frame_or_series, start: pd.Timestamp, end: pd.Timestamp, code: str | None = None) -> float | None:
    s = frame_or_series[code].dropna() if code is not None else frame_or_series.dropna()
    a, b = s[s.index <= start], s[s.index <= end]
    if not len(a) or not len(b):
        return None
    return float(b.iloc[-1] / a.iloc[-1] - 1)


def score(j: dict, prices: Prices, asof: pd.Timestamp, kills: list[dict]) -> dict:
    """One judgement against what happened by ``asof`` (or by the end of its horizon, if that is earlier)."""
    start = pd.Timestamp(j["date"])
    horizon_end = start + pd.DateOffset(months=int(j.get("horizon_months", 12)))
    end = min(asof, horizon_end)
    final = asof >= horizon_end
    code = j["code"]
    out = {"seq": j["seq"], "analyst": analyst_of(j), "saw_claude": j.get("saw_claude"), "code": code, "date": j["date"], "rating": j["rating"],
           "price": j["price"], "target": j["target"],
           "bear": j.get("bear"), "bull": j.get("bull"), "horizon_end": f"{horizon_end:%Y-%m-%d}", "scored_to": f"{end:%Y-%m-%d}",
           "final": final, "days": int((end - start).days)}
    adj_s, adj_e = prices.price_on(prices.adjusted, code, start), prices.price_on(prices.adjusted, code, end)
    raw_s, raw_e = prices.price_on(prices.raw, code, start), prices.price_on(prices.raw, code, end)
    if adj_s is None or adj_e is None or end <= start:
        out["status"] = "no prices yet"
        return out
    # the quoted (raw) series is recorded only on request and may lag the adjusted one: use it only on the same date
    same_s = raw_s is not None and raw_s[0] == adj_s[0]
    same_e = raw_e is not None and raw_e[0] == adj_e[0]
    base_close = raw_s[1] if same_s else adj_s[1]
    # total return from the call price: the adjusted series carries the dividends; the call price may differ from
    # that day's close
    out["tsr"] = adj_e[1] / adj_s[1] * base_close / j["price"] - 1
    factor = raw_s[1] / adj_s[1] if same_s else 1.0
    out["price_now"] = raw_e[1] if same_e else adj_e[1] * factor     # quoted price (approximate when the raw series lags)
    out["price_date"] = f"{adj_e[0]:%Y-%m-%d}"
    raw = (adj_e[0], out["price_now"])
    idx = _ret(prices.index, start, end) if len(prices.index) else None
    out["osebx"] = idx
    before = prices.adjusted[prices.adjusted.index <= start]
    out["ew"] = None
    if len(before):
        base, last = before.iloc[-1], prices.adjusted[prices.adjusted.index <= end].iloc[-1]
        both = base.notna() & last.notna()
        out["ew"] = float((last[both] / base[both] - 1).mean()) if both.any() else None
    out["excess_osebx"] = out["tsr"] - idx if idx is not None else None
    expected = {"BUY": 1, "HOLD": 0, "SELL": -1}[j["rating"]]
    rel = out["excess_osebx"] if out["excess_osebx"] is not None else out["tsr"]
    out["direction_hit"] = (rel > 0) if expected == 1 else (rel < 0) if expected == -1 else (abs(rel) < 0.10)
    out["vs_target"] = raw[1] / j["target"] - 1
    out["target_reached"] = (raw[1] >= j["target"]) if j["target"] >= j["price"] else (raw[1] <= j["target"])
    # benchmarks for the target itself: "the price stays where it is" and, when logged with the view, the public
    # consensus target (entered by hand with its source; consensus feeds are licensed)
    out["flat_err"] = abs(raw[1] / j["price"] - 1)
    out["beat_flat"] = abs(out["vs_target"]) < out["flat_err"]
    ct = j.get("consensus_target")
    if ct:
        out["consensus_target"] = float(ct)
        out["vs_consensus"] = raw[1] / float(ct) - 1
        out["beat_consensus"] = abs(out["vs_target"]) < abs(out["vs_consensus"])
    if j.get("bear") is not None and j.get("bull") is not None:
        out["in_band"] = j["bear"] <= raw[1] <= j["bull"]
    probs = [j.get(k) for k in ("p_bear", "p_base", "p_bull")]
    vals = [j.get("bear"), j.get("base"), j.get("bull")]
    if final and all(p is not None for p in probs) and all(v is not None for v in vals):
        nearest = int(np.argmin([abs(raw[1] - v) for v in vals]))
        out["scenario_hit"] = ["bear", "base", "bull"][nearest]
        out["brier"] = float(sum((p - (1.0 if i == nearest else 0.0)) ** 2 for i, p in enumerate(probs)))
    mine = [k for k in kills if k["code"] == code and analyst_of(k) == analyst_of(j) and start <= pd.Timestamp(k["date"]) <= end]
    out["kill_checks"] = len(mine)
    out["kills_breached"] = sum(bool(k["breached"]) for k in mine)
    out["kills_acted"] = sum(bool(k["breached"]) and str(k.get("action", "")).lower() not in ("held", "none", "nothing", "ignored") for k in mine)
    out["status"] = "final" if final else "provisional"
    return out


def calibration(rows: list[dict] | None = None, prices: Prices | None = None, asof: pd.Timestamp | None = None) -> tuple[pd.DataFrame, dict]:
    rows = read_log() if rows is None else rows
    js = judgements(rows)
    kills = [r for r in rows if r["kind"] == "kill_check"]
    if not js:
        return pd.DataFrame(), {"judgements": 0}
    first = min(pd.Timestamp(j["date"]) for j in js)
    prices = prices or load_prices(start=first - pd.Timedelta(days=10))
    asof = asof or pd.Timestamp.now().normalize()
    table = pd.DataFrame([score(j, prices, asof, kills) for j in js])
    scored_all = table[table.get("status", pd.Series(dtype=str)).isin(["final", "provisional"])] if "status" in table else table.iloc[0:0]
    # the headline numbers are Oscar's: he is the one being measured; Claude's are under by_analyst
    scored = scored_all[scored_all["analyst"] == DEFAULT_ANALYST] if len(scored_all) else scored_all
    final = scored[scored["status"] == "final"] if len(scored) else scored

    def stats(t: pd.DataFrame) -> dict:
        if not len(t):
            return {"n": 0}
        d = {"n": int(len(t)), "direction_hit_rate": float(t["direction_hit"].mean()),
             "mean_abs_vs_target": float(t["vs_target"].abs().mean()), "mean_vs_target": float(t["vs_target"].mean()),
             "mean_tsr": float(t["tsr"].mean())}
        if "excess_osebx" in t and t["excess_osebx"].notna().any():
            d["mean_excess_osebx"] = float(t["excess_osebx"].mean())
        if "in_band" in t and t["in_band"].notna().any():
            d["in_band_rate"] = float(t["in_band"].dropna().astype(bool).mean())
        if "brier" in t and t["brier"].notna().any():
            d["mean_brier"] = float(t["brier"].mean())
        if "beat_flat" in t and t["beat_flat"].notna().any():
            d["beat_flat_rate"] = float(t["beat_flat"].dropna().astype(bool).mean())
        if "beat_consensus" in t and t["beat_consensus"].notna().any():
            bc = t["beat_consensus"].dropna()
            d["beat_consensus_rate"] = float(bc.astype(bool).mean())
            d["n_consensus"] = int(len(bc))
        return d

    by_analyst = {}
    for a in ANALYSTS:
        sa = scored_all[scored_all["analyst"] == a] if len(scored_all) else scored_all
        by_analyst[a] = {"judgements": sum(analyst_of(j) == a for j in js), "final": stats(sa[sa["status"] == "final"] if len(sa) else sa),
                         "all_scored": stats(sa)}
    mine = scored[scored["code"].isin(set(table.loc[table["analyst"] == "claude", "code"]))] if len(scored) else scored
    blind = mine[mine["saw_claude"] == False] if len(mine) and "saw_claude" in mine else mine.iloc[0:0]  # noqa: E712
    seen = mine[mine["saw_claude"] == True] if len(mine) and "saw_claude" in mine else mine.iloc[0:0]  # noqa: E712
    summary = {"judgements": len(js), "asof": f"{asof:%Y-%m-%d}", "final": stats(final), "all_scored": stats(scored),
               "by_analyst": by_analyst, "oscar_blind": stats(blind), "oscar_saw_claude": stats(seen),
               "kill_checks": len(kills), "kills_breached": sum(bool(k["breached"]) for k in kills),
               "kills_acted": sum(bool(k["breached"]) and str(k.get("action", "")).lower() not in ("held", "none", "nothing", "ignored") for k in kills),
               "log_head": verify().head if rows is None else None}
    return table, summary


def reliability(rows: list[dict] | None = None, table: pd.DataFrame | None = None, prices: Prices | None = None,
                asof: pd.Timestamp | None = None, edges=(0.0, 0.2, 0.4, 0.6, 0.8, 1.0001), analyst: str | None = DEFAULT_ANALYST) -> dict:
    """Stated scenario probabilities against what happened, for final calls: every (probability, happened) pair of
    bear/base/bull, bucketed by the stated probability. The Brier score is the mean squared gap; a perfectly
    calibrated forecaster has the realised share equal to the stated probability in every bucket."""
    rows = read_log() if rows is None else rows
    if table is None:
        table, _ = calibration(rows, prices=prices, asof=asof)
    by_seq = {j["seq"]: j for j in judgements(rows)}
    pairs = []
    pending = 0
    for _, r in table.iterrows():
        j = by_seq.get(r["seq"], {})
        if analyst is not None and analyst_of(j) != analyst:
            continue
        probs = [j.get(k) for k in ("p_bear", "p_base", "p_bull")]
        if any(p is None for p in probs):
            continue
        if r.get("status") != "final" or not isinstance(r.get("scenario_hit"), str):
            pending += 1
            continue
        for name, pr in zip(("bear", "base", "bull"), probs, strict=True):
            pairs.append({"seq": int(r["seq"]), "code": r["code"], "scenario": name, "p": float(pr), "happened": r["scenario_hit"] == name})
    buckets = []
    for lo, hi in zip(edges[:-1], edges[1:], strict=True):
        sel = [x for x in pairs if lo <= x["p"] < hi]
        if sel:
            buckets.append({"lo": lo, "hi": min(hi, 1.0), "n": len(sel), "stated": float(np.mean([x["p"] for x in sel])),
                            "realised": float(np.mean([x["happened"] for x in sel]))})
    brier = float(np.mean([(x["p"] - float(x["happened"])) ** 2 for x in pairs])) if pairs else None
    return {"pairs": pairs, "buckets": buckets, "pending_calls": pending, "final_calls": len({x["seq"] for x in pairs}),
            "brier_binary": brier}


def head_to_head(table: pd.DataFrame) -> dict:
    """Oscar against Claude on the companies both have a scored view on: per company, each analyst's newest scored
    view – how far the price is from its target, and whether its direction was right so far."""
    if not len(table) or "analyst" not in table or "status" not in table:
        return {"rows": [], "n": 0}
    t = table[table["status"].isin(["final", "provisional"])]
    both = set(t.loc[t["analyst"] == "oscar", "code"]) & set(t.loc[t["analyst"] == "claude", "code"])
    rows = []
    for code in sorted(both):
        o = t[(t["code"] == code) & (t["analyst"] == "oscar")].sort_values("seq").iloc[-1]
        c = t[(t["code"] == code) & (t["analyst"] == "claude")].sort_values("seq").iloc[-1]
        rows.append({"code": code, "oscar": {k: o.get(k) for k in ("rating", "target", "date", "vs_target", "direction_hit", "status")},
                     "claude": {k: c.get(k) for k in ("rating", "target", "date", "vs_target", "direction_hit", "status")},
                     "closer": "oscar" if abs(o["vs_target"]) < abs(c["vs_target"]) else "claude" if abs(c["vs_target"]) < abs(o["vs_target"]) else "tie",
                     "agree": o["rating"] == c["rating"]})
    n = len(rows)
    return {"rows": rows, "n": n, "oscar_closer": sum(r["closer"] == "oscar" for r in rows), "claude_closer": sum(r["closer"] == "claude" for r in rows),
            "agree": sum(r["agree"] for r in rows)}


def fingerprint(views: list[dict] | None = None) -> dict:
    """Template marks across the open views (one dict per company with ``code``; default: the newest logged view per
    company): the same target, the same scenario probabilities, or the same bull/bear spread around the target in two
    or more companies. Two companies at different prices with the same target, or the same 20/55/25, say more about
    the spreadsheet than about the companies (D30)."""
    views = [v for v in (list(latest_by_code().values()) if views is None else views) if v.get("target")]
    marks = []

    def group(label, key):
        seen: dict = {}
        for v in views:
            k = key(v)
            if k is None:
                continue
            seen.setdefault(k, []).append(v["code"])
        for k, codes in seen.items():
            if len(set(codes)) >= 2:
                marks.append({"what": label(k), "codes": sorted(set(codes)), "n": len(set(codes))})

    group(lambda k: f"target {k:g}", lambda v: float(v["target"]))
    group(lambda k: f"probabilities {k[0]:.0%}/{k[1]:.0%}/{k[2]:.0%} (bear/base/bull)",
          lambda v: None if any(v.get(x) is None for x in ("p_bear", "p_base", "p_bull")) else tuple(round(float(v[x]), 3) for x in ("p_bear", "p_base", "p_bull")))
    group(lambda k: f"bull/target {k[0]:.2f} and bear/target {k[1]:.2f}",
          lambda v: None if not (v.get("bull") and v.get("bear")) else (round(float(v["bull"]) / float(v["target"]), 2), round(float(v["bear"]) / float(v["target"]), 2)))
    return {"views": len(views), "marks": marks}


def _p(v, d=1, sign=True):
    if v is None or (isinstance(v, float) and v != v):
        return "–"
    return f"{v * 100:{'+' if sign else ''}.{d}f}%"


def report_markdown(table: pd.DataFrame, summary: dict, check: Verification | None = None) -> str:
    out = [f"# Calibration report – {summary.get('asof', '')}", ""]
    if check is not None:
        out.append(f"Log: {check.rows} rows, chain {'verifies' if check.ok else 'BROKEN: ' + '; '.join(check.problems[:3])}, head `{check.head[:16]}`")
        out.append("")
    if not summary.get("judgements"):
        return "\n".join(out + ["No judgements logged yet: `oq book sync` logs the research book."]) + "\n"
    for label, key in (("Final (horizon reached)", "final"), ("All scored, incl. provisional", "all_scored")):
        s = summary[key]
        out.append(f"## {label}: {s['n']} calls")
        if s["n"]:
            out.append(f"- Direction right (vs OSEBX): {_p(s['direction_hit_rate'], 0, False)}")
            out.append(f"- Price vs target at scoring: mean {_p(s['mean_vs_target'])}, mean absolute {_p(s['mean_abs_vs_target'], 1, False)}")
            out.append(f"- Mean total return {_p(s['mean_tsr'])}" + (f", excess vs OSEBX {_p(s['mean_excess_osebx'])}" if "mean_excess_osebx" in s else ""))
            if "in_band_rate" in s:
                out.append(f"- Inside the bear-bull band: {_p(s['in_band_rate'], 0, False)}")
            if "mean_brier" in s:
                out.append(f"- Scenario Brier score (0 = perfect, 0.67 = uniform guess): {s['mean_brier']:.2f}")
        out.append("")
    out.append(f"## Kill criteria: {summary['kill_checks']} checks logged, {summary['kills_breached']} breached, {summary['kills_acted']} acted on")
    out.append("")
    out.append("## Every call")
    out.append("| # | Code | Date | Rating | Price | TP | Now | TSR | vs OSEBX | vs TP | In band | Status |")
    out.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for _, r in table.iterrows():
        out.append(f"| {r['seq']} | {r['code']} | {r['date']} | {r['rating']} | {r['price']:.2f} | {r['target']:g} | "
                   f"{r.get('price_now', float('nan')):.2f} | {_p(r.get('tsr'))} | {_p(r.get('excess_osebx'))} | {_p(r.get('vs_target'))} | "
                   f"{'' if pd.isna(r.get('in_band')) else ('yes' if r.get('in_band') else 'no')} | {r['status']} ({r['days']} d) |")
    out.append("")
    out.append("_Provisional rows are scored on the price so far; only final rows (12-month horizon reached) count as evidence. "
               "Direction for BUY/SELL is the sign of the excess return over OSEBX; HOLD is right within ±10 %._")
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------------------------------------ monthly routine
HEADS_FILE = "judgements-heads.txt"


def record_head(check: Verification, when: datetime | None = None) -> Path:
    """Append the log's head hash with a timestamp: a copy kept apart from the log, so a rewritten log shows."""
    p = home() / HEADS_FILE
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"{(when or datetime.now(UTC)).strftime('%Y-%m-%dT%H:%M:%SZ')} rows={check.rows} head={check.head}\n")
    return p


def record_restart(check: Verification, reason: str, when: datetime | None = None) -> Path:
    """Say in the heads file that the log was replaced on purpose, and why (D81). Nothing is removed: the heads from before
    stay in the file, and the data-health page shows every restart for as long as the file exists."""
    reason = " ".join(str(reason).split())
    if not reason:
        raise ValueError("a restart needs a reason")
    p = home() / HEADS_FILE
    with p.open("a", encoding="utf-8", newline="\n") as f:
        f.write(f"{(when or datetime.now(UTC)).strftime('%Y-%m-%dT%H:%M:%SZ')} restart rows={check.rows} head={check.head} reason={reason}\n")
    return p


def _heads() -> list[dict]:
    p = home() / HEADS_FILE
    out = []
    for line in p.read_text(encoding="utf-8").splitlines() if p.exists() else []:
        if not line.strip():
            continue
        body, _, reason = line.partition(" reason=")
        stamp, *rest = body.split()
        parts = dict(x.split("=", 1) for x in rest if "=" in x)
        out.append({"at": stamp, "restart": "restart" in rest, "rows": int(parts["rows"]), "head": parts["head"], "reason": reason})
    return out


def restarts() -> list[dict]:
    return [h for h in _heads() if h["restart"]]


def heads_consistent(check: Verification) -> list[str]:
    """Every recorded head must still be the hash of the row it pointed at (the log only grows). Heads from before the
    last recorded restart belong to another file and are not compared; the restart itself is."""
    heads, rows = _heads(), read_log()
    last = max((i for i, h in enumerate(heads) if h["restart"]), default=0)
    return [f"recorded head at row {h['rows']} ({h['at']}) no longer matches the log" for h in heads[last:]
            if h["rows"] and (h["rows"] > len(rows) or rows[h["rows"] - 1].get("hash") != h["head"])]


def monthly_markdown(book: list[dict], prices: Prices, table: pd.DataFrame, summary: dict, check: Verification,
                     head_problems: list[str], today: pd.Timestamp) -> str:
    out = [f"# Monthly routine – {today:%B %Y}", "",
           f"Judgement log: {check.rows} rows, chain {'verifies' if check.ok else 'BROKEN'}; recorded heads "
           f"{'consistent' if not head_problems else 'INCONSISTENT: ' + '; '.join(head_problems)}.", ""]
    out.append("## Status of every case in the research book")
    out.append("| Code | Rating | TP | Price | to TP | to bear | to bull | Since call | Next event | Kill checks logged |")
    out.append("|---|---|---|---|---|---|---|---|---|---|")
    latest = latest_by_code()
    kills = [r for r in read_log() if r["kind"] == "kill_check"]
    for e in book:
        code = e["code"]
        got = prices.price_on(prices.raw, code, today) or prices.price_on(prices.adjusted, code, today)
        if not got:
            out.append(f"| {code} | {e.get('rating', '')} | {e.get('target', '')} | – | – | – | – | – | – | – |")
            continue
        px = got[1]
        j = latest.get(code)
        since = px / j["price"] - 1 if j else None
        upcoming = [ev for ev in e.get("events", []) if pd.Timestamp(ev["date"]) >= today]
        nxt = f"{pd.Timestamp(upcoming[0]['date']):%d %b} {upcoming[0]['what'][:40]}" if upcoming else "–"
        k = sum(1 for r in kills if r["code"] == code)
        tp, bear, bull = e.get("target"), e.get("bear"), e.get("bull")
        out.append(f"| {code} | {e.get('rating', '')} | {tp} | {px:.2f} | {_p(tp / px - 1) if tp else '–'} | "
                   f"{_p(bear / px - 1) if bear else '–'} | {_p(bull / px - 1) if bull else '–'} | {_p(since)} | {nxt} | {k} |")
    out.append("")
    out.append("## Kill criteria to check this month")
    for e in book:
        due = [ev for ev in e.get("events", []) if today - pd.Timedelta(days=31) <= pd.Timestamp(ev["date"]) <= today]
        if due:
            out.append(f"- **{e['code']}** had {', '.join(ev['what'][:50] for ev in due)}: check each criterion and log it with "
                       f"`oq book kill` (breached or intact, and what you did):")
            out += [f"  - {k}" for k in e.get("kill", [])]
    if out[-1] == "## Kill criteria to check this month":
        out.append("- no report fell in the last month")
    out.append("")
    out.append(report_markdown(table, summary, None).split("\n", 2)[2])
    return "\n".join(out) + "\n"
