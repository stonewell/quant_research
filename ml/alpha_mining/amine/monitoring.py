"""Report-only production monitoring diagnostics for ML1 Alpha Mining.

All three diagnostics are strictly **report-only** in v1 (they record alarms
and recommendations in the JSON report and never gate or mutate live orders):

1. **Adversarial Validation**: binary native LightGBM separating reference
   (train) rows from recent rows using time-blocked K-fold OOF. Pure
   Mann-Whitney ROC-AUC via ``scipy.stats.rankdata`` (zero ``sklearn``).
   Alarm if ``AUC > 0.70``.
2. **Feature Importance Decay**: normalized gain share per fold. Alarm if
   consecutive-fold ``Spearman(imp_f, imp_{f-1}) < 0.30`` or any former top-3
   feature loses ``> 50%`` of its importance share.
3. **Turnover-Overload Circuit Breaker**: rolling 20-day mean one-way turnover
   of the top-N equal-weight book from OOF/holdout scores. Alarm if
   ``> 0.30 / day`` with report-only recommendation ``"freeze holdings"``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
from scipy.stats import rankdata, spearmanr

from amine.config import (
    DEFAULT_ADV_AUC_ALARM_THRESHOLD,
    DEFAULT_ADV_DRIFT_DROP_AUC_THRESHOLD,
    DEFAULT_ADV_MAX_FEATURE_GAIN_SHARE,
)


@dataclass
class AdversarialValidationResult:
    """Output of time-blocked OOF adversarial validation."""

    auc: float
    alarm: bool
    threshold: float
    n_reference: int
    n_recent: int
    top_features_by_gain: List[Tuple[str, float]] = field(default_factory=list)
    drifted_features: List[str] = field(default_factory=list)
    high_gain_share_features: List[str] = field(default_factory=list)


@dataclass
class ConceptDriftResult:
    """Output of strictly leak-free P(Y|X) concept-drift check (discovery vs combiner)."""

    alarm: bool
    flipped_features: List[str]
    surviving_features: List[str]
    per_feature: Dict[str, Dict[str, float | bool]]


@dataclass
class ImportanceDecayResult:
    """Output of cross-fold feature importance stability check."""

    alarm: bool
    min_spearman: float
    pair_spearmans: List[float]
    dropped_top3_features: List[Dict[str, object]]
    normalized_fold_importances: List[Dict[str, float]]


@dataclass
class TurnoverBreakerResult:
    """Output of rolling one-way turnover overload check (report-only)."""

    alarm: bool
    max_rolling_turnover: float
    mean_daily_turnover: float
    threshold: float
    window: int
    recommended_action: str


def compute_roc_auc(
    y_true: Sequence[int] | np.ndarray,
    y_score: Sequence[float] | np.ndarray,
) -> float:
    """Compute ROC-AUC via the Mann-Whitney U statistic with average tie ranks.

    Formula::

        AUC = (sum(rank_pos) - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg)

    Uses ``scipy.stats.rankdata(..., method="average")`` so tied scores receive
    their exact midrank without requiring ``scikit-learn``.
    """
    yt = np.asarray(y_true, dtype=int)
    ys = np.asarray(y_score, dtype=float)
    if yt.shape != ys.shape:
        raise ValueError(f"y_true shape {yt.shape} != y_score shape {ys.shape}")
    if yt.ndim != 1:
        raise ValueError(f"Expected 1D arrays, got ndim={yt.ndim}")

    finite = np.isfinite(ys)
    yt = yt[finite]
    ys = ys[finite]

    pos_mask = yt == 1
    neg_mask = yt == 0
    n_pos = int(pos_mask.sum())
    n_neg = int(neg_mask.sum())
    if n_pos == 0 or n_neg == 0:
        return float("nan")

    # Keep only binary {0, 1} entries
    valid = pos_mask | neg_mask
    yt = yt[valid]
    ys = ys[valid]
    pos_mask = yt == 1

    ranks = rankdata(ys, method="average")
    rank_sum_pos = float(ranks[pos_mask].sum())
    auc = (rank_sum_pos - n_pos * (n_pos + 1) / 2.0) / float(n_pos * n_neg)
    return float(np.clip(auc, 0.0, 1.0))


def adversarial_validation(
    reference_df: pd.DataFrame,
    recent_df: pd.DataFrame,
    feature_cols: Sequence[str],
    *,
    n_splits: int = 3,
    auc_threshold: float = DEFAULT_ADV_AUC_ALARM_THRESHOLD,
    seed: int = 42,
) -> AdversarialValidationResult:
    """Detect covariate/time drift between ``reference_df`` and ``recent_df``.

    Uses time-blocked ``n_splits``-fold OOF predictions from a native binary
    LightGBM classifier (reference=0, recent=1). Alarm triggers if
    ``AUC > auc_threshold``.
    """
    cols = list(feature_cols)
    if not cols:
        raise ValueError("feature_cols must be non-empty.")

    ref_x = reference_df[cols].to_numpy(dtype=float)
    rec_x = recent_df[cols].to_numpy(dtype=float)
    n_ref = len(ref_x)
    n_rec = len(rec_x)

    if n_ref < n_splits or n_rec < n_splits:
        return AdversarialValidationResult(
            auc=float("nan"),
            alarm=False,
            threshold=float(auc_threshold),
            n_reference=n_ref,
            n_recent=n_rec,
            top_features_by_gain=[],
        )

    # Contiguous time-blocked folds within each segment
    ref_blocks = np.array_split(np.arange(n_ref), n_splits)
    rec_blocks = np.array_split(np.arange(n_rec), n_splits)

    oof_y: List[np.ndarray] = []
    oof_p: List[np.ndarray] = []
    total_gain = np.zeros(len(cols), dtype=float)

    for fold_idx in range(n_splits):
        val_ref = ref_blocks[fold_idx]
        val_rec = rec_blocks[fold_idx]
        tr_ref = np.concatenate([ref_blocks[i] for i in range(n_splits) if i != fold_idx])
        tr_rec = np.concatenate([rec_blocks[i] for i in range(n_splits) if i != fold_idx])

        x_tr = np.vstack([ref_x[tr_ref], rec_x[tr_rec]])
        y_tr = np.concatenate([np.zeros(len(tr_ref), dtype=int), np.ones(len(tr_rec), dtype=int)])

        x_val = np.vstack([ref_x[val_ref], rec_x[val_rec]])
        y_val = np.concatenate([np.zeros(len(val_ref), dtype=int), np.ones(len(val_rec), dtype=int)])

        min_child = max(2, min(20, len(y_tr) // 10))
        params = {
            "objective": "binary",
            "max_depth": 3,
            "num_leaves": 7,
            "learning_rate": 0.05,
            "min_child_samples": min_child,
            "feature_fraction": 0.8,
            "deterministic": True,
            "num_threads": 1,
            "force_col_wise": True,
            "seed": int(seed) + fold_idx,
            "verbose": -1,
        }
        ds = lgb.Dataset(x_tr, label=y_tr, feature_name=cols, free_raw_data=False)
        booster = lgb.train(params, ds, num_boost_round=50)

        preds = booster.predict(x_val)
        oof_y.append(y_val)
        oof_p.append(preds)
        total_gain += booster.feature_importance(importance_type="gain")

    y_all = np.concatenate(oof_y)
    p_all = np.concatenate(oof_p)
    auc = compute_roc_auc(y_all, p_all)
    alarm = bool(np.isfinite(auc) and auc > float(auc_threshold))

    gain_sum = float(total_gain.sum())
    if gain_sum > 0.0:
        norm_gain = total_gain / gain_sum
    else:
        norm_gain = total_gain
    top_feats = sorted(
        [(name, float(g)) for name, g in zip(cols, norm_gain)],
        key=lambda kv: (-kv[1], kv[0]),
    )

    return AdversarialValidationResult(
        auc=auc,
        alarm=alarm,
        threshold=float(auc_threshold),
        n_reference=n_ref,
        n_recent=n_rec,
        top_features_by_gain=top_feats,
    )


def filter_adversarial_drifted_features(
    reference_df: pd.DataFrame,
    recent_df: pd.DataFrame,
    feature_cols: Sequence[str],
    *,
    n_splits: int = 3,
    drop_auc_threshold: float = DEFAULT_ADV_DRIFT_DROP_AUC_THRESHOLD,
    max_feature_gain_share: float = DEFAULT_ADV_MAX_FEATURE_GAIN_SHARE,
    min_surviving_features: int = 1,
    max_drops: Optional[int] = None,
    seed: int = 42,
) -> Tuple[List[str], List[str], AdversarialValidationResult]:
    """Iteratively filter features driving adversarial covariate shift (MS8).

    Runs ``adversarial_validation`` using the shared single-source threshold
    ``DEFAULT_ADV_DRIFT_DROP_AUC_THRESHOLD`` (0.65). While ``AUC > drop_auc_threshold``
    and ``len(kept) > min_surviving_features``, drops the highest-gain feature
    (preferring features with gain share ``>= max_feature_gain_share``; when drift
    is spread across multiple features so all shares are below the threshold, falls
    back to dropping the #1 top-gain feature provided its gain share ``> 0.0``),
    then re-evaluates.

    Returns ``(kept_features, dropped_features, final_adv_result)`` with
    ``final_adv_result.drifted_features`` populated.
    """
    kept = list(feature_cols)
    if not kept:
        raise ValueError("feature_cols must be non-empty.")
    if int(min_surviving_features) < 1:
        raise ValueError(
            f"min_surviving_features must be >= 1, got {min_surviving_features}"
        )
    min_keep = int(min_surviving_features)

    dropped: List[str] = []
    adv = adversarial_validation(
        reference_df,
        recent_df,
        kept,
        n_splits=n_splits,
        auc_threshold=drop_auc_threshold,
        seed=seed,
    )

    while (
        np.isfinite(adv.auc)
        and len(kept) > min_keep
        and (
            adv.auc > float(drop_auc_threshold)
            or (
                adv.auc > 0.55
                and bool(adv.top_features_by_gain)
                and float(adv.top_features_by_gain[0][1]) > float(max_feature_gain_share)
            )
        )
    ):
        if max_drops is not None and len(dropped) >= int(max_drops):
            break
        if not adv.top_features_by_gain:
            break
        over_share = [
            f for f, s in adv.top_features_by_gain
            if float(s) > float(max_feature_gain_share)
        ]
        top_feat, top_share = adv.top_features_by_gain[0]
        if float(top_share) <= 0.0:
            break
        # Prefer dropping the highest-gain feature exceeding max_feature_gain_share;
        # under diffuse multi-feature drift (all shares <= max_feature_gain_share),
        # fall back to the #1 top-gain feature so high-AUC shift is never left unmitigated.
        drop_feat = over_share[0] if over_share else top_feat
        kept.remove(drop_feat)
        dropped.append(drop_feat)
        adv = adversarial_validation(
            reference_df,
            recent_df,
            kept,
            n_splits=n_splits,
            auc_threshold=drop_auc_threshold,
            seed=seed,
        )

    adv.drifted_features = list(dropped)
    adv.high_gain_share_features = [
        f for f, s in adv.top_features_by_gain
        if float(s) > float(max_feature_gain_share)
    ]
    return kept, dropped, adv


def check_importance_decay(
    fold_importances: Sequence[Mapping[str, float]],
    *,
    spearman_threshold: float = 0.30,
    top3_drop_ratio: float = 0.50,
) -> ImportanceDecayResult:
    """Monitor cross-fold feature importance stability.

    Normalizes gain per fold to sum to 1.0. Triggers an alarm if any adjacent
    fold pair has ``Spearman(imp_f, imp_{f-1}) < spearman_threshold`` OR if any
    former top-3 feature loses more than ``top3_drop_ratio`` (default 50%) of
    its normalized share.
    """
    if not fold_importances:
        return ImportanceDecayResult(
            alarm=False,
            min_spearman=1.0,
            pair_spearmans=[],
            dropped_top3_features=[],
            normalized_fold_importances=[],
        )

    all_feats = sorted({k for imp in fold_importances for k in imp.keys()})
    norm_folds: List[Dict[str, float]] = []
    for imp in fold_importances:
        total = float(sum(max(0.0, float(imp.get(f, 0.0))) for f in all_feats))
        if total > 0.0:
            norm_folds.append({f: max(0.0, float(imp.get(f, 0.0))) / total for f in all_feats})
        else:
            norm_folds.append({f: 0.0 for f in all_feats})

    if len(norm_folds) < 2:
        return ImportanceDecayResult(
            alarm=False,
            min_spearman=1.0,
            pair_spearmans=[],
            dropped_top3_features=[],
            normalized_fold_importances=norm_folds,
        )

    pair_spearmans: List[float] = []
    dropped_top3: List[Dict[str, object]] = []
    alarm = False

    for f_idx in range(1, len(norm_folds)):
        prev_imp = norm_folds[f_idx - 1]
        curr_imp = norm_folds[f_idx]

        v_prev = np.array([prev_imp[f] for f in all_feats], dtype=float)
        v_curr = np.array([curr_imp[f] for f in all_feats], dtype=float)

        if len(all_feats) < 2:
            rho = 1.0
        elif np.std(v_prev) <= 1e-12 or np.std(v_curr) <= 1e-12:
            rho = 0.0
        else:
            r_val, _ = spearmanr(v_prev, v_curr)
            rho = float(r_val) if np.isfinite(r_val) else 0.0

        pair_spearmans.append(rho)
        if rho < float(spearman_threshold):
            alarm = True

        # Check former top-3 features with positive share
        prev_ranked = sorted(
            [(f, prev_imp[f]) for f in all_feats if prev_imp[f] > 0.0],
            key=lambda kv: (-kv[1], kv[0]),
        )[:3]
        for feat, prev_share in prev_ranked:
            curr_share = curr_imp[feat]
            rel_drop = (prev_share - curr_share) / prev_share
            if rel_drop > float(top3_drop_ratio):
                alarm = True
                dropped_top3.append(
                    {
                        "fold_pair": (f_idx - 1, f_idx),
                        "feature": feat,
                        "prev_share": prev_share,
                        "curr_share": curr_share,
                        "relative_drop": rel_drop,
                    }
                )

    min_sp = float(min(pair_spearmans)) if pair_spearmans else 1.0
    return ImportanceDecayResult(
        alarm=alarm,
        min_spearman=min_sp,
        pair_spearmans=pair_spearmans,
        dropped_top3_features=dropped_top3,
        normalized_fold_importances=norm_folds,
    )


def check_turnover_breaker(
    scores_df: pd.DataFrame,
    *,
    top_n: int = 5,
    window: int = 20,
    threshold: float = 0.30,
    rebalance_every: int = 1,
) -> TurnoverBreakerResult:
    """Evaluate rolling one-way turnover of the top-N book (report-only).

    Triggers an alarm if the rolling ``window``-day mean one-way turnover
    exceeds ``threshold`` (default 0.30/day), recording the report-only
    recommendation ``"freeze holdings"``. When ``rebalance_every > 1``,
    holdings are updated every ``rebalance_every`` bars and held constant
    between rebalances.
    """
    step = max(1, int(rebalance_every))
    if scores_df.empty or len(scores_df) < 2:
        return TurnoverBreakerResult(
            alarm=False,
            max_rolling_turnover=0.0,
            mean_daily_turnover=0.0,
            threshold=float(threshold),
            window=int(window),
            recommended_action="none",
        )

    weights = pd.DataFrame(np.nan, index=scores_df.index, columns=scores_df.columns, dtype=float)
    for pos in range(0, len(scores_df), step):
        row = scores_df.iloc[pos]
        valid = row[np.isfinite(row.to_numpy(dtype=float))]
        row_w = np.zeros(len(scores_df.columns), dtype=float)
        if not valid.empty:
            k = min(int(top_n), len(valid))
            # Deterministic tie-break by symbol name
            ranked_syms = sorted(valid.index, key=lambda s: (-float(valid[s]), str(s)))[:k]
            w = 1.0 / float(k)
            for sym in ranked_syms:
                row_w[scores_df.columns.get_loc(sym)] = w
        weights.iloc[pos] = row_w
    weights = weights.ffill().fillna(0.0)

    daily_to = 0.5 * weights.diff().abs().sum(axis=1).iloc[1:]
    if daily_to.empty:
        return TurnoverBreakerResult(
            alarm=False,
            max_rolling_turnover=0.0,
            mean_daily_turnover=0.0,
            threshold=float(threshold),
            window=int(window),
            recommended_action="none",
        )

    mean_to = float(daily_to.mean())
    eff_win = min(int(window), len(daily_to))
    rolling_to = daily_to.rolling(eff_win, min_periods=eff_win).mean().dropna()
    max_roll = float(rolling_to.max()) if not rolling_to.empty else mean_to

    alarm = bool(np.isfinite(max_roll) and max_roll > float(threshold))
    return TurnoverBreakerResult(
        alarm=alarm,
        max_rolling_turnover=max_roll,
        mean_daily_turnover=mean_to,
        threshold=float(threshold),
        window=int(window),
        recommended_action="freeze holdings" if alarm else "none",
    )


def check_concept_drift(
    feature_panels: Mapping[str, pd.DataFrame],
    labels: pd.DataFrame,
    discovery_dates: pd.Index,
    combiner_dates: pd.Index,
    *,
    min_assets: int = 3,
    min_abs_ic: float = 0.01,
) -> ConceptDriftResult:
    """Detect P(Y|X) concept drift (IC sign flips and decay) strictly on discovery vs combiner dates.

    Never touches holdout dates.
    """
    from amine.fitness import fast_rank_ic

    disc_labels = labels.loc[labels.index.intersection(discovery_dates)]
    comb_labels = labels.loc[labels.index.intersection(combiner_dates)]

    flipped: List[str] = []
    surviving: List[str] = []
    per_feature: Dict[str, Dict[str, float | bool]] = {}

    for name, panel in feature_panels.items():
        ic_d_s = fast_rank_ic(
            panel.loc[panel.index.intersection(discovery_dates)],
            disc_labels,
            min_assets=min_assets,
        ).dropna()
        ic_c_s = fast_rank_ic(
            panel.loc[panel.index.intersection(combiner_dates)],
            comb_labels,
            min_assets=min_assets,
        ).dropna()
        disc_ic = float(ic_d_s.mean()) if not ic_d_s.empty else 0.0
        comb_ic = float(ic_c_s.mean()) if not ic_c_s.empty else 0.0
        sign_flipped = bool(
            (disc_ic * comb_ic < 0.0)
            and (abs(disc_ic) >= float(min_abs_ic) or abs(comb_ic) >= float(min_abs_ic))
        )
        decay_ratio = float(comb_ic / disc_ic) if abs(disc_ic) > 1e-9 else 1.0
        per_feature[name] = {
            "discovery_ic": disc_ic,
            "combiner_ic": comb_ic,
            "decay_ratio": decay_ratio,
            "sign_flipped": sign_flipped,
        }
        if sign_flipped:
            flipped.append(name)
        else:
            surviving.append(name)

    return ConceptDriftResult(
        alarm=bool(len(flipped) > 0),
        flipped_features=flipped,
        surviving_features=surviving,
        per_feature=per_feature,
    )
