#!/usr/bin/env python3
"""Trading calendar utilities.

Determines whether a given date is a Chinese A-share trading day.
Excludes weekends and known public holidays.
"""
from __future__ import annotations

import datetime
import sys

# Manually maintained holiday list (updated annually)
# Format: "YYYY-MM-DD"
# Covers 2025-2026 major A-share market holidays
HOLIDAYS_2025 = {
    # 元旦
    "2025-01-01",
    # 春节
    "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31",
    "2025-02-03", "2025-02-04",
    # 清明节
    "2025-04-04", "2025-04-05", "2025-04-06",
    # 劳动节
    "2025-05-01", "2025-05-02", "2025-05-03", "2025-05-04", "2025-05-05",
    # 端午节
    "2025-05-31", "2025-06-01", "2025-06-02",
    # 中秋节 + 国庆
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-04",
    "2025-10-05", "2025-10-06", "2025-10-07", "2025-10-08",
}

HOLIDAYS_2026 = {
    # 元旦
    "2026-01-01", "2026-01-02", "2026-01-03",
    # 春节
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18",
    "2026-02-19", "2026-02-20", "2026-02-21",
    # 清明节
    "2026-04-05", "2026-04-06", "2026-04-07",
    # 劳动节
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    # 端午节
    "2026-06-19", "2026-06-20", "2026-06-21",
    # 中秋节
    "2026-09-25", "2026-09-26", "2026-09-27",
    # 国庆
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
    "2026-10-05", "2026-10-06", "2026-10-07",
}

ALL_HOLIDAYS = HOLIDAYS_2025 | HOLIDAYS_2026


def is_trading_day(date: datetime.date | None = None) -> bool:
    """Check if a given date is an A-share trading day.

    A trading day is:
    - Not Saturday or Sunday
    - Not a public holiday
    """
    if date is None:
        date = datetime.date.today()

    # Weekend check
    if date.weekday() >= 5:  # 5=Saturday, 6=Sunday
        return False

    # Holiday check
    date_str = date.strftime("%Y-%m-%d")
    if date_str in ALL_HOLIDAYS:
        return False

    return True


def is_trading_time() -> bool:
    """Check if current time is within A-share trading hours.

    Trading hours (Beijing Time, UTC+8):
    - Morning: 09:30 - 11:30
    - Afternoon: 13:00 - 15:00
    """
    now = datetime.datetime.now()
    if not is_trading_day(now.date()):
        return False

    time_part = now.time()
    morning_start = datetime.time(9, 30)
    morning_end = datetime.time(11, 30)
    afternoon_start = datetime.time(13, 0)
    afternoon_end = datetime.time(15, 0)

    return (morning_start <= time_part <= morning_end or
            afternoon_start <= time_part <= afternoon_end)


def next_trading_day(date: datetime.date | None = None) -> datetime.date:
    """Get the next trading day after the given date."""
    if date is None:
        date = datetime.date.today()

    current = date + datetime.timedelta(days=1)
    # Safety: don't search more than 30 days ahead
    for _ in range(30):
        if is_trading_day(current):
            return current
        current += datetime.timedelta(days=1)
    raise RuntimeError("Could not find next trading day within 30 days")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    import argparse
    p = argparse.ArgumentParser(description="Check Chinese A-share trading calendar")
    p.add_argument("action", choices=["today", "check", "next"], nargs="?", default="today")
    p.add_argument("--date", type=str, help="Date in YYYY-MM-DD format (for 'check')")
    args = p.parse_args(argv)

    if args.action == "today":
        result = is_trading_day()
        print(f"今天 {'是' if result else '不是'}交易日")
        return 0 if result else 1

    elif args.action == "check":
        if not args.date:
            print("Error: --date required for 'check' action", file=sys.stderr)
            return 1
        date = datetime.datetime.strptime(args.date, "%Y-%m-%d").date()
        result = is_trading_day(date)
        print(f"{args.date} {'是' if result else '不是'}交易日")
        return 0 if result else 1

    elif args.action == "next":
        next_day = next_trading_day()
        print(f"下一个交易日: {next_day.isoformat()}")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
