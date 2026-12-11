import os
import sys
import json
import time
import argparse
import pathlib
import sqlite3
import numpy as np
import pandas as pd
import joblib

from sklearn.model_selection import GroupShuffleSplit, GroupKFold
from sklearn.compose import ColumnTransformer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler, PolynomialFeatures, OrdinalEncoder
from sklearn.linear_model import Ridge, HuberRegressor
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.db import parse_run_time

DB_PATH = BASE_DIR / "data" / "aviation.db"
MODELS_DIR = BASE_DIR / "models"
MODEL_JOBLIB_PATH = MODELS_DIR / "velocity_model.joblib"
MODEL_CARD_PATH = MODELS_DIR / "velocity_model.json"

SPLIT_SEED = 42
TEST_SIZE = 0.20
N_CV_FOLDS = 5
BOOTSTRAP_N = 10_000
BOOTSTRAP_SEED = 10

FEATURE_COLS = [
    "baro_altitude",
    "local_hour",
    "is_weekend",
    "is_holiday",
    "is_working_day",
    "season",
    "origin_country_clean",
]


def load_training_table():
    """training_flight_velocity tablosunu salt-okunur (mode=ro) olarak yükler."""
    if not DB_PATH.exists():
        print(f"ERROR [train_model.py]: Database not found at {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    con = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    df = pd.read_sql_query(
        """
        SELECT
            flight_obs_key,
            aircraft_key,
            target_observed_at,
            target_date_key,
            target_velocity,
            baro_altitude,
            local_hour,
            is_weekend,
            is_holiday,
            is_working_day,
            season,
            origin_country_clean
        FROM training_flight_velocity
        ORDER BY flight_obs_key
        """,
        con,
    )
    con.close()
    if df.empty:
        print("ERROR [train_model.py]: training_flight_velocity is empty.", file=sys.stderr)
        sys.exit(1)
    return df


def make_linear_pipeline(estimator):
    """Tüm ölçekleme, polinom genişletme ve one-hot encoding adımlarını tek Pipeline içinde toplar."""
    pre = ColumnTransformer(
        transformers=[
            (
                "alt_poly",
                Pipeline([
                    ("poly", PolynomialFeatures(degree=2, include_bias=False)),
                    ("scaler", StandardScaler()),
                ]),
                ["baro_altitude"],
            ),
            (
                "num",
                StandardScaler(),
                ["local_hour", "is_weekend", "is_holiday", "is_working_day"],
            ),
            (
                "cat",
                OneHotEncoder(handle_unknown="ignore", min_frequency=200),
                ["season", "origin_country_clean"],
            ),
        ],
        remainder="drop",
    )
    return Pipeline([("pre", pre), ("model", estimator)])


def make_hgb_pipeline(max_depth):
    """Week 12 ağaç ailesi (HistGradientBoostingRegressor) için tek Pipeline."""
    pre = ColumnTransformer(
        transformers=[
            (
                "num",
                "passthrough",
                ["baro_altitude", "local_hour", "is_weekend", "is_holiday", "is_working_day"],
            ),
            (
                "cat",
                OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1),
                ["season", "origin_country_clean"],
            ),
        ],
        remainder="drop",
    )
    est = HistGradientBoostingRegressor(
        loss="absolute_error",
        max_depth=max_depth,
        max_iter=100,
        learning_rate=0.08,
        random_state=SPLIT_SEED,
    )
    return Pipeline([("pre", pre), ("model", est)])


def fit_country_baseline(fit_df):
    """Yalnızca eğitim satırlarına fit edilen genel ve ülke bazlı ortalama hız."""
    overall_mean = float(fit_df["target_velocity"].mean())
    country_means = fit_df.groupby("origin_country_clean")["target_velocity"].mean().to_dict()
    return overall_mean, country_means


def predict_country_baseline(df, overall_mean, country_means):
    return df["origin_country_clean"].map(country_means).fillna(overall_mean).to_numpy(dtype=float)


def tune_on_group_cv(train_df, grid, builder_fn):
    """5-fold GroupKFold (aircraft_key) ile yalnızca training üzerinde hiperparametre seçer."""
    gkf = GroupKFold(n_splits=N_CV_FOLDS)
    X = train_df[FEATURE_COLS]
    y = train_df["target_velocity"].to_numpy(dtype=float)
    groups = train_df["aircraft_key"].to_numpy()

    scores = {}
    fold_stds = {}
    for val in grid:
        fold_maes = []
        for fit_idx, val_idx in gkf.split(X, y, groups):
            pipe = builder_fn(val)
            pipe.fit(X.iloc[fit_idx], y[fit_idx])
            pred = pipe.predict(X.iloc[val_idx])
            fold_maes.append(float(mean_absolute_error(y[val_idx], pred)))
        scores[val] = round(float(np.mean(fold_maes)), 4)
        fold_stds[val] = round(float(np.std(fold_maes)), 4)

    best_val = min(scores, key=scores.get)
    return best_val, scores, fold_stds[best_val]


def paired_bootstrap_by_unit(test_df, err_model, err_baseline, unit_col="aircraft_key", n=BOOTSTRAP_N, seed=BOOTSTRAP_SEED):
    """
    MAE(model) - MAE(baseline) farkı için bağımsız birim (aircraft_key) üzerinden
    vektörize eşleştirilmiş bootstrap (%95 güven aralığı).
    Negatif fark modelin daha düşük hata yaptığını gösterir.
    """
    rng = np.random.default_rng(seed)
    tmp = pd.DataFrame({
        "a": np.asarray(err_model, dtype=float),
        "b": np.asarray(err_baseline, dtype=float),
        "u": test_df[unit_col].to_numpy(),
    })
    grp = tmp.groupby("u", sort=False).agg(a_sum=("a", "sum"), b_sum=("b", "sum"), cnt=("a", "size"))
    a_sums = grp["a_sum"].to_numpy()
    b_sums = grp["b_sum"].to_numpy()
    counts = grp["cnt"].to_numpy()
    n_units = len(counts)

    diffs = np.empty(n, dtype=float)
    for i in range(n):
        idx = rng.integers(0, n_units, size=n_units)
        diffs[i] = (a_sums[idx].sum() - b_sums[idx].sum()) / counts[idx].sum()

    point_diff = float(tmp["a"].mean() - tmp["b"].mean())
    low, high = np.percentile(diffs, [2.5, 97.5])
    return round(point_diff, 3), round(float(low), 3), round(float(high), 3), int(n_units)


def main():
    parser = argparse.ArgumentParser(description="M7 Honest Model Training, Evaluation, and Model Card Writer.")
    parser.add_argument("--run-time", dest="run_time", default=None, help="Pipeline clock (ISO 8601 UTC)")
    parser.add_argument("--run-id", dest="run_id", default=None, help="Pipeline run_id from run_pipeline.py")
    args = parser.parse_args()

    t0 = time.perf_counter()
    _, run_iso = parse_run_time(args.run_time)
    run_id = args.run_id or os.getenv("PIPELINE_RUN_ID") or "manual_run"

    df = load_training_table()

    # 1. Entity-Held-Out Split (aircraft_key bazlı; aynı uçak asla iki tarafta yer almaz)
    gss = GroupShuffleSplit(n_splits=1, test_size=TEST_SIZE, random_state=SPLIT_SEED)
    train_idx, test_idx = next(gss.split(df, df["target_velocity"], df["aircraft_key"]))
    train_df = df.iloc[train_idx].reset_index(drop=True)
    test_df = df.iloc[test_idx].reset_index(drop=True)

    train_entities = set(train_df["aircraft_key"].unique())
    test_entities = set(test_df["aircraft_key"].unique())
    assert train_entities.isdisjoint(test_entities), "Entity leakage detected between train and test!"

    y_train = train_df["target_velocity"].to_numpy(dtype=float)
    y_test = test_df["target_velocity"].to_numpy(dtype=float)

    # 2. Baselines (yalnızca training satırlarına fit edilir)
    overall_mean, country_means = fit_country_baseline(train_df)

    gkf = GroupKFold(n_splits=N_CV_FOLDS)
    cv_overall, cv_country = [], []
    for fit_i, val_i in gkf.split(train_df, y_train, train_df["aircraft_key"]):
        om, cm = fit_country_baseline(train_df.iloc[fit_i])
        val_y = y_train[val_i]
        cv_overall.append(float(mean_absolute_error(val_y, np.full_like(val_y, om))))
        cv_country.append(float(mean_absolute_error(val_y, predict_country_baseline(train_df.iloc[val_i], om, cm))))

    pred_train_overall = np.full_like(y_train, overall_mean)
    pred_test_overall = np.full_like(y_test, overall_mean)
    pred_train_country = predict_country_baseline(train_df, overall_mean, country_means)
    pred_test_country = predict_country_baseline(test_df, overall_mean, country_means)

    mae_train_overall = round(float(mean_absolute_error(y_train, pred_train_overall)), 3)
    mae_test_overall = round(float(mean_absolute_error(y_test, pred_test_overall)), 3)
    mae_cv_overall = round(float(np.mean(cv_overall)), 3)

    mae_train_country = round(float(mean_absolute_error(y_train, pred_train_country)), 3)
    mae_test_country = round(float(mean_absolute_error(y_test, pred_test_country)), 3)
    mae_cv_country = round(float(np.mean(cv_country)), 3)

    # 3. Ceiling Hesabı (Yalnızca training satırları üzerinde, Bölüm 7.2)
    train_residual = y_train - pred_train_country
    r_alt = float(np.corrcoef(train_df["baro_altitude"].to_numpy(dtype=float), train_residual)[0, 1])
    ceiling_ratio = float(np.sqrt(max(0.0, 1.0 - r_alt ** 2)))
    implied_linear_ceiling_mae = round(mae_test_country * ceiling_ratio, 3)

    # 4. Modeller ve Dürüst Tuning (yalnızca training GroupKFold üzerinde)
    ridge_grid = [0.1, 1.0, 10.0, 100.0, 1000.0, 10000.0]
    best_ridge_alpha, ridge_cv_scores, ridge_cv_std = tune_on_group_cv(
        train_df, ridge_grid, lambda a: make_linear_pipeline(Ridge(alpha=a))
    )
    ridge_pipe = make_linear_pipeline(Ridge(alpha=best_ridge_alpha))
    ridge_pipe.fit(train_df[FEATURE_COLS], y_train)
    pred_train_ridge = ridge_pipe.predict(train_df[FEATURE_COLS])
    pred_test_ridge = ridge_pipe.predict(test_df[FEATURE_COLS])

    huber_grid = [0.01, 0.1, 1.0, 10.0]
    best_huber_alpha, huber_cv_scores, huber_cv_std = tune_on_group_cv(
        train_df, huber_grid, lambda a: make_linear_pipeline(HuberRegressor(alpha=a, max_iter=300))
    )
    huber_pipe = make_linear_pipeline(HuberRegressor(alpha=best_huber_alpha, max_iter=300))
    huber_pipe.fit(train_df[FEATURE_COLS], y_train)
    pred_train_huber = huber_pipe.predict(train_df[FEATURE_COLS])
    pred_test_huber = huber_pipe.predict(test_df[FEATURE_COLS])

    hgb_grid = [3, 5, 8]
    best_hgb_depth, hgb_cv_scores, hgb_cv_std = tune_on_group_cv(
        train_df, hgb_grid, lambda d: make_hgb_pipeline(max_depth=d)
    )
    hgb_pipe = make_hgb_pipeline(max_depth=best_hgb_depth)
    hgb_pipe.fit(train_df[FEATURE_COLS], y_train)
    pred_train_hgb = hgb_pipe.predict(train_df[FEATURE_COLS])
    pred_test_hgb = hgb_pipe.predict(test_df[FEATURE_COLS])

    # 5. En iyi modeli YALNIZCA CV MAE'ye göre seç (test setine bakmadan)
    candidates = {
        "ridge_poly2": {
            "cv_mae": ridge_cv_scores[best_ridge_alpha],
            "cv_std": ridge_cv_std,
            "train_mae": round(float(mean_absolute_error(y_train, pred_train_ridge)), 3),
            "test_mae_unguarded": round(float(mean_absolute_error(y_test, pred_test_ridge)), 3),
            "pipe": ridge_pipe,
            "pred_test": pred_test_ridge,
            "settings": {"alpha": best_ridge_alpha, "poly_degree": 2},
            "desc": "ColumnTransformer(Poly2+StandardScaler on baro_altitude, StandardScaler on time/calendar, OneHotEncoder on season/country) + Ridge",
        },
        "huber_poly2": {
            "cv_mae": huber_cv_scores[best_huber_alpha],
            "cv_std": huber_cv_std,
            "train_mae": round(float(mean_absolute_error(y_train, pred_train_huber)), 3),
            "test_mae_unguarded": round(float(mean_absolute_error(y_test, pred_test_huber)), 3),
            "pipe": huber_pipe,
            "pred_test": pred_test_huber,
            "settings": {"alpha": best_huber_alpha, "poly_degree": 2, "loss": "Huber"},
            "desc": "ColumnTransformer(Poly2+StandardScaler, OneHotEncoder) + HuberRegressor",
        },
        "hgb_mae": {
            "cv_mae": hgb_cv_scores[best_hgb_depth],
            "cv_std": hgb_cv_std,
            "train_mae": round(float(mean_absolute_error(y_train, pred_train_hgb)), 3),
            "test_mae_unguarded": round(float(mean_absolute_error(y_test, pred_test_hgb)), 3),
            "pipe": hgb_pipe,
            "pred_test": pred_test_hgb,
            "settings": {"max_depth": best_hgb_depth, "max_iter": 100, "learning_rate": 0.08, "loss": "absolute_error", "random_state": SPLIT_SEED},
            "desc": "ColumnTransformer(OrdinalEncoder on season/country) + HistGradientBoostingRegressor(loss='absolute_error')",
        },
    }

    best_name = min(candidates, key=lambda k: candidates[k]["cv_mae"])
    best_info = candidates[best_name]

    # 6. Out-of-Range Guard (Bölüm 6.2): eğitim baro_altitude [min, max] aralığı dışına düşenlerde baseline'a dön
    alt_min = float(train_df["baro_altitude"].min())
    alt_max = float(train_df["baro_altitude"].max())
    oob_mask = (test_df["baro_altitude"] < alt_min) | (test_df["baro_altitude"] > alt_max)
    fallback_count = int(oob_mask.sum())

    pred_test_guarded = best_info["pred_test"].copy()
    pred_test_guarded[oob_mask.to_numpy()] = pred_test_country[oob_mask.to_numpy()]
    best_test_mae_guarded = round(float(mean_absolute_error(y_test, pred_test_guarded)), 3)

    # 7. Paired Bootstrap (en iyi guarded model vs en iyi baseline = country_training_mean)
    err_best = np.abs(y_test - pred_test_guarded)
    err_base = np.abs(y_test - pred_test_country)
    diff_mae, ci_low, ci_high, n_boot_units = paired_bootstrap_by_unit(
        test_df, err_best, err_base, unit_col="aircraft_key", n=BOOTSTRAP_N, seed=BOOTSTRAP_SEED
    )

    # Ayrıca Week 11 Ridge vs country_training_mean karşılaştırması
    err_ridge = np.abs(y_test - pred_test_ridge)
    ridge_diff, ridge_lo, ridge_hi, _ = paired_bootstrap_by_unit(
        test_df, err_ridge, err_base, unit_col="aircraft_key", n=BOOTSTRAP_N, seed=BOOTSTRAP_SEED
    )

    # 8. Model ve Model Kartı Kaydı
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model_name": best_name,
            "pipeline": best_info["pipe"],
            "guard_alt_min": alt_min,
            "guard_alt_max": alt_max,
            "fallback_overall_mean": overall_mean,
            "fallback_country_means": country_means,
        },
        MODEL_JOBLIB_PATH,
    )

    card = {
        "target": "Airborne ground velocity in m/s (target_velocity) for trusted airborne observations (is_airborne=1, is_trusted_velocity=1, is_trusted_altitude=1)",
        "unit": "One row = one trusted airborne flight state observation (flight_obs_key); independent evaluation entity = aircraft_key",
        "prediction_time": "At ADS-B telemetry arrival (observed_at) for an unseen aircraft (entity-held-out)",
        "built_from_run_id": run_id,
        "trained_at": run_iso,
        "split": {
            "strategy": "Entity-held-out GroupShuffleSplit on aircraft_key (80% train / 20% test, random_state=42)",
            "training_rows": int(len(train_df)),
            "test_rows": int(len(test_df)),
            "training_entities": int(len(train_entities)),
            "test_entities": int(len(test_entities)),
            "training_window": [str(train_df["target_observed_at"].min()), str(train_df["target_observed_at"].max())],
            "test_window": [str(test_df["target_observed_at"].min()), str(test_df["target_observed_at"].max())],
        },
        "features": FEATURE_COLS,
        "model": f"{best_name}: {best_info['desc']}",
        "settings": best_info["settings"],
        "settings_chosen_by": (
            f"5-fold GroupKFold over training aircraft_key (no test rows touched). "
            f"Grids: Ridge alpha={ridge_grid} -> {best_ridge_alpha} (CV MAE {ridge_cv_scores[best_ridge_alpha]}); "
            f"Huber alpha={huber_grid} -> {best_huber_alpha} (CV MAE {huber_cv_scores[best_huber_alpha]}); "
            f"HGB max_depth={hgb_grid} -> {best_hgb_depth} (CV MAE {hgb_cv_scores[best_hgb_depth]}). "
            f"Selected {best_name} by lowest training CV MAE."
        ),
        "cv_grids": {
            "ridge_poly2": {str(k): v for k, v in ridge_cv_scores.items()},
            "huber_poly2": {str(k): v for k, v in huber_cv_scores.items()},
            "hgb_mae": {str(k): v for k, v in hgb_cv_scores.items()},
        },
        "baselines": {
            "overall_training_mean": round(overall_mean, 3),
            "country_training_mean": f"Per-country mean fitted on {len(train_df):,} training rows ({len(country_means)} countries; fallback={overall_mean:.3f} m/s)",
        },
        "metrics": {
            "metric": "MAE (m/s)",
            "final_test": {
                "overall_training_mean": mae_test_overall,
                "country_training_mean": mae_test_country,
                "ridge_poly2": candidates["ridge_poly2"]["test_mae_unguarded"],
                "huber_poly2": candidates["huber_poly2"]["test_mae_unguarded"],
                "hgb_mae": candidates["hgb_mae"]["test_mae_unguarded"],
                "selected_model_guarded": best_test_mae_guarded,
            },
            "training": {
                "overall_training_mean": mae_train_overall,
                "country_training_mean": mae_train_country,
                "ridge_poly2": candidates["ridge_poly2"]["train_mae"],
                "huber_poly2": candidates["huber_poly2"]["train_mae"],
                "hgb_mae": candidates["hgb_mae"]["train_mae"],
            },
            "development_5fold_group_cv": {
                "overall_training_mean": mae_cv_overall,
                "country_training_mean": mae_cv_country,
                "ridge_poly2": candidates["ridge_poly2"]["cv_mae"],
                "huber_poly2": candidates["huber_poly2"]["cv_mae"],
                "hgb_mae": candidates["hgb_mae"]["cv_mae"],
            },
            "cv_fold_std": {
                "ridge_poly2": ridge_cv_std,
                "huber_poly2": huber_cv_std,
                "hgb_mae": hgb_cv_std,
            },
        },
        "ceiling": {
            "method": "Correlation of strongest feature (baro_altitude) with training target residual (target_velocity - country_training_mean)",
            "train_corr_r": round(r_alt, 4),
            "sqrt_1_minus_r2": round(ceiling_ratio, 4),
            "implied_single_feature_linear_floor_mae": implied_linear_ceiling_mae,
        },
        "uncertainty": (
            f"{best_name} (guarded) - country_training_mean, paired bootstrap over {n_boot_units:,} "
            f"test aircraft_key units ({BOOTSTRAP_N:,} resamples, seed={BOOTSTRAP_SEED}): "
            f"{diff_mae:+.3f} m/s [{ci_low:+.3f}, {ci_high:+.3f}]"
        ),
        "uncertainty_details": {
            "selected_vs_best_baseline": {"diff": diff_mae, "ci_95": [ci_low, ci_high], "units": n_boot_units},
            "ridge_vs_best_baseline": {"diff": ridge_diff, "ci_95": [ridge_lo, ridge_hi], "units": n_boot_units},
        },
        "guard": (
            f"Fall back to country_training_mean when baro_altitude is outside training range "
            f"[{alt_min:.1f}, {alt_max:.1f}] m; {fallback_count} of {len(test_df):,} test rows fell back."
        ),
        "known_limits": (
            "OpenSky /states/all lacks aircraft model/engine class (jet vs turboprop vs light piston) and upper-air wind vectors "
            "(headwind/tailwind at cruise altitude), which explain the remaining irreducible velocity error."
        ),
    }

    with open(MODEL_CARD_PATH, "w", encoding="utf-8") as f:
        json.dump(card, f, indent=2)

    elapsed = time.perf_counter() - t0
    print(f"run_time:         {run_iso}")
    print(f"built_from_run:   {run_id}")
    print(f"split:            train={len(train_df):,} rows ({len(train_entities):,} aircraft) | test={len(test_df):,} rows ({len(test_entities):,} aircraft)")
    print(f"baselines (MAE):  overall={mae_test_overall:.3f} | country={mae_test_country:.3f} m/s")
    print(f"models (MAE):     ridge={candidates['ridge_poly2']['test_mae_unguarded']:.3f} | huber={candidates['huber_poly2']['test_mae_unguarded']:.3f} | hgb={candidates['hgb_mae']['test_mae_unguarded']:.3f} m/s")
    print(f"selected:         {best_name} (guarded test MAE={best_test_mae_guarded:.3f} m/s, guard fallbacks={fallback_count})")
    print(f"uncertainty:      {card['uncertainty']}")
    print(f"card written:     {MODEL_CARD_PATH.relative_to(BASE_DIR)} ({elapsed:.2f}s)")
    print("STATUS: COMPLETE")


if __name__ == "__main__":
    main()