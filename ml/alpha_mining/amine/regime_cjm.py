"""Online Causal Continuous Jump Model (CJM) for trend/regime conditioning (ML8).

Pure ``numpy`` and ``pandas`` implementation with strictly causal forward-only
filtering recursion ``p_{t, r}``. There is NO backward Viterbi or forward-backward
smoothing pass: modifying any market bar at ``s > t`` is guaranteed to leave
``p_{u, r}`` for ``u <= t`` unchanged to machine precision (``< 1e-12``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd


@dataclass
class OnlineCausalCJM:
    """Strictly causal forward-only Continuous Jump Model (K <= 4 macro states).

    State ``0`` corresponds to the lowest-trend/defensive state and state
    ``n_states - 1`` corresponds to the highest-trend/offensive state.
    """

    n_states: int = 3
    jump_penalty: float = 5.0
    temperature: float = 1.0
    centroids_: Optional[np.ndarray] = None
    feat_mean_: Optional[float] = None
    feat_std_: Optional[float] = None

    def __post_init__(self) -> None:
        if not (2 <= int(self.n_states) <= 4):
            raise ValueError(f"OnlineCausalCJM.n_states must be in [2, 4], got {self.n_states}")
        if float(self.jump_penalty) < 0.0:
            raise ValueError(f"OnlineCausalCJM.jump_penalty must be >= 0, got {self.jump_penalty}")
        if float(self.temperature) <= 0.0:
            raise ValueError(f"OnlineCausalCJM.temperature must be > 0, got {self.temperature}")

    @staticmethod
    def extract_market_features(close_panel: pd.DataFrame) -> pd.DataFrame:
        """Extract strictly causal daily market state features from ``close_panel``.

        Features (each computed strictly from bars ``<= t``):
        - ``trend_20_60``: ``sma_20 / sma_60 - 1`` of the equal-weight market index.
        - ``breadth_20``: cross-sectional fraction of assets above their 20d SMA,
          centered around 0.5.
        - ``cs_dispersion``: cross-sectional std of daily asset returns.
        """
        close = close_panel.astype(float)
        daily_ret = close.pct_change()
        mkt_ret = daily_ret.mean(axis=1).fillna(0.0)
        mkt_idx = (1.0 + mkt_ret).cumprod()
        sma_20 = mkt_idx.rolling(20, min_periods=1).mean()
        sma_60 = mkt_idx.rolling(60, min_periods=1).mean()
        trend_20_60 = (sma_20 / sma_60.where(sma_60 > 1e-12)) - 1.0

        asset_sma_20 = close.rolling(20, min_periods=1).mean()
        valid = close.notna() & asset_sma_20.notna()
        above = (close > asset_sma_20) & valid
        denom = valid.sum(axis=1).replace(0, np.nan)
        breadth_20 = (above.sum(axis=1) / denom) - 0.5

        cs_disp = daily_ret.std(axis=1, ddof=1).fillna(0.0)

        return pd.DataFrame(
            {
                "trend_20_60": trend_20_60.fillna(0.0),
                "breadth_20": breadth_20.fillna(0.0),
                "cs_dispersion": cs_disp,
            },
            index=close.index,
            dtype=float,
        )

    @staticmethod
    def _composite_signal(features: pd.DataFrame) -> pd.Series:
        """Combine trend and breadth into a 1D signed regime signal (causal per row)."""
        sig = 10.0 * features["trend_20_60"] + 2.0 * features["breadth_20"]
        return sig.fillna(0.0).astype(float)

    def _transition_matrix(self) -> np.ndarray:
        k = int(self.n_states)
        mat = np.zeros((k, k), dtype=float)
        off_w = float(np.exp(-float(self.jump_penalty)))
        for i in range(k):
            for j in range(k):
                if i == j:
                    mat[i, j] = 1.0
                else:
                    mat[i, j] = off_w ** abs(i - j)
            mat[i] /= mat[i].sum()
        return mat

    def fit(
        self,
        features: pd.DataFrame,
        *,
        fit_dates: Optional[pd.Index] = None,
    ) -> "OnlineCausalCJM":
        """Calibrate ordered state centroids strictly on ``fit_dates`` (or full ``features``)."""
        sub = features.loc[features.index.intersection(fit_dates)] if fit_dates is not None else features
        sig = self._composite_signal(sub).to_numpy(dtype=float)
        fin = sig[np.isfinite(sig)]
        if len(fin) < 3:
            self.feat_mean_ = 0.0
            self.feat_std_ = 1.0
        else:
            self.feat_mean_ = float(np.mean(fin))
            sd = float(np.std(fin, ddof=1))
            self.feat_std_ = sd if (np.isfinite(sd) and sd > 1e-9) else 1.0

        k = int(self.n_states)
        # Ordered state prototypes in z-score space from defensive (-1.25) to offensive (+1.25)
        self.centroids_ = np.linspace(-1.25, 1.25, k, dtype=float)
        return self

    def filter_probs(self, features: pd.DataFrame) -> pd.DataFrame:
        """Run strictly forward-only CJM filtering recursion ``p_{t, r}``.

        Returns a ``(date x n_states)`` DataFrame with rows summing to ``1.0``.
        """
        if self.centroids_ is None or self.feat_mean_ is None or self.feat_std_ is None:
            self.fit(features)

        assert self.centroids_ is not None
        assert self.feat_mean_ is not None
        assert self.feat_std_ is not None

        k = int(self.n_states)
        trans = self._transition_matrix()
        sig = self._composite_signal(features).to_numpy(dtype=float)
        z_sig = (sig - self.feat_mean_) / self.feat_std_

        n = len(features)
        probs = np.zeros((n, k), dtype=float)
        p_prev = np.full(k, 1.0 / float(k), dtype=float)
        temp = float(self.temperature)

        for t in range(n):
            p_pred = p_prev if t == 0 else (p_prev @ trans)
            val = z_sig[t]
            if not np.isfinite(val):
                p_curr = p_pred.copy()
            else:
                log_lik = -0.5 * ((val - self.centroids_) ** 2) / temp
                log_lik -= float(np.max(log_lik))
                lik = np.exp(log_lik)
                p_curr = p_pred * lik
            s = float(p_curr.sum())
            if not np.isfinite(s) or s <= 0.0:
                p_curr = np.full(k, 1.0 / float(k), dtype=float)
            else:
                p_curr = p_curr / s
            probs[t] = p_curr
            p_prev = p_curr

        cols = [f"state_{r}" for r in range(k)]
        return pd.DataFrame(probs, index=features.index, columns=cols, dtype=float)


def fit_causal_cjm(
    close_panel: pd.DataFrame,
    *,
    n_states: int = 3,
    jump_penalty: float = 5.0,
    temperature: float = 1.0,
    fit_dates: Optional[pd.Index] = None,
) -> OnlineCausalCJM:
    """Fit an ``OnlineCausalCJM`` strictly on ``fit_dates``."""
    feats = OnlineCausalCJM.extract_market_features(close_panel)
    model = OnlineCausalCJM(
        n_states=n_states,
        jump_penalty=jump_penalty,
        temperature=temperature,
    )
    return model.fit(feats, fit_dates=fit_dates)


def filter_regime_probs(
    close_panel: pd.DataFrame,
    *,
    n_states: int = 3,
    jump_penalty: float = 5.0,
    temperature: float = 1.0,
    fit_dates: Optional[pd.Index] = None,
) -> pd.DataFrame:
    """Convenience helper returning causal ``(date x K)`` CJM posterior probabilities."""
    feats = OnlineCausalCJM.extract_market_features(close_panel)
    model = OnlineCausalCJM(
        n_states=n_states,
        jump_penalty=jump_penalty,
        temperature=temperature,
    ).fit(feats, fit_dates=fit_dates)
    return model.filter_probs(feats)
