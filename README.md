# Where the T stops running

How often did each MBTA subway station have no normal train service? This project
for the Harvard Undergraduate Data Project (HODP) answers that question from the MBTA's
own archive of service alerts. It updates the station map in the HODP article
[Are MBTA Upgrades Actually Improving the T Experience?](https://www.hodp.org/project/mbta-upgrades/)
(November 2025).

**[Open the interactive map →](https://sophialiuhk2007.github.io/mbta-station-closures-map/)**

[![The map: days with an unplanned failure at each subway station, December 2025 to November 2026](docs/map.png)](https://sophialiuhk2007.github.io/mbta-station-closures-map/)

## Findings

Period: **December 1, 2025 to November 30, 2026** (the last 12 full months in the archive).

- **186 alerts** stopped normal service at subway stations: 134 unplanned failures and 52 planned works.
- **The Blue Line had its worst year in the archive.** It had an unplanned failure on 29 days.
  In each full year from 2020 to 2025, it had 10 to 19 such days.
- **Outer Blue Line stations top the list of unplanned failures.** Orient Heights and Suffolk Downs
  had 24 days each. Revere Beach and Wonderland had 23, and Beachmont had 21.
  The alert texts often name a signal, switch, power or overhead-wire problem.
- **Symphony had planned work on 200 days.** The station closed on June 6, 2026 for accessibility work,
  and the MBTA expects it to open again in 2029. On the Green Line C branch, Brandon Hall had planned
  work on 105 days, and Englewood Avenue and Tappan Street on 92 days each.
- **The Green Line had planned work on 234 of 365 days.**
- **120 of 125 open stations** had at least one day with an unplanned failure.
- Of the 134 unplanned alerts, 57 give "technical problem" as the cause and 54 give no cause.

**During the MBTA Track Improvement Program (TIP), November 2023 to December 2024:**

- All 125 open stations had at least one day with no normal service.
- North Station and Park Street had the most such days, 125 each. Haymarket had 91 and JFK/UMass had 88.
- Unplanned failures did not fall after TIP. At least one station had an unplanned failure on
  107 days in 2023, 129 days in 2024 and 113 days in 2025.

![Days with an unplanned failure, by line: each full year from 2020 to 2025, and the last 12 months](docs/by-line.png)

All of these numbers come from [`data/processed/findings.json`](data/processed/findings.json).
The script [`analysis/build_data.py`](analysis/build_data.py) writes that file.

## Data

| Source | Use |
| --- | --- |
| [MBTA LAMP alert archive](https://performancedata.mbta.com/) (`LAMP_RT_ALERTS.parquet`) | Every GTFS-Realtime service alert since September 13, 2019. This copy was updated on December 21, 2026. |
| [MBTA LAMP GTFS archive](https://performancedata.mbta.com/) (`stops.parquet`, 2019–2026) | Stop-to-station links, station names and locations, and station opening and closing dates |
| [MBTA V3 API](https://www.mbta.com/developers/v3-api) (`/route_patterns`, `/alerts`) | Line shapes for the map, and the alerts that are still active |

The map has full calendar years 2020 to 2025, the last 12 months, the TIP period
(November 2023 to December 2024), and "2020 to now".
The archive starts in September 2019, so 2019 is not a full year and is not shown.

## Method

1. Keep subway alerts (Red, Orange, Blue, Green B–E, Mattapan) with one of these effects:
   **shuttle**, **suspension** or **station closure**. Delays, elevator outages and the
   Silver Line (a bus) are not included.
2. Link each alerted stop to its parent station. An alert that names a line but no stops
   applies to the whole line. This is the GTFS-Realtime rule, and it affects mostly the Mattapan trolley.
3. Count **days**, not alerts. A station gets one day for each MBTA service day (3 a.m. to 3 a.m.)
   on which an alert for it was active. Active periods end when the MBTA closed the alert.
   This rule does not count updates to the same incident two times. A weeklong shutdown counts as seven days.
4. Mark an alert as **planned** if one of these is true: the MBTA announced it before it started,
   its cause is maintenance or construction, or it repeats a closure that had already started.
   All other alerts are **unplanned**.
5. Remove alerts that the MBTA withdrew before they started. Remove one summer 2022 timetable change
   that the MBTA tagged as a suspension. Correct the end dates of two 2020 alerts. Their archived periods
   continue one year after the end date in their own text. The script lists each of these changes.

**Limits.** An alert shows that service stopped on part of a line. It does not show that all
trains stopped. A short stop, for example one evening, counts as a full day. A shuttle "between
Kenmore and Babcock Street" also counts at Kenmore, although trains on other branches still stop there.

## Reproduce

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python analysis/build_data.py --refresh   # downloads about 140 MB into data/raw/, then rebuilds everything
python -m http.server 8000                # then open http://localhost:8000
```

Without `--refresh`, the script uses the files in `data/raw/`. That folder is not in git.

## Files

```
index.html                 the page (GitHub Pages serves it from the repository root)
assets/app.js              map and charts (Leaflet + plain SVG)
assets/style.css           styles, with light and dark modes
assets/data.js             data for the page, written by the script
analysis/build_data.py     download, clean, count; writes every output below
data/processed/            disruption_alerts.csv (one row per alert), stations.csv,
                           station_counts.csv, line_days.csv, monthly.csv, findings.json
docs/                      screenshots for this README
```

See also: [harvard-a-grade-cap-enrollment](https://github.com/sophialiuhk2007/harvard-a-grade-cap-enrollment),
an HODP analysis of Harvard course enrollment.

Data: MBTA, under the [MBTA developer terms](https://www.mbta.com/developers).
Basemap: Esri, HERE, Garmin, OpenStreetMap contributors.
