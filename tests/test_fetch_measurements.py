import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.fetch_measurements import (
    active_power_mw,
    cumulative_energy_points,
    extract_measurements,
    format_markdown,
    power_curve_svg,
    save_measurements_to_database,
    write_energy_history_svg,
)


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


class MeasurementDatabaseTests(unittest.TestCase):
    def test_saves_each_station_and_ignores_duplicate_fetch(self):
        readings = [
            {
                "fetched_at": "2026-12-11T09:30:00+00:00",
                "station": "Station A",
                "observed_at": "2026-12-11 09:30:00",
                "wind_speed": 12.4,
                "wind_speed_unit": "km/h",
                "wind_direction": "NW",
                "active_power_mw": 1.2,
                "source_url": "https://example.com/measurements",
            },
            {
                "fetched_at": "2026-12-11T09:30:00+00:00",
                "station": "Station B",
                "observed_at": "2026-12-11 09:30:00",
                "wind_speed": 8.0,
                "wind_speed_unit": "km/h",
                "wind_direction": None,
                "active_power_mw": 0.4,
                "source_url": "https://example.com/measurements",
            },
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            save_measurements_to_database(readings, database)
            save_measurements_to_database(readings, database)

            with sqlite3.connect(database) as connection:
                rows = connection.execute(
                    "SELECT station, wind_speed, wind_direction "
                    "FROM measurements ORDER BY station"
                ).fetchall()

        self.assertEqual(rows, [("Station A", 12.4, "NW"), ("Station B", 8.0, None)])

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
        readings = [
            {
                "fetched_at": fetched_at,
                "station": "Station A",
                "observed_at": fetched_at,
                "wind_speed": 10.0,
                "wind_speed_unit": "m/s",
                "wind_direction": None,
                "active_power_mw": 2.0,
                "source_url": "https://example.com/measurements",
            }
            for fetched_at in (
                "2026-12-11T00:00:00+00:00",
                "2026-12-11T00:15:00+00:00",
            )
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            database = str(Path(temp_dir) / "measurements.sqlite")
            output = Path(temp_dir) / "energy.svg"
            save_measurements_to_database(readings, database)
            write_energy_history_svg(database, str(output))
            svg = output.read_text(encoding="utf-8")

        self.assertIn("Estimated cumulative energy production", svg)
        self.assertIn("Energy (MWh)", svg)
        self.assertIn("<polyline", svg)


if __name__ == "__main__":
    unittest.main()
