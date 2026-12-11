# Model Report — Aviation Delays & Weather Modeling

## 1. The problem card

| Row | Answer |
| :--- | :--- |
| **Unit** | One trusted airborne flight state observation (`flight_obs_key`, `is_airborne = 1`), grouped by independent entity `aircraft_key`. |
| **Target** | Airborne ground velocity in metres per second (`target_velocity`, m/s) for observations passing M3/M6 quality flags (`is_trusted_velocity = 1`, `is_trusted_altitude = 1`). |
| **Prediction time and horizon** | Instantaneous estimation at ADS-B telemetry packet arrival (`observed_at`) for an unseen aircraft (`aircraft_key` held out of training). |
| **Known at that time** | Same-packet barometric altitude (`baro_altitude`), Turkey local hour (`local_hour`), local calendar attributes (`is_weekend`, `is_holiday`, `is_working_day`, `season`), and aircraft registration country (`origin_country_clean`) from the point-in-time `dim_aircraft` version. |
| **Decision it serves** | Aviation telemetry pipeline / traffic monitor: imputing plausible cruise velocity when speed sensors drop out and flagging physically inconsistent ADS-B velocity spikes. |
| **Cost of errors** | Asymmetric in operations: large velocity errors trigger false anomaly alerts (e.g., mistaking a jet for a turboprop). We choose **MAE (m/s)** as the primary metric because it penalises absolute speed error directly in physical units, paired with an out-of-range **guard** that falls back to the country baseline outside the training altitude envelope. |
| **Baselines to beat** | (1) `overall_training_mean` — global mean airborne velocity fitted on training rows; (2) `country_training_mean` — per-country mean velocity fitted on training rows (fallback to overall mean for unseen countries). |

**Note on event counts:** The target is continuous (not a rare binary event). The training table contains **245,470** trusted observations across **59,094** independent aircraft (`aircraft_key`).

---

## 2. The training table

- **Pipeline step:** `src/build_training.py`, executed inside `src/run_pipeline.py` after `src/build_serving.py` and before `src/validate.py`, logged to `data/pipeline_log.db` in a single atomic transaction (`BEGIN ... COMMIT`).
- **Table & grain:** `training_flight_velocity` — One row per trusted airborne flight state observation (`flight_obs_key`) with valid barometric altitude and ground velocity.
- **Size & range:** `245,470` rows across `59,094` unique aircraft (`2026-10-01T08:41:40Z .. 2026-12-11T15:34:56Z`), rebuilt in `0.50s` (`run_id=a67aadd6`).
- **STOP checks in `src/validate.py`:**
  - **STOP 9 (Valid units):** `training_flight_velocity` row count equals eligible `fact_flight_obs` rows (`245,470 == 245,470`) with zero invalid flags.
  - **STOP 10 (As-of & SCD2 validity):** `feature_observed_at = target_observed_at`, `feature_date_key = target_date_key`, and `dim_valid_from <= target_observed_at < dim_valid_to` on every row.
  - **STOP 11 (Uniqueness):** Exactly one row per `flight_obs_key` (`0` duplicates).
- **Failure drill (`TRAINING_DRILL_MODE=bad_as_of`):**
  - **What we broke:** Shifted `feature_observed_at` forward by `+1 hour` on one row (`run_id=9c8f6c2b`).
  - **Validation output:** `STOP  Training table as-of violation: 1 row(s) have mismatched feature time or SCD2 interval`
  - **Runner exit code:** `1` (`PIPELINE FAILED: run_id=9c8f6c2b stopped at src/validate.py with exit code 1.`).

---

## 3. Leakage audit

| Feature / Statistic | Comes from (`table.column`) | Becomes known at | Known by prediction time? | Fitted on |
| :--- | :--- | :--- | :--- | :--- |
| `baro_altitude` | `fact_flight_obs.baro_altitude` | ADS-B packet arrival (`observed_at`) | **Yes** (same packet) | Not fitted (raw cleaned measurement) |
| `local_hour` | `fact_flight_obs.local_hour` | `observed_at` (UTC+3) | **Yes** | Not fitted |
| `is_weekend`, `is_holiday`, `is_working_day`, `season` | `dim_date.*` | Calendar date (`date_key`) | **Yes** (known in advance) | Not fitted |
| `origin_country_clean` | `dim_aircraft.origin_country_clean` | ICAO24 registration lookup | **Yes** (SCD2 point-in-time join; Type 1 country had 0 changes across snapshots) | Not fitted |
| `PolynomialFeatures(2)` + `StandardScaler` | Derived from `baro_altitude`, `local_hour`, calendar flags | Fit time | **Yes** | **Training rows only** (inside scikit-learn `Pipeline` and inside each CV fold) |
| `OneHotEncoder` / `OrdinalEncoder` | Derived from `season`, `origin_country_clean` | Fit time | **Yes** | **Training rows only** (unseen categories handled via `ignore` / `-1`) |
| `overall_training_mean`, `country_training_mean` | Derived from `target_velocity` | Fit time | **Yes** | **Training rows only** (re-fitted inside each CV fold) |
| Guard bounds `[0.0, 19994.9]` m | Min/max of `baro_altitude` | Fit time | **Yes** | **Training rows only** |

- **Arrival & revisions:** OpenSky `/states/all` has an average arrival delay of `29.1 s` and does not retroactively revise historical velocity or altitude packets; `dim_aircraft` is joined strictly on `[valid_from, valid_to)`.
- **Features removed and why:**
  - `callsign_version` — High-cardinality flight-number string that encodes route/airline implicitly and risks memorising specific flights rather than generalising to unseen aircraft.
  - `fact_weather_day` (Istanbul daily weather) — Removed because `fact_flight_obs` spans global airspace (`142+` countries) while weather is measured only at Istanbul Airport (LTFM); joining local Istanbul weather to global flights would add noise and leak same-day future hours (`00:00–23:00`) into morning flights.
  - `on_ground`, `is_trusted_velocity`, `is_trusted_altitude` — Constant (`1`) by target unit definition; excluded from features.

---

## 4. Baselines and evaluation design

- **Baselines (fitted on training rows only):**
  1. `overall_training_mean` (`169.580 m/s`): predicts the global training mean velocity for every flight.
  2. `country_training_mean` (`142` countries fitted on `196,671` training rows; fallback `169.580 m/s`): captures national fleet mix differences (e.g., general-aviation-heavy vs. commercial-jet-heavy registries).
- **Split:** Entity-held-out `GroupShuffleSplit` on `aircraft_key` (`80%` train / `20%` test, `random_state=42`). No aircraft appears in both splits (`train_entities ∩ test_entities = ∅`).
  - **Training set:** `196,671` rows across `47,275` aircraft (`2026-10-01T08:41:40Z .. 2026-12-11T15:34:56Z`).
  - **Final test set (evaluated once):** `48,799` rows across `11,819` unseen aircraft (`2026-10-01T09:46:40Z .. 2026-12-11T15:34:56Z`).
- **Development scheme:** 5-fold `GroupKFold` over training `aircraft_key` only. Every preprocessing step, hyperparameter, and model family choice is decided strictly by 5-fold CV MAE.
- **Metric:** Mean Absolute Error (**MAE**, m/s), chosen directly from the problem card's physical error cost.

---

## 5. Models and tuning

All models are encapsulated in single scikit-learn `Pipeline` objects with `ColumnTransformer` preprocessing fitted strictly inside each training fold:

1. **`ridge_poly2` (Week 11 — L2 linear model):** `PolynomialFeatures(degree=2)` + `StandardScaler` on `baro_altitude`, `StandardScaler` on time/calendar columns, `OneHotEncoder(min_frequency=200)` on `season`/`origin_country_clean`, followed by `Ridge`.
   - Grid `alpha ∈ [0.1, 1.0, 10.0, 100.0, 1000.0, 10000.0]` → selected **`alpha = 0.1`** (CV MAE = `23.7779 ± 0.2551 m/s`; `10000.0` degraded to `28.6405 m/s`).
2. **`huber_poly2` (Week 11 — robust loss):** Same preprocessing pipeline with `HuberRegressor(max_iter=300)`.
   - Grid `alpha ∈ [0.01, 0.1, 1.0, 10.0]` → selected **`alpha = 0.01`** (CV MAE = `23.6648 ± 0.2761 m/s`).
3. **`hgb_mae` (Week 12 — tree ensemble):** `OrdinalEncoder` on categoricals + `HistGradientBoostingRegressor(loss='absolute_error', max_iter=100, learning_rate=0.08, random_state=42)`.
   - Grid `max_depth ∈ [3, 5, 8]` → selected **`max_depth = 8`** (CV MAE = `20.8207 ± 0.2270 m/s`; depth `3` = `21.7092`, depth `5` = `20.9828`).
- **Model selection & guard:** `hgb_mae` achieved the lowest training 5-fold CV MAE (`20.8207 m/s`) and was selected without inspecting the test set. An out-of-range guard falls back to `country_training_mean` if `baro_altitude` falls outside the training range `[0.0, 19994.9]` m (`0` of `48,799` test rows fell back).

---

## 6. Diagnosis

| Model | Training MAE (m/s) | 5-Fold Group CV MAE (m/s) | Final Test MAE (m/s) |
| :--- | :---: | :---: | :---: |
| `overall_training_mean` | `65.949` | `65.950` | `66.365` |
| `country_training_mean` | `61.606` | `61.711` | `62.156` |
| `ridge_poly2` (`alpha=0.1`) | `23.734` | `23.778` | `23.619` |
| `huber_poly2` (`alpha=0.01`) | `23.622` | `23.665` | `23.509` |
| **`hgb_mae` (`max_depth=8`, guarded)** | `20.674` | `20.821` | **`20.737`** |

**Diagnosis — Too little information (irreducible residual), not variance or outliers:**
- **Not too much variance:** Training MAE (`20.674 m/s`) and Test MAE (`20.737 m/s`) differ by only `0.063 m/s`, and 5-fold CV standard deviation is just `0.227 m/s`. With `196,671` training rows and only `7` features, regularisation (`alpha`) barely moves Ridge/Huber until very strong penalties (`alpha >= 1000`).
- **Not dominated by a few outlier rows:** Switching from L2 (`ridge_poly2`, `23.619 m/s`) to robust Huber loss (`huber_poly2`, `23.509 m/s`) improves test MAE by only `0.110 m/s`.
- **Bottleneck is missing information:** The remaining `~20.7 m/s` (`~40 knots`) error reflects unobserved physical variables — primarily aircraft airframe/engine class (wide-body jet vs. regional turboprop vs. light piston flying at similar altitudes) and upper-air wind vectors (jet-stream headwind/tailwind).

---

## 7. The ceiling

On the training rows, the strongest single feature (`baro_altitude`) has Pearson correlation **`r = 0.8469`** with the baseline residual (`target_velocity - country_training_mean`). Under a single-feature linear model, the theoretical error multiplier is:

$$\sqrt{1 - r^2} = \sqrt{1 - 0.8469^2} = 0.5318$$

Applied to the `country_training_mean` test error (`62.156 m/s`), this implies a single-feature linear floor of **`33.054 m/s`**. Our models beat that single-feature linear floor (`ridge_poly2 = 23.619 m/s`, `hgb_mae = 20.737 m/s`) for two legitimate reasons: (1) the altitude–velocity curve is strongly non-linear (captured by quadratic polynomial terms and gradient-boosted tree splits), and (2) `origin_country_clean`, `local_hour`, and `season` contribute orthogonal fleet-mix signal. However, because ground speed equals true airspeed plus the wind vector ($\vec{v}_g = \vec{v}_{\text{TAS}} + \vec{v}_{\text{wind}}$) and jet-stream winds alone vary by `±20–40 m/s` at cruise altitude, a model without upper-air wind and aircraft-type metadata faces a natural physical floor near `~15–20 m/s` — meaning `hgb_mae` (`20.737 m/s`, a `66.6%` error reduction over the best baseline) already captures almost all signal present in these features.

---

## 8. Results

| Model / Baseline | Final Test MAE (m/s) | 5-Fold Group CV MAE (m/s) | Notes |
| :--- | :---: | :---: | :--- |
| `overall_training_mean` | `66.365` | `65.950` | Constant training mean (`169.580 m/s`) |
| `country_training_mean` | `62.156` | `61.711` | Best baseline (`142` countries) |
| `ridge_poly2` (`alpha=0.1`) | `23.619` | `23.778` | Week 11 linear + quadratic altitude |
| `huber_poly2` (`alpha=0.01`) | `23.509` | `23.665` | Week 11 robust loss |
| **`hgb_mae` (`max_depth=8`, guarded)** | **`20.737`** | **`20.821`** | **Selected model (`0` guard fallbacks)** |

---

## 9. Uncertainty

Paired comparison of the selected guarded model (`hgb_mae`) against the best baseline (`country_training_mean`) on the final test set:

- **Difference (`MAE(model) - MAE(baseline)`):** **`-41.419 m/s`**, 95% CI **`[-42.058, -40.782] m/s`** (`-66.6%` relative error reduction).
- *(Reference — Week 11 `ridge_poly2` vs. `country_training_mean`: **`-38.537 m/s`**, 95% CI **`[-39.138, -37.928] m/s`**.)*
- **Resampled unit & why:** Paired bootstrap (`10,000` resamples, `seed=10`) over the **`11,819` test `aircraft_key` entities** rather than individual rows, because repeated observations of the same aircraft are correlated whereas distinct aircraft are the independent evaluation units. The 95% interval is narrow and far below zero, establishing that the improvement is real and not sampling noise.

---

## 10. The model card

Full machine-readable card written by `src/train_model.py`: [`models/velocity_model.json`](../models/velocity_model.json) (model artifact: `models/velocity_model.joblib`).

- **`built_from_run_id`:** `a67aadd6` (`run_time`: `2026-12-11T17:31:49Z`, card generated in `136.31s`)
- **`model`:** `hgb_mae`: `ColumnTransformer(OrdinalEncoder on season/country) + HistGradientBoostingRegressor(loss='absolute_error')`
- **`settings`:** `{"max_depth": 8, "max_iter": 100, "learning_rate": 0.08, "loss": "absolute_error", "random_state": 42}`
- **`metrics.final_test.selected_model_guarded`:** `20.737 m/s` vs. `country_training_mean = 62.156 m/s`
- **`uncertainty`:** `hgb_mae (guarded) - country_training_mean`, paired bootstrap over `11,819` test `aircraft_key` units (`10,000` resamples, `seed=10`): `-41.419 m/s [-42.058, -40.782]`
- **`guard`:** Fallback to `country_training_mean` outside `[0.0, 19994.9]` m (`0 / 48,799` fallbacks)

---

## 11. What would change the answer

1. **Aircraft type metadata (highest impact — first change):** Joining `icao24` to an open aircraft registry (e.g., OpenSky aircraft database: ICAO type code, engine type, wake turbulence category) would separate jets, turboprops, and helicopters flying at the same altitude and cut the `~20.7 m/s` residual substantially.
2. **Upper-air wind & flight phase features:** Ingesting pressure-level wind vectors (e.g., Open-Meteo `wind_speed_250hPa` / `wind_direction_250hPa` matched to aircraft lat/lon) plus `vertical_rate` and `true_track` from OpenSky would distinguish climb/descent from cruise and account for headwinds/tailwinds.
3. **Longer consecutive temporal history:** Once the daily pipeline accumulates `60+` consecutive days of both flight and multi-airport weather feeds, a genuine next-day temporal forecast (e.g., Istanbul airspace traffic/delay risk) becomes feasible with meaningful rolling-origin evaluation.