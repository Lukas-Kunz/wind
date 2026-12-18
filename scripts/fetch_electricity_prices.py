#!/usr/bin/env python3
"""Fetch Swiss day-ahead prices from Energy-Charts and store them in SQLite."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import TypedDict
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PRICE_URL = "https://api.energy-charts.info/price"
PRICE_SOURCE = "Energy-Charts API, bidding zone CH"
USER_AGENT = "zuerichwind-electricity-prices/1.0 (+https://github.com/Lukas-Kunz/wind)"


class PriceRecord(TypedDict):
    delivery_start_utc: str
    price_eur_mwh: float
    interval_minutes: int


def _api_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _utc_datetime(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _earliest_wind_measurement(database: str) -> datetime:
    database_uri = f"{Path(database).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        row = connection.execute(
            "SELECT MIN(fetched_at) FROM measurements"
        ).fetchone()
    finally:
        connection.close()
    if row is None or row[0] is None:
        raise ValueError("The wind database contains no measurements to backfill.")
    return _utc_datetime(row[0])


def _earliest_price_delivery(database: str) -> datetime | None:
    database_path = Path(database)
    if not database_path.is_file():
        return None
    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        table_exists = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'day_ahead_prices'
            """
        ).fetchone()
        if table_exists is None:
            return None
        row = connection.execute(
            "SELECT MIN(delivery_start_utc) FROM day_ahead_prices"
        ).fetchone()
    finally:
        connection.close()
    if row is None or row[0] is None:
        return None
    return _utc_datetime(row[0])


def fetch_price_payload(start: datetime, end: datetime) -> dict[str, object]:
    query = urlencode({
        "bzn": "CH",
        "start": _api_timestamp(start),
        "end": _api_timestamp(end),
    })
    request = Request(
        f"{PRICE_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("Energy-Charts returned a non-object price response.")
    return payload


def parse_price_payload(payload: dict[str, object]) -> tuple[list[PriceRecord], str]:
    timestamps = payload.get("unix_seconds")
    prices = payload.get("price")
    unit = payload.get("unit")
    license_info = payload.get("license_info")
    if not isinstance(timestamps, list) or not isinstance(prices, list):
        raise ValueError("Energy-Charts response is missing timestamp or price arrays.")
    if len(timestamps) != len(prices):
        raise ValueError("Energy-Charts timestamp and price arrays have different lengths.")
    if not isinstance(unit, str) or re.sub(r"\s+", "", unit).upper() != "EUR/MWH":
        raise ValueError(f"Unexpected Energy-Charts price unit: {unit!r}")
    if not isinstance(license_info, str) or not license_info.strip():
        raise ValueError("Energy-Charts response is missing its license information.")

    delivery_timestamps: list[int] = []
    price_points: list[tuple[int, float]] = []
    for timestamp, price in zip(timestamps, prices):
        if isinstance(timestamp, bool) or not isinstance(timestamp, int):
            raise ValueError(f"Invalid Energy-Charts timestamp: {timestamp!r}")
        delivery_timestamps.append(timestamp)
        if price is None:
            continue
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            raise ValueError(f"Invalid Energy-Charts price: {price!r}")
        if not math.isfinite(price):
            raise ValueError(f"Non-finite Energy-Charts price: {price!r}")
        price_points.append((timestamp, float(price)))

    delivery_timestamps.sort()
    price_points.sort()
    if not price_points:
        raise ValueError("Energy-Charts returned no usable prices for bidding zone CH.")
    if len(set(delivery_timestamps)) != len(delivery_timestamps):
        raise ValueError("Energy-Charts returned duplicate delivery timestamps.")

    intervals = [
        next_timestamp - timestamp
        for timestamp, next_timestamp in zip(
            delivery_timestamps, delivery_timestamps[1:]
        )
        if 0 < next_timestamp - timestamp <= 3600
        and (next_timestamp - timestamp) % 60 == 0
    ]
    if not intervals:
        raise ValueError("Could not infer the price delivery interval.")
    interval_minutes = Counter(intervals).most_common(1)[0][0] // 60
    records: list[PriceRecord] = [
        {
            "delivery_start_utc": datetime.fromtimestamp(
                timestamp, timezone.utc
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "price_eur_mwh": price,
            "interval_minutes": interval_minutes,
        }
        for timestamp, price in price_points
    ]
    return records, license_info.strip()


def save_prices_to_database(
    records: list[PriceRecord],
    license_info: str,
    database: str,
    fetched_at: datetime,
) -> int:
    database_path = Path(database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    fetched_at_utc = _api_timestamp(fetched_at)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS day_ahead_prices (
                delivery_start_utc TEXT PRIMARY KEY,
                price_eur_mwh REAL NOT NULL,
                interval_minutes INTEGER NOT NULL CHECK (interval_minutes > 0),
                fetched_at_utc TEXT NOT NULL,
                source TEXT NOT NULL,
                license_info TEXT NOT NULL
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO day_ahead_prices (
                delivery_start_utc, price_eur_mwh, interval_minutes,
                fetched_at_utc, source, license_info
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(delivery_start_utc) DO UPDATE SET
                price_eur_mwh = excluded.price_eur_mwh,
                interval_minutes = excluded.interval_minutes,
                fetched_at_utc = excluded.fetched_at_utc,
                source = excluded.source,
                license_info = excluded.license_info
            """,
            [
                (
                    record["delivery_start_utc"],
                    record["price_eur_mwh"],
                    record["interval_minutes"],
                    fetched_at_utc,
                    PRICE_SOURCE,
                    license_info,
                )
                for record in records
            ],
        )
        connection.commit()
        return connection.total_changes
    except sqlite3.Error:
        connection.rollback()
        raise
    finally:
        connection.close()


def update_price_database(
    database: str,
    now: datetime | None = None,
    wind_database: str | None = None,
) -> tuple[int, str, str]:
    fetched_at = now or datetime.now(timezone.utc)
    if fetched_at.tzinfo is None:
        raise ValueError("The fetch timestamp must include a timezone.")
    start = fetched_at - timedelta(days=2)
    end = fetched_at + timedelta(days=2)
    deliveries: list[str] = []
    saved = 0

    payload = fetch_price_payload(start, end)
    records, license_info = parse_price_payload(payload)
    saved += save_prices_to_database(records, license_info, database, fetched_at)
    deliveries.extend((
        records[0]["delivery_start_utc"],
        records[-1]["delivery_start_utc"],
    ))

    if wind_database is not None:
        wind_start = _earliest_wind_measurement(wind_database)
        first_price = _earliest_price_delivery(database)
        backfill_end = min(first_price or fetched_at, fetched_at)
        if wind_start < backfill_end:
            payload = fetch_price_payload(wind_start, backfill_end)
            records, license_info = parse_price_payload(payload)
            saved += save_prices_to_database(
                records, license_info, database, fetched_at
            )
            deliveries.extend((
                records[0]["delivery_start_utc"],
                records[-1]["delivery_start_utc"],
            ))

    return saved, min(deliveries), max(deliveries)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        default="data/electricity_prices.sqlite",
        help="separate SQLite database for day-ahead prices",
    )
    parser.add_argument(
        "--wind-database",
        default="data/measurements.sqlite",
        help="read-only wind database used to backfill price history",
    )
    args = parser.parse_args()
    try:
        saved, first_delivery, last_delivery = update_price_database(
            args.database,
            wind_database=args.wind_database,
        )
    except (OSError, URLError, json.JSONDecodeError, ValueError, sqlite3.Error) as error:
        print(f"Unable to update Swiss day-ahead prices: {error}", file=sys.stderr)
        return 1
    print(
        f"Saved or refreshed {saved} Swiss day-ahead price intervals in "
        f"{args.database} ({first_delivery} to {last_delivery}; EUR/MWh)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
