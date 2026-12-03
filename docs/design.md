# Serving Layer Design — Aviation Delays & Weather Modeling

## 1. The questions

| # | Question | Asked how often, by whom | Rules the core query repeats |
| :--- | :--- | :--- | :--- |
| **Q1** | What are the daily airborne flight volume, active aircraft count, mean cruise altitude, and mean velocity by Turkey local day and calendar type (working day, weekend, public holiday)? | Every dashboard load (operations analyst) | Quality filter (`on_ground = 0`, trusted flags), clock (`UTC → Europe/Istanbul` +3h), calendar (`is_weekend`, `is_holiday`, `is_working_day`) |
| **Q2** | For Istanbul Airport (LTFM), what are the daily mean temperature, max wind speed, total precipitation, and whether the day met the 18-hour coverage threshold? | Daily report & dashboard | Quality filter (trusted weather flags), clock (`UTC → Europe/Istanbul`), coverage (`>= 18` trusted hours as flag), additive parts (`sum`/`count`) |
| **Q3** | How do airborne traffic volume, mean cruise altitude, and mean velocity vary across aircraft registration countries (top 15)? | Weekly fleet report (aviation analyst) | Country standardisation (`origin_country`), quality filter (trusted altitude/velocity flags), airborne filter |
| **Q4** | Which countries have aircraft whose callsigns changed across snapshots, and how many historical versions vs. current active aircraft exist? | Weekly data-quality & fleet audit | Aircraft identity resolution (`aircraft_identity`), SCD Type 2 callsign history (`valid_from <= t < valid_to`, `is_current`) |
| **Q5** | *(M7 modelling input)* How do daily Istanbul weather conditions (mean temperature, max wind, precipitation) relate to daily airborne velocity and altitude on valid weather days? | Every M7 model training run (data scientist) | Conformed local calendar join (`dim_date`), coverage filter (`is_valid_day = 1`), quality filters on both feeds, additive daily means |

### Core queries (before serving layer)

- **Q1 (core):**
  ```sql
  SELECT date(observed_at, '+3 hours') AS local_date,
         COUNT(*) AS airborne_obs,
         COUNT(DISTINCT aircraft_key) AS active_aircraft,
         ROUND(AVG(CASE WHEN baro_altitude IS NOT NULL AND baro_altitude_flag IN ('ok','unusual_high') THEN baro_altitude END), 1) AS mean_alt_m,
         ROUND(AVG(CASE WHEN velocity IS NOT NULL AND velocity_flag IN ('ok','unusual_high') THEN velocity END), 1) AS mean_vel_ms
  FROM flight_state_clean
  WHERE on_ground = 0
  GROUP BY local_date
  ORDER BY local_date;
  -- Note: core cannot classify Turkish public holidays or working days without dim_date.
  ```

- **Q2 (core):**
  ```sql
  SELECT date(observed_at, '+3 hours') AS local_date,
         ROUND(AVG(CASE WHEN temperature_2m_flag IN ('ok','unusual_low') THEN temperature_2m END), 2) AS mean_temp_c,
         ROUND(MAX(CASE WHEN wind_speed_10m_flag IN ('ok','unusual_high') THEN wind_speed_10m END), 2) AS max_wind_kmh,
         ROUND(SUM(CASE WHEN precipitation_flag IN ('ok','unusual_high') THEN precipitation END), 2) AS total_precip_mm,
         SUM(CASE WHEN temperature_2m_flag IN ('ok','unusual_low') AND wind_speed_10m_flag IN ('ok','unusual_high') THEN 1 ELSE 0 END) AS trusted_hours
  FROM weather_reading_clean
  GROUP BY location_key, local_date
  ORDER BY local_date;
  ```

- **Q3 (core):**
  ```sql
  SELECT COALESCE(ac.origin_country, 'Unknown') AS origin_country,
         COUNT(*) AS airborne_obs,
         ROUND(AVG(CASE WHEN fs.baro_altitude IS NOT NULL AND fs.baro_altitude_flag IN ('ok','unusual_high') THEN fs.baro_altitude END), 1) AS mean_alt_m,
         ROUND(AVG(CASE WHEN fs.velocity IS NOT NULL AND fs.velocity_flag IN ('ok','unusual_high') THEN fs.velocity END), 1) AS mean_vel_ms
  FROM flight_state_clean fs
  JOIN aircraft_clean ac ON ac.aircraft_key = fs.aircraft_key
  WHERE fs.on_ground = 0
  GROUP BY origin_country
  ORDER BY airborne_obs DESC
  LIMIT 15;
  ```

- **Q4 (core):** Cannot be answered from `aircraft_clean` alone because M2/M3 overwrote `callsign` with Type 1 semantics; requires re-scanning all raw OpenSky JSON snapshots.

- **Q5 (core):**
  ```sql
  WITH daily_weather AS (
      SELECT date(observed_at, '+3 hours') AS local_date,
             ROUND(AVG(CASE WHEN temperature_2m_flag IN ('ok','unusual_low') THEN temperature_2m END), 2) AS mean_temp_c,
             ROUND(MAX(CASE WHEN wind_speed_10m_flag IN ('ok','unusual_high') THEN wind_speed_10m END), 2) AS max_wind_kmh,
             ROUND(SUM(CASE WHEN precipitation_flag IN ('ok','unusual_high') THEN precipitation END), 2) AS total_precip_mm
      FROM weather_reading_clean
      GROUP BY location_key, local_date
      HAVING SUM(CASE WHEN temperature_2m_flag IN ('ok','unusual_low')
                       AND wind_speed_10m_flag IN ('ok','unusual_high') THEN 1 ELSE 0 END) >= 18
  ),
  daily_flights AS (
      SELECT date(observed_at, '+3 hours') AS local_date,
             COUNT(*) AS airborne_obs,
             ROUND(AVG(CASE WHEN baro_altitude IS NOT NULL AND baro_altitude_flag IN ('ok','unusual_high') THEN baro_altitude END), 1) AS mean_alt_m,
             ROUND(AVG(CASE WHEN velocity IS NOT NULL AND velocity_flag IN ('ok','unusual_high') THEN velocity END), 1) AS mean_vel_ms
      FROM flight_state_clean
      WHERE on_ground = 0
      GROUP BY local_date
  )
  SELECT w.local_date, w.mean_temp_c, w.max_wind_kmh, w.total_precip_mm,
         f.airborne_obs, f.mean_alt_m, f.mean_vel_ms
  FROM daily_weather w
  JOIN daily_flights f ON f.local_date = w.local_date
  ORDER BY w.local_date;
  -- Note: core cannot filter by Turkish holidays or working days without dim_date.
  ```

---

## 2. The design

```text
                    ┌──────────────────────┐
                    │       dim_date       │ (Conformed Dimension)
                    │  date_key (PK)       │ YYYYMMDD (Europe/Istanbul)
                    │  local_date, season  │ is_weekend, is_holiday,
                    │  is_working_day...   │ holiday_name
                    └──────────┬───────────┘
                               │
              ┌────────────────┴────────────────┐
              │                                 │
              ▼                                 ▼
┌───────────────────────────┐     ┌───────────────────────────────┐
│     fact_flight_obs       │     │       fact_weather_day        │
│  flight_obs_key (PK)      │     │  (location_key, date_key) PK  │
│  aircraft_version_key (FK)│     │  temp_sum, temp_count, mean   │
│  date_key (FK)            │     │  wind_sum, wind_count, mean   │
│  observed_at, local_hour  │     │  wind_max, precip_sum/count   │
│  is_airborne              │     │  trusted_hours, total_hours   │
│  baro_altitude, velocity  │     │  is_valid_day (>=18h flag)    │
│  is_trusted_altitude      │     └──────────────┬────────────────┘
│  is_trusted_velocity      │                    │
└─────────────┬─────────────┘                    ▼
              │                    ┌──────────────────────────────┐
              ▼                    │         dim_location         │
┌───────────────────────────┐      │  location_key (PK)           │
│       dim_aircraft        │      │  station_name, lat, lon, tz  │
│  aircraft_version_key (PK)│      └──────────────────────────────┘
│  aircraft_key (durable)   │
│  icao24, canonical_icao24 │
│  origin_country_clean (T1)│
│  callsign_version (T2)    │
│  valid_from, valid_to     │
│  is_current (partial UQ)  │
└───────────────────────────┘
```

| Table | Grain (one sentence) | Built from | Rebuilt |
| :--- | :--- | :--- | :--- |
| `dim_date` | One row per local calendar day (`Europe/Istanbul`, permanent UTC+3) across the dataset's full date range. | `flight_state_clean`, `weather_reading_clean`, 2026 Turkey holiday list | Full rebuild in one transaction (`build_serving.py`) |
| `dim_location` | One row per weather monitoring station (normalised 0.25° grid cell). | `location` | Full rebuild in one transaction |
| `dim_aircraft` | One row per aircraft (`aircraft_key`) per callsign validity interval `[valid_from, valid_to)` in UTC. | `aircraft_clean`, `aircraft_identity`, raw OpenSky snapshots | Full rebuild in one transaction |
| `fact_flight_obs` | One row per cleaned flight state observation (1-to-1 with `flight_state_clean`). | `flight_state_clean`, `dim_aircraft`, `dim_date` | Full rebuild in one transaction |
| `fact_weather_day` | One row per weather location per local calendar day (`Europe/Istanbul`, UTC+3). | `weather_reading_clean`, `dim_location`, `dim_date` | Full rebuild in one transaction |

### Fact additivity classification

| Column | Table | Additive / semi-additive / non-additive | Stored with |
| :--- | :--- | :--- | :--- |
| `baro_altitude` | `fact_flight_obs` | Non-additive (instantaneous measurement) | `is_trusted_altitude`, `is_airborne` |
| `velocity` | `fact_flight_obs` | Non-additive (instantaneous measurement) | `is_trusted_velocity`, `is_airborne` |
| `is_airborne`, `is_trusted_*` | `fact_flight_obs` | Additive (0/1 indicators; sum = counts) | — |
| `temp_sum`, `temp_count` | `fact_weather_day` | Additive | `temp_mean` |
| `temp_mean` | `fact_weather_day` | Non-additive | `temp_sum`, `temp_count` (recompute as `SUM(temp_sum)/SUM(temp_count)`) |
| `wind_sum`, `wind_count` | `fact_weather_day` | Additive | `wind_mean` |
| `wind_mean` | `fact_weather_day` | Non-additive | `wind_sum`, `wind_count` |
| `wind_max` | `fact_weather_day` | Non-additive (coarser max uses `MAX(wind_max)`) | `wind_count` |
| `precip_sum`, `precip_count` | `fact_weather_day` | Additive | — |
| `trusted_hours`, `total_hours` | `fact_weather_day` | Additive | `is_valid_day` |

### Rules applied once in the build (`src/build_serving.py`)

- **Quality filter:** Pre-computed `is_trusted_altitude` (`baro_altitude_flag IN ('ok','unusual_high')`), `is_trusted_velocity`, and trusted weather flags (`ok`, `unusual_low`/`unusual_high`) so impossible/quarantined values are never averaged.
- **Clock:** All `date_key` and `local_hour` values are converted to `Europe/Istanbul` (`+3 hours`; Turkey abolished DST in 2016 and remains permanently UTC+3 year-round, so `+3 hours` is exact in every season).
- **Coverage:** `fact_weather_day` keeps every day and marks `is_valid_day = 1` when `trusted_hours >= 18`, rather than dropping partial days with a `WHERE` clause.
- **Calendar:** `dim_date` adds `season`, `is_weekend`, `is_holiday`, `holiday_name` (including 29 October Republic Day inside our data range), and `is_working_day`.

### Star or not

We built a star schema (2 fact tables + 3 dimensions, with `dim_date` conformed across both facts) because all five questions directly require its structure:

- **Q1, Q2, and Q5** group and join by Turkish local calendar attributes (`is_working_day`, `is_holiday`, `season`) that `strftime` cannot derive, making a conformed `dim_date` essential.
- **Q3 and Q4** slice flight observations by aircraft country and historical callsign versions, requiring `dim_aircraft` with a surrogate `aircraft_version_key`.
- Splitting `fact_flight_obs` (per observation) and `fact_weather_day` (per station per local day) prevents mixing grains while allowing **Q5** to join them cleanly on `date_key`.

---

## 3. History

| Entity | Attribute | Type 1 / 2 | Why |
| :--- | :--- | :--- | :--- |
| `dim_aircraft` | `callsign_version` | Type 2 | Commercial aircraft change flight callsigns on every route/leg (`18,143` aircraft changed callsign across our snapshots). Keeping history preserves which flight number an observation belonged to at that exact timestamp. |
| `dim_aircraft` | `origin_country_clean` | Type 1 | Standardised country name from M3 mapping (`0` changes observed across 19 raw snapshots). Any future country-name mapping fix is a correction that should apply uniformly. |
| `dim_aircraft` | `canonical_icao24`, `identity_flag` | Type 1 | Identity resolution metadata (`aircraft_identity.csv`) fixes transponder bit-errors and duplicates; corrections should propagate to all versions. |
| `dim_location` | `station_name`, `latitude`, `longitude`, `timezone` | Type 1 | Fixed reference point for Istanbul Airport (LTFM), normalised to a 0.25° grid cell (`41.25`, `28.75`). |

### Evidence of change

Query executed over all landed OpenSky raw snapshots (`data/raw/opensky/*.json`):

```python
import glob, json
from collections import defaultdict

callsigns = defaultdict(set)
countries = defaultdict(set)
for fp in sorted(glob.glob("data/raw/opensky/*.json")):
    with open(fp, encoding="utf-8") as f:
        for s in json.load(f).get("states", []):
            if s and s[0]:
                icao = str(s[0]).strip()
                if s[1]: callsigns[icao].add(str(s[1]).strip())
                if s[2]: countries[icao].add(str(s[2]).strip())

changed_cs = sorted((k, sorted(v)) for k, v in callsigns.items() if len(v) > 1)
changed_ct = sorted((k, sorted(v)) for k, v in countries.items() if len(v) > 1)

# Output:
# Files: 19 | Unique icao24: 52,074
# Changed callsign: 18,143 | Sample:
#   ('39de4f', ['TVF52LE', 'TVF63XG', 'TVF90SZ', 'TVF99QP'])
#   ('801638', ['AXB1060', 'AXB1168', 'AXB1197', 'AXB1369', 'AXB2237'])
#   ('39de4a', ['TVF15KE', 'TVF23BE', 'TVF53GG', 'TVF54YT', 'TVF6307'])
# Changed origin_country: 0 | Sample: []
```

### Type 2 versions (`dim_aircraft`)

- **Rebuilt from raw snapshots:** Built via `LAG`/`LEAD` window functions in `src/build_serving.py` from `data/raw/opensky/*.json` (never edited by hand), yielding `125,666` version rows for `54,384` unique aircraft.
- **Half-open intervals:** `[valid_from, valid_to)` joined strictly with `fs.observed_at >= da.valid_from AND fs.observed_at < da.valid_to` (never `BETWEEN`).
- **Current sentinel:** `valid_to = '9999-12-31T00:00:00Z'` (never `NULL`).
- **One current version enforced:** Partial unique index `CREATE UNIQUE INDEX one_current_version ON dim_aircraft (aircraft_key) WHERE is_current = 1`.
- **First version start:** Starts at `'0001-01-01T00:00:00Z'` so observations whose `observed_at` precedes the first snapshot's `retrieved_at` always match the initial version.
- **Source of `valid_from` & error bound:** `valid_from` comes from the raw snapshot's `retrieved_at` timestamp (when our pipeline first saw the new callsign), not the exact second the pilot changed the flight ID. Under our daily schedule, the maximum attribution error between "happened" and "first seen" is one schedule interval (~24 hours; or ~6 hours during early 6-hourly runs).

### Changes of identity

In M3, 5 transponder anomalies (2 bit errors, 2 duplicate callsigns, 1 re-registration) were mapped in `data/mappings/aircraft_identity.csv`. In `dim_aircraft`, we keep the source `aircraft_key` and `icao24` intact while exposing `canonical_icao24` and `identity_flag` (`ok`, `aliased_bit_error`, `aliased_duplicate_callsign`, `aliased_re_registered`). A re-registered airframe is treated as a new entity (`canonical_icao24` / `identity_flag` marks the break explicitly) so readers never silently merge two different physical aircraft.

---

## 4. Physical design

### Size and growth

- **Current database size (`data/aviation.db`, after `VACUUM`):** `110.87 MB` (`15` tables; largest serving table `fact_flight_obs = 227,447 rows`; `dim_aircraft = 125,666 rows`).
- **Observed growth rate:** `20,677.0 rows/day` across `11` active local days (`10,830.8` rows per ingestion batch across `21` batches).
- **100× projection:** `fact_flight_obs` reaches `100×` (`22,744,700` rows, projected DB size `~11.1 GB`) in `~1,089 days` (`~3.0 years`) at the current rate (or `~6 years` at strict 1 batch/day).

### Questions and plans

| Question | Plan (`EXPLAIN QUERY PLAN`) | Time (median of 5) |
| :--- | :--- | :--- |
| **Q1** | `SCAN f` \| `SEARCH d USING INTEGER PRIMARY KEY (rowid=?)` \| `USE TEMP B-TREE FOR GROUP BY` \| `USE TEMP B-TREE FOR count(DISTINCT)` \| `USE TEMP B-TREE FOR ORDER BY` | `161.71 ms` |
| **Q2** | `SCAN w` \| `SEARCH d USING INTEGER PRIMARY KEY (rowid=?)` \| `SEARCH l USING INTEGER PRIMARY KEY (rowid=?)` \| `USE TEMP B-TREE FOR ORDER BY` | `0.18 ms` |
| **Q3** | `SCAN f` \| `SEARCH a USING INTEGER PRIMARY KEY (rowid=?)` \| `USE TEMP B-TREE FOR GROUP BY` \| `USE TEMP B-TREE FOR ORDER BY` | `131.86 ms` |
| **Q4** | `SCAN a` \| `USE TEMP B-TREE FOR GROUP BY` \| `USE TEMP B-TREE FOR count(DISTINCT)` \| `USE TEMP B-TREE FOR ORDER BY` | `57.62 ms` |
| **Q5** | `SCAN w` \| `SEARCH d USING INTEGER PRIMARY KEY (rowid=?)` \| `SEARCH f USING INDEX idx_fact_flight_date_airborne (date_key=? AND is_airborne=?)` \| `USE TEMP B-TREE FOR GROUP BY` \| `USE TEMP B-TREE FOR ORDER BY` | `250.09 ms` |

**What the query plans mean:**

- **`SCAN f` / `SCAN w` / `SCAN a`:** SQLite performs a full table scan over the driving table (`fact_flight_obs`, `fact_weather_day`, or `dim_aircraft`) when aggregating across the entire history (Q1, Q3, Q4) or scanning the 34-row daily weather table (Q2, Q5).
- **`SEARCH ... USING INTEGER PRIMARY KEY (rowid=?)`:** Every dimension join (`dim_date`, `dim_location`, `dim_aircraft`) resolves in $O(\log N)$ via its integer primary key B-tree rather than scanning the dimension.
- **`SEARCH f USING INDEX idx_fact_flight_date_airborne (date_key=? AND is_airborne=?)`:** In Q5, instead of scanning all 227,447 flight rows for each valid weather day, SQLite probes the composite B-tree index directly for matching `(date_key, is_airborne = 1)` slices.
- **`USE TEMP B-TREE FOR GROUP BY / count(DISTINCT) / ORDER BY`:** SQLite allocates an in-memory temporary B-tree to group and sort the aggregated result sets (`<= 71` local days or `15` countries), adding negligible overhead.

### Indexes

All secondary indexes are created **after** bulk `INSERT` in `src/build_serving.py`. Two candidate indexes tested during M6 (`idx_fact_flight_aircraft` — unused by Q1–Q5; `idx_dim_aircraft_country` — slowed Q4 from `57.83 ms` to `71.72 ms` due to random rowid lookups) were removed. Only indexes proven by measurement remain:

| Index | For query | Plan before → after | Time before → after | Build time & DB size (without → with) |
| :--- | :--- | :--- | :--- | :--- |
| `one_current_version` on `dim_aircraft(aircraft_key) WHERE is_current = 1` | SCD Type 2 constraint (Q4 & STOP 7) | Enforces uniqueness at write time | Constraint (not scan) | Included in baseline (`3.97s`, `107.70 MB`) |
| `idx_fact_flight_date_airborne` on `fact_flight_obs(date_key, is_airborne)` | Q5 (daily weather × airborne join) | `BLOOM FILTER + AUTOMATIC PARTIAL COVERING INDEX` → `SEARCH f USING INDEX idx_fact_flight_date_airborne` | `648.12 ms` → `250.09 ms` (2.6× faster) | `3.97s` → `4.01s` (`+0.04s`); `107.70 MB` → `110.87 MB` (`+3.17 MB`) |

### The storage choice

SQLite is the right storage engine for this project today: the entire database (raw core + cleaned core + star serving layer) is `110.87 MB`, the full serving rebuild finishes in `4.01s`, and all five analytical queries complete in `0.18–250.09 ms` with zero server overhead and atomic single-file transactions. At `100×` scale (`~22.7M` rows in `fact_flight_obs`, `~11.1 GB`, `~3 years` out), full-table scans on `fact_flight_obs` (Q1, Q3) would grow from `~150 ms` to `~15–25 seconds` and daily full rebuilds would exceed 6 minutes; at that point we would export `fact_flight_obs` to date-partitioned Parquet files queried with DuckDB (columnar pruning + vectorized aggregation) and switch the build step to daily partition-level incremental materialisation.

### Views or tables

- **`dim_date`, `dim_location`, `dim_aircraft`, `fact_flight_obs`, `fact_weather_day`:** All five are materialised tables (rebuilt atomically by `src/build_serving.py`) rather than views so that SCD Type 2 `LAG`/`LEAD` history, daily weather aggregations, and secondary indexes are computed once and validated by `validate.py` `STOP` checks before any reader or M7 model touches them.

### `measure.py` output

Executed after a fresh `python src/run_pipeline.py --skip-ingest` and `VACUUM` on `2026-12-03`:

```text
SQLite 3.50.4 | data\aviation.db: 110.87 MB
  aircraft                           54,384 rows
  aircraft_clean                     54,384 rows
  aircraft_identity                       5 rows
  country_mapping                        11 rows
  dim_aircraft                      125,666 rows
  dim_date                               71 rows
  dim_location                            1 rows
  fact_flight_obs                   227,447 rows
  fact_weather_day                       34 rows
  flight_state                      227,447 rows
  flight_state_clean                227,447 rows
  location                                1 rows
  quarantine                          1,361 rows
  weather_reading                       768 rows
  weather_reading_clean                 768 rows

Indexes:
  index idx_fact_flight_date_airborne on fact_flight_obs
  index one_current_version on dim_aircraft

Growth & 100x Projection (fact_flight_obs):
  current rows:     227,447 across 11 active local days (21 ingestion batches)
  avg rows/day:     20,677.0 (avg rows/batch: 10,830.8)
  100x target:      22,744,700 rows (~11,087 MB projected DB size)
  time to 100x:     ~1,089 days (~3.0 years at current daily rate)

Query Plans & Timings:

Q1 airborne flight metrics by local day and calendar type
  plan: SCAN f | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR count(DISTINCT) | USE TEMP B-TREE FOR ORDER BY
  time: 161.71 ms (median of 5)

Q2 daily Istanbul weather summary and coverage validity
  plan: SCAN w | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | SEARCH l USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR ORDER BY
  time: 0.18 ms (median of 5)

Q3 airborne traffic and cruise profile by origin country (top 15)
  plan: SCAN f | SEARCH a USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 131.86 ms (median of 5)

Q4 aircraft callsign history (SCD Type 2) and current fleet profile
  plan: SCAN a | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR count(DISTINCT) | USE TEMP B-TREE FOR ORDER BY
  time: 57.62 ms (median of 5)

Q5 M7 model feature join: daily weather vs airborne flight averages
  plan: SCAN w | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | SEARCH f USING INDEX idx_fact_flight_date_airborne (date_key=? AND is_airborne=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 250.09 ms (median of 5)
```

---

## 5. Validation

Every serving-layer `STOP` check in `src/validate.py` was deliberately triggered via off-by-default `SERVING_DRILL_MODE` hooks in `src/build_serving.py` and logged in `data/pipeline_log.db`:

| Check | Level | What it caught when we broke the build on purpose | Runner exit code |
| :--- | :---: | :--- | :---: |
| Reconciliation (`fact_flight_obs == flight_state_clean`, `SUM(total_hours) == weather_reading_clean`) | `STOP` | `SERVING_DRILL_MODE=drop_fact_row` (`run_id=5a86c120`): `STOP Serving reconciliation failed (fact_flight_obs=227446 vs 227447)` | `1` |
| Each record exactly once (no fan-out duplicates) | `STOP` | `SERVING_DRILL_MODE=between_join` (`run_id=0c774b91`): `STOP Serving fan-out detected: 7547 duplicate (aircraft_key, observed_at) pair(s)` | `1` |
| No record without its dimension row (`dim_aircraft`, `dim_date`, `dim_location`) | `STOP` | `SERVING_DRILL_MODE=drop_date` (`run_id=035ad554`): `STOP Serving missing dimension match: orphan_weather_dates=1 (+ Foreign key violations found: 1)` | `1` |
| One current version per entity (`dim_aircraft` SCD Type 2) | `STOP` | `SERVING_DRILL_MODE=dup_current` (`run_id=0ccac2ee`): `STOP Serving SCD Type 2 broken: dup_current=1, missing_current=0` | `1` |
| Additive parts agree with core (`SUM(temp_sum)/SUM(temp_count) == core AVG`) | `STOP` | `SERVING_DRILL_MODE=bad_additive` (`run_id=2b119ae8`): `STOP Serving additive mismatch: serving=11.610156 vs core=10.959115 (n=768)` | `1` |
| Weather coverage (`is_valid_day = 0` count) | `WARN` | Normal runs report `WARN Serving weather coverage: 2/34 local day(s) marked is_valid_day=0 (<18 trusted hours)` without halting pipeline | `0` |

---

## 6. What this design doesn't handle

- **Hourly weather-to-flight spatial joins:** `fact_weather_day` aggregates weather to the local day grain (`Europe/Istanbul`), so correlating an individual flight's exact landing hour with that exact hour's wind gust still requires querying `weather_reading_clean` directly (first change we'd add if M7 needs hourly features: a `fact_weather_hour` table keyed on `(location_key, date_key, local_hour)`).
- **Multi-airport weather coverage:** `dim_location` currently holds a single station (Istanbul Airport, LTFM), whereas `fact_flight_obs` contains global OpenSky flights. Adding airport-level weather matching would require ingesting Open-Meteo for multiple ICAO airports and adding an `airport_key` dimension.
- **Sub-day callsign change precision:** Because OpenSky is ingested daily, `dim_aircraft.valid_from` reflects first-seen snapshot time rather than exact flight-plan activation time.