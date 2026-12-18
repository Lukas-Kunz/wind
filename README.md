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
