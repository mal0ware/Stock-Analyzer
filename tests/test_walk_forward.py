"""
Tests for the walk-forward evaluation in ml/evaluate.py: no look-ahead in the
splits or the persistence baseline, and baselines/metrics on tiny inputs.
"""

import os
import sys

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ml.evaluate import (
    FIXTURE_PATH,
    accuracy,
    balanced_accuracy,
    block_bootstrap,
    build_dataset,
    evaluate,
    load_panel,
    majority_baseline,
    make_synthetic_panel,
    markdown_table,
    persistence_baseline,
    stratified_random_baseline,
    walk_forward_splits,
    wilson_interval,
)
from ml.trend import HORIZON_DAYS, _label_trend


@pytest.fixture(scope="module")
def small_panel():
    return make_synthetic_panel(symbols=("AAA", "BBB"), n_days=220, seed=3)


@pytest.fixture(scope="module")
def small_data(small_panel):
    return build_dataset(small_panel)


# ---------------------------------------------------------------------------
# Splits: no look-ahead, no shuffling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("window", ["expanding", "rolling"])
@pytest.mark.parametrize("gap", [0, 5, HORIZON_DAYS])
def test_every_test_row_is_after_train_plus_gap(small_data, window, gap):
    uniq = np.array(sorted(small_data["date"].unique()))
    pos = np.searchsorted(uniq, small_data["date"].to_numpy())
    folds = walk_forward_splits(small_data["date"], small_data["label_end"],
                                n_folds=4, gap=gap, window=window)
    assert len(folds) == 4
    for f in folds:
        train_pos = pos[f.train_idx]
        test_pos = pos[f.test_idx]
        # Every test date is later than every train date plus the gap.
        assert test_pos.min() > train_pos.max() + gap
        # No training label looks into (or past) the test block.
        train_label_end = small_data["label_end"].to_numpy()[f.train_idx]
        assert (train_label_end < small_data["date"].to_numpy()[f.test_idx].min()).all()
        assert set(f.train_idx).isdisjoint(f.test_idx)


def test_folds_move_forward_without_overlap(small_data):
    folds = walk_forward_splits(small_data["date"], small_data["label_end"], n_folds=4)
    for a, b in zip(folds, folds[1:], strict=False):
        assert a.test_end < b.test_start
        # Expanding window: training only grows.
        assert set(a.train_idx) <= set(b.train_idx)
    # Indices come back in data order, never shuffled.
    for f in folds:
        assert (np.diff(f.train_idx) > 0).all()
        assert (np.diff(f.test_idx) > 0).all()


def test_rolling_window_caps_training_length(small_data):
    uniq = np.array(sorted(small_data["date"].unique()))
    pos = np.searchsorted(uniq, small_data["date"].to_numpy())
    folds = walk_forward_splits(small_data["date"], small_data["label_end"], n_folds=3,
                                window="rolling", train_days=30)
    for f in folds:
        span = pos[f.train_idx].max() - pos[f.train_idx].min() + 1
        assert span <= 30


def test_label_end_is_purged_even_with_zero_gap():
    # Two dates per day-step, labels end 3 dates later. With gap=0 the
    # last 3 dates before the test block must still be dropped from training.
    dates = pd.bdate_range("2024-01-01", periods=40)
    label_end = dates.to_series().shift(-3).bfill().to_numpy()
    folds = walk_forward_splits(dates, label_end, n_folds=2, gap=0, min_train_days=10)
    for f in folds:
        assert pd.Timestamp(label_end[f.train_idx].max()) < f.test_start


def test_too_many_folds_raises(small_data):
    with pytest.raises(ValueError):
        walk_forward_splits(small_data["date"], small_data["label_end"], n_folds=1000)


# ---------------------------------------------------------------------------
# Dataset: features and persistence use only the past
# ---------------------------------------------------------------------------

def test_persistence_is_label_from_horizon_days_earlier(small_data):
    for _, g in small_data.groupby("symbol"):
        g = g.reset_index(drop=True)
        # Rows are consecutive trading days, so row i - h is h days earlier.
        expected = g["label"].shift(HORIZON_DAYS).dropna().astype(int).to_numpy()
        got = g["persistence"].to_numpy()[HORIZON_DAYS:]
        np.testing.assert_array_equal(got, expected)


def test_changing_future_prices_does_not_change_past_rows(small_panel):
    base = build_dataset(small_panel)
    cutoff = pd.Timestamp(sorted(small_panel["date"].unique())[150])
    shocked = small_panel.copy()
    later = pd.to_datetime(shocked["date"]) > cutoff
    rng = np.random.default_rng(1)
    factor = rng.uniform(0.5, 1.5, size=later.sum())
    for col in ("open", "high", "low", "close"):
        shocked.loc[later, col] = shocked.loc[later, col] * factor
    shocked.loc[later, "volume"] = shocked.loc[later, "volume"] * 3
    moved = build_dataset(shocked)

    key = ["date", "symbol"]
    merged = base.merge(moved, on=key, suffixes=("_a", "_b"))
    past = merged[merged["date"] <= cutoff]
    assert len(past) > 0
    from ml.trend import FEATURE_COLS
    for col in FEATURE_COLS:
        np.testing.assert_allclose(past[f"{col}_a"], past[f"{col}_b"], rtol=1e-12, atol=1e-12)
    np.testing.assert_array_equal(past["persistence_a"], past["persistence_b"])
    known = past[past["label_end_a"] <= cutoff]
    np.testing.assert_array_equal(known["label_a"], known["label_b"])


def test_label_end_is_horizon_trading_days_ahead(small_data):
    for _, g in small_data.groupby("symbol"):
        all_dates = list(g["date"]) + list(g["label_end"])
        uniq = sorted(set(all_dates))
        pos = {d: i for i, d in enumerate(uniq)}
        gaps = [pos[e] - pos[d] for d, e in zip(g["date"], g["label_end"], strict=True)]
        assert set(gaps) == {HORIZON_DAYS}


# ---------------------------------------------------------------------------
# Baselines and metrics on hand-checked inputs
# ---------------------------------------------------------------------------

def test_majority_baseline():
    np.testing.assert_array_equal(majority_baseline(np.array([2, 2, 3, 1, 2, 3]), 4), [2, 2, 2, 2])
    # Ties go to the lower label index.
    np.testing.assert_array_equal(majority_baseline(np.array([4, 0, 4, 0]), 2), [0, 0])


def test_persistence_baseline_on_tiny_series():
    # 70 flat bars then a 10% jump: with a 10-day horizon the trailing return
    # is +10% (strong_uptrend) for exactly 10 rows after the jump, and the
    # true labels are strong_uptrend for the 10 rows before it.
    n = 90
    wiggle = 0.01 * (-1.0) ** np.arange(n)  # keeps RSI defined (needs gains and losses)
    close = np.where(np.arange(n) < 70, 100.0, 110.0) + wiggle
    dates = pd.bdate_range("2024-01-01", periods=n)
    rng = np.random.default_rng(0)
    panel = pd.DataFrame({
        "date": dates, "symbol": "TINY",
        "open": close, "high": close * 1.001, "low": close * 0.999, "close": close,
        "volume": rng.integers(1_000, 2_000, n),
    })
    data = build_dataset(panel).set_index("date")
    trailing = pd.Series(close, index=dates) / pd.Series(close, index=dates).shift(HORIZON_DAYS) * 100 - 100
    expected = trailing.reindex(data.index).apply(_label_trend)
    np.testing.assert_array_equal(persistence_baseline(data["persistence"].to_numpy()), expected.to_numpy())
    assert (data.loc[dates[70]:dates[79], "persistence"] == 4).all()
    assert (data.loc[dates[80]:, "persistence"] == 2).all()
    assert (data.loc[dates[60]:dates[69], "label"] == 4).all()
    # Persistence equals the label from exactly 10 rows earlier.
    np.testing.assert_array_equal(
        data["persistence"].to_numpy()[HORIZON_DAYS:], data["label"].to_numpy()[:-HORIZON_DAYS]
    )


def test_stratified_random_follows_training_mix():
    rng = np.random.default_rng(0)
    y_train = np.array([1] * 30 + [3] * 70)
    draws = stratified_random_baseline(y_train, 20_000, rng)
    assert set(np.unique(draws)) == {1, 3}
    assert abs((draws == 3).mean() - 0.7) < 0.02


def test_accuracy_and_balanced_accuracy():
    y_true = np.array([0, 0, 0, 1])
    y_pred = np.array([0, 0, 0, 0])
    assert accuracy(y_true, y_pred) == 0.75
    assert balanced_accuracy(y_true, y_pred) == 0.5
    # Perfect predictions give 1.0 on both.
    assert balanced_accuracy(np.array([2, 4, 4]), np.array([2, 4, 4])) == 1.0


def test_wilson_interval():
    lo, hi = wilson_interval(50, 100)
    assert lo < 0.5 < hi
    assert abs(lo - 0.4038) < 1e-3 and abs(hi - 0.5962) < 1e-3
    assert wilson_interval(0, 10)[0] == 0.0
    assert wilson_interval(10, 10)[1] == 1.0


def test_block_bootstrap_brackets_point_estimate():
    rng = np.random.default_rng(0)
    date_pos = np.repeat(np.arange(200), 3)
    y = rng.integers(0, 5, size=len(date_pos))
    good = np.where(rng.random(len(y)) < 0.6, y, (y + 1) % 5)
    bad = (y + 1) % 5
    out = block_bootstrap(date_pos, y, {"m": good, "b": bad}, block=10, n_boot=300, seed=0, reference="m")
    lo, hi = out["accuracy"]["m"]
    assert lo <= accuracy(y, good) <= hi
    assert out["accuracy"]["b"] == [0.0, 0.0]
    assert out["m_minus"]["b"]["share_of_resamples_model_ahead"] == 1.0


# ---------------------------------------------------------------------------
# End to end on a tiny panel (small model so it stays fast)
# ---------------------------------------------------------------------------

def test_evaluate_end_to_end(small_data):
    params = {"n_estimators": 3, "max_depth": 2, "learning_rate": 0.3}
    result = evaluate(small_data, params=params, n_folds=3, n_boot=50)
    assert len(result["folds"]) == 3
    names = {"gradient_boosting", "rule_based", "majority", "persistence", "stratified_random"}
    assert set(result["overall"]) == names
    n_test = sum(f["test_rows"] for f in result["folds"])
    for o in result["overall"].values():
        assert o["n"] == n_test
        assert sum(o["true_counts"].values()) == n_test
        assert sum(o["pred_counts"].values()) == n_test
        assert 0.0 <= o["balanced_accuracy"] <= 1.0
        lo, hi = o["accuracy_wilson95"]
        assert lo <= o["accuracy"] <= hi
    # Majority baseline predicts a single class per fold.
    for f in result["folds"]:
        assert sum(1 for c in f["scores"]["majority"]["pred_counts"].values() if c) == 1
    assert "Baseline: persistence" in markdown_table(result)


def test_committed_fixture_matches_generator():
    committed = load_panel(FIXTURE_PATH)
    fresh = make_synthetic_panel()
    fresh["date"] = pd.to_datetime(fresh["date"])
    fresh = fresh.sort_values(["symbol", "date"]).reset_index(drop=True)
    pd.testing.assert_frame_equal(committed, fresh, check_dtype=False)
