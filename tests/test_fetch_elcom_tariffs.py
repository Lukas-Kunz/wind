import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from scripts.fetch_elcom_tariffs import (
    STATIONS,
    parse_current_period,
    parse_tariff_payload,
    update_tariff_database,
)


class FetchElcomTariffsTests(unittest.TestCase):
    def setUp(self):
        observations = []
        for municipality_id in STATIONS.values():
            if municipality_id == 37:
                continue
            observations.append({
                "period": "2027",
                "municipality": str(municipality_id),
                "municipalityLabel": f"Municipality {municipality_id}",
                "operatorLabel": "EKZ",
                "category": "H4",
                "value": 23.872,
                "coverageRatio": 1.0,
            })
        observations.extend([
            {
                "period": "2027",
                "municipality": "37",
                "municipalityLabel": "Ossingen",
                "operatorLabel": "Operator A",
                "category": "H4",
                "value": 20.0,
                "coverageRatio": 0.25,
            },
            {
                "period": "2027",
                "municipality": "37",
                "municipalityLabel": "Ossingen",
                "operatorLabel": "Operator B",
                "category": "H4",
                "value": 30.0,
                "coverageRatio": 0.75,
            },
        ])
        self.payload = {"data": {"observations": observations}}

    def test_reads_current_tariff_period_from_elcom_page(self):
        html = (
            '<script id="__RUNTIME_ENV__" type="application/json">'
            '{"CURRENT_PERIOD":"2027"}</script>'
        )

        self.assertEqual(parse_current_period(html), "2027")
        with self.assertRaisesRegex(ValueError, "missing its tariff-period metadata"):
            parse_current_period("<html></html>")

    def test_parses_weighted_municipal_tariffs(self):
        records = parse_tariff_payload(self.payload, "2027")
        by_station = {record["station"]: record for record in records}

        self.assertEqual(len(records), 3)
        self.assertEqual(by_station["Ossingen"]["price_rp_kwh"], 27.5)
        self.assertEqual(
            by_station["Ossingen"]["operators"],
            "Operator A; Operator B",
        )
        self.assertEqual(by_station["Rickenbach"]["price_rp_kwh"], 23.872)

    def test_rejects_missing_municipal_tariffs(self):
        payload = {
            "data": {
                "observations": [
                    observation for observation in self.payload["data"]["observations"]
                    if observation["municipality"] != "298"
                ]
            }
        }

        with self.assertRaisesRegex(ValueError, "no 2027 H4 tariff"):
            parse_tariff_payload(payload, "2027")

    def test_caches_tariffs_and_skips_repeated_monthly_fetch(self):
        now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "electricity_prices.sqlite")
            with (
                patch(
                    "scripts.fetch_elcom_tariffs.fetch_current_period",
                    return_value="2027",
                ) as fetch_period,
                patch(
                    "scripts.fetch_elcom_tariffs.fetch_tariff_payload",
                    return_value=self.payload,
                ) as fetch_payload,
            ):
                saved, period, refreshed = update_tariff_database(database, now)

            self.assertEqual((saved, period, refreshed), (3, "2027", True))
            fetch_period.assert_called_once_with()
            fetch_payload.assert_called_once_with("2027")

            with patch(
                "scripts.fetch_elcom_tariffs.fetch_current_period",
                side_effect=AssertionError("unexpected network fetch"),
            ):
                result = update_tariff_database(database, now)

            self.assertEqual(result, (0, "cached", False))
            with closing(sqlite3.connect(database)) as connection:
                count, value = connection.execute(
                    """
                    SELECT COUNT(*), MAX(price_rp_kwh)
                    FROM elcom_household_tariffs
                    """
                ).fetchone()
        self.assertEqual(count, 3)
        self.assertEqual(value, 27.5)


if __name__ == "__main__":
    unittest.main()
