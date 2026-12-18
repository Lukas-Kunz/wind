#!/usr/bin/env python3
"""Generate estimated wind-power, revenue, and financial comparison plots."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from html import escape
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import TypedDict

if __package__:
    from scripts.fetch_measurements import (
        MAX_INTEGRATION_GAP_MINUTES,
        WEBSITE_TIMEZONE,
        format_website_datetime,
        integrate_energy_window,
        station_color_map,
    )
else:
    from fetch_measurements import (
        MAX_INTEGRATION_GAP_MINUTES,
        WEBSITE_TIMEZONE,
        format_website_datetime,
        integrate_energy_window,
        station_color_map,
    )

PRICE_COLOR = "#6a4c93"
COMPARISON_PERIODS = ("24h", "7d", "12m", "all")
LCOE_BENCHMARK = {
    "source": "IRENA, Renewable Power Generation Costs in 2023, Table 2.3",
    "url": (
        "https://www.irena.org/-/media/Files/IRENA/Agency/Publication/"
        "2024/Sep/IRENA_Renewable_power_generation_costs_in_2023.pdf"
    ),
    "year": 2023,
    "region": "Europe",
    "technology": "onshore wind",
    "low_usd_mwh": 30,
    "weighted_average_usd_mwh": 46,
    "high_usd_mwh": 71,
    "range_percentiles": [5, 95],
}


class RevenueData(TypedDict):
    window_start: datetime
    window_end: datetime
    periods: list[tuple[datetime, datetime, str]]
    bucket_unit: str
    window_label: str
    time_axis_label: str
    stations: list[str]
    colors: dict[str, str]
    revenues_by_station: dict[str, list[float]]
    energies_by_station: dict[str, list[float]]
    coverage_by_station: dict[str, list[float]]
    totals: dict[str, float]
    total_energy: dict[str, float]
    covered_hours: dict[str, float]


def _utc_datetime(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _shift_months(value: datetime, months: int) -> datetime:
    month_index = value.year * 12 + value.month - 1 + months
    return value.replace(
        year=month_index // 12,
        month=month_index % 12 + 1,
        day=1,
    )


def _revenue_window_start(window_end: datetime, period: str) -> datetime:
    if period == "24h":
        return window_end - timedelta(hours=24)
    if period == "7d":
        return window_end - timedelta(days=7)
    if period == "12m":
        local_end = window_end.astimezone(WEBSITE_TIMEZONE)
        current_month_start = local_end.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        return _shift_months(current_month_start, -11).astimezone(timezone.utc)
    raise ValueError(f"Unsupported revenue plot period: {period}")


def _read_wind_data(
    database: str,
    period: str = "24h",
) -> tuple[datetime, dict[str, list[tuple[datetime, float]]], datetime]:
    database_uri = f"{Path(database).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        latest_fetch = connection.execute(
            "SELECT MAX(fetched_at) FROM measurements"
        ).fetchone()[0]
        if latest_fetch is None:
            raise ValueError("The wind database contains no measurements.")
        window_end = _utc_datetime(latest_fetch)
        if period == "all":
            earliest_power = connection.execute(
                """
                SELECT MIN(fetched_at) FROM measurements
                WHERE active_power_mw IS NOT NULL
                """
            ).fetchone()[0]
            window_start = (
                _utc_datetime(earliest_power)
                if earliest_power is not None
                else window_end
            )
        else:
            window_start = _revenue_window_start(window_end, period)
        query_start = (
            window_start - timedelta(minutes=MAX_INTEGRATION_GAP_MINUTES)
        ).isoformat(timespec="seconds")
        query_end = window_end.isoformat(timespec="seconds")
        rows = connection.execute(
            """
            SELECT station, fetched_at, active_power_mw
            FROM measurements
            WHERE active_power_mw IS NOT NULL
              AND fetched_at >= ? AND fetched_at <= ?
            ORDER BY station COLLATE NOCASE, fetched_at
            """,
            (query_start, query_end),
        ).fetchall()
    finally:
        connection.close()

    series: dict[str, list[tuple[datetime, float]]] = {}
    for station, fetched_at, power_mw in rows:
        series.setdefault(station, []).append(
            (_utc_datetime(fetched_at), float(power_mw))
        )
    return window_end, series, window_start


def _read_price_data(
    database: str,
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, float, int]]:
    database_uri = f"{Path(database).resolve().as_uri()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        rows = connection.execute(
            """
            SELECT delivery_start_utc, price_eur_mwh, interval_minutes
            FROM day_ahead_prices
            WHERE delivery_start_utc >= ? AND delivery_start_utc < ?
            ORDER BY delivery_start_utc
            """,
            (
                (window_start - timedelta(hours=1))
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
                window_end.isoformat(timespec="seconds").replace("+00:00", "Z"),
            ),
        ).fetchall()
    finally:
        connection.close()
    return [
        (_utc_datetime(start), float(price), int(interval_minutes))
        for start, price, interval_minutes in rows
    ]


def _revenue_periods(
    window_end: datetime,
    period: str,
    window_start_override: datetime | None = None,
) -> tuple[
    datetime,
    list[tuple[datetime, datetime, str]],
    str,
    str,
    str,
]:
    if period == "all":
        if window_start_override is None:
            raise ValueError("The all-history period requires its first wind timestamp.")
        return (
            window_start_override,
            [(window_start_override, window_end, "All available data")],
            "available data",
            "all available data",
            "Available period",
        )
    window_start = _revenue_window_start(window_end, period)
    if period == "24h":
        bucket_count = 24
        bucket_unit = "hour"
        window_label = "24 hours"
        time_axis_label = "Hour starting (CET/CEST)"
    elif period == "7d":
        bucket_count = 7
        bucket_unit = "day"
        window_label = "7 days"
        time_axis_label = "Day (DD.MM.YYYY)"
    elif period == "12m":
        bucket_count = 12
        bucket_unit = "month"
        window_label = "12 months"
        time_axis_label = "Month (MM.YYYY)"
    else:
        raise ValueError(f"Unsupported revenue plot period: {period}")

    periods = []
    for bucket in range(bucket_count):
        if period == "12m":
            local_start = _shift_months(
                window_end.astimezone(WEBSITE_TIMEZONE).replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ),
                bucket - 11,
            )
            period_start = local_start.astimezone(timezone.utc)
            period_end = min(
                _shift_months(local_start, 1).astimezone(timezone.utc),
                window_end,
            )
            label = local_start.strftime("%m.%Y")
        else:
            bucket_duration = (
                timedelta(hours=1) if period == "24h" else timedelta(days=1)
            )
            period_start = window_start + bucket * bucket_duration
            period_end = min(period_start + bucket_duration, window_end)
            local_start = period_start.astimezone(WEBSITE_TIMEZONE)
            label = local_start.strftime(
                "%H:%M" if period == "24h" else "%d.%m.%Y"
            )
        periods.append((period_start, period_end, label))

    return window_start, periods, bucket_unit, window_label, time_axis_label


def _calculate_revenue_data(
    wind_database: str,
    price_database: str,
    period: str,
) -> RevenueData:
    window_end, power_by_station, history_start = _read_wind_data(
        wind_database,
        period,
    )
    (
        window_start,
        periods,
        bucket_unit,
        window_label,
        time_axis_label,
    ) = _revenue_periods(
        window_end,
        period,
        history_start if period == "all" else None,
    )
    prices = _read_price_data(price_database, window_start, window_end)
    stations = sorted(power_by_station, key=str.casefold)
    colors = station_color_map(stations)
    bucket_count = len(periods)
    revenues_by_station: dict[str, list[float]] = {}
    energies_by_station: dict[str, list[float]] = {}
    coverage_by_station: dict[str, list[float]] = {}
    totals: dict[str, float] = {}
    total_energy: dict[str, float] = {}
    covered_hours: dict[str, float] = {}

    for station in stations:
        records = [
            (timestamp.isoformat(timespec="seconds"), power)
            for timestamp, power in power_by_station[station]
        ]
        record_times = [timestamp for timestamp, _ in power_by_station[station]]
        station_revenues = [0.0] * bucket_count
        station_energies = [0.0] * bucket_count
        station_coverage = [0.0] * bucket_count
        for price_start, price, interval_minutes in prices:
            price_end = price_start + timedelta(minutes=interval_minutes)
            clipped_start = max(price_start, window_start)
            clipped_end = min(price_end, window_end)
            if clipped_start >= clipped_end:
                continue
            for bucket, (period_start, period_end, _) in enumerate(periods):
                if clipped_start >= period_end or clipped_end <= period_start:
                    continue
                overlap_start = max(clipped_start, period_start)
                overlap_end = min(clipped_end, period_end)
                if overlap_start >= overlap_end:
                    continue
                first_record = max(
                    0,
                    bisect_right(record_times, overlap_start) - 1,
                )
                record_stop = min(
                    len(records),
                    bisect_left(record_times, overlap_end) + 1,
                )
                energy_mwh, valid_hours = integrate_energy_window(
                    records[first_record:record_stop],
                    overlap_start,
                    overlap_end,
                )
                if valid_hours:
                    station_energies[bucket] += energy_mwh
                    station_revenues[bucket] += energy_mwh * price
                    station_coverage[bucket] += valid_hours

        revenues_by_station[station] = station_revenues
        energies_by_station[station] = station_energies
        coverage_by_station[station] = station_coverage
        totals[station] = sum(station_revenues)
        total_energy[station] = sum(station_energies)
        covered_hours[station] = sum(station_coverage)

    return {
        "window_start": window_start,
        "window_end": window_end,
        "periods": periods,
        "bucket_unit": bucket_unit,
        "window_label": window_label,
        "time_axis_label": time_axis_label,
        "stations": stations,
        "colors": colors,
        "revenues_by_station": revenues_by_station,
        "energies_by_station": energies_by_station,
        "coverage_by_station": coverage_by_station,
        "totals": totals,
        "total_energy": total_energy,
        "covered_hours": covered_hours,
    }


def _read_elcom_tariffs(price_database: str) -> list[dict[str, object]]:
    database_path = Path(price_database)
    if not database_path.is_file():
        return []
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
            return []
        rows = connection.execute(
            """
            SELECT period, station, municipality, price_rp_kwh, operators, source
            FROM elcom_household_tariffs
            WHERE period = (SELECT MAX(period) FROM elcom_household_tariffs)
              AND category = 'H4'
              AND product = 'standard'
              AND price_component = 'total'
            ORDER BY station COLLATE NOCASE
            """
        ).fetchall()
    finally:
        connection.close()
    return [
        {
            "period": str(period),
            "station": str(station),
            "municipality": str(municipality),
            "price_rp_kwh": float(price_rp_kwh),
            "price_chf_mwh": float(price_rp_kwh) * 10,
            "operators": str(operators),
            "source": str(source),
        }
        for period, station, municipality, price_rp_kwh, operators, source in rows
    ]


def _read_ecb_exchange_rates(price_database: str) -> dict[str, object] | None:
    database_path = Path(price_database)
    if not database_path.is_file():
        return None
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
            return None
        row = connection.execute(
            """
            SELECT rate_date, chf_per_eur, usd_per_eur, source
            FROM ecb_exchange_rates
            ORDER BY rate_date DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        return None
    return {
        "rate_date": str(row[0]),
        "chf_per_eur": float(row[1]),
        "usd_per_eur": float(row[2]),
        "source": str(row[3]),
    }


def write_financial_comparison(
    wind_database: str,
    price_database: str,
    output: str,
) -> dict[str, object]:
    window_summaries: dict[str, object] = {}
    for period in COMPARISON_PERIODS:
        data = _calculate_revenue_data(wind_database, price_database, period)
        window_summaries[period] = {
            "window_start_utc": data["window_start"].isoformat().replace("+00:00", "Z"),
            "window_end_utc": data["window_end"].isoformat().replace("+00:00", "Z"),
            "stations": [
                {
                    "name": station,
                    "energy_mwh": data["total_energy"][station],
                    "gross_market_value_eur": data["totals"][station],
                    "capture_price_eur_mwh": (
                        data["totals"][station] / data["total_energy"][station]
                        if data["total_energy"][station] > 0
                        else None
                    ),
                    "valid_hours": data["covered_hours"][station],
                }
                for station in data["stations"]
            ],
        }
    payload = {
        "updated_at_utc": datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z"),
        "capture_price_periods": window_summaries,
        "lcoe_benchmark": LCOE_BENCHMARK,
        "household_tariffs": _read_elcom_tariffs(price_database),
        "ecb_exchange_rates": _read_ecb_exchange_rates(price_database),
    }
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def write_financial_comparison_plot(
    payload: dict[str, object],
    output: str,
) -> None:
    width, height = 1200, 740
    left, right = 260, 1120
    chart_top, chart_bottom = 116, 463
    capture_period = payload["capture_price_periods"]["all"]
    stations = capture_period["stations"]
    tariffs = payload["household_tariffs"]
    benchmark = payload["lcoe_benchmark"]
    exchange_rates = payload["ecb_exchange_rates"]

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        'aria-label="All-history wind capture prices, IRENA wind LCOE benchmark, '
        'and ElCom household tariffs compared in CHF per megawatt-hour">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        '<defs><linearGradient id="header-gradient" x1="0" x2="1">'
        '<stop offset="0" stop-color="#f0f7fa"/><stop offset="1" '
        'stop-color="#faf7ff"/></linearGradient></defs>',
        '<rect x="0" y="0" width="1200" height="88" fill="url(#header-gradient)"/>',
        '<text x="34" y="37" font-family="sans-serif" font-size="21" '
        'font-weight="700" fill="#17394b">Wind market value vs. cost and retail benchmarks</text>',
    ]

    exchange_rates_valid = (
        isinstance(exchange_rates, dict)
        and isinstance(exchange_rates.get("chf_per_eur"), (int, float))
        and isinstance(exchange_rates.get("usd_per_eur"), (int, float))
        and exchange_rates["chf_per_eur"] > 0
        and exchange_rates["usd_per_eur"] > 0
    )
    if not exchange_rates_valid:
        parts.extend([
            '<text x="600" y="285" text-anchor="middle" font-family="sans-serif" '
            'font-size="16" fill="#52646f">ECB exchange rates are not available. '
            'The comparison plot will be generated after the next successful rate fetch.</text>',
            '<text x="600" y="540" text-anchor="middle" font-family="sans-serif" '
            'font-size="11" fill="#52646f">Values are not combined across currencies without a verified exchange rate.</text>',
            '</svg>',
        ])
        output_path = Path(output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("\n".join(parts), encoding="utf-8")
        return

    chf_per_eur = float(exchange_rates["chf_per_eur"])
    usd_per_eur = float(exchange_rates["usd_per_eur"])
    chf_per_usd = chf_per_eur / usd_per_eur
    rate_date_label = datetime.strptime(
        str(exchange_rates["rate_date"]),
        "%Y-%m-%d",
    ).strftime("%d.%m.%Y")
    capture_values = [
        station["capture_price_eur_mwh"] * chf_per_eur
        for station in stations
        if station["capture_price_eur_mwh"] is not None
    ]
    lcoe_low = benchmark["low_usd_mwh"] * chf_per_usd
    lcoe_average = benchmark["weighted_average_usd_mwh"] * chf_per_usd
    lcoe_high = benchmark["high_usd_mwh"] * chf_per_usd
    tariff_values = [tariff["price_chf_mwh"] for tariff in tariffs]
    plotted_values = [*capture_values, lcoe_low, lcoe_high, *tariff_values]
    if not plotted_values:
        axis_min, axis_max = 0.0, 300.0
        tick_step = 50.0
    else:
        value_min = min(plotted_values)
        value_max = max(plotted_values)
        padding = max((value_max - value_min) * 0.08, 10.0)
        visible_min = min(0.0, value_min - padding)
        visible_max = max(0.0, value_max + padding)
        rough_step = (visible_max - visible_min) / 6
        magnitude = 10 ** math.floor(math.log10(rough_step))
        normalized_step = rough_step / magnitude
        step_factor = next(
            factor for factor in (1, 2, 5, 10)
            if normalized_step <= factor
        )
        tick_step = step_factor * magnitude
        axis_min = (
            0.0 if value_min >= 0
            else math.floor(visible_min / tick_step) * tick_step
        )
        axis_max = math.ceil(visible_max / tick_step) * tick_step
        if axis_min == axis_max:
            axis_max = axis_min + tick_step

    def x_position(value: float) -> float:
        return left + (value - axis_min) / (axis_max - axis_min) * (right - left)

    window_start = format_website_datetime(
        _utc_datetime(capture_period["window_start_utc"])
    )
    window_end = format_website_datetime(
        _utc_datetime(capture_period["window_end_utc"])
    )
    rate_date = escape(rate_date_label)
    parts.append(
        '<text x="34" y="65" font-family="sans-serif" font-size="12" fill="#52646f">'
        f'All recorded wind/price overlap: {window_start}–{window_end} CET/CEST'
        f' · CHF/MWh · ECB {rate_date}: 1 EUR = {chf_per_eur:.4f} CHF; '
        f'1 USD = {chf_per_usd:.4f} CHF</text>'
    )

    tick_count = round((axis_max - axis_min) / tick_step)
    zero_x = x_position(0.0)
    for tick in range(tick_count + 1):
        value = axis_min + tick_step * tick
        x = x_position(value)
        parts.append(
            f'<line x1="{x:.1f}" y1="{chart_top}" x2="{x:.1f}" '
            f'y2="{chart_bottom}" stroke="#e4ebef"/>'
            f'<text x="{x:.1f}" y="{chart_bottom + 20}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="11" fill="#52646f">{value:.0f}</text>'
        )
    parts.append(
        f'<line x1="{zero_x:.1f}" y1="{chart_top}" x2="{zero_x:.1f}" '
        f'y2="{chart_bottom}" stroke="#8a9aa3" stroke-width="1.5"/>'
    )

    parts.extend([
        '<text x="32" y="111" font-family="sans-serif" font-size="13" '
        'font-weight="700" fill="#17394b">Capture price · all data</text>',
        '<text x="32" y="278" font-family="sans-serif" font-size="13" '
        'font-weight="700" fill="#17394b">IRENA LCOE · Europe 2023</text>',
        '<text x="32" y="376" font-family="sans-serif" font-size="13" '
        'font-weight="700" fill="#17394b">ElCom household H4</text>',
    ])
    station_colors = station_color_map([station["name"] for station in stations])
    for index, station in enumerate(stations):
        y = 138 + index * 36
        station_name = str(station["name"])
        color = station_colors[station_name]
        capture_price = station["capture_price_eur_mwh"]
        if capture_price is None:
            parts.append(
                f'<text x="{left - 10}" y="{y + 5}" text-anchor="end" '
                f'font-family="sans-serif" font-size="11" fill="#52646f">'
                f'{escape(station_name)} · unavailable</text>'
            )
            continue
        chf_value = float(capture_price) * chf_per_eur
        x = x_position(chf_value)
        bar_x = min(zero_x, x)
        bar_width = max(abs(x - zero_x), 1.0)
        parts.append(
            f'<text x="{left - 10}" y="{y + 5}" text-anchor="end" '
            f'font-family="sans-serif" font-size="11" fill="#33515f">'
            f'{escape(station_name)}</text>'
            f'<rect class="capture-price-bar" data-station="{escape(station_name, quote=True)}" '
            f'data-value-chf-mwh="{chf_value:.6f}" '
            f'x="{bar_x:.1f}" y="{y - 9}" width="{bar_width:.1f}" '
            f'height="18" rx="5" fill="{color}">'
            f'<title>{escape(station_name)}: EUR {float(capture_price):.2f}/MWh '
            f'converted to CHF {chf_value:.2f}/MWh</title></rect>'
            f'<text x="{x + (8 if chf_value >= 0 else -8):.1f}" y="{y + 5}" '
            f'text-anchor="{"start" if chf_value >= 0 else "end"}" '
            f'font-family="sans-serif" font-size="11" font-weight="700" '
            f'fill="#33515f">CHF {chf_value:.1f}</text>'
        )

    lcoe_left = x_position(lcoe_low)
    lcoe_right = x_position(lcoe_high)
    average_x = x_position(lcoe_average)
    lcoe_y = 292
    diamond = (
        f"{average_x:.1f},{lcoe_y - 10} {average_x + 10:.1f},{lcoe_y} "
        f"{average_x:.1f},{lcoe_y + 10} {average_x - 10:.1f},{lcoe_y}"
    )
    parts.extend([
        f'<text x="{left - 10}" y="{lcoe_y + 5}" text-anchor="end" '
        'font-family="sans-serif" font-size="11" fill="#33515f">5th–95th percentile</text>',
        f'<rect class="lcoe-range" data-low-chf-mwh="{lcoe_low:.6f}" '
        f'data-high-chf-mwh="{lcoe_high:.6f}" '
        f'x="{lcoe_left:.1f}" y="{lcoe_y - 8}" '
        f'width="{max(lcoe_right - lcoe_left, 1):.1f}" height="16" rx="5" '
        'fill="#6a4c93" fill-opacity="0.22" stroke="#6a4c93">'
        f'<title>IRENA European onshore-wind LCOE range: USD '
        f'{benchmark["low_usd_mwh"]}–{benchmark["high_usd_mwh"]}/MWh, '
        f'converted to CHF {lcoe_low:.2f}–{lcoe_high:.2f}/MWh</title></rect>'
        f'<polygon class="lcoe-average" data-value-chf-mwh="{lcoe_average:.6f}" '
        f'points="{diamond}" fill="#6a4c93" stroke="white" '
        'stroke-width="1.5">'
        f'<title>IRENA weighted average: USD {benchmark["weighted_average_usd_mwh"]}/MWh, '
        f'converted to CHF {lcoe_average:.2f}/MWh</title></polygon>'
        f'<text x="{lcoe_right + 8:.1f}" y="{lcoe_y + 5}" '
        'font-family="sans-serif" font-size="11" font-weight="700" '
        f'fill="#6a4c93">Range CHF {lcoe_low:.1f}–{lcoe_high:.1f}; '
        f'average {lcoe_average:.1f}</text>'
    ])

    for index, tariff in enumerate(tariffs):
        y = 392 + index * 27
        tariff_value = float(tariff["price_chf_mwh"])
        x = x_position(tariff_value)
        station_name = str(tariff["station"])
        color = station_colors.get(station_name, "#52646f")
        diamond = (
            f"{x:.1f},{y - 8} {x + 8:.1f},{y} "
            f"{x:.1f},{y + 8} {x - 8:.1f},{y}"
        )
        parts.append(
            f'<text x="{left - 10}" y="{y + 4}" text-anchor="end" '
            f'font-family="sans-serif" font-size="11" fill="#33515f">'
            f'{escape(station_name)} · {escape(str(tariff["period"]))}</text>'
            f'<polygon class="household-tariff-marker" '
            f'data-station="{escape(station_name, quote=True)}" '
            f'data-value-chf-mwh="{tariff_value:.6f}" '
            f'points="{diamond}" fill="{color}" stroke="white" '
            f'stroke-width="1.5"><title>{escape(station_name)} household tariff: '
            f'{float(tariff["price_rp_kwh"]):.3f} Rp/kWh, '
            f'CHF {tariff_value:.2f}/MWh</title></polygon>'
            f'<text x="{x + 11:.1f}" y="{y + 4}" font-family="sans-serif" '
            f'font-size="11" font-weight="700" fill="#33515f">CHF {tariff_value:.1f}</text>'
        )
    if not tariffs:
        parts.append(
            '<text x="265" y="400" font-family="sans-serif" font-size="12" '
            'fill="#52646f">ElCom tariff data is unavailable.</text>'
        )

    parts.extend([
        f'<line x1="{left}" y1="{chart_bottom}" x2="{right}" '
        f'y2="{chart_bottom}" stroke="#52646f"/>',
        f'<text x="{(left + right) / 2}" y="{chart_bottom + 43}" '
        'text-anchor="middle" font-family="sans-serif" font-size="12" '
        'font-weight="600" fill="#33515f">Common value scale (CHF/MWh)</text>',
        f'<text x="600" y="538" text-anchor="middle" font-family="sans-serif" '
        f'font-size="10" fill="#52646f">EUR/USD converted using ECB rates dated '
        f'{rate_date}; no inflation adjustment (IRENA source year {benchmark["year"]}). '
        'Household tariff is not producer revenue; generation is model-estimated.</text>',
    ])
    parts.extend([
        '<rect x="28" y="562" width="558" height="154" rx="12" '
        'fill="#f1f8f5" stroke="#cfe2d9"/>',
        '<rect x="602" y="562" width="570" height="154" rx="12" '
        'fill="#f3f6fa" stroke="#d7e0e8"/>',
        '<text x="48" y="589" font-family="sans-serif" font-size="13" '
        'font-weight="700" fill="#174b3a">Profitability: encouraging signal, not proof</text>',
        '<text x="622" y="589" font-family="sans-serif" font-size="13" '
        'font-weight="700" fill="#29475a">End-customer price: possible effect, not modeled</text>',
    ])
    if capture_values:
        relation = (
            "above"
            if min(capture_values) > lcoe_high
            else "below"
            if max(capture_values) < lcoe_low
            else "overlapping"
        )
        coverage_values = [float(station["valid_hours"]) for station in stations]
        coverage_label = (
            f"{min(coverage_values):.0f}" if coverage_values else "0"
        )
        if len(coverage_values) > 1 and min(coverage_values) != max(coverage_values):
            coverage_label += f"–{max(coverage_values):.0f}"
        economics_lines = [
            f"Capture prices are {relation} the European 2023 LCOE reference range.",
            "If representative, gross market value could cover local costs only if",
            "actual project LCOE stayed below the realized capture price.",
            "This is not net profitability; financing, grid and taxes are excluded.",
            "More wind may also lower its own capture price (cannibalization).",
            f"Only {coverage_label} valid overlap hours; turbine output is modeled.",
        ]
    else:
        economics_lines = [
            "No valid capture-price overlap is available for the full period.",
            "The LCOE range is an international 2023 benchmark, not a Swiss",
            "project cost. A local cost and production study is needed before",
            "drawing conclusions about profitability.",
        ]
    for index, line in enumerate(economics_lines):
        parts.append(
            f'<text x="48" y="{612 + index * 19}" font-family="sans-serif" '
            f'font-size="11" fill="#33515f">{escape(line)}</text>'
        )
    retail_lines = [
        "More wind could lower the wholesale energy component if it",
        "displaces higher-cost supply. This plot does not model that effect.",
        "The H4 household tariff also contains retail components; it is",
        "not the amount paid to a wind producer. Grid, balancing, finance,",
        "taxes, contracts and subsidies affect the final customer bill.",
        "No household-price reduction can be inferred from this comparison.",
    ]
    for index, line in enumerate(retail_lines):
        parts.append(
            f'<text x="622" y="{612 + index * 16}" font-family="sans-serif" '
            f'font-size="11" fill="#33515f">{escape(line)}</text>'
        )
    parts.append('</svg>')
    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(parts), encoding="utf-8")


def _interpolated_power_points(
    points: list[tuple[datetime, float]],
    window_start: datetime,
    window_end: datetime,
) -> list[tuple[datetime, float]]:
    visible = [
        point for point in points if window_start <= point[0] <= window_end
    ]
    for previous, current in zip(points, points[1:]):
        previous_time, previous_power = previous
        current_time, current_power = current
        if previous_time < window_start < current_time:
            duration = (current_time - previous_time).total_seconds()
            if duration <= MAX_INTEGRATION_GAP_MINUTES * 60:
                fraction = (window_start - previous_time).total_seconds() / duration
                visible.insert(
                    0,
                    (
                        window_start,
                        previous_power + (current_power - previous_power) * fraction,
                    ),
                )
            break
    return visible


def _power_segments(
    points: list[tuple[datetime, float]],
    window_start: datetime,
    window_end: datetime,
) -> list[list[tuple[datetime, float]]]:
    clipped = _interpolated_power_points(points, window_start, window_end)
    segments: list[list[tuple[datetime, float]]] = []
    for point in clipped:
        if (
            not segments
            or (point[0] - segments[-1][-1][0]).total_seconds()
            > MAX_INTEGRATION_GAP_MINUTES * 60
        ):
            segments.append([point])
        else:
            segments[-1].append(point)
    return segments


def _price_path(
    prices: list[tuple[datetime, float, int]],
    window_start: datetime,
    window_end: datetime,
    x_position: Callable[[datetime], float],
    y_position: Callable[[float], float],
) -> str:
    commands: list[str] = []
    previous_end: datetime | None = None
    previous_price: float | None = None
    for period_start, price, interval_minutes in prices:
        period_end = period_start + timedelta(minutes=interval_minutes)
        clipped_start = max(period_start, window_start)
        clipped_end = min(period_end, window_end)
        if clipped_start >= clipped_end:
            continue
        if previous_end is None or clipped_start != previous_end:
            commands.append(
                f"M{x_position(clipped_start):.1f},{y_position(price):.1f}"
            )
        else:
            commands.append(
                f"L{x_position(clipped_start):.1f},{y_position(previous_price):.1f} "
                f"L{x_position(clipped_start):.1f},{y_position(price):.1f}"
            )
        commands.append(
            f"L{x_position(clipped_end):.1f},{y_position(price):.1f}"
        )
        previous_end = clipped_end
        previous_price = price
    return " ".join(commands)


def write_power_price_plot(
    wind_database: str,
    price_database: str,
    output: str,
) -> None:
    window_end, power_by_station, _ = _read_wind_data(wind_database)
    window_start = window_end - timedelta(hours=24)
    prices = _read_price_data(price_database, window_start, window_end)
    stations = sorted(power_by_station, key=str.casefold)
    colors = station_color_map(stations)
    visible_power = [
        (timestamp, power)
        for points in power_by_station.values()
        for timestamp, power in points
        if window_start <= timestamp <= window_end
    ]
    max_power = max((power for _, power in visible_power), default=0.0)
    power_max = max(max_power * 1.1, 0.1)
    price_min = min((price for _, price, _ in prices), default=0.0)
    price_max = max((price for _, price, _ in prices), default=1.0)
    if price_min == price_max:
        price_min -= 0.5
        price_max += 0.5
    price_padding = (price_max - price_min) * 0.08
    price_min -= price_padding
    price_max += price_padding

    width, height = 1280, 620
    left, right, top, bottom = 95, 1170, 145, 490

    def x_position(timestamp: datetime) -> float:
        elapsed = (timestamp - window_start).total_seconds()
        return left + elapsed / (24 * 3600) * (right - left)

    def power_y(power: float) -> float:
        return bottom - power / power_max * (bottom - top)

    def price_y(price: float) -> float:
        return bottom - (price - price_min) / (price_max - price_min) * (bottom - top)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Estimated wind power by station and Swiss day-ahead electricity prices over the last 24 hours">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<text x="640" y="32" text-anchor="middle" font-family="sans-serif" '
        'font-size="19" font-weight="bold">Estimated wind power and Swiss day-ahead prices</text>',
        '<text x="640" y="58" text-anchor="middle" font-family="sans-serif" '
        'font-size="12" fill="#52646f">'
        f'{format_website_datetime(window_start)} to '
        f'{format_website_datetime(window_end)} CET/CEST · Energy-Charts, zone CH</text>',
        '<desc>Wind power is estimated from station measurements. Power uses the left axis in MW; '
        'Swiss day-ahead prices use the right axis in EUR per MWh.</desc>',
    ]

    for index, station in enumerate(stations):
        legend_x = left + index * 265
        color = colors[station]
        parts.append(
            f'<line x1="{legend_x}" y1="91" x2="{legend_x + 28}" y2="91" '
            f'stroke="{color}" stroke-width="3"/>'
            f'<text x="{legend_x + 36}" y="95" font-family="sans-serif" '
            f'font-size="12" fill="#33515f">{escape(station)}</text>'
        )
    price_legend_x = left + len(stations) * 265
    parts.append(
        f'<line x1="{price_legend_x}" y1="91" x2="{price_legend_x + 28}" y2="91" '
        f'stroke="{PRICE_COLOR}" stroke-width="3"/>'
        f'<text x="{price_legend_x + 36}" y="95" font-family="sans-serif" '
        'font-size="12" fill="#33515f">Day-ahead price (CH)</text>'
    )

    for tick in range(5):
        fraction = tick / 4
        power_value = power_max * fraction
        price_value = price_min + (price_max - price_min) * fraction
        y = bottom - (bottom - top) * fraction
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}" '
            'stroke="#e1e9ed"/>'
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-family="sans-serif" font-size="11" fill="#52646f">{power_value:.2f}</text>'
            f'<text x="{right + 10}" y="{y + 4:.1f}" text-anchor="start" '
            f'font-family="sans-serif" font-size="11" fill="#52646f">{price_value:.1f}</text>'
        )

    parts.extend([
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#52646f"/>',
        f'<line x1="{right}" y1="{top}" x2="{right}" y2="{bottom}" stroke="#52646f"/>',
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#52646f"/>',
    ])
    for tick in range(7):
        timestamp = window_start + timedelta(hours=tick * 4)
        x = x_position(timestamp)
        label = timestamp.astimezone(WEBSITE_TIMEZONE).strftime("%d.%m. %H:%M")
        parts.append(
            f'<line x1="{x:.1f}" y1="{bottom}" x2="{x:.1f}" y2="{bottom + 5}" '
            'stroke="#52646f"/>'
            f'<text x="{x:.1f}" y="{bottom + 23}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="10" fill="#52646f">{label}</text>'
        )
    parts.extend([
        f'<text x="24" y="{(top + bottom) / 2}" text-anchor="middle" '
        f'transform="rotate(-90 24 {(top + bottom) / 2})" '
        'font-family="sans-serif" font-size="13" fill="#33515f">Estimated power (MW)</text>',
        f'<text x="{width - 20}" y="{(top + bottom) / 2}" text-anchor="middle" '
        f'transform="rotate(90 {width - 20} {(top + bottom) / 2})" '
        'font-family="sans-serif" font-size="13" fill="#33515f">Day-ahead price (EUR/MWh)</text>',
        f'<text x="{(left + right) / 2}" y="{bottom + 48}" text-anchor="middle" '
        'font-family="sans-serif" font-size="12" fill="#33515f">Time (Europe/Zurich)</text>',
    ])

    for station in stations:
        segments = _power_segments(
            power_by_station[station], window_start, window_end
        )
        color = colors[station]
        for segment in segments:
            coordinates = " ".join(
                f"{x_position(timestamp):.1f},{power_y(power):.1f}"
                for timestamp, power in segment
            )
            if len(segment) > 1:
                parts.append(
                    f'<polyline class="power-series" data-station="{escape(station, quote=True)}" '
                    f'points="{coordinates}" fill="none" stroke="{color}" '
                    'stroke-width="2.5" stroke-linejoin="round"/>'
                )
            elif segment:
                timestamp, power = segment[0]
                parts.append(
                    f'<circle class="power-point" data-station="{escape(station, quote=True)}" '
                    f'cx="{x_position(timestamp):.1f}" cy="{power_y(power):.1f}" r="3" '
                    f'fill="{color}"><title>{escape(station)} | '
                    f'{format_website_datetime(timestamp)} CET/CEST | {power:.3f} MW</title></circle>'
                )

    price_path = _price_path(
        prices,
        window_start,
        window_end,
        x_position,
        price_y,
    )
    if price_path:
        parts.append(
            f'<path class="price-series" d="{price_path}" fill="none" '
            f'stroke="{PRICE_COLOR}" stroke-width="2.5" stroke-linejoin="round"/>'
        )
        for timestamp, price, _ in prices:
            if window_start <= timestamp < window_end:
                x = x_position(timestamp)
                y = price_y(price)
                parts.append(
                    f'<circle class="price-point" cx="{x:.1f}" cy="{y:.1f}" r="2.5" '
                    f'fill="{PRICE_COLOR}"><title>{format_website_datetime(timestamp)} '
                    f'CET/CEST | {price:.2f} EUR/MWh</title></circle>'
                )
    if not visible_power:
        parts.append(
            '<text x="630" y="315" text-anchor="middle" font-family="sans-serif" '
            'font-size="15" fill="#52646f">No estimated station power data is available in this window.</text>'
        )
    if not prices:
        parts.append(
            '<text x="630" y="340" text-anchor="middle" font-family="sans-serif" '
            'font-size="13" fill="#52646f">No overlapping Swiss day-ahead prices are available.</text>'
        )
    parts.extend([
        '<text x="640" y="590" text-anchor="middle" font-family="sans-serif" '
        'font-size="11" fill="#52646f">Power is model-estimated, not metered generation. '
        'Spot-price value is not net revenue.</text>',
        '</svg>',
    ])

    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(parts), encoding="utf-8")


def write_revenue_plot(
    wind_database: str,
    price_database: str,
    output: str,
    period: str = "24h",
) -> None:
    data = _calculate_revenue_data(wind_database, price_database, period)
    window_start = data["window_start"]
    window_end = data["window_end"]
    periods = data["periods"]
    bucket_unit = data["bucket_unit"]
    window_label = data["window_label"]
    time_axis_label = data["time_axis_label"]
    stations = data["stations"]
    colors = data["colors"]
    revenues_by_station = data["revenues_by_station"]
    coverage_by_station = data["coverage_by_station"]
    totals = data["totals"]
    covered_hours = data["covered_hours"]
    bucket_count = len(periods)

    valid_revenues = [
        revenues_by_station[station][bucket]
        for station in stations
        for bucket in range(bucket_count)
        if coverage_by_station[station][bucket] > 0
    ]
    min_revenue = min([0.0, *valid_revenues])
    max_revenue = max([0.0, *valid_revenues])
    if min_revenue == max_revenue:
        min_revenue -= 0.5
        max_revenue += 0.5
    revenue_padding = (max_revenue - min_revenue) * 0.08
    min_revenue -= revenue_padding
    max_revenue += revenue_padding

    width, height = 1200, 570
    left, right, top, bottom = 82, 1170, 155, 445
    zero_y = bottom - (0 - min_revenue) / (max_revenue - min_revenue) * (
        bottom - top
    )

    def y_position(revenue: float) -> float:
        return bottom - (revenue - min_revenue) / (max_revenue - min_revenue) * (
            bottom - top
        )

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="{bucket_unit.title()} estimated gross spot-market revenue '
        f'by station over the last {window_label}">',
        '<rect width="100%" height="100%" fill="white"/>',
        '<defs><pattern id="missing-revenue-pattern" width="6" height="6" '
        'patternUnits="userSpaceOnUse"><rect width="6" height="6" fill="#f1f3f5"/>'
        '<path d="M0 0V6" stroke="#7b8790" stroke-width="1"/></pattern></defs>',
        '<text x="600" y="30" text-anchor="middle" font-family="sans-serif" '
        f'font-size="19" font-weight="bold">Estimated gross spot-market revenue by {bucket_unit}</text>',
        '<text x="600" y="53" text-anchor="middle" font-family="sans-serif" '
        'font-size="12" fill="#52646f">'
        f'{format_website_datetime(window_start)} to '
        f'{format_website_datetime(window_end)} CET/CEST · Swiss day-ahead market</text>',
    ]

    for station_index, station in enumerate(stations):
        x = left + station_index * 355
        coverage = covered_hours[station]
        parts.append(
            f'<rect x="{x}" y="74" width="14" height="14" '
            f'fill="{colors[station]}"/>'
            f'<text x="{x + 21}" y="86" font-family="sans-serif" '
            f'font-size="11" fill="#33515f">{escape(station)} · '
            f'EUR {totals[station]:.2f} · {coverage:.2f} h valid</text>'
        )

    parts.extend([
        '<rect x="82" y="106" width="14" height="12" '
        'fill="url(#missing-revenue-pattern)" stroke="#52646f" stroke-width="0.5"/>'
        '<text x="102" y="116" font-family="sans-serif" font-size="10" '
        'fill="#52646f">No valid wind/price overlap</text>',
        '<line x1="290" y1="112" x2="306" y2="112" stroke="#52646f" stroke-width="2"/>'
        '<text x="312" y="116" font-family="sans-serif" font-size="10" '
        'fill="#52646f">Valid data, EUR 0</text>',
    ])

    for tick in range(5):
        fraction = tick / 4
        value = min_revenue + (max_revenue - min_revenue) * fraction
        y = bottom - (bottom - top) * fraction
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}" '
            'stroke="#e1e9ed"/>'
            f'<text x="{left - 10}" y="{y + 4:.1f}" text-anchor="end" '
            f'font-family="sans-serif" font-size="11" fill="#52646f">{value:.2f}</text>'
        )
    parts.extend([
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#52646f"/>',
        f'<line class="zero-line" x1="{left}" y1="{zero_y:.1f}" '
        f'x2="{right}" y2="{zero_y:.1f}" stroke="#52646f" stroke-width="1.5"/>',
        f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#52646f"/>',
    ])
    bucket_width = (right - left) / bucket_count
    bar_gap = min(2.0, bucket_width / 12)
    bar_width = min(
        28.0,
        (bucket_width - max(0, len(stations) - 1) * bar_gap)
        / max(len(stations), 1),
    )
    for bucket, (period_start, period_end, period_label) in enumerate(periods):
        center_x = left + (bucket + 0.5) * bucket_width
        if period != "24h" or bucket % 2 == 0:
            parts.append(
                f'<line x1="{center_x:.1f}" y1="{bottom}" '
                f'x2="{center_x:.1f}" y2="{bottom + 5}" stroke="#52646f"/>'
                f'<text x="{center_x:.1f}" y="{bottom + 19}" text-anchor="middle" '
                f'font-family="sans-serif" font-size="10" fill="#52646f">{period_label}</text>'
            )
        cluster_width = (
            len(stations) * bar_width
            + max(0, len(stations) - 1) * bar_gap
        )
        for station_index, station in enumerate(stations):
            revenue = revenues_by_station[station][bucket]
            coverage = coverage_by_station[station][bucket]
            x = (
                center_x - cluster_width / 2
                + station_index * (bar_width + bar_gap)
            )
            if coverage:
                status = "valid-zero" if revenue == 0 else "valid"
                if revenue == 0:
                    bar_y = zero_y - 1.5
                    bar_height = 3.0
                else:
                    value_y = y_position(revenue)
                    bar_y = min(zero_y, value_y)
                    bar_height = max(abs(zero_y - value_y), 1.0)
                fill = colors[station]
                stroke = ""
                tooltip = (
                    f"{station} | {format_website_datetime(period_start)} to "
                    f"{format_website_datetime(period_end)} CET/CEST | "
                    f"EUR {revenue:.2f} gross spot-market value | "
                    f"{coverage * 60:.0f} min valid wind/price overlap"
                )
            else:
                status = "missing"
                bar_y = zero_y - 6
                bar_height = 12.0
                fill = "url(#missing-revenue-pattern)"
                stroke = ' stroke="#52646f" stroke-width="0.5"'
                tooltip = (
                    f"{station} | {format_website_datetime(period_start)} to "
                    f"{format_website_datetime(period_end)} CET/CEST | "
                    "No valid wind/price overlap"
                )
            parts.append(
                f'<rect class="revenue-bar" data-status="{status}" '
                f'data-station="{escape(station, quote=True)}" '
                f'data-value="{revenue:.6f}" '
                f'data-valid-hours="{coverage:.6f}" '
                f'x="{x:.1f}" y="{bar_y:.1f}" width="{bar_width:.1f}" '
                f'height="{bar_height:.1f}" fill="{fill}"{stroke}>'
                f'<title>{escape(tooltip)}</title></rect>'
            )

    parts.extend([
        f'<text x="22" y="{(top + bottom) / 2}" text-anchor="middle" '
        f'transform="rotate(-90 22 {(top + bottom) / 2})" '
        f'font-family="sans-serif" font-size="13" fill="#33515f">Gross revenue per {bucket_unit} (EUR)</text>',
        f'<text x="625" y="{bottom + 43}" text-anchor="middle" '
        f'font-family="sans-serif" font-size="12" fill="#33515f">{time_axis_label}</text>',
    ])

    if not any(covered_hours.values()):
        parts.append(
            '<text x="625" y="300" text-anchor="middle" font-family="sans-serif" '
            'font-size="14" fill="#52646f">No valid wind/price overlap is available in this window.</text>'
        )
    parts.extend([
        '<text x="600" y="552" text-anchor="middle" font-family="sans-serif" '
        'font-size="11" fill="#52646f">Per illustrative reference turbine; missing overlaps are hatched. '
        f'Gross spot-market value, not profit or {"a full-day forecast" if period == "24h" else "a forecast"}.</text>',
        '</svg>',
    ])

    output_path = Path(output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(parts), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wind-database", default="data/measurements.sqlite")
    parser.add_argument("--price-database", default="data/electricity_prices.sqlite")
    parser.add_argument(
        "--output",
        default="data/power_and_price_last_24_hours.svg",
    )
    parser.add_argument(
        "--revenue-output",
        default="data/estimated_revenue_last_24_hours.svg",
    )
    parser.add_argument(
        "--revenue-last-7-days-output",
        default="data/estimated_revenue_last_7_days.svg",
    )
    parser.add_argument(
        "--revenue-last-12-months-output",
        default="data/estimated_revenue_last_12_months.svg",
    )
    parser.add_argument(
        "--financial-summary-output",
        default="data/financial_comparison.json",
    )
    parser.add_argument(
        "--financial-plot-output",
        default="data/financial_comparison.svg",
    )
    args = parser.parse_args()
    try:
        write_power_price_plot(
            args.wind_database,
            args.price_database,
            args.output,
        )
        write_revenue_plot(
            args.wind_database,
            args.price_database,
            args.revenue_output,
        )
        write_revenue_plot(
            args.wind_database,
            args.price_database,
            args.revenue_last_7_days_output,
            period="7d",
        )
        write_revenue_plot(
            args.wind_database,
            args.price_database,
            args.revenue_last_12_months_output,
            period="12m",
        )
        financial_comparison = write_financial_comparison(
            args.wind_database,
            args.price_database,
            args.financial_summary_output,
        )
        write_financial_comparison_plot(
            financial_comparison,
            args.financial_plot_output,
        )
    except (OSError, sqlite3.Error, ValueError) as error:
        print(f"Unable to generate the recent wind power and price plot: {error}", file=sys.stderr)
        return 1
    print(
        f"Generated the 24-hour wind power/price plot and gross revenue plots at "
        f"{args.output}, {args.revenue_output}, {args.revenue_last_7_days_output}, "
        f"{args.revenue_last_12_months_output}, and financial summary "
        f"{args.financial_summary_output} and comparison plot "
        f"{args.financial_plot_output}."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
