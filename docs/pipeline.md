# Pipeline — Aviation Delays & Weather Modeling

## 1. The graph

```text
[OpenSky Network API (/states/all) & Open-Meteo API (/v1/forecast)]
                              │
                              ▼  (1) src/ingest.py --run-time <UTC> (timeout: 120s)
     [data/raw/opensky/<STAMP>.json  &  data/raw/openmeteo/<STAMP>.json]
                              │
                              ▼  (2) src/load.py --run-time <UTC> (timeout: 180s)
[data/aviation.db — M2 Raw STRICT Tables: aircraft, flight_state, location, weather_reading, quarantine]
                              │
                              ▼  (3) src/clean.py --run-time <UTC> (timeout: 180s) + [data/mappings/*.csv]
[data/aviation.db — M3 Cleaned STRICT Tables (*_clean) & Views (*_resolved)]
                              │
                              ▼  (4) src/build_serving.py --run-time <UTC> (timeout: 180s)
[data/aviation.db — M6 Star Schema: dim_date, dim_location, dim_aircraft (SCD2), fact_flight_obs, fact_weather_day]
                              │
                              ▼  (5) src/build_training.py --run-time <UTC> (timeout: 120s)
[data/aviation.db — M7 Training Table: training_flight_velocity]
                              │
                              ▼  (6) src/validate.py --run-time <UTC> (timeout: 60s)
                   [PASS / WARN / STOP Gate (M3 + M5 + M6 + M7)]
                              │
                              ▼  (7) src/train_model.py --run-time <UTC> --run-id <RUN_ID> (timeout: 360s)
        [models/velocity_model.joblib  &  models/velocity_model.json (Model Card)]
                              │
                              └──► Every executed step logs exit_code, timestamps & detail to [data/pipeline_log.db]
                                                                                                         ▲
                                                                                                         │ (Read-only: mode=ro)
                                                                                                  src/monitor.py --now <UTC>
```

- **Step 1 — `src/ingest.py`**: Input: OpenSky `/states/all`, Open-Meteo `/v1/forecast` (Istanbul Airport `41.25, 28.75`, self-healing `past_days` + `forecast_days=7`), latest raw filenames in `data/raw/`, and `--run-time` · Output: atomic timestamped JSON payloads in `data/raw/opensky/<YYYYMMDDTHHMMSSZ>.json` and `data/raw/openmeteo/<YYYYMMDDTHHMMSSZ>.json` · Rebuildable from: external APIs (Open-Meteo up to 7 days back in automated mode via `past_days`; OpenSky cannot be re-fetched historically—live snapshot only).
- **Step 2 — `src/load.py`**: Input: all landed raw JSON files in `data/raw/opensky/` and `data/raw/openmeteo/`, `sql/schema.sql`, and `--run-time` · Output: M2 `STRICT` tables in `data/aviation.db` (`aircraft`, `flight_state`, `location`, `weather_reading`, `quarantine`) via guarded `UPSERT` with `0.25°` weather grid snapping · Rebuildable from: `data/raw/` via `python src/run_pipeline.py --skip-ingest`.
- **Step 3 — `src/clean.py`**: Input: M2 tables in `data/aviation.db`, `sql/clean_schema.sql`, `src/clean_config.py`, `data/mappings/country_mapping.csv`, `data/mappings/aircraft_identity.csv`, and `--run-time` · Output: M3 `STRICT` cleaned tables (`aircraft_clean`, `flight_state_clean`, `weather_reading_clean`) and analytical views (`flight_state_resolved`, `weather_reading_resolved`) · Rebuildable from: M2 base tables in `data/aviation.db` (or `data/raw/` via `--skip-ingest`).
- **Step 4 — `src/build_serving.py`**: Input: M3 `*_clean` tables, `aircraft_identity`, `location`, raw OpenSky snapshots (`data/raw/opensky/*.json` for SCD Type 2 callsign history), and `--run-time` · Output: M6 star-schema serving tables (`dim_date`, `dim_location`, `dim_aircraft`, `fact_flight_obs`, `fact_weather_day`) rebuilt atomically in one transaction · Rebuildable from: M3 cleaned tables and `data/raw/opensky/` via `--skip-ingest` (see [`docs/design.md`](design.md)).
- **Step 5 — `src/build_training.py`**: Input: M6 serving-layer tables (`fact_flight_obs`, `dim_aircraft`, `dim_date`) and `--run-time` · Output: M7 point-in-time training table `training_flight_velocity` rebuilt atomically in one transaction · Rebuildable from: M6 serving layer via `--skip-ingest` (see [`docs/model_report.md`](model_report.md)).
- **Step 6 — `src/validate.py`**: Input: M2, M3, M6 serving, and M7 training tables in `data/aviation.db` (`allow_create=False`) and `--run-time` · Output: `PASS` / `WARN` / `STOP` health report on stdout and exit code (`0` or `1`) · Rebuildable from: stateless read-only check; re-runnable anytime against `data/aviation.db`.
- **Step 7 — `src/train_model.py`**: Input: `training_flight_velocity` in `data/aviation.db`, `--run-time`, and `--run-id` (passed by `run_pipeline.py`) · Output: `models/velocity_model.joblib` and `models/velocity_model.json` (model card with `built_from_run_id`) · Rebuildable from: `training_flight_velocity` via `--skip-ingest`.
- **External Monitor — `src/monitor.py`**: Input: `data/pipeline_log.db` and `data/aviation.db` (both opened read-only via `mode=ro`) and `--now` · Output: 4-check `PASS` / `ALARM` report (`last_success`, `gaps`, `completeness`, `freshness`) and exit code (`0` or `1`) · Rebuildable from: stateless external check; re-runnable anytime against both databases.

---

## 2. Design decisions

| Decision | Our choice | Why |
| :--- | :--- | :--- |
| **Ingestion: where each run starts** | **Incremental** — reads the latest UTC filename timestamp in `data/raw/openmeteo/` and `data/raw/opensky/` (`get_last_file_time`). Open-Meteo computes `gap_days` since the last file and requests `past_days = min(7, max(1, gap_days + 1))` plus `forecast_days=7` (self-healing incremental); OpenSky queries live `/states/all` at `--run-time` (append-only snapshot) and logs a `WARN [OpenSky]` if the gap exceeds `2.0h` | Enables stateless recovery after missed runs without coupling ingestion to SQLite state, healing hourly weather gaps up to 7 days automatically while flagging OpenSky outages loudly |
| **Overlap** | `24 hours` (`OPENMETEO_OVERLAP_DAYS = 1`, `past_days = gap_days + 1`, capped at `7`) for Open-Meteo; `0 hours` (`OPENSKY_SOURCE_MEMORY_HOURS = 0`) for OpenSky | Open-Meteo updates recent hourly model analyses retroactively across a 24-hour window; a 1-day overlap captures late revisions and heals missed runs while keeping normal payloads bounded at `192` hourly rows (see delay analysis below) |
| **Loading** | **Full reload** of all landed raw JSON files in `data/raw/opensky/` and `data/raw/openmeteo/` inside a single atomic transaction (`with con:`) on every run | Simple, deterministic, and immune to manifest drift. Loads `7` raw files (`40,769` rows) in **`0.50s`**, `9` files (`51,263` flight states) in **`0.66s`**, `20+` files (`131,034+` flight states, `528+` weather readings) in **`~1.0–2.1s`**, and `46` files (`275,476` flight states, `960` weather readings as of `2026-12-11`) in **`4.24s`**. Under the daily schedule (~11,000 flight states/day), full reload remains well under `60s` for over 1 year, after which we would migrate to a transactional file-manifest incremental loader |
| **Version rule** | Guarded `UPSERT` using `retrieved_at` (ISO 8601 UTC parsed from raw filename): `ON CONFLICT (...) DO UPDATE SET ... WHERE excluded.retrieved_at > <table>.retrieved_at` across `aircraft`, `flight_state`, `location`, and `weather_reading` | Guarantees that the newest observation or revision always wins regardless of file read order during backfills. Open-Meteo coordinates are normalised to a `0.25°` grid in `load.py` so minor model grid shifts (`41.25` vs `41.258`) stay under one logical `location_key` |
| **Cleaning** | **Full rebuild** (`DELETE` + `INSERT` inside one atomic transaction) of `country_mapping`, `aircraft_identity`, and all `*_clean` tables on every run (`0.67s`–`5.87s` as history grew to `275,476` rows), leaving M2 base tables untouched | Context-dependent checks (IQR/MAD outlier flags, cross-field rules, mapping counts) always see the complete accumulated history with zero stale rows; batch boundaries never alter flags. Note: historical `unusual_low`/`unusual_high` flags may shift slightly as new days expand the distribution |
| **Validation updates (M5)** | Run-time freshness (`FRESHNESS_MAX_HOURS = 36` measured from `--run-time`), batch volume check (`0.10x`–`10.0x` of historical median), and airborne-only missing altitude check (`MAX_AIRBORNE_MISSING_SHARE_WARN = 0.05`) | Measures freshness against the pipeline clock instead of `MAX(observed_at)` so stalled feeds are caught, detects empty or anomalous batches, and removes the permanent M3 `WARN` caused by on-ground transponders omitting barometric altitude |
| **The clock & backfills** | Shared `--run-time` ISO 8601 UTC parameter parsed via `src/db.py:parse_run_time()` (defaults to current UTC) and passed by `run_pipeline.py` to every child step; `wall_clock_utc()` (`datetime.now()`) is restricted exclusively to `started_at` / `finished_at` log timestamps. Backfills and rule-change rebuilds run offline via `python src/run_pipeline.py --skip-ingest --run-time <UTC>` | Guarantees deterministic, reproducible runs and backfills. Because `load.py` performs a full reload with guarded `UPSERT` and `clean.py`/`build_serving.py`/`build_training.py` perform full atomic rebuilds, re-running `--skip-ingest` after a rule change replaces derived state without duplicating rows and yields identical tables on repeated runs with the same `--run-time` |

### How late our data arrives
We measured arrival latency directly from our landed raw files loaded into `data/aviation.db` by comparing each record's event timestamp (`observed_at`) against its retrieval timestamp (`retrieved_at`):

```sql
SELECT
    ROUND(MIN((julianday(retrieved_at) - julianday(observed_at)) * 86400), 1) AS min_delay_sec,
    ROUND(AVG((julianday(retrieved_at) - julianday(observed_at)) * 86400), 1) AS avg_delay_sec,
    ROUND(MAX((julianday(retrieved_at) - julianday(observed_at)) * 86400), 1) AS max_delay_sec
FROM flight_state;
```

| Source Table | Batches Measured | Observed Delay / Revision Behaviour |
| :--- | :--- | :--- |
| `flight_state` (OpenSky) | 16 batches | **`min = -18.0 s`** (minor clock skew between ADS-B receivers and local UTC clock), **`avg = 29.1 s`**, **`max = 75,297.0 s`** (~20.9 hours, stale transponders still cached/reported upstream by OpenSky). Fresh live vectors typically lag by ~`10s` (e.g., `run_id=9c1080ed`: `run_time=2026-11-22T16:27:44Z`, latest `observed_at=2026-11-22T16:27:34Z`). |
| `weather_reading` (Open-Meteo) | 6+ batches | Hourly analysis/forecast grid aligns to top-of-hour UTC (`HH:00:00Z`) and covers `-past_days` through `+7 forecast_days`. Re-fetching with a 1-day overlap (`past_days = gap_days + 1`) replaces earlier forecast hours with settled observations via the guarded `retrieved_at` upsert (verified in `run_id=9c1080ed` with `192` fetched rows → `+0 net new` when hours already existed, and `run_id=09de1b78` with `+24 net new` rows after a missed-run outage). |

### The source's memory
- **Open-Meteo (`/v1/forecast`):** Automated catch-up is configured with **`OPENMETEO_MAX_PAST_DAYS = 7`** (`168 hours`) per call (the upstream endpoint supports up to `92` past days manually). Any outage shorter than 7 days heals automatically on the next scheduled run; an outage longer than 7 days causes permanent loss of intermediate hourly observations unless backfilled manually, causing `ingest.py` to emit a loud `WARN [Open-Meteo]` naming the gap and `src/monitor.py` to raise `ALARM completeness` against the trailing 48-hour calendar (`COMPLETENESS_HOURS = 48`).
- **OpenSky Network (`/states/all`):** Source memory is **`0` hours (`OPENSKY_SOURCE_MEMORY_HOURS = 0`)**—real-time state vector snapshot only. Any missed run permanently drops that instant's global airborne snapshot and cannot be backfilled from the API. Whenever the gap since the last OpenSky file exceeds `2.0h`, `ingest.py` logs a loud `WARN [OpenSky]` documenting the unrecoverable snapshot gap, and `src/monitor.py` raises `ALARM` on `gaps` (`> 48.0h` under the daily schedule; `> 14.0h` during the initial 6-hourly phase), `last_success`, and `freshness` (`> 36.0h`).

---

## 3. Operations

- **Schedule:**
  The pipeline is scheduled on Windows via **Task Scheduler** using the committed task definition [`ops/AviationPipelineRun.xml`](../ops/AviationPipelineRun.xml) and launcher scripts [`ops/run_pipeline.bat`](../ops/run_pipeline.bat) and [`ops/run_monitor.bat`](../ops/run_monitor.bat). To register or recreate the schedule on a Windows host:
  1. Adjust the repository path and Python executable path in `ops/run_pipeline.bat`, `ops/run_monitor.bat`, and `ops/AviationPipelineRun.xml` if installing on a different machine.
  2. Import the task via **Task Scheduler → Import Task...** (selecting `ops/AviationPipelineRun.xml`) or register it from PowerShell/CMD:
     ```powershell
     schtasks /Create /TN "AviationPipelineRun" /XML ops\AviationPipelineRun.xml
     ```
  3. Confirm the task settings: daily trigger (initially configured as 6-hourly `PT6H` on Nov 22 to verify missed-run recovery, then adjusted to daily on Nov 23), **Run whether user is logged on or not** (`LogonType: Password`), **Run task as soon as possible after a scheduled start is missed** (`StartWhenAvailable: true`), **Start in** (`WorkingDirectory`) pointing to the repository root, and **If the task is already running** set to **Do not start a new instance** (`IgnoreNew`).
  4. Register [`ops/run_monitor.bat`](../ops/run_monitor.bat) as a separate scheduled task (`AviationPipelineMonitor`) running 5–13 minutes after each pipeline trigger so `src/monitor.py` acts as an independent dead-man's switch if the pipeline fails to launch.

- **Run by hand (full pipeline; verified M5 4-step output below, extended to 7 steps in M6–M7):**
  ```bash
  python src/run_pipeline.py
  ```
  Verified full run output (`run_id=9c1080ed`, M5 baseline):
  ```text
  === PIPELINE RUN START | run_id=9c1080ed | run_time=2026-11-22T16:27:44Z | skip_ingest=False ===

  --- Running src/ingest.py (timeout=120s) ---
  run_time:        2026-11-22T16:27:44Z
  opensky:         11088 states -> 20261122T162744Z.json
  openmeteo:       192 hourly rows (past_days=1) -> 20261122T162744Z.json
  STATUS: COMPLETE

  --- Running src/load.py (timeout=180s) ---
  run_time:           2026-11-22T16:27:44Z
  files read:         9 raw files
  aircrafts:          1904 new this run
  locations:          0 new this run
  flight states:      51263 total (+10998 net new)
  weather readings:   504 total (+0 net new)
  rows_added:         10998
  values cleaned:     0
  quarantined:        290 records
  elapsed_sec:        0.66s
  foreign_key_check:  OK
  STATUS: COMPLETE

  --- Running src/clean.py (timeout=180s) ---
  run_time: 2026-11-22T16:27:44Z (elapsed: 0.88s)
  aircraft_clean: 20,029 rows (raw: 20,029)
    identity         -> ok: 20024  aliased_bit_error: 2  aliased_duplicate_callsign: 2  aliased_re_registered: 1
    callsign         -> ok: 19574  missing_not_reported: 441  invalid_sentinel: 14
    origin_country   -> ok: 19456  encoding_fixed: 1  standardised_name: 572

  flight_state_clean: 51,263 rows (raw: 51,263)
    longitude        -> ok: 51263
    latitude         -> ok: 51263
    baro_altitude    -> ok: 45507  missing_on_ground: 4715  missing_sensor_drop: 42  invalid_negative_airborne: 114  invalid_negative_ground: 2  invalid_ceiling: 8  cross_field_ground_alt: 17  unusual_high: 858
    velocity         -> ok: 50663  missing_not_reported: 6  invalid_supersonic: 14  cross_field_ground_fast: 9  cross_field_air_stationary: 65  unusual_high: 506
    on_ground        -> ok: 51263

  weather_reading_clean: 504 rows (raw: 504)
    temperature_2m   -> ok: 490  unusual_low: 14
    wind_speed_10m   -> ok: 504
    precipitation    -> ok: 504

  mappings: country_mapping 11 rows (matched 11 of 11; unmatched: none)
            aircraft_identity 5 rows (matched 5 of 5; unmatched: none)
  STATUS: COMPLETE

  --- Running src/validate.py (timeout=60s) ---
  === M5 DATA QUALITY VALIDATION (run_time: 2026-11-22T16:27:44Z) ===
  PASS  Cleaned table row counts equal raw tables (ac=20029, fs=51263, wr=504)
  PASS  No impossible values survive in cleaned columns
  PASS  foreign_key_check is OK
  PASS  Airborne missing altitude share is 0.35% (<= 5% threshold; 160/46290)
  PASS  Freshness from run_time (2026-11-22T16:27:44Z) within 36h (fs=2026-11-22T16:27:34Z, wr=2026-11-22T16:27:44Z)
  PASS  Volume check: latest batch=11,030 vs median=10,648 (5 batches)
  PASS  No 'fast on ground' cross-field contradictions survived

  VALIDATION SUCCESS: Pipeline is healthy.

  PIPELINE SUCCEEDED: run_id=9c1080ed completed all 4 steps (run_time=2026-11-22T16:27:44Z).
  ```

- **Rebuild / backfill from landed raw data (offline):**
  ```bash
  python src/run_pipeline.py --skip-ingest --run-time 2026-10-01T12:00:00Z
  ```
  Rebuilds `data/aviation.db` offline from all landed JSON files in `data/raw/` without network calls (and, since M6–M7, rebuilds the serving layer, training table, model, and model card). Because `load.py` and downstream build steps perform full atomic rebuilds with guarded upserts, backfilling after a cleaning-rule fix requires only `--skip-ingest` and produces identical tables on repeated runs with the same `--run-time`. Verified M5 offline rebuild output (`run_id=ea8caf91`):
  ```text
  === PIPELINE RUN START | run_id=ea8caf91 | run_time=2026-10-01T12:00:00Z | skip_ingest=True ===

  --- Running src/load.py (timeout=180s) ---
  run_time:           2026-10-01T12:00:00Z
  files read:         7 raw files
  aircrafts:          18125 new this run
  locations:          1 new this run
  flight states:      40265 total (+40265 net new)
  weather readings:   504 total (+504 net new)
  rows_added:         40769
  values cleaned:     0
  quarantined:        232 records
  elapsed_sec:        0.50s
  foreign_key_check:  OK
  STATUS: COMPLETE

  --- Running src/clean.py (timeout=180s) ---
  run_time: 2026-10-01T12:00:00Z (elapsed: 0.67s)
  aircraft_clean: 18,125 rows (raw: 18,125)
    identity         -> ok: 18120  aliased_bit_error: 2  aliased_duplicate_callsign: 2  aliased_re_registered: 1
    callsign         -> ok: 17736  missing_not_reported: 380  invalid_sentinel: 9
    origin_country   -> ok: 17604  encoding_fixed: 1  standardised_name: 520

  flight_state_clean: 40,265 rows (raw: 40,265)
    longitude        -> ok: 40265
    latitude         -> ok: 40265
    baro_altitude    -> ok: 35773  missing_on_ground: 3694  missing_sensor_drop: 31  invalid_negative_airborne: 97  invalid_negative_ground: 1  invalid_ceiling: 8  cross_field_ground_alt: 12  unusual_high: 649
    velocity         -> ok: 39820  missing_not_reported: 4  invalid_supersonic: 10  cross_field_ground_fast: 9  cross_field_air_stationary: 42  unusual_high: 380
    on_ground        -> ok: 40265

  weather_reading_clean: 504 rows (raw: 504)
    temperature_2m   -> ok: 490  unusual_low: 14
    wind_speed_10m   -> ok: 504
    precipitation    -> ok: 504

  mappings: country_mapping 11 rows (matched 11 of 11; unmatched: none)
            aircraft_identity 5 rows (matched 5 of 5; unmatched: none)
  STATUS: COMPLETE

  --- Running src/validate.py (timeout=60s) ---
  === M5 DATA QUALITY VALIDATION (run_time: 2026-10-01T12:00:00Z) ===
  PASS  Cleaned table row counts equal raw tables (ac=18125, fs=40265, wr=504)
  PASS  No impossible values survive in cleaned columns
  PASS  foreign_key_check is OK
  PASS  Airborne missing altitude share is 0.36% (<= 5% threshold; 132/36366)
  PASS  Freshness from run_time (2026-10-01T12:00:00Z) within 36h (fs=2026-11-22T16:10:25Z, wr=2026-11-22T16:10:27Z)
  PASS  Volume check: latest batch=10,944 vs median=10,551 (4 batches)
  PASS  No 'fast on ground' cross-field contradictions survived

  VALIDATION SUCCESS: Pipeline is healthy.

  PIPELINE SUCCEEDED: run_id=ea8caf91 completed all 3 steps (run_time=2026-10-01T12:00:00Z).
  ```

- **External health check (read-only monitor):**
  ```bash
  python src/monitor.py
  ```
  Accepts optional `--now <ISO-8601-UTC>`, `--db`, and `--log-db`; opens `data/pipeline_log.db` and `data/aviation.db` read-only via `mode=ro`.

- **Exit codes:** `0` success (all executed steps succeeded / all 4 `monitor.py` checks `PASS`) · `1` step failure or `ALARM` (HTTP 401/403 or exhausted retries in `ingest.py`, atomic rollback in `load.py`/`clean.py`/`build_serving.py`/`build_training.py`, `STOP` check in `validate.py`, training failure in `train_model.py`, or any `ALARM` in `monitor.py`; downstream steps do not run) · `75` already running (`data/pipeline.lock` already exists via `os.O_CREAT | os.O_EXCL`, zero steps run) · `124` timeout (step exceeded `STEP_TIMEOUTS`: `ingest.py` `120s`, `load.py` `180s`, `clean.py` `180s`, `build_serving.py` `180s`, `build_training.py` `120s`, `validate.py` `60s`, `train_model.py` `360s`, or `PIPELINE_STEP_TIMEOUT_SEC` override).

- **Logs & state:**
  - Structured per-step run log: `data/pipeline_log.db` (table `pipeline_run`: `run_id`, `run_time`, `step`, `started_at`, `finished_at`, `exit_code`, `detail`; gitignored and submitted separately).
  - Lock file: `data/pipeline.lock` (created atomically on startup, removed in `finally:`, gitignored).
  - Scheduled console output: `logs/pipeline.log` (via `ops/run_pipeline.bat`) and `logs/monitor.log` (via `ops/run_monitor.bat`), both gitignored.
  - Schedule files: `ops/AviationPipelineRun.xml`, `ops/run_pipeline.bat`, `ops/run_monitor.bat`.

### M6–M7 Pipeline Extensions

Following M6 (serving layer) and M7 (modelling), the daily pipeline executes **7 steps** in sequence (`6` steps under `--skip-ingest`), logging every executed step to `data/pipeline_log.db`:

```text
src/ingest.py (120s) → src/load.py (180s) → src/clean.py (180s) → src/build_serving.py (180s) → src/build_training.py (120s) → src/validate.py (60s) → src/train_model.py (360s)
```

- **Step 4 — `src/build_serving.py` (`timeout=180s`):** Rebuilds the M6 star schema (`dim_date`, `dim_location`, `dim_aircraft`, `fact_flight_obs`, `fact_weather_day`) atomically from `*_clean` tables and raw OpenSky snapshots (`5.62s` on `275,476` flight states and `960` weather readings in `run_id=a67aadd6`). Full design and measurements are in [`docs/design.md`](design.md).
- **Step 5 — `src/build_training.py` (`timeout=120s`):** Rebuilds `training_flight_velocity` (`245,470` trusted airborne rows across `59,094` unique aircraft) atomically from the M6 serving layer with point-in-time feature timestamps (`0.50s` in `run_id=a67aadd6`).
- **Step 6 — `src/validate.py` (`timeout=60s`):** Extended with M6 serving-layer `STOP` checks (reconciliation, uniqueness, dimension integrity, SCD Type 2 current-version check, additive agreement) and M7 training-table `STOP` checks (valid units, as-of / SCD2 interval validity, uniqueness).
- **Step 7 — `src/train_model.py` (`timeout=360s`):** Receives the runner's `run_id` via `--run-id`, fits baselines and candidate models on training `aircraft_key` groups only, evaluates once on the held-out test set, and writes `models/velocity_model.joblib` and `models/velocity_model.json` (`136.31s` / ~2.3 min in `run_id=a67aadd6`, `built_from_run_id: a67aadd6`). Full evaluation details are in [`docs/model_report.md`](model_report.md).
- **Model retraining schedule & rationale:** `src/train_model.py` runs **inside every daily pipeline run** rather than on a separate schedule. Because the pipeline runs once per day, `training_flight_velocity` changes only once daily, and retraining completes in ~2.3 minutes (comfortably within the `360s` timeout). Executing it as the final step after `src/validate.py` avoids wasted sub-daily retrains while keeping `models/velocity_model.json` synchronised with the latest validated database via `built_from_run_id`.

---

## 4. Evidence

### The schedule
- **Host machine:** Muhammet Ali Öztürk's Windows laptop (`DESKTOP-IU6TDC9\Ali`, working directory `C:\Users\Ali\Desktop\Aviation_Delays_Weather_Modeling`, Python 3.14).
- **Interval:** Initially scheduled **6-hourly (`PT6H`)** starting `2026-11-22T20:07:00` TRT (with `14.0h` monitor thresholds) to capture Drill 5 missed-run recovery, then adjusted on `2026-11-23` to **Daily** (`20:07 TRT`, updated to `18:35 TRT` on `2026-11-29`) with `Run task as soon as possible after a scheduled start is missed` (`StartWhenAvailable: true`) and `src/monitor.py` thresholds updated to `gaps > 48.0h` and `freshness / last_success > 36.0h`. A separate `AviationPipelineMonitor` task runs 5–13 minutes later as a dead-man's switch.
- **Committed ops files:** [`ops/AviationPipelineRun.xml`](../ops/AviationPipelineRun.xml), [`ops/run_pipeline.bat`](../ops/run_pipeline.bat), and [`ops/run_monitor.bat`](../ops/run_monitor.bat).

### The run log
Query executed against `data/pipeline_log.db` on `2026-11-29`:

```sql
SELECT
    substr(run_time, 1, 10) AS day,
    COUNT(DISTINCT run_id) AS runs,
    SUM(CASE WHEN exit_code = 0 THEN 1 ELSE 0 END) AS ok_steps,
    SUM(CASE WHEN exit_code != 0 THEN 1 ELSE 0 END) AS failed_steps
FROM pipeline_run
GROUP BY day
ORDER BY day;
```

Output:

```text
('2026-10-01', 1, 3, 0)   -- --skip-ingest reproducibility test (run_id=ea8caf91)
('2026-11-22', 8, 20, 3)  -- initial live runs + Drills 1-4 & 6 + first scheduled 20:07 TRT run
('2026-11-23', 4, 4, 3)   -- Drill 5 missed-run recovery + real ingest.py bug fixed same day
('2026-11-24', 1, 4, 0)   -- scheduled daily run
('2026-11-25', 1, 4, 0)   -- scheduled daily run
('2026-11-26', 1, 4, 0)   -- scheduled daily run
('2026-11-28', 1, 4, 0)   -- scheduled daily run (healed natural Nov 27 laptop-off day)
('2026-11-29', 1, 4, 0)   -- scheduled daily run (18:35 TRT / 15:35:02Z)
```

- **Summary:** `18` total runs (`47` succeeded steps, `6` failed steps) covering **7 active scheduled days** from `2026-11-22` through `2026-11-29T15:35:02Z` (spanning 8 calendar days) plus `1` historical offline `--skip-ingest` test (`2026-10-01`).
- **Failures recorded (`6` total):**
  - `src/ingest.py` (`exit_code=1`, 1× on Nov 22): Drill 1 credential failure (`run_id=f74eac77`, HTTP 401).
  - `src/clean.py` (`exit_code=1`, 1× on Nov 22): Drill 2 intentional step failure (`run_id=75518986`).
  - `src/ingest.py` (`exit_code=124`, 1× on Nov 22): Drill 3 timeout after `3.0s` (`run_id=16b6af25`).
  - `src/ingest.py` (`exit_code=1`, 3× on Nov 23): Genuine `NameError` typo (`len(stats)` instead of `len(states)`) introduced while editing the Drill 1 hook (`run_id=8d695476`, `056848b9`, `20c00b7e`). The runner halted immediately at `src/ingest.py` without touching `data/aviation.db`; the bug was fixed and recovered cleanly in `run_id=09de1b78`.

### Missed runs
- **What we did:** After the `2026-11-22T20:29:43Z` run, the laptop was powered off overnight through the afternoon of `2026-11-23`, deliberately missing three consecutive 6-hour scheduled triggers (`02:07`, `08:07`, and `14:07` TRT — a `20.6h` outage exceeding the then-configured `14.0h` threshold).
- **The `ALARM` before recovery (`python src/monitor.py`):**
  ```text
  ALARM last_success   last full success 20.6h ago (2026-11-22T20:29:43Z) > 14.0h limit
  ALARM gaps           1 gap(s) > 14.0h in last 7d (latest: 20.3h between 2026-11-22T20:46:28Z and 2026-11-23T17:05:03Z)
  PASS  completeness   48/48 expected hours present (2026-11-21T18:00:00Z .. 2026-11-23T17:00:00Z)
  ALARM freshness      stale relative to cutoff 2026-11-23T03:05:52Z: flight_state latest=2026-11-22T20:29:53Z; weather_reading stale: loc=1(2026-11-22T20:29:43Z)
  ```
- **Completeness and freshness before and after recovery:**
  Before the recovery run, `weather_reading_clean` held `504` hourly rows last refreshed on `2026-11-22T20:29:43Z` (`48/48` calendar hours existed from the prior 7-day forecast horizon, but both feeds were stale relative to `--now`):
  ```text
  BEFORE_MAX_RETRIEVED: ('2026-11-22T20:29:43Z', 504)
  ```
  The recovery run (`python src/run_pipeline.py`, `run_id=09de1b78`, `run_time=2026-11-23T17:24:12Z`) fetched `11,879` live OpenSky states and `192` Open-Meteo hourly rows (`past_days=1` overlap), loaded `20` raw files (`+45,543` net new flight states, `+24` net new weather hours, `elapsed_sec: 2.05s`), rebuilt all cleaned tables (`2.15s`), and passed all `7` `validate.py` checks (`VALIDATION SUCCESS: Pipeline is healthy.`).

  After recovery, `weather_reading_clean` expanded to `528` rows with updated `retrieved_at` across the overlapping 24-hour window, and `monitor.py` returned `PASS` on `last_success`, `completeness`, and `freshness` while retaining `ALARM` on the historical `20.3h` gap inside the 7-day lookback window (confirming `gaps` raises `ALARM` with `Exit code: 1`):
  ```text
  AFTER_MAX_RETRIEVED: ('2026-11-23T17:24:12Z', 528)
  ```
  ```text
  PASS  last_success   last full success 0.0h ago (2026-11-23T17:24:12Z)
  ALARM gaps           1 gap(s) > 14.0h in last 7d (latest: 20.3h between 2026-11-22T20:46:28Z and 2026-11-23T17:05:03Z)
  PASS  completeness   48/48 expected hours present (2026-11-21T18:00:00Z .. 2026-11-23T17:00:00Z)
  PASS  freshness      both feeds fresh within 14.0h (fs=2026-11-23T17:24:11Z, wr=2026-11-23T17:24:12Z)
  Exit code: 1
  ```
- **Natural second recovery (`2026-11-27` → `2026-11-28`):** On `2026-11-27` the laptop remained powered off for the day; the scheduled `2026-11-28` run automatically healed the missed Open-Meteo hours via `past_days = gap_days + 1`, maintaining `completeness` at `48/48 PASS` and staying within the `48.0h` gap limit.

### Drills
All drill hooks (`PIPELINE_DRILL_BAD_CRED`, `PIPELINE_DRILL_FAIL_STEP`, `PIPELINE_DRILL_SLEEP_SEC`, `PIPELINE_STEP_TIMEOUT_SEC`) are disabled by default and left unset in the tagged commit. Each failure mode was verified individually, and its outcome was confirmed in `data/pipeline_log.db`:

1. **Credential failure (`PIPELINE_DRILL_BAD_CRED=1`):** Executed `python src/run_pipeline.py` with `PIPELINE_DRILL_BAD_CRED=1` (`run_id=f74eac77`, `run_time=2026-11-22T20:46:28Z`). `src/ingest.py` immediately aborted on `HTTP 401` (`ERROR [OpenSky]: Kimlik doğrulama başarısız (HTTP 401).`), and the runner halted with `PIPELINE FAILED: run_id=f74eac77 stopped at src/ingest.py with exit code 1.` (shell `Exit code: 1`). Downstream steps (`load.py`, `clean.py`, `validate.py`) did not run, leaving only the single failed `src/ingest.py` row for `f74eac77` in `pipeline_run`.

2. **A step that fails (`PIPELINE_DRILL_FAIL_STEP=clean`):** Executed `python src/run_pipeline.py --skip-ingest` with `PIPELINE_DRILL_FAIL_STEP=clean` (`run_id=75518986`, `run_time=2026-11-22T20:26:59Z`). `src/load.py` completed cleanly (`exit_code=0`, `13 raw files`, `rows_added: 0`, `0.87s`), after which `src/clean.py` triggered the intentional fault (`ERROR [clean.py]: Kasıtlı Failure Drill tetiklendi (PIPELINE_DRILL_FAIL_STEP=clean).`) and exited `1`. The runner stopped immediately (`PIPELINE FAILED: run_id=75518986 stopped at src/clean.py with exit code 1.`, shell `Exit code: 1`), `src/validate.py` did not run, `data/aviation.db` remained unchanged, and `pipeline_run` recorded exactly two rows (`src/load.py` `exit_code=0`, `src/clean.py` `exit_code=1`).

3. **A step that hangs (`PIPELINE_DRILL_SLEEP_SEC=10`, `PIPELINE_STEP_TIMEOUT_SEC=3`):** Executed `python src/run_pipeline.py` with a 10-second artificial sleep and a 3-second timeout (`run_id=16b6af25`, `run_time=2026-11-22T20:28:10Z`). The runner terminated `src/ingest.py` after `3.0s` (`ERROR [src/ingest.py]: TIMEOUT after 3.0s`), printed `PIPELINE FAILED: run_id=16b6af25 stopped at src/ingest.py with exit code 124 (timeout).` (shell `Exit code: 124`), skipped all downstream steps, and logged `('16b6af25', '2026-11-22T20:28:10Z', 'src/ingest.py', 124, 'TIMEOUT after 3.0s')` in `pipeline_run`.

4. **Two runs at once:** In Terminal 1, launched `python src/run_pipeline.py` with `PIPELINE_DRILL_SLEEP_SEC=15` (`run_id=8f4cce4e`, `run_time=2026-11-22T20:29:43Z`), holding `data/pipeline.lock`. While Terminal 1 was active, Terminal 2 ran `python src/run_pipeline.py` and exited immediately with `PIPELINE ALREADY RUNNING: Lock file exists at C:\Users\Ali\Desktop\Aviation_Delays_Weather_Modeling\data\pipeline.lock. Exiting with code 75.` (shell `Exit code: 75`), executing zero steps and writing zero rows to `pipeline_run`. Terminal 1 subsequently completed all 4 steps cleanly (`11,536` OpenSky states, `192` Open-Meteo rows, `+11,383` net new flight states, `exit_code=0`).

5. **Missed runs:** Deliberately skipped 3 consecutive 6-hour scheduled triggers (~`20.6h` outage between `2026-11-22T20:29:43Z` and `2026-11-23T17:05:03Z`; detailed in *Missed runs* above). `src/monitor.py` raised `ALARM` on `last_success` (`20.6h > 14.0h`), `gaps` (`20.3h > 14.0h`), and `freshness`. Subsequent recovery run `run_id=09de1b78` (`2026-11-23T17:24:12Z`) healed Open-Meteo via `past_days=1` (`weather_reading_clean` updated from `504` rows at `2026-11-22T20:29:43Z` to `528` rows at `2026-11-23T17:24:12Z`, `48/48` hours complete) and resumed live OpenSky snapshots (`11,879` states), restoring `PASS` on `last_success` and `freshness` while retaining the `gaps` `ALARM` (`Exit code: 1`) across the 7-day audit window.

6. **An old file re-loaded:** Queried the newest `weather_reading` record in `data/aviation.db`, re-ran an offline full reload across all `15` landed raw files starting from `20261001T103303Z.json` via `python src/run_pipeline.py --skip-ingest` (`run_id=ffa96158`, `run_time=2026-11-22T20:32:55Z`, `rows_added: 0`, `1.00s`), and re-queried the same record:
   ```text
   BEFORE: ('2026-11-21T00:00:00Z', 14.4, '2026-11-22T20:29:43Z')
   AFTER:  ('2026-11-21T00:00:00Z', 14.4, '2026-11-22T20:29:43Z')
   ```
   The guarded `UPSERT` (`WHERE excluded.retrieved_at > weather_reading.retrieved_at`) preserved the newer retrieval without overwriting it.

#### `pipeline_log.db` Verification for Drills
Excerpt from `SELECT run_id, run_time, step, exit_code, detail FROM pipeline_run ORDER BY started_at DESC LIMIT 12` (captured at `2026-11-22T20:32:55Z`, directly prior to Drill 1 `f74eac77` at `20:46:28Z`, which is logged in the Nov 22 failure breakdown above):

```text
('ffa96158', '2026-11-22T20:32:55Z', 'src/validate.py', 0, 'VALIDATION SUCCESS: Pipeline is healthy.')
('ffa96158', '2026-11-22T20:32:55Z', 'src/clean.py', 0, 'STATUS: COMPLETE')
('ffa96158', '2026-11-22T20:32:55Z', 'src/load.py', 0, 'rows_added:         0 | elapsed_sec:        1.00s')
('8f4cce4e', '2026-11-22T20:29:43Z', 'src/validate.py', 0, 'VALIDATION SUCCESS: Pipeline is healthy.')
('8f4cce4e', '2026-11-22T20:29:43Z', 'src/clean.py', 0, 'STATUS: COMPLETE')
('8f4cce4e', '2026-11-22T20:29:43Z', 'src/load.py', 0, 'rows_added:         11383 | elapsed_sec:        1.10s')
('8f4cce4e', '2026-11-22T20:29:43Z', 'src/ingest.py', 0, 'opensky:         11536 states -> 20261122T202943Z.json | openmeteo:       192 hourly rows (past_days=1) -> 20261122T202943Z.json')
('16b6af25', '2026-11-22T20:28:10Z', 'src/ingest.py', 124, 'TIMEOUT after 3.0s')
('75518986', '2026-11-22T20:26:59Z', 'src/clean.py', 1, 'ERROR [clean.py]: Kasıtlı Failure Drill tetiklendi (PIPELINE_DRILL_FAIL_STEP=clean).')
('75518986', '2026-11-22T20:26:59Z', 'src/load.py', 0, 'rows_added:         0 | elapsed_sec:        0.87s')
```

#### `monitor.py` `ALARM` Verification
To verify that every check in `src/monitor.py` fails loudly and exits non-zero when breached, we ran it with a future clock (`python src/monitor.py --now 2026-12-01T12:00:00Z`), triggering `ALARM` on `last_success`, `completeness`, and `freshness` with `Exit code: 1` (`gaps` `ALARM` was verified during Drill 5 / Missed runs above):

```text
ALARM last_success   last full success 207.5h ago (2026-11-22T20:29:43Z) > 14.0h limit
PASS  gaps           no gaps > 14.0h in last 7 days
ALARM completeness   48/48 expected hours missing in weather_reading_clean (e.g. 2026-11-29T13:00:00Z, 2026-11-29T14:00:00Z, 2026-11-29T15:00:00Z)
ALARM freshness      stale relative to cutoff 2026-11-30T22:00:00Z: flight_state latest=2026-11-22T20:29:53Z; weather_reading stale: loc=1(2026-11-22T20:29:43Z)
Exit code: 1
```

### `monitor.py` on the day we tagged
Executed on `2026-11-29` immediately after the `18:35 TRT` (`15:35:02Z`) scheduled run:

```text
PASS  last_success   last full success 0.0h ago (2026-11-29T15:35:02Z)
PASS  gaps           no gaps > 48.0h in last 7 days
PASS  completeness   48/48 expected hours present (2026-11-27T16:00:00Z .. 2026-11-29T15:00:00Z)
PASS  freshness      both feeds fresh within 36.0h (fs=2026-11-29T15:34:55Z, wr=2026-11-29T15:35:02Z)
Exit code: 0
```

---

## 5. What can still go wrong
- **Permanent loss of OpenSky snapshots during outages:** Because OpenSky `/states/all` has `0h` historical memory, any power loss, laptop sleep, or internet outage spanning a scheduled trigger permanently loses that timestamp's global flight states, even though `monitor.py` returns `PASS` once the next run succeeds.
- **Both tasks failing together on a single host:** Because `AviationPipelineRun` (`ops/run_pipeline.bat`) and `AviationPipelineMonitor` (`ops/run_monitor.bat`) both run on the same personal laptop (`DESKTOP-IU6TDC9`), a multi-day power-off or Windows Update halt silences both the pipeline and the monitor until a team member boots and inspects the machine (a true external dead-man's switch requires a second host or remote alert webhook).
- **Silent upstream semantic drift or partial geographic outage:** If OpenSky changes units or drops all North American receivers while returning >1,000 valid-looking European states within our physical bounds, batch volume stays within `0.10x–10.0x` and both `validate.py` and `monitor.py` will still report `PASS`.
- **Outages exceeding Open-Meteo's 7-day automated lookback:** If the host stays offline for more than `OPENMETEO_MAX_PAST_DAYS = 7` days, automated recovery heals only the trailing 7 days and older weather hours remain missing unless manually backfilled.
- **Disk exhaustion, database corruption outside a transaction, clock skew, and full-reload scaling:** Neither `run_pipeline.py` nor `monitor.py` checks free disk space or runs `PRAGMA integrity_check` before loading. Significant host UTC clock drift could skew scheduled `--run-time` freshness and `past_days` windows, and while full reload currently completes in `4.24s` for `46` raw files (up from `~1.0–2.1s` for `20+` raw files at M5), multi-year accumulation will eventually require migrating to a transactional file-manifest loader before approaching the `180s` step timeout (`exit_code = 124`).