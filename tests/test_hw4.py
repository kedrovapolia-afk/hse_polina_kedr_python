"""Офлайн-проверки кеша и повторов API ЦБ."""

import tempfile
import unittest
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

import requests

from prime.hw4 import get_cbr_rate, weekly_report


XML_USD = """<?xml version="1.0" encoding="windows-1251"?>
<ValCurs Date="12.04.2025" name="Foreign Currency Market">
  <Valute ID="R01235"><NumCode>840</NumCode><CharCode>USD</CharCode>
  <Nominal>1</Nominal><Name>Доллар США</Name><Value>90,0000</Value>
  <VunitRate>90,0000</VunitRate></Valute>
</ValCurs>""".encode("windows-1251")


def response(status: int, content: bytes = b"") -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = content
    result.url = "https://www.cbr.ru/scripts/XML_daily.asp"
    return result


class CbrRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "rates.sqlite3"
        self.day = date(2025, 4, 13)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_503_retries_three_times_and_leaves_rate_missing(self) -> None:
        with patch("prime.hw4.requests.get", return_value=response(503)) as get:
            result = get_cbr_rate(self.day, "USD", self.db, sleep_fn=lambda _: None)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(result["reason"], "HTTP 503")
        self.assertIsNone(result["rub_per_unit"])

    def test_missing_day_is_retried_later_then_saved(self) -> None:
        with patch(
            "prime.hw4.requests.get",
            side_effect=[response(503), response(200, XML_USD)],
        ) as get:
            result = get_cbr_rate(self.day, "USD", self.db, sleep_fn=lambda _: None)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(result["rate_day"], date(2025, 4, 12))
        self.assertEqual(str(result["rub_per_unit"]), "90.0000")

    def test_saved_rate_needs_no_request(self) -> None:
        with patch("prime.hw4.requests.get", return_value=response(200, XML_USD)) as get:
            first = get_cbr_rate(self.day, "USD", self.db, sleep_fn=lambda _: None)
            second = get_cbr_rate(self.day, "USD", self.db, sleep_fn=lambda _: None)
        self.assertEqual(first, second)
        self.assertEqual(get.call_count, 1)

    def test_403_is_not_retried(self) -> None:
        with patch("prime.hw4.requests.get", return_value=response(403)) as get:
            result = get_cbr_rate(self.day, "USD", self.db, sleep_fn=lambda _: None)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(result["reason"], "HTTP 403")

    def test_weekly_report_keeps_ruble_rows_when_rate_is_missing(self) -> None:
        first = date(2025, 4, 26)
        rows = [
            {
                "day": first + timedelta(days=index),
                "attempts": 10,
                "successful": 8,
                "revenue_kopecks": 12_345,
            }
            for index in range(7)
        ]

        def rate_for_day(day: date, currency: str) -> dict:
            if day == first:
                return {
                    "rate_day": None,
                    "rub_per_unit": None,
                    "reason": "HTTP 503",
                }
            return {
                "rate_day": day,
                "rub_per_unit": Decimal("11"),
                "reason": "",
            }

        engine = SimpleNamespace(connect=lambda: nullcontext(object()))
        client = SimpleNamespace(close=lambda: None)
        with (
            patch("prime.hw4.get_engine", return_value=engine),
            patch("prime.hw4.postgres_rows", return_value=rows),
            patch("prime.hw4.open_clickhouse", return_value=client),
            patch("prime.hw4.clickhouse_rows", return_value=rows),
            patch("prime.hw4.get_cbr_rate", side_effect=rate_for_day),
        ):
            report = weekly_report(20)

        self.assertEqual(len(report), 7)
        self.assertEqual(report[0]["revenue_kopecks"], 12_345)
        self.assertEqual(report[0]["rate_reason"], "HTTP 503")
        self.assertIsNone(report[0]["revenue_currency"])
        self.assertEqual(report[1]["revenue_kopecks"], 12_345)


if __name__ == "__main__":
    unittest.main()
