"""Acceptance tests for the M4.1 policy kernel (`common/position_policy.py`).

Gate under test -- `docs/development_plan.md` §2.16 `M4.1`: the new pure kernel
must reproduce `common/allocation_templates.py::apply_asset_inertia` (and its
private `_step_asset_inertia`) **bit-for-bit**, because the phase goal is that
the mock `kernel_apply_asset_inertia` is cell-identical to the production
function it will later replace (M4.2/M4.3 flip the call sites).

Two rules this file refuses to bend:

  * **`NaN` is never `0.0`.** In the sparse-weights contract a `NaN` cell means
    "no instruction, carry the previous weight" and a `0.0` cell means "exit
    this position". The differential harness therefore compares the NaN mask
    and the real values SEPARATELY, and `test_differential_helper_rejects_nan_vs_zero`
    is a meta-test proving the harness itself cannot silently equate them.
  * **The assertion is never weakened to make a seed pass.** Every parametrized
    seed runs the full frame through both implementations with the same kwargs
    and demands identical index, identical columns, identical NaN positions and
    identical values (including identical real `0.0` cells).

The M4.1 kernel shipped as DEAD CODE. M4.2 flipped both call sites, and commit 2
(`BASE_VERSION 1.9.0`) made the kernel the DEFAULT. M4.4 stage D1
(`BASE_VERSION 2.0.0`) then DELETED the legacy `_step_asset_inertia` branch: the
blend engine's per-bar inertia step is `PortfolioSequencer.sequence`,
unconditionally, and `blend_use_policy_kernel=False` is an inert legacy key that
only logs a removal warning.
`test_kernel_callers_are_guarded_by_opt_in_flag` pins the remaining invariants:
on the templates side a static import scan plus behavioural no-delegation checks
(the inline `_sparse_from_daily` compression must NOT route through the kernel);
on the blend side that the kernel really is the only per-bar step, that the
legacy symbol is gone from `blend_base`, and that the inert key cannot bypass it.

The blend half is a BEHAVIOURAL call-path spy rather than a source substring check
(output equivalence cannot see a routing change when one engine is left, and the
kernel was cell-identical to the deleted step by construction). The spy patches
`PortfolioSequencer.sequence` and runs real `generate_weights` calls on the
DEFAULT config, with the inert `blend_use_policy_kernel=False` key (params and
`StrategyConfig`), and with `True`; every arm must reach the kernel from
`blend_base.py`, and the inert key must not bypass it.

Disclosed finding recorded here rather than hidden (see
`test_reapplying_kernel_to_its_own_output`): re-applying the inertia filter to
its own output is **not bit-exact** -- but that is a property of the reference
algorithm, not of the kernel. A committed buy writes
`current + (ideal - current)`, which differs from `ideal` by up to 1 ULP, so the
second pass reproduces the frame to ~2.2e-16 and never changes a NaN position or
a zero/close pattern. The kernel's second pass is bit-identical to
`apply_asset_inertia`'s second pass (asserted), so parity holds; only the
strict "f(f(x)) == f(x) bit-for-bit" phrasing is unprovable for either side.
"""

import os
import sys

import importlib.util
import logging
import subprocess
import tempfile

import numpy as np
import pandas as pd
import pytest

# Ensure project root is in sys.path
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_REPO_ROOT = _PROJECT_ROOT  # this file lives at <repo>/common/tests/, so the root IS the repo
for _root in (_PROJECT_ROOT,):
    if _root not in sys.path:
        sys.path.insert(0, _root)

from common.allocation_templates import apply_asset_inertia
from common.position_policy import (
    BLOCKING_REASON_LABELS,
    GATE5_BREADTH_CONFLUENCE_FAST_PATH,
    GATE5_BREADTH_CONFLUENCE_REASON,
    GATE5_LEGACY_VOLUME_BREAKOUT_FAST_PATH,
    GATE5_SUPER_VOLUME_FAST_PATH,
    GATE5_SUPER_VOLUME_REASON,
    AssetPolicy,
    AssetState,
    BlockingReason,
    Decision,
    ExitType,
    PolicyAction,
    PolicyContext,
    PortfolioSequencer,
    PositionPolicyConfig,
    PositionState,
    RequestSemantics,
    SparseProjector,
    blocking_reason_label,
    is_liquidation_event,
    kernel_apply_asset_inertia,
)


@pytest.fixture(autouse=True)
def _synthetic_operator_cost_basis(monkeypatch):
    """Supply the `BASE_VERSION 3.0.0` mandatory stop anchor for held symbols.

    This module predates the operator-cost-basis contract: the engine used to derive
    the stop anchor from the anchor bar's close. `entry_cost_basis` is now MANDATORY
    for a held symbol, so the harness supplies a SYNTHETIC basis (each symbol's first
    close, identical for every arm of a comparison) -- the ENGINE IS NOT RELAXED: a
    held symbol with no basis still raises `ValueError`
    (pinned by `pipeline/research_strategy/tests/test_blend_entry_cost_basis.py`).
    """
    from pipeline.research.blend.blend_base import BaseBlendAllocationStrategy

    orig = BaseBlendAllocationStrategy.generate_weights

    def _wrapped(self, universe, params=None):
        p = dict(params or {})
        if not p.get("entry_cost_basis"):
            p["entry_cost_basis"] = {
                sym: float(df["Close"].dropna().iloc[0])
                for sym, df in (universe or {}).items()
                if df is not None and not df.empty and len(df["Close"].dropna())
            }
        return orig(self, universe, p)

    monkeypatch.setattr(BaseBlendAllocationStrategy, "generate_weights", _wrapped)


# Number of randomized differential seeds. The gate asks for at least 200.
SEEDS = list(range(240))

# The commit immediately BEFORE M4.2 phase-2 / commit 1b, i.e. the last revision
# in which `common/allocation_templates.py::apply_asset_inertia` still ran its own
# per-bar loop. PINNED for the same reason as
# `pipeline/research_strategy/tests/test_blend_policy_kernel.py`: now that the
# delegation has landed, `HEAD:common/allocation_templates.py` IS the delegated
# file, so a `HEAD:`-based reference would compare the kernel against itself and
# keep passing no matter what the kernel did. The pin is also what makes the
# `position_policy`-free assertion below possible.
_LEGACY_TEMPLATES_COMMIT = "ab82318"
_LEGACY_TEMPLATES_PATH = "common/allocation_templates.py"
_LEGACY_MODULE = None


def _legacy_apply_asset_inertia():
    """The PRE-delegation `apply_asset_inertia`, loaded from a pinned git blob."""
    global _LEGACY_MODULE
    if _LEGACY_MODULE is not None:
        return _LEGACY_MODULE.apply_asset_inertia

    try:
        proc = subprocess.run(
            ["git", "show", f"{_LEGACY_TEMPLATES_COMMIT}:{_LEGACY_TEMPLATES_PATH}"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        # NOT a skip: this is the primary bit-identity gate. A skip would let the
        # whole 240-seed differential harness disappear silently.
        pytest.fail(
            f"cannot read the pre-delegation allocation_templates blob "
            f"({_LEGACY_TEMPLATES_COMMIT}:{_LEGACY_TEMPLATES_PATH}) from git: {exc}"
        )

    src = proc.stdout
    assert src.strip(), "git show returned an empty allocation_templates source"
    assert "position_policy" not in src, (
        "the pinned blob already imports the policy kernel; the differential gate "
        "would be comparing the delegation against itself (vacuous)"
    )

    tmpdir = tempfile.mkdtemp(prefix="m4_2_templates_legacy_")
    module_path = os.path.join(tmpdir, "allocation_templates_legacy.py")
    with open(module_path, "w", encoding="utf-8") as fh:
        fh.write(src)

    spec = importlib.util.spec_from_file_location("_allocation_templates_legacy", module_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # The pinned blob predates the live full-exit predicate; translate it BEFORE
    # any comparison (see the function's docstring for why this is equivalent).
    _install_full_exit_rule_on_reference(module)
    _LEGACY_MODULE = module
    return module.apply_asset_inertia


def _install_full_exit_rule_on_reference(module) -> None:
    """Translate the pinned reference to the LIVE full-exit rule, in place.

    `ab82318` predates the `is_full_exit` predicate (user instruction 2026-11-20),
    so its `sells_raw` predicate is `diff <= -sell_thresh` only: a sub-band target
    of `0` freezes there while the kernel now sells it. The translation is EXACTLY
    the new term and nothing else -- the reference's own sell band is zeroed for
    those symbols, and only those, whose cell is a full exit
    (`ideal <= 1e-4 and current > 1e-4`). That is equivalent, not a weakening:

      * for a full-exit cell `diff == ideal - current == -current <= -1e-4`, so
        `diff <= -0.0` is True -- the cell becomes a candidate exactly when
        `is_full_exit` is True;
      * every other cell keeps its own band (`thresh_t` is copied per bar), so a
        NON-ZERO trim/derisk is still filtered by the reference's original
        predicate -- the band is not globally cleared;
      * the zeroed band also lowers `buy_thresh` for those symbols, which is
        inert: a full-exit cell's `diff < 0` can never satisfy
        `diff >= buy_thresh`.

    The tenure suppression below `sells_raw` is untouched, so the reference still
    reproduces the kernel's ordering: bypass the band, NOT the tenure lock.
    """
    original = module._step_asset_inertia

    def _step_asset_inertia_with_full_exit(
        t,
        ideal_w,
        current_w,
        risky_symbols,
        symbols,
        thresh_t,
        holding_age,
        last_buy_bar,
        cash_proxy="CASH",
        em_row=None,
        asymmetric_sells=False,
        entry_threshold=None,
        min_holding_bars=0,
        asymmetric_sell_ratio=0.60,
    ):
        full_exit = (ideal_w[risky_symbols] <= 1e-4) & (current_w[risky_symbols] > 1e-4)
        if bool(full_exit.any()):
            thresh_t = thresh_t.copy()
            thresh_t[full_exit[full_exit].index] = 0.0
        return original(
            t=t,
            ideal_w=ideal_w,
            current_w=current_w,
            risky_symbols=risky_symbols,
            symbols=symbols,
            thresh_t=thresh_t,
            holding_age=holding_age,
            last_buy_bar=last_buy_bar,
            cash_proxy=cash_proxy,
            em_row=em_row,
            asymmetric_sells=asymmetric_sells,
            entry_threshold=entry_threshold,
            min_holding_bars=min_holding_bars,
            asymmetric_sell_ratio=asymmetric_sell_ratio,
        )

    module._step_asset_inertia = _step_asset_inertia_with_full_exit



# ---------------------------------------------------------------------------
# Differential harness helpers
# ---------------------------------------------------------------------------


def _first_mismatch(ref: pd.DataFrame, got: pd.DataFrame) -> str:
    """Human-readable first differing cell, or `""` when the frames match."""
    na_ref = ref.isna().to_numpy()
    na_got = got.isna().to_numpy()
    bad = np.argwhere(na_ref != na_got)
    if len(bad):
        r, c = bad[0]
        ref_v = "NaN" if na_ref[r, c] else repr(float(ref.iat[r, c]))
        got_v = "NaN" if na_got[r, c] else repr(float(got.iat[r, c]))
        return (
            f"NaN vs value at (row={ref.index[r]!r}, col={ref.columns[c]!r}): "
            f"ref={ref_v} got={got_v}"
        )
    a = ref.to_numpy(dtype=float)
    b = got.to_numpy(dtype=float)
    bad = np.argwhere(~(a == b))
    if len(bad):
        r, c = bad[0]
        return (
            f"value at (row={ref.index[r]!r}, col={ref.columns[c]!r}): "
            f"ref={a[r, c]!r} got={b[r, c]!r} delta={b[r, c] - a[r, c]!r}"
        )
    return ""


def _assert_cell_identical(ref: pd.DataFrame, got: pd.DataFrame, *, context: str) -> None:
    """The M4.1 gate: identical cells, with NaN positions checked separately.

    `NaN == 0.0` is treated as a FAILURE (see the module docstring): a missing
    instruction row and a real exit are different instructions to the backtester.
    """
    assert ref.index.equals(got.index), f"{context}: index differs"
    assert ref.columns.equals(got.columns), f"{context}: columns differ"
    mismatch = _first_mismatch(ref, got)
    assert (ref.isna() == got.isna()).all().all(), (
        f"{context}: NaN positions differ (NaN is NOT 0.0) -- {mismatch}"
    )
    try:
        np.testing.assert_array_equal(ref.to_numpy(), got.to_numpy())
    except AssertionError as exc:  # pragma: no cover - only on a real defect
        raise AssertionError(f"{context}: values differ -- {mismatch}\n{exc}") from None


def _assert_no_non_sell_close_promotion(
    ref: pd.DataFrame, got: pd.DataFrame, ideal: pd.DataFrame, *, context: str
) -> None:
    """Invariant 2, stated explicitly: a non-SELL must never be promoted to a close.

    For every cell whose RAW ideal target is a genuine holding (`> 1e-4`), a
    kernel output of exactly `0.0` is allowed only where `apply_asset_inertia`
    also produces exactly `0.0`. (Fully implied by cell equality; named here so
    a regression reports the mechanism, not just "frames differ".)
    """
    real_target = ideal.to_numpy(dtype=float) > 1e-4
    ref_zero = ref.to_numpy(dtype=float) == 0.0
    got_zero = got.to_numpy(dtype=float) == 0.0
    violations = np.argwhere(real_target & got_zero & ~ref_zero)
    assert not len(violations), (
        f"{context}: kernel closed a live position the reference kept "
        f"(non-SELL promoted to a close) at {[tuple(x) for x in violations[:5]]}"
    )


def _kw_summary(kwargs: dict) -> str:
    """Compact, seed-reproducible summary of the kwargs (no giant frame reprs)."""
    parts = []
    for key in sorted(kwargs):
        value = kwargs[key]
        if isinstance(value, pd.DataFrame):
            parts.append(f"{key}=DataFrame(shape={value.shape})")
        elif isinstance(value, pd.Series):
            parts.append(
                f"{key}=Series(len={len(value)}, dtype={value.dtype}, "
                f"n_true={int(value.astype(bool).sum())})"
            )
        elif isinstance(value, dict):
            parts.append(f"{key}=dict({len(value)} entries)")
        else:
            parts.append(f"{key}={value!r}")
    return "{" + ", ".join(parts) + "}"


# ---------------------------------------------------------------------------
# Frame builders
# ---------------------------------------------------------------------------


def _make_daily_frame(rng, n_rows: int, n_risky: int, *, sparseish: bool, with_cash: bool):
    """A realistic dense target-weight frame.

    Risky weights live in [0, 0.4] and their row sum is capped at 0.98, with
    `CASH` as the exact complement when present (the only shape real templates
    produce). Most bars are a small random walk so the inertia dead band and the
    tenure locks actually engage; ~15% of bars jump, so sells/buys clear their
    thresholds. `sparseish=True` adds exact `0.0` cells and repeated identical
    rows -- the "unchanged -> stay frozen (and later stay NaN)" path.
    """
    symbols = [f"SYM{i:02d}" for i in range(n_risky)]
    index = pd.bdate_range("2021-03-01", periods=n_rows)
    current = rng.uniform(0.0, 0.30, n_risky)
    rows = np.empty((n_rows, n_risky), dtype=float)
    for t in range(n_rows):
        if t > 0 and rng.random() < 0.15:
            current = np.clip(rng.uniform(0.0, 0.40, n_risky), 0.0, 0.45)
        else:
            current = np.clip(current + rng.normal(0.0, 0.04, n_risky), 0.0, 0.40)
        if sparseish and rng.random() < 0.5:
            current = current.copy()
            current[rng.random(n_risky) < 0.35] = 0.0
        rows[t] = current

    if sparseish:
        for t in (5, 11, 12, 19):
            if 0 < t < n_rows:
                rows[t] = rows[t - 1]  # byte-identical repeat rows
        rows[:, 0][::7] = 0.0  # exact zeros scattered through a column

    totals = rows.sum(axis=1, keepdims=True)
    rows = rows * np.minimum(1.0, 0.98 / np.maximum(totals, 1e-12))
    frame = pd.DataFrame(np.round(rows, 8), index=index, columns=symbols)
    if with_cash:
        frame["CASH"] = np.round(1.0 - frame.sum(axis=1), 8)
    return frame


def _build_case(seed: int):
    """Deterministically build one (frame, kernel kwargs, reference kwargs) case.

    Everything except the constant-`bool` emergency mask is shared verbatim
    between the two implementations; for that one case the reference (which
    cannot index a bare `bool`) gets the equivalent constant `Series`, so the
    comparison still exercises the same instruction.
    """
    rng = np.random.default_rng(seed)
    n_rows = int(rng.integers(30, 61))
    n_risky = int(rng.integers(6, 9))
    sparseish = (seed % 3 == 0)

    cash_proxy = ["CASH", None, "MISSING"][int(rng.integers(0, 3))]
    with_cash = True if cash_proxy == "CASH" else bool(rng.random() < 0.6)
    daily = _make_daily_frame(
        rng, n_rows=n_rows, n_risky=n_risky, sparseish=sparseish, with_cash=with_cash
    )

    if cash_proxy == "CASH":
        # Deliberately make some bars' CASH cell inconsistent with
        # `1 - risky sum` (an unallocated/floating residual is what real
        # templates emit before this filter). Without this, a defect that
        # rewrites the residual unconditionally would be invisible on bars whose
        # residual is already idempotent; with it, the rewrite is observable.
        # Only done when CASH is the cash proxy, so the long-only / sum<=1
        # invariants (which sum the RISKY columns) are untouched.
        below = list(daily.index[::3])
        above = list(daily.index[::5])
        daily.loc[below, "CASH"] = (daily.loc[below, "CASH"] - 0.01).clip(lower=0.0)
        daily.loc[above, "CASH"] = daily.loc[above, "CASH"] + 0.015

    kwargs = {"cash_proxy": cash_proxy}

    # -- min_weight_change: float / dict / Series / date-indexed DataFrame ----
    threshold_mode = int(rng.integers(0, 4))
    if threshold_mode == 0:
        kwargs["min_weight_change"] = float(rng.choice([0.0, 0.02, 0.05, 0.10]))
    elif threshold_mode == 1:
        symbols = list(daily.columns)
        picks = rng.choice(len(symbols), size=max(2, len(symbols) - 2), replace=False)
        kwargs["min_weight_change"] = {
            symbols[int(i)]: float(rng.choice([0.01, 0.02, 0.05, 0.10])) for i in picks
        }
    elif threshold_mode == 2:
        kwargs["min_weight_change"] = pd.Series(
            rng.uniform(0.0, 0.10, size=len(daily.columns)), index=daily.columns
        )
    else:
        kwargs["min_weight_change"] = pd.DataFrame(
            rng.uniform(0.0, 0.10, size=daily.shape), index=daily.index, columns=daily.columns
        )

    kwargs["asymmetric_sells"] = bool(rng.integers(0, 2))
    kwargs["asymmetric_sell_ratio"] = float(rng.choice([0.60, 0.35]))
    kwargs["entry_threshold"] = [None, 0.05][int(rng.integers(0, 2))]
    kwargs["min_holding_bars"] = int(rng.choice([0, 2, 7]))

    risky = [c for c in daily.columns if c != cash_proxy]

    # -- emergency_mask: None / constant bool / per-row Series / per-cell DF ---
    emergency_mode = int(rng.integers(0, 4))
    ref_kwargs = dict(kwargs)
    if emergency_mode == 0:
        kwargs["emergency_mask"] = None
    elif emergency_mode == 1:
        flag = bool(rng.integers(0, 2))
        kwargs["emergency_mask"] = flag
        # The reference indexes `emergency_mask.iloc[t]`; a bare bool would
        # raise. The constant Series is the same instruction (global flag).
        ref_kwargs["emergency_mask"] = pd.Series(flag, index=daily.index)
    elif emergency_mode == 2:
        flags = pd.Series(rng.random(len(daily)) < 0.10, index=daily.index)
        flags.iloc[2] = True  # at least one all-True (= global) row
        flags.iloc[5] = False
        kwargs["emergency_mask"] = flags
        ref_kwargs["emergency_mask"] = flags
    else:
        mask = pd.DataFrame(
            rng.random((len(daily), len(risky))) < 0.10,
            index=daily.index,
            columns=risky,
        )
        mask.iloc[3] = True  # all-True row -> global emergency
        mask.iloc[7] = False
        if len(risky) > 1:
            mask.iloc[9] = [True] + [False] * (len(risky) - 1)  # mixed row
        kwargs["emergency_mask"] = mask
        ref_kwargs["emergency_mask"] = mask

    return daily, kwargs, ref_kwargs


# ---------------------------------------------------------------------------
# A. Randomized differential harness -- the hard gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", SEEDS)
def test_kernel_is_cell_identical_to_apply_asset_inertia(seed):
    """M4.1 gate: 240 seeds, whole matrix of threshold/cash/emergency/tenure shapes.

    Since M4.2 phase-2 / commit 1b, `apply_asset_inertia` IS a delegation to
    `kernel_apply_asset_inertia`, so comparing the two directly would be
    tautological (and would stay green even if the delegation changed the
    numbers). The reference is therefore the PRE-delegation implementation, read
    from the pinned commit `_LEGACY_TEMPLATES_COMMIT`, and the live delegated
    function is compared to it as well -- three-way, same cells.
    """
    daily, kwargs, ref_kwargs = _build_case(seed)
    context = f"seed={seed} kwargs={_kw_summary(kwargs)}"

    ref = _legacy_apply_asset_inertia()(daily, **ref_kwargs)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    delegated = apply_asset_inertia(daily, **ref_kwargs)

    # Invariant 2, stated explicitly before the equality gate so a regression
    # names the mechanism (see helper docstring).
    _assert_no_non_sell_close_promotion(ref, got, daily, context=context)

    # Same input -> same output (plan §2.16 M4.1 invariant 5, determinism half).
    again = kernel_apply_asset_inertia(daily, **kwargs)
    pd.testing.assert_frame_equal(got, again)

    assert ref.index.equals(got.index) and ref.columns.equals(got.columns), context
    assert (ref.isna() == got.isna()).all().all(), (
        f"{context}: NaN positions differ (NaN is NOT 0.0) -- {_first_mismatch(ref, got)}"
    )
    try:
        np.testing.assert_array_equal(ref.to_numpy(), got.to_numpy())
    except AssertionError as exc:  # pragma: no cover - only on a real defect
        raise AssertionError(
            f"{context}: values differ -- {_first_mismatch(ref, got)}\n{exc}"
        ) from None

    # The production entry point (now a delegation) must be indistinguishable from
    # the pinned legacy function -- this is the bit-identity the flip relies on.
    assert (ref.isna() == delegated.isna()).all().all(), (
        f"{context}: the delegated `apply_asset_inertia` changed the NaN footprint "
        f"-- {_first_mismatch(ref, delegated)}"
    )
    try:
        np.testing.assert_array_equal(ref.to_numpy(), delegated.to_numpy())
    except AssertionError as exc:  # pragma: no cover - only on a real defect
        raise AssertionError(
            f"{context}: the delegated `apply_asset_inertia` changed values -- "
            f"{_first_mismatch(ref, delegated)}\n{exc}"
        ) from None


def test_differential_helper_rejects_nan_vs_zero():
    """Meta-test: the harness itself must never treat `NaN == 0.0` as equal."""
    index = pd.bdate_range("2024-01-01", periods=2)
    left = pd.DataFrame({"AAA": [0.25, np.nan]}, index=index)
    right = pd.DataFrame({"AAA": [0.25, 0.0]}, index=index)
    with pytest.raises(AssertionError, match="NaN"):
        _assert_cell_identical(left, right, context="nan-vs-zero")
    # ... and a real 0.0 on both sides IS equal.
    zero = pd.DataFrame({"AAA": [0.25, 0.0]}, index=index)
    _assert_cell_identical(zero, zero.copy(), context="zero-vs-zero")


# ---------------------------------------------------------------------------
# B. Named edge cases
# ---------------------------------------------------------------------------


def test_holding_age_increments_even_on_global_emergency_bar():
    """B1: the tenure clock is bumped BEFORE the emergency short-circuit."""
    sequencer = PortfolioSequencer()
    ideal = pd.Series({"AAA": 0.20, "BBB": 0.10, "CASH": 0.70})
    current = pd.Series({"AAA": 0.30, "BBB": 0.05, "CASH": 0.65})
    holding_age = {"AAA": 0, "BBB": 0}
    last_buy_bar = {"AAA": 0, "BBB": -999}

    out = sequencer.sequence(
        ideal,
        current,
        ctx=PolicyContext(bar_index=7),
        risky_symbols=["AAA", "BBB"],
        symbols=["AAA", "BBB", "CASH"],
        thresh_t=pd.Series(0.02, index=["AAA", "BBB"]),
        holding_age=holding_age,
        last_buy_bar=last_buy_bar,
        cfg=PositionPolicyConfig(),
        cash_proxy="CASH",
        em_row=True,  # global emergency
    )

    # Both incumbents age by one bar despite nothing being evaluated.
    assert holding_age == {"AAA": 1, "BBB": 1}
    # The emergency pass-through trades nothing, so no buy ever stamps the clock.
    assert last_buy_bar == {"AAA": 0, "BBB": -999}
    pd.testing.assert_series_equal(out, ideal)

    # Same ordering at the per-symbol layer (the sequencer must not be the only
    # place it holds): a symbol with no holding resets its age to 0.
    decision = AssetPolicy().inertia_step(
        "AAA",
        pd.Series({"AAA": 0.0, "BBB": 0.10}),
        pd.Series({"AAA": 0.30, "BBB": 0.10}),
        0.02,
        PositionPolicyConfig(),
        ctx=PolicyContext(bar_index=3),
        holding_age={"AAA": 2, "BBB": 0},
        last_buy_bar={"AAA": 0, "BBB": -999},
        symbol_emergency=True,
        is_global_emergency=True,
    )
    assert decision.next_state is PositionState.FLAT
    assert decision.target_weight == 0.0  # ideal row passed through verbatim
    assert decision.detail["holding_age"] == 3


def test_global_emergency_returns_ideal_weights_verbatim():
    """B2: no tenure filtering, no buy/sell gating, no cash residual rewrite."""
    index = pd.bdate_range("2024-02-01", periods=2)
    # CASH is deliberately inconsistent with the risky sum (0.10 vs 0.30, then
    # 0.05 vs 0.10): a residual rewrite would silently overwrite both cells.
    daily = pd.DataFrame(
        {"AAA": [0.40, 0.00], "BBB": [0.30, 0.90], "CASH": [0.10, 0.05]}, index=index
    )

    got = kernel_apply_asset_inertia(
        daily, min_weight_change=0.02, min_holding_bars=5, emergency_mask=True
    )
    pd.testing.assert_frame_equal(got, daily)
    assert got["CASH"].iloc[1] == 0.05  # NOT 1 - (0.00 + 0.90) = 0.10
    assert got["AAA"].iloc[1] == 0.0  # a real exit passes, tenure notwithstanding
    assert got["BBB"].iloc[1] == 0.90  # a 0.30 -> 0.90 buy passes, capacity notwithstanding

    # Control: without the emergency, the same row is tenure-filtered and gated.
    plain = kernel_apply_asset_inertia(daily, min_weight_change=0.02, min_holding_bars=5)
    assert plain["AAA"].iloc[1] == 0.40  # mother-position sell locked by age
    assert plain["BBB"].iloc[1] == pytest.approx(0.60)  # buy capped by freed capacity
    assert plain["CASH"].iloc[1] == pytest.approx(0.0)  # residual rewritten


def test_scalar_emergency_and_series_emergency_global_vs_mixed():
    """B3: an all-True risky row is a GLOBAL emergency; a mixed row is per-symbol."""
    index = pd.bdate_range("2024-03-01", periods=2)
    daily = pd.DataFrame(
        {"AAA": [0.30, 0.0], "BBB": [0.30, 0.0], "CASH": [0.40, 1.0]}, index=index
    )

    # (a) constant scalar == constant per-row Series == all-True per-cell frame
    scalar = kernel_apply_asset_inertia(
        daily, min_weight_change=0.02, min_holding_bars=5, emergency_mask=True
    )
    row_series = kernel_apply_asset_inertia(
        daily,
        min_weight_change=0.02,
        min_holding_bars=5,
        emergency_mask=pd.Series([False, True], index=index),
    )
    all_true = kernel_apply_asset_inertia(
        daily,
        min_weight_change=0.02,
        min_holding_bars=5,
        emergency_mask=pd.DataFrame({"AAA": [False, True], "BBB": [False, True]}, index=index),
    )
    for frame in (scalar, row_series, all_true):
        pd.testing.assert_frame_equal(frame, daily)
        assert frame["CASH"].iloc[1] == 1.0  # no residual rewrite

    # (b) a MIXED per-symbol row is per-symbol: AAA's emergency bypasses the
    # tenure lock, BBB's sell is still locked.
    mixed = kernel_apply_asset_inertia(
        daily,
        min_weight_change=0.02,
        min_holding_bars=5,
        emergency_mask=pd.DataFrame({"AAA": [False, True], "BBB": [False, False]}, index=index),
    )
    assert mixed["AAA"].iloc[1] == 0.0
    assert mixed["BBB"].iloc[1] == 0.30  # suppressed by min_holding_bars
    assert mixed["CASH"].iloc[1] == pytest.approx(0.70)  # residual IS rewritten here


def test_asymmetric_sell_band_narrows_the_trim_hurdle():
    """B4: the `asymmetric_sell_ratio` band is a FRACTION of the threshold.

    `sell_thresh = thresh * ratio` (0.60 < 1), i.e. the opt-in band is TIGHTER
    than the symmetric one: a trim of 0.045 with `thresh=0.05` clears 0.03 and is
    executed when `asymmetric_sells=True`, and is frozen by the full 0.05 band
    when it is False. Both directions are pinned against the reference so the
    semantics cannot drift away from `apply_asset_inertia`.
    """
    index = pd.bdate_range("2024-04-01", periods=2)
    daily = pd.DataFrame({"AAA": [0.30, 0.255], "CASH": [0.70, 0.745]}, index=index)

    asymmetric = kernel_apply_asset_inertia(
        daily, min_weight_change=0.05, asymmetric_sells=True, asymmetric_sell_ratio=0.60
    )
    symmetric = kernel_apply_asset_inertia(daily, min_weight_change=0.05, asymmetric_sells=False)

    assert asymmetric["AAA"].iloc[1] == pytest.approx(0.255)  # trim executed
    assert symmetric["AAA"].iloc[1] == pytest.approx(0.30)  # trim blocked, weight frozen

    pd.testing.assert_frame_equal(
        asymmetric,
        apply_asset_inertia(
            daily, min_weight_change=0.05, asymmetric_sells=True, asymmetric_sell_ratio=0.60
        ),
    )
    pd.testing.assert_frame_equal(
        symmetric, apply_asset_inertia(daily, min_weight_change=0.05, asymmetric_sells=False)
    )


def test_entry_threshold_applies_only_to_new_positions():
    """B5: `entry_threshold` replaces the buy band only when `current <= 1e-4`."""
    index = pd.bdate_range("2024-05-01", periods=2)
    # NEW starts flat and wants 0.03 (< the 0.05 band); ADD is already held and
    # wants another 0.03 (< the same band).
    daily = pd.DataFrame(
        {"NEW": [0.0, 0.03], "ADD": [0.10, 0.13], "CASH": [0.90, 0.84]}, index=index
    )

    with_entry = kernel_apply_asset_inertia(
        daily, min_weight_change=0.05, entry_threshold=0.02
    )
    without_entry = kernel_apply_asset_inertia(daily, min_weight_change=0.05)

    assert with_entry["NEW"].iloc[1] == pytest.approx(0.03)  # new entry allowed
    assert with_entry["ADD"].iloc[1] == pytest.approx(0.10)  # add NOT allowed
    assert with_entry["CASH"].iloc[1] == pytest.approx(0.87)

    # Without the gate neither trades: the whole row is frozen at bar 0's weights.
    np.testing.assert_array_equal(
        without_entry.iloc[1].to_numpy(dtype=float),
        without_entry.iloc[0].to_numpy(dtype=float),
    )


def test_min_holding_bars_suppresses_sells_and_emergency_bypasses():
    """B6: (a) mother-position sell by age, (b) partial trim after a recent add."""
    # -- (a) mother-position sell: age 1 < min_holding_bars --------------------
    index_a = pd.bdate_range("2024-06-03", periods=2)
    exit_frame = pd.DataFrame({"AAA": [0.30, 0.0], "CASH": [0.70, 1.0]}, index=index_a)

    locked_exit = kernel_apply_asset_inertia(
        exit_frame, min_weight_change=0.02, min_holding_bars=3
    )
    assert locked_exit["AAA"].iloc[1] == pytest.approx(0.30)  # sell suppressed
    assert locked_exit["CASH"].iloc[1] == pytest.approx(0.70)  # frozen, no residual write

    unlocked_exit = kernel_apply_asset_inertia(
        exit_frame, min_weight_change=0.02, min_holding_bars=0
    )
    assert unlocked_exit["AAA"].iloc[1] == pytest.approx(0.0)  # control: exits

    emergency_exit = kernel_apply_asset_inertia(
        exit_frame,
        min_weight_change=0.02,
        min_holding_bars=3,
        emergency_mask=pd.Series([False, True], index=index_a),
    )
    assert emergency_exit["AAA"].iloc[1] == pytest.approx(0.0)  # emergency bypasses the lock

    # -- (b) partial trim after a recent add ----------------------------------
    index = pd.bdate_range("2024-06-03", periods=5)
    daily = pd.DataFrame(
        {
            "AAA": [0.10, 0.10, 0.25, 0.20, 0.15],
            "CASH": [0.90, 0.90, 0.75, 0.80, 0.85],
        },
        index=index,
    )

    locked = kernel_apply_asset_inertia(daily, min_weight_change=0.02, min_holding_bars=2)
    unlocked = kernel_apply_asset_inertia(daily, min_weight_change=0.02, min_holding_bars=0)
    # (b) bar 3 trims a position that was ADDED at bar 2: age is old enough
    # (3 >= 2) but `bar_index - last_buy_bar == 1 < 2`, so the partial trim is
    # suppressed. Bar 4 is 2 bars after the add and trims normally.
    assert locked["AAA"].iloc[2] == pytest.approx(0.25)
    assert locked["AAA"].iloc[3] == pytest.approx(0.25)  # suppressed trim
    assert locked["AAA"].iloc[4] == pytest.approx(0.15)  # released trim

    # Control: with no lock, the bar-3 trim executes.
    assert unlocked["AAA"].iloc[3] == pytest.approx(0.20)

    # Emergency on bar 3 bypasses the tenure suppression (and, being a uniform
    # row for the only risky symbol, is a global emergency -> ideal passthrough).
    emergency = pd.Series([False, False, False, True, False], index=index)
    bypassed = kernel_apply_asset_inertia(
        daily, min_weight_change=0.02, min_holding_bars=2, emergency_mask=emergency
    )
    assert bypassed["AAA"].iloc[3] == pytest.approx(0.20)

    # The suppressed branch must be labelled, never turned into a trade.
    decision = AssetPolicy().inertia_step(
        "AAA",
        pd.Series({"AAA": 0.0}),
        pd.Series({"AAA": 0.30}),
        0.02,
        PositionPolicyConfig(min_holding_bars=3),
        ctx=PolicyContext(bar_index=1),
        holding_age={"AAA": 1},
        last_buy_bar={"AAA": -999},
    )
    assert decision.action == PolicyAction.HOLD_FILTERED
    assert decision.blocking_reason is BlockingReason.TENURE_LOCKED
    assert decision.target_weight == pytest.approx(0.30)


def test_last_buy_bar_resets_only_on_a_full_exit():
    """B7: `last_buy_bar = -999` is a full-exit event, not a trim event."""
    sequencer = PortfolioSequencer()
    cfg = PositionPolicyConfig()
    thresh = pd.Series(0.02, index=["AAA", "BBB"])
    symbols = ["AAA", "BBB", "CASH"]
    risky = ["AAA", "BBB"]

    def step(ideal, current, last_buy_bar):
        return sequencer.sequence(
            pd.Series(ideal),
            pd.Series(current),
            ctx=PolicyContext(bar_index=9),
            risky_symbols=risky,
            symbols=symbols,
            thresh_t=thresh,
            holding_age={"AAA": 3, "BBB": 0},
            last_buy_bar=last_buy_bar,
            cfg=cfg,
            cash_proxy="CASH",
            em_row=None,
        )

    # Partial trim: 0.40 -> 0.20 keeps the tenure timestamp intact.
    trimmed = {"AAA": 5, "BBB": -999}
    out = step({"AAA": 0.20, "BBB": 0.0, "CASH": 0.80},
               {"AAA": 0.40, "BBB": 0.0, "CASH": 0.60}, trimmed)
    assert out["AAA"] == pytest.approx(0.20)
    assert trimmed["AAA"] == 5

    # Full exit: 0.40 -> 0.00 resets it so a re-entry starts a fresh clock.
    exited = {"AAA": 5, "BBB": -999}
    out = step({"AAA": 0.0, "BBB": 0.0, "CASH": 1.0},
               {"AAA": 0.40, "BBB": 0.0, "CASH": 0.60}, exited)
    assert out["AAA"] == 0.0
    assert exited["AAA"] == -999


# ---------------------------------------------------------------------------
# B7b. The full-exit predicate (`is_full_exit`) -- 清仓不受卖出带宽约束
# ---------------------------------------------------------------------------
# 用户指令（2026-11-20）要求「目标为 0 必须卖，不论变动是否超过 5%」：自适应卖出带宽
# 只应抑制「非零小幅减仓」，清仓是二元移除决策。这五条测试钉住内核行为本身，以及三条
# 边界：非零小幅减仓仍然冻结、持有期锁仍然生效（带宽不是期限锁的旁路）、NaN 目标
# 不是清仓。§53.3 的 Rule 9 A/B 为负，本节为用户明示启用的行为变更。


def _full_exit_cfg(**overrides):
    """0.10 threshold with the tight asymmetric band: 0.10 × 0.60 = 0.06.

    Every case below holds 5.4982%, so a full exit's drop (5.4982 pp) stays
    strictly BELOW the 6.0 pp band -- the exact shape the predicate exists for.
    """
    return PositionPolicyConfig(asymmetric_sells=True, asymmetric_sell_ratio=0.60, **overrides)


def _inertia_decision(ideal, current, *, cfg=None, symbol="AAA", **kwargs):
    holding_age = kwargs.pop("holding_age", {symbol: 10})
    last_buy_bar = kwargs.pop("last_buy_bar", {symbol: -999})
    return AssetPolicy().inertia_step(
        symbol,
        pd.Series({symbol: ideal}),
        pd.Series({symbol: current}),
        0.10,
        cfg if cfg is not None else _full_exit_cfg(),
        ctx=PolicyContext(bar_index=10),
        holding_age=holding_age,
        last_buy_bar=last_buy_bar,
        **kwargs,
    )


def test_full_exit_subband_fires():
    """目标 `0`、仓位低于带宽：仍然 SELL，并只在 `full_exit` 项生效时标注 detail。"""
    decision = _inertia_decision(0.0, 0.054982)
    # The shape under test: the drop is real but SMALLER than the sell band.
    assert decision.detail["sell_thresh"] == pytest.approx(0.06)
    assert decision.detail["diff"] == pytest.approx(-0.054982)
    assert decision.detail["diff"] > -decision.detail["sell_thresh"]

    assert decision.detail["sell_candidate"] is True
    assert decision.detail["full_exit"] is True
    assert decision.action == PolicyAction.SELL
    assert decision.target_weight == 0.0

    # A band sell (the pre-existing term) must NOT grow the extra detail key.
    band_sell = _inertia_decision(0.20, 0.40)
    assert band_sell.detail["diff"] < -band_sell.detail["sell_thresh"]
    assert band_sell.action == PolicyAction.SELL
    assert "full_exit" not in band_sell.detail


def test_partial_derisk_subband_still_frozen():
    """带宽只抑制非零小幅减仓：5.4982% → 3.00% 仍然 `HOLD_FILTERED` / `INERTIA`。"""
    decision = _inertia_decision(0.03, 0.054982)
    assert decision.detail["diff"] == pytest.approx(-0.024982)
    assert decision.detail["sell_candidate"] is False
    assert "full_exit" not in decision.detail
    assert decision.action == PolicyAction.HOLD_FILTERED
    assert decision.blocking_reason is BlockingReason.INERTIA
    assert decision.target_weight == pytest.approx(0.054982)


def test_full_exit_respects_tenure_lock():
    """清仓绕过带宽，但不绕过持有期锁：年轻仓位上的 `0` 目标仍被拦下。"""
    locked = _inertia_decision(
        0.0,
        0.054982,
        cfg=_full_exit_cfg(min_holding_bars=5),
        holding_age={"AAA": 2},
    )
    assert locked.detail["sell_candidate"] is True
    assert locked.detail["full_exit"] is True
    assert locked.detail["tenure_suppressed"] == "holding_age"
    assert locked.action == PolicyAction.HOLD_FILTERED
    assert locked.blocking_reason is BlockingReason.TENURE_LOCKED
    assert locked.target_weight == pytest.approx(0.054982)

    # Control: the same bar with the lock elapsed sells to 0.0.
    released = _inertia_decision(
        0.0,
        0.054982,
        cfg=_full_exit_cfg(min_holding_bars=5),
        holding_age={"AAA": 5},
    )
    assert released.action == PolicyAction.SELL
    assert released.target_weight == 0.0


def test_emergency_full_exit_subband_fires():
    """Symbol-level emergency bypasses the tenure lock; the band term is irrelevant."""
    decision = _inertia_decision(
        0.0,
        0.054982,
        cfg=_full_exit_cfg(min_holding_bars=5),
        holding_age={"AAA": 0},
        symbol_emergency=True,
    )
    assert decision.detail["full_exit"] is True
    assert decision.detail["sell_candidate"] is True
    assert decision.action == PolicyAction.SELL
    assert decision.target_weight == 0.0


def test_nan_ideal_is_not_full_exit():
    """`NaN <= 1e-4` is False: a missing target is "no instruction", never a close."""
    nan = float("nan")

    # -- symbol level -------------------------------------------------------
    decision = _inertia_decision(nan, 0.054982)
    assert decision.detail["sell_candidate"] is False
    assert "full_exit" not in decision.detail
    assert decision.action == PolicyAction.HOLD_FILTERED
    assert decision.target_weight == pytest.approx(0.054982)

    # -- panel level --------------------------------------------------------
    # Bar 0 is the seed; bar 1's NaN `ideal` cell must be CARRIED at the held
    # weight, never rewritten as an explicit `0.0` (a fabricated liquidation).
    index = pd.bdate_range("2024-08-01", periods=2)
    daily = pd.DataFrame(
        {"AAA": [0.054982, nan], "CASH": [0.945018, nan]}, index=index
    )
    got = kernel_apply_asset_inertia(
        daily,
        min_weight_change=0.10,
        asymmetric_sells=True,
        asymmetric_sell_ratio=0.60,
    )
    assert got["AAA"].iloc[1] == pytest.approx(0.054982)
    assert not (got["AAA"].iloc[1] == 0.0)

    # Same with a SIBLING trade on the bar, so the row really is rewritten: the
    # NaN cell still keeps its held weight while the sibling's buy commits.
    mixed = pd.DataFrame(
        {"AAA": [0.054982, nan], "BBB": [0.20, 0.30], "CASH": [0.745018, 0.70]},
        index=index,
    )
    mixed_out = kernel_apply_asset_inertia(
        mixed,
        min_weight_change=0.02,
        asymmetric_sells=True,
        asymmetric_sell_ratio=0.60,
    )
    assert mixed_out["AAA"].iloc[1] == pytest.approx(0.054982)
    assert not (mixed_out["AAA"].iloc[1] == 0.0)
    assert mixed_out["BBB"].iloc[1] == pytest.approx(0.30)  # sibling really traded
    assert mixed_out["AAA"].iloc[1] != 0.0


def test_buy_priority_and_capacity_ceiling():
    """B8: largest `diff` buys first, the runner-up is written back unchanged."""
    sequencer = PortfolioSequencer()
    cfg = PositionPolicyConfig()
    thresh = pd.Series(0.02, index=["AAA", "BBB"])
    last_buy_bar = {"AAA": -999, "BBB": -999}

    out = sequencer.sequence(
        pd.Series({"AAA": 0.90, "BBB": 0.60, "CASH": 0.0}),  # diag: 0.40 / 0.30
        pd.Series({"AAA": 0.50, "BBB": 0.30, "CASH": 0.20}),
        ctx=PolicyContext(bar_index=9),
        risky_symbols=["AAA", "BBB"],
        symbols=["AAA", "BBB", "CASH"],
        thresh_t=thresh,
        holding_age={"AAA": 3, "BBB": 1},
        last_buy_bar=last_buy_bar,
        cfg=cfg,
        cash_proxy="CASH",
        em_row=None,
    )

    # avail_inc after sells is 1 - 0.80 = 0.20, so only the bigger diff fits.
    assert out["AAA"] == pytest.approx(0.70)
    assert last_buy_bar["AAA"] == 9
    # Runner-up: actual_inc = 0 < buy_thresh -> the OLD weight is written back
    # explicitly and no tenure stamp is taken.
    assert out["BBB"] == pytest.approx(0.30)
    assert last_buy_bar["BBB"] == -999
    # Total risky weight never exceeds 100%.
    assert float(out[["AAA", "BBB"]].sum()) == pytest.approx(1.0)
    assert out["CASH"] == pytest.approx(0.0)

    # Same ceiling through the wrapper, on an over-allocated (pre-deleverage)
    # ideal row: capacity is capped, cash fills the remainder.
    index = pd.bdate_range("2024-07-01", periods=2)
    daily = pd.DataFrame(
        {
            "AAA": [0.50, 0.90],
            "BBB": [0.30, 0.60],
            "CASH": [0.20, 0.00],
        },
        index=index,
    )
    got = kernel_apply_asset_inertia(daily, min_weight_change=0.02)
    assert float(got[["AAA", "BBB"]].sum(axis=1).max()) <= 1.0 + 1e-12
    assert got["AAA"].iloc[1] == pytest.approx(0.70)
    assert got["BBB"].iloc[1] == pytest.approx(0.30)


def test_cash_proxy_residual_only_when_column_exists():
    """B9: `cash_proxy` never injects a column; the residual is a rewrite."""
    index = pd.bdate_range("2024-08-01", periods=2)
    no_cash = pd.DataFrame({"AAA": [0.50, 0.20], "BBB": [0.50, 0.60]}, index=index)

    for proxy in ("CASH", "MISSING", None):
        got = kernel_apply_asset_inertia(no_cash, min_weight_change=0.02, cash_proxy=proxy)
        assert list(got.columns) == ["AAA", "BBB"]  # no column injected
        assert not got.isna().all(axis=None)

    # With the column present, the residual IS written (an inconsistent CASH
    # cell on the rebalance row is replaced by 1 - risky sum).
    with_cash = pd.DataFrame(
        {"AAA": [0.50, 0.20], "BBB": [0.30, 0.30], "CASH": [0.20, 0.45]}, index=index
    )
    got = kernel_apply_asset_inertia(with_cash, min_weight_change=0.02, cash_proxy="CASH")
    assert got["CASH"].iloc[1] == pytest.approx(0.50)  # 1 - (0.20 + 0.30), NOT the 0.45 ideal

    # A "MISSING" proxy takes the CASH column as an ordinary risky asset (so the
    # 0.45 ideal is honoured) and writes no cash residual of its own.
    got_missing = kernel_apply_asset_inertia(
        with_cash, min_weight_change=0.02, cash_proxy="MISSING"
    )
    assert list(got_missing.columns) == ["AAA", "BBB", "CASH"]
    assert got_missing["CASH"].iloc[1] == pytest.approx(0.45)


def test_sparse_projector_project_matches_where_changed():
    """B10: unchanged rows stay NaN (not 0.0); a changed real 0.0 stays 0.0."""
    index = pd.bdate_range("2024-09-02", periods=5)
    daily = pd.DataFrame(
        {
            "AAA": [0.50, 0.50, 0.00, 0.00, 0.30],
            "BBB": [0.50, 0.50, 0.90, 0.90, 0.00],
        },
        index=index,
    )

    changed = (daily != daily.shift(1)).any(axis=1)
    changed.iloc[0] = True
    expected = daily.where(changed)

    projected = SparseProjector().project(daily)
    pd.testing.assert_frame_equal(projected, expected)

    # Row 1 is byte-identical to row 0 -> NaN (no instruction), NOT 0.0.
    assert projected.iloc[1].isna().all()
    assert not (projected.iloc[1] == 0.0).any()
    # Row 2 changes AAA to exactly 0.0 -> that real exit survives verbatim.
    assert projected["AAA"].iloc[2] == 0.0
    assert not pd.isna(projected["AAA"].iloc[2])
    # Row 4 changes BBB to exactly 0.0 and AAA to 0.30 -> both survive.
    assert projected["BBB"].iloc[4] == 0.0
    assert projected["AAA"].iloc[4] == pytest.approx(0.30)
    # Row 0 is always materialised, even if it equals a zero row.
    assert not projected.iloc[0].isna().any()


def test_sparse_projector_write_never_fabricates_a_zero():
    """B11: the unique write-back rule -- `None` means "omit the row"."""
    projector = SparseProjector()

    def decision(action, target):
        return Decision(action=action, target_weight=target)

    # No-op actions with an unchanged target -> omit the row.
    assert projector.write(decision(PolicyAction.HOLD, 0.30), 0.30) is None
    assert projector.write(decision(PolicyAction.HOLD_FILTERED, 0.30), 0.30) is None
    assert projector.write(decision(PolicyAction.BUY, 0.30), 0.30) is None
    assert projector.write(decision(PolicyAction.SELL, 0.30), 0.30) is None

    # A real SELL to exactly 0.0 is an explicit exit.
    assert projector.write(decision(PolicyAction.SELL, 0.0), 0.25) == 0.0
    assert projector.write(decision(PolicyAction.SELL, 0.0), None) == 0.0

    # Changed targets are written verbatim (BUY and SELL).
    assert projector.write(decision(PolicyAction.BUY, 0.30), 0.20) == pytest.approx(0.30)
    assert projector.write(decision(PolicyAction.BUY, 0.20), None) == pytest.approx(0.20)
    assert projector.write(decision(PolicyAction.SELL, 0.15), 0.25) == pytest.approx(0.15)

    # Never-traded actions must not become a phantom `0.0` anchor, even at 0.0.
    assert projector.write(decision(PolicyAction.CANCEL_PENDING, 0.0), 0.25) is None
    assert projector.write(decision(PolicyAction.CANCEL_PENDING, 0.0), None) is None
    assert projector.write(decision(PolicyAction.COOLDOWN_BLOCKED, 0.0), 0.25) is None
    assert projector.write(decision(PolicyAction.COOLDOWN_BLOCKED, 0.0), None) is None

    # A flat, never-held symbol stays omitted.
    assert projector.write(decision(PolicyAction.HOLD, 0.0), None) is None


# ---------------------------------------------------------------------------
# B12-B15. NaN cells -- the `Decision` invariant vs. the sparse NaN contract
# ---------------------------------------------------------------------------
#
# The 240-seed harness above is VACUOUS on this input class: `_make_daily_frame`
# only emits clipped/rounded finite values, so "NaN is never 0.0" is never
# actually exercised. These tests are the missing differential.
#
# The defect they pin: `Decision.__post_init__` raises on a NaN `target_weight`
# (design invariant 2, kept deliberately -- the live ticket path relies on it),
# while the reference `_step_asset_inertia` propagates a NaN cell silently and
# correctly (every comparison against NaN is False, so the symbol is never a
# sell/buy candidate and its cell is never rewritten). Two reachable inputs made
# the kernel raise where the reference propagates:
#   * a NaN `current_w[s]` -> the non-trading fall-through `target_weight=current`;
#     reachable from row 0 (a late-listing symbol with no history yet), because
#     `current_w` is seeded from `daily.iloc[0]` and then carried forward;
#   * a NaN `ideal_w[s]` on a global-emergency bar -> the pass-through
#     `target_weight=ideal`.
# `apply_asset_inertia` delegates to the kernel UNCONDITIONALLY (commit 176a36d),
# so this was live on the production path even with
# `blend_use_policy_kernel=False`.


def _nan_daily_frame(nan_cells, *, seed=20211105, n_rows=45, n_risky=7):
    """A realistic dense frame with exactly the NaN cells named in `nan_cells`.

    `nan_cells` is a sequence of `(row_position, symbol)` pairs. Every other cell
    is finite (asserted), so a "one NaN cell in a risky symbol" shape is
    unambiguous and a defect cannot hide behind a second missing value. `CASH`
    is never a target: it is the residual, not a position.
    """
    rng = np.random.default_rng(seed)
    daily = _make_daily_frame(
        rng, n_rows=n_rows, n_risky=n_risky, sparseish=True, with_cash=True
    )
    assert not daily.isna().to_numpy().any(), "the base frame is finite by construction"
    for row, symbol in nan_cells:
        assert symbol in daily.columns and symbol != "CASH"
        daily.iloc[row, daily.columns.get_loc(symbol)] = np.nan
    return daily


def _assert_nan_cell_forced_to_nan(daily, out, *, context, impl):
    """No input NaN cell may be rewritten to `0.0` (a silent liquidation).

    Kept separate from `_assert_cell_identical` so a guard that emits `0.0`
    instead of `NaN` fails on THIS assertion (NaN vs 0.0), not merely as a
    generic value diff.
    """
    nan_in = daily.isna().to_numpy()
    assert nan_in.any(), f"{context}: the frame carries no NaN cell (vacuous)"
    zero_out = out.to_numpy(dtype=float) == 0.0
    violations = np.argwhere(nan_in & zero_out)
    assert not len(violations), (
        f"{context}: {impl} rewrote a NaN input cell as 0.0 (a silent liquidation, "
        f"NOT 'no instruction') at {[tuple(x) for x in violations[:5]]}"
    )
    assert out.isna().to_numpy().any(), (
        f"{context}: {impl} dropped every NaN cell -- NaN must survive as NaN"
    )


def test_kernel_propagates_nan_cells_like_reference():
    """Three-way cell identity on a dense frame with ONE NaN cell in a risky symbol.

    Pinned pre-delegation reference vs. `kernel_apply_asset_inertia` vs. the live
    delegated `apply_asset_inertia`: NaN positions equal, real `0.0` positions
    equal, values exactly equal, and no NaN cell turned into `0.0`.
    """
    daily = _nan_daily_frame([(0, "SYM02")])
    kwargs = {
        "min_weight_change": 0.02,
        "cash_proxy": "CASH",
        "min_holding_bars": 2,
        "asymmetric_sells": True,
        "entry_threshold": 0.05,
    }
    context = "nan-current (single NaN cell, row 0)"

    assert int(daily.isna().to_numpy().sum()) == 1, "exactly one NaN cell, by construction"

    ref = _legacy_apply_asset_inertia()(daily, **kwargs)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    delegated = apply_asset_inertia(daily, **kwargs)

    # The run is not a pass-through: the reference rewrote at least one finite cell.
    finite = (daily.notna() & ref.notna()).to_numpy()
    assert (ref.to_numpy(dtype=float)[finite] != daily.to_numpy(dtype=float)[finite]).any(), (
        f"{context}: the reference changed nothing -- the case would be vacuous"
    )

    _assert_cell_identical(ref, got, context=f"{context}: kernel vs pinned reference")
    _assert_cell_identical(
        ref, delegated, context=f"{context}: delegated vs pinned reference"
    )
    _assert_nan_cell_forced_to_nan(daily, got, context=context, impl="kernel")
    _assert_nan_cell_forced_to_nan(daily, delegated, context=context, impl="delegated")

    # `0.0` positions are identical too (a real exit is not a missing instruction).
    assert ((ref.to_numpy(dtype=float) == 0.0) == (got.to_numpy(dtype=float) == 0.0)).all()
    assert ((ref.to_numpy(dtype=float) == 0.0) == (delegated.to_numpy(dtype=float) == 0.0)).all()

    # Structural expectation: the NaN-looking column stays NaN for the whole
    # frame, because a NaN current can never clear a sell/buy threshold.
    assert got["SYM02"].isna().all(), context
    assert delegated["SYM02"].isna().all(), context


def test_kernel_nan_in_ideal_only():
    """Branch 1 of 2: the global-emergency pass-through (`target_weight=ideal`).

    No NaN anywhere in row 0, so `current_w` is finite at the bar in question;
    only `ideal_w` is NaN, on the one bar the mask marks as an all-halted
    (global) emergency. The reference returns `ideal_w.copy()` (NaN included);
    the kernel used to raise from `Decision.__post_init__`.
    """
    daily = _nan_daily_frame([(6, "SYM02")])
    emergency = pd.Series(False, index=daily.index)
    emergency.iloc[6] = True  # a per-date bool row == "global flag" for that bar
    kwargs = {
        "min_weight_change": 0.02,
        "cash_proxy": "CASH",
        "emergency_mask": emergency,
    }
    context = "nan-ideal (global-emergency pass-through)"

    assert int(daily.isna().to_numpy().sum()) == 1, "exactly one NaN cell, by construction"
    assert daily.iloc[0].notna().all(), "row 0 must stay finite: copy the ideal branch"

    ref = _legacy_apply_asset_inertia()(daily, **kwargs)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    delegated = apply_asset_inertia(daily, **kwargs)

    _assert_cell_identical(ref, got, context=f"{context}: kernel vs pinned reference")
    _assert_cell_identical(
        ref, delegated, context=f"{context}: delegated vs pinned reference"
    )
    _assert_nan_cell_forced_to_nan(daily, got, context=context, impl="kernel")
    _assert_nan_cell_forced_to_nan(daily, delegated, context=context, impl="delegated")

    # The NaN appears exactly at the pass-through bar and is carried forward as a
    # NaN current afterwards (never as a 0.0 exit).
    assert got["SYM02"].iloc[1:6].notna().all(), context
    assert got["SYM02"].iloc[6:].isna().all(), context
    assert delegated["SYM02"].iloc[6:].isna().all(), context


def test_kernel_nan_in_current_only():
    """Branch 2 of 2: the non-trading fall-through (`target_weight=current`).

    NaN only in `current` (seeded from row 0, carried by the column-wise chain);
    no emergency mask at all, so `inertia_step` reaches the final
    `HOLD_FILTERED` return -- the exact branch the review named.
    """
    daily = _nan_daily_frame([(0, "SYM04")], seed=7, n_rows=40)
    kwargs = {
        "min_weight_change": 0.05,
        "cash_proxy": "CASH",
        "min_holding_bars": 7,
    }
    context = "nan-current only (fall-through)"

    assert int(daily.isna().to_numpy().sum()) == 1, "exactly one NaN cell, by construction"
    assert daily["SYM04"].isna().sum() == 1 and daily["SYM04"].isna().iloc[0], (
        "the NaN must be in the row-0 seed of `current_w`"
    )

    ref = _legacy_apply_asset_inertia()(daily, **kwargs)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    delegated = apply_asset_inertia(daily, **kwargs)

    _assert_cell_identical(ref, got, context=f"{context}: kernel vs pinned reference")
    _assert_cell_identical(
        ref, delegated, context=f"{context}: delegated vs pinned reference"
    )
    _assert_nan_cell_forced_to_nan(daily, got, context=context, impl="kernel")
    _assert_nan_cell_forced_to_nan(daily, delegated, context=context, impl="delegated")

    # Direct, symbol-level proof of the fall-through: `inertia_step` must still
    # refuse to build the NaN `Decision` itself (that is why the guard is at the
    # sequencer/panel layer, not inside the per-symbol step).
    with pytest.raises(ValueError, match="NaN"):
        AssetPolicy().inertia_step(
            "SYM04",
            pd.Series({"SYM04": np.nan, "CASH": 0.5}),
            pd.Series({"SYM04": np.nan, "CASH": 0.5}),
            0.05,
            PositionPolicyConfig(min_holding_bars=7),
            ctx=PolicyContext(bar_index=1),
            holding_age={"SYM04": 0},
            last_buy_bar={"SYM04": -999},
        )


def test_kernel_nan_in_current_and_ideal_both():
    """Both NaN sources in one frame: NaN `current` from row 0 and NaN `ideal`
    on the global-emergency bar. Still cell-identical, still no `0.0`."""
    daily = _nan_daily_frame([(0, "SYM02"), (6, "SYM02")], seed=13, n_rows=36)
    emergency = pd.Series(False, index=daily.index)
    emergency.iloc[6] = True
    kwargs = {
        "min_weight_change": 0.02,
        "cash_proxy": "CASH",
        "emergency_mask": emergency,
        "asymmetric_sells": True,
    }
    context = "nan-current + nan-ideal"

    assert int(daily.isna().to_numpy().sum()) == 2, "exactly two NaN cells, by construction"

    ref = _legacy_apply_asset_inertia()(daily, **kwargs)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    delegated = apply_asset_inertia(daily, **kwargs)

    _assert_cell_identical(ref, got, context=f"{context}: kernel vs pinned reference")
    _assert_cell_identical(
        ref, delegated, context=f"{context}: delegated vs pinned reference"
    )
    _assert_nan_cell_forced_to_nan(daily, got, context=context, impl="kernel")
    _assert_nan_cell_forced_to_nan(daily, delegated, context=context, impl="delegated")


@pytest.mark.parametrize("case", ["nan_current", "nan_ideal", "nan_both"])
def test_kernel_nan_does_not_raise(case):
    """The precise regression: these inputs used to raise `ValueError`.

    Before the fix both `kernel_apply_asset_inertia` (flag-independent, so also
    through the delegated `apply_asset_inertia`) failed with
    `ValueError: Decision.target_weight must never be NaN ...`.
    """
    seed = {"nan_current": 20211105, "nan_ideal": 20211105, "nan_both": 13}[case]
    cells = {
        "nan_current": [(0, "SYM02")],
        "nan_ideal": [(6, "SYM02")],
        "nan_both": [(0, "SYM02"), (6, "SYM02")],
    }[case]
    daily = _nan_daily_frame(cells, seed=seed, n_rows=40)

    emergency = None
    if case in ("nan_ideal", "nan_both"):
        emergency = pd.Series(False, index=daily.index)
        emergency.iloc[6] = True
    kwargs = {"min_weight_change": 0.02, "cash_proxy": "CASH", "emergency_mask": emergency}

    for impl, fn in (
        ("pinned reference", _legacy_apply_asset_inertia()),
        ("kernel", kernel_apply_asset_inertia),
        ("delegated", apply_asset_inertia),
    ):
        out = fn(daily, **kwargs)  # must NOT raise
        assert out.index.equals(daily.index) and out.columns.equals(daily.columns), (
            f"{case}: {impl} did not complete the run"
        )
        assert out.shape == daily.shape, f"{case}: {impl} changed the frame shape"

    # The invariant that forces the guard to live at the panel layer is still
    # armed -- the NaN is FILTERED OUT before a `Decision` exists, never allowed in.
    with pytest.raises(ValueError, match="NaN"):
        Decision(action=PolicyAction.HOLD_FILTERED, target_weight=float("nan"))


# ---------------------------------------------------------------------------
# C. Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", list(range(12)))
def test_invariants_long_only_and_capacity(seed):
    """Long-only, non-negative, risky weight <= 100% (design invariant 1)."""
    daily, kwargs, _ = _build_case(seed)
    got = kernel_apply_asset_inertia(daily, **kwargs)
    values = got.to_numpy(dtype=float)

    assert np.isfinite(values).all(), f"seed={seed}: non-finite weight in kernel output"
    assert (values >= 0.0).all(), f"seed={seed}: negative weight in kernel output"

    cash_proxy = kwargs["cash_proxy"]
    risky = [c for c in got.columns if c != cash_proxy]
    risky_sums = got[risky].sum(axis=1)
    assert (risky_sums <= 1.0 + 1e-12).all(), (
        f"seed={seed}: risky weight exceeds 100% on {risky_sums[risky_sums > 1.0 + 1e-12].index.tolist()}"
    )


def test_decision_rejects_nan_target_weight():
    """Invariant 2: a NaN target is a programming error, raised at construction."""
    with pytest.raises(ValueError, match="NaN"):
        Decision(action=PolicyAction.BUY, target_weight=float("nan"))
    with pytest.raises(ValueError, match="NaN"):
        Decision(action=PolicyAction.HOLD_FILTERED, target_weight=np.nan)
    # A finite target is accepted and normalised to a plain float.
    decision = Decision(action=PolicyAction.BUY, target_weight=np.float64(0.25))
    assert isinstance(decision.target_weight, float) and decision.target_weight == 0.25


def test_asset_policy_step_does_not_mutate_caller_state():
    """Invariant 3 plumbing: a stop exit returns a SELL, the input is untouched."""
    state = AssetState(
        symbol="AAA",
        state=PositionState.HELD_ACTIVE,
        held_bars=1,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )
    decision = AssetPolicy().step(
        state,
        0.30,
        PolicyContext(price=9.0, is_emergency_halt=True),  # forced circuit-breaker exit
        PositionPolicyConfig(),
    )
    assert decision.action == PolicyAction.SELL
    assert decision.target_weight == 0.0
    assert decision.next_state is PositionState.COOLDOWN
    # Caller-owned state was copied, never mutated.
    assert state.held_bars == 1 and state.current_weight == 0.30
    assert decision.detail["state_after"]["held_bars"] == 0


@pytest.mark.parametrize("seed", list(range(8)))
def test_reapplying_kernel_to_its_own_output(seed):
    """Invariant 5: re-application is stable, and matches the reference's own 2nd pass.

    Disclosed (see module docstring): re-application is NOT bit-exact, because a
    committed buy writes `current + (ideal - current)`, which differs from
    `ideal` by up to 1 ULP. That is a property of `apply_asset_inertia` itself
    (asserted here by comparing the two second passes bit-for-bit). What MUST
    hold, and is asserted: the same NaN/zero structure and a numerically
    identical frame (<= 1e-12), so no position is silently opened or closed and
    no phantom rebalance row appears on a re-run.
    """
    rng = np.random.default_rng(seed)
    daily = _make_daily_frame(
        rng,
        n_rows=int(rng.integers(30, 61)),
        n_risky=int(rng.integers(6, 9)),
        sparseish=(seed % 2 == 0),
        with_cash=True,
    )
    kwargs = {
        "min_weight_change": float(rng.choice([0.02, 0.05, 0.10])),
        "cash_proxy": "CASH",
        "asymmetric_sells": bool(rng.integers(0, 2)),
        "entry_threshold": [None, 0.05][int(rng.integers(0, 2))],
        "min_holding_bars": int(rng.choice([0, 2, 5])),
    }
    context = f"seed={seed} kwargs={_kw_summary(kwargs)}"

    first = kernel_apply_asset_inertia(daily, **kwargs)
    second = kernel_apply_asset_inertia(first, **kwargs)

    # Structure is exactly preserved: same NaN positions and same close cells.
    assert (first.isna() == second.isna()).all().all(), f"{context}: NaN structure changed"
    assert ((first.to_numpy(dtype=float) == 0.0) == (second.to_numpy(dtype=float) == 0.0)).all(), (
        f"{context}: a zero/close cell appeared or vanished on re-application"
    )
    np.testing.assert_allclose(
        second.to_numpy(dtype=float), first.to_numpy(dtype=float), rtol=0.0, atol=1e-12,
        err_msg=context,
    )

    # The real gate: the second pass is bit-identical to the LEGACY reference's
    # second pass (pinned pre-delegation source; `apply_asset_inertia` itself is
    # now the delegation, so using it here would be tautological).
    _assert_cell_identical(_legacy_apply_asset_inertia()(first, **kwargs), second, context=context)


# ---------------------------------------------------------------------------
# D. Caller guard -- exactly one opt-in call site
# ---------------------------------------------------------------------------


def _blend_universe(n_days: int = 200) -> dict:
    """Deterministic synthetic blend universe (offline; `BIL` is the cash proxy)."""
    from common.testing import make_ohlcv_from_closes

    dates = pd.bdate_range("2020-01-01", periods=n_days)
    t = np.arange(n_days)
    universe = {
        "601225.SH": make_ohlcv_from_closes(100.0 + 0.15 * t + 5.0 * np.sin(2 * np.pi * t / 25)),
        "601857.SH": make_ohlcv_from_closes(100.0 + 0.08 * t + 4.0 * np.cos(2 * np.pi * t / 30)),
        "601872.SH": make_ohlcv_from_closes(100.0 - 0.05 * t + 3.0 * np.sin(2 * np.pi * t / 20)),
        "BIL": make_ohlcv_from_closes(np.full(n_days, 100.0)),
    }
    for frame in universe.values():
        frame.index = dates
    return universe


def test_kernel_callers_are_guarded_by_opt_in_flag(monkeypatch, caplog):
    """M4.4 stage D1 (`BASE_VERSION 2.0.0`): the kernel is the ONLY per-bar step.

    History: M4.1 shipped the kernel as dead code and this guard asserted that
    BOTH `common/allocation_templates.py` and `pipeline/research/blend/blend_base.py`
    were import-free. M4.2 phase 2 narrowed it to "imported, but the legacy opt-out
    is still real"; D1 now deletes the legacy step, so the guard flips to "there is
    no second engine left, and the inert key cannot pretend otherwise":

      * `common/allocation_templates.py` -- imports ONLY
        `kernel_apply_asset_inertia`, ONLY for `apply_asset_inertia`, and
        `apply_asset_inertia` must be exactly one delegation call.
        `_step_asset_inertia` is DELETED (asserted by absence), while
        `_sparse_from_daily` keeps its INLINE dense->sparse compression -- still
        asserted behaviourally with a spy, because a source substring would not
        notice it being re-pointed at `SparseProjector.project`;
      * `pipeline/research/blend/blend_base.py` -- the per-bar inertia step is
        `PortfolioSequencer.sequence`, unconditionally, and the legacy symbol is
        gone from the module. `blend_use_policy_kernel=False` (params or
        `StrategyConfig`) must still reach the kernel AND log the BASE_VERSION
        2.0.0 removal warning. Asserted BEHAVIOURALLY (a call-path spy): the
        kernel is bit-identical to the deleted step (`max_abs_diff == 0.0`), so
        output comparison is structurally incapable of noticing that the step was
        skipped, and a source substring cannot notice the call being moved.

    M4.2 phase 2 / commit 1a adds ONE projection delegation, and it is NOT part of
    the key: `blend_base` compresses via `SparseProjector.project` (a literal
    transcription of `_sparse_from_daily`'s compression branch) unconditionally,
    because the step has no behavioural knob to gate -- it is a pure dense->sparse
    projection, not the `sequence` call path. It is pinned below behaviourally,
    so a future refactor cannot quietly re-route it back through
    `_sparse_from_daily` (or wire `SparseProjector.write`, which belongs to M4.3).
    """
    import re

    import pipeline.research.blend.blend_base as blend_base
    from pipeline.research.blend import GenericBlendStrategy

    import_line = re.compile(r"^\s*(?:from\s+\S+\s+import\b|import\b)")

    # (a) `common/allocation_templates.py`: the kernel is imported ONLY for
    # `apply_asset_inertia`, and that function is exactly one delegation call.
    #
    # Static half: the single `position_policy` import must name
    # `kernel_apply_asset_inertia` and nothing else -- an import of `AssetPolicy`,
    # `SparseProjector` or `_sparse_from_daily`'s replacement here would mean a
    # second, unguarded call site.
    templates_path = os.path.join(_PROJECT_ROOT, "common/allocation_templates.py")
    assert os.path.isfile(templates_path), "expected guard target to exist"
    offenders = []
    with open(templates_path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            if "position_policy" not in line:
                continue
            if import_line.match(line):
                offenders.append(f"common/allocation_templates.py:{number}: {line.strip()}")
    assert len(offenders) == 1, (
        "expected exactly ONE `common.position_policy` import in "
        f"common/allocation_templates.py (for `apply_asset_inertia`), got {offenders}"
    )
    assert "kernel_apply_asset_inertia" in offenders[0] and "{" not in offenders[0], (
        "common/allocation_templates.py must import ONLY `kernel_apply_asset_inertia` "
        f"from the kernel module; got: {offenders[0]}"
    )

    import common.allocation_templates as templates

    kernel_calls = {"n": 0}
    original_kernel = templates.kernel_apply_asset_inertia

    def spy_kernel(*args, **kwargs):
        kernel_calls["n"] += 1
        return original_kernel(*args, **kwargs)

    monkeypatch.setattr(templates, "kernel_apply_asset_inertia", spy_kernel)

    rng = np.random.default_rng(4242)
    daily = pd.DataFrame(
        rng.random((12, 4)) * 0.25,
        index=pd.bdate_range("2021-01-04", periods=12),
        columns=["A", "B", "C", "CASH"],
    )
    # M4.4 stage D1 (`BASE_VERSION 2.0.0`): the legacy single-bar step is GONE from
    # this module. Asserted, not assumed -- a re-introduced `_step_asset_inertia`
    # would be a second per-bar engine (exactly what D1 removed), and its old
    # "must not delegate" assertion would then be the wrong guard entirely.
    assert not hasattr(templates, "_step_asset_inertia"), (
        "common/allocation_templates.py still defines `_step_asset_inertia` -- M4.4 "
        "stage D1 deleted the legacy per-bar step (BASE_VERSION 2.0.0); the kernel's "
        "`PortfolioSequencer.sequence` is the only per-bar inertia implementation"
    )

    # `_sparse_from_daily` keeps its INLINE compression -- it must not become a
    # `SparseProjector.project` alias (that projection is wired in blend_base only).
    project_calls = {"n": 0}
    original_project_only = SparseProjector.project

    def spy_project_only(self, frame):
        project_calls["n"] += 1
        return original_project_only(self, frame)

    monkeypatch.setattr(SparseProjector, "project", spy_project_only)
    sparse_input = daily.copy()
    sparse_input.iloc[3] = sparse_input.iloc[2]  # an unchanged day MUST project to NaN
    sparse = templates._sparse_from_daily(sparse_input)
    assert project_calls["n"] == 0, (
        f"`_sparse_from_daily` called `SparseProjector.project` {project_calls['n']} times: "
        "the helper must keep its own inline compression"
    )
    assert sparse.iloc[3].isna().all(), (
        "the unchanged day was not projected to NaN -- the non-vacuity guard for the "
        "inline compression is broken"
    )
    monkeypatch.setattr(SparseProjector, "project", original_project_only)

    # `apply_asset_inertia` delegates EXACTLY ONCE per call (not once per bar).
    kernel_calls["n"] = 0
    templates.apply_asset_inertia(daily, min_weight_change=0.02, cash_proxy="CASH")
    assert kernel_calls["n"] == 1, (
        f"`apply_asset_inertia` called the kernel {kernel_calls['n']} times for one "
        "panel: the panel loop must be delegated ONCE, not re-entered per bar"
    )
    monkeypatch.setattr(templates, "kernel_apply_asset_inertia", original_kernel)

    # (a2) phase-2 commit 1a: sparse projection is delegated, flag-independently.
    assert not hasattr(blend_base, "_sparse_from_daily"), (
        "blend_base still imports `_sparse_from_daily` -- the projection step was "
        "supposed to move to `SparseProjector.project` (and the import dropped, it "
        "had no other use in the file)"
    )
    projections = {"off": 0, "on": 0}
    projections_written = {"off": 0, "on": 0}
    original_project = SparseProjector.project
    original_write = SparseProjector.write

    def spy_project(self, daily):
        projections[spy_project.state] += 1
        return original_project(self, daily)

    def spy_write(self, decision, previous_target):
        projections_written[spy_write.state] += 1
        return original_write(self, decision, previous_target)

    spy_project.state = "off"
    spy_write.state = "off"
    monkeypatch.setattr(SparseProjector, "project", spy_project)
    monkeypatch.setattr(SparseProjector, "write", spy_write)

    # (b) the blend call site delegates by CALL PATH, not by source text.
    # M4.4 stage D1: the legacy step is not merely unreachable, it is GONE (and so
    # is its import, which is why there is no `_step_asset_inertia` spy any more).
    assert not hasattr(blend_base, "_step_asset_inertia"), (
        "blend_base still re-exports the legacy `_step_asset_inertia` step -- D1 "
        "deleted the path (BASE_VERSION 2.0.0), so keeping the symbol importable "
        "would leave a second per-bar engine one `if` away"
    )
    calls = {"kernel": 0, "delegated_helper": 0}
    original_sequence = PortfolioSequencer.sequence

    def spy_sequence(self, *args, **kwargs):
        # PROVENANCE, because the kernel is reachable WITHOUT the key:
        # `common.allocation_templates.apply_asset_inertia` delegates to
        # `kernel_apply_asset_inertia`, and several sub-strategies call it
        # (`worldquant_alpha_strategy`, `gtja191_factors`, `chan_advanced_strategies`,
        # `timing_aspects`, ...). Those calls ARE the kernel running, unconditionally
        # and by design. What this guard still owns is the BLEND ENGINE's own per-bar
        # inertia step, so the counter splits on the immediate caller's module:
        # `blend_base.py` = the `generate_weights` loop (the D1 invariant),
        # `position_policy.py` = the delegated panel helper (flag-independent).
        import inspect

        frame = inspect.currentframe().f_back
        caller = os.path.basename(frame.f_code.co_filename) if frame else ""
        if caller == "blend_base.py":
            calls["kernel"] += 1
        else:
            calls["delegated_helper"] += 1
        return original_sequence(self, *args, **kwargs)

    monkeypatch.setattr(PortfolioSequencer, "sequence", spy_sequence)

    universe = _blend_universe(200)

    # (b1) DEFAULT (key absent) -> the kernel step runs from `blend_base.py`; the
    # delegated panel helper also runs, and must (see the provenance note above).
    default_run = GenericBlendStrategy().generate_weights(universe, {})
    assert len(default_run.dropna(how="all")) > 0, (
        "the synthetic run produced no rebalance rows -- the call-path spy would be vacuous"
    )
    assert calls["kernel"] > 0, (
        "with `blend_use_policy_kernel` absent, `PortfolioSequencer.sequence` was "
        "never called from `blend_base.py`: the per-bar inertia step is not the kernel"
    )
    assert calls["delegated_helper"] > 0, (
        "`apply_asset_inertia` did not reach the kernel at all -- commit 1b's "
        "delegation has gone dead, and this run would no longer cover it"
    )
    assert projections["off"] > 0, (
        "on the DEFAULT run `SparseProjector.project` was never called -- the sparse "
        "compression step was not delegated"
    )

    # (b2) the inert legacy key `False`: it must NOT bypass the kernel (there is no
    # legacy step left to land in) and it must NOT be swallowed in silence. A
    # raise-instead-of-warn design would fail-closed every persisted params file
    # still carrying the old opt-out, which D1 explicitly avoided.
    calls["kernel"] = 0
    calls["delegated_helper"] = 0
    spy_project.state = "on"
    spy_write.state = "on"
    with caplog.at_level(logging.WARNING):
        inert = GenericBlendStrategy().generate_weights(
            universe, {"blend_use_policy_kernel": False}
        )
    assert len(inert.dropna(how="all")) > 0, (
        "the legacy-key run produced no rebalance rows -- the call-path spy would be vacuous"
    )
    assert calls["kernel"] > 0, (
        "with `blend_use_policy_kernel=False` the kernel step was never called from "
        "`blend_base.py`: the inert key bypassed the only remaining inertia engine"
    )
    assert calls["delegated_helper"] > 0, (
        "`apply_asset_inertia` did not reach the kernel on the legacy-key run -- the "
        "flag-independent delegation has gone dead"
    )
    assert any(
        "blend_use_policy_kernel" in rec.getMessage() and "2.0.0" in rec.getMessage()
        for rec in caplog.records
    ), (
        "`blend_use_policy_kernel=False` produced no BASE_VERSION 2.0.0 removal "
        f"warning: {[rec.getMessage() for rec in caplog.records]!r}"
    )

    # (b3) an explicit `True` is the same route as the default (the key selects
    # nothing), so both kernel arms must be cell-identical.
    calls["kernel"] = 0
    on = GenericBlendStrategy().generate_weights(
        universe, {"blend_use_policy_kernel": True}
    )
    assert calls["kernel"] > 0, (
        "explicit True did not reach the kernel step from `blend_base.py`"
    )

    # Disclosed: with a single engine, output equality is necessary but proves
    # nothing about WHICH route was taken -- the call-path spies above are the
    # actual guard. Kept here so a routing divergence surfaces next to them.
    pd.testing.assert_frame_equal(on, inert)
    pd.testing.assert_frame_equal(default_run, on)

    # Projection is flag-INDEPENDENT (commit 1a): taken in both states, and the
    # write-back rule (`SparseProjector.write`) is still NOT wired (that is M4.3).
    assert projections["on"] > 0, (
        "with `blend_use_policy_kernel=True`, `SparseProjector.project` was never "
        "called -- the projection step is missing from the kernel path too"
    )
    assert projections_written["off"] == 0 and projections_written["on"] == 0, (
        "`SparseProjector.write` is now wired into the backtest path "
        f"({projections_written} calls); that write-back rule belongs to M4.3 and "
        "must not be introduced by the projection commit"
    )


# ---------------------------------------------------------------------------
# E. Two-day structural breakdown confirmation (gate 2b, OPT-IN, default OFF)
# ---------------------------------------------------------------------------
# `PositionPolicyConfig.two_day_breakdown_rule` gates a new gate 2b between the
# stop fast path and the cooldown gate. Everything below asserts the three
# synthetic scenarios the design item names (假破位反弹 / 缩量回踩 / 连续两日破位)
# plus the two contracts that make the gate safe to ship at all:
#
#   * a MISSING input (`ma20_close` / `val` / `vol_ma20` / `volume`) degrades to
#     a NO-OP -- `None` is never read as 0 and no breakdown is ever fabricated;
#   * with the flag OFF the new context fields are invisible, i.e. the decision
#     stream is identical to the pre-change path (strict no-op, not "usually off").
#
# `breakdown_streak` is its own counter: day 1 of a break must never move
# `exit_streak`, or one broken-structure day plus one model-exit day would add up
# to a "confirmed" exit and double-count two independent confirmations.


def _breakdown_state(**overrides):
    """A held position deliberately ABOVE the hard-stop line (entry 10.0, +3%)."""
    base = dict(
        symbol="AAA",
        state=PositionState.HELD_ACTIVE,
        held_bars=3,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )
    base.update(overrides)
    return AssetState(**base)


def _run_breakdown_bars(closes, *, cfg, ma20_close, val=None, volumes=None, vol_ma20=None):
    """Drive `AssetPolicy.step` over `closes`, carrying state via `state_after`.

    The carry is exactly what an adapter does (`detail["state_after"]` becomes the
    next bar's `AssetState`), so the streak/state assertions here describe the
    real multi-bar behaviour rather than four independent one-shot calls.

    `raw_target_weight` is the held weight on every bar: these are pure
    structural-break scenarios, and a zero raw target would additionally arm the
    orthogonal signal-exit gate (`exit_streak`), which would blur which counter
    fired. Prices stay within the hard-stop band, so gate 2 cannot fire either.
    """
    policy = AssetPolicy()
    state = _breakdown_state()
    decisions = []
    for i, close in enumerate(closes):
        ctx = PolicyContext(
            price=float(close),
            ma20_close=ma20_close,
            val=val,
            volume=None if volumes is None else float(volumes[i]),
            vol_ma20=vol_ma20,
        )
        decision = policy.step(state, float(state.current_weight), ctx, cfg)
        decisions.append(decision)
        snapshot = dict(decision.detail["state_after"])
        snapshot["state"] = decision.next_state
        state = AssetState(**snapshot)
    return decisions, state


def test_breakdown_fake_break_rebound_never_sells():
    """假破位反弹: day1 breaks (no trade), day2 recovers -> streak reset, no SELL."""
    cfg = PositionPolicyConfig(two_day_breakdown_rule=True)
    decisions, state = _run_breakdown_bars(
        [10.0, 9.5, 10.5],
        cfg=cfg,
        ma20_close=10.0,
        volumes=[1e6, 1e6, 1e6],
        vol_ma20=1e6,
    )
    baseline, breaking, rebound = decisions

    # Bar 0 sits ON the floor -> not a breakdown, the ordinary ladder answers.
    assert baseline.action == PolicyAction.HOLD
    assert baseline.detail["state_after"]["breakdown_streak"] == 0

    # Bar 1 is one counted break: PENDING_EXIT and NO trade (weight held).
    assert breaking.action == PolicyAction.HOLD_FILTERED
    assert breaking.target_weight == pytest.approx(0.30)
    assert breaking.blocking_reason is BlockingReason.EXIT_CONFIRMING
    assert breaking.next_state is PositionState.PENDING_EXIT
    assert breaking.detail["breakdown_streak"] == 1
    assert breaking.detail["state_after"]["breakdown_streak"] == 1
    assert breaking.detail["state_after"]["exit_streak"] == 0, (
        "day 1 of a structural break must not advance `exit_streak` -- that counter "
        "belongs to the model-signal exit gate"
    )

    # Bar 2 recovers: the confirmation is cleared and the normal ladder resumes.
    assert rebound.action != PolicyAction.SELL
    assert not is_liquidation_event(rebound.action, rebound.blocking_reason)
    assert rebound.next_state is PositionState.HELD_ACTIVE
    assert rebound.detail["state_after"]["breakdown_streak"] == 0
    assert state.state is PositionState.HELD_ACTIVE
    assert all(d.action != PolicyAction.SELL for d in decisions)


def test_breakdown_volume_shrink_pullback_is_exempt():
    """缩量回踩: close below the floor on shrinking volume does not count."""
    cfg = PositionPolicyConfig(two_day_breakdown_rule=True)
    exempt, _ = _run_breakdown_bars(
        [9.5], cfg=cfg, ma20_close=10.0, volumes=[0.59e6], vol_ma20=1e6
    )
    decision = exempt[0]
    # Exempt means NO-OP for the rule: the ordinary ladder still answers the
    # bar (weight unchanged -> inertia HOLD), but nothing was counted and the
    # state machine was not pushed into a pending exit.
    assert decision.action == PolicyAction.HOLD
    assert decision.target_weight == pytest.approx(0.30)
    assert decision.next_state is PositionState.HELD_ACTIVE
    assert decision.next_state is not PositionState.PENDING_EXIT
    assert decision.detail["state_after"]["breakdown_streak"] == 0
    assert "breakdown_streak" not in decision.detail

    # Orthogonality, explicitly: an exempt bar must NOT suppress the model-exit
    # gate, or a low-volume break could hold a position the model already left.
    state = _breakdown_state()
    model_exit = AssetPolicy().step(
        state,
        0.0,
        PolicyContext(price=9.5, ma20_close=10.0, volume=0.59e6, vol_ma20=1e6),
        cfg,
    )
    assert model_exit.action == PolicyAction.HOLD_FILTERED
    assert model_exit.blocking_reason is BlockingReason.EXIT_CONFIRMING
    assert model_exit.detail["exit_streak"] == 1
    assert model_exit.detail["state_after"]["breakdown_streak"] == 0
    assert model_exit.next_state is PositionState.PENDING_EXIT

    # Boundary: the SAME bar at 0.61x the volume MA is a counted break, so the
    # exemption is the configured fraction and not "volume was supplied".
    counted, _ = _run_breakdown_bars(
        [9.5], cfg=cfg, ma20_close=10.0, volumes=[0.61e6], vol_ma20=1e6
    )
    assert counted[0].detail["state_after"]["breakdown_streak"] == 1
    assert counted[0].next_state is PositionState.PENDING_EXIT
    assert counted[0].blocking_reason is BlockingReason.EXIT_CONFIRMING


def test_breakdown_two_consecutive_days_sells_with_literal_zero_cell():
    """连续两日破位: SELL on the second counted day, with an explicit `0.0` cell."""
    cfg = PositionPolicyConfig(two_day_breakdown_rule=True)
    decisions, state = _run_breakdown_bars(
        [9.5, 9.4],
        cfg=cfg,
        ma20_close=10.0,
        volumes=[1e6, 1e6],
        vol_ma20=1e6,
    )
    confirming, exiting = decisions

    assert confirming.action == PolicyAction.HOLD_FILTERED
    assert confirming.next_state is PositionState.PENDING_EXIT
    assert confirming.detail["state_after"]["breakdown_streak"] == 1

    assert exiting.action == PolicyAction.SELL
    assert exiting.target_weight == 0.0
    assert is_liquidation_event(exiting.action, exiting.blocking_reason)
    assert exiting.blocking_reason is BlockingReason.NONE, (
        "a SELL is never a blocked row; a blocking label may not ride on an exit"
    )
    assert exiting.next_state is PositionState.COOLDOWN

    snapshot = exiting.detail["state_after"]
    assert snapshot["cooldown_remaining"] == cfg.normal_cooldown_bars
    assert snapshot["last_exit_type"] == ExitType.BREAKDOWN.value
    assert snapshot["last_exit_price"] == pytest.approx(9.4)
    assert snapshot["breakdown_streak"] == 0
    assert snapshot["exit_streak"] == 0
    assert snapshot["held_bars"] == 0
    assert snapshot["entry_streak"] == 0
    assert snapshot["entry_price"] == 0.0
    assert snapshot["peak_price"] == 0.0
    assert snapshot["current_weight"] == 0.0
    assert state.state is PositionState.COOLDOWN

    # Sparse-weights contract: the projection of the decision stream carries a
    # LITERAL 0.0 on the exit bar -- not NaN, not a missing row. A missing row
    # would be forward-filled by the backtester and silently keep the position.
    projector = SparseProjector()
    previous = 0.30
    row = [0.30]  # the frame's initial-allocation row
    for decision in decisions:
        written = projector.write(decision, previous)
        row.append(np.nan if written is None else float(written))
        if written is not None:
            previous = float(written)
    sparse = projector.project(
        pd.DataFrame({"AAA": row}, index=pd.bdate_range("2024-09-02", periods=len(row)))
    )
    exit_cell = sparse["AAA"].iloc[-1]
    assert exit_cell == 0.0
    assert not pd.isna(exit_cell)
    assert projector.write(exiting, 0.30) == 0.0
    # The confirming bar writes nothing at all (NaN row -> "no instruction").
    assert projector.write(confirming, 0.30) is None
    assert pd.isna(sparse["AAA"].iloc[-2])


def test_breakdown_missing_inputs_degrade_to_noop():
    """No fabricated breaks: every optional input degrades to a no-op, never to 0."""
    cfg = PositionPolicyConfig(two_day_breakdown_rule=True)

    # No MA20 anchor -> the rule cannot evaluate this bar: no count, no state
    # change, no SELL, no crash (three consecutive bars below any sensible floor).
    decisions, state = _run_breakdown_bars(
        [9.7, 9.6, 9.5],
        cfg=cfg,
        ma20_close=None,
        volumes=[1e6, 1e6, 1e6],
        vol_ma20=1e6,
    )
    for decision in decisions:
        assert decision.action != PolicyAction.SELL
        assert decision.next_state is not PositionState.PENDING_EXIT
        assert decision.detail["state_after"]["breakdown_streak"] == 0
    assert state.state is PositionState.HELD_ACTIVE

    # A missing `vol_ma20` cannot claim the shrink exemption -> the break counts.
    counted, _ = _run_breakdown_bars(
        [9.7, 9.6], cfg=cfg, ma20_close=10.0, volumes=[1e6, 1e6], vol_ma20=None
    )
    assert counted[0].detail["state_after"]["breakdown_streak"] == 1
    assert counted[1].action == PolicyAction.SELL

    # A missing `volume` is not an exemption either (the conservative direction).
    no_volume, _ = _run_breakdown_bars(
        [9.5], cfg=cfg, ma20_close=10.0, volumes=None, vol_ma20=1e6
    )
    assert no_volume[0].detail["state_after"]["breakdown_streak"] == 1

    # `val` is optional and only ever LOWERS the floor: 9.5 < MA20 10.0 but is
    # not below min(10.0, 9.0) = 9.0, so nothing is counted.
    above_val, _ = _run_breakdown_bars(
        [9.5], cfg=cfg, ma20_close=10.0, val=9.0, volumes=[1e6], vol_ma20=1e6
    )
    assert above_val[0].action != PolicyAction.SELL
    assert above_val[0].detail["state_after"]["breakdown_streak"] == 0
    assert above_val[0].action == PolicyAction.HOLD


def test_breakdown_rule_off_is_identical_to_the_pre_change_path():
    """OFF parity: the new context fields are invisible while the flag is False."""
    cfg = PositionPolicyConfig()
    assert cfg.two_day_breakdown_rule is False

    closes = [10.0, 9.5, 9.4, 10.5]

    def run(ctx_for):
        policy = AssetPolicy()
        state = _breakdown_state()
        out = []
        for close in closes:
            decision = policy.step(state, float(state.current_weight), ctx_for(close), cfg)
            out.append(
                (
                    decision.action,
                    decision.target_weight,
                    decision.blocking_reason,
                    decision.next_state,
                    decision.reason,
                    decision.detail,
                )
            )
            snapshot = dict(decision.detail["state_after"])
            snapshot["state"] = decision.next_state
            state = AssetState(**snapshot)
        return out

    populated = run(
        lambda close: PolicyContext(
            price=close,
            ma20_close=10.0,
            val=9.0,
            vol_ma20=1e6,
            volume=5e5,
            vwap20=10.2,
        )
    )
    bare = run(lambda close: PolicyContext(price=close))

    # Whole decision stream -- action, weight, label, state, reason and detail.
    assert populated == bare
    # And the rule really is off: two consecutive closes below the floor sell
    # nothing and leave the counter at zero.
    assert all(decision[0] != PolicyAction.SELL for decision in populated)
    assert all(decision[5]["state_after"]["breakdown_streak"] == 0 for decision in populated)


def test_breakdown_days_is_clamped_and_configurable_above_the_floor():
    """`breakdown_days` never drops below 2, and a larger window is honoured."""
    assert PositionPolicyConfig().breakdown_days == 2
    assert PositionPolicyConfig(breakdown_days=1).breakdown_days == 2
    assert PositionPolicyConfig(breakdown_days=0).breakdown_days == 2
    assert PositionPolicyConfig(breakdown_days=3).breakdown_days == 3

    cfg = PositionPolicyConfig(two_day_breakdown_rule=True, breakdown_days=3)
    decisions, _ = _run_breakdown_bars(
        [9.5, 9.4, 9.3],
        cfg=cfg,
        ma20_close=10.0,
        volumes=[1e6, 1e6, 1e6],
        vol_ma20=1e6,
    )
    assert [decision.action for decision in decisions] == [
        PolicyAction.HOLD_FILTERED,
        PolicyAction.HOLD_FILTERED,
        PolicyAction.SELL,
    ]
    assert decisions[-1].target_weight == 0.0


# ---------------------------------------------------------------------------
# F. Price/VWAP re-entry confirmation (gate 3b, OPT-IN, default OFF)
# ---------------------------------------------------------------------------
# `PositionPolicyConfig.price_reentry_gate` (default False) evaluates the
# design item's re-entry rule on the bar gate 3's cooldown counter reaches zero.
# Contract asserted here:
#
#   * two INDEPENDENT legs, either admits the entry -- a 2% rebound off the last
#     exit print, or a VWAP-reclaim bar (`price > vwap20` AND `volume > vol_ma20`);
#   * a BLOCK is `HOLD_FILTERED` / `REENTRY_GATED` at `target_weight=0.0` with the
#     asset kept FLAT: in the sparse frame that is a MISSING row, never an
#     explicit `0.0` (an explicit `0.0` is reserved for an actual exit);
#   * an UNKNOWN exit print (`last_exit_price == 0.0`) degrades to ALLOW with a
#     warning -- a missing field must never lock a symbol out of re-entering;
#   * with the gate OFF the ladder is byte-for-byte the pre-change ladder;
#   * every exit path (stop / emergency / trailing / model-signal) now writes
#     `last_exit_price`, so the gate actually has data to compare against.
#
# `price_reentry_pct` keeps the ledger's `lifecycle_price_reentry_pct=0.02`; only
# the switch is new.


def _cooldown_state(**overrides):
    """A post-exit COOLDOWN state on its EXPIRY bar (1 day left, exit at 10.0)."""
    base = dict(
        symbol="AAA",
        state=PositionState.COOLDOWN,
        held_bars=0,
        entry_price=0.0,
        peak_price=0.0,
        current_weight=0.0,
        cooldown_remaining=1,
        last_exit_type=ExitType.HARD_STOP.value,
        last_exit_price=10.0,
    )
    base.update(overrides)
    return AssetState(**base)


def _carry(decision):
    """Commit exactly one transition, the way an adapter does."""
    snapshot = dict(decision.detail["state_after"])
    snapshot["state"] = decision.next_state
    return AssetState(**snapshot)


def _expiry_step(price, *, cfg, raw_target=0.30, **ctx_kwargs):
    """One `step` on the cooldown-expiry bar with the given synthetic context."""
    return AssetPolicy().step(
        _cooldown_state(),
        raw_target,
        PolicyContext(price=price, **ctx_kwargs),
        cfg,
    )


def test_reentry_gate_allows_when_price_rebounds_above_the_threshold():
    """Leg 1: `price > last_exit_price × (1 + 2%)` admits the entry (2% == 10.2)."""
    cfg = PositionPolicyConfig(price_reentry_gate=True)
    assert cfg.price_reentry_pct == 0.02
    assert cfg.reentry_vwap_lookback == 20

    decision = _expiry_step(10.5, cfg=cfg)
    # The gate passed, so the ordinary ladder answers: the confirmation window
    # opens (no REENTRY_GATED, no block).
    assert decision.blocking_reason is not BlockingReason.REENTRY_GATED
    assert decision.blocking_reason is BlockingReason.PENDING_ENTRY_CONFIRM
    assert decision.next_state is PositionState.PENDING_ENTRY
    assert decision.action == PolicyAction.HOLD_FILTERED

    # Carrying the state, the very next qualifying bar BUYS (normal ladder).
    follow_up = AssetPolicy().step(
        _carry(decision), 0.30, PolicyContext(price=10.6), cfg
    )
    assert follow_up.action == PolicyAction.BUY
    assert follow_up.target_weight == pytest.approx(0.30)
    assert follow_up.next_state is PositionState.HELD_GESTATION

    # Boundary: exactly at the required price is NOT "above" it.
    at_threshold = _expiry_step(10.2, cfg=cfg, vwap20=None)
    assert at_threshold.blocking_reason is BlockingReason.REENTRY_GATED


def test_reentry_gate_allows_on_vwap_reclaim_with_expanding_volume():
    """Leg 2: price > vwap20 AND volume > vol_ma20 admits a sub-threshold price."""
    cfg = PositionPolicyConfig(price_reentry_gate=True)
    reclaimed = _expiry_step(
        10.1, cfg=cfg, vwap20=10.0, volume=2e6, vol_ma20=1e6
    )
    assert reclaimed.blocking_reason is not BlockingReason.REENTRY_GATED
    assert reclaimed.blocking_reason is BlockingReason.PENDING_ENTRY_CONFIRM
    assert reclaimed.next_state is PositionState.PENDING_ENTRY
    assert reclaimed.detail["state_after"]["last_exit_price"] == pytest.approx(10.0)

    # Neither half of the conjunct is enough on its own.
    no_volume_expansion = _expiry_step(
        10.1, cfg=cfg, vwap20=10.0, volume=1e6, vol_ma20=1e6
    )
    assert no_volume_expansion.blocking_reason is BlockingReason.REENTRY_GATED
    below_vwap = _expiry_step(
        10.1, cfg=cfg, vwap20=10.1, volume=2e6, vol_ma20=1e6
    )
    assert below_vwap.blocking_reason is BlockingReason.REENTRY_GATED


def test_reentry_gate_blocks_with_flat_state_and_a_missing_sparse_row():
    """Neither leg satisfied -> HOLD_FILTERED/REENTRY_GATED, flat, MISSING row."""
    cfg = PositionPolicyConfig(price_reentry_gate=True)
    decision = _expiry_step(
        10.0, cfg=cfg, vwap20=10.5, volume=5e5, vol_ma20=1e6
    )

    assert decision.action == PolicyAction.HOLD_FILTERED
    assert decision.target_weight == 0.0
    assert decision.blocking_reason is BlockingReason.REENTRY_GATED
    assert blocking_reason_label(decision.blocking_reason) == "再入场价格未确认"
    # Kept FLAT: no position, no cooldown re-armed, exit print preserved.
    assert decision.next_state is PositionState.FLAT
    snapshot = decision.detail["state_after"]
    assert snapshot["state"] == PositionState.FLAT
    assert snapshot["cooldown_remaining"] == 0
    assert snapshot["current_weight"] == 0.0
    assert snapshot["last_exit_price"] == pytest.approx(10.0)

    # Auditable gate inputs, all six of them.
    assert decision.detail["current_price"] == pytest.approx(10.0)
    assert decision.detail["last_exit_price"] == pytest.approx(10.0)
    assert decision.detail["required_price"] == pytest.approx(10.2)
    assert decision.detail["price_reentry_pct"] == pytest.approx(0.02)
    assert decision.detail["vwap20"] == pytest.approx(10.5)
    assert decision.detail["volume"] == pytest.approx(5e5)
    assert decision.detail["vol_ma20"] == pytest.approx(1e6)

    # Sparse contract: a blocked re-entry is a MISSING row, never an explicit 0.0
    # (the preceding SELL already carried the target to 0.0).
    projector = SparseProjector()
    assert projector.write(decision, 0.0) is None
    assert not is_liquidation_event(decision.action, decision.blocking_reason)

    sparse = projector.project(
        pd.DataFrame({"AAA": [0.30, 0.0, np.nan]}, index=pd.bdate_range("2024-09-02", periods=3))
    )
    assert sparse["AAA"].iloc[1] == 0.0  # the exit row keeps its literal 0.0
    assert pd.isna(sparse["AAA"].iloc[2])  # the blocked bar writes nothing


def test_reentry_gate_degrades_to_allow_when_the_exit_print_is_unknown(caplog):
    """`last_exit_price == 0.0` -> ALLOW with a warning, never a permanent lockout."""
    cfg = PositionPolicyConfig(price_reentry_gate=True)
    with caplog.at_level(logging.WARNING, logger="common.position_policy"):
        decision = AssetPolicy().step(
            _cooldown_state(last_exit_price=0.0),
            0.30,
            PolicyContext(price=9.0, vwap20=None),
            cfg,
        )
    assert decision.blocking_reason is not BlockingReason.REENTRY_GATED
    assert decision.blocking_reason is BlockingReason.PENDING_ENTRY_CONFIRM
    assert decision.next_state is PositionState.PENDING_ENTRY
    assert any("last_exit_price" in record.message for record in caplog.records), (
        "a degraded gate must say so out loud, not silently allow"
    )

    # A negated / NaN print is the same "unknown" (never a block).
    for bad in (-1.0, float("nan"), float("inf")):
        allowed = AssetPolicy().step(
            _cooldown_state(last_exit_price=bad),
            0.30,
            PolicyContext(price=9.0),
            cfg,
        )
        assert allowed.blocking_reason is not BlockingReason.REENTRY_GATED
        assert allowed.next_state is PositionState.PENDING_ENTRY

    # The warning is emitted once per degraded bar, not once per config.
    assert sum("price_reentry_gate" in record.message for record in caplog.records) == 4


def test_reentry_gate_allows_when_vwap20_is_absent_but_price_recovered(caplog):
    """A missing `vwap20` cannot veto a price leg that already passes."""
    cfg = PositionPolicyConfig(price_reentry_gate=True)
    with caplog.at_level(logging.WARNING, logger="common.position_policy"):
        decision = _expiry_step(10.3, cfg=cfg, vwap20=None)
    assert decision.blocking_reason is BlockingReason.PENDING_ENTRY_CONFIRM
    assert decision.next_state is PositionState.PENDING_ENTRY
    assert not caplog.records, "a passing gate must be silent (no degrade warning)"


def test_reentry_gate_off_is_identical_to_the_pre_change_path():
    """OFF is a strict no-op: the new context fields are completely invisible."""
    cfg = PositionPolicyConfig()
    assert cfg.price_reentry_gate is False

    closes = [10.0, 9.8, 10.4]

    def run(ctx_for):
        policy = AssetPolicy()
        state = _cooldown_state()
        out = []
        for close in closes:
            decision = policy.step(state, 0.30, ctx_for(close), cfg)
            out.append(
                (
                    decision.action,
                    decision.target_weight,
                    decision.blocking_reason,
                    decision.next_state,
                    decision.reason,
                    decision.detail,
                )
            )
            state = _carry(decision)
        return out

    # This context WOULD be blocked with the gate ON (price 10.0 < 10.2 and
    # price < vwap20), so the comparison is not vacuous.
    populated = run(
        lambda close: PolicyContext(
            price=close, vwap20=10.5, vol_ma20=1e6, volume=5e5
        )
    )
    bare = run(lambda close: PolicyContext(price=close))
    assert populated == bare
    assert all(row[2] is not BlockingReason.REENTRY_GATED for row in populated)

    # And with the gate ON the very same first bar IS blocked -- that is what
    # makes the OFF comparison above meaningful.
    gated = _expiry_step(10.0, cfg=PositionPolicyConfig(price_reentry_gate=True),
                         vwap20=10.5, vol_ma20=1e6, volume=5e5)
    assert gated.blocking_reason is BlockingReason.REENTRY_GATED


def test_reentry_gate_state_and_labels_are_synced():
    """The new enum member is labelled, complete, and never reads as an exit."""
    assert BlockingReason.REENTRY_GATED.value == "REENTRY_GATED"
    assert BLOCKING_REASON_LABELS[BlockingReason.REENTRY_GATED.value] == "再入场价格未确认"
    assert blocking_reason_label("REENTRY_GATED") == "再入场价格未确认"
    assert blocking_reason_label("reentry_gated") == "再入场价格未确认"
    # Every member has a label and the label table has no orphans.
    assert set(BLOCKING_REASON_LABELS) == {member.value for member in BlockingReason}
    assert not is_liquidation_event(
        PolicyAction.HOLD_FILTERED, BlockingReason.REENTRY_GATED
    )


def test_last_exit_price_is_written_by_every_exit_path():
    """Stop / emergency / trailing / model-signal exits all retain their print."""
    policy = AssetPolicy()
    cfg = PositionPolicyConfig()

    def held(price, **ctx_kwargs):
        return policy.step(
            AssetState(
                symbol="AAA",
                state=PositionState.HELD_ACTIVE,
                held_bars=3,
                entry_price=10.0,
                peak_price=10.5,
                current_weight=0.30,
            ),
            0.30,
            PolicyContext(price=price, **ctx_kwargs),
            cfg,
        )

    hard_stop = held(8.9)
    assert hard_stop.action == PolicyAction.SELL
    assert hard_stop.detail["state_after"]["last_exit_type"] == ExitType.HARD_STOP.value
    assert hard_stop.detail["state_after"]["last_exit_price"] == pytest.approx(8.9)

    emergency = held(9.5, is_emergency_halt=True)
    assert emergency.action == PolicyAction.SELL
    assert emergency.detail["state_after"]["last_exit_type"] == ExitType.CIRCUIT_BREAKER.value
    assert emergency.detail["state_after"]["last_exit_price"] == pytest.approx(9.5)

    # peak 10.5 - 4.5 × atr 0.1 == 10.05 > price 10.0 -> trailing stop (not a loss).
    trailing = held(10.0, atr=0.1)
    assert trailing.action == PolicyAction.SELL
    assert trailing.detail["state_after"]["last_exit_type"] == ExitType.TRAILING_STOP.value
    assert trailing.detail["state_after"]["last_exit_price"] == pytest.approx(10.0)

    # Model-signal exit: two confirming bars, exit print = the exit bar's close.
    state = AssetState(
        symbol="AAA",
        state=PositionState.HELD_ACTIVE,
        held_bars=3,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
        last_exit_price=0.0,
    )
    confirming = policy.step(state, 0.0, PolicyContext(price=10.4), cfg)
    assert confirming.next_state is PositionState.PENDING_EXIT
    assert confirming.detail["state_after"]["last_exit_price"] == 0.0, (
        "an un-exited position must not claim an exit print"
    )
    model_exit = policy.step(_carry(confirming), 0.0, PolicyContext(price=10.3), cfg)
    assert model_exit.action == PolicyAction.SELL
    assert model_exit.next_state is PositionState.COOLDOWN
    snapshot = model_exit.detail["state_after"]
    assert snapshot["last_exit_type"] == ExitType.NORMAL.value
    assert snapshot["last_exit_price"] == pytest.approx(10.3)

    # The written print is exactly what the gate compares against afterwards.
    gated = AssetPolicy().step(
        _carry(model_exit),
        0.30,
        PolicyContext(price=10.3),  # below 10.3 × 1.02 == 10.506
        PositionPolicyConfig(price_reentry_gate=True),
    )
    assert gated.blocking_reason is BlockingReason.REENTRY_GATED
    assert gated.detail["last_exit_price"] == pytest.approx(10.3)


# --------------------------------------------------------------------------- #
# L2.63 audit gap -- `EXIT_CONFIRMING` detail carries the model's raw target
# --------------------------------------------------------------------------- #
#
# Forensics on the 2026-11-20 lifecycle ledger (`walkforward_lifecycle_records.csv`,
# 385,560 rows) found 30,539 rows whose `detail_reason` was NaN. Those are exactly
# the rows a human wants when asking "did the MODEL ask for a full exit and the
# confirmation window is still running, or is the book merely drifting?" -- and the
# answer was only obtainable by reading the code. The fix is ADDITIVE: the gate-6
# `EXIT_CONFIRMING` payload now records `raw_target_weight`; no decision, state or
# counter changes, and no other branch's payload is touched.


def _held_above_stop():
    """HELD_ACTIVE, entry 10.0, +3% -> gate 2 (hard stop) is deliberately silent."""
    return AssetState(
        symbol="AAA",
        state=PositionState.HELD_ACTIVE,
        held_bars=3,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )


def test_exit_confirming_detail_carries_raw_target_weight():
    """A zero target under confirmation records the model's target verbatim."""
    cfg = PositionPolicyConfig(guard_latency_bars=2)
    policy = AssetPolicy()

    first = policy.step(_held_above_stop(), 0.0, PolicyContext(price=10.3), cfg)

    # DECISION UNCHANGED (byte-for-byte the pre-L2.63 verdict):
    assert first.action == PolicyAction.HOLD_FILTERED
    assert first.blocking_reason is BlockingReason.EXIT_CONFIRMING
    assert first.next_state is PositionState.PENDING_EXIT
    assert first.target_weight == pytest.approx(0.30)          # still held
    assert first.reason.startswith("平仓信号进入确认期")
    # ... PLUS the auditable fact:
    assert first.detail["raw_target_weight"] == 0.0
    assert first.detail["exit_streak"] == 1
    assert first.detail["guard_latency_bars"] == 2

    # The second bar confirms the exit; that payload is untouched (its evidence is
    # the streak count, and a `raw_target_weight` there would be redundant noise).
    second = policy.step(_carry(first), 0.0, PolicyContext(price=10.3), cfg)
    assert second.action == PolicyAction.SELL
    assert second.blocking_reason is BlockingReason.NONE
    assert set(second.detail) == {
        "exit_streak", "guard_latency_bars", "last_exit_type",
        # `_decision` always appends the state snapshots; not part of this change.
        "state_before", "state_after",
    }


def test_raw_target_weight_payload_growth_is_limited_to_documented_branches():
    """Branch payloads are pinned: a key appearing is a DELIBERATE audit change.

    (Renamed 2026-11-20 from
    `test_only_the_exit_confirming_branch_payload_gained_raw_target_weight`:
    a second branch -- gate 6's `TENURE_LOCKED` full-exit sibling -- has since
    gained `raw_target_weight` on purpose. See
    `test_tenure_locked_detail_exposes_raw_target_weight` for that branch's own
    assertions; this test keeps pinning the branches that did NOT change.)

    Pinned explicitly (not merely "the tests still pass") because the payload is
    the forensic ledger: a key appearing or disappearing in a branch is an
    auditability change, and it must be a DELIBERATE one.
    """
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)

    # gate 4 (minimum entry weight): unchanged payload.
    gate4 = AssetPolicy().step(
        AssetState(symbol="AAA"),
        0.01,
        PolicyContext(price=10.0),
        cfg,
    )
    assert gate4.blocking_reason is BlockingReason.MIN_ENTRY_THRESHOLD
    assert set(gate4.detail) == {
        "delta_w", "inertia_threshold", "raw_target_weight", "current_weight",
        "state_before", "state_after",
    }
    assert "raw_target_weight" in gate4.detail  # pre-existing key, not added here

    # gate 6's TENURE_LOCKED sibling (zero target while inside the tenure lock).
    locked = AssetPolicy().step(
        AssetState(
            symbol="AAA",
            state=PositionState.HELD_GESTATION,
            held_bars=0,
            entry_price=10.0,
            peak_price=10.5,
            current_weight=0.30,
        ),
        0.0,
        PolicyContext(price=10.3),
        cfg,
    )
    assert locked.blocking_reason is BlockingReason.TENURE_LOCKED
    # (2026-11-20) The TENURE_LOCKED full-exit sibling deliberately GAINED
    # `raw_target_weight` in the same spirit as EXIT_CONFIRMING -- the live path
    # never runs the inertia `is_full_exit` predicate, so this key is the only
    # on-row proof that the request was a zero target. The other keys are
    # unchanged; the decision itself is asserted separately below.
    assert set(locked.detail) == {
        "held_bars", "min_holding_bars", "blocked_action", "raw_target_weight",
        "state_before", "state_after",
    }
    assert locked.detail["raw_target_weight"] == 0.0


def test_tenure_locked_detail_exposes_raw_target_weight():
    """A zero target blocked by `min_holding_bars` records the model request.

    The LIVE path never runs the inertia `is_full_exit` predicate (gate 6's
    `_is_zero_request` intercepts the literal zero first -- docs/version.md
    §53.5 correction), so without this key a "model asked for 0, tenure lock
    held it" row can only be inferred from `blocked_action`. ADDITIVE: the
    decision is byte-for-byte the pre-change verdict.
    """
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)
    state = AssetState(
        symbol="603662.SH",
        state=PositionState.HELD_GESTATION,
        held_bars=0,                 # +1 at gate 2; 1 < min_holding_bars=2 -> tenure lock
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )

    decision = AssetPolicy().step(state, 0.0, PolicyContext(price=10.3), cfg)

    # DECISION UNCHANGED:
    assert decision.action == PolicyAction.HOLD_FILTERED
    assert decision.blocking_reason is BlockingReason.TENURE_LOCKED
    assert decision.target_weight == pytest.approx(0.30)   # still held
    assert decision.detail["blocked_action"] == "full_exit"
    assert decision.detail["held_bars"] == 1
    assert decision.next_state is PositionState.HELD_GESTATION
    # ... PLUS the auditable fact:
    assert decision.detail["raw_target_weight"] == 0.0

    # The non-zero partial-trim sibling keeps its (pre-existing) key and value.
    trim = AssetPolicy().step(
        AssetState(
            symbol="603662.SH",
            state=PositionState.HELD_ACTIVE,
            held_bars=0,             # +1 at gate 2 -> still < min_holding_bars
            entry_price=10.0,
            peak_price=10.5,
            current_weight=0.30,
        ),
        0.20,
        PolicyContext(price=10.3),
        PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2),
    )
    assert trim.blocking_reason is BlockingReason.TENURE_LOCKED
    assert trim.detail["blocked_action"] == "partial_trim"
    assert trim.detail["raw_target_weight"] == pytest.approx(0.20)


# --------------------------------------------------------------------------- #
# Gate 5 -- the two entry fast-path legs carry DISTINCT labels (2026-11-20)
# --------------------------------------------------------------------------- #
# Splitting the labels is a pure observability change: the thresholds, the
# `is_vol` / `is_breadth` computation and the sizing are deliberately NOT
# touched. These tests pin the wire values so a future re-merge (the defect
# recorded in docs/version.md §55.8) turns red.

def _gate5_step(*, volume, ma20_volume, market_breadth, target=0.30):
    """One FLAT-state entry bar that can only be resolved by gate 5."""
    cfg = PositionPolicyConfig(
        guard_latency_bars=2,
        volume_surge_multiplier=1.5,
        breadth_thrust_threshold=0.60,
    )
    return AssetPolicy().step(
        AssetState(symbol="AAA"),
        target,
        PolicyContext(
            price=10.0,
            volume=volume,
            ma20_volume=ma20_volume,
            market_breadth=market_breadth,
        ),
        cfg,
    )


def test_gate5_breadth_confluence_label_and_fast_path():
    """breadth >= 0.60 AND volume/ma20 >= 1.5x (but < 2.5x) => confluence leg only."""
    decision = _gate5_step(volume=2_000_000.0, ma20_volume=1_000_000.0, market_breadth=0.65)

    assert decision.action == PolicyAction.BUY
    assert decision.target_weight == pytest.approx(0.30)
    assert decision.next_state is PositionState.HELD_GESTATION
    # The human reason keeps the accurate name for THIS leg ...
    assert decision.reason.startswith(GATE5_BREADTH_CONFLUENCE_REASON)
    # ... and the machine label says which leg it was.
    assert decision.detail["fast_path_triggered"] == "BREADTH_CONFLUENCE"
    assert decision.detail["fast_path_triggered"] == GATE5_BREADTH_CONFLUENCE_FAST_PATH
    assert decision.detail["market_breadth"] == pytest.approx(0.65)
    assert decision.detail["vol_ratio"] == pytest.approx(2.0)
    # 2.0x is below the standalone 2.5x hurdle: this row is the gate-5 leg proper.
    assert decision.detail["vol_ratio"] < 2.5


def test_gate5_super_volume_label_and_fast_path():
    """volume/ma20 >= 2.5x with NO breadth => the standalone surge leg."""
    decision = _gate5_step(volume=3_000_000.0, ma20_volume=1_000_000.0, market_breadth=None)

    assert decision.action == PolicyAction.BUY
    assert decision.target_weight == pytest.approx(0.30)
    assert decision.next_state is PositionState.HELD_GESTATION
    assert decision.reason.startswith(GATE5_SUPER_VOLUME_REASON)
    assert decision.detail["fast_path_triggered"] == "SUPER_VOLUME"
    assert decision.detail["fast_path_triggered"] == GATE5_SUPER_VOLUME_FAST_PATH
    # Breadth was genuinely absent -- this leg does not consult it.
    assert decision.detail["market_breadth"] is None
    assert decision.detail["vol_ratio"] == pytest.approx(3.0)


def test_gate5_labels_are_distinct():
    """Guards against a future re-merge of the two gate-5 legs' labels."""
    assert GATE5_BREADTH_CONFLUENCE_REASON != GATE5_SUPER_VOLUME_REASON
    assert GATE5_BREADTH_CONFLUENCE_FAST_PATH != GATE5_SUPER_VOLUME_FAST_PATH
    # The legacy shared literal is neither of the two new values, so an old
    # artifact can be told apart from a new one instead of silently matching.
    assert GATE5_LEGACY_VOLUME_BREAKOUT_FAST_PATH not in (
        GATE5_BREADTH_CONFLUENCE_FAST_PATH,
        GATE5_SUPER_VOLUME_FAST_PATH,
    )
    # Pinned wire values (the split is what makes the log countable).
    assert GATE5_BREADTH_CONFLUENCE_FAST_PATH == "BREADTH_CONFLUENCE"
    assert GATE5_SUPER_VOLUME_FAST_PATH == "SUPER_VOLUME"
    assert GATE5_LEGACY_VOLUME_BREAKOUT_FAST_PATH == "VOLUME_BREAKOUT"


def test_entry_pending_zero_does_not_advance_exit_streak():
    """ZR1: ENTRY_PENDING zero-request must reset exit streak on held positions and hold weight."""
    st = AssetState(
        symbol="600362.SH",
        state=PositionState.PENDING_EXIT,
        held_bars=3,
        entry_streak=0,
        exit_streak=1,
        cooldown_remaining=0,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.15,
        broker_weight=0.15,
    )
    ctx = PolicyContext(
        price=10.2,
        request_semantics=RequestSemantics.ENTRY_PENDING,
        pre_gate_weight=0.12,
    )
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)
    dec = AssetPolicy().step(st, 0.0, ctx, cfg)

    assert dec.action == PolicyAction.HOLD_FILTERED
    assert dec.target_weight == pytest.approx(0.15)
    assert dec.blocking_reason == BlockingReason.PENDING_ENTRY_CONFIRM
    assert dec.next_state is PositionState.HELD_ACTIVE
    assert dec.detail["exit_streak"] == 0
    assert dec.detail["request_semantics"] == "ENTRY_PENDING"
    assert dec.detail["pre_gate_weight"] == pytest.approx(0.12)


def test_sub_threshold_zero_does_not_advance_exit_streak():
    """ZR1: SUB_THRESHOLD zero-request must reset exit streak on held positions and hold weight."""
    st = AssetState(
        symbol="600362.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=4,
        entry_streak=0,
        exit_streak=0,
        cooldown_remaining=0,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.10,
        broker_weight=0.10,
    )
    ctx = PolicyContext(
        price=10.2,
        request_semantics=RequestSemantics.SUB_THRESHOLD,
        pre_gate_weight=0.03,
    )
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)
    dec = AssetPolicy().step(st, 0.0, ctx, cfg)

    assert dec.action == PolicyAction.HOLD_FILTERED
    assert dec.target_weight == pytest.approx(0.10)
    assert dec.blocking_reason == BlockingReason.MIN_ENTRY_THRESHOLD
    assert dec.next_state is PositionState.HELD_ACTIVE
    assert dec.detail["exit_streak"] == 0
    assert dec.detail["request_semantics"] == "SUB_THRESHOLD"
    assert dec.detail["pre_gate_weight"] == pytest.approx(0.03)


def test_pre_gate_weight_preserved_on_veto_sell_and_legacy_none_advances_streak():
    """ZR1 Rule 10 probe: VETO advances streak to SELL and preserves metadata; legacy None is byte-identical."""
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)

    # 1. VETO branch
    st_veto = AssetState(
        symbol="600362.SH",
        state=PositionState.PENDING_EXIT,
        held_bars=5,
        entry_streak=0,
        exit_streak=1,
        cooldown_remaining=0,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.13819947,
        broker_weight=0.13819947,
    )
    ctx_veto = PolicyContext(
        price=10.2,
        request_semantics=RequestSemantics.VETO,
        pre_gate_weight=0.13819947,
        veto_reason="cyq",
    )
    dec_veto = AssetPolicy().step(st_veto, 0.0, ctx_veto, cfg)
    assert dec_veto.action == PolicyAction.SELL
    assert dec_veto.target_weight == 0.0
    assert dec_veto.next_state is PositionState.COOLDOWN
    assert dec_veto.detail["request_semantics"] == "VETO"
    assert dec_veto.detail["pre_gate_weight"] == pytest.approx(0.13819947)
    assert dec_veto.detail["veto_reason"] == "cyq"

    # 2. Legacy None branch (byte-identical)
    st_legacy = AssetState(
        symbol="600362.SH",
        state=PositionState.PENDING_EXIT,
        held_bars=5,
        entry_streak=0,
        exit_streak=1,
        cooldown_remaining=0,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.13819947,
        broker_weight=0.13819947,
    )
    ctx_legacy = PolicyContext(price=10.2)
    dec_legacy = AssetPolicy().step(st_legacy, 0.0, ctx_legacy, cfg)
    assert dec_legacy.action == PolicyAction.SELL
    assert dec_legacy.target_weight == 0.0
    assert dec_legacy.next_state is PositionState.COOLDOWN
    assert "request_semantics" not in dec_legacy.detail
    assert "pre_gate_weight" not in dec_legacy.detail
    assert "veto_reason" not in dec_legacy.detail


# --------------------------------------------------------------------------- #
# (CD1, `docs/development_plan.md` §2.43) A blend `caller_book` stop arrives at
# gate 6 as an ordinary zero VETO request. The cooldown it earns is the STOP one;
# every other veto reason keeps the NORMAL one (that is the whole scope).
# --------------------------------------------------------------------------- #

def _cd1_held_pending_exit_state():
    """Held, one confirmation bar from an exit (exit_streak=1, guard_latency=2)."""
    return AssetState(
        symbol="600519.SH",
        state=PositionState.PENDING_EXIT,
        held_bars=5,
        entry_streak=0,
        exit_streak=1,
        cooldown_remaining=0,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
        broker_weight=0.30,
    )


def test_cd1_caller_book_stop_cools_asset_stop_cooldown_not_normal():
    """CD1: `veto_reason="caller_book_stop"` -> `asset_stop_cooldown_bars` / HARD_STOP."""
    cfg = PositionPolicyConfig(
        guard_latency_bars=2,
        min_holding_bars=2,
        normal_cooldown_bars=2,
        asset_stop_cooldown_bars=5,
    )
    ctx = PolicyContext(
        price=10.2,  # above the 8% hard-stop line: gate 2 cannot fire
        request_semantics=RequestSemantics.VETO,
        pre_gate_weight=0.30,
        veto_reason="caller_book_stop",
    )
    dec = AssetPolicy().step(_cd1_held_pending_exit_state(), 0.0, ctx, cfg)

    assert dec.action == PolicyAction.SELL
    assert dec.next_state is PositionState.COOLDOWN
    assert dec.detail["state_after"]["cooldown_remaining"] == cfg.asset_stop_cooldown_bars, (
        "CD1: a caller_book stop must cool the STOP cooldown, never normal_cooldown_bars"
    )
    assert dec.detail["last_exit_type"] == ExitType.HARD_STOP.value
    # The reason is still published (the runner's write points key on it).
    assert dec.detail["veto_reason"] == "caller_book_stop"


def test_cd1_other_veto_reasons_keep_normal_cooldown_and_label():
    """The complement of the stop case: every other veto reason is byte-identical."""
    cfg = PositionPolicyConfig(
        guard_latency_bars=2,
        min_holding_bars=2,
        normal_cooldown_bars=2,
        asset_stop_cooldown_bars=5,
    )
    for reason in ("cyq", "incumbent", "consolidation", "cooldown", "spring_top_divergence", None):
        ctx = PolicyContext(
            price=10.2,
            request_semantics=RequestSemantics.VETO,
            pre_gate_weight=0.30,
            veto_reason=reason,
        )
        dec = AssetPolicy().step(_cd1_held_pending_exit_state(), 0.0, ctx, cfg)
        assert dec.action == PolicyAction.SELL, reason
        assert dec.detail["state_after"]["cooldown_remaining"] == cfg.normal_cooldown_bars, reason
        assert dec.detail["last_exit_type"] == ExitType.NORMAL.value, reason


# --------------------------------------------------------------------------- #
# (D9b, 2026-11-30) The gate-8 tenure lock's PORTFOLIO-DELEVERAGE exemption is
# recorded on the decision instead of staying silent.
# --------------------------------------------------------------------------- #
# `is_portfolio_deleverage` deliberately lets a trim through the anti-whipsaw
# tenure lock (and gate 7's inertia band). The verdict is unchanged; what was
# missing is any on-decision sign that a lock was OVERRIDDEN -- a reader saw
# `held_bars < min_holding_bars` next to a live SELL and had to know the code to
# explain it.

def _d9b_locked_state(symbol="600900.SH"):
    return AssetState(
        symbol=symbol,
        state=PositionState.HELD_GESTATION,
        held_bars=0,                 # +1 at gate 2 -> 1 < min_holding_bars=2
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )


def test_d9b_deleverage_trim_records_the_tenure_lock_override():
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)

    decision = AssetPolicy().step(
        _d9b_locked_state(), 0.20, PolicyContext(price=10.3, is_portfolio_deleverage=True), cfg
    )

    # DECISION UNCHANGED: a trim of a held position, allowed by the exemption.
    assert decision.action == PolicyAction.SELL
    assert decision.target_weight == pytest.approx(0.20)
    assert decision.detail["is_portfolio_deleverage"] is True
    # ... PLUS the auditable fact: which lock was bypassed and why.
    assert decision.detail["tenure_lock_overridden"] is True
    assert decision.detail["override_reason"] == "portfolio_deleverage"

    # Control: the SAME bar without deleverage is still tenure-locked (no override key).
    blocked = AssetPolicy().step(
        _d9b_locked_state(), 0.20, PolicyContext(price=10.3), cfg
    )
    assert blocked.action == PolicyAction.HOLD_FILTERED
    assert blocked.blocking_reason is BlockingReason.TENURE_LOCKED
    assert "tenure_lock_overridden" not in blocked.detail
    assert "override_reason" not in blocked.detail


def test_d9b_no_override_claim_when_the_lock_would_not_have_blocked():
    """`held_bars >= min_holding_bars`: nothing was overridden, so nothing is claimed."""
    cfg = PositionPolicyConfig(guard_latency_bars=2, min_holding_bars=2)
    state = AssetState(
        symbol="600000.SH",
        state=PositionState.HELD_ACTIVE,
        held_bars=5,
        entry_price=10.0,
        peak_price=10.5,
        current_weight=0.30,
    )

    decision = AssetPolicy().step(
        state, 0.20, PolicyContext(price=10.3, is_portfolio_deleverage=True), cfg
    )
    assert decision.action == PolicyAction.SELL
    assert decision.detail["is_portfolio_deleverage"] is True
    assert "tenure_lock_overridden" not in decision.detail
    assert "override_reason" not in decision.detail
