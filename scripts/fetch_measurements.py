#!/usr/bin/env python3
"""Fetch wind readings exposed as structured JSON or HTML tables on Zürichwind."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from html import escape, unescape
from html.parser import HTMLParser
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.error import URLError
from urllib.request import Request, urlopen

SOURCE_URL = (
    "https://www.zuerichwind.ch/de/zuerichwind/windprojekte/"
    "windmessungen.html"
)
MEASUREMENTS_URL = "https://www.zuerichwind.ch/station-measurements.json"
EXPECTED_STATIONS = 3
USER_AGENT = "zuerichwind-measurements/1.0 (+https://github.com/Lukas-Kunz/wind)"

STATION_KEYS = {"station", "stationname", "messstation", "standort", "location", "ort", "name"}
SPEED_KEYS = {"windspeed", "windgeschwindigkeit", "geschwindigkeit", "speed"}
DIRECTION_KEYS = {"winddirection", "windrichtung", "direction", "richtung"}
TIME_KEYS = {"timestamp", "datetime", "date", "time", "zeit", "messzeit", "observedat"}

DEFAULT_RATED_POWER_MW = 5.0
DEFAULT_ROTOR_DIAMETER_M = 150.0
DEFAULT_HUB_HEIGHT_M = 125.0
DEFAULT_AIR_DENSITY_KG_M3 = 1.225
DEFAULT_POWER_COEFFICIENT = 0.40
DEFAULT_CUT_IN_M_S = 3.0
DEFAULT_CUT_OUT_M_S = 25.0
MAX_INTEGRATION_GAP_MINUTES = 30
WIND_SPEED_HISTOGRAM_SAMPLE_INTERVAL_MINUTES = 5
WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S = 1.0
WEBSITE_TIMEZONE = ZoneInfo("Europe/Zurich")
STATION_COLOR_PALETTE = ("#0077b6", "#d62828", "#2a9d8f")
STATION_COLORS = {
    "Ossingen": "#0077b6",
    "Rickenbach": "#d62828",
    "Zünikon (Gemeinde Wiesendangen)": "#2a9d8f",
}


def station_color_map(stations: Iterable[str]) -> dict[str, str]:
    sorted_stations = sorted(set(stations), key=str.casefold)
    return {
        station: STATION_COLORS.get(
            station,
            STATION_COLOR_PALETTE[index % len(STATION_COLOR_PALETTE)],
        )
        for index, station in enumerate(sorted_stations)
    }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def as_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    match = re.search(r"[-+]?\d+(?:[.,]\d+)?", value)
    if not match:
        return None
    return float(match.group().replace(",", "."))


def unit_from(value: object, label: str = "") -> str | None:
    text = f"{label} {value if isinstance(value, str) else ''}".lower()
    if "km/h" in text or "kmh" in text or "km·h" in text:
        return "km/h"
    if re.search(r"(?<![a-z])m/s|ms-1|m·s", text):
        return "m/s"
    return None


def to_meters_per_second(speed: float, unit: object) -> float:
    if unit == "m/s":
        return speed
    if unit == "km/h":
        return speed / 3.6
    raise ValueError(f"Unsupported wind-speed unit: {unit!r}")


def direction_value(value: object) -> str | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        number = as_number(value)
        return number if number is not None and re.fullmatch(r"\s*\d+(?:[.,]\d+)?\s*(?:°|deg)?\s*", value, re.I) else value.strip()
    return None


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[tuple[str, bool]]]] = []
        self._table: list[list[tuple[str, bool]]] | None = None
        self._row: list[tuple[str, bool]] | None = None
        self._cell_text: list[str] | None = None
        self._cell_is_header = False
        self._script_type = ""
        self._script_text: list[str] = []
        self.json_scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "table":
            self._table = []
        elif tag == "tr" and self._table is not None:
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell_text = []
            self._cell_is_header = tag == "th"
        elif tag == "script":
            self._script_type = attributes.get("type", "").lower()
            self._script_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell_text is not None:
            self._row.append((" ".join("".join(self._cell_text).split()), self._cell_is_header))
            self._cell_text = None
        elif tag == "tr" and self._table is not None and self._row is not None:
            if self._row:
                self._table.append(self._row)
            self._row = None
        elif tag == "table" and self._table is not None:
            self.tables.append(self._table)
            self._table = None
        elif tag == "script":
            if self._script_type in {"application/json", "application/ld+json"}:
                self.json_scripts.append("".join(self._script_text))
            self._script_type = ""
            self._script_text = []

    def handle_data(self, data: str) -> None:
        if self._cell_text is not None:
            self._cell_text.append(data)
        if self._script_type:
            self._script_text.append(data)


def _record(
    station: object,
    speed: object,
    direction: object,
    observed_at: object,
    fetched_at: str,
    speed_label: str = "",
) -> dict[str, object] | None:
    if not isinstance(station, str) or not station.strip():
        return None
    speed_number = as_number(speed)
    if speed_number is None:
        return None
    observed = observed_at.strip() if isinstance(observed_at, str) and observed_at.strip() else fetched_at
    return {
        "station": station.strip(),
        "observed_at": observed,
        "wind_speed": speed_number,
        "wind_speed_unit": unit_from(speed, speed_label),
        "wind_direction": direction_value(direction),
        "fetched_at": fetched_at,
        "source_url": SOURCE_URL,
    }


def _json_records(value: object, fetched_at: str, inherited_station: str | None = None) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if isinstance(value, list):
        for item in value:
            found.extend(_json_records(item, fetched_at, inherited_station))
        return found
    if not isinstance(value, dict):
        return found

    fields = {normalize_key(str(key)): (str(key), val) for key, val in value.items()}
    station = inherited_station
    for key in STATION_KEYS:
        if key in fields and isinstance(fields[key][1], str) and fields[key][1].strip():
            station = fields[key][1].strip()
            break
    speed_field = next((fields[key] for key in SPEED_KEYS if key in fields), None)
    if speed_field is not None:
        direction_field = next((fields[key][1] for key in DIRECTION_KEYS if key in fields), None)
        time_field = next((fields[key][1] for key in TIME_KEYS if key in fields), None)
        record = _record(
            station,
            speed_field[1],
            direction_field,
            time_field,
            fetched_at,
            speed_field[0],
        )
        if record:
            found.append(record)

    for child in value.values():
        if isinstance(child, (dict, list)):
            found.extend(_json_records(child, fetched_at, station))
    return found


def _header_kind(label: str) -> str | None:
    key = normalize_key(label)
    if key in STATION_KEYS or key in {"stationsname", "stationen", "messort"}:
        return "station"
    if key in SPEED_KEYS or key.startswith("windspeed") or key.startswith("windgeschwindigkeit"):
        return "speed"
    if key in DIRECTION_KEYS or key.startswith("windrichtung") or key.startswith("winddirection"):
        return "direction"
    if key in TIME_KEYS or key.startswith("messzeit") or key.startswith("zeitpunkt"):
        return "time"
    return None


def _table_records(tables: list[list[list[tuple[str, bool]]]], fetched_at: str) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for table in tables:
        for header_index, row in enumerate(table[:3]):
            headers = [_header_kind(cell[0]) for cell in row]
            if "station" not in headers or "speed" not in headers:
                continue
            indices = {kind: headers.index(kind) for kind in {"station", "speed", "direction", "time"} if kind in headers}
            speed_label = row[indices["speed"]][0]
            for data_row in table[header_index + 1 :]:
                values = [cell[0] for cell in data_row]
                if max(indices.values()) >= len(values):
                    continue
                record = _record(
                    values[indices["station"]],
                    values[indices["speed"]],
                    values[indices["direction"]] if "direction" in indices else None,
                    values[indices["time"]] if "time" in indices else None,
                    fetched_at,
                    speed_label,
                )
                if record:
                    found.append(record)
            break
    return found


def extract_measurements(html: str, fetched_at: str | None = None) -> list[dict[str, object]]:
    fetched_at = fetched_at or utc_now()
    parser = PageParser()
    parser.feed(html)

    candidates = _table_records(parser.tables, fetched_at)
    for script in parser.json_scripts:
        try:
            candidates.extend(_json_records(json.loads(script), fetched_at))
        except json.JSONDecodeError:
            continue

    # Prefer the last value when multiple embedded structures expose the same reading.
    by_station: dict[str, dict[str, object]] = {}
    for reading in candidates:
        by_station[str(reading["station"]).casefold()] = reading

    readings = sorted(by_station.values(), key=lambda reading: str(reading["station"]).casefold())
    if len(readings) != EXPECTED_STATIONS:
        names = ", ".join(str(item["station"]) for item in readings) or "none"
        raise ValueError(
            f"Expected measurements from {EXPECTED_STATIONS} stations; "
            f"found {len(readings)} ({names}). The page may require a site-specific adapter."
        )
    return readings


def fetch_page(url: str = SOURCE_URL) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=30) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def station_items(html: str) -> list[dict[str, str]]:
    match = re.search(r"<ekz-station-measurements\b[^>]*\bitems=\"([^\"]+)\"", html)
    if not match:
        return []
    try:
        items = json.loads(unescape(match.group(1)))
    except json.JSONDecodeError:
        return []
    if not isinstance(items, list):
        return []
    return [
        {
            "stationId": str(item["stationId"]),
            "measurementId": str(item["measurementId"]),
            "description": str(item.get("description", "")),
        }
        for item in items
        if isinstance(item, dict) and "stationId" in item and "measurementId" in item
    ]


def fetch_station_measurements(html: str, fetched_at: str | None = None) -> list[dict[str, object]]:
    fetched_at = fetched_at or utc_now()
    items = station_items(html)
    if not items:
        raise ValueError("The page did not expose any station measurement configuration.")

    payload = json.dumps(
        {"stations": [
            {"stationId": item["stationId"], "measurementId": item["measurementId"]}
            for item in items
        ]},
        separators=(",", ":"),
    ).encode("utf-8")
    request = Request(
        MEASUREMENTS_URL,
        data=payload,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urlopen(request, timeout=30) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        result = json.loads(response.read().decode(charset, errors="replace"))

    descriptions = {
        f'{item["stationId"]}-{item["measurementId"]}': item["description"]
        for item in items
    }
    readings: list[dict[str, object]] = []
    for reading in result.get("stations", []):
        if not isinstance(reading, dict):
            continue
        key = f'{reading.get("stationId", "")}-{reading.get("measurementId", "")}'
        station = descriptions.get(key)
        speed = as_number(reading.get("value"))
        if station and speed is not None:
            readings.append({
                "station": station,
                "observed_at": reading.get("timestamp") or fetched_at,
                "wind_speed": speed,
                "wind_speed_unit": "km/h",
                "wind_direction": None,
                "fetched_at": fetched_at,
                "source_url": SOURCE_URL,
            })

    readings.sort(key=lambda reading: str(reading["station"]).casefold())
    if len(readings) != EXPECTED_STATIONS:
        names = ", ".join(str(item["station"]) for item in readings) or "none"
        raise ValueError(
            f"Expected measurements from {EXPECTED_STATIONS} stations; "
            f"found {len(readings)} ({names})."
        )
    return readings


def write_snapshot(
    readings: list[dict[str, object]],
    output: str,
    turbine: dict[str, object] | None = None,
    fetched_at: str | None = None,
) -> None:
    payload = {
        "fetched_at": fetched_at or utc_now(),
        "source_url": SOURCE_URL,
        "turbine": turbine,
        "measurements": readings,
    }
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
        file.write("\n")


def save_measurements_to_database(
    readings: list[dict[str, object]],
    database: str,
    turbine: dict[str, object],
) -> None:
    if (
        len(readings) != EXPECTED_STATIONS
        or len({str(reading["fetched_at"]) for reading in readings}) != 1
        or len({str(reading["station"]).casefold() for reading in readings}) != EXPECTED_STATIONS
    ):
        raise ValueError(
            f"Database writes require one fetch with {EXPECTED_STATIONS} distinct stations."
        )

    database_path = Path(database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS measurements (
                    fetched_at TEXT NOT NULL,
                    station TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    wind_speed REAL NOT NULL,
                    wind_speed_unit TEXT,
                    wind_speed_m_s REAL NOT NULL,
                    wind_direction NUMERIC,
                    active_power_mw REAL,
                    source_url TEXT NOT NULL,
                    PRIMARY KEY (fetched_at, station)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_measurements_station_fetched_at
                ON measurements (station, fetched_at)
                """
            )
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(measurements)")
            }
            if "wind_speed_m_s" not in columns:
                connection.execute(
                    "ALTER TABLE measurements ADD COLUMN wind_speed_m_s REAL"
                )
                connection.execute(
                    """
                    UPDATE measurements
                    SET wind_speed_m_s = CASE wind_speed_unit
                        WHEN 'm/s' THEN wind_speed
                        WHEN 'km/h' THEN wind_speed / 3.6
                        ELSE NULL
                    END
                    WHERE wind_speed_m_s IS NULL
                    """
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS fetch_metadata (
                    fetched_at TEXT PRIMARY KEY,
                    source_url TEXT NOT NULL,
                    power_estimation_method TEXT NOT NULL,
                    turbine_parameters_json TEXT NOT NULL
                )
                """
            )
            turbine_json = json.dumps(
                turbine, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            power_estimation_method = str(turbine.get("estimation_method", "unknown"))
            previous_fetches = connection.execute(
                """
                SELECT fetched_at, MIN(source_url)
                FROM measurements
                GROUP BY fetched_at
                """
            ).fetchall()
            connection.executemany(
                """
                INSERT OR IGNORE INTO fetch_metadata (
                    fetched_at, source_url, power_estimation_method, turbine_parameters_json
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    (fetched_at, source_url, power_estimation_method, turbine_json)
                    for fetched_at, source_url in previous_fetches
                ],
            )
            prepared_readings = [
                {
                    **reading,
                    "wind_speed_m_s": to_meters_per_second(
                        float(reading["wind_speed"]), reading.get("wind_speed_unit")
                    ),
                }
                for reading in readings
            ]
            connection.executemany(
                """
                INSERT OR IGNORE INTO measurements (
                    fetched_at, station, observed_at, wind_speed,
                    wind_speed_unit, wind_speed_m_s, wind_direction,
                    active_power_mw, source_url
                ) VALUES (
                    :fetched_at, :station, :observed_at, :wind_speed,
                    :wind_speed_unit, :wind_speed_m_s, :wind_direction,
                    :active_power_mw, :source_url
                )
                """,
                prepared_readings,
            )
            reading = readings[0]
            connection.execute(
                """
                INSERT OR IGNORE INTO fetch_metadata (
                    fetched_at, source_url, power_estimation_method, turbine_parameters_json
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    reading["fetched_at"],
                    reading["source_url"],
                    power_estimation_method,
                    turbine_json,
                ),
            )
    finally:
        connection.close()


def cumulative_energy_points(
    records: list[tuple[str, float]],
    max_gap_minutes: int = MAX_INTEGRATION_GAP_MINUTES,
) -> list[tuple[datetime, float]]:
    points: list[tuple[datetime, float]] = []
    previous_time: datetime | None = None
    previous_power: float | None = None
    cumulative_energy_mwh = 0.0

    for fetched_at, power_mw in records:
        timestamp = _utc_datetime(fetched_at)

        if previous_time is not None and previous_power is not None:
            elapsed_hours = (timestamp - previous_time).total_seconds() / 3600
            if 0 < elapsed_hours <= max_gap_minutes / 60:
                cumulative_energy_mwh += (previous_power + power_mw) / 2 * elapsed_hours

        points.append((timestamp, cumulative_energy_mwh))
        previous_time = timestamp
        previous_power = power_mw

    return points


def _utc_datetime(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def format_website_datetime(timestamp: datetime) -> str:
    return timestamp.astimezone(WEBSITE_TIMEZONE).strftime("%d.%m.%Y %H:%M")


def format_source_datetime(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "—"
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if timestamp.tzinfo is not None:
        return format_website_datetime(timestamp)
    return timestamp.strftime("%d.%m.%Y %H:%M")


def write_energy_history_svg(database: str, output: str) -> None:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            """
            SELECT station, fetched_at, active_power_mw
            FROM measurements
            WHERE active_power_mw IS NOT NULL
            ORDER BY station, fetched_at
            """
        ).fetchall()

    records_by_station: dict[str, list[tuple[str, float]]] = {}
    for station, fetched_at, power_mw in rows:
        records_by_station.setdefault(station, []).append((fetched_at, power_mw))
    series = {
        station: cumulative_energy_points(records)
        for station, records in records_by_station.items()
    }

    width, height = 960, 500
    left, right, top, bottom = 90, 920, 60, 390
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Estimated cumulative wind energy by station">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="480" y="30" text-anchor="middle" font-family="sans-serif" '
        'font-size="18" font-weight="bold">Estimated cumulative energy production</text>',
    ]

    plotted_series = {
        station: points for station, points in series.items() if len(points) >= 2
    }
    if not plotted_series:
        parts.append(
            '<text x="480" y="230" text-anchor="middle" font-family="sans-serif" '
            'font-size="16" fill="#52646f">Collecting history; the chart will appear '
            'after at least two readings are saved.</text>'
        )
    else:
        all_points = [point for points in plotted_series.values() for point in points]
        start_time = min(point[0] for point in all_points)
        end_time = max(point[0] for point in all_points)
        time_span = max((end_time - start_time).total_seconds(), 1)
        max_energy = max(point[1] for point in all_points)
        energy_scale = max(max_energy, 1.0)

        def x(timestamp: datetime) -> float:
            elapsed = (timestamp - start_time).total_seconds()
            return left + elapsed / time_span * (right - left)

        def y(energy_mwh: float) -> float:
            return bottom - energy_mwh / energy_scale * (bottom - top)

        for index in range(5):
            value = energy_scale * index / 4
            grid_y = y(value)
            parts.append(
                f'<line x1="{left}" y1="{grid_y:.1f}" x2="{right}" y2="{grid_y:.1f}" '
                'stroke="#e1e9ed"/>'
                f'<text x="{left - 10}" y="{grid_y + 4:.1f}" text-anchor="end" '
                f'font-family="sans-serif" font-size="12">{value:.2f}</text>'
            )

        parts.extend([
            f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#333"/>',
            f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#333"/>',
            f'<text x="22" y="{(top + bottom) / 2}" text-anchor="middle" '
            f'transform="rotate(-90 22 {(top + bottom) / 2})" '
            'font-family="sans-serif" font-size="13">Energy (MWh)</text>',
            f'<text x="{left}" y="{bottom + 24}" text-anchor="start" '
            f'font-family="sans-serif" font-size="12">'
            f'{format_website_datetime(start_time)} CET/CEST</text>',
            f'<text x="{right}" y="{bottom + 24}" text-anchor="end" '
            f'font-family="sans-serif" font-size="12">'
            f'{format_website_datetime(end_time)} CET/CEST</text>',
        ])

        colors = station_color_map(plotted_series)
        for index, (station, points) in enumerate(sorted(plotted_series.items())):
            color = colors[station]
            coordinates = " ".join(
                f"{x(timestamp):.1f},{y(energy):.1f}"
                for timestamp, energy in points
            )
            parts.append(
                f'<polyline points="{coordinates}" fill="none" stroke="{color}" '
                'stroke-width="3" stroke-linejoin="round"/>'
            )
            legend_x = left + index * 250
            parts.extend([
                f'<line x1="{legend_x}" y1="{bottom + 60}" '
                f'x2="{legend_x + 24}" y2="{bottom + 60}" stroke="{color}" stroke-width="3"/>',
                f'<text x="{legend_x + 32}" y="{bottom + 64}" '
                f'font-family="sans-serif" font-size="12">{escape(station)}</text>',
            ])

    parts.append("</svg>")
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(parts), encoding="utf-8")


def integrate_energy_window(
    records: list[tuple[str, float]],
    window_start: datetime,
    window_end: datetime,
    max_gap_minutes: int = MAX_INTEGRATION_GAP_MINUTES,
) -> tuple[float, float]:
    points = [(_utc_datetime(fetched_at), power_mw) for fetched_at, power_mw in records]
    energy_mwh = 0.0
    covered_hours = 0.0

    for (start, start_power), (end, end_power) in zip(points, points[1:]):
        duration_seconds = (end - start).total_seconds()
        if duration_seconds <= 0 or duration_seconds > max_gap_minutes * 60:
            continue

        clipped_start = max(start, window_start)
        clipped_end = min(end, window_end)
        if clipped_start >= clipped_end:
            continue

        start_fraction = (clipped_start - start).total_seconds() / duration_seconds
        end_fraction = (clipped_end - start).total_seconds() / duration_seconds
        clipped_start_power = start_power + (end_power - start_power) * start_fraction
        clipped_end_power = start_power + (end_power - start_power) * end_fraction
        interval_hours = (clipped_end - clipped_start).total_seconds() / 3600
        energy_mwh += (clipped_start_power + clipped_end_power) / 2 * interval_hours
        covered_hours += interval_hours

    return energy_mwh, covered_hours


def _shift_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 + months
    return value.replace(
        year=month_index // 12,
        month=month_index % 12 + 1,
        day=1,
    )


def write_energy_period_svg(
    database: str,
    output: str,
    window_hours: int | None,
    window_label: str,
    bucket_hours: int | None = 1,
) -> None:
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            """
            SELECT station, fetched_at, active_power_mw
            FROM measurements
            WHERE active_power_mw IS NOT NULL
            ORDER BY station COLLATE NOCASE, fetched_at
            """
        ).fetchall()
    finally:
        connection.close()

    records_by_station: dict[str, list[tuple[str, float]]] = {}
    for station, fetched_at, power_mw in rows:
        records_by_station.setdefault(station, []).append((fetched_at, power_mw))

    width, height = 1200, 520
    left, right, top, bottom = 72, 1180, 140, 410
    stations = sorted(records_by_station, key=str.casefold)
    window_end = max(
        (_utc_datetime(fetched_at) for _, fetched_at, _ in rows),
        default=None,
    )
    period_unit = {None: "month", 24: "day"}.get(bucket_hours, "hour")
    resolution_label = {"month": "monthly", "day": "daily", "hour": "hourly"}[
        period_unit
    ]
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="Grouped vertical {resolution_label} energy bars by station '
        f'for the last {window_label}">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<defs><pattern id="missing-data-pattern" width="6" height="6" '
        'patternUnits="userSpaceOnUse"><rect width="6" height="6" fill="#f1f3f5"/>'
        '<path d="M0 0V6" stroke="#7b8790" stroke-width="1"/></pattern></defs>',
        '<text x="600" y="30" text-anchor="middle" font-family="sans-serif" '
        f'font-size="18" font-weight="bold">Estimated {resolution_label} energy production by station '
        f'in the last {window_label}</text>',
    ]

    if window_end is None:
        parts.append(
            '<text x="600" y="250" text-anchor="middle" font-family="sans-serif" '
            'font-size="15" fill="#52646f">No measurement history is available yet.</text>'
        )
    else:
        if bucket_hours is None:
            local_window_end = window_end.astimezone(WEBSITE_TIMEZONE)
            current_month_start = local_window_end.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            window_start = _shift_months(current_month_start, -11).astimezone(
                timezone.utc
            )
            periods = [
                (
                    month_start.astimezone(timezone.utc),
                    min(
                        _shift_months(month_start, 1).astimezone(timezone.utc),
                        window_end,
                    ),
                    month_start.strftime("%m.%Y"),
                )
                for month_start in (
                    _shift_months(current_month_start, month - 11)
                    for month in range(12)
                )
            ]
            periods[-1] = (periods[-1][0], window_end, periods[-1][2])
        else:
            if window_hours is None:
                raise ValueError("A duration is required for hour- or day-based charts.")
            window_start = window_end - timedelta(hours=window_hours)
            periods = [
                (
                    window_start + timedelta(hours=bucket * bucket_hours),
                    window_start + timedelta(hours=(bucket + 1) * bucket_hours),
                    (
                        (window_start + timedelta(hours=bucket * bucket_hours))
                        .astimezone(WEBSITE_TIMEZONE)
                        .strftime("%d.%m.%Y" if bucket_hours == 24 else "%H:%M"),
                    ),
                )
                for bucket in range(window_hours // bucket_hours)
            ]
        bucket_count = len(periods)
        bucket_results = {
            station: [
                integrate_energy_window(
                    records,
                    period_start,
                    period_end,
                )
                for period_start, period_end, _ in periods
            ]
            for station, records in records_by_station.items()
        }
        parts.append(
            '<text x="600" y="54" text-anchor="middle" font-family="sans-serif" '
            'font-size="12" fill="#52646f">'
            f'{format_website_datetime(window_start)} to '
            f'{format_website_datetime(window_end)} CET/CEST; gaps over '
            f'{MAX_INTEGRATION_GAP_MINUTES} minutes omitted</text>'
        )
        valid_results = [
            result
            for station_results in bucket_results.values()
            for result in station_results
            if result[1] > 0
        ]
        if not valid_results:
            parts.append(
                '<text x="600" y="250" text-anchor="middle" font-family="sans-serif" '
                'font-size="15" fill="#52646f">No valid measurement intervals in this window.</text>'
            )
        else:
            energy_scale = max(energy for energy, _ in valid_results) or 1.0
            group_width = (right - left) / bucket_count
            bar_gap = min(2.0, group_width / 12)
            bar_width = min(
                12.0,
                (group_width - max(0, len(stations) - 1) * bar_gap)
                / max(len(stations), 1),
            )
            colors = station_color_map(stations)

            for station_index, station in enumerate(stations):
                legend_x = left + station_index * 365
                parts.append(
                    f'<rect x="{legend_x}" y="77" width="14" height="14" '
                    f'fill="{colors[station]}"/>'
                    f'<text x="{legend_x + 21}" y="89" font-family="sans-serif" '
                    f'font-size="12" fill="#33515f">{escape(station)}</text>'
                )

            parts.extend([
                '<rect x="72" y="101" width="14" height="12" '
                'fill="url(#missing-data-pattern)" stroke="#52646f" stroke-width="0.5"/>'
                '<text x="93" y="112" font-family="sans-serif" font-size="11" '
                'fill="#52646f">No valid data</text>',
                '<line x1="220" y1="107" x2="236" y2="107" stroke="#0077b6" '
                'stroke-width="3"/>'
                '<text x="244" y="112" font-family="sans-serif" font-size="11" '
                'fill="#52646f">Valid data, 0 MWh</text>',
            ])

            for tick in range(5):
                value = energy_scale * tick / 4
                y = bottom - (bottom - top) * tick / 4
                parts.append(
                    f'<line x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}" '
                    'stroke="#e1e9ed"/>'
                    f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" '
                    f'font-family="sans-serif" font-size="11" fill="#52646f">'
                    f'{value:.3f}</text>'
                )

            tick_interval = 1 if bucket_hours in (None, 24) else 2
            for bucket in range(bucket_count):
                period_start, period_end, time_label = periods[bucket]
                center_x = left + (bucket + 0.5) * group_width
                if bucket % tick_interval == 0:
                    parts.append(
                        f'<text x="{center_x:.1f}" y="{bottom + 8}" text-anchor="middle" '
                        f'font-family="sans-serif" font-size="10" fill="#52646f">'
                        f'{time_label}</text>'
                    )
                for station_index, station in enumerate(stations):
                    energy_mwh, covered_hours = bucket_results[station][bucket]
                    cluster_width = (
                        len(stations) * bar_width
                        + max(0, len(stations) - 1) * bar_gap
                    )
                    x = (
                        center_x
                        - cluster_width / 2
                        + station_index * (bar_width + bar_gap)
                    )
                    bar_height = (bottom - top) * energy_mwh / energy_scale
                    y = bottom - bar_height
                    if covered_hours:
                        status = "valid-zero" if energy_mwh == 0 else "valid"
                        if energy_mwh == 0:
                            bar_height = 3.0
                            y = bottom - bar_height
                        fill = colors[station]
                        stroke = ""
                    else:
                        status = "missing"
                        bar_height = 12.0
                        y = bottom - bar_height
                        fill = "url(#missing-data-pattern)"
                        stroke = ' stroke="#52646f" stroke-width="0.5"'
                    if covered_hours:
                        coverage_label = (
                            f"{covered_hours / 24:.2f} days valid"
                            if bucket_hours is None
                            else f"{covered_hours * 60:.0f} min valid"
                        )
                    else:
                        coverage_label = "No valid data"
                    tooltip = (
                        f"{station} | {format_website_datetime(period_start)} to "
                        f"{format_website_datetime(period_end)} CET/CEST | "
                        f"{energy_mwh:.3f} MWh | "
                        f"{coverage_label}"
                    )
                    parts.append(
                        f'<rect class="energy-bar" data-status="{status}" '
                        f'data-station="{escape(station, quote=True)}" '
                        f'data-period="{period_start.isoformat()}" x="{x:.1f}" y="{y:.1f}" '
                        f'width="{bar_width:.1f}" height="{bar_height:.1f}" '
                        f'fill="{fill}"{stroke}>'
                        f'<title>{escape(tooltip)}</title></rect>'
                    )

            parts.extend([
                f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" '
                'stroke="#52646f"/>',
                f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" '
                'stroke="#52646f"/>',
                f'<text x="{(left + right) / 2}" y="{bottom + 43}" '
                'text-anchor="middle" font-family="sans-serif" font-size="13" '
                f'fill="#33515f">{period_unit.title()} '
                'starting (CET/CEST)</text>',
                f'<text x="20" y="{(top + bottom) / 2}" text-anchor="middle" '
                f'transform="rotate(-90 20 {(top + bottom) / 2})" '
                'font-family="sans-serif" font-size="13" fill="#33515f">'
                f'Energy per {period_unit} (MWh)</text>',
            ])

    parts.append("</svg>")
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(parts), encoding="utf-8")


def write_energy_last_24_hours_svg(database: str, output: str) -> None:
    write_energy_period_svg(database, output, 24, "24 hours", 1)


def write_energy_last_7_days_svg(database: str, output: str) -> None:
    write_energy_period_svg(database, output, 7 * 24, "7 days", 24)


def write_energy_last_12_months_svg(database: str, output: str) -> None:
    write_energy_period_svg(database, output, None, "12 months", None)


def write_wind_speed_histogram_data(database: str, output: str) -> None:
    with sqlite3.connect(database) as connection:
        rows = connection.execute(
            """
            SELECT station, fetched_at, wind_speed_m_s
            FROM measurements
            WHERE wind_speed_m_s IS NOT NULL
            ORDER BY station COLLATE NOCASE, fetched_at
            """
        ).fetchall()

    records_by_station: dict[str, list[tuple[str, float]]] = {}
    for station, fetched_at, speed in rows:
        records_by_station.setdefault(station, []).append((fetched_at, float(speed)))

    weighted_speeds_by_station: dict[str, list[tuple[float, float]]] = {}
    for station, records in records_by_station.items():
        weighted_speeds: list[tuple[float, float]] = []
        for index, (fetched_at, speed) in enumerate(records):
            if index + 1 == len(records):
                weight = 1.0
            else:
                next_fetched_at = records[index + 1][0]
                elapsed_minutes = (
                    _utc_datetime(next_fetched_at) - _utc_datetime(fetched_at)
                ).total_seconds() / 60
                weight = (
                    elapsed_minutes / WIND_SPEED_HISTOGRAM_SAMPLE_INTERVAL_MINUTES
                    if 0 < elapsed_minutes <= MAX_INTEGRATION_GAP_MINUTES
                    else 0.0
                )
            if weight > 0:
                weighted_speeds.append((speed, round(weight, 3)))
        weighted_speeds_by_station[station] = weighted_speeds

    all_speeds = [
        speed
        for weighted_speeds in weighted_speeds_by_station.values()
        for speed, _ in weighted_speeds
    ]
    if all_speeds:
        first_bin = min(
            0, math.floor(min(all_speeds) / WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S)
        )
        last_bin = max(
            0, math.floor(max(all_speeds) / WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S)
        )
        bin_starts = [
            bin_index * WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S
            for bin_index in range(first_bin, last_bin + 1)
        ]
        stations = []
        for station, weighted_speeds in weighted_speeds_by_station.items():
            counts = [0.0] * len(bin_starts)
            for speed, weight in weighted_speeds:
                bin_index = math.floor(speed / WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S) - first_bin
                counts[bin_index] += weight
            stations.append({"name": station, "counts": counts})
    else:
        bin_starts = []
        stations = []

    payload = {
        "bin_width_m_s": WIND_SPEED_HISTOGRAM_BIN_WIDTH_M_S,
        "bin_starts_m_s": bin_starts,
        "stations": stations,
    }
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, separators=(",", ":"))
        file.write("\n")


def write_history_markdown(
    database: str,
    output: str,
    max_fetches: int = 100,
) -> None:
    with sqlite3.connect(database) as connection:
        row_count, fetch_count = connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT fetched_at) FROM measurements"
        ).fetchone()
        rows = connection.execute(
            """
            SELECT fetched_at, station, observed_at, wind_speed, wind_speed_unit,
                   wind_speed_m_s, active_power_mw, wind_direction
            FROM measurements
            WHERE fetched_at IN (
                SELECT fetched_at
                FROM measurements
                GROUP BY fetched_at
                ORDER BY fetched_at DESC
                LIMIT ?
            )
            ORDER BY fetched_at DESC, station COLLATE NOCASE
            """,
            (max_fetches,),
        ).fetchall()
        source_url = connection.execute(
            "SELECT source_url FROM measurements ORDER BY fetched_at DESC LIMIT 1"
        ).fetchone()

    shown_fetches = len({row[0] for row in rows})
    fetch_word = "fetch" if fetch_count == 1 else "fetches"
    shown_fetch_word = "fetch" if shown_fetches == 1 else "fetches"
    point_word = "point" if row_count == 1 else "points"
    lines = [
        "# Wind measurement history",
        "",
        f"_Generated: {format_website_datetime(_utc_datetime(utc_now()))} CET/CEST_",
        "",
        f"Database total: **{row_count} measurement {point_word}** across "
        f"**{fetch_count} {fetch_word}**.",
        f"This table shows the newest **{shown_fetches} {shown_fetch_word}** "
        f"({len(rows)} points).",
        "",
        "`fetched_at` is displayed in Europe/Zurich time (CET/CEST). "
        "`observed_at` is preserved as returned by the source, displayed in "
        "European date format, and has no known timezone.",
        "Wind speed includes the source value and its unit, plus a normalized m/s value. "
        "`active_power_mw` is an estimate; its per-fetch turbine assumptions are in "
        "`fetch_metadata` in the SQLite database.",
        "",
        "| Fetched at (CET/CEST) | Station | Observed at (source; timezone unknown) | Wind speed (source) | Wind speed (m/s) | Estimated power (MW) | Direction |",
        "|---|---|---|---:|---:|---:|---|",
    ]
    for fetched_at, station, observed_at, speed, unit, speed_m_s, power, direction in rows:
        source_speed = f"{speed:g} {unit}" if unit else f"{speed:g} (unit unknown)"
        direction_text = (
            f"{direction:g}°"
            if isinstance(direction, (int, float))
            else (str(direction) if direction else "—")
        )
        values = (
            format_website_datetime(_utc_datetime(fetched_at)),
            station,
            format_source_datetime(observed_at),
            source_speed,
            f"{speed_m_s:.3f}" if speed_m_s is not None else "—",
            f"{power:.3f}" if power is not None else "—",
            direction_text,
        )
        cells = [str(value).replace("|", r"\|").replace("\n", " ") for value in values]
        lines.append("| " + " | ".join(cells) + " |")
    if source_url:
        lines.extend(["", f"Source: [{source_url[0]}]({source_url[0]})"])
    lines.append("")

    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")


def active_power_mw(
    wind_speed_m_s: float,
    rated_power_mw: float = DEFAULT_RATED_POWER_MW,
    rotor_diameter_m: float = DEFAULT_ROTOR_DIAMETER_M,
    air_density_kg_m3: float = DEFAULT_AIR_DENSITY_KG_M3,
    power_coefficient: float = DEFAULT_POWER_COEFFICIENT,
    cut_in_m_s: float = DEFAULT_CUT_IN_M_S,
    cut_out_m_s: float = DEFAULT_CUT_OUT_M_S,
) -> float:
    if wind_speed_m_s < cut_in_m_s or wind_speed_m_s >= cut_out_m_s:
        return 0.0
    swept_area_m2 = 3.141592653589793 * (rotor_diameter_m / 2.0) ** 2
    aerodynamic_power_w = (
        0.5
        * air_density_kg_m3
        * swept_area_m2
        * power_coefficient
        * wind_speed_m_s ** 3
    )
    return round(min(aerodynamic_power_w / 1_000_000.0, rated_power_mw), 3)


def power_curve_svg(
    readings: list[dict[str, object]],
    turbine: dict[str, object] | None = None,
) -> str:
    turbine = turbine or {
        "rated_power_mw": DEFAULT_RATED_POWER_MW,
        "rotor_diameter_m": DEFAULT_ROTOR_DIAMETER_M,
        "air_density_kg_m3": DEFAULT_AIR_DENSITY_KG_M3,
        "power_coefficient": DEFAULT_POWER_COEFFICIENT,
        "cut_in_m_s": DEFAULT_CUT_IN_M_S,
        "cut_out_m_s": DEFAULT_CUT_OUT_M_S,
    }
    rated = float(turbine["rated_power_mw"])
    rotor_area_m2 = 3.141592653589793 * (float(turbine["rotor_diameter_m"]) / 2.0) ** 2
    available_power_coefficient = (
        0.5
        * float(turbine["air_density_kg_m3"])
        * rotor_area_m2
        * float(turbine["power_coefficient"])
    )
    rated_speed_m_s = (rated * 1_000_000 / available_power_coefficient) ** (1 / 3)
    cut_in_m_s = float(turbine["cut_in_m_s"])
    cut_out_m_s = float(turbine["cut_out_m_s"])
    left, right, top, bottom = 78, 748, 52, 360
    max_m_s = max(30.0, cut_out_m_s + 5.0)
    width = right - left
    height = bottom - top

    def x(ms: float) -> float:
        return left + ms / max_m_s * width

    def y(mw: float) -> float:
        return bottom - mw / rated * height

    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="820" height="460" viewBox="0 0 820 460" role="img" '
        'aria-label="Power against wind speed with current operating points">',
        '<rect width="820" height="460" fill="white"/>',
        '<text x="410" y="25" text-anchor="middle" font-family="sans-serif" font-size="18" font-weight="bold">'
        'Wind turbine power curve and current operating points</text>',
        '<desc>Blue line shows estimated turbine power. Dashed lines mark cut-in, rated speed, and cut-out. '
        'Colored circles show current estimated station operating points.</desc>',
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#333"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#333"/>',
    ]

    for value in range(0, int(rated) + 1):
        gy = y(float(value))
        parts.append(
            f'<line x1="{left}" y1="{gy:.1f}" x2="{right}" y2="{gy:.1f}" '
            'stroke="#ddd" stroke-width="1"/>'
            f'<text x="{left - 12}" y="{gy + 5:.1f}" text-anchor="end" '
            f'font-family="sans-serif" font-size="12">{value} MW</text>'
        )

    tick_step = 5.0
    ms_tick = 0.0
    while ms_tick <= max_m_s:
        gx = x(ms_tick)
        kmh_tick = ms_tick * 3.6
        parts.append(
            f'<line x1="{gx:.1f}" y1="{bottom}" x2="{gx:.1f}" y2="{bottom + 6}" stroke="#333"/>'
            f'<text x="{gx:.1f}" y="{bottom + 22}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="12">{ms_tick:g} m/s</text>'
            f'<text x="{gx:.1f}" y="{top - 16}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="12">{kmh_tick:g} km/h</text>'
        )
        ms_tick += tick_step

    parts.extend([
        f'<text x="{(left + right) / 2:.1f}" y="{bottom + 43}" text-anchor="middle" '
        'font-family="sans-serif" font-size="13" font-weight="bold">Wind speed (m/s and km/h)</text>',
        f'<text x="20" y="{(top + bottom) / 2:.1f}" text-anchor="middle" '
        f'transform="rotate(-90 20 {(top + bottom) / 2:.1f})" '
        'font-family="sans-serif" font-size="13" font-weight="bold">Active power (MW)</text>',
    ])

    curve_points: list[str] = []
    for index in range(121):
        ms = index / 4.0
        mw = active_power_mw(
            ms,
            rated_power_mw=rated,
            rotor_diameter_m=float(turbine["rotor_diameter_m"]),
            air_density_kg_m3=float(turbine["air_density_kg_m3"]),
            power_coefficient=float(turbine["power_coefficient"]),
            cut_in_m_s=float(turbine["cut_in_m_s"]),
            cut_out_m_s=float(turbine["cut_out_m_s"]),
        )
        if ms <= max_m_s:
            curve_points.append(f"{x(ms):.1f},{y(mw):.1f}")
    parts.append(
        '<polyline points="' + " ".join(curve_points) +
        '" fill="none" stroke="#52646f" stroke-width="4" stroke-linejoin="round"/>'
    )

    operating_points = [
        (cut_in_m_s, f"Cut-in {cut_in_m_s:g} m/s"),
        (rated_speed_m_s, f"Rated {rated_speed_m_s:.1f} m/s"),
        (cut_out_m_s, f"Cut-out {cut_out_m_s:g} m/s"),
    ]
    for speed, label in operating_points:
        marker_x = x(speed)
        parts.append(
            f'<line x1="{marker_x:.1f}" y1="{top}" x2="{marker_x:.1f}" y2="{bottom}" '
            'stroke="#52646f" stroke-width="1.5" stroke-dasharray="5 5"/>'
            f'<text x="{marker_x:.1f}" y="{top + 14}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="10" fill="#334e5a">{label}</text>'
        )
    parts.append(
        f'<circle cx="{x(rated_speed_m_s):.1f}" cy="{y(rated):.1f}" r="6" '
        'fill="#52646f" stroke="white" stroke-width="2"/>'
    )

    colors = station_color_map(str(reading["station"]) for reading in readings)
    legend_y = bottom + 72
    for index, reading in enumerate(readings):
        speed = float(reading["wind_speed"])
        unit = reading.get("wind_speed_unit")
        ms = speed if unit == "m/s" else speed / 3.6
        mw = float(reading.get("active_power_mw", 0))
        px, py = x(ms), y(mw)
        station_name = str(reading["station"])
        color = colors[station_name]
        station = station_name.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        parts.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="7" fill="{color}" stroke="white" stroke-width="2"/>'
            f'<text x="{min(right, px + 9):.1f}" y="{max(top + 12, py - 9):.1f}" '
            f'font-family="sans-serif" font-size="11" fill="{color}">'
            f'{station}: {ms:.1f} m/s, {mw:g} MW</text>'
        )
        parts.append(
            f'<circle cx="{left + index * 150}" cy="{legend_y}" r="5" fill="{color}"/>'
            f'<text x="{left + 10 + index * 150}" y="{legend_y + 4}" '
            f'font-family="sans-serif" font-size="11">{station}</text>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def write_power_curve_svg(
    readings: list[dict[str, object]],
    output: str,
    turbine: dict[str, object] | None = None,
) -> None:
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(power_curve_svg(readings, turbine), encoding="utf-8")


def format_markdown(
    readings: list[dict[str, object]],
    fetched_at: str,
    turbine: dict[str, object] | None = None,
) -> str:
    turbine = turbine or {
        "rated_power_mw": DEFAULT_RATED_POWER_MW,
        "rotor_diameter_m": DEFAULT_ROTOR_DIAMETER_M,
        "hub_height_m": DEFAULT_HUB_HEIGHT_M,
        "power_coefficient": DEFAULT_POWER_COEFFICIENT,
    }
    lines = [
        "# Zürichwind current measurements",
        "",
        f"_Fetched: {format_website_datetime(_utc_datetime(fetched_at))} CET/CEST_",
        "",
        (
            f"_Estimated active power: {turbine['rated_power_mw']:g} MW rated, "
            f"{turbine['rotor_diameter_m']:g} m rotor, "
            f"{turbine['hub_height_m']:g} m hub height, "
            f"{turbine['power_coefficient']:g} power coefficient._"
        ),
        "",
        "| Station | Wind speed | Active power | Direction | Observed at (source; timezone unknown) |",
        "|---|---:|---:|---:|---|",
    ]
    for reading in readings:
        speed = reading["wind_speed"]
        unit = reading.get("wind_speed_unit")
        speed_text = f"{speed:g}{' ' + str(unit) if unit else ''}"
        active_power = reading.get("active_power_mw")
        power_text = f"{active_power:g} MW" if isinstance(active_power, (int, float)) else "—"
        direction = reading.get("wind_direction")
        direction_text = f"{direction:g}°" if isinstance(direction, float) else (str(direction) if direction else "—")
        lines.append(
            f"| {reading['station']} | {speed_text} | {power_text} | {direction_text} | "
            f"{format_source_datetime(reading.get('observed_at'))} |"
        )
    lines.extend([
        "",
        "## Power curve",
        "",
        "![Typical wind turbine power curve and current operating points](power_curve.svg)",
        "",
        "The bottom axis shows wind speed in m/s and the top axis shows the equivalent km/h.",
    ])
    lines.extend(["", f"Source: [{SOURCE_URL}]({SOURCE_URL})", ""])
    return "\n".join(lines)


def write_markdown(
    readings: list[dict[str, object]],
    output: str,
    fetched_at: str,
    turbine: dict[str, object] | None = None,
) -> None:
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as file:
        file.write(format_markdown(readings, fetched_at, turbine))


def main() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("--output", default="data/latest.json")
    argument_parser.add_argument("--markdown-output", default="data/latest.md")
    argument_parser.add_argument("--power-curve-output", default="data/power_curve.svg")
    argument_parser.add_argument("--database", default="data/measurements.sqlite")
    argument_parser.add_argument("--energy-history-output", default="data/energy_history.svg")
    argument_parser.add_argument(
        "--energy-last-24-hours-output",
        default="data/energy_last_24_hours.svg",
    )
    argument_parser.add_argument(
        "--energy-last-7-days-output",
        default="data/energy_last_7_days.svg",
    )
    argument_parser.add_argument(
        "--energy-last-12-months-output",
        default="data/energy_last_12_months.svg",
    )
    argument_parser.add_argument(
        "--wind-speed-histogram-output",
        default="data/wind_speed_histogram.json",
    )
    argument_parser.add_argument("--history-markdown-output", default="data/history.md")
    argument_parser.add_argument("--rated-power-mw", type=float, default=DEFAULT_RATED_POWER_MW)
    argument_parser.add_argument("--rotor-diameter-m", type=float, default=DEFAULT_ROTOR_DIAMETER_M)
    argument_parser.add_argument("--hub-height-m", type=float, default=DEFAULT_HUB_HEIGHT_M)
    argument_parser.add_argument("--air-density", type=float, default=DEFAULT_AIR_DENSITY_KG_M3)
    argument_parser.add_argument("--power-coefficient", type=float, default=DEFAULT_POWER_COEFFICIENT)
    argument_parser.add_argument("--cut-in-m-s", type=float, default=DEFAULT_CUT_IN_M_S)
    argument_parser.add_argument("--cut-out-m-s", type=float, default=DEFAULT_CUT_OUT_M_S)
    argument_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and validate readings without writing snapshots or history",
    )
    args = argument_parser.parse_args()
    if (
        args.rated_power_mw <= 0
        or args.rotor_diameter_m <= 0
        or args.hub_height_m <= 0
        or args.air_density <= 0
        or args.power_coefficient <= 0
        or args.cut_in_m_s < 0
        or args.cut_out_m_s <= args.cut_in_m_s
    ):
        print("Invalid turbine parameters.", file=sys.stderr)
        return 1
    try:
        html = fetch_page()
        try:
            readings = fetch_station_measurements(html)
        except (OSError, URLError, json.JSONDecodeError, ValueError):
            readings = extract_measurements(html)
        for reading in readings:
            wind_speed = float(reading["wind_speed"])
            unit = reading.get("wind_speed_unit")
            wind_speed_m_s = to_meters_per_second(wind_speed, unit)
            reading["wind_speed_m_s"] = wind_speed_m_s
            reading["active_power_mw"] = active_power_mw(
                wind_speed_m_s,
                rated_power_mw=args.rated_power_mw,
                rotor_diameter_m=args.rotor_diameter_m,
                air_density_kg_m3=args.air_density,
                power_coefficient=args.power_coefficient,
                cut_in_m_s=args.cut_in_m_s,
                cut_out_m_s=args.cut_out_m_s,
            )
        if args.dry_run:
            stations = ", ".join(str(reading["station"]) for reading in readings)
            print(
                f"Dry run validated readings for {len(readings)} stations "
                f"({stations}); no files or database were modified."
            )
            return 0
        turbine = {
            "rated_power_mw": args.rated_power_mw,
            "rotor_diameter_m": args.rotor_diameter_m,
            "hub_height_m": args.hub_height_m,
            "air_density_kg_m3": args.air_density,
            "power_coefficient": args.power_coefficient,
            "cut_in_m_s": args.cut_in_m_s,
            "cut_out_m_s": args.cut_out_m_s,
            "estimation_method": "0.5 * air_density * swept_area * power_coefficient * wind_speed^3",
            "assumption_note": (
                "The 5 MW rating comes from a modern-turbine example on the site. "
                "Rotor diameter and power curve are not published and are configurable assumptions."
            ),
        }
        fetched_at = str(readings[0]["fetched_at"])
        write_snapshot(readings, args.output, turbine, fetched_at)
        save_measurements_to_database(readings, args.database, turbine)
        write_energy_history_svg(args.database, args.energy_history_output)
        write_energy_last_24_hours_svg(args.database, args.energy_last_24_hours_output)
        write_energy_last_7_days_svg(args.database, args.energy_last_7_days_output)
        write_energy_last_12_months_svg(args.database, args.energy_last_12_months_output)
        write_wind_speed_histogram_data(args.database, args.wind_speed_histogram_output)
        write_history_markdown(args.database, args.history_markdown_output)
        write_markdown(readings, args.markdown_output, fetched_at, turbine)
        write_power_curve_svg(readings, args.power_curve_output, turbine)
    except (OSError, URLError, ValueError) as error:
        print(f"Unable to fetch Zürichwind measurements: {error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"Unable to update measurement history: {error}", file=sys.stderr)
        return 1
    print(
        f"Saved readings for {len(readings)} stations to {args.output} "
        f"and {args.markdown_output}; history stored in {args.database} "
        f"and plotted in {args.energy_history_output} and "
        f"{args.energy_last_24_hours_output}, {args.energy_last_7_days_output}, "
        f"{args.energy_last_12_months_output}, and {args.wind_speed_histogram_output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
