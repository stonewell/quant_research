"""Research/search paths supply an EXPLICIT cost basis (`BASE_VERSION 3.1.0`).

Why this file exists: `BaseBlendAllocationStrategy` no longer self-derives the
risk-stop anchor from a bar's close. A blend candidate arriving with no
`params["entry_cost_basis"]` raises, and `_portfolio_score`'s `except` swallows
that into a `-inf` Sharpe -- i.e. every blend candidate silently lost. This
search path has no operator ledger, so the arm is chosen deliberately:
`reference` (decision-day close), the exact value the pre-3.1 kernel
self-derived, which keeps candidate scores and the winner bit-identical.

What is pinned:

  1. WITHOUT the basis the blend candidate is `-inf` (the defect, quoted);
     WITH it the score is finite AND equals the explicitly supplied
     `reference` arm -- i.e. the merge is that arm and nothing else.
  2. The probe is the STOP BAR, which separates the reference arm from any
     other arm (Rule 10): `cost=90.0` on a 2%/bar decline stops 5 bars later
     than the close-tracked anchor. So "bit-identical" is not asserted against
     an insensitive metric.
  3. `_params_with_reference_cost_basis` never mutates the caller's dict (the
     winning params are persisted to `strategy.json`) and an explicit
     `entry_cost_basis` already in `params` always wins.
  4. `StrategyGenerator.generate`'s UNGUARDED final-winner `generate_weights`
     call also carries the arm (a blend winner there would abort the run).

100% offline: synthetic OHLCV only (`common.testing.make_ohlcv_from_closes`).
"""

import warnings

import numpy as np
import pandas as pd
import pytest

from common.testing import make_ohlcv_from_closes

from stratgen.generator import (
    GeneratedStrategySpec,
    GeneratorConfig,
    StrategyGenerator,
    _params_with_reference_cost_basis,
    _portfolio_score,
    _reference_entry_cost_basis,
)

from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy
from research_strategy.rs.config import StrategyConfig

_SUBJECT = "600519.SH"
_N_DAYS = 40
_FOREIGN_COST = 90.0  # deliberately different from every close in the fixture


# ---------------------------------------------------------------------------
# synthetic universe (offline)
# ---------------------------------------------------------------------------


def _decline_universe(n_days: int = _N_DAYS) -> dict:
    """`_SUBJECT` closes 100, 100, then -2%/bar; the rest is flat at 100.

    Bar 1 (the first bar with a prior-day holding) closes at exactly 100.0, so the
    close-tracked anchor and a `_FOREIGN_COST` anchor predict different stop bars.
    """
    t = np.arange(n_days)
    subject = np.empty(n_days, dtype=float)
    subject[0] = 100.0
    subject[1] = 100.0
    subject[2:] = 100.0 * np.power(0.98, np.arange(1, n_days - 1))
    steady = np.full(n_days, 100.0)
    universe = {
        _SUBJECT: make_ohlcv_from_closes(subject),
        "600000.SH": make_ohlcv_from_closes(steady),
        "601857.SH": make_ohlcv_from_closes(steady),
        "BIL": make_ohlcv_from_closes(steady),
    }
    dates = pd.bdate_range("2021-01-04", periods=n_days)
    for df in universe.values():
        df.index = dates
    return universe


def _make_cfg() -> StrategyConfig:
    """Deterministic engine: fixed-percent stop, nothing else can release the name."""
    cfg = StrategyConfig(cash_proxy="BIL")
    cfg.blend_stop_mode = "fixed_pct"
    cfg.blend_enable_vol_targeting = False
    cfg.blend_enable_cyq_quality_gate = False
    cfg.blend_enable_structural_regime = False
    cfg.blend_min_entry_bars = 1
    cfg.blend_min_holding_bars = 200
    cfg.blend_min_weight_change = 0.05
    cfg.blend_max_single_position = 0.20
    cfg.blend_bull_max_single_position = 0.20
    cfg.blend_dynamic_cash_deployment = True
    cfg.blend_preemptive_thrust_deployment = False
    cfg.blend_weighting_mode = "static"
    return cfg


class _ConstantHoldingSub:
    def __init__(self, symbol: str, weight: float):
        self._symbol = symbol
        self._weight = weight

    def generate_weights(self, universe, params=None):
        idx = next(iter(universe.values())).index
        out = pd.DataFrame(np.nan, index=idx, columns=list(universe.keys()))
        out.iloc[0] = 0.0
        out.loc[idx[0], self._symbol] = self._weight
        return out


class _HoldingBlend(BaseBlendAllocationStrategy):
    """A real blend kernel that HOLDS `_SUBJECT`, so it demands a basis."""

    def __init__(self, config=None):
        super().__init__(name="research_cost_basis_blend", param_prefix="blend", config=config)

    def get_sub_strategies(self, universe, params=None):
        return {"const": _ConstantHoldingSub(_SUBJECT, 0.30)}

    def get_sub_strategy_weights(self, params=None):
        return {"const": 1.0}

    def explain_weights(self, params):
        return "test fixture: constant 30% holding"

    def warmup_bars(self, params=None):
        return 1


class _StaticTemplate:
    """Control: a non-blend template, which never reads the basis."""

    name = "research_cost_basis_static_control"
    version = "1.0.0"

    def generate_weights(self, universe, params):
        idx = next(iter(universe.values())).index
        row = pd.Series(0.0, index=list(universe.keys()))
        row[_SUBJECT] = 0.30
        return pd.DataFrame([row], index=[idx[0]])

    def explain_weights(self, params):
        return "control"

    def warmup_bars(self, params):
        return 1


def _dense_book(sparse: pd.DataFrame) -> pd.DataFrame:
    return sparse.ffill().fillna(0.0)


def _stop_bar(weights: pd.DataFrame) -> pd.Timestamp:
    """First bar the held name goes flat -- the arm-sensitive probe (Rule 10)."""
    held = _dense_book(weights)[_SUBJECT]
    assert float(held.iloc[0]) > 1e-4, "fixture error: nothing was ever held"
    return held[held <= 0.0].index[0]


# ---------------------------------------------------------------------------
# 1. the defect, and the explicit `reference` arm that closes it
# ---------------------------------------------------------------------------


def test_blend_candidate_without_basis_is_minus_inf():
    """The defect behind this fix, quoted directly from the kernel.

    `_portfolio_score` now always merges the arm in, so `-inf` is no longer
    reachable through it -- the raise is asserted on the RAW call the merge feeds,
    and the score that used to be swallowed into `-inf` is now finite.

    (The pre-fix `_portfolio_score` path is gone, exactly as the fix intends: it is
    the merge, not a caught exception, that decides the outcome now.)
    """
    universe = _decline_universe()
    template = _HoldingBlend(config=_make_cfg())
    params = {"rebalance_freq_days": 5}

    with pytest.raises(ValueError, match="no operator cost basis"):
        template.generate_weights(universe, params)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = _portfolio_score(universe, template, params, GeneratorConfig())

    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)], (
        "_portfolio_score fell back to its -inf path: the basis was not merged"
    )
    assert np.isfinite(res["sharpe_ratio"])


def test_portfolio_score_injects_the_explicit_reference_arm():
    """Score is finite AND bit-identical to the hand-supplied reference arm."""
    universe = _decline_universe()
    template = _HoldingBlend(config=_make_cfg())
    cfg = GeneratorConfig()
    params = {"rebalance_freq_days": 5}
    params_before = dict(params)

    scored = _portfolio_score(universe, template, params, cfg)

    # The merge is a copy, never an in-place mutation of the caller's params.
    assert params == params_before, "_portfolio_score mutated the caller's params"

    reference_params = dict(
        params, entry_cost_basis=_reference_entry_cost_basis(universe)
    )
    explicit = _portfolio_score(universe, template, reference_params, cfg)

    assert np.isfinite(scored["sharpe_ratio"])
    assert scored["sharpe_ratio"] == explicit["sharpe_ratio"]
    assert scored["total_rebalances"] == explicit["total_rebalances"]


def test_injected_arm_is_the_reference_close_not_any_arm():
    """Rule 10 probe: the STOP BAR separates the reference arm from another cost.

    Close-tracked anchor (100.0 at the first held bar) -> threshold 92.00 -> first
    close below it is index 6 (90.39); `_FOREIGN_COST` (90.0) -> threshold 82.80 ->
    index 11 (81.71). Different bars => the merged basis is genuinely the close and
    not "any positive number will do".
    """
    universe = _decline_universe()
    template = _HoldingBlend(config=_make_cfg())
    params = {"rebalance_freq_days": 5}

    injected_weights = template.generate_weights(
        universe, _params_with_reference_cost_basis(universe, params)
    )
    foreign_weights = template.generate_weights(
        universe, dict(params, entry_cost_basis={_SUBJECT: _FOREIGN_COST})
    )

    close_bar = _stop_bar(injected_weights)
    foreign_bar = _stop_bar(foreign_weights)
    assert close_bar != foreign_bar, "fixture error: the two arms are not separable"

    closes = universe[_SUBJECT]["Close"]
    assert close_bar == closes[closes < 0.92 * 100.0].index[0]
    assert foreign_bar == closes[closes < 0.92 * _FOREIGN_COST].index[0]


def test_explicit_caller_basis_wins_over_the_search_arm():
    universe = _decline_universe()
    params = {"entry_cost_basis": {_SUBJECT: _FOREIGN_COST}}
    merged = _params_with_reference_cost_basis(universe, params)
    assert merged is params
    assert merged["entry_cost_basis"] == {_SUBJECT: _FOREIGN_COST}


def test_static_template_is_unaffected_by_the_injected_key():
    """A non-blend candidate scores the same, so the merge cannot move the search."""
    universe = _decline_universe()
    cfg = GeneratorConfig()
    params = {"rebalance_freq_days": 5}

    plain = _portfolio_score(universe, _StaticTemplate(), params, cfg)
    merged = _portfolio_score(
        universe, _StaticTemplate(), _params_with_reference_cost_basis(universe, params), cfg
    )
    assert plain["sharpe_ratio"] == merged["sharpe_ratio"]


# ---------------------------------------------------------------------------
# 2. the UNGUARDED final-winner call in `generate()`
# ---------------------------------------------------------------------------


def test_generate_final_winner_weights_carry_the_arm_without_leaking_it(monkeypatch):
    """`generate()`'s second `generate_weights` call must not raise and must not
    persist `{symbol: Series}` into `strategy.json`'s `params`."""
    universe = _decline_universe()
    template = _HoldingBlend(config=_make_cfg())
    params = {"rebalance_freq_days": 5}
    winner = {
        "template": template,
        "params": params,
        "res": {"sharpe_ratio": 1.0, "total_rebalances": 1},
        "score": 1.0,
        "total_rebalances": 1,
        "total_turnover": 0.0,
        "ers_passed": True,
        "ers_percentile": 0.99,
        "n_trials": 1,
        "trusted": True,
        "factor_context": None,
        "factor_tiebreak_used": False,
    }
    monkeypatch.setattr(
        "stratgen.generator._search_allocation", lambda *a, **k: winner
    )

    spec = StrategyGenerator(GeneratorConfig()).generate(universe)

    assert isinstance(spec, GeneratedStrategySpec)
    assert not spec.target_weights.empty
    assert "entry_cost_basis" not in spec.params
    assert params == {"rebalance_freq_days": 5}
