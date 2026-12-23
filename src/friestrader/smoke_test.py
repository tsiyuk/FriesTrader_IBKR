"""Zero-order read-only connectivity and market-data smoke test CLI."""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta

from friestrader.brokers.registry import create_broker
from friestrader.config import Settings
from friestrader.models import FriesTraderError
from friestrader.service import TradingService


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="friestrader-smoke",
        description="Verify broker connectivity, account state, watchlists, quotes, bars, and earnings without placing orders.",
    )
    parser.add_argument(
        "--broker",
        default=None,
        help="Broker provider override (e.g. moomoo, mock).",
    )
    parser.add_argument(
        "--symbol",
        default="AAPL",
        help="Ticker symbol to inspect during the smoke test (default: AAPL).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Path to the FriesTrader repository root.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    symbol = args.symbol.strip().upper()
    settings = Settings.load(
        repo_root=args.repo_root,
        read_only_override=True,
        broker_override=args.broker,
    )

    broker = create_broker(settings)
    service = TradingService(settings=settings, broker=broker)
    failures: list[str] = []

    try:
        health = service.broker_health()
        print(
            f"[1/8] broker_health: ok={health.get('ok')} broker={health.get('broker')} "
            f"env={health.get('environment')} read_only={health.get('read_only')} "
            f"account={health.get('account_number')}"
        )
        if not health.get("ok"):
            failures.append(f"broker_health returned ok=False: {health}")

        try:
            portfolio = service.get_portfolio()
            cap_note = (
                f" (paper_cap=${portfolio.paper_capital_usd:,.2f}, raw_broker=${portfolio.raw_total_value:,.2f})"
                if portfolio.paper_capital_usd is not None and portfolio.raw_total_value is not None
                else ""
            )
            print(
                f"[2/8] portfolio: total=${portfolio.total_value:,.2f} "
                f"equity=${portfolio.equity_value:,.2f} cash=${portfolio.cash:,.2f} "
                f"currency={portfolio.currency}{cap_note}"
            )
        except Exception as exc:
            failures.append(f"get_portfolio failed: {exc}")
            print(f"[2/8] portfolio: FAILED ({exc})")

        try:
            positions = service.get_equity_positions()
            pos_summary = ", ".join(f"{p.symbol}:{p.quantity}" for p in positions) or "none"
            print(f"[3/8] positions: {len(positions)} open ({pos_summary})")
        except Exception as exc:
            failures.append(f"get_equity_positions failed: {exc}")
            print(f"[3/8] positions: FAILED ({exc})")

        try:
            watchlists = service.get_watchlists()
            first_items = service.get_watchlist_items(watchlists[0].list_id) if watchlists else []
            wl_names = ", ".join(f"{w.display_name}[{w.source}]" for w in watchlists) or "none"
            print(f"[4/8] watchlists: {wl_names} (first list items={len(first_items)})")
        except Exception as exc:
            failures.append(f"watchlists failed: {exc}")
            print(f"[4/8] watchlists: FAILED ({exc})")

        try:
            quotes = service.get_equity_quotes([symbol])
            if quotes:
                q = quotes[0]
                print(
                    f"[5/8] quote({symbol}): last={q.last_trade_price} bid={q.bid} "
                    f"ask={q.ask} source={q.source}"
                )
            else:
                failures.append(f"get_equity_quotes returned empty for {symbol}")
                print(f"[5/8] quote({symbol}): EMPTY")
        except FriesTraderError as exc:
            print(f"[5/8] quote({symbol}): WARN ({exc})")

        try:
            end_d = date.today().isoformat()
            start_d = (date.today() - timedelta(days=300)).isoformat()
            bars = service.get_equity_historicals(symbol, start_time=start_d, end_time=end_d)
            latest_close = bars[-1].close_price if bars else None
            print(f"[6/8] historicals({symbol}): bars={len(bars)} latest_close={latest_close}")
        except FriesTraderError as exc:
            print(f"[6/8] historicals({symbol}): WARN ({exc})")

        try:
            funds = service.get_equity_fundamentals([symbol])
            if funds:
                f = funds[0]
                print(
                    f"[7/8] fundamentals({symbol}): mcap={f.market_cap} "
                    f"avg_vol_30d={f.average_volume_30_days} 52w=({f.low_52_weeks}, {f.high_52_weeks}) "
                    f"source={f.source}"
                )
            else:
                print(f"[7/8] fundamentals({symbol}): EMPTY")
        except FriesTraderError as exc:
            print(f"[7/8] fundamentals({symbol}): WARN ({exc})")

        try:
            earnings = service.get_earnings_results(symbol)
            latest_date = earnings[-1].report_date if earnings else None
            print(f"[8/8] earnings({symbol}): entries={len(earnings)} latest_or_next={latest_date}")
        except FriesTraderError as exc:
            print(f"[8/8] earnings({symbol}): WARN ({exc})")

    finally:
        broker.close()

    if failures:
        print("\nSmoke test failed:", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1

    print("\nSmoke test completed (0 orders placed).")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
