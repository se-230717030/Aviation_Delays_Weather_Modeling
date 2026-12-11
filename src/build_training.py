import os
import sys
import time
import argparse

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, BASE_DIR)

from src.db import connect, parse_run_time

DB_PATH = os.path.join(BASE_DIR, "data", "aviation.db")


def build_training_table(run_time_str=None):
    """
    M6 serving katmanından M7 eğitim tablosunu (training_flight_velocity)
    tek bir atomik transaction içinde sıfırdan kurar.
    """
    t0 = time.perf_counter()
    _, run_iso = parse_run_time(run_time_str)

    # Opsiyonel STOP Failure Drill anahtarı (varsayılan: tamamen kapalı)
    drill_mode = os.getenv("TRAINING_DRILL_MODE", "").strip().lower()

    try:
        con = connect(DB_PATH, allow_create=False)
    except FileNotFoundError as exc:
        print(f"ERROR [build_training.py]: {exc}", file=sys.stderr)
        sys.exit(1)

    con.isolation_level = None
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("BEGIN")

        con.execute("DROP TABLE IF EXISTS training_flight_velocity")

        # Grain: One row per trusted airborne flight state observation (flight_obs_key) with valid barometric altitude and ground velocity.
        con.execute("""
            CREATE TABLE training_flight_velocity (
                flight_obs_key INTEGER PRIMARY KEY,
                aircraft_key INTEGER NOT NULL,
                aircraft_version_key INTEGER NOT NULL,
                target_observed_at TEXT NOT NULL,
                target_date_key INTEGER NOT NULL,
                feature_observed_at TEXT NOT NULL,
                feature_date_key INTEGER NOT NULL,
                dim_valid_from TEXT NOT NULL,
                dim_valid_to TEXT NOT NULL,
                target_velocity REAL NOT NULL,
                baro_altitude REAL NOT NULL,
                local_hour INTEGER NOT NULL,
                is_weekend INTEGER NOT NULL,
                is_holiday INTEGER NOT NULL,
                is_working_day INTEGER NOT NULL,
                season TEXT NOT NULL,
                origin_country_clean TEXT NOT NULL,
                FOREIGN KEY (flight_obs_key) REFERENCES fact_flight_obs(flight_obs_key),
                FOREIGN KEY (aircraft_version_key) REFERENCES dim_aircraft(aircraft_version_key),
                FOREIGN KEY (target_date_key) REFERENCES dim_date(date_key)
            ) STRICT
        """)

        con.execute("""
            INSERT INTO training_flight_velocity (
                flight_obs_key,
                aircraft_key,
                aircraft_version_key,
                target_observed_at,
                target_date_key,
                feature_observed_at,
                feature_date_key,
                dim_valid_from,
                dim_valid_to,
                target_velocity,
                baro_altitude,
                local_hour,
                is_weekend,
                is_holiday,
                is_working_day,
                season,
                origin_country_clean
            )
            SELECT
                f.flight_obs_key,
                a.aircraft_key,
                f.aircraft_version_key,
                f.observed_at AS target_observed_at,
                f.date_key AS target_date_key,
                f.observed_at AS feature_observed_at,
                d.date_key AS feature_date_key,
                a.valid_from AS dim_valid_from,
                a.valid_to AS dim_valid_to,
                f.velocity AS target_velocity,
                f.baro_altitude AS baro_altitude,
                f.local_hour AS local_hour,
                d.is_weekend AS is_weekend,
                d.is_holiday AS is_holiday,
                d.is_working_day AS is_working_day,
                d.season AS season,
                a.origin_country_clean AS origin_country_clean
            FROM fact_flight_obs f
            JOIN dim_aircraft a ON a.aircraft_version_key = f.aircraft_version_key
            JOIN dim_date d ON d.date_key = f.date_key
            WHERE f.is_airborne = ?
              AND f.is_trusted_velocity = ?
              AND f.is_trusted_altitude = ?
              AND f.velocity IS NOT NULL
              AND f.baro_altitude IS NOT NULL
            ORDER BY f.flight_obs_key
        """, (1, 1, 1))

        # Kasıtlı STOP Failure Drill: gelecekten özellik sızmasını simüle et
        if drill_mode == "bad_as_of":
            con.execute("""
                UPDATE training_flight_velocity
                SET feature_observed_at = datetime(target_observed_at, '+1 hour')
                WHERE flight_obs_key = (SELECT MAX(flight_obs_key) FROM training_flight_velocity)
            """)

        # Entity bazlı bölme ve GroupKFold okumaları için indeks (INSERT sonrasında)
        con.execute("CREATE INDEX idx_training_aircraft_key ON training_flight_velocity (aircraft_key)")

        con.execute("COMMIT")

    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        con.close()
        print(f"BUILD TRAINING FAILED (ATOMIC ROLLBACK): {exc}", file=sys.stderr)
        sys.exit(1)

    stats = con.execute("""
        SELECT
            COUNT(*) AS total_rows,
            COUNT(DISTINCT aircraft_key) AS unique_aircraft,
            MIN(target_observed_at) AS min_ts,
            MAX(target_observed_at) AS max_ts
        FROM training_flight_velocity
    """).fetchone()
    con.close()

    elapsed = time.perf_counter() - t0
    print(f"run_time:         {run_iso}")
    print(f"rows:             {stats['total_rows']:,}")
    print(f"unique_aircraft:  {stats['unique_aircraft']:,}")
    print(f"time_range:       {stats['min_ts']} .. {stats['max_ts']}")
    print(f"elapsed_sec:      {elapsed:.2f}s")
    print("STATUS: COMPLETE")


def main():
    parser = argparse.ArgumentParser(description="M7 Training Table Builder (from serving layer, single atomic transaction).")
    parser.add_argument("--run-time", dest="run_time", default=None, help="Pipeline clock (ISO 8601 UTC)")
    args = parser.parse_args()
    build_training_table(args.run_time)


if __name__ == "__main__":
    main()