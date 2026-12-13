"""Stage-2 native LightGBM combiner with Purged Walk-Forward CV (ML1).

Academic & Engineering Grounding:
- Cross-sectional non-linear factor combination via GBDT: Gu, Kelly & Xiu (2020),
  *Empirical Asset Pricing via Machine Learning*, RFS 33(5).
- Purged walk-forward out-of-fold evaluation: Lopez de Prado (2018), ch. 7.

Design Notes:
- **Native ``lightgbm.train`` only**: avoids ``LGBMRanker``/``LGBMRegressor``
  wrappers so ``scikit-learn`` is never required.
- **Fixed ``num_boost_round``**: no early stopping on the test fold, preventing
  nested validation leakage.
- **Objectives**:
  - ``"lambdarank"`` (default): per-date integer relevance bins
    ``clip(floor(rank_pct * n_bins), 0, n_bins - 1)`` with exact sorted
    per-date ``group`` counts.
  - ``"regression"``: per-date cross-sectional Gaussian-rank target via
    ``scipy.stats.norm.ppf((rank - 0.5) / n)``.
  - Custom negative-RankIC loss is deliberately deferred (non-differentiable
    rank objective requires a soft-sort surrogate).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import norm

from amine.config import CombinerConfig, PurgedCVConfig
from amine.orthogonalize import lowdin_orthogonalize_panel
from amine.purged_cv import PurgedGroupTimeSeriesCV, assert_no_leakage


@dataclass
class CombinerCVResult:
    """Out-of-fold predictions and per-fold diagnostics from Purged WF CV."""

    oof_scores: pd.DataFrame
    oof_long: pd.DataFrame
    fold_importances: List[Dict[str, float]]
    feature_names: List[str]
    n_folds_trained: int


@dataclass
class HoldoutResult:
    """Holdout predictions and trained model metadata."""

    holdout_scores: pd.DataFrame
    feature_importance: Dict[str, float]
    feature_names: List[str]
    booster: Optional[Any] = field(default=None, repr=False)


def _cs_zscore_preserve_nan(
    df: pd.DataFrame,
    *,
    winsorize_mad: bool = True,
) -> pd.DataFrame:
    """Cross-sectional z-score per date with optional MAD winsorization, preserving ``NaN`` cells."""
    arr = df.to_numpy(dtype=float)
    finite = np.isfinite(arr)
    out = np.full_like(arr, np.nan)
    for t in range(arr.shape[0]):
        mask = finite[t]
        n = int(mask.sum())
        if n == 0:
            continue
        vals = arr[t, mask].copy()
        if n == 1:
            out[t, mask] = 0.0
            continue
        if winsorize_mad and n >= 3:
            med = float(np.median(vals))
            mad = float(np.median(np.abs(vals - med)))
            if np.isfinite(mad) and mad > 1e-12:
                limit = 3.0 * 1.4826 * mad
                vals = np.clip(vals, med - limit, med + limit)
        sd = float(np.std(vals, ddof=1))
        if not np.isfinite(sd) or sd <= 1e-12:
            out[t, mask] = 0.0
        else:
            out[t, mask] = (vals - float(np.mean(vals))) / sd
    return pd.DataFrame(out, index=df.index, columns=df.columns)


def _prepare_feature_panels(
    factors: Mapping[str, pd.DataFrame],
    *,
    apply_lowdin: bool = False,
    winsorize_mad: bool = True,
) -> Tuple[Dict[str, pd.DataFrame], pd.Index, pd.Index]:
    """Align, cross-sectionally z-score, and optionally Löwdin-orthogonalize factors."""
    if not factors:
        raise ValueError("factors mapping must be non-empty.")

    names = list(factors.keys())
    common_idx = factors[names[0]].index
    common_cols = factors[names[0]].columns
    for name in names[1:]:
        common_idx = common_idx.intersection(factors[name].index)
        common_cols = common_cols.intersection(factors[name].columns)

    common_idx = pd.Index(np.sort(common_idx))
    common_cols = pd.Index(sorted(common_cols, key=str))

    z_panels = {
        name: _cs_zscore_preserve_nan(
            factors[name].loc[common_idx, common_cols],
            winsorize_mad=winsorize_mad,
        )
        for name in names
    }
    if apply_lowdin and len(names) >= 2:
        z_panels, _ = lowdin_orthogonalize_panel(z_panels, winsorize_mad=winsorize_mad)

    return z_panels, common_idx, common_cols


def _transform_labels_by_date(
    raw_labels: pd.Series,
    dates: pd.Series,
    *,
    objective: str,
    n_relevance_bins: int = 5,
) -> np.ndarray:
    """Transform raw forward returns into per-date ranking or Gaussian-rank targets."""
    out = np.empty(len(raw_labels), dtype=float)
    df_tmp = pd.DataFrame({"date": dates.to_numpy(), "y": raw_labels.to_numpy(dtype=float)})
    for _dt, grp in df_tmp.groupby("date", sort=False):
        idx = grp.index.to_numpy()
        y = grp["y"]
        n = len(y)
        if objective == "lambdarank":
            rank_pct = y.rank(method="average", pct=True).to_numpy(dtype=float)
            rel = np.clip(np.floor(rank_pct * n_relevance_bins), 0, n_relevance_bins - 1)
            out[idx] = rel.astype(int)
        else:
            # Cross-sectional Gaussian-rank label: norm.ppf((rank - 0.5) / n)
            ranks = y.rank(method="average").to_numpy(dtype=float)
            u = np.clip((ranks - 0.5) / float(max(n, 1)), 1e-6, 1.0 - 1e-6)
            out[idx] = norm.ppf(u)
    return out


def _compute_asymmetric_long_weights(
    raw_labels: pd.Series,
    dates: pd.Series,
    *,
    multiplier: float = 2.0,
) -> np.ndarray:
    """Compute per-date asymmetric long-only sample weights (MS8).

    Rows with ``raw_label >= cross-sectional median`` (long leg) receive
    ``multiplier`` (default 2.0); rows strictly below median (short leg) receive
    ``1.0``. Degenerate dates (<= 1 row or constant labels) receive ``1.0``.
    """
    mult = float(multiplier)
    if not np.isfinite(mult) or mult < 1.0:
        raise ValueError(f"multiplier must be finite and >= 1.0, got {multiplier}")

    out = np.ones(len(raw_labels), dtype=float)
    df_tmp = pd.DataFrame({"date": dates.to_numpy(), "y": raw_labels.to_numpy(dtype=float)})
    for _dt, grp in df_tmp.groupby("date", sort=False):
        idx = grp.index.to_numpy()
        y = grp["y"].to_numpy(dtype=float)
        if len(y) <= 1 or np.nanmax(y) - np.nanmin(y) <= 1e-12:
            continue
        med = float(np.nanmedian(y))
        long_mask = np.isfinite(y) & (y >= med)
        out[idx[long_mask]] = mult
    return out


def prepare_long_dataset(
    factors: Mapping[str, pd.DataFrame],
    labels: Optional[pd.DataFrame] = None,
    *,
    dates_subset: Optional[pd.Index] = None,
    apply_lowdin: bool = False,
    objective: str = "lambdarank",
    n_relevance_bins: int = 5,
    require_label: bool = True,
    asymmetric_long_only: bool = False,
    long_leg_weight_multiplier: float = 2.0,
    winsorize_mad: bool = True,
    regime_context_df: Optional[pd.DataFrame] = None,
    regime_interaction_cols: Optional[Sequence[str]] = None,
) -> Tuple[pd.DataFrame, List[str]]:
    """Build a ``(date, symbol)``-sorted long-format table for LightGBM.

    Returns ``(long_df, feature_names)`` where ``long_df`` has columns
    ``["date", "symbol", *feature_names]`` plus ``["raw_label", "target"]``
    when ``labels`` is provided (and ``"sample_weight"`` when
    ``asymmetric_long_only=True``, ``objective != "lambdarank"``, and ``require_label=True``).
    """
    z_panels, common_idx, common_cols = _prepare_feature_panels(
        factors, apply_lowdin=apply_lowdin, winsorize_mad=winsorize_mad
    )
    if labels is not None:
        common_idx = pd.Index(np.sort(common_idx.intersection(labels.index)))
        common_cols = pd.Index(sorted(common_cols.intersection(labels.columns), key=str))

    if dates_subset is not None:
        common_idx = pd.Index(np.sort(common_idx.intersection(dates_subset)))

    feature_names = list(z_panels.keys())
    n_dates = len(common_idx)
    n_syms = len(common_cols)

    if n_dates == 0 or n_syms == 0:
        cols = ["date", "symbol"] + feature_names
        if labels is not None:
            cols += ["raw_label", "target"]
            if require_label and asymmetric_long_only and objective != "lambdarank":
                cols.append("sample_weight")
        return pd.DataFrame(columns=cols), feature_names

    # Row-major repeat preserves exact (date, symbol) lexicographical sort.
    date_col = np.repeat(common_idx.to_numpy(), n_syms)
    sym_col = np.tile(common_cols.to_numpy(), n_dates)
    data: Dict[str, object] = {"date": date_col, "symbol": sym_col}

    for name in feature_names:
        arr = z_panels[name].loc[common_idx, common_cols].to_numpy(dtype=float)
        data[name] = arr.reshape(-1)

    if labels is not None:
        y_arr = labels.loc[common_idx, common_cols].to_numpy(dtype=float).reshape(-1)
        data["raw_label"] = y_arr

    long_df = pd.DataFrame(data)

    if labels is not None and require_label:
        valid_y = np.isfinite(long_df["raw_label"].to_numpy(dtype=float))
        long_df = long_df.loc[valid_y].reset_index(drop=True)
        if not long_df.empty:
            long_df["target"] = _transform_labels_by_date(
                long_df["raw_label"],
                long_df["date"],
                objective=objective,
                n_relevance_bins=n_relevance_bins,
            )
            if asymmetric_long_only and objective != "lambdarank":
                long_df["sample_weight"] = _compute_asymmetric_long_weights(
                    long_df["raw_label"],
                    long_df["date"],
                    multiplier=long_leg_weight_multiplier,
                )
        else:
            long_df["target"] = np.empty(0, dtype=float)
            if asymmetric_long_only and objective != "lambdarank":
                long_df["sample_weight"] = np.empty(0, dtype=float)
    elif labels is not None:
        long_df["target"] = np.nan

    if regime_context_df is not None and not regime_context_df.empty:
        base_factor_names = list(feature_names)
        extra_feature_names: List[str] = []
        dts = pd.Index(long_df["date"]) if not long_df.empty else pd.Index([])
        macro_col_map: Dict[str, str] = {}
        for rcol in regime_context_df.columns:
            mcol = f"macro_{rcol}"
            if not long_df.empty:
                long_df[mcol] = regime_context_df[rcol].reindex(dts).to_numpy(dtype=float)
            else:
                long_df[mcol] = np.empty(0, dtype=float)
            macro_col_map[str(rcol)] = mcol
            extra_feature_names.append(mcol)

        if regime_interaction_cols:
            inter_targets = [str(c) for c in regime_interaction_cols if str(c) in macro_col_map]
            for fn in base_factor_names:
                f_arr = long_df[fn].to_numpy(dtype=float) if not long_df.empty else np.empty(0, dtype=float)
                for rcol in inter_targets:
                    mcol = macro_col_map[rcol]
                    icol = f"inter_{fn}_x_{rcol}"
                    if not long_df.empty:
                        long_df[icol] = f_arr * long_df[mcol].to_numpy(dtype=float)
                    else:
                        long_df[icol] = np.empty(0, dtype=float)
                    extra_feature_names.append(icol)

        feature_names = base_factor_names + extra_feature_names

    return long_df, feature_names


def _make_lgb_dataset(
    df: pd.DataFrame,
    feature_names: List[str],
    *,
    objective: str,
) -> lgb.Dataset:
    """Create a native ``lightgbm.Dataset`` with sorted per-date group counts for lambdarank."""
    x_mat = df[feature_names].to_numpy(dtype=float)
    y_vec = df["target"].to_numpy(dtype=float)
    weights = (
        df["sample_weight"].to_numpy(dtype=float)
        if "sample_weight" in df.columns
        else None
    )
    if objective == "lambdarank":
        # df is already sorted by (date, symbol); groupby(sort=True) preserves order.
        groups = df.groupby("date", sort=True).size().to_numpy(dtype=int)
        return lgb.Dataset(
            x_mat,
            label=y_vec.astype(int),
            group=groups,
            weight=weights,
            feature_name=feature_names,
            free_raw_data=False,
        )
    return lgb.Dataset(
        x_mat,
        label=y_vec,
        weight=weights,
        feature_name=feature_names,
        free_raw_data=False,
    )


def _extract_gain_importance(
    booster: lgb.Booster, feature_names: List[str]
) -> Dict[str, float]:
    gains = booster.feature_importance(importance_type="gain")
    return {name: float(val) for name, val in zip(feature_names, gains)}


class _BaggedLGBMBooster:
    """Multi-seed LightGBM booster ensemble averaging predictions and gain importances."""

    def __init__(self, boosters: List[lgb.Booster]) -> None:
        self.boosters = boosters

    def predict(self, x_mat: np.ndarray) -> np.ndarray:
        return np.mean([b.predict(x_mat) for b in self.boosters], axis=0)

    def feature_importance(self, importance_type: str = "gain") -> np.ndarray:
        return np.mean(
            [b.feature_importance(importance_type=importance_type) for b in self.boosters],
            axis=0,
        )


def _train_single_lgbm_booster(
    train_df: pd.DataFrame,
    feature_names: List[str],
    comb_cfg: CombinerConfig,
    *,
    h: int,
) -> lgb.Booster:
    """Train a single native LightGBM booster with optional purged validation split."""
    lgb_params = comb_cfg.to_lgb_params()
    if comb_cfg.early_stopping_rounds is not None:
        u_dates = np.sort(train_df["date"].unique())
        if len(u_dates) >= max(6, int(h) + 6):
            n_val = max(3, int(round(len(u_dates) * 0.15)))
            sub_end = len(u_dates) - n_val - max(1, int(h))
            if sub_end >= 5:
                sub_dates = set(u_dates[:sub_end])
                val_dates = set(u_dates[-n_val:])
                sub_df = train_df[train_df["date"].isin(sub_dates)]
                val_df = train_df[train_df["date"].isin(val_dates)]
                if not sub_df.empty and not val_df.empty:
                    sub_ds = _make_lgb_dataset(sub_df, feature_names, objective=comb_cfg.objective)
                    val_ds = _make_lgb_dataset(val_df, feature_names, objective=comb_cfg.objective)
                    return lgb.train(
                        lgb_params,
                        sub_ds,
                        num_boost_round=comb_cfg.num_boost_round,
                        valid_sets=[val_ds],
                        callbacks=[
                            lgb.early_stopping(
                                int(comb_cfg.early_stopping_rounds), verbose=False
                            )
                        ],
                    )
    train_ds = _make_lgb_dataset(train_df, feature_names, objective=comb_cfg.objective)
    return lgb.train(
        lgb_params,
        train_ds,
        num_boost_round=comb_cfg.num_boost_round,
    )


def _train_lgbm_booster(
    train_df: pd.DataFrame,
    feature_names: List[str],
    comb_cfg: CombinerConfig,
    *,
    h: int,
) -> Any:
    """Train native LightGBM (single booster or ``n_bagging_seeds``-seed ensemble)."""
    n_bags = int(comb_cfg.n_bagging_seeds)
    if n_bags <= 1:
        return _train_single_lgbm_booster(train_df, feature_names, comb_cfg, h=h)

    base_seed = int(comb_cfg.seed)
    boosters = [
        _train_single_lgbm_booster(
            train_df,
            feature_names,
            replace(comb_cfg, seed=base_seed + b, n_bagging_seeds=1),
            h=h,
        )
        for b in range(n_bags)
    ]
    return _BaggedLGBMBooster(boosters)


def _predict_causal_linear_scores(
    z_panels: Mapping[str, pd.DataFrame],
    labels: pd.DataFrame,
    target_dates: pd.Index,
    *,
    combiner_type: str,
    h: int,
    rolling_window: int = 60,
    ridge_alpha: float = 10.0,
    ridge_halflife: int = 20,
) -> Tuple[pd.DataFrame, Dict[str, float]]:
    """Strictly causal linear combiner (``rolling_ic_ir`` or ``ridge_ewm``).

    Only realized labels at date indices ``<= t_pos - h`` are ever read when
    forming weights for date ``t_pos``, guaranteeing zero look-ahead leakage.
    """
    from scipy.stats import spearmanr

    feature_names = list(z_panels.keys())
    k_feats = len(feature_names)
    first_df = z_panels[feature_names[0]]
    all_dates = first_df.index
    cols = first_df.columns
    n_dates = len(all_dates)
    n_syms = len(cols)

    x_cube = np.stack(
        [z_panels[f].reindex(index=all_dates, columns=cols).to_numpy(dtype=float) for f in feature_names],
        axis=-1,
    )
    y_mat = labels.reindex(index=all_dates, columns=cols).to_numpy(dtype=float)
    z_y_mat = _cs_zscore_preserve_nan(
        pd.DataFrame(y_mat, index=all_dates, columns=cols), winsorize_mad=False
    ).to_numpy(dtype=float)

    daily_ic = np.full((n_dates, k_feats), np.nan, dtype=float)
    if combiner_type == "rolling_ic_ir":
        for s in range(n_dates):
            ys = y_mat[s]
            y_fin = np.isfinite(ys)
            if int(y_fin.sum()) < 3:
                continue
            for j in range(k_feats):
                xs = x_cube[s, :, j]
                m = y_fin & np.isfinite(xs)
                if int(m.sum()) < 3:
                    continue
                if np.std(xs[m]) <= 1e-12 or np.std(ys[m]) <= 1e-12:
                    continue
                r_val, _ = spearmanr(xs[m], ys[m])
                if np.isfinite(r_val):
                    daily_ic[s, j] = float(r_val)

    target_set = set(target_dates)
    out_scores = pd.DataFrame(np.nan, index=target_dates, columns=cols, dtype=float)
    last_weights = np.full(k_feats, 1.0 / float(max(k_feats, 1)), dtype=float)
    decay = np.log(2.0) / float(max(1, ridge_halflife))

    for t_pos, dt in enumerate(all_dates):
        if dt not in target_set:
            continue
        max_hist_pos = t_pos - max(1, int(h))
        w_vec = np.full(k_feats, 1.0 / float(max(k_feats, 1)), dtype=float)

        if max_hist_pos >= 2:
            if combiner_type == "rolling_ic_ir":
                start_pos = max(0, max_hist_pos - int(rolling_window) + 1)
                ic_win = daily_ic[start_pos : max_hist_pos + 1]
                ic_ir = np.zeros(k_feats, dtype=float)
                for j in range(k_feats):
                    col_ic = ic_win[:, j]
                    fin_ic = col_ic[np.isfinite(col_ic)]
                    if len(fin_ic) >= 3:
                        sd_ic = float(np.std(fin_ic, ddof=1))
                        ic_ir[j] = float(np.mean(fin_ic)) / max(sd_ic, 1e-6)
                abs_sum = float(np.sum(np.abs(ic_ir)))
                if abs_sum > 1e-12:
                    w_vec = ic_ir / abs_sum
            elif combiner_type == "ridge_ewm":
                start_pos = max(0, max_hist_pos - max(int(rolling_window) * 2, 120) + 1)
                x_rows = []
                y_rows = []
                wt_rows = []
                for s_pos in range(start_pos, max_hist_pos + 1):
                    ys = z_y_mat[s_pos]
                    xs = x_cube[s_pos]
                    valid_m = np.isfinite(ys) & np.isfinite(xs).all(axis=1)
                    if int(valid_m.sum()) < 2:
                        continue
                    wt = float(np.exp(-decay * float(max_hist_pos - s_pos)))
                    x_rows.append(xs[valid_m])
                    y_rows.append(ys[valid_m])
                    wt_rows.append(np.full(int(valid_m.sum()), wt, dtype=float))
                if x_rows:
                    x_mat = np.vstack(x_rows)
                    y_vec = np.concatenate(y_rows)
                    wt_vec = np.concatenate(wt_rows)
                    if len(y_vec) >= k_feats + 2:
                        xtw = x_mat.T * wt_vec[None, :]
                        a_mat = xtw @ x_mat + float(ridge_alpha) * np.eye(k_feats)
                        b_vec = xtw @ y_vec
                        try:
                            beta = np.linalg.solve(a_mat, b_vec)
                            if np.isfinite(beta).all() and float(np.sum(np.abs(beta))) > 1e-12:
                                w_vec = beta
                        except np.linalg.LinAlgError:
                            pass

        last_weights = w_vec
        xt = x_cube[t_pos]
        fin_xt = np.isfinite(xt)
        row_scores = np.full(n_syms, np.nan, dtype=float)
        for i in range(n_syms):
            m = fin_xt[i]
            if m.any():
                row_scores[i] = float(np.dot(xt[i, m], w_vec[m]))
        out_scores.loc[dt] = row_scores

    imp_dict = {f: float(abs(last_weights[idx])) for idx, f in enumerate(feature_names)}
    return out_scores.sort_index(), imp_dict


def run_purged_cv_oof(
    factors: Mapping[str, pd.DataFrame],
    labels: pd.DataFrame,
    *,
    cv_config: Optional[PurgedCVConfig] = None,
    combiner_config: Optional[CombinerConfig] = None,
    h: int = 6,
    dates_subset: Optional[pd.Index] = None,
    apply_lowdin: bool = False,
) -> CombinerCVResult:
    """Run Purged Walk-Forward CV and collect strictly out-of-fold predictions.

    Each test block is predicted exclusively by a model trained on its purged
    training set. Asserts ``assert_no_leakage`` on every fold and verifies
    that every OOF date/row is predicted at most once.
    """
    cv_cfg = cv_config if cv_config is not None else PurgedCVConfig()
    comb_cfg = combiner_config if combiner_config is not None else CombinerConfig()

    long_df, feature_names = prepare_long_dataset(
        factors,
        labels,
        dates_subset=dates_subset,
        apply_lowdin=apply_lowdin,
        objective=comb_cfg.objective,
        n_relevance_bins=comb_cfg.n_relevance_bins,
        require_label=True,
        asymmetric_long_only=comb_cfg.asymmetric_long_only,
        long_leg_weight_multiplier=comb_cfg.long_leg_weight_multiplier,
        winsorize_mad=comb_cfg.winsorize_mad,
    )
    if long_df.empty:
        raise ValueError("No valid (feature, label) rows available for Purged CV.")

    unique_dates = pd.Index(np.sort(long_df["date"].unique()))
    splitter = PurgedGroupTimeSeriesCV(
        n_splits=cv_cfg.n_splits,
        h=h,
        embargo=cv_cfg.embargo_days,
        train_side=cv_cfg.train_side,
        min_train_dates=cv_cfg.min_train_dates,
        min_test_dates=cv_cfg.min_test_dates,
    )

    z_panels_full: Optional[Dict[str, pd.DataFrame]] = None
    labels_cv = labels
    if comb_cfg.combiner_type in ("rolling_ic_ir", "ridge_ewm", "hybrid_ridge_lgbm"):
        z_panels_full, _, _ = _prepare_feature_panels(
            factors, apply_lowdin=apply_lowdin, winsorize_mad=comb_cfg.winsorize_mad
        )
        if dates_subset is not None:
            z_panels_full = {
                k: v.loc[v.index.intersection(dates_subset)]
                for k, v in z_panels_full.items()
            }
            labels_cv = labels.loc[labels.index.intersection(dates_subset)]

    oof_parts: List[pd.DataFrame] = []
    fold_importances: List[Dict[str, float]] = []
    seen_oof_dates: set = set()

    for train_rows, test_rows, fold in splitter.split_panel_rows(long_df["date"]):
        assert_no_leakage(
            fold.train_dates,
            fold.test_dates,
            h=h,
            embargo=cv_cfg.embargo_days,
            all_dates=unique_dates,
        )

        # Verify no duplicate date predictions across folds
        fold_test_set = set(fold.test_dates)
        dup_dates = seen_oof_dates.intersection(fold_test_set)
        if dup_dates:
            raise AssertionError(
                f"Duplicate OOF predictions detected across folds ({len(dup_dates)} dates)."
            )
        seen_oof_dates.update(fold_test_set)

        train_df = long_df.iloc[train_rows]
        test_df = long_df.iloc[test_rows]

        if comb_cfg.combiner_type in ("rolling_ic_ir", "ridge_ewm"):
            assert z_panels_full is not None
            fold_scores, fold_imp = _predict_causal_linear_scores(
                z_panels_full,
                labels_cv,
                pd.Index(fold.test_dates),
                combiner_type=comb_cfg.combiner_type,
                h=h,
                rolling_window=comb_cfg.rolling_window,
                ridge_alpha=comb_cfg.ridge_alpha,
                ridge_halflife=comb_cfg.ridge_halflife,
            )
            preds = np.array(
                [
                    fold_scores.loc[dt, sym]
                    if (dt in fold_scores.index and sym in fold_scores.columns)
                    else np.nan
                    for dt, sym in zip(test_df["date"], test_df["symbol"])
                ],
                dtype=float,
            )
        else:
            booster = _train_lgbm_booster(train_df, feature_names, comb_cfg, h=h)
            preds = booster.predict(test_df[feature_names].to_numpy(dtype=float))
            fold_imp = _extract_gain_importance(booster, feature_names)
            if comb_cfg.combiner_type == "hybrid_ridge_lgbm":
                assert z_panels_full is not None
                ridge_scores, _ = _predict_causal_linear_scores(
                    z_panels_full,
                    labels_cv,
                    pd.Index(fold.test_dates),
                    combiner_type="ridge_ewm",
                    h=h,
                    rolling_window=comb_cfg.rolling_window,
                    ridge_alpha=comb_cfg.ridge_alpha,
                    ridge_halflife=comb_cfg.ridge_halflife,
                )
                lgb_df = pd.DataFrame(
                    {
                        "date": test_df["date"].to_numpy(),
                        "symbol": test_df["symbol"].to_numpy(),
                        "score": preds.astype(float),
                    }
                ).pivot(index="date", columns="symbol", values="score")
                z_lgb = _cs_zscore_preserve_nan(lgb_df, winsorize_mad=False)
                z_ridge = _cs_zscore_preserve_nan(ridge_scores, winsorize_mad=False)
                z_r = z_ridge.reindex_like(z_lgb)
                w_r = float(comb_cfg.hybrid_ridge_weight)
                blended = w_r * z_r.fillna(0.0) + (1.0 - w_r) * z_lgb.fillna(0.0)
                blended = blended.where(z_lgb.notna() & z_r.notna())
                preds = np.array(
                    [blended.loc[dt, sym] for dt, sym in zip(test_df["date"], test_df["symbol"])],
                    dtype=float,
                )

        part = pd.DataFrame(
            {
                "date": test_df["date"].to_numpy(),
                "symbol": test_df["symbol"].to_numpy(),
                "score": preds.astype(float),
                "raw_label": test_df["raw_label"].to_numpy(dtype=float),
                "fold_id": int(fold.fold_id),
            }
        )
        oof_parts.append(part)
        fold_importances.append(fold_imp)

    if not oof_parts:
        raise ValueError("Purged CV produced zero valid folds.")

    oof_long = pd.concat(oof_parts, ignore_index=True)
    oof_long = oof_long.sort_values(["date", "symbol"]).reset_index(drop=True)
    if oof_long.duplicated(subset=["date", "symbol"]).any():
        raise AssertionError("Duplicate (date, symbol) entries in OOF predictions.")

    oof_scores = oof_long.pivot(index="date", columns="symbol", values="score")
    oof_scores = oof_scores.sort_index()

    return CombinerCVResult(
        oof_scores=oof_scores,
        oof_long=oof_long,
        fold_importances=fold_importances,
        feature_names=feature_names,
        n_folds_trained=len(oof_parts),
    )


def fit_predict_holdout(
    factors: Mapping[str, pd.DataFrame],
    labels: pd.DataFrame,
    train_dates: pd.Index,
    holdout_dates: pd.Index,
    *,
    combiner_config: Optional[CombinerConfig] = None,
    h: int = 6,
    embargo: int = 5,
    all_dates: Optional[pd.Index] = None,
    apply_lowdin: bool = False,
    regime_context_df: Optional[pd.DataFrame] = None,
    regime_interaction_cols: Optional[Sequence[str]] = None,
) -> HoldoutResult:
    """Fit native LightGBM on ``train_dates`` and predict on ``holdout_dates``.

    Enforces ``assert_no_leakage`` between ``train_dates`` and ``holdout_dates``
    before fitting. Holdout predictions are produced for every ``holdout_dates``
    row (even trailing rows whose forward labels are ``NaN``) so downstream
    backtesting covers the full holdout window.
    """
    comb_cfg = combiner_config if combiner_config is not None else CombinerConfig()
    assert_no_leakage(
        train_dates,
        holdout_dates,
        h=h,
        embargo=embargo,
        all_dates=all_dates,
    )

    if comb_cfg.combiner_type in ("rolling_ic_ir", "ridge_ewm"):
        z_panels_full, _, _ = _prepare_feature_panels(
            factors, apply_lowdin=apply_lowdin, winsorize_mad=comb_cfg.winsorize_mad
        )
        allowed_dates = pd.Index(sorted(set(train_dates).union(set(holdout_dates))))
        z_sub = {k: v.loc[v.index.intersection(allowed_dates)] for k, v in z_panels_full.items()}
        holdout_scores, imp = _predict_causal_linear_scores(
            z_sub,
            labels.loc[labels.index.intersection(allowed_dates)],
            holdout_dates,
            combiner_type=comb_cfg.combiner_type,
            h=h,
            rolling_window=comb_cfg.rolling_window,
            ridge_alpha=comb_cfg.ridge_alpha,
            ridge_halflife=comb_cfg.ridge_halflife,
        )
        return HoldoutResult(
            holdout_scores=holdout_scores,
            feature_importance=imp,
            feature_names=list(z_panels_full.keys()),
            booster=None,
        )

    train_df, feature_names = prepare_long_dataset(
        factors,
        labels,
        dates_subset=train_dates,
        apply_lowdin=apply_lowdin,
        objective=comb_cfg.objective,
        n_relevance_bins=comb_cfg.n_relevance_bins,
        require_label=True,
        asymmetric_long_only=comb_cfg.asymmetric_long_only,
        long_leg_weight_multiplier=comb_cfg.long_leg_weight_multiplier,
        winsorize_mad=comb_cfg.winsorize_mad,
        regime_context_df=regime_context_df,
        regime_interaction_cols=regime_interaction_cols,
    )
    if train_df.empty:
        raise ValueError("Empty training set in fit_predict_holdout.")

    holdout_df, _ = prepare_long_dataset(
        factors,
        labels=None,
        dates_subset=holdout_dates,
        apply_lowdin=apply_lowdin,
        objective=comb_cfg.objective,
        n_relevance_bins=comb_cfg.n_relevance_bins,
        require_label=False,
        winsorize_mad=comb_cfg.winsorize_mad,
        regime_context_df=regime_context_df,
        regime_interaction_cols=regime_interaction_cols,
    )
    if holdout_df.empty:
        raise ValueError("Empty holdout set in fit_predict_holdout.")

    booster = _train_lgbm_booster(train_df, feature_names, comb_cfg, h=h)

    preds = booster.predict(holdout_df[feature_names].to_numpy(dtype=float))
    pred_long = pd.DataFrame(
        {
            "date": holdout_df["date"].to_numpy(),
            "symbol": holdout_df["symbol"].to_numpy(),
            "score": preds.astype(float),
        }
    )
    holdout_scores = pred_long.pivot(index="date", columns="symbol", values="score").sort_index()

    if comb_cfg.combiner_type == "hybrid_ridge_lgbm":
        z_panels_full, _, _ = _prepare_feature_panels(
            factors, apply_lowdin=apply_lowdin, winsorize_mad=comb_cfg.winsorize_mad
        )
        allowed_dates = pd.Index(sorted(set(train_dates).union(set(holdout_dates))))
        z_sub = {k: v.loc[v.index.intersection(allowed_dates)] for k, v in z_panels_full.items()}
        ridge_scores, _ = _predict_causal_linear_scores(
            z_sub,
            labels.loc[labels.index.intersection(allowed_dates)],
            holdout_dates,
            combiner_type="ridge_ewm",
            h=h,
            rolling_window=comb_cfg.rolling_window,
            ridge_alpha=comb_cfg.ridge_alpha,
            ridge_halflife=comb_cfg.ridge_halflife,
        )
        z_lgb = _cs_zscore_preserve_nan(holdout_scores, winsorize_mad=False)
        z_ridge = _cs_zscore_preserve_nan(ridge_scores, winsorize_mad=False)
        z_r = z_ridge.reindex_like(z_lgb)
        w_r = float(comb_cfg.hybrid_ridge_weight)
        blended_hold = w_r * z_r.fillna(0.0) + (1.0 - w_r) * z_lgb.fillna(0.0)
        holdout_scores = blended_hold.where(z_lgb.notna() & z_r.notna())

    return HoldoutResult(
        holdout_scores=holdout_scores,
        feature_importance=_extract_gain_importance(booster, feature_names),
        feature_names=feature_names,
        booster=booster,
    )
