# Zürichwind live measurements

This repository fetches the Zürichwind wind-measurement page every 15 minutes
and stores the latest readings from three stations in `data/latest.json`.
Run the workflow manually from the **Actions** tab with **Fetch live wind
measurements** → **Run workflow**.

The fetcher uses only Python's standard library. It reads station readings
from JSON embedded in the page or from an HTML table with station, wind-speed,
and optional direction/time columns. It records the source's speed unit when
the page exposes one. A run fails rather than publishing data if it cannot
identify exactly three stations.

The source page could not be inspected from the development environment, so
the generic extraction has not been verified against its current markup. If
the page renders readings exclusively in JavaScript or exposes them through a
separate API, the fetcher will need a site-specific adapter; the failed run
will report the number of stations it found.
