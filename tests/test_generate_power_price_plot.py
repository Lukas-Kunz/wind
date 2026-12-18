import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree

from scripts.fetch_measurements import save_measurements_to_database
from scripts.generate_power_price_plot import (
    write_financial_comparison,
    write_financial_comparison_plot,
    write_power_price_plot,
    write_revenue_plot,
)

STATIONS = (
    "Ossingen",
    "Rickenbach",
    "Zünikon (Gemeinde Wiesendangen)",
)
STATION_COLORS = {
    "Ossingen": "#0077b6",
    "Rickenbach": "#d62828",
    "Zünikon (Gemeinde Wiesendangen)": "#2a9d8f",
}


class GeneratePowerPricePlotTests(unittest.TestCase):
    def test_plots_station_power_and_stepwise_prices_with_gap_breaks(self):
        readings_by_fetch = []
        for fetched_at, powers in (
            ("2026-12-11T19:00:00+00:00", (0.5, 1.0, 1.5)),
            ("2026-12-11T19:15:00+00:00", (0.7, 1.2, 1.7)),
            ("2026-12-18T19:00:00+00:00", (0.5, 1.0, 1.5)),
            ("2026-12-18T19:15:00+00:00", (0.7, 1.2, 1.7)),
            ("2026-12-18T20:00:00+00:00", (0.9, 1.4, 1.9)),
        ):
            readings_by_fetch.append([
                {
                    "fetched_at": fetched_at,
                    "station": station,
                    "observed_at": "2026-12-18 20:00:00",
                    "wind_speed": 5.0,
                    "wind_speed_unit": "m/s",
                    "wind_direction": None,
                    "active_power_mw": power,
                    "source_url": "https://example.com/measurements",
                }
                for station, power in zip(STATIONS, powers)
            ])

        with tempfile.TemporaryDirectory() as temp_dir:
            wind_database = str(Path(temp_dir) / "measurements.sqlite")
            price_database = str(Path(temp_dir) / "electricity_prices.sqlite")
            output = Path(temp_dir) / "power_and_price.svg"
            revenue_output = Path(temp_dir) / "estimated_revenue.svg"
            daily_revenue_output = Path(temp_dir) / "estimated_revenue_7d.svg"
            monthly_revenue_output = Path(temp_dir) / "estimated_revenue_12m.svg"
            financial_output = Path(temp_dir) / "financial_comparison.json"
            financial_plot_output = Path(temp_dir) / "financial_comparison.svg"
            turbine = {
                "rated_power_mw": 5.0,
                "rotor_diameter_m": 150.0,
                "estimation_method": "test model",
            }
            for readings in readings_by_fetch:
                save_measurements_to_database(readings, wind_database, turbine)
            with sqlite3.connect(price_database) as connection:
                connection.execute(
                    """
                    CREATE TABLE day_ahead_prices (
                        delivery_start_utc TEXT PRIMARY KEY,
                        price_eur_mwh REAL NOT NULL,
                        interval_minutes INTEGER NOT NULL,
                        fetched_at_utc TEXT NOT NULL,
                        source TEXT NOT NULL,
                        license_info TEXT NOT NULL
                    )
                    """
                )
                connection.executemany(
                    """
                    INSERT INTO day_ahead_prices VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            timestamp,
                            price,
                            15,
                            "2026-12-18T19:00:00Z",
                            "test source",
                            "test license",
                        )
                        for timestamp, price in (
                            ("2026-12-11T19:00:00Z", 30.0),
                            ("2026-12-18T19:00:00Z", -5.0),
                            ("2026-12-18T19:15:00Z", 50.0),
                            ("2026-12-18T19:30:00Z", 20.0),
                        )
                    ],
                )
                connection.execute(
                    """
                    CREATE TABLE elcom_household_tariffs (
                        period TEXT NOT NULL,
                        station TEXT NOT NULL,
                        municipality_id INTEGER NOT NULL,
                        municipality TEXT NOT NULL,
                        category TEXT NOT NULL,
                        product TEXT NOT NULL,
                        price_component TEXT NOT NULL,
                        price_rp_kwh REAL NOT NULL,
                        operators TEXT NOT NULL,
                        fetched_at_utc TEXT NOT NULL,
                        source TEXT NOT NULL,
                        PRIMARY KEY (period, station, category, product, price_component)
                    )
                    """
                )
                connection.executemany(
                    """
                    INSERT INTO elcom_household_tariffs VALUES (
                        '2027', ?, ?, ?, 'H4', 'standard', 'total', 23.872,
                        'EKZ', '2026-12-19T00:00:00Z', 'ElCom'
                    )
                    """,
                    [
                        ("Ossingen", 37, "Ossingen"),
                        ("Rickenbach", 225, "Rickenbach (ZH)"),
                        (
                            "Zünikon (Gemeinde Wiesendangen)",
                            298,
                            "Wiesendangen",
                        ),
                    ],
                )
                connection.execute(
                    """
                    CREATE TABLE ecb_exchange_rates (
                        rate_date TEXT PRIMARY KEY,
                        chf_per_eur REAL NOT NULL,
                        usd_per_eur REAL NOT NULL,
                        fetched_at_utc TEXT NOT NULL,
                        source TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO ecb_exchange_rates VALUES (
                        '2026-12-18', 0.9293, 1.0704,
                        '2026-12-18T21:00:00Z', 'ECB'
                    )
                    """
                )

            write_power_price_plot(
                wind_database,
                price_database,
                str(output),
            )
            write_revenue_plot(
                wind_database,
                price_database,
                str(revenue_output),
            )
            write_revenue_plot(
                wind_database,
                price_database,
                str(daily_revenue_output),
                period="7d",
            )
            write_revenue_plot(
                wind_database,
                price_database,
                str(monthly_revenue_output),
                period="12m",
            )
            financial_data = write_financial_comparison(
                wind_database,
                price_database,
                str(financial_output),
            )
            write_financial_comparison_plot(
                financial_data,
                str(financial_plot_output),
            )
            root = ElementTree.parse(output).getroot()
            revenue_root = ElementTree.parse(revenue_output).getroot()
            daily_revenue_root = ElementTree.parse(daily_revenue_output).getroot()
            monthly_revenue_root = ElementTree.parse(monthly_revenue_output).getroot()
            stored_financial_data = json.loads(
                financial_output.read_text(encoding="utf-8")
            )
            financial_plot_root = ElementTree.parse(
                financial_plot_output
            ).getroot()

        svg = "{http://www.w3.org/2000/svg}"
        power_lines = [
            element for element in root.iter(svg + "polyline")
            if element.get("class") == "power-series"
        ]
        self.assertEqual(len(power_lines), 3)
        self.assertEqual(
            {
                element.get("data-station"): element.get("stroke")
                for element in power_lines
            },
            STATION_COLORS,
        )
        self.assertEqual(len(power_lines[0].get("points", "").split()), 2)
        power_points = [
            element for element in root.iter(svg + "circle")
            if element.get("class") == "power-point"
        ]
        self.assertEqual(len(power_points), 3)
        price_paths = [
            element for element in root.iter(svg + "path")
            if element.get("class") == "price-series"
        ]
        self.assertEqual(len(price_paths), 1)
        self.assertEqual(price_paths[0].get("stroke"), "#6a4c93")
        self.assertEqual(
            len([element for element in root.iter(svg + "circle")
                 if element.get("class") == "price-point"]),
            3,
        )
        labels = [element.text for element in root.iter(svg + "text")]
        self.assertIn("Estimated power (MW)", labels)
        self.assertIn("Day-ahead price (EUR/MWh)", labels)
        self.assertIn("Time (Europe/Zurich)", labels)
        revenue_labels = [element.text for element in revenue_root.iter(svg + "text")]
        self.assertIn("Gross revenue per hour (EUR)", revenue_labels)
        self.assertIn("Hour starting (CET/CEST)", revenue_labels)
        self.assertIn("Ossingen · EUR -0.75 · 0.25 h valid", revenue_labels)
        self.assertTrue(any(
            "not profit or a full-day forecast."
            in (element.text or "")
            for element in revenue_root.iter(svg + "text")
        ))
        revenue_bars = [
            element for element in revenue_root.iter(svg + "rect")
            if element.get("class") == "revenue-bar"
        ]
        self.assertEqual(len(revenue_bars), 72)
        self.assertEqual(
            {station: sum(
                element.get("data-station") == station for element in revenue_bars
            ) for station in STATIONS},
            {station: 24 for station in STATIONS},
        )
        valid_bars = [
            element for element in revenue_bars
            if element.get("data-status") == "valid"
        ]
        self.assertEqual(len(valid_bars), 3)
        self.assertEqual(
            {element.get("data-station"): element.get("fill") for element in valid_bars},
            STATION_COLORS,
        )
        self.assertEqual(
            {element.get("data-station"): element.get("data-value") for element in valid_bars},
            {
                "Ossingen": "-0.750000",
                "Rickenbach": "-1.375000",
                "Zünikon (Gemeinde Wiesendangen)": "-2.000000",
            },
        )
        zero_line = next(
            element for element in revenue_root.iter(svg + "line")
            if element.get("class") == "zero-line"
        )
        zero_y = float(zero_line.get("y1"))
        self.assertTrue(all(
            float(element.get("y")) <= zero_y
            < float(element.get("y")) + float(element.get("height"))
            for element in valid_bars
        ))
        self.assertEqual(
            sum(element.get("data-status") == "missing" for element in revenue_bars),
            69,
        )
        self.assertTrue(
            any("EUR -0.75 gross spot-market value"
                in (element.find(svg + "title").text or "")
                for element in valid_bars)
        )
        for period_root, expected_count, expected_axis, expected_label in (
            (daily_revenue_root, 21, "Day (DD.MM.YYYY)", "17.12.2026"),
            (monthly_revenue_root, 36, "Month (MM.YYYY)", "12.2026"),
        ):
            period_bars = [
                element for element in period_root.iter(svg + "rect")
                if element.get("class") == "revenue-bar"
            ]
            self.assertEqual(len(period_bars), expected_count)
            self.assertEqual(
                sum(element.get("data-status") == "valid" for element in period_bars),
                3,
            )
            period_labels = [
                element.text for element in period_root.iter(svg + "text")
            ]
            self.assertIn(expected_axis, period_labels)
            self.assertIn(expected_label, period_labels)

        financial_rows = stored_financial_data["capture_price_periods"]["24h"]["stations"]
        self.assertEqual(len(financial_rows), 3)
        self.assertEqual(
            {row["name"]: row["capture_price_eur_mwh"] for row in financial_rows},
            {station: -5.0 for station in STATIONS},
        )
        self.assertEqual(
            {row["name"]: row["gross_market_value_eur"] for row in financial_rows},
            {
                "Ossingen": -0.75,
                "Rickenbach": -1.375,
                "Zünikon (Gemeinde Wiesendangen)": -2.0,
            },
        )
        self.assertEqual(
            stored_financial_data["household_tariffs"][0]["price_rp_kwh"],
            23.872,
        )
        self.assertEqual(
            stored_financial_data["household_tariffs"][0]["price_chf_mwh"],
            238.72,
        )
        self.assertEqual(
            stored_financial_data["lcoe_benchmark"]["weighted_average_usd_mwh"],
            46,
        )
        all_history = stored_financial_data["capture_price_periods"]["all"]
        self.assertEqual(
            all_history["window_start_utc"],
            "2026-12-11T19:00:00Z",
        )
        self.assertEqual(
            {row["name"] for row in all_history["stations"]},
            set(STATIONS),
        )
        for row in all_history["stations"]:
            self.assertAlmostEqual(row["capture_price_eur_mwh"], 12.5)
        svg = "{http://www.w3.org/2000/svg}"
        capture_bars = [
            element for element in financial_plot_root.iter(svg + "rect")
            if element.get("class") == "capture-price-bar"
        ]
        self.assertEqual(len(capture_bars), 3)
        self.assertEqual(
            {element.get("data-station") for element in capture_bars},
            set(STATIONS),
        )
        capture_by_station = {
            element.get("data-station"): float(element.get("data-value-chf-mwh"))
            for element in capture_bars
        }
        self.assertAlmostEqual(
            capture_by_station["Ossingen"],
            12.5 * 0.9293,
        )
        lcoe_range = next(
            element for element in financial_plot_root.iter(svg + "rect")
            if element.get("class") == "lcoe-range"
        )
        self.assertLess(
            float(lcoe_range.get("data-low-chf-mwh")),
            float(lcoe_range.get("data-high-chf-mwh")),
        )
        tariff_markers = [
            element for element in financial_plot_root.iter(svg + "polygon")
            if element.get("class") == "household-tariff-marker"
        ]
        self.assertEqual(len(tariff_markers), 3)
        lcoe_average = next(
            element for element in financial_plot_root.iter(svg + "polygon")
            if element.get("class") == "lcoe-average"
        )
        self.assertAlmostEqual(
            float(lcoe_average.get("data-value-chf-mwh")),
            46 * 0.9293 / 1.0704,
            delta=0.000001,
        )
        self.assertEqual(
            {
                float(element.get("data-value-chf-mwh"))
                for element in tariff_markers
            },
            {238.72},
        )
        financial_plot_text = [
            element.text or ""
            for element in financial_plot_root.iter(svg + "text")
        ]
        self.assertIn(
            "Profitability: encouraging signal, not proof",
            financial_plot_text,
        )
        self.assertIn(
            "No household-price reduction can be inferred from this comparison.",
            financial_plot_text,
        )
        self.assertIn(
            "More wind may also lower its own capture price (cannibalization).",
            financial_plot_text,
        )

    def test_valid_zero_revenue_bar_differs_from_missing_overlap(self):
        readings_by_fetch = []
        for fetched_at in (
            "2026-12-18T19:00:00+00:00",
            "2026-12-18T19:15:00+00:00",
        ):
            readings_by_fetch.append([
                {
                    "fetched_at": fetched_at,
                    "station": station,
                    "observed_at": "2026-12-18 20:00:00",
                    "wind_speed": 5.0,
                    "wind_speed_unit": "m/s",
                    "wind_direction": None,
                    "active_power_mw": 1.0,
                    "source_url": "https://example.com/measurements",
                }
                for station in STATIONS
            ])

        with tempfile.TemporaryDirectory() as temp_dir:
            wind_database = str(Path(temp_dir) / "measurements.sqlite")
            price_database = str(Path(temp_dir) / "electricity_prices.sqlite")
            output = Path(temp_dir) / "estimated_revenue.svg"
            turbine = {
                "rated_power_mw": 5.0,
                "rotor_diameter_m": 150.0,
                "estimation_method": "test model",
            }
            for readings in readings_by_fetch:
                save_measurements_to_database(readings, wind_database, turbine)
            with sqlite3.connect(price_database) as connection:
                connection.execute(
                    """
                    CREATE TABLE day_ahead_prices (
                        delivery_start_utc TEXT PRIMARY KEY,
                        price_eur_mwh REAL NOT NULL,
                        interval_minutes INTEGER NOT NULL,
                        fetched_at_utc TEXT NOT NULL,
                        source TEXT NOT NULL,
                        license_info TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO day_ahead_prices VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        "2026-12-18T19:00:00Z",
                        0.0,
                        15,
                        "2026-12-18T19:00:00Z",
                        "test source",
                        "test license",
                    ),
                )
            write_revenue_plot(
                wind_database,
                price_database,
                str(output),
            )
            root = ElementTree.parse(output).getroot()

        svg = "{http://www.w3.org/2000/svg}"
        bars = [
            element for element in root.iter(svg + "rect")
            if element.get("class") == "revenue-bar"
        ]
        self.assertEqual(
            sum(element.get("data-status") == "valid-zero" for element in bars),
            3,
        )
        self.assertEqual(
            sum(element.get("data-status") == "missing" for element in bars),
            69,
        )


if __name__ == "__main__":
    unittest.main()
