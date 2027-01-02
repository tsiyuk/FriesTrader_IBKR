"""Cross-platform trading clock helper outputting real date, weekday, and time."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from friestrader.calendar import is_nyse_trading_day, is_quad_witching, parse_iso_date, trading_days_between


def get_clock_snapshot(tz_name: str = "America/Chicago", now: datetime | None = None) -> dict[str, object]:
    """Return the current date, weekday, HH:mm:ss timestamp, Monday flag, NYSE trading-day and quad-witching status.

    ``now`` is for tests only; production callers rely on the real wall clock.
    """
    now = datetime.now(ZoneInfo(tz_name)) if now is None else now.astimezone(ZoneInfo(tz_name))
    weekday = now.strftime("%A")
    return {
        "timezone": tz_name,
        "date": now.strftime("%Y-%m-%d"),
        "weekday": weekday,
        "timestamp": now.strftime("%H:%M:%S"),
        "is_monday": weekday == "Monday",
        "is_nyse_trading_day": is_nyse_trading_day(now.date()),
        "is_quad_witching": is_quad_witching(now.date()),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m friestrader.clock",
        description="Print current market-timezone date, weekday, and HH:mm:ss timestamp as JSON.",
    )
    parser.add_argument(
        "--tz",
        default="America/Chicago",
        help="IANA timezone name (default: America/Chicago).",
    )
    parser.add_argument(
        "--from-date",
        default=None,
        help="Optional ISO YYYY-MM-DD start date for --trading-days-to (defaults to current date in --tz).",
    )
    parser.add_argument(
        "--trading-days-to",
        default=None,
        help="Optional ISO YYYY-MM-DD target date to compute deterministic NYSE trading days.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    payload = get_clock_snapshot(args.tz)

    if args.trading_days_to is not None:
        target_d = parse_iso_date(args.trading_days_to)
        if target_d is None:
            print(f"Invalid --trading-days-to date: {args.trading_days_to!r} (expected YYYY-MM-DD)", file=sys.stderr)
            return 2

        if args.from_date is not None:
            from_d = parse_iso_date(args.from_date)
            if from_d is None:
                print(f"Invalid --from-date date: {args.from_date!r} (expected YYYY-MM-DD)", file=sys.stderr)
                return 2
        else:
            from_d = parse_iso_date(str(payload["date"]))
            assert from_d is not None

        delta = trading_days_between(from_d, target_d)
        payload["from_date"] = from_d.isoformat()
        payload["target_date"] = target_d.isoformat()
        payload["trading_days"] = delta
        payload["abs_trading_days"] = abs(delta)

    print(json.dumps(payload))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
