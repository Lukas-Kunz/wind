#!/usr/bin/env python3
"""Cache ElCom's H4 standard household tariffs for the three wind stations."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import TypedDict
from urllib.error import URLError
from urllib.request import Request, urlopen

ELCOM_PAGE_URL = "https://www.strompreis.elcom.admin.ch/"
ELCOM_GRAPHQL_URL = "https://www.strompreis.elcom.admin.ch/api/graphql"
ELCOM_SOURCE = "ElCom Swiss electricity price dashboard"
REFRESH_INTERVAL = timedelta(days=30)
TARIFF_CATEGORY = "H4"
TARIFF_PRODUCT = "standard"
PRICE_COMPONENT = "total"
STATIONS = {
    "Ossingen": 37,
    "Rickenbach": 225,
    "Zünikon (Gemeinde Wiesendangen)": 298,
}


class TariffRecord(TypedDict):
    period: str
    station: str
    municipality_id: int
    municipality: str
    price_rp_kwh: float
    operators: str


def _utc_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("The tariff fetch timestamp must include a timezone.")
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def fetch_current_period() -> str:
    request = Request(
        ELCOM_PAGE_URL,
        headers={"Accept": "text/html", "User-Agent": "zuerichwind-dashboard/1.0"},
    )
    with urlopen(request, timeout=30) as response:
        html = response.read().decode("utf-8")
    return parse_current_period(html)


def parse_current_period(html: str) -> str:
    match = re.search(
        r'<script id="__RUNTIME_ENV__" type="application/json">(.*?)</script>',
        html,
        re.DOTALL,
    )
    if match is None:
        raise ValueError("ElCom page is missing its tariff-period metadata.")
    runtime = json.loads(match.group(1))
    period = runtime.get("CURRENT_PERIOD") if isinstance(runtime, dict) else None
    if not isinstance(period, str) or re.fullmatch(r"\d{4}", period) is None:
        raise ValueError(f"ElCom returned an invalid current tariff period: {period!r}")
    return period


def fetch_tariff_payload(period: str) -> dict[str, object]:
    municipality_ids = ",".join(f'"{number}"' for number in STATIONS.values())
    query = (
        'query { observations(locale: "de", filters: { '
        f'period: ["{period}"], category: ["{TARIFF_CATEGORY}"], '
        f'product: ["{TARIFF_PRODUCT}"], municipality: [{municipality_ids}] '
        "}, observationKind: Municipality) { ... on OperatorObservation { "
        "period municipality municipalityLabel operatorLabel category "
        f"value(priceComponent: {PRICE_COMPONENT}) coverageRatio "
        "} } }"
    )
    request = Request(
        ELCOM_GRAPHQL_URL,
        data=json.dumps({"query": query}).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "zuerichwind-dashboard/1.0",
        },
    )
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("ElCom returned a non-object tariff response.")
    return payload


def parse_tariff_payload(
    payload: dict[str, object],
    period: str,
) -> list[TariffRecord]:
    if payload.get("errors"):
        raise ValueError(f"ElCom GraphQL error: {payload['errors']}")
    data = payload.get("data")
    observations = data.get("observations") if isinstance(data, dict) else None
    if not isinstance(observations, list):
        raise ValueError("ElCom response is missing tariff observations.")

    station_by_id = {municipality_id: station for station, municipality_id in STATIONS.items()}
    grouped: dict[int, list[tuple[str, str, float, float]]] = {}
    for observation in observations:
        if not isinstance(observation, dict):
            raise ValueError("ElCom returned a malformed tariff observation.")
        if (
            observation.get("period") != period
            or observation.get("category") != TARIFF_CATEGORY
        ):
            continue
        try:
            municipality_id = int(observation["municipality"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("ElCom returned an invalid municipality identifier.") from error
        if municipality_id not in station_by_id:
            continue
        value = observation.get("value")
        coverage = observation.get("coverageRatio")
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or isinstance(coverage, bool)
            or not isinstance(coverage, (int, float))
            or not math.isfinite(coverage)
            or coverage < 0
        ):
            raise ValueError(
                f"ElCom returned invalid price or coverage for municipality "
                f"{municipality_id}."
            )
        municipality = observation.get("municipalityLabel")
        operator = observation.get("operatorLabel")
        if not isinstance(municipality, str) or not municipality.strip():
            raise ValueError(
                f"ElCom returned no municipality name for municipality {municipality_id}."
            )
        if not isinstance(operator, str) or not operator.strip():
            raise ValueError(
                f"ElCom returned no operator name for municipality {municipality_id}."
            )
        grouped.setdefault(municipality_id, []).append(
            (municipality.strip(), operator.strip(), float(value), float(coverage))
        )

    records: list[TariffRecord] = []
    for station, municipality_id in STATIONS.items():
        observations_for_municipality = grouped.get(municipality_id, [])
        if not observations_for_municipality:
            raise ValueError(
                f"ElCom returned no {period} H4 tariff for {station} "
                f"(municipality {municipality_id})."
            )
        weights = [entry[3] for entry in observations_for_municipality]
        if sum(weights) == 0:
            weights = [1.0] * len(observations_for_municipality)
        price = sum(
            entry[2] * weight
            for entry, weight in zip(observations_for_municipality, weights)
        ) / sum(weights)
        records.append({
            "period": period,
            "station": station,
            "municipality_id": municipality_id,
            "municipality": observations_for_municipality[0][0],
            "price_rp_kwh": price,
            "operators": "; ".join(sorted({
                entry[1] for entry in observations_for_municipality
            })),
        })
    return records


def _has_recent_tariffs(database: str, now: datetime) -> bool:
    database_path = Path(database)
    if not database_path.is_file():
        return False
    database_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        table_exists = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'elcom_household_tariffs'
            """
        ).fetchone()
        if table_exists is None:
            return False
        row = connection.execute(
            """
            SELECT COUNT(DISTINCT station), MAX(fetched_at_utc)
            FROM elcom_household_tariffs
            WHERE period = (SELECT MAX(period) FROM elcom_household_tariffs)
            """
        ).fetchone()
    finally:
        connection.close()
    if row is None or row[0] != len(STATIONS) or row[1] is None:
        return False
    fetched_at = datetime.fromisoformat(row[1].replace("Z", "+00:00"))
    return now.astimezone(timezone.utc) - fetched_at < REFRESH_INTERVAL


def save_tariffs(
    records: list[TariffRecord],
    database: str,
    fetched_at: datetime,
) -> int:
    database_path = Path(database)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    fetched_at_utc = _utc_timestamp(fetched_at)
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS elcom_household_tariffs (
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
            INSERT INTO elcom_household_tariffs (
                period, station, municipality_id, municipality, category, product,
                price_component, price_rp_kwh, operators, fetched_at_utc, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(period, station, category, product, price_component)
            DO UPDATE SET
                municipality_id = excluded.municipality_id,
                municipality = excluded.municipality,
                price_rp_kwh = excluded.price_rp_kwh,
                operators = excluded.operators,
                fetched_at_utc = excluded.fetched_at_utc,
                source = excluded.source
            """,
            [
                (
                    record["period"],
                    record["station"],
                    record["municipality_id"],
                    record["municipality"],
                    TARIFF_CATEGORY,
                    TARIFF_PRODUCT,
                    PRICE_COMPONENT,
                    record["price_rp_kwh"],
                    record["operators"],
                    fetched_at_utc,
                    ELCOM_SOURCE,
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


def update_tariff_database(
    database: str,
    now: datetime | None = None,
    force: bool = False,
) -> tuple[int, str, bool]:
    fetched_at = now or datetime.now(timezone.utc)
    if fetched_at.tzinfo is None:
        raise ValueError("The tariff fetch timestamp must include a timezone.")
    if not force and _has_recent_tariffs(database, fetched_at):
        return 0, "cached", False
    period = fetch_current_period()
    records = parse_tariff_payload(fetch_tariff_payload(period), period)
    saved = save_tariffs(records, database, fetched_at)
    return saved, period, True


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
        help="refresh tariffs even if the cached data is less than 30 days old",
    )
    args = parser.parse_args()
    try:
        saved, period, refreshed = update_tariff_database(
            args.database,
            force=args.force,
        )
    except (OSError, URLError, json.JSONDecodeError, ValueError, sqlite3.Error) as error:
        print(f"Unable to update ElCom household tariffs: {error}", file=sys.stderr)
        return 1
    if refreshed:
        print(
            f"Saved or refreshed {saved} ElCom H4 standard tariffs for {period} "
            f"in {args.database} (Rp/kWh)."
        )
    else:
        print(f"ElCom household tariffs in {args.database} are still current.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
