"""Build the data behind the MBTA subway disruption map.

Downloads the MBTA's public archive of GTFS-Realtime service alerts (LAMP),
keeps subway alerts that stopped trains from serving a station (shuttle buses,
suspensions and station closures), maps each alerted stop to its parent station,
and counts, for every station, the service days on which it was disrupted.

Outputs (all regenerated on every run):
  data/processed/disruption_alerts.csv   one row per alert: the evidence behind every number
  data/processed/stations.csv            station names, coordinates and lines
  data/processed/station_counts.csv      days and alerts per station and period
  data/processed/line_days.csv           days per line and period ("System" = any line)
  data/processed/monthly.csv             system-wide days and alerts per month
  data/processed/findings.json           every number quoted in the README and on the site
  assets/data.js                         the same data, packaged for index.html

Usage:
  pip install -r requirements.txt
  python analysis/build_data.py            # reuses downloads cached in data/raw/
  python analysis/build_data.py --refresh  # downloads the latest archive first

Sources (public, no API key needed):
  https://performancedata.mbta.com/lamp/tableau/alerts/LAMP_RT_ALERTS.parquet
  https://performancedata.mbta.com/lamp/gtfs_archive/<year>/stops.parquet
  https://api-v3.mbta.com/route_patterns   (line geometry)
  https://api-v3.mbta.com/alerts           (which open-ended alerts are still active)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import urllib.request
from pathlib import Path

import duckdb
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
OUT = ROOT / "data" / "processed"
ASSETS = ROOT / "assets"

ALERTS_URL = "https://performancedata.mbta.com/lamp/tableau/alerts/LAMP_RT_ALERTS.parquet"
STOPS_URL = "https://performancedata.mbta.com/lamp/gtfs_archive/{year}/stops.parquet"
V3 = "https://api-v3.mbta.com"
SUBWAY_ROUTES = ("Red", "Mattapan", "Orange", "Blue", "Green-B", "Green-C", "Green-D", "Green-E")
FIRST_ARCHIVE_YEAR = 2019
FIRST_FULL_YEAR = 2020  # the archive starts in September 2019

# Alert effects that mean trains are not serving a station as normal.
DISRUPTION_EFFECTS = ("SHUTTLE", "SUSPENSION", "STATION_CLOSURE")
# Causes that mean the disruption was scheduled work.
PLANNED_CAUSES = ("MAINTENANCE", "CONSTRUCTION")
# Alerts removed by hand, with the reason. Keep this list short and explicit.
EXCLUDED_ALERTS = {
    449622: "Summer 2022 timetable change (lower frequency on Red, Orange and Blue), "
            "tagged SUSPENSION but no station lost service",
}
# Alerts whose archived active periods run past the end date in their own text, and
# that were never closed. Their periods are cut at the end of that date.
PERIOD_CAPS = {
    358421: ("2020-03-27", "text says 'until March 27'; periods ran to March 2021"),
    361024: ("2020-06-11", "text says 'from May 4 - June 11'; periods ran to April 2021"),
}
# MBTA Track Improvement Program: November 2023 to December 2024 (end exclusive).
TIP_START, TIP_END = dt.date(2023, 11, 1), dt.date(2025, 1, 1)
# The MBTA service day runs from 3 a.m. to 3 a.m.
SERVICE_DAY_OFFSET = "3 hours"

LINE_OF_ROUTE = {
    "Red": "Red", "Mattapan": "Mattapan", "Orange": "Orange", "Blue": "Blue",
    "Green-B": "Green", "Green-C": "Green", "Green-D": "Green", "Green-E": "Green",
}
LINE_COLOR = {"Red": "#DA291C", "Mattapan": "#DA291C", "Orange": "#ED8B00",
              "Blue": "#003DA5", "Green": "#00843D"}
LINE_ORDER = ["Red", "Orange", "Blue", "Green", "Mattapan"]


# --------------------------------------------------------------------------- downloads
def download(url: str, dest: Path, refresh: bool) -> Path:
    if dest.exists() and not refresh:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}", file=sys.stderr)
    req = urllib.request.Request(url, headers={"User-Agent": "hodp-mbta-map/1.0"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    tmp.replace(dest)
    return dest


def fetch_all(refresh: bool) -> dict:
    routes = ",".join(SUBWAY_ROUTES)
    return {
        "alerts": download(ALERTS_URL, RAW / "LAMP_RT_ALERTS.parquet", refresh),
        "stops": [download(STOPS_URL.format(year=y), RAW / "gtfs" / f"stops_{y}.parquet", refresh)
                  for y in range(FIRST_ARCHIVE_YEAR, dt.date.today().year + 1)],
        "patterns": download(f"{V3}/route_patterns?filter%5Broute%5D={routes}"
                             "&include=representative_trip.shape", RAW / "route_patterns.json", refresh),
        "active": download(f"{V3}/alerts?filter%5Broute_type%5D=0,1", RAW / "active_alerts.json", refresh),
    }


# --------------------------------------------------------------------------- geometry
def decode_polyline(s: str) -> list[list[float]]:
    """Google encoded polyline -> [[lat, lon], ...] rounded to 5 decimal places."""
    coords, i, lat, lon = [], 0, 0, 0
    while i < len(s):
        vals = []
        for _ in range(2):
            shift = result = 0
            while True:
                b = ord(s[i]) - 63
                i += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            vals.append(~(result >> 1) if result & 1 else result >> 1)
        lat, lon = lat + vals[0], lon + vals[1]
        coords.append([round(lat / 1e5, 5), round(lon / 1e5, 5)])
    return coords


def line_shapes(patterns_path: Path) -> list[dict]:
    """One polyline per distinct branch shape (direction 0)."""
    rp = json.loads(patterns_path.read_text())
    inc = rp.get("included", [])
    shapes = {x["id"]: x["attributes"]["polyline"] for x in inc if x["type"] == "shape"}
    trip_shape = {x["id"]: x["relationships"]["shape"]["data"]["id"] for x in inc if x["type"] == "trip"}
    out, seen = [], set()
    for p in rp["data"]:
        a = p["attributes"]
        route = p["relationships"]["route"]["data"]["id"]
        if route not in LINE_OF_ROUTE or a["direction_id"] != 0:
            continue
        if not (a["canonical"] or a["typicality"] == 1 or (route.startswith("Green") and a["typicality"] <= 3)):
            continue
        sid = trip_shape.get(p["relationships"]["representative_trip"]["data"]["id"])
        if sid is None or sid in seen:
            continue
        seen.add(sid)
        out.append({"route": route, "line": LINE_OF_ROUTE[route], "coords": decode_polyline(shapes[sid])})
    return out


# --------------------------------------------------------------------------- analysis
def load(con: duckdb.DuckDBPyConnection, paths: dict) -> None:
    stops_files = [str(p) for p in paths["stops"]]
    con.execute(f"""
        create table stops as
        select stop_id, arg_max(coalesce(nullif(parent_station, ''), stop_id), gtfs_active_date) as station_id
        from read_parquet({stops_files}, union_by_name = true) group by stop_id
    """)
    con.execute(f"""
        create table station_attr as
        select stop_id as station_id,
               arg_max(stop_name, gtfs_active_date) as name,
               arg_max(stop_lat, gtfs_active_date) as lat,
               arg_max(stop_lon, gtfs_active_date) as lon,
               strptime(min(gtfs_active_date)::varchar, '%Y%m%d')::date as open_from,
               strptime(max(gtfs_end_date)::varchar, '%Y%m%d')::date as open_until
        from read_parquet({stops_files}, union_by_name = true)
        where location_type = 1 group by 1
    """)
    con.execute(f"""
        create table raw as
        select * from read_parquet('{paths["alerts"]}')
        where "informed_entity.route_type" in (0, 1)
          and "informed_entity.route_id" in {SUBWAY_ROUTES}
          and effect_detail in {DISRUPTION_EFFECTS}
          and id not in {tuple(EXCLUDED_ALERTS) + (-1,)}
    """)
    active = json.loads(Path(paths["active"]).read_text())["data"]
    con.execute("create table period_caps (id bigint, cap timestamp)")
    con.executemany("insert into period_caps values (?, ?)",
                    [[k, dt.datetime.fromisoformat(v[0]) + dt.timedelta(days=1, hours=3)] for k, v in PERIOD_CAPS.items()])
    con.execute("create table still_active (id bigint)")
    con.executemany("insert into still_active values (?)", [[int(a["id"])] for a in active])

    # One row per alert.
    #   planned: the MBTA published the alert before it took effect (lifecycle UPCOMING),
    #            or its cause is maintenance/construction, or its first active period began
    #            more than a day before the alert was created (a re-issue of a disruption
    #            that was already under way, e.g. a long station closure).
    con.execute(f"""
        create table alerts as
        select id,
               arg_max(effect_detail, last_modified_datetime) as effect,
               arg_max(cause, last_modified_datetime) as cause,
               bool_or(alert_lifecycle in ('UPCOMING', 'UPCOMING_ONGOING')) as announced_in_advance,
               min(created_datetime) as created,
               max(closed_datetime) as closed,
               max(last_modified_datetime) as last_modified,
               min("active_period.start_datetime") as first_start,
               coalesce(min("active_period.start_datetime"), min(created_datetime)) as event_start,
               arg_max("header_text.translation.text", last_modified_datetime) as header,
               list(distinct "informed_entity.route_id" order by "informed_entity.route_id") as routes
        from raw group by id
    """)
    con.execute(f"""
        alter table alerts add column planned boolean;
        update alerts set planned = announced_in_advance
            or cause in {PLANNED_CAUSES}
            or coalesce(first_start < created - interval 1 day, false);
        -- Alerts closed before they took effect were withdrawn or replaced by a new alert.
        delete from alerts where closed < first_start;
        delete from raw where id not in (select id from alerts);
    """)
    con.execute("""
        create table alert_station as
        select distinct r.id, s.station_id, r."informed_entity.route_id" as route
        from raw r join stops s on s.stop_id = r."informed_entity.stop_id"
    """)
    # An alert that names a route but none of its stops applies to the whole route
    # (GTFS-Realtime EntitySelector semantics). Almost all such alerts are on the Mattapan
    # trolley. The route's stations are those seen on it in stop-level alerts.
    con.execute("""
        create table route_stations as select distinct route, station_id from alert_station;
        insert into alert_station
        select distinct r.id, rs.station_id, r."informed_entity.route_id"
        from raw r join route_stations rs on rs.route = r."informed_entity.route_id"
        where not exists (select 1 from alert_station x
                          where x.id = r.id and x.route = r."informed_entity.route_id");
    """)
    # Active periods, clipped at the moment the alert was closed. An open-ended period
    # runs until the alert was closed; if it never was, until the archive's last update
    # when the alert is still live in the MBTA API, otherwise until its last modification.
    con.execute("""
        create table periods as
        with archive as (select max(last_modified_datetime) as t from raw),
        p as (
            select distinct id, "active_period.start_datetime" as s, "active_period.end_datetime" as e
            from raw where "active_period.start_datetime" is not null
            union all
            select id, min(created_datetime), null from raw
            group by id having count("active_period.start_datetime") = 0
        )
        select p.id, p.s,
               least(coalesce(p.e, a.closed,
                              case when sa.id is not null then archive.t else a.last_modified end),
                     coalesce(a.closed, p.e, archive.t),
                     coalesce(pc.cap, archive.t)) as e
        from p join alerts a using (id) cross join archive
        left join still_active sa using (id)
        left join period_caps pc using (id)
    """)
    con.execute(f"""
        create table alert_days as
        select distinct id, cast(d as date) as day
        from periods,
             unnest(generate_series(date_trunc('day', s - interval {SERVICE_DAY_OFFSET}),
                                    date_trunc('day', greatest(s, e - interval 1 second) - interval {SERVICE_DAY_OFFSET}),
                                    interval 1 day)) t(d)
        where e is not null and e > s
    """)
    # Alerts whose periods were all zero-length still happened: count their start day.
    con.execute(f"""
        insert into alert_days
        select id, cast(date_trunc('day', event_start - interval {SERVICE_DAY_OFFSET}) as date)
        from alerts where id not in (select id from alert_days)
    """)


def analysis_periods(last_update: dt.datetime) -> dict[str, tuple[dt.date, dt.date]]:
    """Latest 12 complete months, every complete calendar year, and everything since 2020."""
    end = dt.date(last_update.year, last_update.month, 1)  # exclusive
    periods = {"last12": (dt.date(end.year - 1, end.month, 1), end)}
    for y in range(FIRST_FULL_YEAR, end.year + 1):
        if dt.date(y + 1, 1, 1) <= end:
            periods[str(y)] = (dt.date(y, 1, 1), dt.date(y + 1, 1, 1))
    # The MBTA Track Improvement Program (TIP), the window of the HODP article this map updates.
    periods["tip"] = (TIP_START, TIP_END)
    periods["all"] = (dt.date(FIRST_FULL_YEAR, 1, 1), end)
    return periods


def build(refresh: bool) -> None:
    paths = fetch_all(refresh)
    con = duckdb.connect()
    load(con, paths)

    first_alert, last_update = con.execute(
        "select min(event_start), (select max(last_modified_datetime) from raw) from alerts").fetchone()
    periods = analysis_periods(last_update)

    # ---------------------------------------------------------------- per-alert table
    alerts = con.execute("""
        select a.id, a.effect, a.cause, a.planned, a.announced_in_advance, a.event_start,
               a.created, a.closed, a.routes,
               (select count(*) from alert_days d where d.id = a.id) as service_days,
               (select list(distinct station_id order by station_id) from alert_station s where s.id = a.id) as stations,
               a.header
        from alerts a order by a.event_start, a.id
    """).df()
    alerts["routes"] = alerts["routes"].map(list)
    alerts["stations"] = alerts["stations"].map(lambda x: [] if x is None or not hasattr(x, "__len__") else list(x))
    alerts["lines"] = alerts["routes"].map(lambda rs: sorted({LINE_OF_ROUTE[r] for r in rs}, key=LINE_ORDER.index))

    # ---------------------------------------------------------------- stations
    st = con.execute("""
        select s.station_id, a.name, a.lat, a.lon, a.open_from, a.open_until,
               list(distinct s.route order by s.route) as routes
        from alert_station s join station_attr a using (station_id) group by all order by 1
    """).df()
    st["lines"] = st["routes"].map(lambda rs: sorted({LINE_OF_ROUTE[r] for r in rs}, key=LINE_ORDER.index))
    st["open_from"] = pd.to_datetime(st["open_from"]).dt.date
    st["open_until"] = pd.to_datetime(st["open_until"]).dt.date
    unmatched = con.execute("""select count(*) from alert_station s anti join station_attr a using (station_id)""").fetchone()[0]
    if unmatched:
        raise SystemExit(f"{unmatched} alerted stops have no parent-station coordinates")

    # ---------------------------------------------------------------- station counts per period
    fields = ["days", "unplanned_days", "planned_days", "alerts", "unplanned_alerts", "planned_alerts"]
    rows = []
    for key, (a, b) in periods.items():
        days = con.execute("""
            select s.station_id,
                   count(distinct d.day) as days,
                   count(distinct d.day) filter (where not al.planned) as unplanned_days,
                   count(distinct d.day) filter (where al.planned) as planned_days
            from alert_station s join alert_days d using (id) join alerts al using (id)
            where d.day >= ? and d.day < ? group by 1
        """, [a, b]).df()
        n = con.execute("""
            select s.station_id,
                   count(distinct al.id) as alerts,
                   count(distinct al.id) filter (where not al.planned) as unplanned_alerts,
                   count(distinct al.id) filter (where al.planned) as planned_alerts
            from alert_station s join alerts al using (id)
            where al.event_start >= ? and al.event_start < ? group by 1
        """, [a, b]).df()
        q = st[["station_id"]].merge(days, how="left").merge(n, how="left").fillna(0)
        q["period"] = key
        rows.append(q)
    counts = pd.concat(rows, ignore_index=True)
    counts[fields] = counts[fields].astype(int)

    # ---------------------------------------------------------------- line days per period
    con.execute("""
        create table line_day as
        select distinct d.day, al.planned,
               case when s.route like 'Green-%' then 'Green' else s.route end as line
        from alert_station s join alert_days d using (id) join alerts al using (id)
        union
        select distinct d.day, al.planned, 'System' as line
        from alert_station s join alert_days d using (id) join alerts al using (id)
    """)
    line_rows = []
    for key, (a, b) in periods.items():
        q = con.execute("""
            select line, count(distinct day) as days,
                   count(distinct day) filter (where not planned) as unplanned_days,
                   count(distinct day) filter (where planned) as planned_days
            from line_day where day >= ? and day < ? group by 1
        """, [a, b]).df()
        q["period"] = key
        q["period_days"] = (b - a).days
        line_rows.append(q)
    line_days = pd.concat(line_rows, ignore_index=True)

    # ---------------------------------------------------------------- monthly, system-wide
    monthly = con.execute("""
        with m as (
            select date_trunc('month', day) as month,
                   count(distinct day) filter (where not planned) as unplanned_days,
                   count(distinct day) filter (where planned) as planned_days,
                   count(distinct day) as days
            from line_day where line = 'System' group by 1
        ), a as (
            select date_trunc('month', event_start) as month,
                   count(*) filter (where not planned) as unplanned_alerts,
                   count(*) filter (where planned) as planned_alerts
            from alerts group by 1
        )
        select strftime(mo.month, '%Y-%m') as month,
               coalesce(m.unplanned_days, 0) as unplanned_days, coalesce(m.planned_days, 0) as planned_days,
               coalesce(m.days, 0) as days,
               coalesce(a.unplanned_alerts, 0) as unplanned_alerts, coalesce(a.planned_alerts, 0) as planned_alerts
        from (select unnest(generate_series(?::timestamp, ?::timestamp, interval 1 month)) as month) mo
        left join m on m.month = mo.month left join a on a.month = mo.month
        order by 1
    """, [dt.datetime(FIRST_FULL_YEAR, 1, 1), dt.datetime(periods["last12"][1].year, periods["last12"][1].month, 1) - dt.timedelta(days=1)]).df()

    # ---------------------------------------------------------------- findings
    def ranked(period: str, col: str, n: int = 10) -> list[dict]:
        lo, hi = periods[period]
        c = counts[counts.period == period].merge(st[["station_id", "name", "lines", "open_from", "open_until"]])
        c = c[(c.open_from < hi) & (c.open_until >= lo)]
        c = c.sort_values([col, "name"], ascending=[False, True])
        c["rank"] = c[col].rank(method="min", ascending=False).astype(int)
        keep = ["name", "lines", "rank", "days", "unplanned_days", "planned_days", "unplanned_alerts", "planned_alerts"]
        return c[c["rank"] <= n][keep].to_dict("records")

    a12, b12 = periods["last12"]
    in12 = (alerts.event_start >= pd.Timestamp(a12)) & (alerts.event_start < pd.Timestamp(b12))
    w12 = alerts[in12]
    c12 = counts[counts.period == "last12"].merge(st[["station_id", "open_from", "open_until"]])
    c12 = c12[(c12.open_from < b12) & (c12.open_until >= a12)]
    ld12 = line_days[line_days.period == "last12"].set_index("line")
    findings = {
        "source": {
            "alerts_url": ALERTS_URL,
            "archive_first_alert": str(first_alert),
            "archive_last_update": str(last_update),
            "built": dt.datetime.now().isoformat(timespec="seconds"),
        },
        "definition": {
            "effects": list(DISRUPTION_EFFECTS),
            "routes": list(SUBWAY_ROUTES),
            "planned": "announced before it took effect (lifecycle UPCOMING), or cause MAINTENANCE/CONSTRUCTION, "
                       "or first active period began more than a day before the alert was created",
            "service_day": "3 a.m. to 3 a.m. Eastern; a station counts a day if any disruption alert naming it was active that day",
            "excluded_alerts": {str(k): v for k, v in EXCLUDED_ALERTS.items()},
            "period_caps": {str(k): {"cap": v[0], "reason": v[1]} for k, v in PERIOD_CAPS.items()},
        },
        "periods": {k: [str(a), str(b - dt.timedelta(days=1))] for k, (a, b) in periods.items()},
        "last12": {
            "period_days": (b12 - a12).days,
            "alerts": int(len(w12)),
            "unplanned_alerts": int((~w12.planned).sum()),
            "planned_alerts": int(w12.planned.sum()),
            "alerts_by_effect": {k: int(v) for k, v in w12.effect.value_counts().items()},
            "unplanned_alerts_by_cause": {k: int(v) for k, v in w12[~w12.planned].cause.value_counts().items()},
            "stations_open": int(len(c12)),
            "stations_with_any_disruption": int((c12.days > 0).sum()),
            "stations_with_unplanned_disruption": int((c12.unplanned_days > 0).sum()),
            "median_unplanned_days_per_station": float(c12.unplanned_days.median()),
            "line_days": {ln: {k: int(ld12.loc[ln, k]) for k in ("days", "unplanned_days", "planned_days")}
                          for ln in LINE_ORDER + ["System"] if ln in ld12.index},
            "top_unplanned_days": ranked("last12", "unplanned_days"),
            "top_planned_days": ranked("last12", "planned_days"),
            "top_days": ranked("last12", "days"),
        },
        "tip": {
            "period": [str(TIP_START), str(TIP_END - dt.timedelta(days=1))],
            "top_days": ranked("tip", "days"),
            "top_unplanned_days": ranked("tip", "unplanned_days"),
            "line_days": {r.line: {"unplanned_days": int(r.unplanned_days), "planned_days": int(r.planned_days), "days": int(r.days)}
                          for r in line_days[line_days.period == "tip"].itertuples()},
        },
        "yearly_line_days": {
            k: {r.line: {"unplanned_days": int(r.unplanned_days), "planned_days": int(r.planned_days), "days": int(r.days)}
                for r in line_days[line_days.period == k].itertuples()}
            for k in periods if k.isdigit()
        },
    }

    # ---------------------------------------------------------------- write
    OUT.mkdir(parents=True, exist_ok=True)
    ASSETS.mkdir(parents=True, exist_ok=True)
    al = alerts.copy()
    for col in ("routes", "lines", "stations"):
        al[col] = al[col].map(";".join)
    al.to_csv(OUT / "disruption_alerts.csv", index=False)
    s_out = st.copy()
    for col in ("routes", "lines"):
        s_out[col] = s_out[col].map(";".join)
    s_out.to_csv(OUT / "stations.csv", index=False)
    counts[["period", "station_id"] + fields].sort_values(["period", "station_id"]).to_csv(
        OUT / "station_counts.csv", index=False)
    line_days.sort_values(["period", "line"]).to_csv(OUT / "line_days.csv", index=False)
    monthly.to_csv(OUT / "monthly.csv", index=False)
    (OUT / "findings.json").write_text(json.dumps(findings, indent=2, default=str) + "\n")

    station_index = {sid: i for i, sid in enumerate(st.station_id)}
    site = {
        "source": findings["source"],
        "periods": findings["periods"],
        "lineColor": LINE_COLOR,
        "lineOrder": LINE_ORDER,
        "shapes": line_shapes(paths["patterns"]),
        "stations": [{"id": r.station_id, "name": r.name, "lat": round(r.lat, 5), "lon": round(r.lon, 5),
                      "lines": r.lines, "open": [str(r.open_from), str(r.open_until)]} for r in st.itertuples()],
        "countFields": fields,
        "counts": {k: {r.station_id: [getattr(r, f) for f in fields]
                       for r in counts[counts.period == k].itertuples()} for k in periods},
        "lineDays": {k: {r.line: [int(r.unplanned_days), int(r.planned_days), int(r.days), int(r.period_days)]
                         for r in line_days[line_days.period == k].itertuples()} for k in periods},
        "last12": {k: v for k, v in findings["last12"].items() if not k.startswith("top_")},
        "causes": {k: {c: int(n) for c, n in alerts[(alerts.event_start >= pd.Timestamp(a)) & (alerts.event_start < pd.Timestamp(b))
                                                        & ~alerts.planned].cause.value_counts().items()}
                   for k, (a, b) in periods.items()},
        "alertFields": ["date", "planned", "effect", "cause", "serviceDays", "stationIndexes", "header"],
        "alerts": [[r.event_start.strftime("%Y-%m-%d %H:%M"), int(r.planned), r.effect, r.cause, int(r.service_days),
                    [station_index[x] for x in r.stations], r.header]
                   for r in alerts.itertuples()],
    }
    (ASSETS / "data.js").write_text(
        "// Generated by analysis/build_data.py. Do not edit by hand.\n"
        f"window.MBTA = {json.dumps(site, separators=(',', ':'), default=str)};\n")
    print(json.dumps(findings, indent=2, default=str))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-download all source data first")
    build(ap.parse_args().refresh)
