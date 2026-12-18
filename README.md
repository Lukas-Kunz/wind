# Zürichwind live measurements

The external cron-job.org trigger fetches the Zürichwind wind-measurement page
every five minutes and stores the latest readings from three stations in
`data/latest.json`.
Changes to the workflow, fetcher, or live page on `main` also trigger an
immediate run; the workflow's data-only commits do not retrigger it.
The latest readings are also rendered as a table in [`data/latest.md`](data/latest.md).
The history is also exported as a Markdown table in [`data/history.md`](data/history.md),
showing the latest 100 fetches and the total database size.
Every successful fetch also appends each station's reading to the SQLite history
database at `data/measurements.sqlite`. The database retains readings from the
first database-enabled run; it is not backfilled with older source data. It is
published alongside the live page at
[`measurements.sqlite`](https://lukas-kunz.github.io/wind/measurements.sqlite).
Swiss day-ahead prices are fetched from the
[Energy-Charts API](https://api.energy-charts.info/) for bidding zone `CH`.
They are stored separately in
[`electricity_prices.sqlite`](data/electricity_prices.sqlite); the existing
wind-measurement database and schema are not modified. Each run refreshes an
overlapping four-day window to capture late publications or corrections and
backfills any earlier price history up to the oldest saved wind measurement.
Price timestamps are stored in UTC, with delivery interval, EUR/MWh value,
fetch time, and source-license information. The API identifies the Swiss price
data as CC BY 4.0 data from Bundesnetzagentur / SMARD; attribution is to
Energy-Charts and the upstream provider. A price-fetch failure is reported in
the Actions workflow but does not stop successful wind-data updates.
The page also plots the most recent 24 hours of estimated power for all three
stations against the Swiss day-ahead price curve in
[`power_and_price_last_24_hours.svg`](data/power_and_price_last_24_hours.svg).
Power and price use separate axes (MW and EUR/MWh); wind gaps longer than 30
minutes are shown as breaks. The plot is regenerated after each price fetch.
The dashboard also provides one interactive gross spot-market revenue figure,
with hourly bars for 24 hours, daily bars for 7 days, and monthly bars for the
last 12 calendar months (the current month is partial). The corresponding SVG
files are [`estimated_revenue_last_24_hours.svg`](data/estimated_revenue_last_24_hours.svg),
[`estimated_revenue_last_7_days.svg`](data/estimated_revenue_last_7_days.svg),
and [`estimated_revenue_last_12_months.svg`](data/estimated_revenue_last_12_months.svg).
Each grouped bar is one station's estimated energy multiplied by the
corresponding Swiss day-ahead prices. Uncovered wind intervals and missing
prices are excluded; negative prices are retained and appear below zero.
Hatched bars mark no valid overlap, zero-height bars mark valid zero revenue,
and the legend reports each station's total and valid coverage. This is gross
spot-market value, not net profit or a forecast.
The page also reports an energy-weighted capture price for each station and
selected period, plus an aggregate covering all saved wind measurements:
valid gross market value divided by estimated energy from intervals with both
wind and price data. It places this alongside ElCom's H4
standard-product household tariff for each station municipality and IRENA's
2023 European onshore-wind LCOE benchmark (USD 30–71/MWh; weighted average
USD 46/MWh). ElCom tariffs are fetched from its public GraphQL API at most once
every 30 days, and ECB reference exchange rates are refreshed at most once per
UTC date. Both are cached in the separate electricity-price database. The
published ElCom unit is Rp/kWh; the dashboard also shows its CHF/MWh equivalent.
The comparison chart converts EUR and USD values to CHF/MWh using the latest
cached ECB rates and labels their date; it does not adjust for inflation. The
source-currency values and reference years remain visible in the accompanying
summary.
The international LCOE is not a Swiss project cost, and the household tariff is
not a producer's market price. The figures are not subtracted or presented as
profit or customer savings. The period summaries are published in
[`financial_comparison.json`](data/financial_comparison.json), and the common
scale plot is [`financial_comparison.svg`](data/financial_comparison.svg).
The live page also overlays the historical wind-speed distributions for the
three stations in 1 m/s bins; each station can be toggled independently. Each
value is weighted by the time until the next successful fetch, expressed in
5-minute equivalents. Intervals longer than 30 minutes are excluded, and the
latest value contributes one nominal 5-minute interval. The chart data is
generated from the full measurement database and published as
[`wind_speed_histogram.json`](data/wind_speed_histogram.json).
Station colors stay consistent across the speed histogram, power curve, and
energy plots.
The `measurements` table stores both the source wind speed and a canonical
`wind_speed_m_s` value. `fetched_at` remains an ISO 8601 UTC timestamp in the
database; the website displays it in Europe/Zurich time (CET/CEST), using the
European `DD.MM.YYYY HH:MM` format. `observed_at` is retained as returned by
the source, which currently omits its time zone, and is displayed in the
European date format without conversion. The `fetch_metadata` table records the turbine assumptions used for
each estimated `active_power_mw` value; these are model estimates, not measured
electrical output. Direction is null because the source API currently supplies
speed only.
The live page also plots cumulative estimated energy in MWh at
[`energy_history.svg`](https://lukas-kunz.github.io/wind/energy_history.svg),
integrating adjacent power readings with the trapezoidal rule. Gaps longer than
30 minutes are excluded from the estimate.
The page combines the rolling 24-hour, 7-day, and 12-month energy views into
one interactive figure with a period selector. It switches between hourly,
daily, and monthly bars, respectively; the current month is partial through
the latest fetch. Each view retains one bar per station, missing/zero markers,
and per-bar valid coverage on hover. The generated images are
[`energy_last_24_hours.svg`](data/energy_last_24_hours.svg),
[`energy_last_7_days.svg`](data/energy_last_7_days.svg), and
[`energy_last_12_months.svg`](data/energy_last_12_months.svg).
The table includes an SVG power curve at [`data/power_curve.svg`](data/power_curve.svg)
showing current station operating points against wind speed in both km/h and m/s.

After Pages is enabled for the repository with **Settings → Pages → Source:
GitHub Actions**, the responsive live page is published at
`https://lukas-kunz.github.io/wind/` by the workflow. The repository must be
public for an unrestricted public link.

The Markdown and JSON snapshots include estimated active power for a configurable
reference turbine. The default is a 5 MW turbine with a 150 m rotor, 125 m hub,
40% power coefficient, 3 m/s cut-in, and 25 m/s cut-out. These defaults are
estimation assumptions: the Zürichwind site has not published a final turbine
model or rotor diameter. The 5 MW rating is visible on the project's public
site. Override assumptions with `--rated-power-mw`, `--rotor-diameter-m`,
`--hub-height-m`, `--air-density`, `--power-coefficient`, `--cut-in-m-s`, and
`--cut-out-m-s`.
Run the workflow manually from the **Actions** tab with **Fetch live wind
measurements** → **Run workflow**.

## Safe development

Pull requests that change the fetcher, tests, page, or workflows run the
`Validate changes` workflow with read-only repository permissions. The live
workflow runs the same tests and Python compilation before fetching or
publishing, so a failed check leaves the current Pages deployment untouched.

To check the live source without changing snapshots, history, or the database,
run:

```sh
python scripts/fetch_measurements.py --dry-run
```

This contacts the source website and validates that all three station readings
and their wind-speed units can be processed. It does not write any files.
The `Validate changes / test` check can be required for pull requests. Do not
enable a PR-only restriction for `main` until the live workflow's data commits
are explicitly allowed; otherwise scheduled updates could no longer be pushed.

## External schedule via cron-job.org

GitHub's native scheduled trigger was not starting reliably, so cron-job.org
dispatches the workflow instead:

1. Create a fine-grained GitHub personal access token limited to this repository
   with **Actions: Read and write** permission. Do not commit the token or put it
   in a URL.
2. In cron-job.org, create an HTTP job using `POST` to
   `https://api.github.com/repos/Lukas-Kunz/wind/actions/workflows/fetch-wind-measurements.yml/dispatches`.
   Set the schedule to every 5 minutes.
3. Set these request headers, storing the token as a protected secret:
   `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
   `X-GitHub-Api-Version: 2022-11-28`, and `Content-Type: application/json`.
   Use this request body: `{"ref":"main"}`.
4. Verify successful `workflow_dispatch` runs at the configured interval in
   the repository's Actions tab. The native `schedule` trigger is omitted to
   avoid duplicate fetches; manual and code-push triggers remain available.

The fetcher uses only Python's standard library. It reads station readings
from JSON embedded in the page or from an HTML table with station, wind-speed,
and optional direction/time columns. It records the source's speed unit when
the page exposes one. A run fails rather than publishing data if it cannot
identify exactly three stations.

The source page could not be inspected from the development environment, so the
generic extraction has not been verified against its current markup. If the
page renders readings exclusively in JavaScript or exposes them through a
separate API, the fetcher will need a site-specific adapter; the failed run
will report the number of stations it found.
