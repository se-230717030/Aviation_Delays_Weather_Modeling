 # Aviation Delays & Weather Modeling

**Status:** M7 — model trained by the pipeline since 2026-12-11; evaluation in docs/model_report.md.

## The Question
This project aims to predict flight delay probabilities and duration based on meteorological conditions at both the departure and arrival locations. By joining flight logs with localized weather data, we can explain how specific storm or wind profiles impact aviation logistics. Ultimately, this model will identify which specific flight routes are most vulnerable to cascading delays during adverse weather events.

## Data Sources
* [OpenSky Network API](docs/sources.md) - Flight tracking data (Primary Source). *Attribution: Data provided by the OpenSky Network (https://opensky-network.org).*
* [Open-Meteo API](docs/sources.md) - Hourly localized weather data (Secondary Source). *Attribution: Weather data provided by Open-Meteo (https://open-meteo.com).*

## How to Run
Follow these steps to complete a full data ingestion run from a fresh clone:

```bash
# 1. Clone the repository
git clone https://github.com/se-230717030/Aviation_Delays_Weather_Modeling
cd Aviation_Delays_Weather_Modeling

# 2. Set up the environment
python -m venv venv
source venv/bin/activate  # On Windows use: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment variables
cp .env.example .env
# Open the .env file in your text editor and update the following values:
# OPENSKY_USERNAME=your_registered_username
# OPENSKY_PASSWORD=your_registered_password

# 5. Run the ingestion script
python src/ingest.py

```
## Repository Structure
```text
aviation-delays-weather/
├── README.md             # Project overview and instructions
├── .gitignore            # Files and folders to be ignored by Git (e.g., .env, data/raw/)
├── .env.example          # Template for environment variables required by the script
├── requirements.txt      # Python dependencies required to run the script
├── data/
│   └── raw/              # Target directory for unmodified, downloaded JSON/CSV data
├── src/
│   └── ingest.py         # Main Python script to fetch and save data from the APIs
└── docs/
    └── sources.md        # Data source cards detailing provenance, licensing, and terms
```


    

## Team Information
* Muhammet Ali Öztürk (230717030) - GitHub: @se-230717030
* Muhammed Osman Kara (230717031) - GitHub: @se-230717031
* Oğuzhan Şükrü Keleş (230717016) - GitHub: @se-230717016


## Entity-Relationship (ER) Diagram

The diagram below shows the database schema created during the M2 phase of our project:

```mermaid
erDiagram
    AIRCRAFT ||--o{ FLIGHT_STATE : records
    LOCATION ||--o{ WEATHER_READING : records

    AIRCRAFT {
        INTEGER aircraft_key PK
        TEXT icao24 UK "Source ID (NOT NULL UNIQUE)"
        TEXT callsign
        TEXT origin_country
        TEXT retrieved_at
    }

    FLIGHT_STATE {
        INTEGER aircraft_key PK, FK
        TEXT observed_at PK "ISO 8601 UTC"
        REAL longitude
        REAL latitude
        REAL baro_altitude
        REAL velocity
        INTEGER on_ground
        TEXT retrieved_at
    }

    LOCATION {
        INTEGER location_key PK
        REAL latitude UK
        REAL longitude UK
        TEXT retrieved_at
    }

    WEATHER_READING {
        INTEGER location_key PK, FK
        TEXT observed_at PK "ISO 8601 UTC"
        REAL temperature_2m
        REAL wind_speed_10m
        REAL precipitation
        TEXT retrieved_at
    }

    QUARANTINE {
        INTEGER quarantine_key PK
        TEXT target_table
        TEXT record_data
        TEXT reason
        TEXT retrieved_at
    } 
```
## Table Grains

The grain of each table in our database schema is described below:

* **`AIRCRAFT`**: One row represents a single aircraft with a unique identifier (`icao24`) in the OpenSky system.
* **`FLIGHT_STATE`**: One row represents the instantaneous position, altitude, and velocity measurement of a specific aircraft at a specific time (`observed_at`).
* **`LOCATION`**: One row represents a unique geographic coordinate (latitude and longitude) where weather data is recorded.
* **`WEATHER_READING`**: One row represents the weather measurements recorded at a specific location at a specific time (`observed_at`).
* **`QUARANTINE`**: One row represents a problematic raw data record that could not be loaded into the main tables due to an invalid reference or missing critical information.

## Decisions and Findings

* **Keys:** To decouple the system from external sources, surrogate keys (`aircraft_key`, `location_key`) were used in the entity tables. Natural keys from the source systems (`icao24`, `latitude`, and `longitude`) were preserved with `NOT NULL UNIQUE` constraints. For event tables, a composite key consisting of the entity ID and a timestamp was chosen as the identifier. Natural keys were tested and confirmed to be unique.
* **Missing Values:** Missing or non-numeric measurement values from the source (e.g., the absence of `baro_altitude` data when an aircraft is on the ground or data cannot be retrieved) were not silently dropped during loading; instead, they were stored as `NULL` in the database, in accordance with SQL standards.
* **Unknown References:** If an event record (e.g., flight status or weather reading) references an aircraft or location not yet registered in our database, the system does not crash. These records are routed directly to the `QUARANTINE` table. During our load testing, 78 such records were identified and successfully quarantined.
* **Change Over Time:** Recognizing that aircraft information such as `callsign` or `origin_country` might change over time, a Type 1 (Overwrite) strategy was adopted. When a new record for the same aircraft arrives, the `retrieved_at` column is checked to ensure that the most recent reading takes precedence.
* **Known Issues:** While loading the raw data, we noticed that in some records where the aircraft was reported as being in the air (`on_ground=0`), the `baro_altitude` (altitude) values were null.

## Analytical Query and Output

**Question:** Which origin countries (`origin_country`) have the highest average altitude (`baro_altitude`) recorded by their aircraft while in the air (`on_ground = 0`)?

* **Result Grain:** One row per country of origin.
* **Aggregation Logic:** Readings are aggregated at their own grain (aircraft-time). The JOIN operation with the `AIRCRAFT` table does not alter this grain. Since erroneous or non-numeric `baro_altitude` data was converted to `NULL` during the load phase, the `AVG()` function automatically ignores them and calculates the correct average based only on valid measurements.

`sql/queries/avg_altitude_by_country.sql`:
```sql
SELECT 
    a.origin_country,
    COUNT(DISTINCT a.aircraft_key) as total_aircraft_in_air,
    ROUND(AVG(fs.baro_altitude), 2) as avg_baro_altitude
FROM flight_state fs
JOIN aircraft a ON fs.aircraft_key = a.aircraft_key
WHERE fs.on_ground = 0 AND fs.baro_altitude IS NOT NULL
GROUP BY a.origin_country
ORDER BY avg_baro_altitude DESC
LIMIT 10;

Output:

| origin_country              | total_aircraft_in_air | avg_baro_altitude |
|-----------------------------|-----------------------|-------------------|
| Trinidad and Tobago         | 1                     | 12192.0           |
| Bolivia                     | 1                     | 12192.0           |
| United Republic of Tanzania | 1                     | 11879.58          |
| Kazakhstan                  | 2                     | 11277.6           |
| Iraq                        | 1                     | 11277.6           |
| Georgia                     | 4                     | 11050.91          |
| Syrian Arab Republic        | 1                     | 10965.18          |
| Lebanon                     | 1                     | 10668.0           |
| Tunisia                     | 12                    | 10556.24          |
| Saudi Arabia                | 41                    | 10540.5           |
```

## How to Build the Database and Run Checks

Follow these steps to complete a full data ingestion and database build from a fresh clone:

```bash
# 1. Clone the repository
git clone https://github.com/se-230717030/Aviation_Delays_Weather_Modeling
cd Aviation_Delays_Weather_Modeling

# 2. Set up the environment
python -m venv venv
source venv/bin/activate  # On Windows use: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure environment variables
cp .env.example .env
# Open the .env file in your text editor and update the following values:
# OPENSKY_USERNAME=your_registered_username
# OPENSKY_PASSWORD=your_registered_password

# 5. Fetch raw data (M1)
python src/ingest.py

# 6. Build the database and load data (M2)
python src/load.py

# 7. Run integrity checks (M2)
python src/checks.py
```
**Status:** M2 - schema and load complete

## Data Quality

Profiling our M2 database (`data/aviation.db`) across the six required data quality families revealed that 96.58% (`820 / 849`) of surface flight records (`on_ground = 1`) omit barometric altitude due to Mode-S surface squitter behaviour (MAR), alongside 184 unreported callsigns (MNAR) and 3 airborne altitude dropouts (MCAR). We further identified 37 negative airborne altitude readings caused by high-pressure QNE offsets, 3 impossible supersonic velocity spikes (up to `2,160.22 m/s`), 13 cross-field contradictions where aircraft cruising above 500 m report speeds below stall limits (`< 15 m/s`), 5 sentinel callsigns (`00000000`, `0000000`, `UNIDENT`, `TEST`), 303 non-ASCII or verbose UN country records, and 5 confirmed transponder identity collisions. To resolve these anomalies without modifying the M2 tables, deleting rows, or imputing missing values, we built a `STRICT` cleaned layer (`aircraft_clean`, `flight_state_clean`, `weather_reading_clean`), version-controlled mapping CSVs (`data/mappings/`), and analytical views (`flight_state_resolved`, `weather_reading_resolved`) that preserve `<col>_raw`, `<col>`, and `<col>_flag` for every cleanable column. Full profiling evidence, missingness mechanisms, threshold justifications, and validation proofs are detailed in [`docs/cleaning_report.md`](docs/cleaning_report.md) and [`notebooks/m3_profile.ipynb`](notebooks/m3_profile.ipynb).

### How to Build, Clean, and Validate from a Fresh Clone
With landed raw data in `data/raw/`, run the following commands from the repository root to build the M2 database, construct the M3 cleaned layer, and execute the data quality validation suite:

```bash
python src/load.py
python src/clean.py
python src/validate.py
```

**Status:** M3 - cleaned layer and quality report complete

## Exploratory Data Analysis (M4)

![Headline Figure: Altitude vs. Velocity](figures/fig5_altitude_velocity_relationship.png)

In our exploratory analysis, we investigated how flight speeds and altitudes compare across national fleets and the underlying physical drivers of these metrics. Our primary *exploratory* finding reveals that the strong global correlation ($r = 0.90$) between barometric altitude and ground speed is entirely an artifact of the terminal climb phase; this relationship completely vanishes ($r = -0.01$) once aircraft reach the high-cruise stratosphere. Furthermore, we *confirmed* that country-level speed and altitude rankings are heavily distorted by time-zone-driven flight phase mixtures (Simpson's Paradox) within our single global snapshot. For the complete distribution analysis, bootstrap confidence intervals, and limitations, please see our full **[Exploratory Data Analysis Report](docs/eda_report.md)**.

### How to Reproduce

To build the database, generate the cleaned layer, and run the complete exploratory analysis (including generating all figures) from a fresh clone with landed raw data, execute the following commands in the repository root:

```bash
python src/load.py
python src/clean.py
python src/validate.py
jupyter nbconvert --to notebook --execute --inplace notebooks/m4_eda.ipynb
```


**Status:** M4 - Exploratory analysis complete

## Pipeline (M5)

```bash
python src/run_pipeline.py                # fetch, load, clean, validate
python src/run_pipeline.py --skip-ingest  # rebuild from landed raw data
python src/monitor.py                     # is it healthy?
```

### Schedule
The pipeline runs automatically **daily** via Windows Task Scheduler, defined in [`ops/AviationPipelineRun.xml`](ops/AviationPipelineRun.xml) alongside the launcher scripts [`ops/run_pipeline.bat`](ops/run_pipeline.bat) and [`ops/run_monitor.bat`](ops/run_monitor.bat) (a separate dead-man's-switch task running shortly after each pipeline trigger).

### Failure Handling
`src/run_pipeline.py` executes each stage as a separate subprocess and halts immediately on the first non-zero exit code (or exit code `124` on timeout), ensuring downstream stages never run on stale or partial data while logging every executed step in `data/pipeline_log.db`. Overlapping executions are blocked with an atomic lock file (`data/pipeline.lock`, exit code `75`), and atomic transactions leave `data/aviation.db` unchanged if a load or clean step fails. Outside the pipeline, `src/monitor.py` inspects the database and run log read-only and exits non-zero with `ALARM` on stalled runs, gaps over 48 hours, missing hourly weather slots, or feeds stale beyond 36 hours; full design decisions, operations, and failure-drill evidence are documented in [`docs/pipeline.md`](docs/pipeline.md).

**Status:** M5 — pipeline running on a schedule since 2026-11-22.

---

## Serving Layer (M6)

A star-schema serving layer is rebuilt atomically on every pipeline run (`src/build_serving.py`, after cleaning and before validation) and verified by 5 `STOP` checks in `src/validate.py`. See the full schema diagram, SCD Type 2 history rules, and physical measurements in [`docs/design.md`](docs/design.md).

- **`dim_date`:** One row per local calendar day (`Europe/Istanbul`, permanent UTC+3) with weekend, season, Turkish public holiday, and working-day flags.
- **`dim_location`:** One row per weather monitoring station (normalised `0.25°` grid cell for Istanbul Airport, LTFM).
- **`dim_aircraft`:** One row per aircraft (`aircraft_key`) per callsign validity interval `[valid_from, valid_to)` in UTC (SCD Type 2 for callsign, Type 1 for country and identity resolution).
- **`fact_flight_obs`:** One row per cleaned flight state observation with pre-computed quality flags and point-in-time `aircraft_version_key`.
- **`fact_weather_day`:** One row per weather location per local calendar day with additive sum/count components and an `is_valid_day` (`>= 18h`) coverage flag.

```bash
python src/run_pipeline.py --skip-ingest  # rebuilds core and serving layer, then validates
python src/measure.py                     # sizes, plans and times quoted in docs/design.md
```

**Status:** M6 — serving layer built by the pipeline since 2026-12-03; design justified in docs/design.md.

---

## Model (M7)

We predict airborne ground velocity (m/s) for unseen aircraft (`aircraft_key` held out) at ADS-B telemetry arrival using barometric altitude, local calendar attributes, and registration country.

- **Result (Final Test MAE, 11,819 unseen aircraft):** `hgb_mae` (`20.737 m/s`) vs. best baseline `country_training_mean` (`62.156 m/s`) — paired bootstrap difference **`-41.419 m/s [-42.058, -40.782]`**. Full leakage audit, diagnosis, ceiling analysis, and model card details are in [`docs/model_report.md`](docs/model_report.md).

```bash
python src/run_pipeline.py --skip-ingest  # rebuilds serving layer, training table, model and card
cat models/velocity_model.json            # every number in docs/model_report.md
```

**Status:** M7 — model trained by the pipeline since 2026-12-11; evaluation in docs/model_report.md.