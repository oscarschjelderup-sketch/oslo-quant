"""The command line: ``oq record``, ``oq status``, ``oq check``, ``oq doctor``, ``oq lab``, ``oq check-factor``, ``oq query``, ``oq targets``, ``oq backtest``, ``oq live``, ``oq intraday``, ``oq goats``, ``oq store``, ``oq session``, ``oq ui``."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pandas as pd
import typer
from rich.console import Console
from rich.table import Table


def _keep_output_when_there_is_no_console() -> None:
    """Started by a scheduler through pythonw there is nowhere to print. Keep what would have been printed in a log."""
    if sys.stdout is not None:
        return
    from pathlib import Path

    from osloquant.env import data_path, oq_env

    data_path()
    log = Path(oq_env["log_path"]) / f"headless-{pd.Timestamp.now():%Y-%m}.log"
    sys.stdout = sys.stderr = log.open("a", encoding="utf-8", buffering=1)
    print(f"=== {pd.Timestamp.now():%Y-%m-%d %H:%M:%S} {' '.join(sys.argv[1:])} ===")


_keep_output_when_there_is_no_console()

app = typer.Typer(
    add_completion=False, help="oslo-quant: record data, select targets and backtest strategies on Oslo Børs."
)
console = Console()


def _setup(verbose: bool = False) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(message)s")
    import osloquant.domain  # noqa: F401
    import osloquant.factors  # noqa: F401
    import osloquant.trader  # noqa: F401


def _codes(value: str | None) -> list[str] | None:
    return [c.strip().upper().removesuffix(".OL") for c in value.split(",") if c.strip()] if value else None


def _pct(value, digits: int = 1) -> str:
    return "–" if value is None or value != value else f"{100 * value:+.{digits}f} %"


@app.command()
def record(
    codes: str = typer.Option(None, help="Comma-separated stock codes, e.g. EQNR,DNB. All stocks when omitted."),
    finance: bool = typer.Option(
        False, "--finance", help="Also record financial statements and ratios (slow: six requests per stock)."
    ),
    raw: bool = typer.Option(False, "--raw", help="Also record unadjusted bars."),
    force: bool = typer.Option(False, "--force", help="Download everything again instead of only what is missing."),
    closed_only: bool = typer.Option(
        False, "--closed-only", help="Leave out today's bar until Oslo Børs has closed (16:45 Oslo time): a run in the "
        "morning or the day must not store half a session as a close."
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Record the entity lists and daily bars from Yahoo. Run it again any time: only what is missing is fetched."""
    _setup(verbose)
    from osloquant.domain import (
        BalanceSheet,
        CashFlowStatement,
        Currency,
        Currency1dKdata,
        FinanceFactor,
        Future,
        Future1dKdata,
        IncomeStatement,
        Index,
        Index1dKdata,
        Stock,
        Stock1dAdjKdata,
        Stock1dKdata,
        StockAction,
    )
    from osloquant.recorders.yahoo import client

    client.clear_history_cache()
    from osloquant.dashboard import sources

    client.CLOSED_ONLY = sources.closed_session(sources.oslo_now()) if closed_only else None
    if closed_only:
        console.print(f"closed sessions only: bars to {client.CLOSED_ONLY:%Y-%m-%d}")
    stock_codes = _codes(codes)
    steps = [(schema, {}) for schema in (Stock, Index, Future, Currency)]
    # the actions ask for the longest stretch, so they go first and the bar tables reuse the same download
    steps.append((StockAction, {"codes": stock_codes, "force_update": force}))
    steps.append((Stock1dAdjKdata, {"codes": stock_codes, "force_update": force}))
    if raw:
        steps.append((Stock1dKdata, {"codes": stock_codes, "force_update": force}))
    steps += [(schema, {"force_update": force}) for schema in (Index1dKdata, Future1dKdata, Currency1dKdata)]
    if finance:
        steps += [
            (schema, {"codes": stock_codes, "force_update": force})
            for schema in (IncomeStatement, BalanceSheet, CashFlowStatement, FinanceFactor)
        ]

    import time

    for schema, kwargs in steps:
        key, t0 = sources.TABLE_KEY.get(schema.__name__), time.monotonic()
        try:
            with console.status(f"Recording {schema.__name__} ..."):
                summary = schema.record_data(provider="yahoo", **kwargs)
        except Exception as e:
            client.CLOSED_ONLY = None
            if key:
                sources.record_run(key, False, f"{type(e).__name__}: {e}", time.monotonic() - t0)
            raise
        if key:        # what happened goes in the dashboard's run log, so a failed evening shows on the front page
            failed = ", ".join(f"{k}: {v}"[:80] for k, v in list(summary.failed.items())[:3])
            sources.record_run(key, not summary.failed, f"{len(summary.failed)} feilet ({failed})" if summary.failed else None,
                               time.monotonic() - t0, summary.rows)
        console.print(f"[green]ok[/green] {summary}" if not summary.failed else f"[yellow]partly[/yellow] {summary}")
    if closed_only and not stock_codes:
        _confirm_closed_session(client.CLOSED_ONLY, [s for s, _ in steps if s.__name__ in ("Stock1dAdjKdata", "Stock1dKdata")], force)
    client.CLOSED_ONLY = None
    sources.clear_cache()


#: a run counts as short of the closed session when more than this share of the traded stocks lack its bar
MISSING_SHARE = 0.2


def _missing_closed_session(session) -> tuple[list[str], int]:
    """The stocks traded in the last ten days whose newest stored bar is older than ``session``, and how many were traded."""
    import pandas as pd

    from osloquant.domain import Stock1dAdjKdata

    df = Stock1dAdjKdata.query_data(start_timestamp=session - pd.Timedelta(days=10), columns=["code", "timestamp"])
    if df is None or df.empty:
        return [], 0
    last = pd.to_datetime(df["timestamp"]).dt.normalize().groupby(df["code"]).max()
    return sorted(last.index[last < session]), len(last)


def _confirm_closed_session(session, schemas, force: bool, wait: float | None = None) -> bool:
    """Did the bar of the newest closed session arrive? On 27 Nov 2026 a run three minutes after the open stored no
    bar for the day before for any stock, and the desk and the digest read a close two days old without the record
    step saying anything (D74). Yahoo sometimes lags: wait, fetch the bars once more, and if the session is still
    missing say so here and in the run log, so the data-health page and the front page show it."""
    import os
    import time

    from osloquant.dashboard import sources
    from osloquant.recorders.yahoo import client

    missing, traded = _missing_closed_session(session)
    if not traded or len(missing) <= MISSING_SHARE * traded:
        return True
    wait = float(os.environ.get("OSLOQUANT_RETRY_SECONDS", "240")) if wait is None else wait
    console.print(f"[yellow]the store has no bar for {session:%Y-%m-%d} for {len(missing)} of {traded} stocks: "
                  f"trying again in {wait:.0f} seconds[/yellow]")
    time.sleep(wait)
    client.clear_history_cache()
    for schema in schemas:
        summary = schema.record_data(provider="yahoo", force_update=force)
        console.print(f"[green]ok[/green] {summary} (second try)")
    missing, traded = _missing_closed_session(session)
    if not traded or len(missing) <= MISSING_SHARE * traded:
        console.print(f"the bar for {session:%Y-%m-%d} arrived on the second try")
        return True
    text = f"sluttkurs for {session:%Y-%m-%d} mangler for {len(missing)} av {traded} aksjer etter to forsøk"
    console.print(f"[red]WARNING: no bar for {session:%Y-%m-%d} for {len(missing)} of {traded} stocks after two tries – "
                  f"the desk and the digest will read an older close[/red]")
    sources.record_run("prices_adj", False, text)
    return False


@app.command()
def status() -> None:
    """What is stored: rows, entities and date range per schema."""
    _setup()
    from osloquant.contract import context
    from osloquant.contract.drawer import coverage_table
    from osloquant.env import data_path

    table = Table(title=f"Store: {data_path()}")
    for column in ("Schema", "Provider", "Rows", "Entities", "First", "Last"):
        table.add_column(column, justify="right" if column in ("Rows", "Entities") else "left")
    for r in coverage_table(context.schemas).to_dict("records"):
        first, last = (
            pd.Timestamp(v).strftime("%Y-%m-%d") if v is not None and not pd.isna(v) else "–"
            for v in (r["first"], r["last"])
        )
        table.add_row(r["schema"], r["provider"], f"{r['rows']:,}", f"{r['entities']:,}", first, last)
    console.print(table)


@app.command()
def check(
    threshold: float = typer.Option(
        0.4, help="Flag a bar whose close-to-close move, opening gap or open-to-close move exceeds this."
    ),
) -> None:
    """List the extreme bars in the adjusted stock prices, so a vendor error can be told from a real crash.

    A real one stays. A vendor error goes into resources/data_exceptions.yaml with its reason.
    """
    _setup()
    from osloquant.domain import Stock1dAdjKdata

    df = Stock1dAdjKdata.query_data(columns=["code", "timestamp", "open", "close", "volume", "change_pct"])
    if df.empty:
        console.print("No bars are stored. Run: oq record")
        raise typer.Exit(1)
    df["gap"] = df["open"] / df.groupby("code")["close"].shift(1) - 1
    df["intraday"] = df["close"] / df["open"] - 1
    extreme = df[(df[["change_pct", "gap", "intraday"]].abs() > threshold).any(axis=1)]

    table = Table(title=f"{len(extreme)} bars of {len(df):,} move more than {threshold:.0%}")
    for column in ("Code", "Date", "Close to close", "Opening gap", "Open to close", "Volume"):
        table.add_column(column, justify="left" if column in ("Code", "Date") else "right")
    for r in extreme.itertuples():
        table.add_row(
            r.code, f"{r.timestamp:%Y-%m-%d}", _pct(r.change_pct), _pct(r.gap), _pct(r.intraday), f"{r.volume:,.0f}"
        )
    console.print(table)


@app.command()
def query(
    schema: str = typer.Argument(..., help="Schema name, e.g. Stock1dAdjKdata or FinanceFactor."),
    code: str = typer.Option(None, help="One code, e.g. EQNR."),
    start: str = typer.Option(None, help="First date, YYYY-MM-DD."),
    limit: int = typer.Option(10, help="Number of rows; the newest are shown."),
) -> None:
    """Print the newest rows of a schema."""
    _setup()
    from osloquant.contract import context

    data_schema = context.schema_by_name(schema)
    df = data_schema.query_data(
        code=code.upper() if code else None, start_timestamp=start, order=data_schema.timestamp.desc(), limit=limit
    )
    with pd.option_context("display.width", 250, "display.max_columns", 40):
        console.print(df.iloc[::-1].drop(columns=["id"], errors="ignore").to_string(index=False))


@app.command()
def targets(
    factor: str = typer.Argument(
        "MomentumFactor",
        help="Factor class name, e.g. CrossMaFactor, AboveMaFactor, GoldCrossFactor, MomentumFactor, GoodCompanyFactor.",
    ),
    date: str = typer.Option(None, help="As of this date; the newest stored bar when omitted."),
) -> None:
    """The stocks a factor selects on a given day."""
    _setup()
    from osloquant.contract import TargetType, context
    from osloquant.contract.api import get_coverage
    from osloquant.domain import Stock, Stock1dAdjKdata

    if factor not in context.factor_cls_registry:
        raise typer.BadParameter(f"unknown factor; known: {', '.join(sorted(context.factor_cls_registry))}")
    as_of = pd.Timestamp(date) if date else get_coverage(Stock1dAdjKdata)["last"]
    if as_of is None:
        console.print("No bars are stored. Run: oq record")
        raise typer.Exit(1)
    instance = context.factor_cls_registry[factor](start_timestamp=as_of - pd.DateOffset(years=3), end_timestamp=as_of)
    selected = instance.get_targets(as_of, TargetType.positive)
    scores = instance.get_scores(as_of)
    names = Stock.query_data(columns=["entity_id", "code", "name", "sector"]).set_index("entity_id")

    table = Table(title=f"{factor}: {len(selected)} positive targets on {as_of:%Y-%m-%d}")
    for column in ("Code", "Company", "Sector", "Score"):
        table.add_column(column)
    for entity_id in sorted(selected, key=lambda e: -scores.get(e, 0.0)):
        row = names.loc[entity_id]
        table.add_row(
            row["code"], row["name"], row["sector"], f"{scores[entity_id]:.2f}" if entity_id in scores.index else ""
        )
    console.print(table)


@app.command()
def backtest(
    strategy: str = typer.Argument("momentum", help="One of: ma, macd, trend, momentum."),
    start: str = typer.Option("2015-01-01", help="First day."),
    end: str = typer.Option(None, help="Last day; today when omitted."),
    codes: str = typer.Option(None, help="Comma-separated stock codes; the whole universe when omitted."),
    positions: int = typer.Option(10, help="Number of equal slots the account is split in."),
    name: str = typer.Option(None, help="Name to store the run under; the strategy name when omitted."),
) -> None:
    """Run one of the sample strategies and store the result. Look at it with: oq ui"""
    _setup()
    from osloquant.samples import SAMPLE_TRADERS

    if strategy not in SAMPLE_TRADERS:
        raise typer.BadParameter(f"unknown strategy; known: {', '.join(SAMPLE_TRADERS)}")
    with console.status(f"Running {strategy} ..."):
        trader = SAMPLE_TRADERS[strategy](
            codes=_codes(codes),
            start_timestamp=start,
            end_timestamp=end or pd.Timestamp.now().normalize(),
            max_positions=positions,
            trader_name=name or strategy,
        ).run()
    print_stats(trader.stats())


def print_stats(stats: dict) -> None:
    table = Table(title=f"{stats['trader_name']}: {stats['start']:%Y-%m-%d} to {stats['end']:%Y-%m-%d}")
    table.add_column("")
    table.add_column("Strategy", justify="right")
    has_benchmark = "benchmark_cagr" in stats
    has_universe = "universe_cagr" in stats
    if has_universe:
        table.add_column("All stocks, equal weight", justify="right")
    if has_benchmark:
        table.add_column(stats["benchmark"].split("_", 2)[2], justify="right")

    def row(label: str, own: str, whole: str = "", bench: str = "") -> None:
        table.add_row(label, own, *([whole] if has_universe else []), *([bench] if has_benchmark else []))

    row(
        "Total return",
        _pct(stats["total_return"]),
        _pct(stats.get("universe_total_return")),
        _pct(stats.get("benchmark_total_return")),
    )
    row("Return per year", _pct(stats["cagr"]), _pct(stats.get("universe_cagr")), _pct(stats.get("benchmark_cagr")))
    row(
        "Volatility",
        _pct(stats["volatility"]).lstrip("+"),
        _pct(stats.get("universe_volatility")).lstrip("+"),
        _pct(stats.get("benchmark_volatility")).lstrip("+"),
    )
    row("Sharpe", f"{stats['sharpe']:.2f}")
    row(
        "Largest drawdown",
        _pct(stats["max_drawdown"]),
        _pct(stats.get("universe_max_drawdown")),
        _pct(stats.get("benchmark_max_drawdown")),
    )
    row("Round trips", f"{stats['round_trips']}")
    row("Profitable round trips", _pct(stats["win_rate"]).lstrip("+"))
    row("Invested on average", _pct(stats["exposure"]).lstrip("+"))
    row("Turnover per year", f"{stats['turnover']:.1f}x")
    row("Costs paid", f"{stats['costs_paid']:,.0f}")
    console.print(table)
    if has_benchmark and stats["benchmark_from"] > stats["start"] + pd.Timedelta(days=10):
        console.print(
            f"The benchmark only has data from {stats['benchmark_from']:%Y-%m-%d}; over those days the strategy returned "
            f"{_pct(stats['same_days_cagr'])} a year."
        )
    console.print(
        "[dim]The stock list holds only companies listed today, which flatters every backtest. "
        "Compare with the equal-weight column, not only with the index.[/dim]"
    )


@app.command()
def traders() -> None:
    """The stored backtests, side by side."""
    _setup()
    from osloquant.trader.stats import get_trader_names, get_trader_stats

    names = get_trader_names()
    if not names:
        console.print("No backtest is stored yet. Run one with: oq backtest momentum")
        return
    table = Table(title="Stored backtests")
    for column in (
        "Trader",
        "From",
        "To",
        "Per year",
        "Volatility",
        "Sharpe",
        "Drawdown",
        "All stocks per year",
        "Index per year",
    ):
        table.add_column(column, justify="left" if column == "Trader" else "right")
    for trader_name in names:
        s = get_trader_stats(trader_name)
        table.add_row(
            trader_name, f"{s['start']:%Y-%m-%d}", f"{s['end']:%Y-%m-%d}", _pct(s["cagr"]), _pct(s["volatility"]).lstrip("+"),
            f"{s['sharpe']:.2f}", _pct(s["max_drawdown"]), _pct(s.get("universe_cagr")), _pct(s.get("benchmark_cagr")),
        )  # fmt: skip
    console.print(table)


@app.command()
def live(
    status_only: bool = typer.Option(
        False, "--status", help="Only show where the accounts stand; record and step nothing."
    ),
    no_record: bool = typer.Option(False, "--no-record", help="Step the accounts on the data already stored."),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Step the paper accounts forward to the last completed session. Meant to run every evening after the close.

    Orders decided on an earlier evening are filled at the session's open, the holdings are valued at its close,
    and tonight's decisions are written down to be filled at the next open. Running it twice changes nothing.
    """
    _setup(verbose)
    from osloquant.live import account_summary, live_account_names, load_config, run_live

    config = load_config()
    if config.created:
        console.print(f"Wrote the default accounts to {config.path}. Edit that file to change them.")
    if not status_only:
        with console.status("Recording today's data and stepping the accounts ..."):
            run = run_live(record=not no_record, config=config)
        _log_live_run(run)
        if run.record_error:
            console.print(
                f"[yellow]Recording failed ({run.record_error}); the accounts were stepped on stored data.[/yellow]"
            )
        for summary in run.recorded:
            if summary.failed:
                console.print(f"[yellow]partly[/yellow] {summary}")
        if run.session is None:
            console.print("No completed session in the store yet.")
            raise typer.Exit(1)
        for result in run.results:
            if result.outcome == "failed":
                console.print(f"[red]{result.name} failed:[/red] {result.error}")
            elif result.outcome == "up to date":
                console.print(f"{result.name}: already at {run.session:%Y-%m-%d}, nothing to do")
            else:
                days = ", ".join(f"{d:%Y-%m-%d}" for d in result.sessions)
                console.print(f"[green]{result.name}[/green] {result.outcome}: {days}")
                if len(result.sessions) > 1:
                    console.print(
                        "  [yellow]More than one session in one run: the fills of the earlier ones were decided late and do not count as forward.[/yellow]"
                    )

    names = live_account_names()
    if not names:
        console.print("No live account yet. Run: oq live")
        return
    for name in names:
        print_live_account(account_summary(name), active=name in {a.name for a in config.accounts})
    if not status_only and any(r.outcome == "failed" for r in run.results):
        raise typer.Exit(1)
    if not status_only and run.record_error:
        # tells a scheduler that the evening's data is still missing and the run is worth repeating
        raise typer.Exit(2)


def _log_live_run(run) -> None:
    """One line per run in logs/live.log, so that a job nobody watched can be checked afterwards."""
    from pathlib import Path

    from osloquant.env import oq_env

    outcomes = ", ".join(f"{r.name}={r.outcome}" + (f" ({len(r.sessions)})" if r.sessions else "") for r in run.results)
    session = f"{run.session:%Y-%m-%d}" if run.session is not None else "none"
    line = f"{run.wall_clock:%Y-%m-%d %H:%M}Z session={session} {outcomes}"
    if run.record_error:
        line += f" record_error={run.record_error}"
    with (Path(oq_env["log_path"]) / "live.log").open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def print_live_account(summary: dict, active: bool = True) -> None:
    title = f"{summary['name']} ({summary['strategy']}): {summary['start']:%Y-%m-%d} to {summary['last_session']:%Y-%m-%d}, {summary['sessions']} session{'' if summary['sessions'] == 1 else 's'}"
    if not active:
        title += "  [stopped: no longer in live.yaml]"
    table = Table(title=title)
    for column in (
        "Value",
        "Return",
        "All stocks, equal weight",
        "OSEBX",
        "Cash",
        "Costs paid",
        "Dividends",
        "Fills logged before the open",
    ):
        table.add_column(column, justify="right")
    table.add_row(
        f"{summary['value']:,.0f}", _pct(summary["total_return"]), _pct(summary["universe_return"]), _pct(summary["benchmark_return"]),
        f"{summary['cash']:,.0f}", f"{summary['costs_paid']:,.0f}", f"{summary['dividends_received']:,.0f}", f"{summary['forward_fills']} of {summary['fills']}",
    )  # fmt: skip
    console.print(table)

    if summary["holdings"]:
        holdings = Table(title="Holdings at the close")
        for column in ("Code", "Company", "Shares", "Bought at", "Close", "Value", "Since bought"):
            holdings.add_column(column, justify="left" if column in ("Code", "Company") else "right")
        for h in summary["holdings"]:
            holdings.add_row(
                h["code"],
                h["name"],
                f"{h['shares']:,.0f}",
                f"{h['average_price']:.2f}",
                f"{h['last_price']:.2f}",
                f"{h['value']:,.0f}",
                _pct(h["profit_rate"]),
            )
        console.print(holdings)
    if summary["pending"]:
        pending = Table(title="Decided, to be filled at the next open")
        for column in ("Side", "Code", "Company", "Decided on the close of"):
            pending.add_column(column)
        for o in summary["pending"]:
            pending.add_row(o["side"].capitalize(), o["code"], o["name"], f"{o['decided_on']:%Y-%m-%d}")
        console.print(pending)
    elif not summary["holdings"]:
        console.print("  No holdings and nothing decided.")


@app.command()
def doctor() -> None:
    """Check that everything that should be running is: data, accounts, the day's looks, the scheduled tasks.

    A job that silently does not run looks exactly like a quiet market. This tells the two apart.
    """
    _setup()
    from osloquant.health import FAIL, OK, run_checks

    marks = {"ok": "[green]ok[/green]", "warn": "[yellow]check[/yellow]", "fail": "[red]FAILED[/red]"}
    with console.status("Checking ..."):
        checks = run_checks()
    table = Table(title="oslo-quant health")
    for column in ("", "What", "Finding", "What to do"):
        table.add_column(column)
    for check in checks:
        table.add_row(marks[check.status], check.name, check.detail, check.hint or "")
    console.print(table)
    if all(c.status == OK for c in checks):
        console.print("Everything is running.")
    if any(c.status == FAIL for c in checks):
        raise typer.Exit(1)


goats_app = typer.Typer(
    add_completion=False,
    invoke_without_command=True,
    help="Trading Goats: three of the paper accounts as the document a page reads, the troll's log and the rewrite flow. Play money only.",
)
app.add_typer(goats_app, name="goats")


@goats_app.callback()
def goats(
    ctx: typer.Context,
    out: Path | None = typer.Option(None, help="Where to write the document. Default: <home>/goats.json."),
    split: Path | None = typer.Option(
        None,
        help="Also write one JSON file per page document under this directory (meta/state.json, goats/<id>.json, ...).",
    ),
    publish: bool = typer.Option(
        False,
        "--publish",
        help="Also push goats.json to the 'goats' branch of this repository's origin, where the GitHub Pages copy of the page reads it.",
    ),
    show: bool = typer.Option(False, "--show", help="Print where each goat stands."),
    quiet: bool = typer.Option(False, "--quiet", help="Print nothing unless something is wrong."),
) -> None:
    """Export the goats. Without a subcommand this writes the document; `oq goats troll` and `oq goats rewrite` are the troll's tools."""
    if ctx.invoked_subcommand is not None:
        return
    _setup()
    from osloquant.goats import export, load_config, publish_branch, write

    config = load_config()
    if config.created and not quiet:
        console.print(f"Wrote the default goats to {config.path}. Edit that file to follow other accounts.")
    doc = export(config)
    written = write(doc, out=out, split=split)
    for goat in doc["goats"]:
        if goat["missing"]:
            console.print(f"[yellow]{goat['name']}[/yellow] ({goat['account']}): {goat['status']['text']}")
        elif show:
            console.print(
                f"[green]{goat['name']}[/green] ({goat['account']}, {goat['kind']}): {goat['value']:,.0f} ({_pct(goat['pnl_pct'])}), {goat['status']['code']}: {goat['status']['text']}"
            )
    meta = doc["meta"]
    if not quiet:
        console.print(
            f"Market {meta['market']['label']}, {meta['goats']} goats, day {meta['day']}. Wrote {written[0]}"
            + (f" and {len(written) - 1} page documents under {split}" if split else "")
        )
    if publish:
        try:
            commit = publish_branch({"goats.json": written[0]})
        except Exception as e:  # a push that fails must not take the export down with it
            console.print(f"[red]Publishing to the goats branch failed:[/red] {e}")
            raise typer.Exit(2) from e
        if not quiet:
            console.print(f"Published goats.json to the goats branch ({commit[:10]}).")


@goats_app.command("troll")
def goats_troll(
    text: str | None = typer.Argument(None, help="What the troll says. Leave it out to read the log."),
    kind: str = typer.Option("verdict", help="intro, verdict, handsoff, rewrite or note."),
    goat: str | None = typer.Option(None, help="The goat the line is about (its id), if one."),
    last: int = typer.Option(10, help="How many lines to show when reading."),
) -> None:
    """Add a line to the troll's log (~/osloquant-home/troll.json), or read it."""
    _setup()
    from osloquant.goats import add_troll_entry, load_troll

    if text is None:
        entries = load_troll()["entries"][-last:]
        if not entries:
            console.print("The troll has not spoken yet.")
        for e in entries:
            console.print(f"{e['t']}  [{e['kind']}{' · ' + e['goat'] if e.get('goat') else ''}] {e['text']}")
        return
    try:
        entry = add_troll_entry(text, kind=kind, goat=goat)
    except (ValueError, LookupError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    console.print(f"The troll said ({entry['kind']}{' about ' + entry['goat'] if goat else ''}): {entry['text']}")


@goats_app.command("rewrite")
def goats_rewrite(
    goat: str = typer.Argument(..., help="The goat's id."),
    set_: list[str] = typer.Option(
        [],
        "--set",
        help="A setting to change on the new account, key=value; nested keys with dots (signal.lookback=40). Repeatable.",
    ),
    why: str = typer.Option(
        ..., "--why", help="The reason, in the troll's words. It goes into the config file and the log."
    ),
    name: str | None = typer.Option(None, help="The new account's name. Default: <goat>_v<n>."),
    force: bool = typer.Option(
        False, "--force", help="Rewrite even if the goat's account is younger than min_sessions_between_rewrites."
    ),
) -> None:
    """Give a goat new rules: a new account with the changed settings, staked with the old one's value. The old account keeps running in the herd."""
    _setup()
    from osloquant.goats import rewrite

    try:
        result = rewrite(goat, set_, why, name=name, force=force)
    except (ValueError, LookupError, PermissionError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1) from e
    console.print(
        f"[green]{result['goat']}[/green] now follows {result['new']} (staked with NOK {result['value']:,.0f} from {result['old']}); written to {result['file']}. Rewrites so far: {result['rewrites']}."
    )
    console.print(
        "The new account starts at the next look or the next evening run. The old one keeps running in the herd."
    )


store_app = typer.Typer(
    add_completion=False,
    help="The live store on the 'store' branch: the paper accounts' books, configuration and the troll's log, carried between machines.",
)
app.add_typer(store_app, name="store")


@store_app.command("pack")
def store_pack(out: Path = typer.Argument(..., help="Directory to write the packed store to.")) -> None:
    """Write the live store to a directory: the trader database cut down to the live accounts, the configs, the logs."""
    _setup()
    from osloquant.store import pack

    manifest = pack(out)
    console.print(
        f"Packed {len(manifest['accounts'])} accounts and {len(manifest['files'])} files to {out}: {', '.join(manifest['accounts']) or 'no accounts'}"
    )


@store_app.command("push")
def store_push(
    config_only: bool = typer.Option(
        False,
        "--config-only",
        help="Push only live.yaml, intraday.yaml, goats.yaml and troll.json: a laptop's changes, never its books.",
    ),
    books_only: bool = typer.Option(
        False,
        "--books-only",
        help="Push only the books and the job logs: what a runner owns. The branch keeps its configuration.",
    ),
) -> None:
    """Pack the store and put it on the 'store' branch of this repository's origin as one commit."""
    _setup()
    from osloquant.store import CONFIG_FILES, home, push

    only = [f for f in CONFIG_FILES if (home() / f).exists()] if config_only else None
    try:
        commit = push(only=only, books_only=books_only)
    except Exception as e:
        console.print(f"[red]Push failed:[/red] {e}")
        raise typer.Exit(2) from e
    console.print(
        f"Pushed {'the configuration' if config_only else 'the books' if books_only else 'the live store'} to the store branch ({commit[:10]})."
    )


@store_app.command("pull")
def store_pull(
    no_configs: bool = typer.Option(
        False, "--no-configs", help="Leave this home's live.yaml, intraday.yaml, goats.yaml and troll.json as they are."
    ),
) -> None:
    """Fetch the 'store' branch and merge the live accounts into this home. Backtests already here survive."""
    _setup()
    from osloquant.store import pull

    try:
        manifest = pull(configs=not no_configs)
    except Exception as e:
        console.print(f"[red]Pull failed:[/red] {e}")
        raise typer.Exit(2) from e
    if manifest is None:
        console.print(
            "[yellow]There is no store branch yet.[/yellow] Push one from the machine that holds the books: oq store push"
        )
        raise typer.Exit(1)
    console.print(
        f"Pulled {len(manifest.get('accounts', []))} accounts packed at {manifest.get('packed_at', '?')}: {', '.join(manifest.get('accounts', [])) or 'none'}"
    )


session_app = typer.Typer(
    add_completion=False,
    help="The trading day as a loop, for a runner that must not sleep: what to do next, and doing it.",
)
app.add_typer(session_app, name="session")


@session_app.command("next-tick")
def session_next_tick(
    evening_done: bool = typer.Option(False, "--evening-done", help="The evening step has been made in this run."),
    after: str | None = typer.Option(
        None,
        "--after",
        help="The scheduled time of the last look made, as next-tick printed it, so it is not made twice.",
    ),
) -> None:
    """Print what the loop does next, in how many seconds, and the look's time: 'tick 540 2026-10-20T10:46', 'evening 0 -' or 'done 0 -'."""
    from osloquant.session import market_now, plan

    feed_delay = pd.Timedelta(minutes=15)
    try:
        from osloquant.intraday.engine import config_path, load_config

        if config_path().exists():
            feed_delay = load_config().feed_delay
    except Exception:  # noqa: BLE001  - the default delay is fine for the plan
        pass
    last = pd.Timestamp(after) if after and after != "-" else None
    print(plan(market_now(), feed_delay=feed_delay, evening_done=evening_done, after=last))


@session_app.command("step")
def session_step(
    kind: str = typer.Argument(..., help="tick (one look) or evening (the evening job)."),
    no_publish: bool = typer.Option(False, "--no-publish", help="Do not publish the goats page."),
    no_push: bool = typer.Option(False, "--no-push", help="Do not push the store branch."),
) -> None:
    """Make one step of the day and push the goats page and the store afterwards."""
    _setup()
    from osloquant.session import step

    code = step(kind, publish=not no_publish, push=not no_push)
    if code:
        raise typer.Exit(code)


@app.command()
def lab(
    start: str = typer.Option("2001-01-01", help="First month to trade."),
    capital: float = typer.Option(
        100_000, help="The account's size in NOK: with a NOK 29 minimum per order, it decides what a trade costs."
    ),
    buffer: float = typer.Option(
        0.25, help="Leave a holding alone while it is within this share of its target weight."
    ),
    flat_cost: float = typer.Option(
        None, help="Instead of the account's costs, a plain cost per unit traded, e.g. 0.004."
    ),
    overnight: bool = typer.Option(True, help="Also split the returns into overnight and intraday."),
    sensitivity: bool = typer.Option(True, help="Also show the excess under other account sizes and costs."),
    odegaard: str = typer.Option(
        None, help="Path to Ødegaard's Norway_market_portfolios_monthly.csv: measures what the list of survivors adds."
    ),
) -> None:
    """Test the documented strategies against the equal-weight basket, with the tests that tell an edge from luck.

    The strategies and their settings are fixed in advance (see osloquant/research/lab.py), so nothing here is
    tuned to the data. An edge counts when it beats the basket of the same stocks after costs, when the bootstrap
    interval of that excess stays above zero, and when its deflated Sharpe ratio (which charges for every variant
    tried) is high.
    """
    _setup()
    from osloquant.research.lab import STRATEGIES, Costs, cost_sensitivity, overnight_split, run_lab, survivorship_gap

    costs = Costs.flat(flat_cost) if flat_cost is not None else Costs(capital=capital, buffer=buffer)
    with console.status("Running the strategies (about a minute) ..."):
        result = run_lab(start=start, cost=costs)
    console.print(
        f"[bold]The lab, {result.start:%Y-%m-%d} to {result.end:%Y-%m-%d}[/bold]: {result.stocks} stocks. Costs: {costs.describe()}."
    )
    table = Table()
    columns = ("Strategy", "Source", "Per year", "Before costs", "Over the basket", "95 % interval", "Years ahead", "Deflated Sharpe",
               "Largest drawdown", "Positions", "Turnover", "2001-08", "2009-16", "2017-")  # fmt: skip
    for column in columns:
        table.add_column(column, justify="left" if column in ("Strategy", "Source") else "right")
    for strategy in STRATEGIES:
        r = result.table.loc[strategy.name]
        if r["per_year"] <= -0.99:
            # the NOK 29 minimum on many small orders, paid out of a shrinking account, takes all of it
            table.add_row(
                strategy.name,
                strategy.source,
                "ruined",
                _pct(r["before_costs"]),
                "",
                "",
                "",
                "",
                "",
                f"{r['positions']:.0f}",
                f"{r['turnover']:.1f}x",
                "",
                "",
                "",
            )
            continue
        if strategy.name == "equal_weight":
            table.add_row(strategy.name, strategy.source, _pct(r["per_year"]), _pct(r["before_costs"]), "", "", "", "", _pct(r["max_drawdown"]),
                          f"{r['positions']:.0f}", f"{r['turnover']:.1f}x", "", "", "")  # fmt: skip
            continue
        table.add_row(
            strategy.name, strategy.source, _pct(r["per_year"]), _pct(r["before_costs"]), _pct(r["excess"]),
            f"{_pct(r['excess_low'])} to {_pct(r['excess_high'])}", f"{r['years_ahead']:.0%}", f"{r['dsr']:.2f}",
            _pct(r["max_drawdown"]), f"{r['positions']:.0f}", f"{r['turnover']:.1f}x", _pct(r["2001-2008"]), _pct(r["2009-2016"]), _pct(r["2017-"]),
        )  # fmt: skip
    console.print(table)
    o = result.overfitting
    console.print(
        f"Overfitting in the momentum family ({o['configurations']} settings, {o['splits']:,} splits): PBO {o['pbo']:.0%}; the in-sample best "
        f"kept {o['degradation']:.0%} of its Sharpe out of sample and lost money in {o['probability_of_loss']:.0%} of the splits. "
        f"Best over the whole period: {o['best_in_full_sample']} ({_pct(o['best_excess'])} a year over the basket)."
    )
    console.print(f"Trials charged for: {o['trials']} variants, worth {o['effective_trials']:.1f} independent ones.")
    if result.walk_forward:
        w = result.walk_forward
        picks = list(w["picks"].values())
        chosen = (
            f"it picked {picks[0]} every year"
            if not w["switches"]
            else f"{w['switches']} changes of setting, most often {max(set(picks), key=picks.count)}"
        )
        console.print(
            f"Re-tuning the momentum settings every January on the years before, from {w['from']:%Y}: {_pct(w['tuned_excess'])} a year over the basket "
            f"({chosen}), against {_pct(w['textbook_excess'])} for keeping the textbook 12-1 top fifth."
        )

    if sensitivity:
        with console.status("Running the strategies under other costs ..."):
            grid = cost_sensitivity(start=start)
        cost_table = Table(
            title="Excess a year over the basket, by what trading costs (the basket's own return in its row)"
        )
        cost_table.add_column("Strategy")
        for label in grid.columns:
            cost_table.add_column(label, justify="right")
        for name, row in grid.iterrows():
            cost_table.add_row(name, *["ruined" if v <= -0.99 else _pct(v) for v in row])
        console.print(cost_table)

    if odegaard:
        gap = survivorship_gap(odegaard, start=start)
        periods = ", ".join(f"{label} {_pct(value)}" for label, value in gap["periods"].items())
        console.print(
            f"Survivorship, {gap['from']} to {gap['to']}: our basket of today's stocks {_pct(gap['ours'])} a year, every stock listed at the time "
            f"(Ødegaard, equal weight) {_pct(gap['market_ew'])}: the list of survivors adds {_pct(gap['gap'])} a year ({periods}). "
            "It flatters every absolute return above; the comparisons with the basket share the same list."
        )

    if overnight:
        with console.status("Splitting the returns into overnight and intraday ..."):
            split = overnight_split()
        night = Table(title="Where the returns are earned, 2010 onwards, a year")
        for column in ("Stocks", "Close to open (overnight)", "Open to close (intraday)", "Total"):
            night.add_column(column, justify="left" if column == "Stocks" else "right")
        for group, row in split.iterrows():
            night.add_row(group, _pct(row["overnight"]), _pct(row["intraday"]), _pct(row["total"]))
        console.print(night)
    console.print(
        "[dim]Over the basket: the strategy's return a year minus that of the equal-weight basket of the same stocks. The interval is a block "
        "bootstrap of that excess. Deflated Sharpe: the probability that the excess is skill and not the luck of the best of the variants tried; "
        "0.95 or more is convincing. The stocks are today's survivors, and cash earns nothing.[/dim]"
    )


@app.command("check-factor")
def check_factor(
    factor: str = typer.Argument(
        ..., help="Factor class name, e.g. GoldCrossFactor, or package.module:ClassName for your own."
    ),
    codes: str = typer.Option(None, help="Comma-separated codes to check on; all stocks when omitted."),
    samples: int = typer.Option(6, help="How many dates to test for look-ahead."),
) -> None:
    """Does a factor look into the future, and does it depend on how much history it is given?

    After freqtrade's lookahead-analysis and recursive-analysis. The factor is computed on all the data and on
    the data up to each of a few dates; any difference in what it says about such a date is look-ahead. Then the
    newest date is computed with less and less history before it.
    """
    _setup()
    import importlib

    from osloquant.contract import context
    from osloquant.research.checks import lookahead_check, warmup_check

    if ":" in factor:
        module, _, name = factor.partition(":")
        factor_cls = getattr(importlib.import_module(module), name)
    elif factor in context.factor_cls_registry:
        factor_cls = context.factor_cls_registry[factor]
    else:
        raise typer.BadParameter(f"unknown factor; known: {', '.join(sorted(context.factor_cls_registry))}")
    from osloquant.contract.api import get_coverage
    from osloquant.domain import Stock1dAdjKdata

    settings = {"codes": _codes(codes)} if codes else {}
    # six years back from the newest stored bar, not from today: the check is about the data there is
    newest_bar = get_coverage(Stock1dAdjKdata)["last"]
    if newest_bar is None:
        console.print("No daily bars are stored. Run: oq record")
        raise typer.Exit(1)
    start = pd.Timestamp(newest_bar).normalize() - pd.DateOffset(years=6)

    with console.status("Looking for look-ahead ..."):
        found = lookahead_check(factor_cls, start=start, samples=samples, **settings)
    if found.empty:
        console.print(
            f"[green]No look-ahead[/green]: on {samples} dates, {factor} said the same with and without the days after."
        )
    else:
        console.print(
            f"[red]Look-ahead found[/red] on {found['date'].nunique()} of {samples} dates, in {', '.join(sorted(found['column'].unique()))}:"
        )
        console.print(found.head(10).to_string(index=False))

    with console.status("Checking the warm-up ..."):
        factor_df = factor_cls(start_timestamp=start, **settings).factor_df
        if factor_df.empty:
            console.print(
                f"{factor} has no value in the six years of bars before {pd.Timestamp(newest_bar):%Y-%m-%d}: nothing to check."
            )
            raise typer.Exit(1)
        newest = factor_df.index.get_level_values("timestamp").max()
        warm = warmup_check(factor_cls, newest, **settings)
    table = Table(title=f"{factor} on {newest:%Y-%m-%d}, with less history before it")
    for column in ("History", "Largest deviation", "In", "Not computable", "Verdicts changed"):
        table.add_column(column, justify="left" if column == "In" else "right")
    for r in warm.itertuples():
        table.add_row(
            f"{r.warmup_days} days",
            f"{r.largest_deviation:.2%}",
            r.column or "",
            f"{r.not_computable}",
            f"{r.verdicts_changed} of {r.entities}",
        )
    console.print(table)
    console.print(
        "[dim]The traders load 400 days before their start (pre_load_days). If a shorter history changes verdicts, give them more.[/dim]"
    )


intraday_app = typer.Typer(
    add_completion=False, help="Intraday paper accounts: signal rules on 15-minute bars. Play money only."
)
app.add_typer(intraday_app, name="intraday")


def _intraday_config():
    from osloquant.intraday import load_config

    config = load_config()
    if config.created:
        console.print(f"Wrote the default intraday accounts to {config.path}. Edit that file to change the rules.")
    return config


def _print_poll(result) -> None:
    from osloquant.intraday.engine import stock_names

    names = stock_names()
    code = lambda e: names.loc[e, "code"] if e in names.index else e.split("_", 2)[-1]  # noqa: E731
    lag = f", newest bar {result.feed_lag.total_seconds() / 60:.0f} min old" if result.feed_lag is not None else ""
    console.print(f"[bold]{result.now:%Y-%m-%d %H:%M}[/bold] Oslo{lag}")
    if result.record_error:
        console.print(f"  [yellow]quotes could not be fetched: {result.record_error}[/yellow]")
    for name, error in result.errors.items():
        console.print(f"  [red]{name} failed:[/red] {error}")
    for report in result.reports:
        console.print(f"  {report.name}: {report.value:,.0f}")
        for fill in report.fills:
            console.print(
                f"    [green]filled[/green] {fill['side']} {fill['shares']:,.0f} {code(fill['entity_id'])} at {fill['price']:.2f} ({fill['bar']:%H:%M} bar): {fill['reason']}"
            )
        for signal in report.signals:
            console.print(
                f"    signal {signal['code']} {code(signal['entity_id'])} at {signal['price']:.2f} ({signal['timestamp']:%H:%M} bar): {signal['reason']} -> {signal['outcome']}"
            )


def _log_intraday(result) -> None:
    from pathlib import Path

    from osloquant.env import oq_env

    parts = [f"{r.name}={r.value:.0f} fills={len(r.fills)} signals={len(r.signals)}" for r in result.reports]
    parts += [f"{name}=FAILED {error}" for name, error in result.errors.items()]
    line = f"{result.now:%Y-%m-%d %H:%M} " + ", ".join(parts)
    if result.feed_lag is not None:
        line += f" feed_lag={result.feed_lag.total_seconds() / 60:.0f}min"
    if result.record_error:
        line += f" record_error={result.record_error}"
    with (Path(oq_env["log_path"]) / "intraday.log").open("a", encoding="utf-8") as f:
        f.write(line + "\n")


@intraday_app.command("run")
def intraday_run(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    """Follow today's session: look every 15 minutes while Oslo is open, then stop. Meant to be started each morning.

    Started before the open it waits. Started in the middle of the day it looks at once and carries on.
    """
    _setup(verbose)
    from osloquant.intraday import run_session

    config = _intraday_config()
    if not config.accounts:
        console.print("No intraday accounts are configured.")
        raise typer.Exit(1)

    def on_poll(result) -> None:
        _print_poll(result)
        _log_intraday(result)

    console.print(
        f"Following {len(config.accounts)} intraday accounts until the close. Play money only. Ctrl+C stops it."
    )
    polls = run_session(config, on_poll=on_poll)
    console.print(f"Session over after {polls} looks." if polls else "The market is closed: nothing to follow today.")


@intraday_app.command("poll")
def intraday_poll(
    no_record: bool = typer.Option(False, "--no-record", help="Use the bars already stored."),
    if_open: bool = typer.Option(
        False,
        "--if-open",
        help="Do nothing outside Oslo's trading hours. For a scheduler that calls this every 15 minutes.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
) -> None:
    """Look at the market once, now: fill, value, raise signals, send orders. What `run` does every 15 minutes."""
    _setup(verbose)
    from osloquant.intraday import poll
    from osloquant.intraday.engine import market_now, worth_looking

    config = _intraday_config()
    if if_open and not worth_looking(market_now(), config.feed_delay):
        console.print("Oslo is closed: nothing to look at.")
        return
    result = poll(config, record=not no_record)
    _print_poll(result)
    _log_intraday(result)
    if result.errors:
        raise typer.Exit(1)


@intraday_app.command("status")
def intraday_status(
    signals: int = typer.Option(15, help="How many of the latest signals to list per account."),
) -> None:
    """Where the intraday accounts stand, and what their rules have said lately."""
    _setup()
    from osloquant.intraday import account_summary, intraday_account_names

    names = intraday_account_names()
    if not names:
        console.print("No intraday account yet. Start them with: oq intraday run")
        return
    for name in names:
        print_intraday_account(account_summary(name), signals)


def print_intraday_account(summary: dict, signals: int = 15) -> None:
    table = Table(
        title=f"{summary['name']} ({summary['strategy']}): since {summary['start']:%Y-%m-%d %H:%M}, last look {summary['last_poll']:%Y-%m-%d %H:%M}"
    )
    for column in ("Value", "Return", "OSEBX", "Cash", "Round trips", "Profitable", "Costs paid"):
        table.add_column(column, justify="right")
    table.add_row(
        f"{summary['value']:,.0f}", _pct(summary["total_return"]), _pct(summary["benchmark_return"]), f"{summary['cash']:,.0f}",
        f"{summary['round_trips']}", _pct(summary["win_rate"]).lstrip("+"), f"{summary['costs_paid']:,.0f}",
    )  # fmt: skip
    console.print(table)
    as_of = (
        f" (from the close of {summary['watchlist_as_of']:%Y-%m-%d})" if summary["watchlist_as_of"] is not None else ""
    )
    console.print(f"  Watchlist{as_of}: {', '.join(summary['watchlist']) or 'empty'}")
    coverage = summary["coverage"]
    if coverage["due"]:
        missed = f", {len(coverage['days_missed'])} whole days missed" if coverage["days_missed"] else ""
        console.print(
            f"  Looks made: {coverage['today_made']} of {coverage['today_due']} today, {coverage['share']:.0%} of all since the start{missed}"
        )
    for h in summary["holdings"]:
        console.print(
            f"  {'Short' if h.get('side') == 'short' else 'Holds'} {h['shares']:,.0f} {h['code']} at {h['average_price']:.2f}, now {h['last_price']:.2f} ({_pct(h['profit_rate'])})"
        )
    for o in summary["pending"]:
        console.print(f"  Ordered: {o['side']} {o['code']} ({o['signal']}: {o['reason']})")
    log = summary["signals"].tail(signals)
    if not log.empty:
        recent = Table(title=f"Latest {len(log)} signals")
        for column in ("Bar", "Signal", "Stock", "Price", "Why", "What was done"):
            recent.add_column(column, justify="right" if column == "Price" else "left")
        for r in log.itertuples():
            recent.add_row(f"{r.timestamp:%m-%d %H:%M}", r.code, r.stock, f"{r.price:.2f}", r.reason, r.outcome)
        console.print(recent)


@intraday_app.command("rules")
def intraday_rules() -> None:
    """The signal rules there are, with their settings."""
    import inspect

    from osloquant.intraday import RULES

    table = Table(title="Signal rules: use the code as `rule:` in intraday.yaml, or with `oq intraday replay --rule`")
    for column in ("Code", "Settings (default)", "What it does"):
        table.add_column(column)
    for code, rule in RULES.items():
        settings = ", ".join(
            f"{name}={p.default}" for name, p in inspect.signature(rule.__init__).parameters.items() if name != "self"
        )
        table.add_row(code, settings, " ".join((rule.__doc__ or "").split()))
    console.print(table)
    console.print(
        "Risk settings for any account: stop_loss, take_profit, trailing_stop (fractions), flat_at_close (true/false), cooldown_bars."
    )
    console.print(
        "Day trading: day_trade (true), exit_on_signal, entry_window, max_entries_per_stock_per_day, max_entries_per_day, "
        "min_relative_volume, min_range_to_cost, max_per_sector. See the comments at the top of intraday.yaml."
    )


def _parse_setting(text: str) -> tuple[str, float | int]:
    name, _, value = text.partition("=")
    if not value:
        raise typer.BadParameter(f"--param takes name=value, not {text!r}")
    number = float(value)
    return name.strip(), int(number) if number.is_integer() else number


@intraday_app.command("replay")
def intraday_replay(
    days: int = typer.Option(
        30, help="How many calendar days back to replay (Yahoo keeps about 58 days of 15-minute bars)."
    ),
    account: str = typer.Option(None, help="Only this account from intraday.yaml; all of them when omitted."),
    rule: str = typer.Option(
        None, help="Try this rule instead of the configured accounts, e.g. ma_cross. See `oq intraday rules`."
    ),
    param: list[str] = typer.Option(
        None, help="A setting of --rule as name=value; repeat for several, e.g. --param fast=10 --param slow=40."
    ),
    watchlist: str = typer.Option(
        "MomentumFactor", help="With --rule: a daily factor, 'all', or codes separated by commas."
    ),
    stop_loss: float = typer.Option(None, help="With --rule: e.g. 0.03."),
    take_profit: float = typer.Option(None, help="With --rule: e.g. 0.06."),
    trailing_stop: float = typer.Option(None, help="With --rule: e.g. 0.04."),
    cooldown: int = typer.Option(0, help="With --rule: bars to stay out of a stock after selling it."),
    positions: int = typer.Option(5, help="With --rule: the number of slots."),
    day_trade: bool = typer.Option(
        False,
        "--day-trade",
        help="With --rule: flat at the close, exits by the stops, entries 09:30-14:30, one a stock a day.",
    ),
    max_per_sector: int = typer.Option(None, help="With --rule: at most this many positions in one sector."),
    min_relative_volume: float = typer.Option(
        None, help="With --rule: the signal bar must trade this many times the usual volume."
    ),
    min_range_cost: float = typer.Option(
        None, help="With --rule: the stock's daily range must be at least this many round-trip costs."
    ),
    shorts: bool = typer.Option(
        False,
        "--shorts",
        help="With --rule: a bearish signal in a stock not held opens a short (needs --max-leverage above 1).",
    ),
    max_leverage: float = typer.Option(
        1.0,
        help="With --rule: gross exposure up to this many times equity; entries are sized by the signal's strength.",
    ),
    record: bool = typer.Option(True, help="Fetch the 15-minute history for every stock first."),
) -> None:
    """Run rules over the stored bars of the last weeks, with the delays of a live run. Stores nothing.

    Each account is played twice: with the real costs, and with free trading. The second number is the rule
    itself. If that is not clearly positive, no change to the costs or the stops will rescue it.

    This is a backtest with all of a backtest's weaknesses: a few weeks, one market, and every setting you try
    is one more chance to fit the past. Use it to see what a rule does, not what it will earn.
    """
    _setup()
    from dataclasses import replace

    from osloquant.domain import Index1dKdata, Stock15mKdata
    from osloquant.intraday import IntradayAccountConfig, replay
    from osloquant.intraday.engine import load_bars, market_now

    config = _intraday_config()
    if rule:
        spec = {"rule": rule, **dict(_parse_setting(p) for p in param or [])}
        codes = (
            watchlist if "," not in watchlist and not watchlist.isupper() else [c.strip() for c in watchlist.split(",")]
        )
        chosen = [
            IntradayAccountConfig(name="trial", signal=spec, watchlist=codes, stop_loss=stop_loss, take_profit=take_profit,
                                  trailing_stop=trailing_stop, cooldown_bars=cooldown, max_positions=positions, day_trade=day_trade,
                                  max_per_sector=max_per_sector, min_relative_volume=min_relative_volume, min_range_to_cost=min_range_cost,
                                  shorts=shorts, max_leverage=max_leverage)
        ]  # fmt: skip
    else:
        chosen = [a for a in config.accounts if account in (None, a.name)]
        if not chosen:
            raise typer.BadParameter(f"no account named {account!r} in {config.path}")
    if record:
        with console.status("Fetching 15-minute bars for every stock ..."):
            summary = Stock15mKdata.record_data()
        console.print(f"[green]ok[/green] {summary}" if not summary.failed else f"[yellow]partly[/yellow] {summary}")
    end = market_now()
    bars = load_bars(None, since=end.normalize() - pd.Timedelta(days=days + 12), until=end)
    if not bars:
        console.print("No 15-minute bars are stored.")
        raise typer.Exit(1)
    free = replace(config, commission_rate=0.0, commission_min=0.0, slippage=0.0)

    table = Table(title=f"Replay of the last {days} days. Play money, nothing stored.")
    for column in ("Account", "Rule", "Days", "Return", "Without the best trade", "With free trading", "OSEBX", "Round trips", "Profitable",
                   "Per round trip before costs", "Costs paid"):  # fmt: skip
        table.add_column(column, justify="left" if column in ("Account", "Rule") else "right")
    exits = Table(title="How the positions were closed")
    for column in ("Account", "Closed by", "Times", "Profitable", "Average result"):
        exits.add_column(column, justify="left" if column in ("Account", "Closed by") else "right")

    for cfg in chosen:
        with console.status(f"Replaying {cfg.name} ..."):
            result = replay(cfg, config, days=days, bars=bars, end=end)
            gross = replay(cfg, free, days=days, bars=bars, end=end)
        trades = (
            result.orders[result.orders["order_type"].isin(["order_long", "order_close_long"])]
            if not result.orders.empty
            else result.orders
        )
        sells = trades[trades["order_type"] == "order_close_long"] if not trades.empty else trades
        index = (
            Index1dKdata.query_data(
                code="OSEBX", start_timestamp=result.start, end_timestamp=result.end, columns=["timestamp", "close"]
            )
            if result.start is not None
            else pd.DataFrame()
        )
        benchmark = index["close"].iloc[-1] / index["close"].iloc[0] - 1 if len(index) > 1 else None
        style = " (day trade)" if cfg.flat_at_close and not cfg.exit_on_signal else ""
        # a result that rests on one trade is luck until shown otherwise
        best = sells["profit"].max() if len(sells) else 0.0
        without_best = (result.value - result.input_money - max(best, 0.0)) / result.input_money
        # what one round trip earned before any cost: the most a rule could pay per round trip and still break even
        gross_sells = (
            gross.orders[gross.orders["order_type"] == "order_close_long"] if not gross.orders.empty else gross.orders
        )
        table.add_row(
            result.name, result.rule + style, f"{result.days}", _pct(result.total_return), _pct(without_best), _pct(gross.total_return), _pct(benchmark),
            f"{len(sells)}", _pct((sells["profit"] > 0).mean() if len(sells) else None).lstrip("+"),
            _pct(gross_sells["profit_rate"].mean() if len(gross_sells) else None, 2), f"{trades['cost'].sum() if not trades.empty else 0:,.0f}",
        )  # fmt: skip
        if len(sells):
            by_exit = sells.assign(closed_by=sells["reason"].str.split().str[0]).groupby("closed_by")
            for closed_by, group in sorted(by_exit, key=lambda g: -len(g[1])):
                exits.add_row(
                    result.name,
                    closed_by,
                    f"{len(group)}",
                    _pct((group["profit"] > 0).mean()).lstrip("+"),
                    _pct(group["profit_rate"].mean()),
                )
    console.print(table)
    if exits.row_count:
        console.print(exits)
    console.print(
        '[dim]"With free trading" is the rule without commission and slippage. "Per round trip before costs" is what a round trip '
        "earned on average before costs: the rule loses money whenever a round trip costs more than that (about 0.5 % with Nordnet Mini). "
        "A few weeks of one market say little, and every variant you try is one more chance to fit the past.[/dim]"
    )


# ------------------------------------------------------------------------------------------------ signal watch
signals_app = typer.Typer(
    help="Signal watch: Investtech-style technical signals with their measured odds, and the research book.",
    no_args_is_help=True,
)
app.add_typer(signals_app, name="signals")


def _signals_table(alerts) -> None:
    from rich.table import Table

    if not alerts:
        console.print("no signals on the newest session")
        return
    t = Table(title=f"Signals – session {alerts[0].session}")
    for col in ("kind", "code", "name", "signal", "price", "detail", "odds 20/60d, hit"):
        t.add_column(col)
    for a in alerts:
        odds = "–" if a.exc20 is None else f"{a.exc20 * 100:+.1f}% / {a.exc60 * 100:+.1f}%, {a.hit20 * 100:.0f}%"
        colour = {"BUY": "green", "RISK": "red", "INFO": "cyan"}[a.kind]
        t.add_row(f"[{colour}]{a.kind}[/{colour}]", a.code, a.name, a.signal, f"{a.price:.2f}", a.detail, odds)
    console.print(t)


def _signals_panel(codes=None):
    import pandas as pd

    from osloquant import signals as sg

    return sg.load_panel(start=pd.Timestamp.now() - pd.Timedelta(days=600), codes=codes)


@signals_app.command("scan")
def signals_scan(
    asof: str = typer.Option(None, help="Session to scan, e.g. 2026-10-13. The newest when omitted."),
    codes: str = typer.Option(None, help="Comma-separated codes; the whole universe when omitted."),
    as_json: bool = typer.Option(False, "--json", help="Print the alerts as JSON."),
) -> None:
    """The technical signals that fired on the newest session, each with its measured odds."""
    _setup()
    import json
    from dataclasses import asdict

    from osloquant import signals as sg

    P = _signals_panel(_codes(codes))
    alerts = sg.scan(P, asof=asof, names=sg.stock_names())
    if as_json:
        console.print_json(json.dumps([asdict(a) for a in alerts]))
    else:
        _signals_table(alerts)


@signals_app.command("digest")
def signals_digest(
    notify: bool = typer.Option(False, "--notify", help="Show a Windows notification with the summary line."),
    show: bool = typer.Option(True, "--show/--quiet", help="Print the digest."),
    open_page: bool = typer.Option(False, "--open", help="Open the HTML page in the browser when the session is new."),
) -> None:
    """The research book against the newest prices plus today's alerts: written to ~/osloquant-home/signals/
    as Markdown, JSON and a self-contained HTML page."""
    _setup()
    from rich.markdown import Markdown

    from osloquant import signals as sg
    from osloquant.signals_page import render_html

    P = _signals_panel()
    if P["close"].empty:
        console.print("[red]no daily bars in the store: oq record first[/red]")
        raise typer.Exit(2)
    names = sg.stock_names()
    alerts = sg.scan(P, names=names)
    book = sg.load_book()
    text = sg.digest(P, alerts, book, names)
    session = alerts[0].session if alerts else f"{P['close'].index[-1]:%Y-%m-%d}"
    seen = sg.previous_session() == session
    try:
        # the dashboard's front page, with the signals of this session as "new"; the classic page if it fails
        from osloquant.dashboard.server import static_today_html

        before = P["close"].index[P["close"].index < pd.Timestamp(session)]
        page = static_today_html(last_seen=f"{before[-1]:%Y-%m-%d}" if len(before) else None)
    except Exception as e:  # noqa: BLE001 – the evening digest must be written whatever the dashboard does
        console.print(f"[yellow]dashboard page failed ({type(e).__name__}: {e}); writing the classic page[/yellow]")
        page = render_html(P, alerts, book, session, odds=sg.load_odds())
    md, js = sg.write_digest(text, alerts, session, page=page)
    if show:
        console.print(Markdown(text))
    console.print(f"written {md}, {js.name} and latest.html")
    if open_page and not seen:
        import webbrowser

        webbrowser.open((md.parent / "latest.html").as_uri())
    if notify:
        shown = sg.notify(f"Signal watch {session}", sg.summary_line(alerts, book, P))
        console.print("notification shown" if shown else "[yellow]notification not shown[/yellow]")


@signals_app.command("brackets")
def signals_brackets(
    write: bool = typer.Option(False, "--write", help="Add the outcomes to resources/signal_odds.yaml (next to the excess returns)."),
    frozen: bool = typer.Option(False, "--frozen", help="Measure on the frozen test prices, so the committed file reproduces in the tests."),
) -> None:
    """Every signal as a trade: target first, stop first or neither (2 x ATR, after the round trip), over the same
    period as the measured odds."""
    _setup()
    import yaml
    from rich.table import Table

    from osloquant import signals as sg
    from osloquant.dashboard import odds

    doc = yaml.safe_load(sg.odds_path().read_text(encoding="utf-8")) or {}
    start, end = str(doc.get("measured", {}).get("from", odds.START)), str(doc.get("measured", {}).get("to"))
    if frozen:
        from osloquant.dashboard import testdata

        P = {k: v.loc[start:] for k, v in testdata.load_panel().items()}
    else:
        P = sg.load_panel(start=start)
    rows = odds.signal_brackets(P, end=end if end != "None" else None)
    t = Table(title=f"Signal brackets {start} .. {end}: R = {odds.R_MULT:g} x ATR(20), round trip {odds.COST * 100:.1f} %")
    for col in ("signal", "kind", "events", "target 20d", "stop 20d", "neither 20d", "mean R 20d", "target 60d", "stop 60d", "mean R 60d"):
        t.add_column(col, justify="left" if col in ("signal", "kind") else "right")
    for name, r in rows.items():
        a, b = r["h20"], r["h60"]
        t.add_row(name, r["kind"], str(a["events"]), _pct(a["target"], 0), _pct(a["stop"], 0), _pct(a["neither"], 0), f"{a['mean_R']:+.2f}",
                  _pct(b["target"], 0), _pct(b["stop"], 0), f"{b['mean_R']:+.2f}")
    console.print(t)
    if write:
        odds.write_brackets(rows)
        console.print(f"written to {sg.odds_path()}")


@signals_app.command("score")
def signals_score(
    start: str = typer.Option("2010-01-01", help="First session of the measurement."),
    end: str | None = typer.Option(None, help="Last session of the measurement (default: the newest in the store)."),
    frozen: bool = typer.Option(False, "--frozen", help="Measure on the frozen test prices (oq freeze-testdata) instead of the store, "
                                                        "so the committed file reproduces in the tests."),
    write: bool = typer.Option(
        False, "--write", help="Update the odds file the alerts read (resources/signal_odds.yaml)."
    ),
    placebo_reps: int = typer.Option(200, "--placebo-reps", help="Two-way placebo frames per signal for the fourth grade check "
                                                                  "(0 = skip; about a minute per 100 on the full history)."),
) -> None:
    """Measure every signal on the store's history: events, forward excess returns, hit rates, clustered t, the
    two-way placebo band, and how the odds hold up in three sub-periods and on the stocks listed from the start."""
    _setup()
    from rich.table import Table

    from osloquant import signals as sg

    if frozen:
        from osloquant.dashboard import testdata

        P = {k: v.loc[start:] for k, v in testdata.load_panel().items()}
    else:
        P = sg.load_panel(start=start)
    if end:
        P = {k: v.loc[:end] for k, v in P.items()}
    table = sg.scorecard(P)
    placebo = sg.placebo_band(P, reps=placebo_reps) if placebo_reps else None
    robust = sg.robustness(P, placebo=placebo)
    t = Table(title=f"Signal scorecard {start} .. {P['close'].index[-1]:%Y-%m-%d}, {P['close'].shape[1]} stocks")
    labels = list(next(iter(robust.values()))["periods"]) if robust else []
    for col in ("signal", "kind", "events", "exc 20d", "95 %", "tc 20d", "grade", "exc 60d", "95 %", "tc 60d", "placebo 60d", *[f"60d {lab}" for lab in labels],
                "top stock", "grade"):
        t.add_column(col, justify="right" if col not in ("signal", "kind", "grade", "top stock") else "left")
    for name, row in table.iterrows():
        r = robust[name]
        pb = r.get("placebo60") or {}
        pbs = "not run" if not pb else "–" if pb.get("mean") is None else f"{pb['mean'] * 100:+.2f} [{pb['lo'] * 100:+.2f}, {pb['hi'] * 100:+.2f}] z {pb['z']:+.1f}"
        t.add_row(name, row["kind"], f"{row['events']:.0f}", _pct(row["exc20"], 2), f"[{row['lo20'] * 100:+.2f}, {row['hi20'] * 100:+.2f}]",
                  f"{row['tc20']:.1f}", r["grade20"], _pct(row["exc60"], 2), f"[{row['lo60'] * 100:+.2f}, {row['hi60'] * 100:+.2f}]", f"{row['tc60']:.1f}", pbs,
                  *[_pct(r["periods"][lab]["exc60"], 2) for lab in labels], f"{row['top60']} {row['topshare60'] * 100:.0f}%", r["grade60"])
    console.print(t)
    console.print(f"Round trip ~{sg.ROUND_TRIP_COST * 100:.1f} %: a 20-day signal pays only if raw 20d beats it. tc = two-way cluster-robust t "
                  "(time blocks x stock); 95 % = month-bootstrap interval; placebo = random days with the signal's stock and month mix; "
                  "grade A–D from sign in all periods, interval, no dominant stock, outside the placebo band. Survivors only.")
    if write:
        path = sg.write_odds(table, start, f"{P['close'].index[-1]:%Y-%m-%d}", P["close"].shape[1], robust=robust)
        console.print(f"odds written to {path}")


# ------------------------------------------------------------------------------------------------ data health
data_app = typer.Typer(help="What is stale, missing or doubtful in the data (the dashboard's Datahelse page).", no_args_is_help=True)
app.add_typer(data_app, name="data")


@data_app.command("audit")
def data_audit(since: str = typer.Option("2010-01-01", help="First ex-date to check.")) -> None:
    """Check every NewsWeb ex-dividend notice against Yahoo's adjustment factor and cache the result for the Datahelse
    page (one request per stock, about two minutes). Run it weekly, not on every refresh."""
    _setup()
    from osloquant import judgements as jg
    from osloquant.dashboard import datahealth as dh
    from osloquant.dashboard import feeds

    pr = jg.load_prices(start=pd.Timestamp(since))
    res = dh.dividend_audit(pr.adjusted, pr.raw, since=since, log=console.print)
    feeds.write(dh.AUDIT_FILE, res)
    console.print(f"{res['notices']} notices on {res['stocks']} stocks; {len(res['missed'])} not adjusted in Yahoo: "
                  + ", ".join(f"{k} {v * 100:.1f} pp" for k, v in list(res["missed_yield_by_code"].items())[:8]))
    if res["failed"]:
        console.print(f"[yellow]failed: {', '.join(res['failed'])}[/yellow]")


@data_app.command("check")
def data_check(
    only: str | None = typer.Option(None, "--only", help="dividends or statements (default: both)."),
    if_due: bool = typer.Option(False, "--if-due", help="Only what has not run whole in the last week: the evening task finishes what a stopped Sunday run left."),
) -> None:
    """Cross-check Yahoo against a second source and cache the result for the Datahelse page (D78): dividends against
    NewsWeb's ex-date notices (converted with Norges Bank's rate), annual statements against Brønnøysund. Only reports;
    the store is never changed. A failed check keeps its old cache. Run weekly by the Sunday task."""
    _setup()
    from osloquant.dashboard import crosscheck as ck
    from osloquant.dashboard import feeds

    which = ("dividends", "statements") if not only else (only.strip().lower(),)
    if not set(which) <= {"dividends", "statements"}:
        console.print("[red]--only takes dividends or statements[/red]")
        raise typer.Exit(2)
    if if_due:
        which = tuple(w for w in which if ck.due(w))
        if not which:
            console.print("checks: not due")
            return
    res = ck.run(which, log=console.print, missing_only=if_due)
    ov = ck.overview()
    for key, outcome in res.items():
        console.print(f"{key}: {outcome}")
    d, s = ov.get("dividends"), ov.get("statements")
    if "dividends" in res and d:
        fl = ck.dividend_flags(d)
        console.print(f"dividends: {len(d.get('items') or [])} checked since {d.get('since')}, {len(fl)} flagged")
        for r in fl:
            n, y = r.get("notice") or {}, r.get("yahoo") or {}
            console.print(f"  {r['code']} {', '.join(r['issues'])}: NewsWeb {n.get('currency') or ''} {n.get('amount') if n.get('amount') is not None else '-'} "
                          f"ex {n.get('ex_date') or '-'}; Yahoo NOK {y.get('amount', '-')} ex {y.get('date', '-')}"
                          + (f"; rate {r['rate']['value']:.4f} ({r['rate']['date']})" if r.get("rate") else "")
                          + (f"; diff {r['diff'] * 100:+.1f} %" if r.get("diff") is not None else ""))
    if "statements" in res and s:
        fl = ck.statement_flags(s)
        console.print(f"statements: {len(s.get('items') or [])} companies, {len(fl)} figures over 2 %")
        for r in fl:
            console.print(f"  {r['code']} {r['year']} {r['label']}: Yahoo {r['yahoo']:,.0f} vs Brreg {r['brreg']:,.0f} {r['currency']} ({r['diff'] * 100:+.1f} %)")
    if any(not v.startswith("ok") for v in res.values()):
        console.print(f"[yellow]a check failed; its old cache ({feeds.cache_dir()}) is kept[/yellow]")
        raise typer.Exit(1)


@data_app.command("health")
def data_health() -> None:
    """Print the data-health problems (the Datahelse page's warning box)."""
    _setup()
    from osloquant.dashboard import book
    from osloquant.dashboard import datahealth as dh
    from osloquant.dashboard import odds as od

    closes = od.long_closes()
    probs = dh.problems(dh.overview(closes, book.cases(), closes.index[-1] if len(closes) else None))
    for x in probs or ["no known problems"]:
        console.print(f"  {x}")


# ------------------------------------------------------------------------------------------------ consensus (D79)
consensus_app = typer.Typer(help="Analyst consensus: the companies' own pages (resources/consensus_sources.yaml) and Yahoo as the fallback (DECISIONS D79).",
                            no_args_is_help=True)
app.add_typer(consensus_app, name="consensus")


def _universe_codes() -> list[str]:
    from osloquant.recorders.yahoo.meta_recorder import load_universe

    return sorted(load_universe()["code"])


@consensus_app.command("refresh")
def consensus_refresh(
    codes: str | None = typer.Option(None, "--codes", help="Comma-separated codes (default: every registered company, the whole universe for Yahoo)."),
    force: bool = typer.Option(False, "--force", help="Fetch even when not due (at most weekly, every other day around a report)."),
    yahoo: bool = typer.Option(True, "--yahoo/--no-yahoo", help="Also Yahoo's estimates (one request per stock when due)."),
) -> None:
    """Fetch the consensus of every company that is due into the private cache; a failed fetch keeps the old one."""
    _setup()
    from osloquant.dashboard import consensus as cs

    wanted = _codes(codes)
    cs.refresh_companies(wanted, force=force, log=console.print)
    if yahoo:
        ys = cs.refresh_yahoo(wanted or _universe_codes(), force=force, log=console.print)
        n = sum(1 for d in (ys.get("companies") or {}).values() if d.get("lines"))
        console.print(f"  Yahoo: {n} stocks with estimates in the cache")


@consensus_app.command("list")
def consensus_list() -> None:
    """Every company in the universe: does it publish its own consensus, is it fetched, and the cached edition."""
    from osloquant.dashboard import consensus as cs

    for r in cs.coverage_rows():
        tail = (f"{r['edition'] or ''} ({r['date_text'] or 'uten dato'}), {r['lines']} linjer" if r["lines"] else (r["error"] or "")) if r["status"] == "fetch" else (r["why"] or "")
        console.print(f"  {r['code']:<6} {r['status']:<7} {r['format'] or '':<9} {tail}"[:200])


@consensus_app.command("show")
def consensus_show(code: str = typer.Argument(..., help="The stock code, e.g. AKRBP.")) -> None:
    """The cached consensus for one company: the company's own, Yahoo's and where they differ."""
    from osloquant.dashboard import consensus as cs

    v = cs.view(code.upper().removesuffix(".OL"))
    for which in ("company", "yahoo"):
        d = v[which]
        if not d:
            console.print(f"[yellow]{which}: none in the cache[/yellow]")
            continue
        console.print(f"[bold]{which}[/bold]: {d.get('source')} – {d.get('edition') or ''} {d.get('date_text') or ''}; analysts {d.get('analysts')}; fetched {d.get('fetched_at')}")
        for ln in d["lines"]:
            if ln.get("key"):
                console.print(f"  {ln['key']:<14} {ln['label'][:40]:<40} " + "  ".join(f"{p}: {val:,.2f}" for p, val in ln["values"].items()))
    for r in v["compare"]:
        console.print(f"  {'OVER 5 %' if r['over'] else 'ok':<8} {r['key']:<8} {r['period']:<8} company {r['company']:,.2f} yahoo {r['yahoo']:,.2f} ({r['diff'] * 100:+.1f} %)")


# ------------------------------------------------------------------------------------------------ reports
reports_app = typer.Typer(help="Quarterly reports: read a PDF with a company's spec before the real one arrives.", no_args_is_help=True)
app.add_typer(reports_app, name="reports")


@reports_app.command("dryrun")
def reports_dryrun(
    code: str = typer.Argument(..., help="Company code with a spec in ~/osloquant-home/reports.yaml"),
    pdf: Path = typer.Argument(..., help="A report PDF to read (e.g. last quarter's, downloaded by hand)"),
    period: str | None = typer.Option(None, help="Quarter the PDF covers, e.g. 2026Q2, to derive LTM metrics too"),
) -> None:
    """What the report reader finds in a PDF with the company's spec, what it misses, and candidate lines for the
    missing rows – so reports.yaml is right before the report that matters."""
    _setup()
    from osloquant.dashboard import reports

    spec = reports.specs().get(code.upper())
    if not spec:
        console.print(f"[red]no spec for {code.upper()} in {reports.spec_path()}[/red]")
        raise typer.Exit(1)
    y = q = None
    if period:
        y, q = int(period[:4]), int(period[-1])
    r = reports.dry_run(pdf, spec, y, q)
    console.print(f"{r['pdf']}: {r['pages']} pages; income-statement header: {r['income_statement_header'] or '[red]not found[/red]'}")
    for k, f in r["found"].items():
        console.print(f"  [green]found[/green] {k:<16} {f['value']:>10g}  p.{f['page']}  {f['checked']}")
    for k in r["missing"]:
        console.print(f"  [red]missing[/red] {k}")
        for c in r["candidates"].get(k, []):
            console.print(f"      {c}")
    for k, v in (r.get("metrics") or {}).items():
        console.print(f"  metric {k:<24} {v:.4f}")
    if r["missing"]:
        raise typer.Exit(2)


@reports_app.command("import")
def reports_import(
    dirs: list[Path] = typer.Argument(..., help="Equity Research Toolkit checkouts (examples/*/report/ is read) or report folders (a private case)."),
) -> None:
    """Copy every research report the Toolkit holds into the dashboard, so it opens on the stock page's Rapporter
    tab (DECISIONS D75). Drafts the build gate refused are marked «utkast». Adds files only."""
    _setup()
    from osloquant.dashboard import reportpdf as rpdf

    done = rpdf.import_toolkit(dirs)
    for d in done:
        gate = {True: "port ok", False: "port feilet", None: "port –"}[d["gate_ok"]]
        console.print(f"{d['code']:<6} {d['date']}  {d['kind']:<7} {gate:<11} {'estimater' if d['estimates'] else 'uten estimater'}  {d['from']}")
    console.print(f"{len(done)} rapport(er) til {rpdf.root()}" if done else "[yellow]ingen rapport funnet[/yellow]")


# ------------------------------------------------------------------------------------------------ insiders and shorts
insiders_app = typer.Typer(
    help="Primary-insider notifications (NewsWeb) and public short positions (Finanstilsynet): fetch and measure.",
    no_args_is_help=True,
)
app.add_typer(insiders_app, name="insiders")


@insiders_app.command("backfill")
def insiders_backfill(start_year: int = typer.Option(2010, help="First year to fetch.")) -> None:
    """Fetch every primary-insider notification for the 64 stocks since ``start_year`` into the private cache.
    Resumable; one request at a time with a pause (about 1.5 hours from scratch)."""
    _setup()
    from osloquant import signals as sg
    from osloquant.dashboard import insiders

    insiders.fetch(sorted(sg.stock_names()), start_year=start_year, log=console.print)


@insiders_app.command("study")
def insiders_study(
    write: bool = typer.Option(False, "--write", help="Write resources/insider_study.yaml (aggregate numbers only)."),
    end: str | None = typer.Option(None, help="Last session to use (default: the newest in the store)."),
    frozen: bool = typer.Option(False, "--frozen", help="Use the frozen test prices and insider cache, so the committed file reproduces in the tests."),
) -> None:
    """Did insider buys (and sells) on Oslo Børs since 2010 come before excess returns? Reclassifies the cached
    notifications with the current rules first."""
    _setup()
    import yaml
    from rich.table import Table

    from osloquant import signals as sg
    from osloquant.dashboard import insiders

    if frozen:
        from osloquant.dashboard import testdata

        doc = testdata.load_json("insiders")
        for it in doc["items"].values():
            it["side"], it["why"] = insiders.classify(it["title"], it.get("body", ""), it.get("issuer"))
        P = testdata.load_panel()
    else:
        doc = insiders.reclassify()
        P = sg.load_panel(start="2010-01-01")
    if end:
        P = {k: v.loc[:end] for k, v in P.items()}
    res = insiders.study(P, doc["items"].values())
    t = Table(title=f"Insider trades on Oslo Børs, excess return vs the 64 stocks (entry next open after publication), to {P['close'].index[-1]:%Y-%m-%d}")
    for col in ("side", "horizon", "events", "mean", "95 %", "t (2-way)", "median", "trimmed 5 %", "1 vote/stock", "top-2 share", "positive", "net of 0.5 %"):
        t.add_column(col, justify="left" if col == "side" else "right")
    for side, r in res.items():
        for h in insiders.STUDY_HORIZONS:
            x = r.get(f"h{h}") or {}
            if x.get("n"):
                ci = f"[{x['ci_lo'] * 100:+.2f}, {x['ci_hi'] * 100:+.2f}]" if x.get("ci_lo") is not None else "–"
                t.add_row(side, f"{h}d", str(x["n"]), _pct(x["mean_excess"], 2), ci, str(x["t_cluster"]), _pct(x["median_excess"], 2),
                          _pct(x["trimmed_5"], 2), _pct(x["mean_of_stock_means"], 2), _pct(x["top2_stocks_share"], 0), _pct(x["hit"], 0), _pct(x["net_of_cost"], 2))
    console.print(t)
    if write:
        from collections import Counter

        counts = Counter(i["side"] for i in doc["items"].values())
        out = {"measured": {"from": "2010-01-01", "to": f"{P['close'].index[-1]:%Y-%m-%d}", "stocks": int(P["close"].shape[1]),
                            "source": "Oslo Børs NewsWeb category 1102 (primary insiders), classified from the notification text",
                            "entry": "next open after publication (Oslo time)", "excess": "vs the equal-weighted 64 stocks",
                            "round_trip_cost": insiders.COST, "notifications": dict(counts),
                            "t": "t_cluster: two-way cluster-robust t (time blocks of ceil(h/21) months x stock) of the event-weighted mean; "
                                 "ci: month-bootstrap 95 % interval; trimmed_5 drops 5 % in each tail; top2_stocks_share: share of the summed excess in the two largest stocks"},
               "results": res}
        path = sg.odds_path().parent / "insider_study.yaml"
        path.write_text(yaml.safe_dump(out, sort_keys=False, allow_unicode=True), encoding="utf-8")
        console.print(f"written {path}")


# ------------------------------------------------------------------------------------------------ judgement log
funds_app = typer.Typer(help="Model portfolios on the store: frontier, CML, out-of-sample test, paper NAVs (DECISIONS D33).", no_args_is_help=True)
app.add_typer(funds_app, name="funds")


@funds_app.command("build")
def funds_build(
    write: bool = typer.Option(False, "--write", help="Also record today's weights as a rebalance of each paper fund (inception the first time)."),
    no_backtest: bool = typer.Option(False, "--no-backtest", help="Skip the five-year walk-forward (seconds instead of a minute)."),
) -> None:
    """Build every model portfolio on the store's prices, run the walk-forward test, cache the result for the dashboard."""
    _setup()
    from osloquant import judgements as jg
    from osloquant.dashboard import book as bk
    from osloquant.dashboard import funds as fn

    pr = jg.load_prices(start=pd.Timestamp.now().normalize() - pd.DateOffset(years=fn.BACKTEST_YEARS + int(fn.LOOKBACK_YEARS) + 1))
    cases = bk.cases()
    claude = {c.code: c.claude_view for c in cases if c.claude_view}
    oscar = {c.code: c.view for c in cases if c.view}
    with console.status("Building portfolios and the walk-forward test ..."):
        b = fn.build(pr.adjusted, pr.index, views_claude=claude, views_oscar=oscar, backtest=not no_backtest)
    fn.save_build(b)
    rows = (b.get("backtest") or {}).get("rows") or {}
    for f in b["funds"]:
        e = f["est"]
        line = f"[bold]{f['name']:24s}[/bold] {f['n']:3d} stocks  E[r] {e['ret']:.1%}  vol {e['vol']:.1%}  Sharpe {e['sharpe']:.2f}" if e.get("vol") else f"[bold]{f['name']}[/bold] – {f['note']}"
        if f["name"] in rows:
            r = rows[f["name"]]
            line += f"  | OOS {r.get('cagr', 0):.1%} p.a., Sharpe {r.get('sharpe') or 0:.2f}: {fn.verdict(r, f['name'])}"
        console.print(line)
    if write:
        px = pr.adjusted.loc[:pd.Timestamp(b["asof"])].iloc[-1]
        for f in b["funds"]:
            if f["weights"]:
                doc = fn.write(f, b["asof"], px)
                console.print(f"  written {f['slug']}: {len(doc['rebalances'])} rebalance(s), first {doc['rebalances'][0]['date']}")
    console.print(f"cached in {fn.fund_dir() / fn.BUILD_FILE}; dashboard: /funds")


@funds_app.command("show")
def funds_show() -> None:
    """The paper funds since inception: NAV against equal weight and OSEBX."""
    _setup()
    from osloquant import judgements as jg
    from osloquant.dashboard import funds as fn

    pr = jg.load_prices(start=pd.Timestamp.now().normalize() - pd.Timedelta(days=400))
    for t in fn.tracking(pr.adjusted, pr.index, fn.risk_free()[0]):
        console.print(f"{t['name']:24s} since {t['since']}  NAV {t['nav']:.2f} ({t['ret']:+.1%})  EW {t['ew']:+.1%}  OSEBX {t['osebx'] if t['osebx'] is None else format(t['osebx'], '+.1%')}  maxDD {t['max_dd']:.1%}")


coverage_app = typer.Typer(help="The coverage universe: the level every company in the store is covered at, and the plan for it (DECISIONS D38).",
                           invoke_without_command=True)
app.add_typer(coverage_app, name="coverage")


@coverage_app.callback()
def coverage_show(ctx: typer.Context, group: str | None = typer.Option(None, "--group", help="One sector group only, e.g. Energy.")) -> None:
    """The universe by sector group and level, then every company with its level, views, light-case age and plan."""
    if ctx.invoked_subcommand:
        return
    _setup()
    from osloquant.dashboard import book as bk
    from osloquant.dashboard import coverage as cv
    from osloquant.dashboard import market as mk

    snap = mk.snapshot()
    uni = cv.universe(snap, bk.cases(), bk.watchlist())
    if group:
        uni = [r for r in uni if r["group"].lower() == group.lower()]
    t = Table(title="Dekning per sektorgruppe")
    for col in ("Gruppe", "n", "full", "lett", "følges", "ikke", "med syn", "ditt", "Claudes", "under plan", "utdatert"):
        t.add_column(col, justify="right" if col != "Gruppe" else "left")
    for s in cv.summary(uni):
        t.add_row(s["group"], *(str(s[k] or "–") for k in ("n", "full", "light", "watch", "none", "any_view", "oscar", "claude", "gap", "stale")))
    console.print(t)
    t2 = Table(title="Universet")
    for col in ("Kode", "Navn", "Gruppe", "Nivå", "Syn", "Lett case", "Rapport", "Plan", ""):
        t2.add_column(col)
    for r in uni:
        views = " · ".join(x for x in ((f"du {r['oscar']['rating']} {r['oscar']['target']:g}" if r["oscar"] else ""),
                                       (f"Claude {r['claude']['rating']} {r['claude']['target']:g}" if r["claude"] else "")) if x)
        lcs = (r["lightcase_built"] + ("  [yellow]stale[/yellow]" if r["lightcase_stale"] else "")) if r["lightcase_built"] else ""
        rep = (r["report"]["date"] + (f" {r['report']['rating']} {r['report']['tp']:g}" if r["report"].get("tp") else "")) if r["report"] else ""
        plan = " · ".join(str(x) for x in (r["target"], r["owner"], r["rhythm"]) if x)
        t2.add_row(r["code"], r["name"], r["group"], cv.LEVEL_LABEL[r["level"]], views, lcs, rep, plan, "[red]under plan[/red]" if r["gap"] else "")
    console.print(t2)
    console.print(f"plan: {cv.plan_path()} ({len(cv.plan())} entries); levels are derived from the files, the plan is the intent")


@coverage_app.command("set")
def coverage_set(
    code: str = typer.Argument(..., help="Stock code."),
    target: str | None = typer.Option(None, "--target", help="Planned level: full, light, watch or none."),
    owner: str | None = typer.Option(None, "--owner", help="Who owns the view: oscar, claude or both."),
    rhythm: str | None = typer.Option(None, "--rhythm", help="When it is renewed: report, monthly, quarterly or event."),
    note: str | None = typer.Option(None, "--note", help="Why this company, in one line."),
) -> None:
    """Write the plan for one company to ~/osloquant-home/coverage.yaml (fields not given keep their value)."""
    _setup()
    from osloquant.dashboard import coverage as cv

    if all(v is None for v in (target, owner, rhythm, note)):
        raise typer.BadParameter("give at least one of --target, --owner, --rhythm, --note")
    try:
        e = cv.set_plan(code, target, owner, rhythm, note)
    except ValueError as err:
        raise typer.BadParameter(str(err)) from None
    console.print(f"{e['code']}: " + " · ".join(f"{k} {e[k]}" for k in ("target", "owner", "rhythm", "note") if e.get(k)))


case_app = typer.Typer(help="Light cases: one page per company from the store, and Claude's views on them (DECISIONS D31).", no_args_is_help=True)
app.add_typer(case_app, name="case")


@case_app.command("build")
def case_build(
    codes: str | None = typer.Argument(None, help="Comma-separated codes, e.g. EQNR,MOWI,DNB; or --all / --missing."),
    all_: bool = typer.Option(False, "--all", help="Every company in the store (DECISIONS D42)."),
    missing: bool = typer.Option(False, "--missing", help="Every company in the store without a light case yet."),
    refresh: bool = typer.Option(False, "--refresh", help="Re-record the statements of these codes from Yahoo and fetch missing reporting "
                                                           "currencies for their sector groups (one request per stock not yet known)."),
) -> None:
    """Build the light case for each code and write it to ~/osloquant-home/cases/<CODE>.json, with its quality grade."""
    _setup()
    from osloquant.dashboard import lightcase as lc
    from osloquant.dashboard import market as mk

    snap = mk.snapshot()
    if all_ or missing:
        wanted = [c for c in sorted(snap.names) if not (missing and lc.case_path(c).exists())]
    else:
        wanted = _codes(codes) or []
    if not wanted:
        raise typer.BadParameter("give codes, --all or --missing (nothing to build)")
    if refresh:
        from osloquant.domain import BalanceSheet, CashFlowStatement, IncomeStatement

        groups = {snap.group(c) for c in wanted}
        lc.fetch_currencies(sorted(c for c in snap.names if snap.group(c) in groups))
        for schema in (IncomeStatement, BalanceSheet, CashFlowStatement):
            console.print(f"{schema.__name__}: {schema.record_data(provider='yahoo', codes=wanted, force_update=True, sleeping_time=0.8)}")
    res = lc.build_all(snap, wanted)
    for code, c in res["built"].items():
        q = lc.quality(c)
        console.print(f"[bold]{code}[/bold] {q['grade']} {c['currency']['reporting']} · {c['reverse']['reads']}")
        for w in q["issues"]:
            console.print(f"  [yellow]{w}[/yellow]")
    for code, why in res["skipped"].items():
        console.print(f"[yellow]{code}: not built – {why}[/yellow]")
    grades = [lc.quality(c)["grade"] for c in res["built"].values()]
    console.print(f"{len(res['built'])} built ({', '.join(f'{g} {grades.count(g)}' for g in 'ABC')}), {len(res['skipped'])} not built")


@case_app.command("export")
def case_export(codes: str = typer.Argument(..., help="Comma-separated codes.")) -> None:
    """Write every statement line the store holds to cases/<CODE>.statements.json – the input of the Equity Research
    Toolkit's case factory (model_builder/new_case.py)."""
    _setup()
    from osloquant.dashboard import lightcase as lc
    from osloquant.dashboard import market as mk

    snap = mk.snapshot()
    for code in _codes(codes) or []:
        try:
            d = lc.export_statements(code, snap=snap)
        except ValueError as e:
            console.print(f"[yellow]{code}: {e}[/yellow]")
            continue
        a = d["annual"]
        console.print(f"[bold]{code}[/bold] {d['currency']['reporting']}: {len(a['income'])} annual income statements, {len(a['balance'])} balance sheets, "
                      f"{len(a['cashflow'])} cash flows; {len(d['quarterly']['income'])} quarters -> {lc.case_dir() / (code + '.statements.json')}")


@case_app.command("after-report")
def case_after_report(
    codes: str | None = typer.Argument(None, help="Comma-separated codes; or --due for every company the queue names."),
    due: bool = typer.Option(False, "--due", help="Run for every covered company whose newest report is newer than its light case or a view."),
    refresh: bool = typer.Option(True, "--refresh/--no-refresh", help="Re-record the statements from Yahoo before rebuilding the light case."),
    days: int = typer.Option(120, "--days", help="How far back to look for the report on NewsWeb."),
) -> None:
    """After a report (DECISIONS D39): rebuild the light case with before/after, fetch the report from NewsWeb and read it
    with the company's spec – or dry-run a generic spec and write a suggested one. Writes cases/afterreport/<CODE>.json."""
    _setup()
    from osloquant.dashboard import afterreport as ar
    from osloquant.dashboard import book as bk
    from osloquant.dashboard import calendar as cal
    from osloquant.dashboard import coverage as cv
    from osloquant.dashboard import feeds as fd
    from osloquant.dashboard import market as mk

    snap = mk.snapshot()
    cases = bk.cases()
    today = pd.Timestamp.now().normalize()
    wanted = _codes(codes) or []
    if due:
        q = ar.due(cases, cv.universe(snap, cases, bk.watchlist(), today), today, fd.read(cal.CAL_FEED))
        for it in q:
            console.print(f"{it['code']}: {it['report']['what'][:50]} ({it['report']['date']}, {it['report']['source']}) – owes: {', '.join(it['owes']) or '–'}"
                          + (", light case before the report" if it["lightcase_stale"] else "") + (f", ran {it['ran']}" if it["ran"] else ""))
        wanted = sorted(set(wanted) | {it["code"] for it in q if not it["ran"]})
        if not wanted:
            console.print("nothing due")
            return
    by_code = {c.code: c for c in cases}
    for code in wanted:
        log = ar.run_one(code, by_code.get(code), snap, refresh=refresh, days=days, today=today)
        console.print(f"[bold]{code}[/bold] " + " · ".join(log["steps"]))
        d = (log.get("lightcase") or {}).get("diff") or {}
        for k in ("price", "ebit", "implied_g", "quarters_through"):
            if d.get(k) and d[k].get("change"):
                console.print(f"  {k}: {ar._fmt(k, d[k]['before'])} -> {ar._fmt(k, d[k]['after'])} ({ar._chg(d[k])})")


@case_app.command("log")
def case_log(
    code: str = typer.Argument(..., help="Stock code."),
    file: Path = typer.Option(..., "--file", help="YAML with rating, target, bear, base, bull, p_bear, p_base, p_bull, kill (list), thesis."),
) -> None:
    """Log Claude's view on a company (analyst: claude) at the store's last close. It is scored like Oscar's and shown
    beside his, never as the research book's current view."""
    _setup()
    import yaml

    from osloquant.dashboard import book as bk
    from osloquant.dashboard import market as mk

    code = code.upper().removesuffix(".OL")
    view = yaml.safe_load(file.read_text(encoding="utf-8"))
    snap = mk.snapshot()
    lp = mk.last_price(snap, code)
    if not lp:
        raise typer.BadParameter(f"no price for {code} in the store")
    row = bk.log_claude_view(code, snap.names.get(code, code), view, lp[0], f"{lp[1]:%Y-%m-%d}", mk.PRICE_SOURCE)
    console.print(f"logged #{row['seq']} {code} {row['rating']} TP {row['target']:g} at {row['price']:g} (Claude), head {row['hash'][:16]}")


book_app = typer.Typer(
    help="The judgement log: every call written down when made, never edited, scored later (calibration).",
    no_args_is_help=True,
)
app.add_typer(book_app, name="book")


def _float(value: str | None) -> float | None:
    return None if value in (None, "") else float(value)


@book_app.command("sync")
def book_sync() -> None:
    """Log every research-book entry (researchbook.yaml) whose view differs from its newest logged judgement."""
    _setup()
    from osloquant import judgements as jg
    from osloquant import signals as sg

    written = jg.sync_book(sg.load_book())
    for r in written:
        console.print(f"logged #{r['seq']} {r['code']} {r['rating']} TP {r['target']} at {r['price']} ({r['date']})")
    check = jg.verify()
    console.print(f"{len(written)} new judgement(s); log {check.rows} rows, head {check.head[:16]}")


@book_app.command("add")
def book_add(
    code: str = typer.Option(..., help="Stock code, e.g. SATS."),
    date: str = typer.Option(..., help="Date of the call, YYYY-MM-DD."),
    price: float = typer.Option(..., help="Share price the call was made at."),
    rating: str = typer.Option(..., help="BUY, HOLD or SELL."),
    target: float = typer.Option(..., help="12-month target price."),
    bear: str = typer.Option(None), base: str = typer.Option(None), bull: str = typer.Option(None),
    p_bear: str = typer.Option(None), p_base: str = typer.Option(None), p_bull: str = typer.Option(None),
    horizon: int = typer.Option(12, help="Horizon in months."),
    kill: list[str] = typer.Option(None, help="A kill criterion; repeat the option for several."),
    thesis: str = typer.Option(None, help="The thesis in one sentence."),
) -> None:
    """Log one judgement by hand. A changed view is a new row; nothing earlier is edited."""
    _setup()
    from osloquant import judgements as jg

    row = jg.append("judgement", dict(code=code, date=date, price=price, rating=rating.upper(), target=target,
                                      horizon_months=horizon, bear=_float(bear), base=_float(base), bull=_float(bull),
                                      p_bear=_float(p_bear), p_base=_float(p_base), p_bull=_float(p_bull),
                                      kill=kill or None, thesis=thesis))
    console.print(f"logged #{row['seq']}, head {row['hash'][:16]}")


@book_app.command("kill")
def book_kill(
    code: str = typer.Option(...), date: str = typer.Option(..., help="Date of the check (usually a report date)."),
    criterion: str = typer.Option(..., help="The kill criterion checked."),
    breached: bool = typer.Option(..., "--breached/--intact"),
    action: str = typer.Option(..., help="What you did: held, reviewed, cut, sold, new judgement ..."),
) -> None:
    """Log a kill-criterion check: was it breached, and what did you do."""
    _setup()
    from osloquant import judgements as jg

    row = jg.append("kill_check", dict(code=code, date=date, criterion=criterion, breached=breached, action=action))
    console.print(f"logged #{row['seq']}, head {row['hash'][:16]}")


@book_app.command("check")
def book_check(code: str | None = typer.Argument(None, help="One code; default every case with a published report or a reader spec."),
               stub: bool = typer.Option(False, "--stub", help="Print draft reader rules (reports.yaml) from the model's list.")) -> None:
    """One kill list per case (DECISIONS D40): compare the model's list (published with the report) with the view's
    sentences and the reader's rules, and name every divergence. Writes nothing."""
    _setup()
    from osloquant.dashboard import book as bk
    from osloquant.dashboard import killlist as kl
    from osloquant.dashboard import reportpdf as rpdf

    n_bad = 0
    for c in bk.cases():
        if code and c.code != code.upper():
            continue
        r = kl.for_case(c)
        if not r:
            continue
        mark = "[green]én liste[/green]" if not r["issues"] else f"[red]{len(r['issues'])} avvik[/red]"
        console.print(f"[bold]{c.code}[/bold] {mark}  modell {r['model_n']} · syn {r['view_n']} · leserregler {r['reader_n']}")
        for i in r["issues"]:
            console.print(f"  - {i}")
        if r["unchecked"]:
            console.print(f"  ikke maskinsjekket: {'; '.join(r['unchecked'])}")
        if stub:
            ent = rpdf.latest(c.code)
            console.print(kl.reader_stub(((ent or {}).get("estimates") or {}).get("kill"), list(c.kill)))
        n_bad += bool(r["issues"])
    console.print(f"{n_bad} case(s) with a diverging kill list" if n_bad else "every compared case has one list")


@book_app.command("restarted")
def book_restarted(reason: str = typer.Option(..., "--reason", help="Why the log was replaced, in one sentence.")) -> None:
    """Record that the log file was replaced on purpose (lost and rebuilt, moved). The old heads stay on file and the
    restart is shown on the data-health page; from here on the new log is the one that is checked."""
    _setup()
    from osloquant import judgements as jg

    check = jg.verify()
    if not check.ok:
        console.print("[red]the log does not verify; restore it first[/red]")
        raise typer.Exit(1)
    p = jg.record_restart(check, reason)
    console.print(f"recorded in {p.name}: {check.rows} rows, head {check.head[:16]}")


@book_app.command("verify")
def book_verify() -> None:
    """Check that no logged row was changed, removed or reordered."""
    _setup()
    from osloquant import judgements as jg

    check = jg.verify()
    if check.ok:
        console.print(f"[green]ok[/green] {check.rows} rows, head {check.head}")
    else:
        for problem in check.problems:
            console.print(f"[red]{problem}[/red]")
        raise typer.Exit(1)


@book_app.command("calibrate")
def book_calibrate(write: bool = typer.Option(True, "--write/--no-write", help="Write ~/osloquant-home/calibration.md.")) -> None:
    """Score every logged judgement against what happened."""
    _setup()
    from rich.markdown import Markdown

    from osloquant import judgements as jg

    check = jg.verify()
    table, summary = jg.calibration()
    text = jg.report_markdown(table, summary, check)
    console.print(Markdown(text))
    if write:
        out = jg.home() / "calibration.md"
        out.write_text(text, encoding="utf-8")
        console.print(f"written {out}")


@book_app.command("monthly")
def book_monthly(record: bool = typer.Option(True, "--record/--no-record", help="Append the log head to judgements-heads.txt.")) -> None:
    """The monthly routine's numbers: status of every research-book case, kill criteria due, calibration, log head."""
    _setup()
    import pandas as pd
    from rich.markdown import Markdown

    from osloquant import judgements as jg
    from osloquant import signals as sg

    check = jg.verify()
    problems = jg.heads_consistent(check)
    rows = jg.read_log()
    first = min((pd.Timestamp(j["date"]) for j in jg.judgements(rows)), default=pd.Timestamp.now()) - pd.Timedelta(days=10)
    prices = jg.load_prices(start=first)
    table, summary = jg.calibration(rows, prices=prices)
    today = pd.Timestamp.now().normalize()
    text = jg.monthly_markdown(sg.load_book(), prices, table, summary, check, problems, today)
    out = jg.home() / "monthly" / f"{today:%Y-%m}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    if record and check.ok and not problems:
        jg.record_head(check)
    console.print(Markdown(text))
    console.print(f"written {out}")
    if not check.ok or problems:
        raise typer.Exit(1)


@book_app.command("weekly")
def book_weekly(
    date: str | None = typer.Option(None, help="Any day of the week to summarise (default: the week just ended – this week on a weekend, last week from Monday)."),
    open_page: bool = typer.Option(False, "--open", help="Open the HTML page in the browser."),
    notify: bool = typer.Option(False, "--notify", help="Show a Windows notification with the count of missed judgements."),
    if_missing: bool = typer.Option(False, "--if-missing", help="Only when the week just ended has no summary: the evening task writes the one a stopped Sunday run left out."),
) -> None:
    """The Sunday summary: what changed, judgements logged, and judgements that should have been logged."""
    _setup()
    import pandas as pd

    if if_missing:
        from osloquant.dashboard import weekly as wk

        if wk.path_for(pd.Timestamp(date) if date else None).exists():
            console.print("weekly summary: already written")
            return
    from rich.markdown import Markdown

    from osloquant import signals as sg
    from osloquant.dashboard import weekly

    md, html, s = weekly.write(pd.Timestamp(date) if date else None)
    console.print(Markdown(md.read_text(encoding="utf-8")))
    console.print(f"written {md} and {html.name}")
    if open_page:
        import webbrowser

        webbrowser.open(html.as_uri())
    if notify:
        sg.notify(f"Week {s['monday']:%V}", f"{len(s['missed'])} judgement(s) that should have been made; {len(s['logged'])} logged.")


@signals_app.command("publish")
def signals_publish(
    out: Path = typer.Option(None, help="Where to write the public page (default: site/signals.html in the repo)."),
) -> None:
    """Write the public scorecard page: what each signal kind has meant, with the plain conclusion. No research book."""
    _setup()
    from osloquant import signals as sg
    from osloquant.signals_page import public_page

    target = out or (Path(__file__).resolve().parents[2] / "site" / "signals.html")
    target.write_text(public_page(sg.load_odds()), encoding="utf-8")
    console.print(f"written {target}")


desk_app = typer.Typer(
    help="The desk (DECISIONS D41): six roles through a stock before you judge it – scout, filter, analyst, bear, reply, risk – "
         "every finding with a number and a source, a debate log per stock, and never a buy at the end. Paper only.",
    no_args_is_help=True,
)
app.add_typer(desk_app, name="desk")


@desk_app.command("run")
def desk_run(
    codes: str | None = typer.Argument(None, help="Comma-separated codes to force through the chain (manual run). Default: every stock (daily run)."),
    daily: bool = typer.Option(False, "--daily", help="Mark the run as the daily one (the scheduled task); the default without codes."),
    show: bool = typer.Option(True, "--show/--quiet", help="Print the outcome per stock."),
) -> None:
    """Run the desk and write the log under ~/osloquant-home/desk/ (private). Writes no judgement and no order."""
    _setup()
    from osloquant.dashboard import desk

    wanted = _codes(codes)
    run = desk.run(wanted, trigger="daily" if (daily or not wanted) else "manual")
    console.print(f"desk {run.run_id} on the close of {run.session}: scanned {run.scanned}, flagged {run.flagged}, killed {run.killed}, "
                  f"debated {run.debated}, parked {run.parked}, ready {run.ready}")
    bad = [q for q in run.data_quality if not q["ok"]]
    for q in bad:
        console.print(f"  [yellow]data: {q['what']} – {q['note']}[/yellow]")
    if show:
        t = Table(show_header=True, header_style="bold")
        for col in ("code", "outcome", "deciding finding"):
            t.add_column(col)
        for s in run.stocks:
            t.add_row(s.code, desk.OUTCOME_LABEL.get(s.outcome, str(s.outcome)), s.reason[:110])
        console.print(t)
    if wanted and not run.stocks:
        console.print("[red]no close on the newest session for the given codes[/red]")
        raise typer.Exit(2)


@desk_app.command("show")
def desk_show(run_id: str | None = typer.Argument(None, help="A run id (default: the newest run)."),
              code: str | None = typer.Option(None, "--code", help="One stock's full debate log.")) -> None:
    """Print a stored run: the counts, and per stock the outcome – or one stock's whole log."""
    _setup()
    from osloquant.dashboard import desk

    if run_id is None:
        last = desk.latest()
        run_id = last["run_id"] if last else None
    run = desk.load_run(run_id) if run_id else None
    if run is None:
        console.print("[red]no such run[/red]")
        raise typer.Exit(1)
    console.print(f"{run.run_id} · close {run.session} · {run.trigger}: scanned {run.scanned}, flagged {run.flagged}, killed {run.killed}, debated {run.debated}, parked {run.parked}, ready {run.ready}")
    for s in run.stocks:
        if code and s.code != code.upper().removesuffix(".OL"):
            continue
        console.print(f"\n[bold]{s.code}[/bold] {s.name} – {desk.OUTCOME_LABEL.get(s.outcome, '')}: {s.reason}")
        if code:
            for i, f in enumerate(s.findings, 1):
                flag = f" [{f.status}]" if f.status else ""
                console.print(f"  {i:>2}. {f.role:<8} {f.claim}: {f.value}{flag}\n      {f.source} · per {f.asof}")


@desk_app.command("stats")
def desk_stats() -> None:
    """How often the bear's veto was followed by the price reaching the kill level before the target – against the
    stocks the desk let through. The only number that decides whether the desk is worth anything."""
    _setup()
    from osloquant.dashboard import desk

    st = desk.veto_stats()
    for g, label in (("veto", "bear's veto"), ("through", "let through")):
        b = st[g]
        share = "–" if b["share_right"] is None else f"{b['share_right'] * 100:.0f} %"
        console.print(f"{label:<12} kill first {b['right']}, target first {b['wrong']}, neither {b['neither']}, pending {b['pending']}, unscorable {b['unscorable']} → right {share} of {b['decided']} decided")
    console.print(f"window {st['horizon']} sessions after the run; first daily close at or beyond a level decides.")


@app.command()
def ui(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8050),
    debug: bool = typer.Option(False, "--debug"),
) -> None:
    """Start the dashboard at http://127.0.0.1:8050"""
    from osloquant.ui.app import main

    console.print(f"Dashboard at http://{host}:{port}  (Ctrl+C to stop)")
    main(host=host, port=port, debug=debug)


chief_app = typer.Typer(help="The head of analysis: thirty rules measured weekly, proposals Oscar approves or rejects (DECISIONS D50).", no_args_is_help=True)
app.add_typer(chief_app, name="chief")


@chief_app.command("run")
def chief_run(write: bool = typer.Option(False, "--write", help="Store the run in ~/osloquant-home/chief/run-YYYY-MM-DD.json (the weekly routine).")) -> None:
    """Measure the thirty rules and rank the proposals. Reads only, unless --write."""
    _setup()
    from osloquant.dashboard import chief as ch

    doc = ch.run(ch.build_ctx())
    for res in doc["results"]:
        r = ch.rule(res["id"])
        console.print(f"{r.id} {res['status']:<13} {ch._fmt(r, res.get('value')):>7} (n {res['n']}) {r.title}")
    console.print(f"{doc['counts']}")
    for i, p in enumerate(doc["live"][:5], 1):
        console.print(f"[bold]#{i}[/bold] {p['text']} – {p['why']}")
    if write:
        console.print(f"written: {ch.write_run(doc)}")


@app.command()
def backup(
    to: Path = typer.Option(None, "--to", help="Folder for the copies (default: backup: in dashboard.yaml, else osloquant-backup beside the home folder)."),
    check: Path = typer.Option(None, "--check", help="Read this copy back against its checksums; writes nothing."),
    restore: Path = typer.Option(None, "--restore", help="Unpack this copy into the empty folder given with --into."),
    into: Path = typer.Option(None, "--into", help="Where --restore unpacks; never over a folder with files in it."),
) -> None:
    """A dated zip of what cannot be fetched again (DECISIONS D81): the judgement log, research book, watchlist, desk
    and fund files, cases and reports. Not the price store, not keys. Fourteen days are kept, then one copy a week."""
    _setup()
    from osloquant import backup as bu

    try:
        if check:
            problems = bu.check(check)
            for p in problems:
                console.print(f"[red]{p}[/red]")
            if problems:
                raise typer.Exit(1)
            console.print(f"[green]ok[/green] {check.name}")
        elif restore:
            if not into:
                raise typer.BadParameter("--restore needs --into <empty folder>")
            console.print(f"{bu.restore(restore, into)} files unpacked into {into}")
        else:
            r = bu.create(to)
            console.print(f"backup ok: {r['files']} files, {r['bytes'] / 1e6:.1f} MB -> {r['path']}", soft_wrap=True)
            if r["removed"]:
                console.print(f"old copies removed: {', '.join(r['removed'])}")
            if not r["off_disk"]:
                console.print("the copy is on the same disk as the original")
    except (ValueError, RuntimeError, OSError) as e:
        console.print(f"[red]backup failed: {e}[/red]")
        raise typer.Exit(1) from None


@app.command("app")
def app_window(
    install: bool = typer.Option(False, "--install", help="Put an «Oslo Børs-dashbord» shortcut on the desktop and in the Start menu."),
    ensure: bool = typer.Option(False, "--ensure", help="Only start the server if nothing answers; open no window (the evening task)."),
    at_login: bool = typer.Option(False, "--at-login", help="Start the server, without a window, each time you log in (a shortcut in the Startup folder)."),
    port: int = typer.Option(8060),
) -> None:
    """Open the decision dashboard in its own app window, starting it in the background if it is not running (DECISIONS
    D45). With --install: create the desktop and Start-menu shortcuts that do the same with one click."""
    from osloquant.dashboard import desktop

    if ensure:
        console.print(f"dashboard: {desktop.ensure(port)}")
        return
    if at_login:
        try:
            console.print(f"starts at login: {desktop.install(port, ('Startup',), extra=' --ensure')[0]}", soft_wrap=True)
        except RuntimeError as e:
            raise typer.BadParameter(str(e)) from None
        return
    if install:
        try:
            paths = desktop.install(port)
        except RuntimeError as e:
            raise typer.BadParameter(str(e)) from None
        for p in paths:
            console.print(f"shortcut: {p}")
        console.print(f"icon and log: {desktop.app_dir()}")
        return
    raise typer.Exit(desktop.main(port))


@app.command()
def snapshot(
    out: Path = typer.Argument(..., help="Folder to write the copy to – outside the repository (it holds the private research book)."),
    cdn: bool = typer.Option(False, "--cdn", help="Load plotly.js from cdnjs instead of copying the 3.5 MB file."),
) -> None:
    """A static, clickable copy of the decision dashboard for someone without the store (DECISIONS D44): every page
    reachable from the front page, links made relative, forms off, a banner with the time. Does not mark signals seen."""
    _setup()
    from osloquant.dashboard import snapshot as sn

    try:
        res = sn.write(out, cdn=cdn)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from None
    console.print(f"{res['pages']} pages, {res['files']} files, {res['bytes'] / 1e6:.1f} MB -> {res['out']} (plotly: {res['plotly']})")
    for p, code in res["failed"].items():
        console.print(f"  [yellow]{p}: HTTP {code}[/yellow]")


@app.command()
def dashboard(
    port: int = typer.Option(8060),
    refresh: bool = typer.Option(False, "--refresh", help="Fetch announcements, rates, FX, salmon, Brent and headlines first."),
    refresh_only: bool = typer.Option(False, "--refresh-only", help="Fetch the feeds and exit (for scheduled tasks)."),
    static: Path | None = typer.Option(None, "--static", help="Write the front page to this file and exit (does not mark signals seen)."),
    no_browser: bool = typer.Option(False, "--no-browser"),
) -> None:
    """The Oslo Børs decision dashboard at http://127.0.0.1:8060 – reads the store, the research book and the
    judgement log; writes only appended judgements and watchlist entries. Never trades, never steps an account."""
    from osloquant.dashboard import feeds, market

    if refresh or refresh_only:
        out = feeds.refresh(sorted(market.snapshot().names))
        for name, status in out.items():
            console.print(f"  {name:<14} {'[green]ok[/]' if status == 'ok' else '[red]' + status + '[/]'}")
        from osloquant.dashboard import consensus as cs

        try:                                # the companies' own consensus and Yahoo's estimates, each only when due (D79)
            cs.refresh_companies(log=lambda m: console.print(m))
            cs.refresh_yahoo(sorted(market.snapshot().names), log=lambda m: console.print(m))
        except Exception as e:  # noqa: BLE001 – the consensus must never stop the evening refresh
            console.print(f"  consensus      [red]{type(e).__name__}: {e}[/]")
        from osloquant.dashboard import book, reports

        for c in book.cases():
            if c.code in reports.specs():
                try:
                    new = reports.run(c.code, c.model, c.kill)
                    console.print(f"  report {c.code:<7} " + (", ".join(s["title"][:40] for s in new) or "no new report"))
                except Exception as e:  # noqa: BLE001 – a report that cannot be read must not stop the refresh
                    console.print(f"  report {c.code:<7} [red]{type(e).__name__}: {e}[/]")
        if refresh_only:
            return
    from osloquant.dashboard import server

    if static is not None:
        console.print(f"Front page written to {server.write_static_today(static)}")
        return
    console.print(f"Dashboard at http://127.0.0.1:{port}  (Ctrl+C to stop)")
    server.main(port=port, open_browser=not no_browser)


@app.command("freeze-testdata")
def freeze_testdata(
    end: str = typer.Option("2026-10-22", help="Last session of the frozen prices."),
    prices: bool = typer.Option(True, "--prices/--no-prices", help="Rewrite the frozen prices (off: add caches and reports only)."),
) -> None:
    """Copy real data (prices, insider and short caches, report PDFs) to ~/osloquant-home/testdata/<end> for the tests
    that must give the same answer every time. Private: never commit it."""
    _setup()
    from osloquant.dashboard import testdata

    path = testdata.freeze(testdata.default_dir() if end == testdata.DEFAULT else testdata.default_dir().parent / end, end=end, panel=prices)
    console.print(f"frozen to {path}")


if __name__ == "__main__":
    app()
