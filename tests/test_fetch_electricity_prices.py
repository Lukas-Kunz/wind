import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.fetch_electricity_prices import (
    parse_price_payload,
    save_prices_to_database,
    update_price_database,
)


class FetchElectricityPricesTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            "license_info": "CC BY 4.0 from Bundesnetzagentur | SMARD.de",
            "unix_seconds": [
                1797465600,
                1797466500,
                1797467400,
                1797468300,
            ],
            "price": [-5.0, 0.0, 100.0, None],
            "unit": "EUR / MWh",
            "deprecated": False,
        }

    def test_parses_quarter_hour_prices_and_keeps_negative_values(self):
        records, license_info = parse_price_payload(self.payload)

        self.assertEqual(len(records), 3)
        self.assertEqual(records[0]["delivery_start_utc"], "2026-12-17T00:00:00Z")
        self.assertEqual(records[0]["price_eur_mwh"], -5.0)
        self.assertEqual(records[0]["interval_minutes"], 15)
        self.assertEqual(license_info, self.payload["license_info"])

    def test_rejects_malformed_price_responses(self):
        with self.assertRaisesRegex(ValueError, "different lengths"):
            parse_price_payload({**self.payload, "price": [1.0]})
        with self.assertRaisesRegex(ValueError, "Unexpected.*unit"):
            parse_price_payload({**self.payload, "unit": "CHF / MWh"})

    def test_saves_prices_and_updates_overlapping_intervals(self):
        records, license_info = parse_price_payload(self.payload)
        fetched_at = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "electricity_prices.sqlite")
            self.assertEqual(
                save_prices_to_database(records, license_info, database, fetched_at),
                3,
            )
            updated_records = [dict(record) for record in records]
            updated_records[0]["price_eur_mwh"] = -10.0
            fetched_at = datetime(2026, 12, 18, 12, 5, tzinfo=timezone.utc)
            self.assertEqual(
                save_prices_to_database(
                    updated_records, license_info, database, fetched_at
                ),
                3,
            )

            with sqlite3.connect(database) as connection:
                count, first_price, last_fetch, source, stored_license = (
                    connection.execute(
                        """
                        SELECT COUNT(*), MIN(price_eur_mwh), MAX(fetched_at_utc),
                               MAX(source), MAX(license_info)
                        FROM day_ahead_prices
                        """
                    ).fetchone()
                )

        self.assertEqual(count, 3)
        self.assertEqual(first_price, -10.0)
        self.assertEqual(last_fetch, "2026-12-18T12:05:00Z")
        self.assertEqual(source, "Energy-Charts API, bidding zone CH")
        self.assertEqual(stored_license, license_info)

    def test_backfills_prices_to_the_oldest_wind_measurement_once(self):
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            wind_database = str(Path(temp_dir) / "measurements.sqlite")
            price_database = str(Path(temp_dir) / "electricity_prices.sqlite")
            with closing(sqlite3.connect(wind_database)) as connection:
                connection.execute("CREATE TABLE measurements (fetched_at TEXT)")
                connection.executemany(
                    "INSERT INTO measurements VALUES (?)",
                    [
                        ("2026-12-11T00:00:00+00:00",),
                        ("2026-12-18T11:45:00+00:00",),
                    ],
                )
                connection.commit()
            save_prices_to_database(
                [{
                    "delivery_start_utc": "2026-12-16T12:00:00Z",
                    "price_eur_mwh": 50.0,
                    "interval_minutes": 15,
                }],
                self.payload["license_info"],
                price_database,
                now,
            )

            def payload_for(start, _end):
                start_seconds = int(start.timestamp())
                return {
                    "license_info": self.payload["license_info"],
                    "unix_seconds": [start_seconds, start_seconds + 900],
                    "price": [10.0, 20.0],
                    "unit": "EUR/MWh",
                }

            with patch(
                "scripts.fetch_electricity_prices.fetch_price_payload",
                side_effect=payload_for,
            ) as fetch:
                update_price_database(
                    price_database,
                    now,
                    wind_database=wind_database,
                )

            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                fetch.call_args_list[1].args,
                (
                    datetime(2026, 12, 11, 0, tzinfo=timezone.utc),
                    datetime(2026, 12, 16, 12, tzinfo=timezone.utc),
                ),
            )
            with closing(sqlite3.connect(price_database)) as connection:
                earliest_price, count = connection.execute(
                    """
                    SELECT MIN(delivery_start_utc), COUNT(*)
                    FROM day_ahead_prices
                    """
                ).fetchone()
            self.assertEqual(earliest_price, "2026-12-11T00:00:00Z")
            self.assertEqual(count, 4)

            with patch(
                "scripts.fetch_electricity_prices.fetch_price_payload",
                side_effect=payload_for,
            ) as fetch:
                update_price_database(
                    price_database,
                    now,
                    wind_database=wind_database,
                )
            self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
