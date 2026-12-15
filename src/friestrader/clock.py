"""Cross-platform trading clock helper outputting real date, weekday, and time."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from zoneinfo import ZoneInfo


def get_clock_snapshot(tz_name: str = "America/Chicago") -> dict[str, object]:
    """Return the current date, weekday, HH:mm:ss timestamp, and Monday flag in tz_name."""
    now = datetime.now(ZoneInfo(tz_name))
    weekday = now.strftime("%A")
    return {
        "timezone": tz_name,
        "date": now.strftime("%Y-%m-%d"),
        "weekday": weekday,
        "timestamp": now.strftime("%H:%M:%S"),
        "is_monday": weekday == "Monday",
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
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print(json.dumps(get_clock_snapshot(args.tz)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
