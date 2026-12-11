# Zürichwind live measurements

This repository fetches the Zürichwind wind-measurement page every 15 minutes
(at 7, 22, 37, and 52 minutes past each hour UTC) and stores the latest readings
from three stations in `data/latest.json`.
Changes to the workflow, fetcher, or live page on `main` also trigger an
immediate run; the workflow's data-only commits do not retrigger it.
The latest readings are also rendered as a table in [`data/latest.md`](data/latest.md).
Every successful fetch also appends each station's reading to the SQLite history
database at `data/measurements.sqlite`. The database retains readings from the
first database-enabled run; it is not backfilled with older source data. It is
published alongside the live page at
[`measurements.sqlite`](https://lukas-kunz.github.io/wind/measurements.sqlite).
The `measurements` table stores both the source wind speed and a canonical
`wind_speed_m_s` value. `fetched_at` is an ISO 8601 UTC timestamp;
`observed_at` is retained as returned by the source, which currently omits its
time zone. The `fetch_metadata` table records the turbine assumptions used for
each estimated `active_power_mw` value; these are model estimates, not measured
electrical output. Direction is null because the source API currently supplies
speed only.
The live page also plots cumulative estimated energy in MWh at
[`energy_history.svg`](https://lukas-kunz.github.io/wind/energy_history.svg),
integrating adjacent power readings with the trapezoidal rule. Gaps longer than
30 minutes are excluded from the estimate.
The table includes an SVG power curve at [`data/power_curve.svg`](data/power_curve.svg)
showing current station operating points against wind speed in both km/h and m/s.

After Pages is enabled for the repository with **Settings → Pages → Source:
GitHub Actions**, the responsive live page is published at
`https://lukas-kunz.github.io/wind/` by the scheduled workflow. The repository
must be public for an unrestricted public link.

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

## External schedule via cron-job.org

GitHub's native schedule is best-effort. To trigger this workflow from
cron-job.org instead:

1. Create a fine-grained GitHub personal access token limited to this repository
   with **Actions: Read and write** permission. Do not commit the token or put it
   in a URL.
2. In cron-job.org, create an HTTP job using `POST` to
   `https://api.github.com/repos/Lukas-Kunz/wind/actions/workflows/fetch-wind-measurements.yml/dispatches`.
   Set the schedule to every 15 minutes at minutes 7, 22, 37, and 52 UTC.
3. Set these request headers, storing the token as a protected secret:
   `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
   `X-GitHub-Api-Version: 2022-11-28`, and `Content-Type: application/json`.
   Use this request body: `{"ref":"main"}`.
4. Verify a successful `workflow_dispatch` run in the repository's Actions tab.
   Keep the native `schedule` trigger enabled until this external job is
   configured and verified. Then remove the `schedule:` block from
   `.github/workflows/fetch-wind-measurements.yml` to avoid duplicate fetches.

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
