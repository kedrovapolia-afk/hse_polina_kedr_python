"""Команды ДЗ-4."""

import argparse
import logging
import sys
from pathlib import Path

from prime.hw4 import benchmark, print_weekly, save_weekly_csv, weekly_report


def main() -> None:
    parser = argparse.ArgumentParser(prog="prime-monitor")
    commands = parser.add_subparsers(dest="command", required=True)

    weekly = commands.add_parser("weekly", help="сверить базы и построить отчёт за вариант")
    weekly.add_argument("--variant", type=int, required=True)

    measure = commands.add_parser("benchmark", help="измерить одну базу в отдельном процессе")
    measure.add_argument("--storage", choices=("postgres", "clickhouse"), required=True)
    measure.add_argument("--variant", type=int, required=True)
    measure.add_argument("--repeats", type=int, default=3)

    args = parser.parse_args()
    Path('logs').mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.FileHandler("logs/hw4.log", encoding="utf-8"), logging.StreamHandler()],
    )
    try:
        if args.command == "weekly":
            rows = weekly_report(args.variant)
            print_weekly(rows)
            print(f"\nCSV сохранён: {save_weekly_csv(rows)}")
        else:
            benchmark(args.storage, args.variant, args.repeats)
    except Exception as exc:
        logging.getLogger("prime.hw4").exception("Команда завершилась с ошибкой")
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
