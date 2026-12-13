"""Standalone AllocationTemplate for ML1 Alpha Mining score panels.

Dependency Isolation Contract:
- This module MUST NEVER import ``lightgbm`` (directly or transitively).
  It consumes a precomputed OOF or holdout ``score_panel`` (date x symbol
  DataFrame) and never trains a model, allowing ``common`` / ``backtester``
  or ``pipeline`` tests to import it cleanly without ``lightgbm`` installed.

Sparse Weights & NaN vs 0.0 Contract:
- Non-rebalance rows are strictly ``NaN`` (never forward-filled).
- On every rebalance row (every ``rebalance_every`` trading bars starting from
  the first bar with finite scores), top-N ranked tradable symbols receive
  equal weight ``1 / M`` (row sum <= 1.0), and **every excluded symbol is
  written as an explicit ``0.0``** so the backtester never silently carries
  forward a stale position.

Warmup Semantics (deliberately asymmetric -- do not "fix"):
- ``warmup`` ONLY feeds :meth:`warmup_bars`, which external callers (e.g.
  ``common.allocation_search.run_walkforward``) use to prepend a warmup fold
  buffer before scoring a fold.
- :meth:`generate_weights` deliberately NEVER consumes ``warmup`` / never skips
  leading bars: the score panel it consumes is already pre-warmed over the full
  history, and the caller has already buffered the fold. Skipping again here
  would double-count the warmup.
"""

from __future__ import annotations

from typing import Dict, Mapping, Optional

import numpy as np
import pandas as pd

from common.allocation_templates import AllocationTemplate, _get_master_index


class AlphaMiningStrategy(AllocationTemplate):
    """Equal-weight top-N cross-sectional allocation driven by a precomputed ML1 score panel."""

    version: str = "1.3.0"

    def __init__(
        self,
        score_panel: Optional[pd.DataFrame] = None,
        *,
        top_n: int = 5,
        rebalance_every: int = 5,
        exit_rank_n: Optional[int] = None,
        score_ema_span: Optional[int] = None,
        weighting_mode: str = "equal",
        max_single_weight: Optional[float] = None,
        max_sector_weight: Optional[float] = None,
        sector_groups: Optional[Mapping[str, str]] = None,
        warmup: int = 0,
        name: str = "alpha_mining",
    ) -> None:
        if int(top_n) < 1:
            raise ValueError(f"top_n must be >= 1, got {top_n}")
        if int(rebalance_every) < 1:
            raise ValueError(f"rebalance_every must be >= 1, got {rebalance_every}")
        if exit_rank_n is not None and int(exit_rank_n) < int(top_n):
            raise ValueError(
                f"exit_rank_n ({exit_rank_n}) must be >= top_n ({top_n})"
            )
        if score_ema_span is not None and int(score_ema_span) < 1:
            raise ValueError(f"score_ema_span must be >= 1, got {score_ema_span}")
        if weighting_mode not in ("equal", "inv_vol"):
            raise ValueError(
                f"weighting_mode must be 'equal' or 'inv_vol', got {weighting_mode!r}"
            )
        if max_single_weight is not None and not (0.0 < float(max_single_weight) <= 1.0):
            raise ValueError(
                f"max_single_weight must be in (0, 1], got {max_single_weight}"
            )
        if max_sector_weight is not None and not (0.0 < float(max_sector_weight) <= 1.0):
            raise ValueError(
                f"max_sector_weight must be in (0, 1], got {max_sector_weight}"
            )
        if int(warmup) < 0:
            raise ValueError(f"warmup must be >= 0, got {warmup}")

        self.score_panel = score_panel
        self.top_n = int(top_n)
        self.rebalance_every = int(rebalance_every)
        self.exit_rank_n = int(exit_rank_n) if exit_rank_n is not None else None
        self.score_ema_span = int(score_ema_span) if score_ema_span is not None else None
        self.weighting_mode = str(weighting_mode)
        self.max_single_weight = (
            float(max_single_weight) if max_single_weight is not None else None
        )
        self.max_sector_weight = (
            float(max_sector_weight) if max_sector_weight is not None else None
        )
        self.sector_groups = dict(sector_groups) if sector_groups is not None else None
        self._warmup_bars = int(warmup)
        super().__init__(
            name=name,
            param_grid={},
            factor_tags=["cross_sectional_ml", "gp_alpha"],
            version=self.version,
        )

    def generate_weights(
        self,
        universe: Dict[str, pd.DataFrame],
        params: Optional[dict] = None,
    ) -> pd.DataFrame:
        """Generate sparse target weights from a precomputed score panel.

        Parameters
        ----------
        universe : Dict[str, pd.DataFrame]
            Symbol -> OHLCV DataFrame mapping.
        params : Optional[dict]
            Optional overrides actually read here: ``score_panel``, ``top_n``,
            ``rebalance_every`` (or ``holding_period``). ``warmup_bars`` is NOT
            read -- see the note below.

        Notes
        -----
        ``warmup`` is intentionally a ``warmup_bars()``-only knob: it exists so
        external walkforward drivers can prepend a fold warmup buffer
        (``common/allocation_search.py``'s ``run_walkforward`` already does
        this). This method deliberately starts rebalancing at the first bar
        with finite tradable scores and never skips leading bars from
        ``warmup``, because the score panel is pre-warmed over full history and
        skipping again would double-count the warmup.

        Returns
        -------
        pd.DataFrame
            Sparse target weights (``NaN`` on non-rebalance days; explicit
            ``0.0`` for excluded symbols and ``1/M`` for selected top-N symbols
            on rebalance days; never forward-filled).
        """
        p = params or {}
        score_panel = p.get("score_panel", self.score_panel)
        top_n = int(p.get("top_n", self.top_n))
        rebalance_every = int(
            p.get("rebalance_every", p.get("holding_period", self.rebalance_every))
        )
        exit_rank_n_raw = p.get("exit_rank_n", self.exit_rank_n)
        exit_rank_n = int(exit_rank_n_raw) if exit_rank_n_raw is not None else None
        score_ema_span_raw = p.get("score_ema_span", self.score_ema_span)
        score_ema_span = int(score_ema_span_raw) if score_ema_span_raw is not None else None
        weighting_mode = str(p.get("weighting_mode", self.weighting_mode))
        max_single_weight_raw = p.get("max_single_weight", self.max_single_weight)
        max_single_weight = (
            float(max_single_weight_raw) if max_single_weight_raw is not None else None
        )
        max_sector_weight_raw = p.get("max_sector_weight", self.max_sector_weight)
        max_sector_weight = (
            float(max_sector_weight_raw) if max_sector_weight_raw is not None else None
        )
        sector_groups = p.get("sector_groups", self.sector_groups)

        if top_n < 1:
            raise ValueError(f"top_n must be >= 1, got {top_n}")
        if rebalance_every < 1:
            raise ValueError(f"rebalance_every must be >= 1, got {rebalance_every}")
        if exit_rank_n is not None and exit_rank_n < top_n:
            raise ValueError(f"exit_rank_n ({exit_rank_n}) must be >= top_n ({top_n})")
        if score_ema_span is not None and score_ema_span < 1:
            raise ValueError(f"score_ema_span must be >= 1, got {score_ema_span}")
        if weighting_mode not in ("equal", "inv_vol"):
            raise ValueError(
                f"weighting_mode must be 'equal' or 'inv_vol', got {weighting_mode!r}"
            )
        if max_single_weight is not None and not (0.0 < max_single_weight <= 1.0):
            raise ValueError(
                f"max_single_weight must be in (0, 1], got {max_single_weight}"
            )
        if max_sector_weight is not None and not (0.0 < max_sector_weight <= 1.0):
            raise ValueError(
                f"max_sector_weight must be in (0, 1], got {max_sector_weight}"
            )

        symbols = list(universe.keys())
        if not symbols:
            return pd.DataFrame()

        master_index = _get_master_index(universe)
        if len(master_index) == 0:
            return pd.DataFrame(columns=symbols, dtype=float)

        weights = pd.DataFrame(np.nan, index=master_index, columns=symbols, dtype=float)
        if score_panel is None or score_panel.empty:
            return weights

        raw_aligned = score_panel.reindex(index=master_index, columns=symbols)
        if score_ema_span is not None and score_ema_span > 1:
            # Causal EMA: only uses scores <= t, and preserves NaNs where no score exists on day t.
            aligned_scores = (
                raw_aligned.ewm(span=score_ema_span, adjust=False, min_periods=1)
                .mean()
                .where(raw_aligned.notna())
            )
        else:
            aligned_scores = raw_aligned

        closes = pd.DataFrame(
            {
                sym: universe[sym]["Close"].reindex(master_index)
                for sym in symbols
                if "Close" in universe[sym].columns
            },
            index=master_index,
        ).reindex(columns=symbols)

        score_arr = aligned_scores.to_numpy(dtype=float)
        close_arr = closes.to_numpy(dtype=float)
        daily_rets = closes.pct_change().to_numpy(dtype=float) if weighting_mode == "inv_vol" else None
        tradable_scored = np.isfinite(score_arr) & np.isfinite(close_arr) & (close_arr > 0.0)

        # Start rebalancing on the first bar that has at least one tradable scored asset.
        # NOTE: ``self._warmup_bars`` is deliberately NOT applied here -- it only
        # feeds ``warmup_bars()`` for external walkforward fold buffering, and the
        # score panel is pre-warmed over full history. Skipping again would
        # double-count the warmup already prepended by ``run_walkforward``.
        valid_bar_positions = np.flatnonzero(tradable_scored.any(axis=1))
        if len(valid_bar_positions) == 0:
            return weights

        first_pos = int(valid_bar_positions[0])
        held_cols: set[int] = set()
        for pos in range(first_pos, len(master_index), rebalance_every):
            valid_cols = np.flatnonzero(tradable_scored[pos])
            if len(valid_cols) == 0:
                continue

            # Explicit 0.0 for EVERY symbol on a rebalance row (NaN vs 0.0 contract)
            row_w = np.zeros(len(symbols), dtype=float)

            # Deterministic top-N selection: highest score first, symbol name tie-break
            ranked = sorted(
                valid_cols,
                key=lambda c: (-float(score_arr[pos, c]), str(symbols[c])),
            )
            if exit_rank_n is not None and held_cols:
                rank_of = {c: idx + 1 for idx, c in enumerate(ranked)}
                incumbents = [
                    c for c in ranked if c in held_cols and rank_of[c] <= exit_rank_n
                ]
                chosen = incumbents[:top_n]
                if len(chosen) < top_n:
                    chosen_set = set(chosen)
                    for c in ranked:
                        if c not in chosen_set:
                            chosen.append(c)
                            chosen_set.add(c)
                            if len(chosen) >= top_n:
                                break
            else:
                chosen = ranked[: min(top_n, len(ranked))]

            held_cols = set(chosen)

            if weighting_mode == "inv_vol" and daily_rets is not None:
                raw_inv_vols: Dict[int, float] = {}
                start_idx = max(1, pos - 19)
                for c in chosen:
                    window = daily_rets[start_idx : pos + 1, c]
                    finite = window[np.isfinite(window)]
                    if len(finite) >= 2:
                        vol = float(np.std(finite, ddof=1))
                        if vol > 1e-12:
                            raw_inv_vols[c] = 1.0 / vol
                fallback_iv = (
                    float(np.median(list(raw_inv_vols.values())))
                    if raw_inv_vols
                    else 1.0
                )
                iv_vals = {c: raw_inv_vols.get(c, fallback_iv) for c in chosen}
                iv_sum = float(sum(iv_vals.values()))
                if iv_sum > 0.0:
                    for c in chosen:
                        row_w[c] = iv_vals[c] / iv_sum
                else:
                    alloc = 1.0 / float(len(chosen))
                    for c in chosen:
                        row_w[c] = alloc
            else:
                alloc = 1.0 / float(len(chosen))
                for c in chosen:
                    row_w[c] = alloc

            if max_single_weight is not None and len(chosen) > 0:
                sec_map = {
                    c: (
                        str(sector_groups.get(symbols[c], symbols[c]))
                        if sector_groups is not None
                        else str(symbols[c])
                    )
                    for c in chosen
                }
                single_capped: set[int] = set()
                sec_capped: set[str] = set()
                for _ in range(30):
                    changed = False
                    for c in chosen:
                        if row_w[c] > max_single_weight + 1e-12:
                            row_w[c] = max_single_weight
                            single_capped.add(c)
                            changed = True
                    if max_sector_weight is not None:
                        sec_totals: Dict[str, float] = {}
                        for c in chosen:
                            sec_totals[sec_map[c]] = sec_totals.get(sec_map[c], 0.0) + float(row_w[c])
                        for s, tot in sec_totals.items():
                            if tot > max_sector_weight + 1e-12:
                                sc = max_sector_weight / tot
                                for c in chosen:
                                    if sec_map[c] == s:
                                        row_w[c] *= sc
                                sec_capped.add(s)
                                changed = True
                    if not changed:
                        break
                    rem = 1.0 - float(sum(row_w[c] for c in chosen))
                    if rem <= 1e-12:
                        break
                    free_cols = [
                        c for c in chosen
                        if c not in single_capped and sec_map[c] not in sec_capped
                    ]
                    if not free_cols:
                        break
                    free_sum = float(sum(row_w[c] for c in free_cols))
                    if free_sum > 1e-12:
                        for c in free_cols:
                            row_w[c] += rem * (row_w[c] / free_sum)
                    else:
                        add = rem / float(len(free_cols))
                        for c in free_cols:
                            row_w[c] += add
                # Final safety clamp guaranteeing single, sector, and total <= 1.0 invariants
                for c in chosen:
                    if row_w[c] > max_single_weight:
                        row_w[c] = max_single_weight
                if max_sector_weight is not None:
                    sec_totals = {}
                    for c in chosen:
                        sec_totals[sec_map[c]] = sec_totals.get(sec_map[c], 0.0) + float(row_w[c])
                    for s, tot in sec_totals.items():
                        if tot > max_sector_weight + 1e-12:
                            sc = max_sector_weight / tot
                            for c in chosen:
                                if sec_map[c] == s:
                                    row_w[c] *= sc
                row_sum = float(sum(row_w[c] for c in chosen))
                if row_sum > 1.0 + 1e-12:
                    inv_sum = 1.0 / row_sum
                    for c in chosen:
                        row_w[c] *= inv_sum
            elif max_sector_weight is not None and len(chosen) > 0:
                sec_map = {
                    c: (
                        str(sector_groups.get(symbols[c], symbols[c]))
                        if sector_groups is not None
                        else str(symbols[c])
                    )
                    for c in chosen
                }
                capped_secs: set[str] = set()
                for _ in range(len(chosen) + 1):
                    sec_totals = {}
                    for c in chosen:
                        sec_totals[sec_map[c]] = sec_totals.get(sec_map[c], 0.0) + float(row_w[c])
                    over = [
                        s for s, tot in sec_totals.items()
                        if tot > max_sector_weight + 1e-12 and s not in capped_secs
                    ]
                    if not over:
                        break
                    excess = 0.0
                    for s in over:
                        tot = sec_totals[s]
                        scale = max_sector_weight / tot
                        for c in chosen:
                            if sec_map[c] == s:
                                row_w[c] *= scale
                        excess += tot - max_sector_weight
                        capped_secs.add(s)
                    uncapped_cols = [c for c in chosen if sec_map[c] not in capped_secs]
                    uncapped_sum = float(sum(row_w[c] for c in uncapped_cols))
                    if uncapped_cols and uncapped_sum > 0.0 and excess > 0.0:
                        for c in uncapped_cols:
                            row_w[c] += excess * (row_w[c] / uncapped_sum)
                    else:
                        break

            weights.iloc[pos] = row_w

        return weights

    def explain_weights(self, params: Optional[dict] = None) -> str:
        p = params or {}
        top_n = int(p.get("top_n", self.top_n))
        rebalance_every = int(
            p.get("rebalance_every", p.get("holding_period", self.rebalance_every))
        )
        weighting_mode = str(p.get("weighting_mode", self.weighting_mode))
        exit_rank_n = p.get("exit_rank_n", self.exit_rank_n)
        score_ema_span = p.get("score_ema_span", self.score_ema_span)
        max_single_weight = p.get("max_single_weight", self.max_single_weight)
        max_sector_weight = p.get("max_sector_weight", self.max_sector_weight)
        extras = []
        if exit_rank_n is not None:
            extras.append(f"exit_rank_n={exit_rank_n}")
        if score_ema_span is not None:
            extras.append(f"score_ema_span={score_ema_span}")
        if max_single_weight is not None:
            extras.append(f"max_single_weight={max_single_weight}")
        if max_sector_weight is not None:
            extras.append(f"max_sector_weight={max_sector_weight}")
        extra_str = f" ({', '.join(extras)})" if extras else ""
        return (
            f"AlphaMiningStrategy v{self.version}: consumes a precomputed ML1 "
            f"(GP + LightGBM) cross-sectional score panel without in-backtest training. "
            f"Every {rebalance_every} trading bars, allocates {weighting_mode} weight (sum <= 1.0) "
            f"to the top {top_n} highest-scoring tradable symbols{extra_str}, writes explicit 0.0 for "
            f"all excluded symbols, and leaves non-rebalance rows NaN (strict sparse weights)."
        )

    def warmup_bars(self, params: Optional[dict] = None) -> int:
        p = params or {}
        return int(p.get("warmup_bars", self._warmup_bars))
