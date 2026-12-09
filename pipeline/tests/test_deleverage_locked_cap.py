"""D9c: a portfolio-deleverage trim on a TENURE-LOCKED position is bounded (opt-in).

WHY THIS FILE EXISTS
--------------------
The 2026-11-30/145159 live ticket trimmed `300394.SZ` 200 -> 100 shares in one round
while the position was `HELD_GESTATION`, `held_bars=1` and `holding_lock.locked=true`
(min_holding_bars=2), i.e. still inside the tenure lock. D9b only ANNOTATED that
override (`holding_lock.overridden=true`); it did not bound HOW MUCH a single round may
cut. `--deleverage-locked-max-cut FLOAT` (DEFAULT `None` = OFF) caps a locked position's
single-round deleverage cut at `FLOAT * current_weight`; the excess is NOT sold (shares
are kept) and is disclosed in `detail_reason.deleverage_locked_cap`. The deferred equity
lowers the cash/BIL target automatically (the cash proxy is reconciled from the delivered
equity trades), so the delivered book still sums to 1.

WHAT IS PINNED HERE
-------------------
1. DEFAULT OFF is inert: no `deleverage_locked_cap` key, and the `--deleverage-locked-max-cut`
   + `LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP=1` ticket is byte-identical to the plain
   default run.
2. The cap arithmetic matches the 300394 equivalent: a -5.70pp request on a 16.28% position
   with `max_cut=0.25` applies only 25% x 16.28% = 4.07pp and defers 1.63pp.
3. NON-locked positions are unaffected (full trim allowed).
4. A full exit (target <= 0) is NEVER capped, and the vol-ceiling FORCE-EXIT row-pass still
   flattens a locked position to zero.
5. The env kill-switch overrides the CLI flag.
6. The deferred equity is reflected in the cash leg and the delivered weights still sum to 1.
7. DISCRIMINATING PROBE: the default 300394.SZ row sells 100 shares (-100); with
   `--deleverage-locked-max-cut 0.25` it sells fewer (< 100) and `deferred_weight > 0`,
   while the default row carries NO `deleverage_locked_cap` key at all.

100% offline: synthetic provider, hand-written `account_state`, writes only under
`tmp_path` (same harness as `test_live_path_hardening.py::test_live_linear_equity_scale_...`).
"""

import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import pytest

from scripts.run_live_strategy import (
    apply_deleverage_locked_cap,
    apply_vol_ceiling_force_exits,
    resolve_deleverage_locked_max_cut,
)

_AS_OF = "2024-05-10"
_SYM = "300394.SZ"
_CASH = "BIL"
_KILL = "LIVETRADING_DISABLE_DELEVERAGE_LOCKED_CAP"


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #
def _write_universe(tmp_path, symbols):
    path = str(tmp_path / "universe.txt")
    with open(path, "w") as f:
        f.write("\n".join(symbols) + "\n")
    return path


def _write_json(tmp_path, name, payload):
    path = str(tmp_path / name)
    with open(path, "w") as f:
        json.dump(payload, f)
    return path


def _live_args(tmp_path, universe_file, state_file, extra=None, portfolio_value="100000", out_dir=None):
    out = str(out_dir if out_dir is not None else tmp_path)
    os.makedirs(out, exist_ok=True)
    # (2026-12-08) The peak-window start is resolved from the run archive and the run
    # refuses to ticket without it. Declare the book FLAT on an old session
    # (`account_state.json` only -- a `post_holdings.json` would also move
    # `holding_bars`): the batch visibly starts at `as_of`. The resolver's own contract,
    # including both fail-closed cases, is pinned in
    # `test_live_peak_window_batch_start.py`.
    _base = os.path.basename(os.path.abspath(out))
    _is_date_dir = len(_base) == 10 and _base[4] == "-" and _base[7] == "-"
    _seed_dir = os.path.join(
        os.path.dirname(os.path.abspath(out)) if _is_date_dir else os.path.abspath(out),
        "2000-01-03",
    )
    os.makedirs(_seed_dir, exist_ok=True)
    with open(os.path.join(_seed_dir, "account_state.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of_date": "2000-01-03", "holdings": {}}, f)
    cmd = [
        "--strategy", "equal_weight",
        "--universe-file", universe_file,
        "--account-state-file", state_file,
        "--output-dir", out,
        "--as-of-date", _AS_OF,
        "--start-date", "2024-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", portfolio_value,
        "--no-cache",
    ]
    if extra:
        cmd.extend(extra)
    return cmd


@pytest.fixture
def patched_weights():
    """Deterministic EqualWeight target (same idea as `test_live_path_hardening`)."""
    from unittest.mock import patch

    from common.allocation_templates import EqualWeightAllocation

    orig_gen = EqualWeightAllocation.generate_weights
    state = {"weights": {}, "active": False}

    def mock_gen(self, universe, params=None):
        df = orig_gen(self, universe, params)
        if not state["active"]:
            return df
        for sym, w in state["weights"].items():
            if sym in df.columns:
                df[sym] = w
        return df

    def setter(weights):
        state["weights"] = dict(weights)
        state["active"] = True

    with patch.object(EqualWeightAllocation, "generate_weights", mock_gen):
        yield setter


@pytest.fixture(autouse=True)
def _synthetic_operator_cost_basis(monkeypatch):
    """(2026-12-08, `BASE_VERSION 3.0.0`) supply the mandatory stop anchor for held symbols.

    `main()` now REFUSES to issue a ticket when a HELD symbol has no operator weighted cost
    (`OperatorCostBasisRequiredError`), because the engine derives its stop anchor from
    `params["entry_cost_basis"]`. The fixtures here hold lots with no cost map. Rather than
    relaxing the gate, this harness supplies a SYNTHETIC basis equal to each held symbol's
    LAST CLOSE -- exactly the anchor the pre-3.0.0 reference-price path used -- so the
    behaviour under test (the deleverage cap) is unchanged. The gate itself is pinned in
    `pipeline/tests/test_live_cost_basis_injection.py`.
    """
    import scripts.run_live_strategy as _rls

    def _fill(held, cost_basis, *, last_prices=None, portfolio_value=None):
        for symbol in list(held or {}):
            if symbol in (cost_basis or {}):
                continue
            price = (last_prices or {}).get(symbol)
            if price:
                cost_basis[symbol] = float(price)

    monkeypatch.setattr(_rls, "assert_operator_cost_basis_covers_held_book", _fill)


def _account_state(held_bars_by_symbol):
    """A linear-damped deleverage state: `linear_equity_scale < 1` sets the deleverage flag."""
    return {        "linear_equity_scale": 0.65,
        # held_bars=0 + the gate-2 daily bump == 1 bar held, i.e. genuinely inside the lock
        # (min_holding_bars=2). held_bars=40 is already past it (non-locked control).
        "holding_bars": dict(held_bars_by_symbol),
        "lifecycle_states": {
            sym: {
                "symbol": sym,
                "state": "HELD_GESTATION" if bars < 2 else "HELD_ACTIVE",
                "held_bars": bars,
                "current_weight": 0.1628,
                "broker_weight": 0.1628,
                "entry_price": 10.0,
                "peak_price": 10.0,
            }
            for sym, bars in held_bars_by_symbol.items()
        },
    }


def _run(tmp_path, patched_weights, *, extra=(), held_bars=None, portfolio_value="100000",
         holdings=None, tag="run"):
    """One REAL `main()`; returns the on-disk ticket JSON (dict)."""
    from scripts.run_live_strategy import main as live_main

    out_dir = str(tmp_path / tag)
    os.makedirs(out_dir, exist_ok=True)
    symbols = [_SYM, _CASH]
    universe_file = _write_universe(tmp_path, symbols)
    holdings = dict(holdings if holdings is not None else {_SYM: 0.1628, _CASH: 0.8372})
    holdings_file = _write_json(tmp_path, "holdings.json", holdings)
    held_bars = held_bars if held_bars is not None else {_SYM: 0}
    state_file = _write_json(tmp_path, "account_state.json", _account_state(held_bars))
    patched_weights({_SYM: 0.1628, _CASH: 0.8372})

    live_main(
        _live_args(
            tmp_path,
            universe_file,
            state_file,
            extra=list(extra) + ["--current-holdings-file", holdings_file, "--min-holding-bars", "2"],
            portfolio_value=portfolio_value,
            out_dir=out_dir,
        )
    )
    with open(os.path.join(out_dir, "live_trading_ticket.json"), "r", encoding="utf-8") as f:
        return json.load(f)


def _rows(ticket):
    rows = ticket["orders"] if isinstance(ticket, dict) else ticket
    return {r["symbol"]: r for r in rows}


def _canon(ticket):
    return json.dumps(ticket, ensure_ascii=False, sort_keys=True)


# --------------------------------------------------------------------------- #
# 1. DEFAULT OFF: inert, no key, kill-switch == default
# --------------------------------------------------------------------------- #
def test_default_off_adds_no_key_and_kill_switch_is_byte_identical(tmp_path, patched_weights, monkeypatch):
    monkeypatch.delenv(_KILL, raising=False)
    default = _run(tmp_path, patched_weights, tag="default")
    assert "deleverage_locked_cap" not in _canon(default)

    # The CLI flag under the env kill-switch must reproduce the default ticket byte for byte.
    monkeypatch.setenv(_KILL, "1")
    killed = _run(
        tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="killed"
    )
    monkeypatch.delenv(_KILL, raising=False)
    assert _canon(killed) == _canon(default)
    assert "deleverage_locked_cap" not in _canon(killed)
    # And the resolver itself: OFF / <= 0 / non-finite / kill-switched all mean None.
    assert resolve_deleverage_locked_max_cut(None) is None
    assert resolve_deleverage_locked_max_cut(0.0) is None
    assert resolve_deleverage_locked_max_cut(-1.0) is None
    monkeypatch.setenv(_KILL, "1")
    assert resolve_deleverage_locked_max_cut(0.25) is None
    monkeypatch.delenv(_KILL, raising=False)


# --------------------------------------------------------------------------- #
# 2. Cap arithmetic (the 300394 equivalent) + integration wiring
# --------------------------------------------------------------------------- #
def test_cap_arithmetic_matches_300394_equivalent():
    """-5.70pp requested on a 16.28% position, max_cut 0.25 -> 4.07pp applied, 1.63pp deferred."""
    applied_tgt, block = apply_deleverage_locked_cap(
        0.1628, 0.1058,
        max_cut=0.25,
        is_tenure_locked=True,
        action="SELL",
        is_portfolio_deleverage=True,
    )
    assert applied_tgt == pytest.approx(0.1221)
    assert block is not None
    assert block["max_cut"] == pytest.approx(0.25)
    assert block["requested_delta_weight"] == pytest.approx(-0.057)
    assert block["applied_delta_weight"] == pytest.approx(-0.0407)
    assert block["deferred_weight"] == pytest.approx(0.0163)
    # The identity the reader relies on: |applied| + deferred == |requested|.
    assert abs(block["applied_delta_weight"]) + block["deferred_weight"] == pytest.approx(
        abs(block["requested_delta_weight"])
    )


def test_flag_caps_locked_trim_and_records_deferral(tmp_path, patched_weights, monkeypatch):
    monkeypatch.delenv(_KILL, raising=False)
    default = _rows(_run(tmp_path, patched_weights, tag="default"))
    capped = _rows(
        _run(tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="cap")
    )
    assert default[_SYM]["detail_reason"].get("deleverage_locked_cap") is None
    block = capped[_SYM]["detail_reason"]["deleverage_locked_cap"]
    assert block is not None
    assert block["max_cut"] == pytest.approx(0.25)
    assert block["deferred_weight"] > 0
    assert capped[_SYM]["detail_reason"]["holding_lock"]["locked"] is True
    # The existing D9b annotation is preserved untouched.
    assert capped[_SYM]["detail_reason"]["holding_lock"]["overridden"] is True
    assert capped[_SYM]["detail_reason"]["holding_lock"]["override_reason"] == "portfolio_deleverage"
    # High #6: sub-lot capped trim (0 lots) downgrades phantom SELL -> HOLD_FILTERED.
    assert capped[_SYM]["action"] == "HOLD_FILTERED"
    assert capped[_SYM]["shares"] == 0
    assert capped[_SYM]["blocking_reason"] == "TENURE_LOCKED"
    assert block["applied_delta_weight"] == pytest.approx(0.0)
    assert block["lot_floored_to_zero"] is True
    assert not any(r["action"] == "SELL" and r["shares"] == 0 for r in capped.values())
    # The trimmed weight is the cap-space target, and it sits ABOVE the full-cut target.
    assert capped[_SYM]["target_weight"] == pytest.approx(default[_SYM]["current_weight"] - abs(block["applied_delta_weight"]), abs=1e-6)
    assert capped[_SYM]["target_weight"] > default[_SYM]["target_weight"]


# --------------------------------------------------------------------------- #
# 3. NON-locked positions are not capped
# --------------------------------------------------------------------------- #
def test_non_locked_position_is_not_capped():
    applied_tgt, block = apply_deleverage_locked_cap(
        0.1628, 0.1058,
        max_cut=0.25,
        is_tenure_locked=False,
        action="SELL",
        is_portfolio_deleverage=True,
    )
    assert block is None
    assert applied_tgt == pytest.approx(0.1058)


def test_non_locked_integration_full_trim(tmp_path, patched_weights, monkeypatch):
    """Same max_cut: the locked 300394 is bounded, the non-locked 600900.SH is fully trimmed."""
    monkeypatch.delenv(_KILL, raising=False)
    both = {_SYM: 0.1628, "600900.SH": 0.1628, _CASH: 0.6744}
    common = dict(
        holdings=both,
        held_bars={_SYM: 0, "600900.SH": 40},
        portfolio_value="200000",
    )
    default = _rows(_run(tmp_path, patched_weights, tag="def", **common))
    capped = _rows(
        _run(tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="cap", **common)
    )
    # Locked name: bounded (fewer shares sold under the cap).
    assert abs(capped[_SYM]["delta_shares"]) < abs(default[_SYM]["delta_shares"])
    assert capped[_SYM]["detail_reason"]["deleverage_locked_cap"]["deferred_weight"] > 0
    # Non-locked name: identical shares sold, and it NEVER carries the block.
    assert capped["600900.SH"]["delta_shares"] == default["600900.SH"]["delta_shares"]
    assert "deleverage_locked_cap" not in capped["600900.SH"]["detail_reason"]


# --------------------------------------------------------------------------- #
# 4. Full exits / force_exits are never capped
# --------------------------------------------------------------------------- #
def test_full_exit_is_not_capped():
    applied_tgt, block = apply_deleverage_locked_cap(
        0.1628, 0.0,
        max_cut=0.25,
        is_tenure_locked=True,
        action="SELL",
        is_portfolio_deleverage=True,
    )
    assert block is None
    assert applied_tgt == pytest.approx(0.0)


def test_vol_ceiling_force_exit_still_flattens_locked_position():
    row = {
        "symbol": _SYM,
        "action": "SELL",
        "price": 88.72,
        "current_weight": 0.1628,
        "target_weight": 0.1221,
        "current_shares": 183,
        "target_shares": 183,
        "delta_shares": 0,
        "holding_bars": 1,  # locked
        "price_stale": False,
        "detail_reason": {
            "lifecycle_state": {"state": "PENDING_EXIT"},
            "holding_lock": {"locked": True, "overridden": True, "override_reason": "portfolio_deleverage"},
            "deleverage_locked_cap": {"max_cut": 0.25, "deferred_weight": 0.0163},
        },
    }
    report = apply_vol_ceiling_force_exits(
        [row],
        capped_equity_sum=0.10,
        binding=True,
        portfolio_value=100000.0,
        cash_proxy=_CASH,
        default_market="china",
    )
    assert report["applied"] is True
    assert row["delta_shares"] == -183
    assert row["target_shares"] == 0
    # The force-exit row-pass is a DIFFERENT path; the cap never constrains it.
    assert row["detail_reason"]["vol_ceiling_force_exit"]["shares"] == 183
    # Med #6: deferred locked equity is recorded on the vol-ceiling report when > 0.
    assert report["deleverage_locked_deferred_equity_sum"] == pytest.approx(0.0163)


# --------------------------------------------------------------------------- #
# 5. env kill-switch overrides the CLI (explicit)
# --------------------------------------------------------------------------- #
def test_env_kill_switch_overrides_cli(tmp_path, patched_weights, monkeypatch):
    monkeypatch.setenv(_KILL, "1")
    default = _rows(_run(tmp_path, patched_weights, tag="default"))
    killed = _rows(
        _run(tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="killed")
    )
    monkeypatch.delenv(_KILL, raising=False)
    assert killed[_SYM]["delta_shares"] == default[_SYM]["delta_shares"]
    assert "deleverage_locked_cap" not in killed[_SYM]["detail_reason"]


# --------------------------------------------------------------------------- #
# 6. Deferred equity is reflected in the cash leg; delivered weights sum to 1
# --------------------------------------------------------------------------- #
def test_deferred_equity_reflected_in_cash_leg(tmp_path, patched_weights, monkeypatch):
    monkeypatch.delenv(_KILL, raising=False)
    default = _rows(_run(tmp_path, patched_weights, tag="default"))
    capped = _rows(
        _run(tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="cap")
    )
    # Less equity was sold under the cap -> less cash to sweep -> lower BIL target.
    assert capped[_CASH]["target_weight"] < default[_CASH]["target_weight"]
    # Deferred equity (the shares kept) equals the cash the full run would have raised.
    deferred_weight = capped[_SYM]["detail_reason"]["deleverage_locked_cap"]["deferred_weight"]
    assert deferred_weight > 0
    # Delivered weights stay self-consistent: equity (effective) + cash (effective) == 1.
    total_effective = sum(
        float(r["target_weight_effective"]) for r in capped.values()
    )
    assert total_effective == pytest.approx(1.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# 7. DISCRIMINATING PROBE
# --------------------------------------------------------------------------- #
def test_probe_default_minus_100_flag_sells_less(tmp_path, patched_weights, monkeypatch):
    monkeypatch.delenv(_KILL, raising=False)
    default = _rows(_run(tmp_path, patched_weights, tag="default"))
    capped = _rows(
        _run(tmp_path, patched_weights, extra=["--deleverage-locked-max-cut", "0.25"], tag="cap")
    )
    # Default arm: the full -5.70pp trim ceil-rounds to one whole lot -> exactly -100 shares.
    assert default[_SYM]["delta_shares"] == -100
    assert "deleverage_locked_cap" not in default[_SYM]["detail_reason"]
    # Cap arm: the 4.07pp cap is sub-lot for this position, so it floors to 0 (shares KEPT).
    assert abs(capped[_SYM]["delta_shares"]) < 100
    assert capped[_SYM]["delta_shares"] == 0
    assert capped[_SYM]["target_shares"] == capped[_SYM]["current_shares"]
    assert capped[_SYM]["detail_reason"]["deleverage_locked_cap"]["deferred_weight"] > 0


# --------------------------------------------------------------------------- #
# 8. Multi-lot real SELL (>= 100 shares) & Non-China market gating
# --------------------------------------------------------------------------- #
def test_higher_nav_multi_lot_capped_trim_stays_sell_with_100_shares(
    tmp_path, patched_weights, monkeypatch
):
    """When NAV is large enough that `lot_sell_shares >= 100` (e.g. 400k RMB -> ~183 raw
    capped shares -> 100 shares sold), `action` stays `'SELL'`, `shares == 100`, and
    `lot_floored_to_zero` is NOT set.
    """
    monkeypatch.delenv(_KILL, raising=False)
    capped = _rows(
        _run(
            tmp_path,
            patched_weights,
            extra=["--deleverage-locked-max-cut", "0.25"],
            portfolio_value="400000",
            tag="cap_400k",
        )
    )
    row = capped[_SYM]
    block = row["detail_reason"]["deleverage_locked_cap"]
    assert row["action"] == "SELL"
    assert row["shares"] == 100
    assert row["delta_shares"] == -100
    assert not block.get("lot_floored_to_zero")
    assert block["applied_delta_weight"] < 0.0


def test_non_china_symbols_are_not_capped_and_holding_lock_overridden_not_set(
    tmp_path, patched_weights, monkeypatch
):
    """Med #6: `--deleverage-locked-max-cut` and `holding_lock.overridden` are scoped
    to China T+1 / minimum-holding markets (`asset_market == 'china'`); US (`AAPL`) and
    HK (`00700.HK`) symbols are not capped and do not set `holding_lock.overridden`.
    """
    from scripts.run_live_strategy import main as live_main

    monkeypatch.delenv(_KILL, raising=False)
    for non_cn in ("AAPL", "00700.HK"):
        sub_dir = tmp_path / non_cn.replace(".", "_")
        sub_dir.mkdir(parents=True, exist_ok=True)
        univ_file = _write_universe(sub_dir, [non_cn, _CASH])
        holdings_file = _write_json(sub_dir, "holdings.json", {non_cn: 0.1628, _CASH: 0.8372})
        state_file = _write_json(sub_dir, "account_state.json", _account_state({non_cn: 0}))
        patched_weights({non_cn: 0.1628, _CASH: 0.8372})

        out_def = sub_dir / "def"
        out_cap = sub_dir / "cap"
        live_main(
            _live_args(
                sub_dir,
                univ_file,
                state_file,
                extra=["--current-holdings-file", holdings_file, "--min-holding-bars", "2"],
                portfolio_value="200000",
                out_dir=out_def,
            )
        )
        # Re-write state_file before second run since `live_main` updates it in place.
        state_file = _write_json(sub_dir, "account_state.json", _account_state({non_cn: 0}))
        live_main(
            _live_args(
                sub_dir,
                univ_file,
                state_file,
                extra=[
                    "--current-holdings-file",
                    holdings_file,
                    "--min-holding-bars",
                    "2",
                    "--deleverage-locked-max-cut",
                    "0.25",
                ],
                portfolio_value="200000",
                out_dir=out_cap,
            )
        )
        with open(out_def / "live_trading_ticket.json", encoding="utf-8") as f:
            rows_def = _rows(json.load(f))
        with open(out_cap / "live_trading_ticket.json", encoding="utf-8") as f:
            rows_cap = _rows(json.load(f))

        assert "deleverage_locked_cap" not in rows_cap[non_cn]["detail_reason"]
        assert "overridden" not in rows_cap[non_cn]["detail_reason"]["holding_lock"]
        assert rows_cap[non_cn]["delta_shares"] == rows_def[non_cn]["delta_shares"]
