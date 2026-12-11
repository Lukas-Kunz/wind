#!/usr/bin/env python3
"""Fetch wind readings exposed as structured JSON or HTML tables on Zürichwind."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import re
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen

SOURCE_URL = (
    "https://www.zuerichwind.ch/de/zuerichwind/windprojekte/"
    "windmessungen.html"
)
EXPECTED_STATIONS = 3
USER_AGENT = "zuerichwind-measurements/1.0 (+https://github.com/Lukas-Kunz/wind)"

STATION_KEYS = {"station", "stationname", "messstation", "standort", "location", "ort", "name"}
SPEED_KEYS = {"windspeed", "windgeschwindigkeit", "geschwindigkeit", "speed"}
DIRECTION_KEYS = {"winddirection", "windrichtung", "direction", "richtung"}
TIME_KEYS = {"timestamp", "datetime", "date", "time", "zeit", "messzeit", "observedat"}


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


def write_snapshot(readings: list[dict[str, object]], output: str) -> None:
    payload = {"fetched_at": utc_now(), "source_url": SOURCE_URL, "measurements": readings}
    with open(output, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2)
        file.write("\n")


def main() -> int:
    argument_parser = argparse.ArgumentParser(description=__doc__)
    argument_parser.add_argument("--output", default="data/latest.json")
    args = argument_parser.parse_args()
    try:
        html = fetch_page()
        readings = extract_measurements(html)
        write_snapshot(readings, args.output)
    except (OSError, URLError, ValueError) as error:
        print(f"Unable to fetch Zürichwind measurements: {error}", file=sys.stderr)
        return 1
    print(f"Saved readings for {len(readings)} stations to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
