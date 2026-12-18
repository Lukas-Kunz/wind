import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.fetch_measurements import (
    active_power_mw,
    cumulative_energy_points,
    extract_measurements,
    format_markdown,
    main,
    power_curve_svg,
    save_measurements_to_database,
    to_meters_per_second,
    write_energy_history_svg,
    write_history_markdown,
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
        self.assertIn("| Station A | 12.4 km/h | 3.5 MW | NW | 2026-12-11 08:00:00 |", markdown)
        self.assertIn("power_curve.svg", markdown)
        self.assertIn("m/s and the top axis", markdown)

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
            ]
            arguments = [
                "fetch_measurements.py",
                "--dry-run",
                "--output", str(output_paths[0]),
                "--markdown-output", str(output_paths[1]),
                "--power-curve-output", str(output_paths[2]),
                "--database", str(output_paths[3]),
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
        self.assertIn("| Fetched at (UTC) | Station |", markdown)
        self.assertIn("| 2026-12-11T09:30:00+00:00 | Station A |", markdown)
        self.assertIn("| 12.4 km/h | 3.444 |", markdown)
        self.assertIn("| 0.177 | NW |", markdown)
        self.assertIn("source currently provides no timezone", markdown)


if __name__ == "__main__":
    unittest.main()
