"""ДЗ-4: недельная выручка, курсы ЦБ и сравнение PostgreSQL с ClickHouse."""

from __future__ import annotations

import csv
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median
from typing import Any

import clickhouse_connect
import requests
from dotenv import find_dotenv, load_dotenv
from sqlalchemy import text

from prime.config import get_engine

log = logging.getLogger("prime.hw4")
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CBR_URL = "https://www.cbr.ru/scripts/XML_daily.asp"
CURRENCIES = ("USD", "CNY", "JPY")


def variant_period(variant: int) -> tuple[date, date, str]:
    """Вернуть начало, конец (включительно) и валюту по номеру варианта."""
    if variant < 1:
        raise ValueError("Номер варианта должен быть положительным")
    first = date(2025, 4, 7) + timedelta(days=variant - 1)
    return first, first + timedelta(days=6), CURRENCIES[(variant - 1) % len(CURRENCIES)]


def _bounds(first: date, last: date) -> tuple[datetime, datetime]:
    start = datetime.combine(first, datetime_time.min, tzinfo=timezone.utc)
    end = datetime.combine(last + timedelta(days=1), datetime_time.min, tzinfo=timezone.utc)
    return start, end


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _kopecks(amount: Any) -> int:
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _normalize(rows: list[dict[str, Any]], first: date, last: date) -> list[dict[str, Any]]:
    by_day: dict[date, dict[str, Any]] = {}
    for row in rows:
        day = _as_date(row["day"])
        by_day[day] = {
            "day": day,
            "attempts": int(row["attempts"]),
            "successful": int(row["successful"]),
            "revenue_kopecks": int(row["revenue_kopecks"]),
        }
    return [
        by_day.get(day, {
            "day": day,
            "attempts": 0,
            "successful": 0,
            "revenue_kopecks": 0,
        })
        for day in (first + timedelta(days=i) for i in range((last - first).days + 1))
    ]


POSTGRES_SQL = text("""
    SELECT
        (paid_at AT TIME ZONE 'UTC')::date AS day,
        COUNT(*) AS attempts,
        COUNT(*) FILTER (WHERE status = 'success') AS successful,
        COALESCE(
            ROUND(SUM(amount) FILTER (WHERE status = 'success') * 100),
            0
        )::bigint AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= :start AND paid_at < :end
    GROUP BY 1
    ORDER BY 1
""")

CLICKHOUSE_SQL = """
    SELECT
        toDate(toTimeZone(paid_at, 'UTC')) AS day,
        count() AS attempts,
        countIf(status = 'success') AS successful,
        toInt64(round(sumIf(amount, status = 'success') * 100, 0)) AS revenue_kopecks
    FROM prime.payments
    WHERE paid_at >= toDateTime64({start: String}, 6, 'UTC')
      AND paid_at < toDateTime64({end: String}, 6, 'UTC')
    GROUP BY day
    ORDER BY day
"""


def open_clickhouse():
    """Подключиться к ClickHouse через TLS, не выводя секреты."""
    load_dotenv(find_dotenv(usecwd=True))
    host = os.getenv("CH_HOST")
    user = os.getenv("CH_USER")
    password = os.getenv("CH_PASSWORD")
    if not host or not user or not password:
        raise RuntimeError("Укажите CH_HOST, CH_USER и CH_PASSWORD в локальном .env")
    try:
        port = int(os.getenv("CH_PORT", "8443"))
    except ValueError as exc:
        raise RuntimeError("CH_PORT должен быть числом") from exc
    database = os.getenv("CH_DATABASE") or "prime"
    return clickhouse_connect.get_client(
        host=host,
        port=port,
        username=user,
        password=password,
        database=database,
        secure=True,
    )


def postgres_rows(connection, first: date, last: date) -> list[dict[str, Any]]:
    start, end = _bounds(first, last)
    result = connection.execute(POSTGRES_SQL, {"start": start, "end": end}).mappings().all()
    return _normalize([dict(row) for row in result], first, last)


def clickhouse_rows(client, first: date, last: date) -> list[dict[str, Any]]:
    start, end = _bounds(first, last)
    parameters = {
        "start": start.strftime("%Y-%m-%d %H:%M:%S"),
        "end": end.strftime("%Y-%m-%d %H:%M:%S"),
    }
    result = client.query(CLICKHOUSE_SQL, parameters=parameters)
    rows = [
        dict(zip(("day", "attempts", "successful", "revenue_kopecks"), row))
        for row in result.result_rows
    ]
    return _normalize(rows, first, last)


def compare_rows(pg_rows: list[dict[str, Any]], ch_rows: list[dict[str, Any]]) -> None:
    for pg, ch in zip(pg_rows, ch_rows, strict=True):
        fields = ("attempts", "successful", "revenue_kopecks")
        differences = {field: (pg[field], ch[field]) for field in fields if pg[field] != ch[field]}
        if differences:
            raise RuntimeError(
                f"Расхождение за {pg['day']}: PostgreSQL и ClickHouse: {differences}"
            )


def _rate_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.execute("""
        CREATE TABLE IF NOT EXISTS cbr_rates (
            query_day TEXT NOT NULL,
            currency TEXT NOT NULL,
            rate_day TEXT NOT NULL,
            rub_per_unit TEXT NOT NULL,
            PRIMARY KEY (query_day, currency)
        )
    """)
    return connection


def parse_cbr_xml(content: bytes, currency: str) -> tuple[date, Decimal]:
    """Проверить XML ЦБ и получить курс за одну единицу валюты."""
    root = ET.fromstring(content)
    rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    item = next(node for node in root.findall("Valute") if node.findtext("CharCode") == currency)
    nominal = Decimal(item.findtext("Nominal", "").replace(",", "."))
    value = Decimal(item.findtext("Value", "").replace(",", "."))
    rate = Decimal(item.findtext("VunitRate", "").replace(",", "."))
    if nominal <= 0 or value <= 0 or rate <= 0:
        raise ValueError("Номинал и курс должны быть положительными")
    calculated = (value / nominal).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if calculated != rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP):
        raise ValueError("VunitRate не совпадает с Value / Nominal")
    return rate_day, rate


def revenue_in_currency(revenue_kopecks: int, rub_per_unit: Decimal) -> Decimal:
    """Перевести рублёвую выручку в валюту и округлить до копеек."""
    return (Decimal(revenue_kopecks) / 100 / rub_per_unit).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def get_cbr_rate(
    query_day: date,
    currency: str,
    db_path: Path | None = None,
    *,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Вернуть сохранённый курс или получить его от ЦБ; при сбое вернуть причину."""
    path = db_path or PROJECT_ROOT / ".local" / "cbr_rates.sqlite3"
    with _rate_db(path) as connection:
        saved = connection.execute(
            "SELECT rate_day, rub_per_unit FROM cbr_rates WHERE query_day=? AND currency=?",
            (query_day.isoformat(), currency),
        ).fetchone()
    if saved:
        return {
            "rate_day": date.fromisoformat(saved[0]),
            "rub_per_unit": Decimal(saved[1]),
            "reason": "",
        }

    last_reason = ""
    for attempt in range(1, 4):
        try:
            response = requests.get(
                CBR_URL,
                params={"date_req": query_day.strftime("%d/%m/%Y")},
                timeout=5,
            )
        except requests.RequestException as exc:
            last_reason = f"{type(exc).__name__}: {exc}"
            retryable = True
        else:
            status = response.status_code
            if status == 403:
                return {"rate_day": None, "rub_per_unit": None, "reason": "HTTP 403"}
            if status == 429 or status >= 500:
                last_reason = f"HTTP {status}"
                retryable = True
            elif status != 200:
                return {"rate_day": None, "rub_per_unit": None, "reason": f"HTTP {status}"}
            else:
                try:
                    rate_day, rate = parse_cbr_xml(response.content, currency)
                except (ET.ParseError, KeyError, StopIteration, ValueError) as exc:
                    return {
                        "rate_day": None,
                        "rub_per_unit": None,
                        "reason": f"Некорректный ответ ЦБ: {type(exc).__name__}",
                    }
                with _rate_db(path) as connection:
                    connection.execute(
                        """INSERT OR REPLACE INTO cbr_rates
                           (query_day, currency, rate_day, rub_per_unit)
                           VALUES (?, ?, ?, ?)""",
                        (query_day.isoformat(), currency, rate_day.isoformat(), str(rate)),
                    )
                return {"rate_day": rate_day, "rub_per_unit": rate, "reason": ""}

        log.warning("ЦБ: %s, попытка %d/3: %s", query_day, attempt, last_reason)
        if not retryable or attempt == 3:
            break
        sleep_fn(1)

    return {"rate_day": None, "rub_per_unit": None, "reason": last_reason}


def refresh_cbr_rate(
    query_day: date,
    currency: str,
    xml_path: Path,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Заменить сохранённый курс из проверенной копии XML, сохранив тот же ключ."""
    path = db_path or PROJECT_ROOT / ".local" / "cbr_rates.sqlite3"
    rate_day, new_rate = parse_cbr_xml(xml_path.read_bytes(), currency)
    with _rate_db(path) as connection:
        old = connection.execute(
            "SELECT rate_day, rub_per_unit FROM cbr_rates WHERE query_day=? AND currency=?",
            (query_day.isoformat(), currency),
        ).fetchone()
        if old is None:
            raise ValueError(f"В кеше нет курса {currency} для {query_day}; нечего обновлять")
        connection.execute(
            """INSERT OR REPLACE INTO cbr_rates
               (query_day, currency, rate_day, rub_per_unit)
               VALUES (?, ?, ?, ?)""",
            (query_day.isoformat(), currency, rate_day.isoformat(), str(new_rate)),
        )
        count = connection.execute(
            "SELECT COUNT(*) FROM cbr_rates WHERE query_day=? AND currency=?",
            (query_day.isoformat(), currency),
        ).fetchone()[0]
    return {
        "query_day": query_day,
        "currency": currency,
        "old_rate_day": date.fromisoformat(old[0]),
        "old_rate": Decimal(old[1]),
        "new_rate_day": rate_day,
        "new_rate": new_rate,
        "matching_records": count,
    }


def weekly_report(variant: int) -> list[dict[str, Any]]:
    first, last, currency = variant_period(variant)
    log.info("ДЗ-4, вариант %d: %s—%s, валюта %s", variant, first, last, currency)

    with get_engine().connect() as connection:
        pg_rows = postgres_rows(connection, first, last)
    client = open_clickhouse()
    try:
        ch_rows = clickhouse_rows(client, first, last)
    finally:
        client.close()

    compare_rows(pg_rows, ch_rows)
    log.info("Сверка PostgreSQL и ClickHouse пройдена: 7 дат")

    report_rows = []
    for row in pg_rows:
        rate = get_cbr_rate(row["day"], currency)
        amount = None
        if rate["rub_per_unit"] is not None:
            amount = revenue_in_currency(row["revenue_kopecks"], rate["rub_per_unit"])
        report_rows.append({
            **row,
            "currency": currency,
            "rate_day": rate["rate_day"],
            "rub_per_unit": rate["rub_per_unit"],
            "revenue_currency": amount,
            "rate_reason": rate["reason"],
        })
    return report_rows


def save_weekly_csv(rows: list[dict[str, Any]], path: Path | None = None) -> Path:
    output = path or PROJECT_ROOT / "out" / "hw4_weekly.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = (
        "day", "attempts", "successful", "revenue_kopecks", "currency",
        "rate_day", "rub_per_unit", "revenue_currency", "rate_reason",
    )
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({
                **row,
                "day": row["day"].isoformat(),
                "rate_day": row["rate_day"].isoformat() if row["rate_day"] else "",
                "rub_per_unit": str(row["rub_per_unit"]) if row["rub_per_unit"] is not None else "",
                "revenue_currency": str(row["revenue_currency"]) if row["revenue_currency"] is not None else "",
            })
    return output


def print_weekly(rows: list[dict[str, Any]]) -> None:
    print("День       Попытки  Успешные  Выручка, коп.  Валюта  Дата курса  ₽/ед.      Выручка, вал.")
    for row in rows:
        date_label = row["rate_day"].isoformat() if row["rate_day"] else "—"
        rate_label = str(row["rub_per_unit"]) if row["rub_per_unit"] is not None else "—"
        revenue_label = str(row["revenue_currency"]) if row["revenue_currency"] is not None else "—"
        note = f" ({row['rate_reason']})" if row["rate_reason"] else ""
        print(
            f"{row['day']}  {row['attempts']:>7}  {row['successful']:>9}  "
            f"{row['revenue_kopecks']:>13}  {row['currency']:>6}  {date_label:>10}  "
            f"{rate_label:>9}  {revenue_label:>13}{note}"
        )


def peak_mib() -> float:
    """Пиковая резидентная память текущего процесса в МиБ."""
    if sys.platform == "win32":
        import psutil
        return psutil.Process().memory_info().peak_wset / 2**20
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 2**10)


def benchmark(
    storage: str,
    variant: int | None = None,
    repeats: int = 3,
    first: date | None = None,
    last: date | None = None,
    json_output: bool = False,
) -> dict[str, Any]:
    if repeats < 3:
        raise ValueError("Для замера нужно минимум три повтора")
    if variant is not None:
        if first is not None or last is not None:
            raise ValueError("Используйте либо вариант, либо даты периода")
        first, last, _ = variant_period(variant)
    elif first is None or last is None:
        raise ValueError("Передайте вариант или обе даты --start и --end")
    if first is None or last is None or first > last:
        raise ValueError("Начало периода должно быть не позже конца")

    timings: list[float] = []
    if storage == "postgres":
        with get_engine().connect() as connection:
            sample_rows = postgres_rows(connection, first, last)  # прогрев
            for _ in range(repeats):
                started = time.perf_counter()
                current_rows = postgres_rows(connection, first, last)
                timings.append((time.perf_counter() - started) * 1000)
                compare_rows(sample_rows, current_rows)
    elif storage == "clickhouse":
        client = open_clickhouse()
        try:
            sample_rows = clickhouse_rows(client, first, last)  # прогрев
            for _ in range(repeats):
                started = time.perf_counter()
                current_rows = clickhouse_rows(client, first, last)
                timings.append((time.perf_counter() - started) * 1000)
                compare_rows(sample_rows, current_rows)
        finally:
            client.close()
    else:
        raise ValueError("Хранилище должно быть postgres или clickhouse")

    result = {
        "storage": storage,
        "start": first.isoformat(),
        "end": last.isoformat(),
        "times_ms": timings,
        "median_ms": median(timings),
        "peak_mib": peak_mib(),
        "rows": [{**row, "day": row["day"].isoformat()} for row in sample_rows],
    }
    if json_output:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"{storage}: период {first}—{last}")
        print(f"Повторы, мс = " + ", ".join(f"{value:.2f}" for value in timings))
        print(f"Медиана: {result['median_ms']:.2f} мс; пик памяти Python: {result['peak_mib']:.2f} МиБ")
    return result


def volume_study(variant: int, periods: list[int], repeats: int = 5) -> list[dict[str, Any]]:
    """Сравнить объёмы в отдельных процессах Python и сверить результаты баз."""
    if len(periods) < 2 or any(days < 1 for days in periods):
        raise ValueError("Для исследования укажите минимум два положительных периода")
    if len(set(periods)) != len(periods):
        raise ValueError("Длина периода не должна повторяться")
    first, _, _ = variant_period(variant)
    reports: list[dict[str, Any]] = []

    for days in periods:
        last = first + timedelta(days=days - 1)
        measurements: dict[str, dict[str, Any]] = {}
        for storage in ("postgres", "clickhouse"):
            command = [
                sys.executable, "-m", "prime.cli", "benchmark",
                "--storage", storage,
                "--start", first.isoformat(),
                "--end", last.isoformat(),
                "--repeats", str(repeats),
                "--json",
            ]
            completed = subprocess.run(
                command, cwd=PROJECT_ROOT, capture_output=True, text=True, check=True
            )
            measurements[storage] = json.loads(completed.stdout)

        pg_rows = _normalize(measurements["postgres"]["rows"], first, last)
        ch_rows = _normalize(measurements["clickhouse"]["rows"], first, last)
        compare_rows(pg_rows, ch_rows)
        reports.append({
            "days": days,
            "start": first,
            "end": last,
            "postgres": {key: value for key, value in measurements["postgres"].items() if key != "rows"},
            "clickhouse": {key: value for key, value in measurements["clickhouse"].items() if key != "rows"},
            "results_match": True,
        })

    output = PROJECT_ROOT / "out" / "volume_study.csv"
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8-sig") as file:
        fields = (
            "days", "start", "end", "postgres_times_ms", "postgres_median_ms",
            "postgres_peak_mib", "clickhouse_times_ms", "clickhouse_median_ms",
            "clickhouse_peak_mib", "results_match",
        )
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for row in reports:
            writer.writerow({
                "days": row["days"],
                "start": row["start"].isoformat(),
                "end": row["end"].isoformat(),
                "postgres_times_ms": "; ".join(f"{v:.2f}" for v in row["postgres"]["times_ms"]),
                "postgres_median_ms": f"{row['postgres']['median_ms']:.2f}",
                "postgres_peak_mib": f"{row['postgres']['peak_mib']:.2f}",
                "clickhouse_times_ms": "; ".join(f"{v:.2f}" for v in row["clickhouse"]["times_ms"]),
                "clickhouse_median_ms": f"{row['clickhouse']['median_ms']:.2f}",
                "clickhouse_peak_mib": f"{row['clickhouse']['peak_mib']:.2f}",
                "results_match": row["results_match"],
            })

    print("Дней | Период | PostgreSQL повторы (мс) | медиана | МиБ | ClickHouse повторы (мс) | медиана | МиБ")
    for row in reports:
        pg, ch = row["postgres"], row["clickhouse"]
        pg_times = ", ".join(f"{value:.2f}" for value in pg["times_ms"])
        ch_times = ", ".join(f"{value:.2f}" for value in ch["times_ms"])
        print(
            f"{row['days']} | {row['start']}—{row['end']} | {pg_times} | "
            f"{pg['median_ms']:.2f} | {pg['peak_mib']:.2f} | {ch_times} | "
            f"{ch['median_ms']:.2f} | {ch['peak_mib']:.2f} | совпали"
        )
    print(f"Подробные замеры сохранены: {output}")
    return reports
