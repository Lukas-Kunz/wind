import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

from scripts.fetch_measurements import (
    active_power_mw,
    cumulative_energy_points,
    extract_measurements,
    format_markdown,
    main,
    power_curve_svg,
    save_measurements_to_database,
    to_meters_per_second,
    write_energy_last_24_hours_svg,
    write_energy_last_12_months_svg,
    write_energy_last_7_days_svg,
    write_energy_history_svg,
    write_history_markdown,
    write_wind_speed_histogram_data,
)

TEST_TURBINE = {
    "rated_power_mw": 5.0,
    "rotor_diameter_m": 150.0,
    "estimation_method": "test model",
}


def database_readings(
    fetched_at: str,
    speed_unit: str = "km/h",
    speeds: tuple[float, float, float] = (12.4, 8.0, 0.0),
) -> list[dict[str, object]]:
    return [
        {
            "fetched_at": fetched_at,
            "station": station,
            "observed_at": "2026-12-11 09:30:00",
            "wind_speed": speed,
            "wind_speed_unit": speed_unit,
            "wind_direction": direction,
            "active_power_mw": active_power_mw(
                to_meters_per_second(speed, speed_unit)
            ),
            "source_url": "https://example.com/measurements",
        }
        for station, speed, direction in (
            ("Station A", speeds[0], "NW"),
            ("Station B", speeds[1], None),
            ("Station C", speeds[2], None),
        )
    ]


class ExtractMeasurementsTests(unittest.TestCase):
    def test_extracts_three_station_rows_from_html_table(self):
        html = """
        <table>
          <tr><th>Messstation</th><th>Windgeschwindigkeit [km/h]</th>
              <th>Windrichtung</th><th>Messzeit</th></tr>
          <tr><td>Station A</td><td>12.4</td><td>NW</td><td>2026-12-11T08:00:00+01:00</td></tr>
          <tr><td>Station B</td><td>8,2</td><td>240°</td><td>2026-12-11T08:00:00+01:00</td></tr>
          <tr><td>Station C</td><td>0</td><td>Still</td><td>2026-12-11T08:00:00+01:00</td></tr>
        </table>
        """

        readings = extract_measurements(html, "2026-12-11T07:00:00+00:00")

        self.assertEqual([item["station"] for item in readings], ["Station A", "Station B", "Station C"])
        self.assertEqual(readings[0]["wind_speed"], 12.4)
        self.assertEqual(readings[0]["wind_speed_unit"], "km/h")
        self.assertEqual(readings[0]["wind_direction"], "NW")
        self.assertEqual(readings[1]["wind_speed"], 8.2)
        self.assertEqual(readings[1]["wind_direction"], 240.0)
        self.assertEqual(readings[2]["wind_speed"], 0.0)

    def test_extracts_three_station_readings_from_embedded_json(self):
        readings = [
            {"stationName": f"Station {name}", "windSpeed": speed, "windDirection": 270}
            for name, speed in (("A", 1.5), ("B", 2), ("C", 3.25))
        ]
        html = f'<script type="application/json">{json.dumps(readings)}</script>'

        result = extract_measurements(html, "2026-12-11T07:00:00+00:00")

        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]["wind_direction"], 270.0)
        self.assertIsNone(result[0]["wind_speed_unit"])

    def test_rejects_incomplete_station_data(self):
        html = """
        <table><tr><th>Station</th><th>Wind speed (m/s)</th></tr>
        <tr><td>Station A</td><td>2.1</td></tr></table>
        """

        with self.assertRaisesRegex(ValueError, "Expected measurements from 3 stations"):
            extract_measurements(html)

    def test_formats_readings_as_markdown_table(self):
        readings = [{
            "station": "Station A",
            "observed_at": "2026-12-11 08:00:00",
            "wind_speed": 12.4,
            "wind_speed_unit": "km/h",
            "wind_direction": "NW",
            "active_power_mw": 3.5,
        }]

        markdown = format_markdown(readings, "2026-12-11T07:00:00+00:00")

        self.assertIn("# Zürichwind current measurements", markdown)
        self.assertIn("| Station A | 12.4 km/h | 3.5 MW | NW | 11.12.2026 08:00 |", markdown)
        self.assertIn("_Fetched: 11.12.2026 08:00 CET/CEST_", markdown)
        self.assertIn("power_curve.svg", markdown)
        self.assertIn("m/s and the top axis", markdown)

    def test_formats_website_timestamps_with_summer_time_offset(self):
        markdown = format_markdown(
            [{
                "station": "Station A",
                "observed_at": "2026-06-11 09:30:00",
                "wind_speed": 12.4,
                "wind_speed_unit": "km/h",
                "active_power_mw": 3.5,
            }],
            "2026-06-11T07:00:00+00:00",
        )

        self.assertIn("_Fetched: 11.06.2026 09:00 CET/CEST_", markdown)
        self.assertIn("| Station A | 12.4 km/h | 3.5 MW | — | 11.06.2026 09:30 |", markdown)

    def test_power_curve_svg_has_dual_units_and_operating_point(self):
        readings = [{
            "station": "Station A",
            "wind_speed": 36.0,
            "wind_speed_unit": "km/h",
            "active_power_mw": 3.5,
        }]

        svg = power_curve_svg(readings)

        self.assertIn("<svg", svg)
        self.assertIn("m/s", svg)
        self.assertIn("km/h", svg)
        self.assertIn("Cut-in 3 m/s", svg)
        self.assertIn("Rated 10.5 m/s", svg)
        self.assertIn("Cut-out 25 m/s", svg)
        self.assertIn("Station A: 10.0 m/s, 3.5 MW", svg)

    def test_power_curve_station_colors_follow_station_identity(self):
        readings = database_readings("2026-12-11T09:30:00+00:00")
        for reading, station in zip(
            readings,
            ("Ossingen", "Rickenbach", "Zünikon (Gemeinde Wiesendangen)"),
        ):
            reading["station"] = station

        svg = power_curve_svg(readings[::-1])

        for station, color in (
            ("Ossingen", "#0077b6"),
            ("Rickenbach", "#d62828"),
            ("Zünikon (Gemeinde Wiesendangen)", "#2a9d8f"),
        ):
            self.assertIn(f'fill="{color}">{station}:', svg)

    def test_calculates_active_power_and_applies_limits(self):
        self.assertEqual(active_power_mw(2.0), 0.0)
        self.assertEqual(active_power_mw(25.0), 0.0)
        self.assertGreater(active_power_mw(8.0), 0.0)
        self.assertEqual(active_power_mw(20.0), 5.0)

    def test_normalizes_supported_wind_speed_units(self):
        self.assertAlmostEqual(to_meters_per_second(36.0, "km/h"), 10.0)
        self.assertEqual(to_meters_per_second(10.0, "m/s"), 10.0)
        with self.assertRaisesRegex(ValueError, "Unsupported wind-speed unit"):
            to_meters_per_second(10.0, None)

    def test_dry_run_validates_measurements_without_writing_outputs(self):
        readings = database_readings("2026-12-11T09:30:00+00:00")

        with tempfile.TemporaryDirectory() as temp_dir:
            output_paths = [
                Path(temp_dir) / "latest.json",
                Path(temp_dir) / "latest.md",
                Path(temp_dir) / "power_curve.svg",
                Path(temp_dir) / "measurements.sqlite",
                Path(temp_dir) / "wind_speed_histogram.json",
                Path(temp_dir) / "energy_last_24_hours.svg",
                Path(temp_dir) / "energy_last_7_days.svg",
                Path(temp_dir) / "energy_last_12_months.svg",
            ]
            arguments = [
                "fetch_measurements.py",
                "--dry-run",
                "--output", str(output_paths[0]),
                "--markdown-output", str(output_paths[1]),
                "--power-curve-output", str(output_paths[2]),
                "--database", str(output_paths[3]),
                "--wind-speed-histogram-output", str(output_paths[4]),
                "--energy-last-24-hours-output", str(output_paths[5]),
                "--energy-last-7-days-output", str(output_paths[6]),
                "--energy-last-12-months-output", str(output_paths[7]),
            ]
            with (
                patch("sys.argv", arguments),
                patch("scripts.fetch_measurements.fetch_page", return_value="<html></html>"),
                patch("scripts.fetch_measurements.fetch_station_measurements", return_value=readings),
            ):
                result = main()

            self.assertEqual(result, 0)
            self.assertTrue(all(not path.exists() for path in output_paths))


class MeasurementDatabaseTests(unittest.TestCase):
    def test_saves_each_station_and_ignores_duplicate_fetch(self):
        readings = database_readings("2026-12-11T09:30:00+00:00")

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            save_measurements_to_database(readings, database, TEST_TURBINE)
            save_measurements_to_database(readings, database, TEST_TURBINE)

            with sqlite3.connect(database) as connection:
                rows = connection.execute(
                    "SELECT station, wind_speed, wind_direction, wind_speed_m_s "
                    "FROM measurements ORDER BY station"
                ).fetchall()
                metadata = connection.execute(
                    "SELECT turbine_parameters_json FROM fetch_metadata"
                ).fetchone()

        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][:3], ("Station A", 12.4, "NW"))
        self.assertAlmostEqual(rows[0][3], 12.4 / 3.6)
        self.assertEqual(rows[1][:3], ("Station B", 8.0, None))
        self.assertAlmostEqual(rows[1][3], 8.0 / 3.6)
        self.assertEqual(json.loads(metadata[0])["rated_power_mw"], 5.0)

    def test_rejects_partial_or_mixed_fetch_batches(self):
        readings = database_readings("2026-12-11T09:30:00+00:00")
        readings.pop()
        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            with self.assertRaisesRegex(ValueError, "one fetch with 3 distinct stations"):
                save_measurements_to_database(readings, database, TEST_TURBINE)

    def test_migrates_existing_database_and_backfills_speed_in_meters_per_second(self):
        old_fetch = "2026-12-11T09:00:00+00:00"
        new_fetch = "2026-12-11T09:30:00+00:00"

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            with sqlite3.connect(database) as connection:
                connection.execute(
                    """
                    CREATE TABLE measurements (
                        fetched_at TEXT NOT NULL,
                        station TEXT NOT NULL,
                        observed_at TEXT NOT NULL,
                        wind_speed REAL NOT NULL,
                        wind_speed_unit TEXT,
                        wind_direction NUMERIC,
                        active_power_mw REAL,
                        source_url TEXT NOT NULL,
                        PRIMARY KEY (fetched_at, station)
                    )
                    """
                )
                connection.executemany(
                    """
                    INSERT INTO measurements VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            old_fetch,
                            reading["station"],
                            reading["observed_at"],
                            reading["wind_speed"],
                            reading["wind_speed_unit"],
                            reading["wind_direction"],
                            reading["active_power_mw"],
                            reading["source_url"],
                        )
                        for reading in database_readings(old_fetch)
                    ],
                )

            save_measurements_to_database(
                database_readings(new_fetch), database, TEST_TURBINE
            )

            with sqlite3.connect(database) as connection:
                old_speeds = connection.execute(
                    "SELECT wind_speed_m_s FROM measurements "
                    "WHERE fetched_at = ? ORDER BY station",
                    (old_fetch,),
                ).fetchall()
                metadata_count = connection.execute(
                    "SELECT COUNT(*) FROM fetch_metadata"
                ).fetchone()[0]

        self.assertAlmostEqual(old_speeds[0][0], 12.4 / 3.6)
        self.assertEqual(metadata_count, 2)

    def test_integrates_power_between_readings_and_excludes_long_gaps(self):
        readings = [
            ("2026-12-11T00:00:00+00:00", 1.0),
            ("2026-12-11T00:15:00+00:00", 3.0),
            ("2026-12-11T01:00:00+00:00", 3.0),
            ("2026-12-11T01:15:00+00:00", 1.0),
        ]

        points = cumulative_energy_points(readings)

        self.assertEqual([energy for _, energy in points], [0.0, 0.5, 0.5, 1.0])

    def test_writes_energy_plot_from_database_history(self):
        fetches = [
            database_readings(
                fetched_at,
                speed_unit="m/s",
                speeds=(10.0, 10.0, 10.0),
            )
            for fetched_at in (
                "2026-12-11T00:00:00+00:00",
                "2026-12-11T00:15:00+00:00",
            )
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            output = Path(temp_dir) / "energy.svg"
            for readings in fetches:
                save_measurements_to_database(readings, database, TEST_TURBINE)
            write_energy_history_svg(database, str(output))
            svg = output.read_text(encoding="utf-8")

        self.assertIn("Estimated cumulative energy production", svg)
        self.assertIn("Energy (MWh)", svg)
        self.assertIn("<polyline", svg)

    def test_writes_separate_last_24_hour_energy_bars_by_station(self):
        fetches = []
        readings_at_powers = (
            ("2026-12-10T23:50:00+00:00", (1.0, 2.0, 0.0)),
            ("2026-12-11T00:10:00+00:00", (3.0, 2.0, 0.0)),
            ("2026-12-11T00:20:00+00:00", (3.0, 2.0, 0.0)),
            ("2026-12-11T01:00:00+00:00", (5.0, 6.0, 0.0)),
            ("2026-12-11T01:10:00+00:00", (5.0, 6.0, 0.0)),
            ("2026-12-12T00:00:00+00:00", (7.0, 8.0, 0.0)),
        )
        for fetched_at, powers in readings_at_powers:
            readings = database_readings(
                fetched_at,
                speed_unit="m/s",
                speeds=(1.0, 1.0, 1.0),
            )
            for reading, power in zip(readings, powers):
                reading["active_power_mw"] = power
            fetches.append(readings)

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            output = Path(temp_dir) / "energy_last_24_hours.svg"
            weekly_output = Path(temp_dir) / "energy_last_7_days.svg"
            monthly_output = Path(temp_dir) / "energy_last_12_months.svg"
            for readings in fetches:
                save_measurements_to_database(readings, database, TEST_TURBINE)
            write_energy_last_24_hours_svg(database, str(output))
            write_energy_last_7_days_svg(database, str(weekly_output))
            write_energy_last_12_months_svg(database, str(monthly_output))
            svg = output.read_text(encoding="utf-8")
            weekly_svg = weekly_output.read_text(encoding="utf-8")
            monthly_svg = monthly_output.read_text(encoding="utf-8")

        self.assertIn("Estimated hourly energy production by station", svg)
        root = ElementTree.fromstring(svg)
        svg_namespace = "{http://www.w3.org/2000/svg}"
        bars = [
            element for element in root.iter(f"{svg_namespace}rect")
            if element.get("class") == "energy-bar"
        ]
        self.assertEqual(len(bars), 72)
        self.assertEqual(
            {station: sum(bar.get("data-station") == station for bar in bars)
             for station in ("Station A", "Station B", "Station C")},
            {"Station A": 24, "Station B": 24, "Station C": 24},
        )
        self.assertEqual(len({bar.get("data-period") for bar in bars}), 24)
        self.assertEqual(
            [bar.get("data-station") for bar in bars[:3]],
            ["Station A", "Station B", "Station C"],
        )
        self.assertEqual(
            {
                station: next(
                    bar.get("fill")
                    for bar in bars
                    if bar.get("data-station") == station
                    and bar.get("data-status") != "missing"
                )
                for station in ("Station A", "Station B", "Station C")
            },
            {
                "Station A": "#0077b6",
                "Station B": "#d62828",
                "Station C": "#2a9d8f",
            },
        )
        self.assertIn("fill=\"url(#missing-data-pattern)\"", svg)
        self.assertIn(">No valid data</text>", svg)
        self.assertIn(">Valid data, 0 MWh</text>", svg)
        self.assertEqual(
            sum(bar.get("data-status") == "valid-zero" for bar in bars),
            2,
        )
        self.assertEqual(
            sum(bar.get("data-status") == "missing" for bar in bars),
            66,
        )
        self.assertIn(
            "Station A | 11.12.2026 01:00 to 11.12.2026 02:00 CET/CEST | "
            "0.917 MWh | 20 min valid",
            svg,
        )
        self.assertIn("1.000 MWh | 10 min valid", svg)
        self.assertIn(
            "Estimated daily energy production by station in the last 7 days",
            weekly_svg,
        )
        weekly_root = ElementTree.fromstring(weekly_svg)
        weekly_bars = [
            element for element in weekly_root.iter(f"{svg_namespace}rect")
            if element.get("class") == "energy-bar"
        ]
        self.assertEqual(len(weekly_bars), 7 * 3)
        self.assertEqual(len({bar.get("data-period") for bar in weekly_bars}), 7)
        self.assertEqual(
            {
                station: sum(bar.get("data-station") == station for bar in weekly_bars)
                for station in ("Station A", "Station B", "Station C")
            },
            {"Station A": 7, "Station B": 7, "Station C": 7},
        )
        self.assertIn(
            "Estimated monthly energy production by station in the last 12 months",
            monthly_svg,
        )
        monthly_root = ElementTree.fromstring(monthly_svg)
        monthly_bars = [
            element for element in monthly_root.iter(f"{svg_namespace}rect")
            if element.get("class") == "energy-bar"
        ]
        self.assertEqual(len(monthly_bars), 12 * 3)
        self.assertEqual(len({bar.get("data-period") for bar in monthly_bars}), 12)
        self.assertEqual(
            {
                station: sum(bar.get("data-station") == station for bar in monthly_bars)
                for station in ("Station A", "Station B", "Station C")
            },
            {"Station A": 12, "Station B": 12, "Station C": 12},
        )
        self.assertIn(
            "Station A | 01.12.2026 00:00 to 12.12.2026 01:00 CET/CEST | "
            "2.000 MWh | 0.03 days valid",
            monthly_svg,
        )

    def test_weights_histogram_by_five_minute_periods_and_skips_long_gaps(self):
        fetches = [
            database_readings(
                fetched_at,
                speed_unit="m/s",
                speeds=speeds,
            )
            for fetched_at, speeds in (
                ("2026-12-11T00:00:00+00:00", (0.2, 1.2, 2.2)),
                ("2026-12-11T00:10:00+00:00", (1.2, 2.2, 3.2)),
                ("2026-12-11T00:45:00+00:00", (2.2, 3.2, 4.2)),
            )
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            output = Path(temp_dir) / "wind_speed_histogram.json"
            for readings in fetches:
                save_measurements_to_database(readings, database, TEST_TURBINE)
            write_wind_speed_histogram_data(database, str(output))
            histogram = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual(histogram["bin_width_m_s"], 1.0)
        self.assertEqual(histogram["bin_starts_m_s"], list(map(float, range(5))))
        self.assertEqual(
            histogram["stations"],
            [
                {"name": "Station A", "counts": [2, 0, 1, 0, 0]},
                {"name": "Station B", "counts": [0, 2, 0, 1, 0]},
                {"name": "Station C", "counts": [0, 0, 2, 0, 1]},
            ],
        )

    def test_writes_readable_history_markdown_from_database(self):
        readings = database_readings("2026-12-11T09:30:00+00:00")

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            output = Path(temp_dir) / "history.md"
            save_measurements_to_database(readings, database, TEST_TURBINE)
            write_history_markdown(database, str(output))
            markdown = output.read_text(encoding="utf-8")

        self.assertIn("3 measurement points", markdown)
        self.assertIn("across **1 fetch**", markdown)
        self.assertIn("| Fetched at (CET/CEST) | Station |", markdown)
        self.assertIn("| 11.12.2026 10:30 | Station A |", markdown)
        self.assertIn("| 12.4 km/h | 3.444 |", markdown)
        self.assertIn("| 0.177 | NW |", markdown)
        self.assertIn("has no known timezone", markdown)


if __name__ == "__main__":
    unittest.main()
