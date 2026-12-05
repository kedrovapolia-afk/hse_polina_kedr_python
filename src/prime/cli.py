"""Команды ДЗ-4."""

import argparse
import logging
import sys
from datetime import date
from pathlib import Path

from prime.hw4 import (
    PROJECT_ROOT,
    benchmark,
    print_weekly,
    refresh_cbr_rate,
    revenue_in_currency,
    save_weekly_csv,
    volume_study,
    weekly_report,
)


def main() -> None:
    parser = argparse.ArgumentParser(prog="prime-monitor")
    commands = parser.add_subparsers(dest="command", required=True)

    weekly = commands.add_parser("weekly", help="сверить базы и построить отчёт за вариант")
    weekly.add_argument("--variant", type=int, required=True)

    measure = commands.add_parser("benchmark", help="измерить одну базу в отдельном процессе")
    measure.add_argument("--storage", choices=("postgres", "clickhouse"), required=True)
    period = measure.add_mutually_exclusive_group(required=True)
    period.add_argument("--variant", type=int)
    period.add_argument("--start", type=date.fromisoformat)
    measure.add_argument("--end", type=date.fromisoformat)
    measure.add_argument("--repeats", type=int, default=3)
    measure.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    volume = commands.add_parser(
        "volume-study", help="сравнить базы на периодах разной длины в отдельных процессах"
    )
    volume.add_argument("--variant", type=int, required=True)
    volume.add_argument("--days", nargs="+", type=int, default=[7, 30, 90, 365])
    volume.add_argument("--repeats", type=int, default=5)

    refresh = commands.add_parser(
        "refresh-rate", help="обновить сохранённый курс из тестовой копии XML ЦБ"
    )
    refresh.add_argument("--date", type=date.fromisoformat, required=True)
    refresh.add_argument("--currency", choices=("USD", "CNY", "JPY"), required=True)
    refresh.add_argument("--xml-file", type=Path, required=True)
    refresh.add_argument(
        "--db-path",
        type=Path,
        default=PROJECT_ROOT / ".local" / "cbr_rates.sqlite3",
        help="локальная SQLite база курсов",
    )
    refresh.add_argument("--revenue-kopecks", type=int, required=True)

    args = parser.parse_args()
    Path("logs").mkdir(exist_ok=True)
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
            print(f"\\nCSV сохранён: {save_weekly_csv(rows)}")
        elif args.command == "benchmark":
            if args.start is not None and args.end is None:
                parser.error("--end обязателен вместе с --start")
            benchmark(
                args.storage,
                variant=args.variant,
                repeats=args.repeats,
                first=args.start,
                last=args.end,
                json_output=args.json,
            )
        elif args.command == "volume-study":
            volume_study(args.variant, args.days, args.repeats)
        else:
            result = refresh_cbr_rate(
                args.date, args.currency, args.xml_file, args.db_path
            )
            before = revenue_in_currency(args.revenue_kopecks, result["old_rate"])
            after = revenue_in_currency(args.revenue_kopecks, result["new_rate"])
            print(f"День запроса: {result['query_day']}; валюта: {result['currency']}")
            print(
                f"До: курс на {result['old_rate_day']} = {result['old_rate']} ₽; "
                f"выручка {before} {result['currency']}"
            )
            print(
                f"После: курс на {result['new_rate_day']} = {result['new_rate']} ₽; "
                f"выручка {after} {result['currency']}"
            )
            print(f"Записей с этим ключом после обновления: {result['matching_records']}")
    except Exception as exc:
        logging.getLogger("prime.hw4").exception("Команда завершилась с ошибкой")
        print(f"Ошибка: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
