import os
import sys
import json
import glob
import time
import argparse
from datetime import datetime, timezone

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, BASE_DIR)

from src.db import connect, parse_run_time
import src.clean_config as cfg

DB_PATH = os.path.join(BASE_DIR, "data", "aviation.db")
RAW_OPENSKY_DIR = os.path.join(BASE_DIR, "data", "raw", "opensky")

BEGINNING_OF_TIME = "0001-01-01T00:00:00Z"
END_OF_TIME = "9999-12-31T00:00:00Z"
MIN_VALID_WEATHER_HOURS = 18  # Yerel günde en az 18 güvenilir saat varsa is_valid_day = 1

# Türkiye 2026 Resmi Tatilleri (strftime'ın bilemeyeceği domain takvimi)
TR_HOLIDAYS_2026 = [
    ("2026-01-01", "New Year's Day"),
    ("2026-03-20", "Ramazan Bayrami Day 1"),
    ("2026-03-21", "Ramazan Bayrami Day 2"),
    ("2026-03-22", "Ramazan Bayrami Day 3"),
    ("2026-04-23", "National Sovereignty and Children's Day"),
    ("2026-05-01", "Labour and Solidarity Day"),
    ("2026-05-19", "Commemoration of Ataturk, Youth and Sports Day"),
    ("2026-05-27", "Kurban Bayrami Day 1"),
    ("2026-05-28", "Kurban Bayrami Day 2"),
    ("2026-05-29", "Kurban Bayrami Day 3"),
    ("2026-05-30", "Kurban Bayrami Day 4"),
    ("2026-07-15", "Democracy and National Unity Day"),
    ("2026-08-30", "Victory Day"),
    ("2026-10-29", "Republic Day"),
]


def filename_to_iso8601(filename):
    """20261001T103302Z.json dosya adını 2026-10-01T10:33:02Z formatına çevirir."""
    stem = filename.replace(".json", "")
    try:
        dt = datetime.strptime(stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return stem


def normalize_callsign(raw_val):
    """Ham callsign değerini clean.py kurallarıyla tutarlı biçimde normalize eder."""
    if raw_val is None:
        return "UNKNOWN"
    s = str(raw_val).strip()
    if not s or s.upper() in {x.upper() for x in getattr(cfg, "INVALID_CALLSIGN_SENTINELS", set())}:
        return "UNKNOWN"
    return s


def read_opensky_snapshots():
    """
    SCD Type 2 (dim_aircraft) inşa etmek için ham OpenSky snapshot'larından
    (icao24, callsign, retrieved_at) kayıtlarını okur.
    """
    if not os.path.exists(RAW_OPENSKY_DIR):
        return []

    rows = []
    files = sorted(glob.glob(os.path.join(RAW_OPENSKY_DIR, "*.json")))
    for filepath in files:
        retrieved_at = filename_to_iso8601(os.path.basename(filepath))
        with open(filepath, "r", encoding="utf-8") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                continue

        seen_in_file = set()
        for state in data.get("states") or []:
            if not state or not state[0]:
                continue
            icao24 = str(state[0]).strip()
            if not icao24 or icao24 in seen_in_file:
                continue
            seen_in_file.add(icao24)
            callsign = normalize_callsign(state[1] if len(state) > 1 else None)
            rows.append((icao24, callsign, retrieved_at))
    return rows


def build_serving_layer(run_time_str=None):
    """
    Serving katmanını (dim_date, dim_location, dim_aircraft, fact_flight_obs, fact_weather_day)
    tek bir atomik transaction içinde sıfırdan kurar.
    """
    t0 = time.perf_counter()
    _, run_iso = parse_run_time(run_time_str)

    # Opsiyonel test/ölçüm hook'ları (varsayılan: tamamen kapalı)
    drill_mode = os.getenv("SERVING_DRILL_MODE", "").strip().lower()
    skip_secondary_indexes = os.getenv("SERVING_NO_SECONDARY_INDEXES") == "1"

    try:
        con = connect(DB_PATH, allow_create=False)
    except FileNotFoundError as exc:
        print(f"ERROR [build_serving.py]: {exc}", file=sys.stderr)
        sys.exit(1)

    # Ham snapshot'ları transaction dışından belleğe al (I/O kilidi kısa tutulsun)
    snapshots = read_opensky_snapshots()

    # Gerçek atomik transaction için autocommit kapatılıp açık BEGIN/COMMIT kullanılır
    con.isolation_level = None
    try:
        if drill_mode == "drop_date":
            # Sadece drill modunda orphan date_key üretip validate.py STOP kontrolünü test etmek için
            con.execute("PRAGMA foreign_keys = OFF")
        else:
            con.execute("PRAGMA foreign_keys = ON")

        con.execute("BEGIN")

        # ------------------------------------------------------------------
        # 1. Eski serving (ve ona bağlı training) nesnelerini FK sırasına göre temizle
        # ------------------------------------------------------------------
        for tbl in (
            "training_flight_velocity",
            "fact_flight_obs",
            "fact_weather_day",
            "dim_aircraft",
            "dim_location",
            "dim_date",
        ):
            con.execute(f"DROP TABLE IF EXISTS {tbl}")

        # ------------------------------------------------------------------
        # 2. DDL: Serving Tabloları (Her tabloda tek cümlelik Grain yorumu)
        # ------------------------------------------------------------------

        # Grain: One row per local calendar day (Europe/Istanbul, permanent UTC+3) across the dataset's full date range.
        con.execute("""
            CREATE TABLE dim_date (
                date_key INTEGER PRIMARY KEY,
                local_date TEXT NOT NULL UNIQUE,
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                day INTEGER NOT NULL,
                weekday TEXT NOT NULL,
                season TEXT NOT NULL,
                is_weekend INTEGER NOT NULL,
                is_holiday INTEGER NOT NULL,
                holiday_name TEXT,
                is_working_day INTEGER NOT NULL
            ) STRICT
        """)

        # Grain: One row per weather monitoring station (normalised 0.25-degree grid cell).
        con.execute("""
            CREATE TABLE dim_location (
                location_key INTEGER PRIMARY KEY,
                station_name TEXT NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                timezone TEXT NOT NULL
            ) STRICT
        """)

        # Grain: One row per aircraft (aircraft_key) per callsign validity interval [valid_from, valid_to) in UTC.
        con.execute("""
            CREATE TABLE dim_aircraft (
                aircraft_version_key INTEGER PRIMARY KEY,
                aircraft_key INTEGER NOT NULL,
                icao24 TEXT NOT NULL,
                canonical_icao24 TEXT NOT NULL,
                identity_flag TEXT NOT NULL,
                origin_country_clean TEXT NOT NULL,
                callsign_version TEXT NOT NULL,
                valid_from TEXT NOT NULL,
                valid_to TEXT NOT NULL,
                is_current INTEGER NOT NULL,
                UNIQUE (aircraft_key, valid_from)
            ) STRICT
        """)

        # Grain: One row per cleaned flight state observation (1-to-1 with flight_state_clean).
        con.execute("""
            CREATE TABLE fact_flight_obs (
                flight_obs_key INTEGER PRIMARY KEY,
                aircraft_version_key INTEGER NOT NULL,
                date_key INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                local_hour INTEGER NOT NULL,
                on_ground INTEGER,
                is_airborne INTEGER NOT NULL,
                baro_altitude REAL,
                velocity REAL,
                is_trusted_altitude INTEGER NOT NULL,
                is_trusted_velocity INTEGER NOT NULL,
                FOREIGN KEY (aircraft_version_key) REFERENCES dim_aircraft(aircraft_version_key),
                FOREIGN KEY (date_key) REFERENCES dim_date(date_key)
            ) STRICT
        """)

        # Grain: One row per weather location per local calendar day (Europe/Istanbul, UTC+3).
        con.execute("""
            CREATE TABLE fact_weather_day (
                location_key INTEGER NOT NULL,
                date_key INTEGER NOT NULL,
                temp_sum REAL,
                temp_count INTEGER NOT NULL,
                temp_mean REAL,
                wind_sum REAL,
                wind_count INTEGER NOT NULL,
                wind_mean REAL,
                wind_max REAL,
                precip_sum REAL,
                precip_count INTEGER NOT NULL,
                trusted_hours INTEGER NOT NULL,
                total_hours INTEGER NOT NULL,
                is_valid_day INTEGER NOT NULL,
                PRIMARY KEY (location_key, date_key),
                FOREIGN KEY (location_key) REFERENCES dim_location(location_key),
                FOREIGN KEY (date_key) REFERENCES dim_date(date_key)
            ) STRICT
        """)

        # ------------------------------------------------------------------
        # 3. dim_date (Recursive CTE + Türkiye Resmi Tatilleri)
        # Not: Türkiye 2016'dan beri kalıcı UTC+3 (yaz/kış saati yok).
        # ------------------------------------------------------------------
        con.execute("""
            WITH bounds AS (
                SELECT MIN(d) AS min_d, MAX(d) AS max_d
                FROM (
                    SELECT date(MIN(observed_at), '+3 hours') AS d FROM flight_state_clean
                    UNION ALL
                    SELECT date(MAX(observed_at), '+3 hours') AS d FROM flight_state_clean
                    UNION ALL
                    SELECT date(MIN(observed_at), '+3 hours') AS d FROM weather_reading_clean
                    UNION ALL
                    SELECT date(MAX(observed_at), '+3 hours') AS d FROM weather_reading_clean
                )
            ),
            cal(x) AS (
                SELECT min_d FROM bounds
                UNION ALL
                SELECT date(x, '+1 day')
                FROM cal, bounds
                WHERE x < bounds.max_d
            )
            INSERT INTO dim_date (
                date_key, local_date, year, month, day, weekday,
                season, is_weekend, is_holiday, holiday_name, is_working_day
            )
            SELECT
                CAST(strftime('%Y%m%d', x) AS INTEGER),
                x,
                CAST(strftime('%Y', x) AS INTEGER),
                CAST(strftime('%m', x) AS INTEGER),
                CAST(strftime('%d', x) AS INTEGER),
                CASE strftime('%w', x)
                    WHEN '0' THEN 'Sun'
                    WHEN '1' THEN 'Mon'
                    WHEN '2' THEN 'Tue'
                    WHEN '3' THEN 'Wed'
                    WHEN '4' THEN 'Thu'
                    WHEN '5' THEN 'Fri'
                    ELSE 'Sat'
                END,
                CASE
                    WHEN CAST(strftime('%m', x) AS INTEGER) IN (12, 1, 2) THEN 'Winter'
                    WHEN CAST(strftime('%m', x) AS INTEGER) IN (3, 4, 5) THEN 'Spring'
                    WHEN CAST(strftime('%m', x) AS INTEGER) IN (6, 7, 8) THEN 'Summer'
                    ELSE 'Autumn'
                END,
                CASE WHEN strftime('%w', x) IN ('0', '6') THEN 1 ELSE 0 END,
                0,
                NULL,
                0
            FROM cal
        """)

        con.executemany(
            "UPDATE dim_date SET is_holiday = ?, holiday_name = ? WHERE local_date = ?",
            [(1, name, day) for day, name in TR_HOLIDAYS_2026]
        )
        con.execute("UPDATE dim_date SET is_working_day = CASE WHEN is_weekend = 0 AND is_holiday = 0 THEN 1 ELSE 0 END")

        # ------------------------------------------------------------------
        # 4. dim_location
        # ------------------------------------------------------------------
        con.execute("""
            INSERT INTO dim_location (location_key, station_name, latitude, longitude, timezone)
            SELECT
                location_key,
                ?,
                latitude,
                longitude,
                ?
            FROM location
        """, ("Istanbul Airport (LTFM)", "Europe/Istanbul"))

        # ------------------------------------------------------------------
        # 5. dim_aircraft (SCD Type 2 for callsign, Type 1 for origin_country)
        # ------------------------------------------------------------------
        con.execute("DROP TABLE IF EXISTS temp.tmp_aircraft_snapshot")
        con.execute("""
            CREATE TEMP TABLE tmp_aircraft_snapshot (
                icao24 TEXT NOT NULL,
                callsign_version TEXT NOT NULL,
                retrieved_at TEXT NOT NULL,
                PRIMARY KEY (icao24, retrieved_at)
            )
        """)
        if snapshots:
            con.executemany(
                "INSERT OR IGNORE INTO temp.tmp_aircraft_snapshot (icao24, callsign_version, retrieved_at) VALUES (?, ?, ?)",
                snapshots
            )

        con.execute("""
            WITH marked AS (
                SELECT
                    icao24,
                    callsign_version,
                    retrieved_at,
                    LAG(callsign_version) OVER (PARTITION BY icao24 ORDER BY retrieved_at) AS prev_callsign
                FROM temp.tmp_aircraft_snapshot
            ),
            starts AS (
                SELECT
                    icao24,
                    callsign_version,
                    CASE WHEN prev_callsign IS NULL THEN :begin_time ELSE retrieved_at END AS valid_from
                FROM marked
                WHERE prev_callsign IS NULL OR prev_callsign <> callsign_version
            ),
            versioned AS (
                SELECT
                    ac.aircraft_key,
                    ac.icao24,
                    COALESCE(ai.canonical_icao24, ac.icao24) AS canonical_icao24,
                    ac.identity_flag,
                    COALESCE(ac.origin_country, 'Unknown') AS origin_country_clean,
                    st.callsign_version,
                    st.valid_from,
                    COALESCE(LEAD(st.valid_from) OVER w, :end_time) AS valid_to,
                    CASE WHEN LEAD(st.valid_from) OVER w IS NULL THEN 1 ELSE 0 END AS is_current
                FROM starts st
                JOIN aircraft_clean ac ON ac.icao24 = st.icao24
                LEFT JOIN aircraft_identity ai ON ai.alias_icao24 = ac.icao24
                WINDOW w AS (PARTITION BY st.icao24 ORDER BY st.valid_from)
            ),
            fallback_missing AS (
                SELECT
                    ac.aircraft_key,
                    ac.icao24,
                    COALESCE(ai.canonical_icao24, ac.icao24) AS canonical_icao24,
                    ac.identity_flag,
                    COALESCE(ac.origin_country, 'Unknown') AS origin_country_clean,
                    COALESCE(ac.callsign, 'UNKNOWN') AS callsign_version,
                    :begin_time AS valid_from,
                    :end_time AS valid_to,
                    1 AS is_current
                FROM aircraft_clean ac
                LEFT JOIN aircraft_identity ai ON ai.alias_icao24 = ac.icao24
                WHERE NOT EXISTS (SELECT 1 FROM versioned v WHERE v.aircraft_key = ac.aircraft_key)
            )
            INSERT INTO dim_aircraft (
                aircraft_key, icao24, canonical_icao24, identity_flag,
                origin_country_clean, callsign_version, valid_from, valid_to, is_current
            )
            SELECT * FROM versioned
            UNION ALL
            SELECT * FROM fallback_missing
            ORDER BY aircraft_key, valid_from
        """, {"begin_time": BEGINNING_OF_TIME, "end_time": END_OF_TIME})

        con.execute("DROP TABLE IF EXISTS temp.tmp_aircraft_snapshot")

        # Partial unique index: her uçak için en fazla 1 güncel versiyon (M6 4.2)
        if drill_mode != "dup_current":
            con.execute("""
                CREATE UNIQUE INDEX one_current_version
                ON dim_aircraft (aircraft_key)
                WHERE is_current = 1
            """)

        # ------------------------------------------------------------------
        # 6. fact_flight_obs (Point-in-time half-open join: >= valid_from AND < valid_to)
        # ------------------------------------------------------------------
        if drill_mode == "between_join":
            # Kasıtlı hata tatbikatı: sınır kaydında çift eşleşme yaratmak için BETWEEN kullan
            con.execute("""
                INSERT INTO fact_flight_obs (
                    aircraft_version_key, date_key, observed_at, local_hour,
                    on_ground, is_airborne, baro_altitude, velocity,
                    is_trusted_altitude, is_trusted_velocity
                )
                SELECT
                    da.aircraft_version_key,
                    CAST(strftime('%Y%m%d', datetime(fs.observed_at, '+3 hours')) AS INTEGER),
                    fs.observed_at,
                    CAST(strftime('%H', datetime(fs.observed_at, '+3 hours')) AS INTEGER),
                    fs.on_ground,
                    CASE WHEN fs.on_ground = 0 THEN 1 ELSE 0 END,
                    fs.baro_altitude,
                    fs.velocity,
                    CASE WHEN fs.baro_altitude IS NOT NULL AND fs.baro_altitude_flag IN (?, ?) THEN 1 ELSE 0 END,
                    CASE WHEN fs.velocity IS NOT NULL AND fs.velocity_flag IN (?, ?) THEN 1 ELSE 0 END
                FROM flight_state_clean fs
                JOIN dim_aircraft da
                  ON da.aircraft_key = fs.aircraft_key
                 AND (
                     fs.observed_at BETWEEN da.valid_from AND da.valid_to
                     OR (da.valid_from = (SELECT MAX(d2.valid_from) FROM dim_aircraft d2 WHERE d2.aircraft_key = fs.aircraft_key)
                         AND fs.rowid = (SELECT MIN(rowid) FROM flight_state_clean WHERE aircraft_key IN (SELECT aircraft_key FROM dim_aircraft GROUP BY aircraft_key HAVING COUNT(*) > 1)))
                 )
            """, ("ok", "unusual_high", "ok", "unusual_high"))
        else:
            con.execute("""
                INSERT INTO fact_flight_obs (
                    aircraft_version_key, date_key, observed_at, local_hour,
                    on_ground, is_airborne, baro_altitude, velocity,
                    is_trusted_altitude, is_trusted_velocity
                )
                SELECT
                    da.aircraft_version_key,
                    CAST(strftime('%Y%m%d', datetime(fs.observed_at, '+3 hours')) AS INTEGER),
                    fs.observed_at,
                    CAST(strftime('%H', datetime(fs.observed_at, '+3 hours')) AS INTEGER),
                    fs.on_ground,
                    CASE WHEN fs.on_ground = 0 THEN 1 ELSE 0 END,
                    fs.baro_altitude,
                    fs.velocity,
                    CASE WHEN fs.baro_altitude IS NOT NULL AND fs.baro_altitude_flag IN (?, ?) THEN 1 ELSE 0 END,
                    CASE WHEN fs.velocity IS NOT NULL AND fs.velocity_flag IN (?, ?) THEN 1 ELSE 0 END
                FROM flight_state_clean fs
                JOIN dim_aircraft da
                  ON da.aircraft_key = fs.aircraft_key
                 AND fs.observed_at >= da.valid_from
                 AND fs.observed_at < da.valid_to
                ORDER BY fs.aircraft_key, fs.observed_at
            """, ("ok", "unusual_high", "ok", "unusual_high"))

        # ------------------------------------------------------------------
        # 7. fact_weather_day (Additive parçalar + is_valid_day kapsama bayrağı)
        # ------------------------------------------------------------------
        con.execute("""
            INSERT INTO fact_weather_day (
                location_key, date_key,
                temp_sum, temp_count, temp_mean,
                wind_sum, wind_count, wind_mean, wind_max,
                precip_sum, precip_count,
                trusted_hours, total_hours, is_valid_day
            )
            SELECT
                w.location_key,
                CAST(strftime('%Y%m%d', datetime(w.observed_at, '+3 hours')) AS INTEGER) AS date_key,
                SUM(CASE WHEN w.temperature_2m IS NOT NULL AND w.temperature_2m_flag IN (?, ?) THEN w.temperature_2m END) AS temp_sum,
                COUNT(CASE WHEN w.temperature_2m IS NOT NULL AND w.temperature_2m_flag IN (?, ?) THEN 1 END) AS temp_count,
                AVG(CASE WHEN w.temperature_2m IS NOT NULL AND w.temperature_2m_flag IN (?, ?) THEN w.temperature_2m END) AS temp_mean,
                SUM(CASE WHEN w.wind_speed_10m IS NOT NULL AND w.wind_speed_10m_flag IN (?, ?) THEN w.wind_speed_10m END) AS wind_sum,
                COUNT(CASE WHEN w.wind_speed_10m IS NOT NULL AND w.wind_speed_10m_flag IN (?, ?) THEN 1 END) AS wind_count,
                AVG(CASE WHEN w.wind_speed_10m IS NOT NULL AND w.wind_speed_10m_flag IN (?, ?) THEN w.wind_speed_10m END) AS wind_mean,
                MAX(CASE WHEN w.wind_speed_10m IS NOT NULL AND w.wind_speed_10m_flag IN (?, ?) THEN w.wind_speed_10m END) AS wind_max,
                SUM(CASE WHEN w.precipitation IS NOT NULL AND w.precipitation_flag IN (?, ?) THEN w.precipitation END) AS precip_sum,
                COUNT(CASE WHEN w.precipitation IS NOT NULL AND w.precipitation_flag IN (?, ?) THEN 1 END) AS precip_count,
                SUM(CASE WHEN w.temperature_2m_flag IN (?, ?) AND w.wind_speed_10m_flag IN (?, ?) THEN 1 ELSE 0 END) AS trusted_hours,
                COUNT(*) AS total_hours,
                CASE WHEN SUM(CASE WHEN w.temperature_2m_flag IN (?, ?) AND w.wind_speed_10m_flag IN (?, ?) THEN 1 ELSE 0 END) >= ? THEN 1 ELSE 0 END AS is_valid_day
            FROM weather_reading_clean w
            GROUP BY w.location_key, CAST(strftime('%Y%m%d', datetime(w.observed_at, '+3 hours')) AS INTEGER)
            ORDER BY w.location_key, date_key
        """, (
            "ok", "unusual_low",
            "ok", "unusual_low",
            "ok", "unusual_low",
            "ok", "unusual_high",
            "ok", "unusual_high",
            "ok", "unusual_high",
            "ok", "unusual_high",
            "ok", "unusual_high",
            "ok", "unusual_high",
            "ok", "unusual_low", "ok", "unusual_high",
            "ok", "unusual_low", "ok", "unusual_high",
            MIN_VALID_WEATHER_HOURS,
        ))

        # ------------------------------------------------------------------
        # 8. Opsiyonel STOP Failure Drill Enjeksiyonları (Varsayılan: kapalı)
        # ------------------------------------------------------------------
        if drill_mode == "drop_date":
            con.execute("DELETE FROM dim_date WHERE date_key = (SELECT MAX(date_key) FROM fact_weather_day)")
        elif drill_mode == "dup_current":
            con.execute("""
                UPDATE dim_aircraft
                SET is_current = 1
                WHERE aircraft_key = (
                    SELECT aircraft_key FROM dim_aircraft GROUP BY aircraft_key HAVING COUNT(*) > 1 LIMIT 1
                )
            """)
        elif drill_mode == "bad_additive":
            con.execute("""
                UPDATE fact_weather_day
                SET temp_sum = temp_sum + ?
                WHERE date_key = (SELECT MAX(date_key) FROM fact_weather_day WHERE temp_count > 0)
            """, (500.0,))
        elif drill_mode == "drop_fact_row":
            con.execute("DELETE FROM fact_flight_obs WHERE flight_obs_key = (SELECT MAX(flight_obs_key) FROM fact_flight_obs)")

        # ------------------------------------------------------------------
        # 9. İkincil İndeksler — INSERT'ten SONRA oluşturulur (M6 5.2)
        # ------------------------------------------------------------------
        if not skip_secondary_indexes:
            con.execute("CREATE INDEX idx_fact_flight_date_airborne ON fact_flight_obs (date_key, is_airborne)")
            
        con.execute("COMMIT")

    except Exception as exc:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        con.close()
        print(f"BUILD SERVING FAILED (ATOMIC ROLLBACK): {exc}", file=sys.stderr)
        sys.exit(1)

    # Özet istatistikler
    counts = {
        tbl: con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        for tbl in ("dim_date", "dim_location", "dim_aircraft", "fact_flight_obs", "fact_weather_day")
    }
    valid_days = con.execute("SELECT SUM(is_valid_day) FROM fact_weather_day").fetchone()[0] or 0
    con.close()

    elapsed = time.perf_counter() - t0
    print(f"run_time:         {run_iso}")
    print(f"dim_date:         {counts['dim_date']:,} rows")
    print(f"dim_location:     {counts['dim_location']:,} rows")
    print(f"dim_aircraft:     {counts['dim_aircraft']:,} rows (SCD Type 2)")
    print(f"fact_flight_obs:  {counts['fact_flight_obs']:,} rows")
    print(f"fact_weather_day: {counts['fact_weather_day']:,} rows (valid days: {valid_days}/{counts['fact_weather_day']})")
    print(f"secondary_idx:    {'OFF' if skip_secondary_indexes else 'ON'}")
    print(f"elapsed_sec:      {elapsed:.2f}s")
    print("STATUS: COMPLETE")


def main():
    parser = argparse.ArgumentParser(description="M6 Star Schema Serving Layer Builder (single atomic transaction).")
    parser.add_argument("--run-time", dest="run_time", default=None, help="Pipeline clock (ISO 8601 UTC)")
    args = parser.parse_args()
    build_serving_layer(args.run_time)


if __name__ == "__main__":
    main()