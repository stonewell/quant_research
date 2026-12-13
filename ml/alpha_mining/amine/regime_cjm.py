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
    jump_penalty_up: Optional[float] = None
    jump_penalty_down: Optional[float] = None
    use_fast_slow_features: bool = False
    temperature: float = 1.0
    centroids_: Optional[np.ndarray] = None
    feat_mean_: Optional[float] = None
    feat_std_: Optional[float] = None

    def __post_init__(self) -> None:
        if not (2 <= int(self.n_states) <= 4):
            raise ValueError(f"OnlineCausalCJM.n_states must be in [2, 4], got {self.n_states}")
        if float(self.jump_penalty) < 0.0:
            raise ValueError(f"OnlineCausalCJM.jump_penalty must be >= 0, got {self.jump_penalty}")
        if self.jump_penalty_up is not None and float(self.jump_penalty_up) < 0.0:
            raise ValueError(
                f"OnlineCausalCJM.jump_penalty_up must be >= 0, got {self.jump_penalty_up}"
            )
        if self.jump_penalty_down is not None and float(self.jump_penalty_down) < 0.0:
            raise ValueError(
                f"OnlineCausalCJM.jump_penalty_down must be >= 0, got {self.jump_penalty_down}"
            )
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
    def extract_fast_slow_market_features(
        close_panel: pd.DataFrame,
        volume_panel: Optional[pd.DataFrame] = None,
    ) -> pd.DataFrame:
        """Extract strictly causal (``<= t``) fast-slow regime features (ML10).

        Includes:
        - ``trend_20_60``: ``sma_20 / sma_60 - 1`` of the equal-weight market index.
        - ``breadth_20``: fraction of assets above 20d SMA, centered around 0.5.
        - ``breadth_thrust_5d``: ``breadth_10(t) - breadth_10(t - 5)``.
        - ``vol_thrust_5_20``: ``log(mkt_vol_5 / mkt_vol_20)`` (0.0 when ``volume_panel`` is absent).
        - ``down_vol_ratio``: trailing 10d vs 60d downside semi-deviation ratio of market return.
        - ``cs_dispersion``: cross-sectional std of daily asset returns.
        """
        close = close_panel.astype(float)
        daily_ret = close.pct_change()
        mkt_ret = daily_ret.mean(axis=1).fillna(0.0)
        mkt_idx = (1.0 + mkt_ret).cumprod()
        sma_20 = mkt_idx.rolling(20, min_periods=1).mean()
        sma_60 = mkt_idx.rolling(60, min_periods=1).mean()
        trend_20_60 = ((sma_20 / sma_60.where(sma_60 > 1e-12)) - 1.0).fillna(0.0)

        asset_sma_20 = close.rolling(20, min_periods=1).mean()
        valid20 = close.notna() & asset_sma_20.notna()
        denom20 = valid20.sum(axis=1).replace(0, np.nan)
        breadth_20 = (((close > asset_sma_20) & valid20).sum(axis=1) / denom20 - 0.5).fillna(0.0)

        asset_sma_10 = close.rolling(10, min_periods=1).mean()
        valid10 = close.notna() & asset_sma_10.notna()
        denom10 = valid10.sum(axis=1).replace(0, np.nan)
        breadth_10 = (((close > asset_sma_10) & valid10).sum(axis=1) / denom10).fillna(0.5)
        breadth_thrust_5d = (breadth_10 - breadth_10.shift(5)).fillna(0.0)

        if volume_panel is not None:
            vol = volume_panel.reindex(index=close.index, columns=close.columns).astype(float)
            mkt_vol = vol.clip(lower=0.0).sum(axis=1)
            mkt_vol_5 = mkt_vol.rolling(5, min_periods=1).mean()
            mkt_vol_20 = mkt_vol.rolling(20, min_periods=1).mean()
            ratio_v = (mkt_vol_5 / mkt_vol_20.where(mkt_vol_20 > 1e-12)).where(mkt_vol_5 > 1e-12)
            vol_thrust_5_20 = (
                np.log(ratio_v.where(ratio_v > 1e-12))
                .replace([np.inf, -np.inf], np.nan)
                .fillna(0.0)
            )
        else:
            vol_thrust_5_20 = pd.Series(0.0, index=close.index, dtype=float)

        neg_ret = np.minimum(mkt_ret, 0.0)
        neg_sq = neg_ret * neg_ret
        down_vol_10 = np.sqrt(neg_sq.rolling(10, min_periods=2).mean())
        down_vol_60 = np.sqrt(neg_sq.rolling(60, min_periods=5).mean())
        down_vol_ratio = (
            (down_vol_10 / down_vol_60.where(down_vol_60 > 1e-12))
            .replace([np.inf, -np.inf], np.nan)
            .fillna(1.0)
        )

        cs_disp = daily_ret.std(axis=1, ddof=1).fillna(0.0)

        return pd.DataFrame(
            {
                "trend_20_60": trend_20_60.astype(float),
                "breadth_20": breadth_20.astype(float),
                "breadth_thrust_5d": breadth_thrust_5d.astype(float),
                "vol_thrust_5_20": vol_thrust_5_20.astype(float),
                "down_vol_ratio": down_vol_ratio.astype(float),
                "cs_dispersion": cs_disp.astype(float),
            },
            index=close.index,
            dtype=float,
        )

    @staticmethod
    def _composite_signal(
        features: pd.DataFrame,
        *,
        use_fast_slow_features: bool = False,
    ) -> pd.Series:
        """Combine trend and breadth (plus optional fast-slow thrust) into a 1D signed regime signal."""
        if (
            use_fast_slow_features
            and "breadth_thrust_5d" in features.columns
            and "vol_thrust_5_20" in features.columns
        ):
            bt = features["breadth_thrust_5d"]
            vt = features["vol_thrust_5_20"].clip(-1.0, 1.0)
            sig = (
                10.0 * features["trend_20_60"]
                + 2.0 * features["breadth_20"]
                + 4.0 * bt
                + 0.5 * vt * np.sign(bt)
            )
            return sig.fillna(0.0).astype(float)
        sig = 10.0 * features["trend_20_60"] + 2.0 * features["breadth_20"]
        return sig.fillna(0.0).astype(float)

    def _transition_matrix(self) -> np.ndarray:
        k = int(self.n_states)
        mat = np.zeros((k, k), dtype=float)
        pen_down = float(self.jump_penalty if self.jump_penalty_down is None else self.jump_penalty_down)
        pen_up = float(self.jump_penalty if self.jump_penalty_up is None else self.jump_penalty_up)
        off_down = float(np.exp(-pen_down))
        off_up = float(np.exp(-pen_up))
        for i in range(k):
            for j in range(k):
                if i == j:
                    mat[i, j] = 1.0
                elif j < i:
                    mat[i, j] = off_down ** (i - j)
                else:
                    mat[i, j] = off_up ** (j - i)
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
        sig = self._composite_signal(
            sub, use_fast_slow_features=bool(self.use_fast_slow_features)
        ).to_numpy(dtype=float)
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
        sig = self._composite_signal(
            features, use_fast_slow_features=bool(self.use_fast_slow_features)
        ).to_numpy(dtype=float)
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
    jump_penalty_up: Optional[float] = None,
    jump_penalty_down: Optional[float] = None,
    use_fast_slow_features: bool = False,
    volume_panel: Optional[pd.DataFrame] = None,
    temperature: float = 1.0,
    fit_dates: Optional[pd.Index] = None,
) -> OnlineCausalCJM:
    """Fit an ``OnlineCausalCJM`` strictly on ``fit_dates``."""
    feats = (
        OnlineCausalCJM.extract_fast_slow_market_features(close_panel, volume_panel=volume_panel)
        if use_fast_slow_features
        else OnlineCausalCJM.extract_market_features(close_panel)
    )
    model = OnlineCausalCJM(
        n_states=n_states,
        jump_penalty=jump_penalty,
        jump_penalty_up=jump_penalty_up,
        jump_penalty_down=jump_penalty_down,
        use_fast_slow_features=use_fast_slow_features,
        temperature=temperature,
    )
    return model.fit(feats, fit_dates=fit_dates)


def filter_regime_probs(
    close_panel: pd.DataFrame,
    *,
    n_states: int = 3,
    jump_penalty: float = 5.0,
    jump_penalty_up: Optional[float] = None,
    jump_penalty_down: Optional[float] = None,
    use_fast_slow_features: bool = False,
    volume_panel: Optional[pd.DataFrame] = None,
    temperature: float = 1.0,
    fit_dates: Optional[pd.Index] = None,
) -> pd.DataFrame:
    """Convenience helper returning causal ``(date x K)`` CJM posterior probabilities."""
    feats = (
        OnlineCausalCJM.extract_fast_slow_market_features(close_panel, volume_panel=volume_panel)
        if use_fast_slow_features
        else OnlineCausalCJM.extract_market_features(close_panel)
    )
    model = OnlineCausalCJM(
        n_states=n_states,
        jump_penalty=jump_penalty,
        jump_penalty_up=jump_penalty_up,
        jump_penalty_down=jump_penalty_down,
        use_fast_slow_features=use_fast_slow_features,
        temperature=temperature,
    ).fit(feats, fit_dates=fit_dates)
    return model.filter_probs(feats)
