"""
Walk-forward evaluation of the trend classifier against naive baselines.

The accuracy that ``ml.trend.train`` reports comes from stratified K-fold
cross-validation, which shuffles rows across time. Labels look 10 days ahead
and neighbouring rows overlap, so a shuffled split trains on the future of
its own validation rows. This module measures the model the honest way:

* Rows are ordered by date. Each fold trains on the past and tests on the
  block of dates that follows. Nothing is shuffled.
* Between the last training date and the first test date there is a gap of
  ``gap`` trading days (default: the label horizon). On top of that, a
  training row is only used if its label was already known (its 10-day
  look-ahead ended) before the test block starts.
* The window is expanding (train on everything before the gap) or rolling
  (train on the most recent ``train_days`` dates only).

Every fold scores the from-scratch gradient-boosting model (retrained on that
fold's past, with the same class weighting as ``train``), the rule-based
fallback the app uses when no model is loaded, and three baselines:

* majority: always predict the most common label in the training fold;
* persistence: predict that the coming 10-day bucket equals the last one
  that has fully played out, i.e. the bucket of the trailing 10-day return.
  This is "tomorrow's label equals today's" in the only form that is known
  at prediction time: the label of a row dated t needs prices up to t+10,
  so the most recent label we can see on day t is the one dated t-10;
* stratified random: draw labels from the training fold's class mix.

Reported per fold and overall: accuracy, balanced accuracy (mean per-class
recall), macro F1, true and predicted counts per class. Overall figures carry
a 95% Wilson interval for accuracy (assumes independent rows, so it is too
narrow here) and a moving-block bootstrap over test dates, which respects the
overlap between neighbouring labels. The bootstrap also gives an interval for
"model accuracy minus each baseline's accuracy".

Usage::

    python -m ml.evaluate                       # committed synthetic fixture
    python -m ml.evaluate --data prices.csv     # long CSV: date,symbol,open,high,low,close,volume
    python -m ml.evaluate --quick --markdown    # faster model, print README table
    python -m ml.evaluate --make-fixture PATH   # regenerate the synthetic fixture

No network access is used. Real market data must be supplied as a CSV.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from .gradient_boosting import GradientBoostingClassifier
from .trend import (
    _QUICK_PARAMS,
    FEATURE_COLS,
    HORIZON_DAYS,
    LABELS,
    METRICS_PATH,
    TrendClassifier,
    _compute_class_weights,
    _label_trend,
    build_labelled_frame,
)

N_CLASSES = len(LABELS)
FIXTURE_PATH = Path(__file__).parent / "data" / "fixtures" / "synthetic_ohlcv.csv"
REPORT_DIR = Path(__file__).parent / "reports"

MODEL_NAME = "gradient_boosting"
RULE_NAME = "rule_based"
BASELINE_NAMES = ("majority", "persistence", "stratified_random")
OHLCV_COLS = ["open", "high", "low", "close", "volume"]


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

def load_panel(path: str | Path) -> pd.DataFrame:
    """Load a long-format OHLCV CSV (date, symbol, open, high, low, close, volume)."""
    panel = pd.read_csv(path)
    panel.columns = [c.strip().lower() for c in panel.columns]
    missing = {"date", "symbol", *OHLCV_COLS} - set(panel.columns)
    if missing:
        raise ValueError(f"{path}: missing columns {sorted(missing)}")
    panel["date"] = pd.to_datetime(panel["date"])
    return panel.sort_values(["symbol", "date"]).reset_index(drop=True)


def build_dataset(panel: pd.DataFrame, horizon: int = HORIZON_DAYS) -> pd.DataFrame:
    """Turn a long OHLCV panel into one row per (symbol, date) with features,
    the true label, the persistence prediction and the label's end date.

    ``label_end`` is the date of the bar the label looks ahead to; a row's
    label is unknown before that date. ``persistence`` is the bucket of the
    trailing ``horizon``-bar return, which uses only prices up to the row's
    own date.
    """
    panel = panel.assign(date=pd.to_datetime(panel["date"]))
    parts = []
    for sym, g in panel.groupby("symbol", sort=True):
        g = g.sort_values("date").set_index("date")[OHLCV_COLS].astype(float)
        if len(g) < 60 + horizon:
            continue
        dates = g.index
        trailing = g["close"] / g["close"].shift(horizon) * 100 - 100
        label_end = pd.Series(dates, index=dates).shift(-horizon)

        frame = build_labelled_frame(g, horizon)
        if frame.empty:
            continue
        frame = frame[FEATURE_COLS + ["future_return", "label"]].copy()
        frame["persistence"] = trailing.reindex(frame.index).apply(_label_trend).astype(int)
        frame["label_end"] = label_end.reindex(frame.index)
        frame["symbol"] = sym
        parts.append(frame.reset_index().rename(columns={"index": "date"}))

    if not parts:
        raise ValueError("No symbol had enough history to build a dataset")
    data = pd.concat(parts, ignore_index=True)
    return data.sort_values(["date", "symbol"]).reset_index(drop=True)


def make_synthetic_panel(
    symbols: tuple[str, ...] = ("SYNA", "SYNB", "SYNC", "SYND"),
    n_days: int = 560,
    seed: int = 7,
) -> pd.DataFrame:
    """Deterministic synthetic OHLCV panel used as the committed fixture.

    Daily log returns follow a GARCH(1,1)-style process (volatility clusters,
    no predictable drift). It exists to exercise the harness offline. It is
    not market data and its scores say nothing about real stocks.
    """
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_days)
    rows = []
    for sym in symbols:
        omega, alpha, beta = 2e-6, 0.08, 0.9
        var = omega / (1 - alpha - beta)
        r_prev = 0.0
        price = float(rng.uniform(40, 300))
        base_vol = float(rng.uniform(2e6, 2e7))
        for d in dates:
            var = omega + alpha * r_prev**2 + beta * var
            r = 0.0003 + math.sqrt(var) * rng.standard_normal()
            open_ = price * math.exp(0.3 * math.sqrt(var) * rng.standard_normal())
            price = price * math.exp(r)
            hi = max(open_, price) * math.exp(abs(0.5 * math.sqrt(var) * rng.standard_normal()))
            lo = min(open_, price) * math.exp(-abs(0.5 * math.sqrt(var) * rng.standard_normal()))
            vol = base_vol * math.exp(0.3 * rng.standard_normal() + 8 * abs(r))
            rows.append((d.date().isoformat(), sym, round(open_, 4), round(hi, 4),
                         round(lo, 4), round(price, 4), int(vol)))
            r_prev = r
    return pd.DataFrame(rows, columns=["date", "symbol", *OHLCV_COLS])


# ---------------------------------------------------------------------------
# Walk-forward splits
# ---------------------------------------------------------------------------

@dataclass
class Fold:
    index: int
    train_idx: np.ndarray
    test_idx: np.ndarray
    train_start: pd.Timestamp
    train_end: pd.Timestamp
    test_start: pd.Timestamp
    test_end: pd.Timestamp


def walk_forward_splits(
    dates: pd.Series | np.ndarray,
    label_end: pd.Series | np.ndarray,
    n_folds: int = 5,
    gap: int = HORIZON_DAYS,
    min_train_days: int | None = None,
    window: str = "expanding",
    train_days: int | None = None,
) -> list[Fold]:
    """Time-ordered folds over the unique dates of a pooled panel.

    The dates after the first ``min_train_days + gap`` are cut into
    ``n_folds`` consecutive test blocks. For a test block starting at date
    position ``s``, a row is in the training set only if its date position is
    below ``s - gap`` and its label ended strictly before the test block's
    first date. ``window="rolling"`` also drops rows older than
    ``train_days`` dates before the gap. Row order is never shuffled.
    """
    if window not in ("expanding", "rolling"):
        raise ValueError("window must be 'expanding' or 'rolling'")
    if gap < 0 or n_folds < 1:
        raise ValueError("gap must be >= 0 and n_folds >= 1")

    dates = pd.to_datetime(pd.Series(np.asarray(dates)))
    label_end = pd.to_datetime(pd.Series(np.asarray(label_end)))
    uniq = np.array(sorted(dates.unique()))
    n_dates = len(uniq)
    pos = np.searchsorted(uniq, dates.to_numpy())

    if min_train_days is None:
        min_train_days = max(n_dates // (n_folds + 1), 1)
    if window == "rolling" and train_days is None:
        train_days = min_train_days

    test_days = (n_dates - min_train_days - gap) // n_folds
    if test_days < 1:
        raise ValueError(
            f"Not enough dates ({n_dates}) for {n_folds} folds with "
            f"min_train_days={min_train_days} and gap={gap}"
        )

    folds = []
    label_end_np = label_end.to_numpy()
    for k in range(n_folds):
        start = min_train_days + gap + k * test_days
        stop = start + test_days if k < n_folds - 1 else n_dates
        test_first_date = uniq[start]
        train_mask = (pos < start - gap) & (label_end_np < test_first_date)
        if window == "rolling":
            assert train_days is not None
            train_mask &= pos >= start - gap - train_days
        test_mask = (pos >= start) & (pos < stop)
        train_idx = np.flatnonzero(train_mask)
        test_idx = np.flatnonzero(test_mask)
        if len(train_idx) == 0 or len(test_idx) == 0:
            raise ValueError(f"Fold {k} is empty; use fewer folds or a smaller gap")
        folds.append(Fold(
            index=k,
            train_idx=train_idx,
            test_idx=test_idx,
            train_start=pd.Timestamp(uniq[pos[train_idx].min()]),
            train_end=pd.Timestamp(uniq[pos[train_idx].max()]),
            test_start=pd.Timestamp(test_first_date),
            test_end=pd.Timestamp(uniq[stop - 1]),
        ))
    return folds


# ---------------------------------------------------------------------------
# Baselines
# ---------------------------------------------------------------------------

def majority_baseline(y_train: np.ndarray, n_test: int) -> np.ndarray:
    """Predict the most frequent training label (lowest label index on ties)."""
    counts = np.bincount(np.asarray(y_train, dtype=int), minlength=N_CLASSES)
    return np.full(n_test, int(np.argmax(counts)), dtype=int)


def persistence_baseline(trailing_labels: np.ndarray) -> np.ndarray:
    """Predict that the next bucket equals the last fully realised one."""
    return np.asarray(trailing_labels, dtype=int)


def stratified_random_baseline(y_train: np.ndarray, n_test: int, rng: np.random.Generator) -> np.ndarray:
    """Draw labels at random with the training fold's class frequencies."""
    counts = np.bincount(np.asarray(y_train, dtype=int), minlength=N_CLASSES).astype(float)
    return rng.choice(N_CLASSES, size=n_test, p=counts / counts.sum())


def rule_based_predictions(features: pd.DataFrame) -> np.ndarray:
    """Run the app's rule-based fallback row by row (it reads the last row)."""
    clf = TrendClassifier()
    out = np.empty(len(features), dtype=int)
    for i in range(len(features)):
        trend = clf._rule_based_fallback(features.iloc[i : i + 1])["trend"]
        out[i] = LABELS.index(trend)
    return out


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def confusion(y_true: np.ndarray, y_pred: np.ndarray) -> np.ndarray:
    cm = np.zeros((N_CLASSES, N_CLASSES), dtype=int)
    np.add.at(cm, (np.asarray(y_true, dtype=int), np.asarray(y_pred, dtype=int)), 1)
    return cm


def accuracy(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    return float(np.mean(np.asarray(y_true) == np.asarray(y_pred)))


def balanced_accuracy(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Mean recall over the classes that occur in ``y_true``."""
    cm = confusion(y_true, y_pred)
    support = cm.sum(axis=1)
    present = support > 0
    return float(np.mean(np.diag(cm)[present] / support[present]))


def macro_f1(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Mean F1 over classes that occur in ``y_true`` or ``y_pred``."""
    cm = confusion(y_true, y_pred)
    tp = np.diag(cm).astype(float)
    pred_n = cm.sum(axis=0)
    true_n = cm.sum(axis=1)
    seen = (pred_n + true_n) > 0
    f1 = np.where(seen, 2 * tp / np.maximum(pred_n + true_n, 1), 0.0)
    return float(f1[seen].mean())


def wilson_interval(successes: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    if n == 0:
        return (0.0, 1.0)
    p = successes / n
    denom = 1 + z**2 / n
    centre = (p + z**2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2)) / denom
    lo = 0.0 if successes == 0 else max(0.0, centre - half)
    hi = 1.0 if successes == n else min(1.0, centre + half)
    return (lo, hi)


def score(y_true: np.ndarray, y_pred: np.ndarray) -> dict:
    cm = confusion(y_true, y_pred)
    return {
        "n": int(len(y_true)),
        "accuracy": accuracy(y_true, y_pred),
        "balanced_accuracy": balanced_accuracy(y_true, y_pred),
        "macro_f1": macro_f1(y_true, y_pred),
        "true_counts": {LABELS[i]: int(c) for i, c in enumerate(cm.sum(axis=1))},
        "pred_counts": {LABELS[i]: int(c) for i, c in enumerate(cm.sum(axis=0))},
    }


def block_bootstrap(
    date_pos: np.ndarray,
    y_true: np.ndarray,
    preds: dict[str, np.ndarray],
    block: int,
    n_boot: int,
    seed: int,
    reference: str,
) -> dict:
    """Moving-block bootstrap over test dates.

    Resamples runs of ``block`` consecutive test dates (with every symbol's
    row on those dates), so the overlap between neighbouring 10-day labels
    is kept inside each block. Returns 2.5/97.5 percentiles of accuracy and
    balanced accuracy for each predictor, and of ``reference`` accuracy
    minus every other predictor's accuracy.
    """
    uniq, inv = np.unique(date_pos, return_inverse=True)
    m = len(uniq)
    block = max(1, min(block, m))
    n_blocks = math.ceil(m / block)
    y_true = np.asarray(y_true, dtype=int)

    n_per_date = np.bincount(inv, minlength=m).astype(float)
    true_by_class = np.zeros((m, N_CLASSES))
    np.add.at(true_by_class, (inv, y_true), 1)
    correct = {}
    correct_by_class = {}
    for name, p in preds.items():
        hit = (np.asarray(p) == y_true).astype(float)
        correct[name] = np.bincount(inv, weights=hit, minlength=m)
        cbc = np.zeros((m, N_CLASSES))
        np.add.at(cbc, (inv, y_true), hit)
        correct_by_class[name] = cbc

    rng = np.random.default_rng(seed)
    acc_samples = {name: np.empty(n_boot) for name in preds}
    bal_samples = {name: np.empty(n_boot) for name in preds}
    for b in range(n_boot):
        starts = rng.integers(0, m - block + 1, size=n_blocks)
        chosen = (starts[:, None] + np.arange(block)[None, :]).ravel()[:m]
        w = np.bincount(chosen, minlength=m).astype(float)
        n = w @ n_per_date
        support = w @ true_by_class
        present = support > 0
        for name in preds:
            acc_samples[name][b] = (w @ correct[name]) / n
            rec = (w @ correct_by_class[name])[present] / support[present]
            bal_samples[name][b] = rec.mean()

    def ci(x: np.ndarray) -> list[float]:
        lo, hi = np.percentile(x, [2.5, 97.5])
        return [float(lo), float(hi)]

    out: dict = {
        "method": f"moving-block bootstrap over test dates, block={block} dates, n_boot={n_boot}",
        "accuracy": {name: ci(v) for name, v in acc_samples.items()},
        "balanced_accuracy": {name: ci(v) for name, v in bal_samples.items()},
        f"{reference}_minus": {},
    }
    for name in preds:
        if name == reference:
            continue
        diff = acc_samples[reference] - acc_samples[name]
        out[f"{reference}_minus"][name] = {
            "accuracy_diff_ci": ci(diff),
            "share_of_resamples_model_ahead": float(np.mean(diff > 0)),
        }
    return out


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def default_params() -> dict:
    """Hyperparameters of the committed model (from metrics.json), else quick defaults."""
    try:
        with open(METRICS_PATH) as f:
            best = json.load(f)["best_hyperparameters"]
        return {
            "n_estimators": int(best["n_estimators"]),
            "max_depth": int(best["max_depth"]),
            "learning_rate": float(best["learning_rate"]),
        }
    except (OSError, KeyError, ValueError):
        return dict(_QUICK_PARAMS)


def evaluate(
    data: pd.DataFrame,
    params: dict | None = None,
    n_folds: int = 5,
    gap: int = HORIZON_DAYS,
    window: str = "expanding",
    min_train_days: int | None = None,
    train_days: int | None = None,
    n_boot: int = 1000,
    seed: int = 0,
    progress: bool = False,
) -> dict:
    """Run the walk-forward evaluation on a dataset from :func:`build_dataset`."""
    params = dict(params or default_params())
    folds = walk_forward_splits(
        data["date"], data["label_end"], n_folds=n_folds, gap=gap,
        min_train_days=min_train_days, window=window, train_days=train_days,
    )
    X = data[FEATURE_COLS].to_numpy(dtype=np.float64)
    y = data["label"].to_numpy(dtype=int)
    rule_all = rule_based_predictions(data[FEATURE_COLS])
    rng = np.random.default_rng(seed)

    names = [MODEL_NAME, RULE_NAME, *BASELINE_NAMES]
    pooled_pred: dict[str, list[np.ndarray]] = {n: [] for n in names}
    pooled_idx: list[np.ndarray] = []
    fold_reports: list[dict] = []

    for fold in folds:
        t0 = time.time()
        tr, te = fold.train_idx, fold.test_idx
        model = GradientBoostingClassifier(
            n_estimators=int(params["n_estimators"]),
            max_depth=int(params["max_depth"]),
            learning_rate=float(params["learning_rate"]),
            min_samples_leaf=5,
            lambda_reg=1.0,
        )
        model.fit(X[tr], y[tr], _compute_class_weights(y[tr]))
        preds = {
            MODEL_NAME: model.predict(X[te]).astype(int),
            RULE_NAME: rule_all[te],
            "majority": majority_baseline(y[tr], len(te)),
            "persistence": persistence_baseline(data["persistence"].to_numpy()[te]),
            "stratified_random": stratified_random_baseline(y[tr], len(te), rng),
        }
        for n in names:
            pooled_pred[n].append(preds[n])
        pooled_idx.append(te)
        fold_scores = {n: score(y[te], preds[n]) for n in names}
        fold_reports.append({
            "fold": fold.index,
            "train_rows": int(len(tr)),
            "test_rows": int(len(te)),
            "train_dates": [str(fold.train_start.date()), str(fold.train_end.date())],
            "test_dates": [str(fold.test_start.date()), str(fold.test_end.date())],
            "scores": fold_scores,
        })
        if progress:
            acc = fold_scores[MODEL_NAME]["accuracy"]
            print(f"  fold {fold.index}: train={len(tr)} test={len(te)} "
                  f"model acc={acc:.3f} ({time.time() - t0:.1f}s)", file=sys.stderr)

    idx = np.concatenate(pooled_idx)
    y_te = y[idx]
    all_preds = {n: np.concatenate(pooled_pred[n]) for n in names}
    uniq_dates = np.array(sorted(data["date"].unique()))
    date_pos = np.searchsorted(uniq_dates, data["date"].to_numpy()[idx])

    overall = {}
    for n in names:
        s = score(y_te, all_preds[n])
        hits = int(round(s["accuracy"] * s["n"]))
        s["accuracy_wilson95"] = list(wilson_interval(hits, s["n"]))
        s["confusion_matrix"] = confusion(y_te, all_preds[n]).tolist()
        overall[n] = s

    return {
        "settings": {
            "window": window,
            "n_folds": n_folds,
            "gap_days": gap,
            "label_horizon_days": HORIZON_DAYS,
            "min_train_days": min_train_days,
            "train_days": train_days,
            "model_params": params,
            "class_weighting": "balanced (same as ml.trend.train)",
            "seed": seed,
        },
        "rows": int(len(data)),
        "symbols": sorted(data["symbol"].unique().tolist()),
        "date_range": [str(pd.Timestamp(uniq_dates[0]).date()), str(pd.Timestamp(uniq_dates[-1]).date())],
        "folds": fold_reports,
        "overall": overall,
        "bootstrap": block_bootstrap(date_pos, y_te, all_preds, block=HORIZON_DAYS,
                                     n_boot=n_boot, seed=seed, reference=MODEL_NAME),
    }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def _pct(x: float, favour: str) -> str:
    """Percent to one decimal, rounded against the model: down for the
    model, up for baselines."""
    v = x * 1000
    v = math.floor(v + 1e-9) if favour == "down" else math.ceil(v - 1e-9)
    return f"{v / 10:.1f}%"


def markdown_table(result: dict) -> str:
    o = result["overall"]
    boot = result["bootstrap"]
    rows = [
        "| Predictor | Accuracy | 95% interval (block bootstrap) | Balanced accuracy | Macro F1 |",
        "|-----------|---------:|-------------------------------:|------------------:|---------:|",
    ]
    order = [MODEL_NAME, RULE_NAME, *BASELINE_NAMES]
    titles = {
        MODEL_NAME: "Gradient boosting (retrained each fold)",
        RULE_NAME: "Rule-based fallback",
        "majority": "Baseline: majority class",
        "persistence": "Baseline: persistence",
        "stratified_random": "Baseline: stratified random",
    }
    for n in order:
        fav = "down" if n in (MODEL_NAME, RULE_NAME) else "up"
        lo, hi = boot["accuracy"][n]
        rows.append(
            f"| {titles[n]} | {_pct(o[n]['accuracy'], fav)} | "
            f"{_pct(lo, fav)} to {_pct(hi, fav)} | "
            f"{_pct(o[n]['balanced_accuracy'], fav)} | {_pct(o[n]['macro_f1'], fav)} |"
        )
    return "\n".join(rows)


def text_report(result: dict) -> str:
    s = result["settings"]
    lines = [
        f"Walk-forward evaluation: {result['rows']} rows, {len(result['symbols'])} symbols, "
        f"{result['date_range'][0]} to {result['date_range'][1]}",
        f"window={s['window']} folds={s['n_folds']} gap={s['gap_days']} days "
        f"label horizon={s['label_horizon_days']} days params={s['model_params']}",
        "",
    ]
    names = list(result["overall"])
    for f in result["folds"]:
        lines.append(f"Fold {f['fold']}: train {f['train_dates'][0]}..{f['train_dates'][1]} "
                     f"({f['train_rows']} rows), test {f['test_dates'][0]}..{f['test_dates'][1]} "
                     f"({f['test_rows']} rows)")
        for n in names:
            sc = f["scores"][n]
            lines.append(f"  {n:18s} acc={sc['accuracy']:.4f} bal_acc={sc['balanced_accuracy']:.4f} "
                         f"pred={list(sc['pred_counts'].values())}")
        lines.append(f"  true counts        {list(f['scores'][names[0]]['true_counts'].values())}")
    lines.append("")
    lines.append("Overall (all test folds pooled)  [class order: " + ", ".join(LABELS) + "]")
    for n in names:
        o = result["overall"][n]
        a_lo, a_hi = result["bootstrap"]["accuracy"][n]
        b_lo, b_hi = result["bootstrap"]["balanced_accuracy"][n]
        w_lo, w_hi = o["accuracy_wilson95"]
        lines.append(
            f"  {n:18s} acc={o['accuracy']:.4f} [boot {a_lo:.4f}, {a_hi:.4f}; wilson {w_lo:.4f}, {w_hi:.4f}] "
            f"bal_acc={o['balanced_accuracy']:.4f} [boot {b_lo:.4f}, {b_hi:.4f}] macro_f1={o['macro_f1']:.4f}"
        )
        lines.append(f"  {'':18s} pred counts={list(o['pred_counts'].values())}")
    first = result["overall"][names[0]]
    lines.append(f"  {'true counts':18s} {list(first['true_counts'].values())}")
    lines.append("")
    lines.append("Model accuracy minus baseline (block bootstrap 95% interval):")
    for n, d in result["bootstrap"][f"{MODEL_NAME}_minus"].items():
        lo, hi = d["accuracy_diff_ci"]
        lines.append(f"  vs {n:18s} [{lo:+.4f}, {hi:+.4f}]  model ahead in "
                     f"{d['share_of_resamples_model_ahead']:.1%} of resamples")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--data", default=str(FIXTURE_PATH),
                    help="long CSV: date,symbol,open,high,low,close,volume (default: synthetic fixture)")
    ap.add_argument("--folds", type=int, default=5)
    ap.add_argument("--gap", type=int, default=HORIZON_DAYS, help="embargo in trading days")
    ap.add_argument("--window", choices=["expanding", "rolling"], default="expanding")
    ap.add_argument("--min-train-days", type=int, default=None)
    ap.add_argument("--train-days", type=int, default=None, help="rolling window length")
    ap.add_argument("--quick", action="store_true", help="use the quick hyperparameters instead of the committed model's")
    ap.add_argument("--boot", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default=None, help="write the full result as JSON here")
    ap.add_argument("--markdown", action="store_true", help="also print the README table")
    ap.add_argument("--make-fixture", metavar="PATH", help="write the synthetic fixture CSV and exit")
    args = ap.parse_args(argv)

    if args.make_fixture:
        Path(args.make_fixture).parent.mkdir(parents=True, exist_ok=True)
        make_synthetic_panel().to_csv(args.make_fixture, index=False)
        print(f"wrote {args.make_fixture}")
        return 0

    t0 = time.time()
    data = build_dataset(load_panel(args.data))
    params = dict(_QUICK_PARAMS) if args.quick else default_params()
    result = evaluate(
        data, params=params, n_folds=args.folds, gap=args.gap, window=args.window,
        min_train_days=args.min_train_days, train_days=args.train_days,
        n_boot=args.boot, seed=args.seed, progress=True,
    )
    result["data_source"] = Path(args.data).as_posix().split("/")[-1]
    result["generated"] = pd.Timestamp.now("UTC").strftime("%Y-%m-%d")
    print(text_report(result))
    if args.markdown:
        print()
        print(markdown_table(result))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2)
        print(f"\nwrote {args.out}")
    print(f"done in {time.time() - t0:.1f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
