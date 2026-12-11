import os
import sys
import sqlite3
import shutil
import time
import statistics
import argparse
from datetime import timedelta

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, BASE_DIR)

from src.db import connect, parse_run_time
import src.clean_config as cfg

# --- M5/M6 VALIDATION SABİTLERİ ---
FRESHNESS_MAX_HOURS = 36                # En son gözlem --run-time'dan 36 saatten eskiyse WARN
MAX_AIRBORNE_MISSING_SHARE_WARN = 0.05  # Havadaki (on_ground=0) uçaklarda %5'ten fazla NULL irtifa varsa WARN
VOLUME_MAX_RATIO = 10.0                 # Son batch hacmi medyanın 10 katını aşarsa WARN
VOLUME_MIN_RATIO = 0.10                 # Son batch hacmi medyanın %10'unun altına düşerse WARN
ADDITIVE_EPSILON = 1e-9                 # Serving ve çekirdek ortalama karşılaştırma hassasiyeti


def run_validation(db_path, run_time_str=None):
    """M3 + M5 + M6 kurallarına göre tüm çekirdek ve serving katmanı STOP/WARN kontrollerini çalıştırır."""
    run_dt, run_iso = parse_run_time(run_time_str)
    cutoff_iso = (run_dt - timedelta(hours=FRESHNESS_MAX_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        con = connect(db_path, allow_create=False)
    except FileNotFoundError as exc:
        print(f"STOP  {exc}", file=sys.stderr)
        sys.exit(1)

    cur = con.cursor()
    stop_failed = False

    print(f"=== M6 DATA QUALITY & SERVING VALIDATION (run_time: {run_iso}) ===")

    # ---------------------------------------------------------
    # STOP 1: Çekirdek Satır Sayısı Eşitliği (Row Count Parity)
    # ---------------------------------------------------------
    raw_ac = cur.execute("SELECT COUNT(*) FROM aircraft").fetchone()[0]
    cln_ac = cur.execute("SELECT COUNT(*) FROM aircraft_clean").fetchone()[0]
    raw_fs = cur.execute("SELECT COUNT(*) FROM flight_state").fetchone()[0]
    cln_fs = cur.execute("SELECT COUNT(*) FROM flight_state_clean").fetchone()[0]
    raw_wr = cur.execute("SELECT COUNT(*) FROM weather_reading").fetchone()[0]
    cln_wr = cur.execute("SELECT COUNT(*) FROM weather_reading_clean").fetchone()[0]

    details = []
    if raw_ac != cln_ac:
        details.append(f"aircraft_clean ({cln_ac} != {raw_ac})")
    if raw_fs != cln_fs:
        details.append(f"flight_state_clean ({cln_fs} != {raw_fs})")
    if raw_wr != cln_wr:
        details.append(f"weather_reading_clean ({cln_wr} != {raw_wr})")

    if not details:
        print(f"PASS  Cleaned table row counts equal raw tables (ac={cln_ac}, fs={cln_fs}, wr={cln_wr})")
    else:
        print(f"STOP  Row count mismatch: {', '.join(details)}")
        stop_failed = True

    # ---------------------------------------------------------
    # STOP 2: İmkansız Değerlerin Temizlenmesi
    # ---------------------------------------------------------
    impossible_count = cur.execute("""
        SELECT COUNT(*) FROM flight_state_clean
        WHERE velocity > ?
           OR (baro_altitude < ? AND on_ground = 0)
    """, (cfg.MAX_VALID_VELOCITY, cfg.MIN_VALID_ALT_AIRBORNE)).fetchone()[0]

    if impossible_count == 0:
        print("PASS  No impossible values survive in cleaned columns")
    else:
        print(f"STOP  Found {impossible_count} impossible values surviving in cleaned columns")
        stop_failed = True

    # ---------------------------------------------------------
    # STOP 3: Yabancı Anahtar İhlali Yok (Foreign Key Check)
    # ---------------------------------------------------------
    fk_violations = cur.execute("PRAGMA foreign_key_check").fetchall()
    if not fk_violations:
        print("PASS  foreign_key_check is OK")
    else:
        print(f"STOP  Foreign key violations found: {len(fk_violations)}")
        stop_failed = True

    # ---------------------------------------------------------
    # M6 SERVING LAYER STOP KONTROLLERİ (Bölüm 6)
    # ---------------------------------------------------------
    serving_tables = {
        r[0] for r in cur.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?, ?, ?)",
            ("dim_date", "dim_location", "dim_aircraft", "fact_flight_obs", "fact_weather_day")
        ).fetchall()
    }
    if len(serving_tables) < 5:
        print(f"STOP  Serving layer incomplete: found {sorted(serving_tables)}")
        stop_failed = True
    else:
        # STOP 4: Reconciliation (Serving vs Core)
        fact_fs = cur.execute("SELECT COUNT(*) FROM fact_flight_obs").fetchone()[0]
        fact_wr_hours = cur.execute("SELECT COALESCE(SUM(total_hours), 0) FROM fact_weather_day").fetchone()[0]
        if fact_fs == cln_fs and fact_wr_hours == cln_wr:
            print(f"PASS  Serving reconciliation OK (fact_flight_obs={fact_fs}=={cln_fs}, weather_hours={fact_wr_hours}=={cln_wr})")
        else:
            print(f"STOP  Serving reconciliation failed (fact_flight_obs={fact_fs} vs {cln_fs}; weather_hours={fact_wr_hours} vs {cln_wr})")
            stop_failed = True

        # STOP 5: Each record exactly once (Fan-out / BETWEEN hatası kontrolü)
        dup_obs = cur.execute("""
            SELECT COUNT(*) FROM (
                SELECT d.aircraft_key, f.observed_at
                FROM fact_flight_obs f
                JOIN dim_aircraft d USING (aircraft_version_key)
                GROUP BY d.aircraft_key, f.observed_at
                HAVING COUNT(*) > 1
            )
        """).fetchone()[0]
        if dup_obs == 0:
            print("PASS  Serving each record appears at most once in fact_flight_obs")
        else:
            print(f"STOP  Serving fan-out detected: {dup_obs} duplicate (aircraft_key, observed_at) pair(s) in fact_flight_obs")
            stop_failed = True

        # STOP 6: No record without its dimension row
        missing_in_fact = cur.execute("""
            SELECT COUNT(*) FROM flight_state_clean c
            WHERE NOT EXISTS (
                SELECT 1
                FROM fact_flight_obs f
                JOIN dim_aircraft d USING (aircraft_version_key)
                WHERE d.aircraft_key = c.aircraft_key
                  AND f.observed_at = c.observed_at
            )
        """).fetchone()[0]
        orphan_flight_dates = cur.execute("""
            SELECT COUNT(*) FROM fact_flight_obs f
            WHERE NOT EXISTS (SELECT 1 FROM dim_date d WHERE d.date_key = f.date_key)
        """).fetchone()[0]
        orphan_weather_dates = cur.execute("""
            SELECT COUNT(*) FROM fact_weather_day f
            WHERE NOT EXISTS (SELECT 1 FROM dim_date d WHERE d.date_key = f.date_key)
        """).fetchone()[0]
        orphan_weather_locs = cur.execute("""
            SELECT COUNT(*) FROM fact_weather_day f
            WHERE NOT EXISTS (SELECT 1 FROM dim_location l WHERE l.location_key = f.location_key)
        """).fetchone()[0]

        dim_errors = missing_in_fact + orphan_flight_dates + orphan_weather_dates + orphan_weather_locs
        if dim_errors == 0:
            print("PASS  Serving every fact record has matching dim_aircraft, dim_date, and dim_location rows")
        else:
            print(
                f"STOP  Serving missing dimension match: missing_in_fact={missing_in_fact}, "
                f"orphan_flight_dates={orphan_flight_dates}, orphan_weather_dates={orphan_weather_dates}, "
                f"orphan_weather_locs={orphan_weather_locs}"
            )
            stop_failed = True

        # STOP 7: One current version per entity (SCD Type 2)
        dup_current = cur.execute("""
            SELECT COUNT(*) FROM (
                SELECT aircraft_key FROM dim_aircraft
                WHERE is_current = ?
                GROUP BY aircraft_key
                HAVING COUNT(*) > 1
            )
        """, (1,)).fetchone()[0]
        missing_current = cur.execute("""
            SELECT COUNT(*) FROM aircraft_clean ac
            WHERE NOT EXISTS (
                SELECT 1 FROM dim_aircraft d
                WHERE d.aircraft_key = ac.aircraft_key AND d.is_current = ?
            )
        """, (1,)).fetchone()[0]
        if dup_current == 0 and missing_current == 0:
            print("PASS  Serving dim_aircraft has exactly one current version per entity")
        else:
            print(f"STOP  Serving SCD Type 2 broken: dup_current={dup_current}, missing_current={missing_current}")
            stop_failed = True

        # STOP 8: Additive parts agree (Serving SUM/COUNT == Core AVG)
        srv_row = cur.execute("""
            SELECT SUM(temp_sum) / NULLIF(SUM(temp_count), 0) AS srv_mean,
                   SUM(temp_count) AS srv_cnt
            FROM fact_weather_day
        """).fetchone()
        core_row = cur.execute("""
            SELECT AVG(temperature_2m) AS core_mean,
                   COUNT(temperature_2m) AS core_cnt
            FROM weather_reading_clean
            WHERE temperature_2m IS NOT NULL
              AND temperature_2m_flag IN (?, ?)
        """, ("ok", "unusual_low")).fetchone()

        srv_mean, srv_cnt = srv_row["srv_mean"], srv_row["srv_cnt"]
        core_mean, core_cnt = core_row["core_mean"], core_row["core_cnt"]
        if (
            srv_cnt == core_cnt
            and srv_mean is not None
            and core_mean is not None
            and abs(srv_mean - core_mean) <= ADDITIVE_EPSILON
        ):
            print(f"PASS  Serving additive parts agree with core (temp mean={srv_mean:.6f} == {core_mean:.6f}, n={srv_cnt})")
        else:
            print(f"STOP  Serving additive mismatch: serving={srv_mean} (n={srv_cnt}) vs core={core_mean} (n={core_cnt})")
            stop_failed = True

        # WARN 5: Coverage bilgisi (is_valid_day = 0 olan günler)
        cov = cur.execute("""
            SELECT COUNT(*) AS total_days,
                   SUM(CASE WHEN is_valid_day = ? THEN 1 ELSE 0 END) AS invalid_days
            FROM fact_weather_day
        """, (0,)).fetchone()
        total_days = cov["total_days"] or 0
        invalid_days = cov["invalid_days"] or 0
        if invalid_days == 0:
            print(f"PASS  Serving weather coverage: all {total_days} local days meet >=18h validity rule")
        else:
            print(f"WARN  Serving weather coverage: {invalid_days}/{total_days} local day(s) marked is_valid_day=0 (<18 trusted hours)")
    # ---------------------------------------------------------
    # M7 TRAINING TABLE STOP KONTROLLERİ (Bölüm 4)
    # ---------------------------------------------------------
    has_training = cur.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("training_flight_velocity",)
    ).fetchone()[0]

    if has_training == 0:
        print("STOP  Training table missing: training_flight_velocity does not exist")
        stop_failed = True
    else:
        # STOP 9: Every target row is a valid unit of the serving layer
        tr_count = cur.execute("SELECT COUNT(*) FROM training_flight_velocity").fetchone()[0]
        expected_tr = cur.execute("""
            SELECT COUNT(*) FROM fact_flight_obs
            WHERE is_airborne = ? AND is_trusted_velocity = ? AND is_trusted_altitude = ?
              AND velocity IS NOT NULL AND baro_altitude IS NOT NULL
        """, (1, 1, 1)).fetchone()[0]
        invalid_units = cur.execute("""
            SELECT COUNT(*) FROM training_flight_velocity t
            LEFT JOIN fact_flight_obs f ON f.flight_obs_key = t.flight_obs_key
            WHERE f.flight_obs_key IS NULL
               OR f.is_airborne != ?
               OR f.is_trusted_velocity != ?
               OR f.is_trusted_altitude != ?
        """, (1, 1, 1)).fetchone()[0]

        if tr_count == expected_tr and invalid_units == 0 and tr_count > 0:
            print(f"PASS  Training table valid units OK ({tr_count:,} == {expected_tr:,} eligible serving rows)")
        else:
            print(f"STOP  Training table unit mismatch: rows={tr_count}, expected={expected_tr}, invalid_units={invalid_units}")
            stop_failed = True

        # STOP 10: Every feature comes from the time it claims (as-of & SCD2 validity check)
        bad_as_of = cur.execute("""
            SELECT COUNT(*) FROM training_flight_velocity
            WHERE feature_observed_at != target_observed_at
               OR feature_date_key != target_date_key
               OR target_observed_at < dim_valid_from
               OR target_observed_at >= dim_valid_to
        """).fetchone()[0]
        if bad_as_of == 0:
            print("PASS  Training table as-of check OK (all features match prediction time and SCD2 validity)")
        else:
            print(f"STOP  Training table as-of violation: {bad_as_of} row(s) have mismatched feature time or SCD2 interval")
            stop_failed = True

        # STOP 11: One row per unit (no duplicates)
        dup_tr_units = cur.execute("""
            SELECT COUNT(*) FROM (
                SELECT flight_obs_key FROM training_flight_velocity
                GROUP BY flight_obs_key
                HAVING COUNT(*) > 1
            )
        """).fetchone()[0]
        if dup_tr_units == 0:
            print("PASS  Training table uniqueness OK (one row per flight_obs_key)")
        else:
            print(f"STOP  Training table duplicate units detected: {dup_tr_units}")
            stop_failed = True
            
    # ---------------------------------------------------------
    # WARN 1: Havadaki Filo Eksik İrtifa Oranı
    # ---------------------------------------------------------
    airborne_row = cur.execute("""
        SELECT COUNT(*) AS total_airborne,
               SUM(CASE WHEN baro_altitude IS NULL THEN 1 ELSE 0 END) AS missing_alt
        FROM flight_state_clean
        WHERE on_ground = ?
    """, (0,)).fetchone()
    total_air = airborne_row["total_airborne"] or 0
    missing_air = airborne_row["missing_alt"] or 0
    missing_share = (missing_air / total_air) if total_air > 0 else 1.0

    if missing_share <= MAX_AIRBORNE_MISSING_SHARE_WARN:
        print(f"PASS  Airborne missing altitude share is {missing_share*100:.2f}% (<= {MAX_AIRBORNE_MISSING_SHARE_WARN*100:.0f}% threshold; {missing_air}/{total_air})")
    else:
        print(f"WARN  Airborne missing altitude share is {missing_share*100:.2f}% (> {MAX_AIRBORNE_MISSING_SHARE_WARN*100:.0f}% threshold; {missing_air}/{total_air})")

    # ---------------------------------------------------------
    # WARN 2: Run-Time Bazlı Tazelik (Freshness from --run-time)
    # ---------------------------------------------------------
    latest_fs = cur.execute("SELECT MAX(observed_at) FROM flight_state_clean").fetchone()[0]
    latest_wr = cur.execute("SELECT MAX(retrieved_at) FROM weather_reading_clean").fetchone()[0]

    stale_sources = []
    if not latest_fs or latest_fs < cutoff_iso:
        stale_sources.append(f"flight_state (latest={latest_fs})")
    if not latest_wr or latest_wr < cutoff_iso:
        stale_sources.append(f"weather_reading (latest={latest_wr})")

    if not stale_sources:
        print(f"PASS  Freshness from run_time ({run_iso}) within {FRESHNESS_MAX_HOURS}h (fs={latest_fs}, wr={latest_wr})")
    else:
        print(f"WARN  Stale data relative to run_time ({run_iso}, cutoff={cutoff_iso}): {', '.join(stale_sources)}")

    # ---------------------------------------------------------
    # WARN 3: Hacim Kontrolü (Volume Check vs. Typical Run)
    # ---------------------------------------------------------
    batch_rows = cur.execute("""
        SELECT retrieved_at, COUNT(*) AS cnt
        FROM flight_state_clean
        GROUP BY retrieved_at
        ORDER BY retrieved_at ASC
    """).fetchall()

    if not batch_rows:
        print("WARN  Volume check: flight_state_clean has 0 batches")
    elif len(batch_rows) == 1:
        cnt = batch_rows[0]["cnt"]
        if cnt > 0:
            print(f"PASS  Volume check: baseline batch has {cnt:,} flight states (1 batch total)")
        else:
            print("WARN  Volume check: baseline batch has 0 flight states")
    else:
        latest_cnt = batch_rows[-1]["cnt"]
        prev_counts = [r["cnt"] for r in batch_rows[:-1]]
        typical_cnt = statistics.median(prev_counts)
        if latest_cnt == 0 or (typical_cnt > 0 and (latest_cnt > VOLUME_MAX_RATIO * typical_cnt or latest_cnt < VOLUME_MIN_RATIO * typical_cnt)):
            print(f"WARN  Volume anomaly: latest batch={latest_cnt:,} vs median={typical_cnt:,.0f} across {len(prev_counts)} prior runs")
        else:
            print(f"PASS  Volume check: latest batch={latest_cnt:,} vs median={typical_cnt:,.0f} ({len(batch_rows)} batches)")

    # ---------------------------------------------------------
    # WARN 4: Domaine Özel Kontrol (Yerde aşırı hız çelişkisi)
    # ---------------------------------------------------------
    fast_ground = cur.execute("""
        SELECT COUNT(*) FROM flight_state_clean
        WHERE on_ground = ? AND velocity > ?
    """, (1, cfg.MAX_GROUND_VELOCITY)).fetchone()[0]

    if fast_ground == 0:
        print("PASS  No 'fast on ground' cross-field contradictions survived")
    else:
        print(f"WARN  Found {fast_ground} rows where aircraft is on_ground=1 and velocity > {cfg.MAX_GROUND_VELOCITY} m/s")

    con.close()

    if stop_failed:
        print("\nVALIDATION FAILED: Pipeline stopped due to STOP errors.")
        sys.exit(1)
    else:
        print("\nVALIDATION SUCCESS: Pipeline is healthy.")


def test_intentional_failures():
    """Geçici kopya üzerinde çekirdek STOP kurallarının hata yakaladığını kanıtlar."""
    db_path = os.path.join(BASE_DIR, "data", "aviation.db")
    if not os.path.exists(db_path):
        print("HATA: DB yok.", file=sys.stderr)
        sys.exit(1)

    print("\n" + "=" * 50)
    print("--- INJECTING INTENTIONAL FAILURES ---")
    print("=" * 50)

    test_db_dir = os.path.join(BASE_DIR, "data", "test_tmp")
    os.makedirs(test_db_dir, exist_ok=True)
    fail_db = os.path.join(test_db_dir, "fail.db")

    try:
        shutil.copyfile(db_path, fail_db)
        con = sqlite3.connect(fail_db)
        con.execute("PRAGMA foreign_keys = OFF")
        con.execute("DELETE FROM flight_state_clean WHERE rowid = (SELECT MIN(rowid) FROM flight_state_clean)")
        con.execute("UPDATE flight_state_clean SET velocity = ? WHERE rowid = (SELECT MAX(rowid) FROM flight_state_clean)", (1500.0,))
        con.execute("UPDATE flight_state_clean SET aircraft_key = ? WHERE rowid = (SELECT MIN(rowid)+1 FROM flight_state_clean)", (999999,))
        con.commit()
        con.close()
        time.sleep(0.3)
        try:
            run_validation(fail_db)
        except SystemExit as exc:
            print(f"\n>> INTENTIONAL FAIL TEST SUCCESSFUL (exit code {exc.code}) <<")
    finally:
        if os.path.exists(fail_db):
            try:
                os.remove(fail_db)
                os.rmdir(test_db_dir)
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="M3/M5/M6 Data quality and serving layer validation checks.")
    parser.add_argument("--run-time", dest="run_time", default=None, help="Pipeline clock (ISO 8601 UTC)")
    parser.add_argument("--test-fails", action="store_true", help="Run intentional STOP failure drill on a temp copy")
    args = parser.parse_args()

    if args.test_fails:
        test_intentional_failures()
    else:
        db_main_path = os.path.join(BASE_DIR, "data", "aviation.db")
        run_validation(db_main_path, args.run_time)


if __name__ == "__main__":
    main()