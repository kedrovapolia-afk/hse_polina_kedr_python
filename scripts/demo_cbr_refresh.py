"""Демонстрация обновления одного курса в копии локального кеша."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from prime.hw4 import (
    PROJECT_ROOT,
    get_engine,
    postgres_rows,
    revenue_in_currency,
    variant_period,
)

SOURCE_DB = PROJECT_ROOT / ".local" / "cbr_rates.sqlite3"
DEMO_DB = PROJECT_ROOT / ".local" / "bonus_refresh_demo.sqlite3"
FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "cbr_rate_corrected.xml"
VARIANT = 20
TARGET_DAY = date(2025, 4, 26)
UPDATED_CURRENCY = "CNY"


def records(path: Path) -> dict[tuple[str, str], tuple[str, str]]:
    with sqlite3.connect(path) as connection:
        return {
            (query_day, currency): (rate_day, rate)
            for query_day, currency, rate_day, rate in connection.execute(
                "SELECT query_day, currency, rate_day, rub_per_unit FROM cbr_rates"
            )
        }


def main() -> None:
    if not SOURCE_DB.exists():
        raise FileNotFoundError("Сначала запустите weekly --variant 20, чтобы создать кеш ЦБ")
    shutil.copy2(SOURCE_DB, DEMO_DB)
    first, last, _ = variant_period(VARIANT)
    with get_engine().connect() as connection:
        ruble_rows = postgres_rows(connection, first, last)

    before_records = records(DEMO_DB)
    key = (TARGET_DAY.isoformat(), UPDATED_CURRENCY)
    if key not in before_records:
        raise RuntimeError(f"В кеше нет исходного курса для {key}")

    target_row = next(row for row in ruble_rows if row["day"] == TARGET_DAY)
    before_rate = Decimal(before_records[key][1])
    before_amount = revenue_in_currency(target_row["revenue_kopecks"], before_rate)

    command = [
        sys.executable,
        "-m",
        "prime.cli",
        "refresh-rate",
        "--date",
        TARGET_DAY.isoformat(),
        "--currency",
        UPDATED_CURRENCY,
        "--xml-file",
        str(FIXTURE),
        "--db-path",
        str(DEMO_DB),
        "--revenue-kopecks",
        str(target_row["revenue_kopecks"]),
    ]
    completed = subprocess.run(
        command, cwd=PROJECT_ROOT, capture_output=True, text=True, check=True
    )
    after_records = records(DEMO_DB)
    after_rate = Decimal(after_records[key][1])

    changed_keys = [
        record_key for record_key in before_records
        if before_records[record_key] != after_records[record_key]
    ]
    assert set(changed_keys) == {key}, f"Изменились неожиданные записи: {changed_keys}"
    assert len(before_records) == len(after_records)
    assert target_row["revenue_kopecks"] == 107_526_200

    print(completed.stdout, end="")
    print(f"Выручка до обновления: {before_amount} CNY")
    print(f"Выручка после обновления: {revenue_in_currency(target_row['revenue_kopecks'], after_rate)} CNY")
    print(f"Запись с ключом ({TARGET_DAY}, CNY): 1")
    print(f"Других строк кеша сохранено без изменений: {len(before_records) - 1}")
    print("Рублёвая выручка осталась 1 075 262,00 ₽; остальные дни не изменились.")
    print(f"Тестовая копия базы: {DEMO_DB}")


if __name__ == "__main__":
    main()
