#!/usr/bin/env python3
"""Cache ECB reference rates used to compare financial values in CHF/MWh."""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import io
import math
from pathlib import Path
import sqlite3
import sys
from typing import TypedDict
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ECB_DATA_URL = "https://data-api.ecb.europa.eu/service/data/EXR"
ECB_SOURCE = "European Central Bank reference exchange rates"
USER_AGENT = "zuerichwind-financial-comparison/1.0"
RATE_LOOKBACK_DAYS = 7


class ExchangeRateRecord(TypedDict):
    rate_date: str
    chf_per_eur: float
    usd_per_eur: float


def parse_rate_csv(payload: str) -> dict[str, float]:
    reader = csv.DictReader(io.StringIO(payload))
    if not reader.fieldnames or not {"TIME_PERIOD", "OBS_VALUE"} <= set(reader.fieldnames):
        raise ValueError("ECB response is missing its date or exchange-rate columns.")
    rates: dict[str, float] = {}
    for row in reader:
        rate_date = row.get("TIME_PERIOD")
        raw_value = row.get("OBS_VALUE")
        if not rate_date or not raw_value:
            continue
        try:
            date.fromisoformat(rate_date)
            rate = float(raw_value)
        except ValueError as error:
            raise ValueError("ECB returned an invalid exchange-rate observation.") from error
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError(f"ECB returned an invalid exchange rate: {raw_value!r}")
        if rate_date in rates:
            raise ValueError(f"ECB returned a duplicate rate for {rate_date}.")
        rates[rate_date] = rate
    if not rates:
        raise ValueError("ECB returned no usable exchange rates.")
    return rates


def fetch_rate_csv(
    currency: str,
    start_date: date,
    end_date: date,
) -> str:
    if currency not in {"CHF", "USD"}:
        raise ValueError(f"Unsupported ECB reference currency: {currency}")
    query = urlencode({
        "startPeriod": start_date.isoformat(),
        "endPeriod": end_date.isoformat(),
        "format": "csvdata",
    })
    request = Request(
        f"{ECB_DATA_URL}/D.{currency}.EUR.SP00.A?{query}",
        headers={"Accept": "text/csv", "User-Agent": USER_AGENT},
    )
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8")


def combine_exchange_rates(
    chf_rates: dict[str, float],
    usd_rates: dict[str, float],
) -> list[ExchangeRateRecord]:
    common_dates = sorted(chf_rates.keys() & usd_rates.keys())
    if not common_dates:
        raise ValueError("ECB returned no matching CHF/EUR and USD/EUR dates.")
    return [
        {
            "rate_date": rate_date,
            "chf_per_eur": chf_rates[rate_date],
            "usd_per_eur": usd_rates[rate_date],
        }
        for rate_date in common_dates
    ]


def _has_rates_for_fetch_date(database: str, now: datetime) -> bool:
    database_path = Path(database)
    if not database_path.is_file():
        return False
    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        table_exists = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'ecb_exchange_rates'
            """
        ).fetchone()
        if table_exists is None:
            return False
        fetched_at = connection.execute(
            "SELECT MAX(fetched_at_utc) FROM ecb_exchange_rates"
        ).fetchone()[0]
    finally:
        connection.close()
    if fetched_at is None:
        return False
    last_fetch_date = datetime.fromisoformat(
        fetched_at.replace("Z", "+00:00")
    ).astimezone(timezone.utc).date()
    return last_fetch_date == now.astimezone(timezone.utc).date()


def save_exchange_rates(
    records: list[ExchangeRateRecord],
    database: str,
    fetched_at: datetime,
) -> int:
    if fetched_at.tzinfo is None:
        raise ValueError("The exchange-rate fetch timestamp must include a timezone.")
    database_path = Path(database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    fetched_at_utc = fetched_at.astimezone(timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS ecb_exchange_rates (
                rate_date TEXT PRIMARY KEY,
                chf_per_eur REAL NOT NULL CHECK (chf_per_eur > 0),
                usd_per_eur REAL NOT NULL CHECK (usd_per_eur > 0),
                fetched_at_utc TEXT NOT NULL,
                source TEXT NOT NULL
            )
            """
        )
        connection.executemany(
            """
            INSERT INTO ecb_exchange_rates (
                rate_date, chf_per_eur, usd_per_eur, fetched_at_utc, source
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(rate_date) DO UPDATE SET
                chf_per_eur = excluded.chf_per_eur,
                usd_per_eur = excluded.usd_per_eur,
                fetched_at_utc = excluded.fetched_at_utc,
                source = excluded.source
            """,
            [
                (
                    record["rate_date"],
                    record["chf_per_eur"],
                    record["usd_per_eur"],
                    fetched_at_utc,
                    ECB_SOURCE,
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


def update_exchange_rate_database(
    database: str,
    now: datetime | None = None,
    force: bool = False,
) -> tuple[int, str, str, bool]:
    fetched_at = now or datetime.now(timezone.utc)
    if fetched_at.tzinfo is None:
        raise ValueError("The exchange-rate fetch timestamp must include a timezone.")
    if not force and _has_rates_for_fetch_date(database, fetched_at):
        return 0, "cached", "cached", False

    end_date = fetched_at.astimezone(timezone.utc).date()
    start_date = end_date - timedelta(days=RATE_LOOKBACK_DAYS)
    chf_rates = parse_rate_csv(fetch_rate_csv("CHF", start_date, end_date))
    usd_rates = parse_rate_csv(fetch_rate_csv("USD", start_date, end_date))
    records = combine_exchange_rates(chf_rates, usd_rates)
    saved = save_exchange_rates(records, database, fetched_at)
    return saved, records[0]["rate_date"], records[-1]["rate_date"], True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        default="data/electricity_prices.sqlite",
        help="separate SQLite database for electricity price references",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="refresh exchange rates even if rates were fetched today",
    )
    args = parser.parse_args()
    try:
        saved, first_date, last_date, refreshed = update_exchange_rate_database(
            args.database,
            force=args.force,
        )
    except (OSError, URLError, ValueError, sqlite3.Error) as error:
        print(f"Unable to update ECB exchange rates: {error}", file=sys.stderr)
        return 1
    if refreshed:
        print(
            f"Saved or refreshed {saved} ECB exchange-rate records in "
            f"{args.database} ({first_date} to {last_date})."
        )
    else:
        print(f"ECB exchange rates in {args.database} are current for today.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
