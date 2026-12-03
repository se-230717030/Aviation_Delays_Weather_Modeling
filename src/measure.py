"""
measure.py - every number in docs/design.md, reproducible.
Usage: python src/measure.py
Read-only: it never changes the database. Paste its output into docs/design.md, section 4.
"""

import pathlib
import sqlite3
import statistics
import sys
import time

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
DB = BASE_DIR / "data" / "aviation.db"

# The five analytical questions from docs/design.md, section 1
QUERIES = {
    "Q1 airborne flight metrics by local day and calendar type": (
        """
        SELECT
            d.local_date,
            d.weekday,
            d.is_working_day,
            d.holiday_name,
            COUNT(*) AS airborne_obs,
            COUNT(DISTINCT f.aircraft_version_key) AS active_aircraft_versions,
            ROUND(AVG(CASE WHEN f.is_trusted_altitude = ? THEN f.baro_altitude END), 1) AS mean_alt_m,
            ROUND(AVG(CASE WHEN f.is_trusted_velocity = ? THEN f.velocity END), 1) AS mean_vel_ms
        FROM fact_flight_obs f
        JOIN dim_date d ON d.date_key = f.date_key
        WHERE f.is_airborne = ?
        GROUP BY d.date_key
        ORDER BY d.local_date
        """,
        (1, 1, 1),
    ),
    "Q2 daily Istanbul weather summary and coverage validity": (
        """
        SELECT
            d.local_date,
            d.season,
            l.station_name,
            ROUND(w.temp_sum / NULLIF(w.temp_count, 0), 2) AS mean_temp_c,
            ROUND(w.wind_max, 2) AS max_wind_kmh,
            ROUND(w.precip_sum, 2) AS total_precip_mm,
            w.trusted_hours,
            w.is_valid_day
        FROM fact_weather_day w
        JOIN dim_date d ON d.date_key = w.date_key
        JOIN dim_location l ON l.location_key = w.location_key
        ORDER BY d.local_date
        """,
        (),
    ),
    "Q3 airborne traffic and cruise profile by origin country (top 15)": (
        """
        SELECT
            a.origin_country_clean,
            COUNT(*) AS airborne_obs,
            ROUND(AVG(CASE WHEN f.is_trusted_altitude = ? THEN f.baro_altitude END), 1) AS mean_alt_m,
            ROUND(AVG(CASE WHEN f.is_trusted_velocity = ? THEN f.velocity END), 1) AS mean_vel_ms
        FROM fact_flight_obs f
        JOIN dim_aircraft a ON a.aircraft_version_key = f.aircraft_version_key
        WHERE f.is_airborne = ?
        GROUP BY a.origin_country_clean
        ORDER BY airborne_obs DESC
        LIMIT ?
        """,
        (1, 1, 1, 15),
    ),
    "Q4 aircraft callsign history (SCD Type 2) and current fleet profile": (
        """
        SELECT
            a.origin_country_clean,
            COUNT(DISTINCT a.aircraft_key) AS unique_aircraft,
            COUNT(*) AS total_versions,
            SUM(CASE WHEN a.is_current = ? THEN 1 ELSE 0 END) AS current_versions
        FROM dim_aircraft a
        GROUP BY a.origin_country_clean
        HAVING COUNT(*) > COUNT(DISTINCT a.aircraft_key)
        ORDER BY total_versions DESC
        LIMIT ?
        """,
        (1, 15),
    ),
    "Q5 M7 model feature join: daily weather vs airborne flight averages": (
        """
        SELECT
            d.local_date,
            d.is_working_day,
            ROUND(w.temp_sum / NULLIF(w.temp_count, 0), 2) AS mean_temp_c,
            ROUND(w.wind_max, 2) AS max_wind_kmh,
            ROUND(w.precip_sum, 2) AS total_precip_mm,
            COUNT(f.flight_obs_key) AS airborne_obs,
            ROUND(AVG(CASE WHEN f.is_trusted_velocity = ? THEN f.velocity END), 2) AS mean_vel_ms,
            ROUND(AVG(CASE WHEN f.is_trusted_altitude = ? THEN f.baro_altitude END), 1) AS mean_alt_m
        FROM fact_weather_day w
        JOIN dim_date d ON d.date_key = w.date_key
        JOIN fact_flight_obs f ON f.date_key = w.date_key AND f.is_airborne = ?
        WHERE w.is_valid_day = ?
        GROUP BY d.date_key
        ORDER BY d.local_date
        """,
        (1, 1, 1, 1),
    ),
}


def plan(con, sql, params):
    return " | ".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql, params))


def timed(con, sql, params, n=5):
    """Median of n runs, in milliseconds, after one warm-up run."""
    con.execute(sql, params).fetchall()
    runs = []
    for _ in range(n):
        t = time.perf_counter()
        con.execute(sql, params).fetchall()
        runs.append(time.perf_counter() - t)
    return statistics.median(runs) * 1000.0


def main():
    if not DB.exists():
        print(f"measure: {DB} not found", file=sys.stderr)
        return 1

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    size_mb = DB.stat().st_size / 1e6
    print(f"SQLite {sqlite3.sqlite_version} | {DB.relative_to(BASE_DIR)}: {size_mb:.2f} MB")

    tables = [
        name for (name,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    for name in tables:
        sql = 'SELECT COUNT(*) FROM "' + name + '"'  # identifier from sqlite_master, not a value
        print(f"  {name:28s} {con.execute(sql).fetchone()[0]:>12,} rows")

    print("\nIndexes:")
    for (name, table) in con.execute(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"
    ):
        print(f"  index {name} on {table}")

    # Growth rate and 100x projection based on largest serving table (fact_flight_obs)
    fact_rows = con.execute("SELECT COUNT(*) FROM fact_flight_obs").fetchone()[0]
    active_days = con.execute("SELECT COUNT(DISTINCT date_key) FROM fact_flight_obs").fetchone()[0]
    batches = con.execute("SELECT COUNT(DISTINCT retrieved_at) FROM flight_state_clean").fetchone()[0]
    rows_per_day = (fact_rows / active_days) if active_days > 0 else 0.0
    rows_per_batch = (fact_rows / batches) if batches > 0 else 0.0
    target_100x = fact_rows * 100
    remaining_for_100x = target_100x - fact_rows
    days_to_100x = (remaining_for_100x / rows_per_day) if rows_per_day > 0 else 0.0
    years_to_100x = days_to_100x / 365.25

    print("\nGrowth & 100x Projection (fact_flight_obs):")
    print(f"  current rows:     {fact_rows:,} across {active_days} active local days ({batches} ingestion batches)")
    print(f"  avg rows/day:     {rows_per_day:,.1f} (avg rows/batch: {rows_per_batch:,.1f})")
    print(f"  100x target:      {target_100x:,} rows (~{size_mb * 100:,.0f} MB projected DB size)")
    print(f"  time to 100x:     ~{days_to_100x:,.0f} days (~{years_to_100x:.1f} years at current daily rate)")

    print("\nQuery Plans & Timings:")
    for name, (sql, params) in QUERIES.items():
        p = plan(con, sql, params)
        t_ms = timed(con, sql, params, n=5)
        print(f"\n{name}\n  plan: {p}\n  time: {t_ms:.2f} ms (median of 5)")

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())