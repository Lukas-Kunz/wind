import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.fetch_ecb_exchange_rates import (
    combine_exchange_rates,
    parse_rate_csv,
    update_exchange_rate_database,
)


class FetchEcbExchangeRatesTests(unittest.TestCase):
    def test_parses_daily_rates_and_rejects_invalid_values(self):
        rates = parse_rate_csv(
            "TIME_PERIOD,OBS_VALUE\n"
            "2026-12-17,0.9302\n"
            "2026-12-18,0.9293\n"
        )

        self.assertEqual(rates, {
            "2026-12-17": 0.9302,
            "2026-12-18": 0.9293,
        })
        with self.assertRaisesRegex(ValueError, "no usable exchange rates"):
            parse_rate_csv("TIME_PERIOD,OBS_VALUE\n")
        with self.assertRaisesRegex(ValueError, "invalid exchange rate"):
            parse_rate_csv("TIME_PERIOD,OBS_VALUE\n2026-12-18,0\n")

    def test_combines_only_dates_with_both_currency_rates(self):
        records = combine_exchange_rates(
            {"2026-12-17": 0.9302, "2026-12-18": 0.9293},
            {"2026-12-18": 1.0704},
        )

        self.assertEqual(records, [{
            "rate_date": "2026-12-18",
            "chf_per_eur": 0.9293,
            "usd_per_eur": 1.0704,
        }])
        with self.assertRaisesRegex(ValueError, "no matching"):
            combine_exchange_rates({"2026-12-17": 0.93}, {"2026-12-18": 1.07})

    def test_caches_daily_rates_and_skips_repeated_fetches(self):
        now = datetime(2026, 12, 18, 21, 40, tzinfo=timezone.utc)
        chf_csv = (
            "TIME_PERIOD,OBS_VALUE\n"
            "2026-12-17,0.9302\n"
            "2026-12-18,0.9293\n"
        )
        usd_csv = (
            "TIME_PERIOD,OBS_VALUE\n"
            "2026-12-17,1.0711\n"
            "2026-12-18,1.0704\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "electricity_prices.sqlite")
            with patch(
                "scripts.fetch_ecb_exchange_rates.fetch_rate_csv",
                side_effect=[chf_csv, usd_csv],
            ) as fetch_rates:
                result = update_exchange_rate_database(database, now)

            self.assertEqual(result, (2, "2026-12-17", "2026-12-18", True))
            self.assertEqual(fetch_rates.call_count, 2)

            with patch(
                "scripts.fetch_ecb_exchange_rates.fetch_rate_csv",
                side_effect=AssertionError("unexpected network fetch"),
            ):
                result = update_exchange_rate_database(database, now)

            self.assertEqual(result, (0, "cached", "cached", False))
            with closing(sqlite3.connect(database)) as connection:
                count, latest_rate = connection.execute(
                    """
                    SELECT COUNT(*), MAX(chf_per_eur)
                    FROM ecb_exchange_rates
                    """
                ).fetchone()
        self.assertEqual(count, 2)
        self.assertEqual(latest_rate, 0.9302)


if __name__ == "__main__":
    unittest.main()
