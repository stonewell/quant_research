"""Offline unit tests for OG2 dynamic sigma_20 limit-order buffer in `scripts/run_live_strategy.py`."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

@pytest.fixture(autouse=True)
def _synthetic_operator_cost_basis(monkeypatch):
    """(2026-12-08, `BASE_VERSION 3.0.0`) supply the mandatory stop anchor for held symbols.

    `main()` now REFUSES to issue a ticket when a HELD symbol has no operator weighted cost
    (`OperatorCostBasisRequiredError`), because the engine derives its stop anchor from
    `params["entry_cost_basis"]`. This module's fixtures carry lots but no cost map. Rather
    than relaxing the gate, this harness supplies a SYNTHETIC basis equal to each held
    symbol's LAST CLOSE -- the anchor the pre-3.0.0 reference-price path used -- so the
    behaviour these tests pin is unchanged. The gate itself (refusal, named symbols, empty
    book no-op) is pinned in `pipeline/tests/test_live_cost_basis_injection.py`.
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



REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import run_live_strategy as rls  # noqa: E402
from scripts.run_live_strategy import (  # noqa: E402
    compute_symbol_sigma_20,
    parse_args,
    resolve_dynamic_limit_buffer,
)


def _make_ohlcv_from_returns(
    end_date: str,
    returns: np.ndarray,
    *,
    last_close: float = 100.0,
    extra_future_bar: bool = False,
) -> pd.DataFrame:
    """Build deterministic OHLCV ending on `end_date` (optionally with 1 future bar)."""
    n_bars = len(returns) + 1
    dates = pd.bdate_range(end=end_date, periods=n_bars)
    if extra_future_bar:
        next_dt = pd.bdate_range(start=dates[-1], periods=2)[1]
        dates = dates.append(pd.DatetimeIndex([next_dt]))

    closes = np.empty(n_bars, dtype=float)
    closes[0] = 100.0
    for i, r in enumerate(returns):
        closes[i + 1] = closes[i] * (1.0 + float(r))
    # Rescale so close at `end_date` equals `last_close`
    closes = closes * (last_close / closes[-1])

    if extra_future_bar:
        # Inject an extreme future bar (+10%) that MUST be ignored when as_of_date == end_date
        closes = np.append(closes, closes[-1] * 1.10)

    return pd.DataFrame(
        {
            "Open": closes,
            "High": closes * 1.005,
            "Low": closes * 0.995,
            "Close": closes,
            "Volume": np.full(len(closes), 1_000_000.0),
        },
        index=dates,
    )


class TestOG2Helpers:
    """Pure helper unit tests for `compute_symbol_sigma_20` and `resolve_dynamic_limit_buffer`."""

    def test_cli_defaults_and_opt_in_parsing(self) -> None:
        args_default = parse_args([])
        assert args_default.enable_sigma_limit_buffer is True
        assert args_default.sigma_limit_buffer_k == pytest.approx(0.5)
        assert args_default.sigma_limit_buffer_min == pytest.approx(0.002)
        assert args_default.sigma_limit_buffer_buy_max == pytest.approx(0.010)
        assert args_default.sigma_limit_buffer_max == pytest.approx(0.020)

        args_off = parse_args(["--no-enable-sigma-limit-buffer"])
        assert args_off.enable_sigma_limit_buffer is False

        args_on = parse_args(["--no-enable-sigma-limit-buffer", "--enable-sigma-limit-buffer"])
        assert args_on.enable_sigma_limit_buffer is True

    def test_compute_symbol_sigma_20_no_lookahead_and_insufficient_history(self) -> None:
        # Alternating +/- 2.0% returns -> sample std ~ 0.0205
        rets = np.array([0.02 if i % 2 == 0 else -0.02 for i in range(25)], dtype=float)
        df_clean = _make_ohlcv_from_returns("2026-03-05", rets, extra_future_bar=False)
        df_with_future = _make_ohlcv_from_returns("2026-03-05", rets, extra_future_bar=True)

        sig_clean = compute_symbol_sigma_20(df_clean, as_of_date="2026-03-05")
        sig_future = compute_symbol_sigma_20(df_with_future, as_of_date="2026-03-05")
        assert sig_clean is not None
        assert sig_future is not None
        assert sig_clean == pytest.approx(sig_future, rel=1e-12)
        assert sig_clean > 0.018

        # Fewer than 21 bars (< 20 returns) -> None
        short_df = df_clean.iloc[-20:]
        assert compute_symbol_sigma_20(short_df, as_of_date="2026-03-05") is None
        assert compute_symbol_sigma_20(None, as_of_date="2026-03-05") is None

    def test_resolve_dynamic_limit_buffer_off_vs_on_and_clipping(self) -> None:
        # OFF: flat 0.2% BUY / normal SELL, 0.3% stop/halt SELL
        assert resolve_dynamic_limit_buffer("BUY", enable_sigma_limit_buffer=False, sigma_20=0.03) == (
            0.002,
            "default_flat",
        )
        assert resolve_dynamic_limit_buffer("SELL", enable_sigma_limit_buffer=False, sigma_20=0.03) == (
            0.002,
            "default_flat",
        )
        assert resolve_dynamic_limit_buffer(
            "SELL", enable_sigma_limit_buffer=False, sigma_20=0.03, is_stop_or_halt=True
        ) == (0.003, "default_flat")

        # ON: clip(0.5 * sigma_20, 0.002, 0.020)
        buf_mid, src_mid = resolve_dynamic_limit_buffer("BUY", enable_sigma_limit_buffer=True, sigma_20=0.024)
        assert src_mid == "sigma_20"
        assert buf_mid == pytest.approx(0.012, rel=1e-12)

        # Low vol hits 0.2% floor for BUY, 0.3% floor for stop/halt SELL
        assert resolve_dynamic_limit_buffer("BUY", enable_sigma_limit_buffer=True, sigma_20=0.001) == (
            pytest.approx(0.002),
            "sigma_20",
        )
        assert resolve_dynamic_limit_buffer(
            "SELL", enable_sigma_limit_buffer=True, sigma_20=0.001, is_stop_or_halt=True
        ) == (pytest.approx(0.003), "sigma_20")

        # High vol caps asymmetrically: BUY at 1.0% (`buy_buf_max=0.010`), SELL/stop at 2.0% (`buf_max=0.020`)
        assert resolve_dynamic_limit_buffer(
            "BUY", enable_sigma_limit_buffer=True, sigma_20=0.08, buy_buf_max=0.010, buf_max=0.020
        ) == (pytest.approx(0.010), "sigma_20")
        assert resolve_dynamic_limit_buffer(
            "SELL", enable_sigma_limit_buffer=True, sigma_20=0.08, buy_buf_max=0.010, buf_max=0.020
        ) == (pytest.approx(0.020), "sigma_20")
        assert resolve_dynamic_limit_buffer(
            "SELL", enable_sigma_limit_buffer=True, sigma_20=0.08, is_stop_or_halt=True, buy_buf_max=0.010, buf_max=0.020
        ) == (pytest.approx(0.020), "sigma_20")

        # Missing sigma_20 falls back cleanly to default_flat
        assert resolve_dynamic_limit_buffer("BUY", enable_sigma_limit_buffer=True, sigma_20=None) == (
            0.002,
            "default_flat",
        )


class TestOG2EndToEndOrderLimitPrices:
    """Offline end-to-end tests of `scripts/run_live_strategy.py::main` under synthetic OHLCV."""

    @staticmethod
    def _run_synthetic_ticket(
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        as_of_date: str,
        returns: np.ndarray,
        enable_sigma_buffer: bool,
        sigma_k: float = 0.5,
        sigma_min: float = 0.002,
        sigma_max: float = 0.020,
        target_buy_weight: float = 0.20,
        prior_shares: int = 0,
        symbol: str = "600519.SH",
    ) -> dict:
        out_dir = tmp_path / ("on" if enable_sigma_buffer else "off")
        out_dir.mkdir(parents=True, exist_ok=True)
        # (2026-12-08) A held leg needs a current-batch start from the run archive (the run
        # refuses to ticket without it); declare the book FLAT on an old session
        # (`account_state.json` only, so `holding_bars` is untouched). The resolver's own
        # contract is pinned in `test_live_peak_window_batch_start.py`.
        _seed_dir = out_dir / "2000-01-03"
        _seed_dir.mkdir(parents=True, exist_ok=True)
        (_seed_dir / "account_state.json").write_text(
            json.dumps({"as_of_date": "2000-01-03", "holdings": {}}), encoding="utf-8"
        )
        df_sym = _make_ohlcv_from_returns(as_of_date, returns, last_close=100.0)
        # Keep 120 bars by prepending flat history if needed so strategy/indicators never complain
        if len(df_sym) < 120:
            pad_dates = pd.bdate_range(end=df_sym.index[0], periods=121 - len(df_sym))[:-1]
            pad_df = pd.DataFrame(
                {
                    "Open": 100.0,
                    "High": 100.5,
                    "Low": 99.5,
                    "Close": 100.0,
                    "Volume": 1_000_000.0,
                },
                index=pad_dates,
            )
            df_sym = pd.concat([pad_df, df_sym])

        universe = {symbol: df_sym}

        class _StubTemplate:
            version = "1.0.0"

            def generate_weights(self, u, params=None):
                idx = u[symbol].index
                w = pd.DataFrame(np.nan, index=idx, columns=[symbol])
                w.iloc[-1, 0] = target_buy_weight
                return w

        monkeypatch.setattr(rls, "load_live_universe", lambda *a, **kw: (universe, 0))
        monkeypatch.setattr(
            rls,
            "resolve_strategy_definition",
            lambda *a, **kw: (
                {"params": {}, "template_name": "equal_weight"},
                "equal_weight",
                "equal_weight",
                _StubTemplate(),
            ),
        )
        monkeypatch.setattr(rls, "load_symbol_names", lambda *a, **kw: {symbol: "GuizhouMoutai"})

        univ_path = out_dir / "universe.txt"
        univ_path.write_text(f"{symbol}\n", encoding="utf-8")
        holdings_path = out_dir / "holdings.json"
        holdings_path.write_text(
            json.dumps({symbol: prior_shares} if prior_shares > 0 else {}),
            encoding="utf-8",
        )

        cli = [
            "--strategy", "equal_weight",
            "--universe-file", str(univ_path),
            "--data-provider", "synthetic",
            "--as-of-date", as_of_date,
            "--portfolio-value", "200000",
            "--current-holdings-file", str(holdings_path),
            "--output-dir", str(out_dir),
            "--guard-latency-bars", "1",
            "--no-cache",
            "--no-strict-market-clock",
            "--no-strict-freshness",
            "--allow-stale-prices",
        ]
        if enable_sigma_buffer:
            cli.extend([
                "--enable-sigma-limit-buffer",
                "--sigma-limit-buffer-k", str(sigma_k),
                "--sigma-limit-buffer-min", str(sigma_min),
                "--sigma-limit-buffer-buy-max", str(sigma_max),
                "--sigma-limit-buffer-max", str(sigma_max),
            ])
        else:
            cli.append("--no-enable-sigma-limit-buffer")

        rls.main(cli)
        ticket_path = out_dir / "live_trading_ticket.json"
        return json.loads(ticket_path.read_text(encoding="utf-8"))

    def test_default_off_bitwise_identical_and_on_rule10_delta(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # High vol (+/- 3.0% daily returns -> sigma_20 ~ 3.08%, 0.5*sigma_20 ~ 1.54%)
        rets_high_vol = np.array([0.03 if i % 2 == 0 else -0.03 for i in range(25)], dtype=float)

        ticket_off_1 = self._run_synthetic_ticket(
            tmp_path / "r1", monkeypatch, as_of_date="2026-03-05", returns=rets_high_vol, enable_sigma_buffer=False
        )
        ticket_off_2 = self._run_synthetic_ticket(
            tmp_path / "r2", monkeypatch, as_of_date="2026-03-05", returns=rets_high_vol, enable_sigma_buffer=False
        )
        row_off_1 = next(r for r in ticket_off_1["orders"] if r["symbol"] == "600519.SH")
        row_off_2 = next(r for r in ticket_off_2["orders"] if r["symbol"] == "600519.SH")

        # Default OFF is bitwise identical and emits NO limit_buffer_* keys
        assert row_off_1["suggested_limit_price"] == row_off_2["suggested_limit_price"] == 100.20
        assert "limit_buffer_pct" not in row_off_1["detail_reason"]
        assert "limit_buffer_source" not in row_off_1["detail_reason"]

        # Enable OG2: BUY limit scales with 0.5 * sigma_20 (default BUY cap 1.0% -> 101.00 under +/-3% vol)
        ticket_on = self._run_synthetic_ticket(
            tmp_path / "r3", monkeypatch, as_of_date="2026-03-05", returns=rets_high_vol, enable_sigma_buffer=True,
            sigma_max=0.010,
        )
        row_on = next(r for r in ticket_on["orders"] if r["symbol"] == "600519.SH")
        assert row_on["detail_reason"]["limit_buffer_source"] == "sigma_20"
        expected_sig = compute_symbol_sigma_20(
            _make_ohlcv_from_returns("2026-03-05", rets_high_vol, last_close=100.0),
            as_of_date="2026-03-05",
        )
        assert expected_sig is not None
        expected_buf = min(0.010, max(0.002, 0.5 * expected_sig))
        assert row_on["detail_reason"]["limit_buffer_pct"] == pytest.approx(round(expected_buf, 6), rel=1e-9)
        assert row_on["suggested_limit_price"] == pytest.approx(round(100.0 * (1.0 + expected_buf), 2), abs=0.01)
        # Rule 10 discriminating delta vs OFF
        assert row_on["suggested_limit_price"] > row_off_1["suggested_limit_price"]

    def test_option_a_default_on_asymmetric_caps_and_stdout_annotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # +/- 3% daily returns -> sigma_20 ~ 3.08%, 0.5*sigma_20 ~ 1.54% -> BUY capped at 1.0%, SELL capped at 2.0%
        rets_high_vol = np.array([0.03 if i % 2 == 0 else -0.03 for i in range(25)], dtype=float)
        # Run with NO --enable-sigma-limit-buffer flag (Option A default ON)
        out_dir = tmp_path / "default_on_buy"
        out_dir.mkdir(parents=True, exist_ok=True)
        # (2026-12-08) Held leg: declare a FLAT prior session so the current-batch start is
        # resolvable (see `test_live_peak_window_batch_start.py` for the contract).
        (out_dir / "2000-01-03").mkdir(parents=True, exist_ok=True)
        (out_dir / "2000-01-03" / "account_state.json").write_text(
            json.dumps({"as_of_date": "2000-01-03", "holdings": {}}), encoding="utf-8"
        )
        df_sym = _make_ohlcv_from_returns("2026-03-05", rets_high_vol, last_close=100.0)
        pad_dates = pd.bdate_range(end=df_sym.index[0], periods=121 - len(df_sym))[:-1]
        df_sym = pd.concat([
            pd.DataFrame({"Open": 100.0, "High": 100.5, "Low": 99.5, "Close": 100.0, "Volume": 1_000_000.0}, index=pad_dates),
            df_sym,
        ])
        universe = {"600519.SH": df_sym}

        class _StubTemplate:
            version = "1.0.0"
            def generate_weights(self, u, params=None):
                idx = u["600519.SH"].index
                w = pd.DataFrame(np.nan, index=idx, columns=["600519.SH"])
                w.iloc[-1, 0] = 0.20
                return w

        monkeypatch.setattr(rls, "load_live_universe", lambda *a, **kw: (universe, 0))
        monkeypatch.setattr(rls, "resolve_strategy_definition", lambda *a, **kw: ({"params": {}, "template_name": "equal_weight"}, "equal_weight", "equal_weight", _StubTemplate()))
        monkeypatch.setattr(rls, "load_symbol_names", lambda *a, **kw: {"600519.SH": "GuizhouMoutai"})
        univ_path = out_dir / "universe.txt"
        univ_path.write_text("600519.SH\n", encoding="utf-8")
        holdings_path = out_dir / "holdings.json"
        holdings_path.write_text("{}", encoding="utf-8")

        capsys.readouterr()
        rls.main([
            "--strategy", "equal_weight",
            "--universe-file", str(univ_path),
            "--data-provider", "synthetic",
            "--as-of-date", "2026-03-05",
            "--portfolio-value", "200000",
            "--current-holdings-file", str(holdings_path),
            "--output-dir", str(out_dir),
            "--guard-latency-bars", "1",
            "--no-cache",
            "--no-strict-market-clock",
            "--no-strict-freshness",
            "--allow-stale-prices",
        ])
        buy_out = capsys.readouterr().out
        ticket_buy = json.loads((out_dir / "live_trading_ticket.json").read_text(encoding="utf-8"))
        row_buy = next(r for r in ticket_buy["orders"] if r["symbol"] == "600519.SH")
        assert row_buy["detail_reason"]["limit_buffer_pct"] == pytest.approx(0.010, abs=1e-6)
        assert row_buy["suggested_limit_price"] == pytest.approx(101.00, abs=0.01)
        assert ticket_buy["ticket_stdout_parity"]["BUY"]["parity"] is True
        assert "(+1.00% σ20)" in buy_out

        # SELL with default ON -> 0.5 * 3.08% ~ 1.54% (above 1.0% BUY cap, below 2.0% SELL cap)
        out_sell = tmp_path / "default_on_sell"
        out_sell.mkdir(parents=True, exist_ok=True)
        # (2026-12-08) Held leg: declare a FLAT prior session so the current-batch start is
        # resolvable (see `test_live_peak_window_batch_start.py` for the contract).
        (out_sell / "2000-01-03").mkdir(parents=True, exist_ok=True)
        (out_sell / "2000-01-03" / "account_state.json").write_text(
            json.dumps({"as_of_date": "2000-01-03", "holdings": {}}), encoding="utf-8"
        )
        class _StubSellTemplate:
            version = "1.0.0"
            def generate_weights(self, u, params=None):
                idx = u["600519.SH"].index
                w = pd.DataFrame(np.nan, index=idx, columns=["600519.SH"])
                w.iloc[-1, 0] = 0.0
                return w
        monkeypatch.setattr(rls, "resolve_strategy_definition", lambda *a, **kw: ({"params": {}, "template_name": "equal_weight"}, "equal_weight", "equal_weight", _StubSellTemplate()))
        holdings_sell = out_sell / "holdings.json"
        holdings_sell.write_text(json.dumps({"600519.SH": 400}), encoding="utf-8")
        capsys.readouterr()
        rls.main([
            "--strategy", "equal_weight",
            "--universe-file", str(univ_path),
            "--data-provider", "synthetic",
            "--as-of-date", "2026-03-05",
            "--portfolio-value", "200000",
            "--current-holdings-file", str(holdings_sell),
            "--output-dir", str(out_sell),
            "--guard-latency-bars", "1",
            "--no-cache",
            "--no-strict-market-clock",
            "--no-strict-freshness",
            "--allow-stale-prices",
        ])
        sell_out = capsys.readouterr().out
        ticket_sell = json.loads((out_sell / "live_trading_ticket.json").read_text(encoding="utf-8"))
        row_sell = next(r for r in ticket_sell["orders"] if r["symbol"] == "600519.SH")
        assert row_sell["action"] == "SELL"
        assert row_sell["detail_reason"]["limit_buffer_pct"] > 0.010
        assert row_sell["detail_reason"]["limit_buffer_pct"] <= 0.020
        assert ticket_sell["ticket_stdout_parity"]["SELL"]["parity"] is True
        assert "% σ20)" in sell_out

    def test_no_weekend_multiplier_friday_vs_monday(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        rets = np.array([0.025 if i % 2 == 0 else -0.025 for i in range(25)], dtype=float)
        # 2026-03-06 is Friday (executes Monday, delta_days=3); 2026-03-09 is Monday (executes Tuesday, delta_days=1)
        ticket_fri = self._run_synthetic_ticket(
            tmp_path / "fri", monkeypatch, as_of_date="2026-03-06", returns=rets, enable_sigma_buffer=True
        )
        ticket_mon = self._run_synthetic_ticket(
            tmp_path / "mon", monkeypatch, as_of_date="2026-03-09", returns=rets, enable_sigma_buffer=True
        )
        row_fri = next(r for r in ticket_fri["orders"] if r["symbol"] == "600519.SH")
        row_mon = next(r for r in ticket_mon["orders"] if r["symbol"] == "600519.SH")

        # Exact same trailing sigma_20 -> identical buffer & limit price (NO weekend multiplier)
        assert row_fri["detail_reason"]["limit_buffer_pct"] == row_mon["detail_reason"]["limit_buffer_pct"]
        assert row_fri["suggested_limit_price"] == row_mon["suggested_limit_price"]

    def test_board_limit_clamp_buy_and_sell(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # +/- 4% daily returns (below 10% T-day board lock, sigma_20 ~ 4.1%) with k=4.0 -> ~16.4% buffer -> clamped by 10% T+1 board
        rets_extreme = np.array([0.04 if i % 2 == 0 else -0.04 for i in range(25)], dtype=float)
        ticket_buy_clamped = self._run_synthetic_ticket(
            tmp_path / "buy_clamp",
            monkeypatch,
            as_of_date="2026-03-05",
            returns=rets_extreme,
            enable_sigma_buffer=True,
            sigma_k=4.0,
            sigma_max=0.25,
            symbol="600519.SH",
        )
        row_buy = next(r for r in ticket_buy_clamped["orders"] if r["symbol"] == "600519.SH")
        # Main board 600519.SH has 10% limit_up_next = 110.00
        assert row_buy["action"] == "BUY"
        assert row_buy["suggested_limit_price"] == pytest.approx(110.0, abs=0.01)

        # SELL clamp at 10% limit_down_next = 90.00
        ticket_sell_clamped = self._run_synthetic_ticket(
            tmp_path / "sell_clamp",
            monkeypatch,
            as_of_date="2026-03-05",
            returns=rets_extreme,
            enable_sigma_buffer=True,
            sigma_k=4.0,
            sigma_max=0.25,
            target_buy_weight=0.0,
            prior_shares=400,
            symbol="600519.SH",
        )
        row_sell = next(r for r in ticket_sell_clamped["orders"] if r["symbol"] == "600519.SH")
        assert row_sell["action"] == "SELL"
        assert row_sell["suggested_limit_price"] == pytest.approx(90.0, abs=0.01)
