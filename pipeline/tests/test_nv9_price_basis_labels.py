"""Offline unit tests for NV9 explicit `price_basis` and `nav_price_basis` labels."""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import check_live_portfolio_health as clph  # noqa: E402
from scripts import run_live_strategy as rls  # noqa: E402


def _run_stage2_synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, allow_intraday: bool) -> dict:
    monkeypatch.delenv("LIVETRADING_PREFER_INSTANCE_STATE", raising=False)
    out_dir = tmp_path / ("intraday" if allow_intraday else "close")
    out_dir.mkdir(parents=True, exist_ok=True)
    univ_file = out_dir / "univ.txt"
    univ_file.write_text("600519.SH\n601398.SH\n", encoding="utf-8")
    holdings_file = out_dir / "holdings.json"
    holdings_file.write_text("{}", encoding="utf-8")

    cli = [
        "--strategy", "equal_weight",
        "--universe-file", str(univ_file),
        "--data-provider", "synthetic",
        "--as-of-date", "2026-11-06",
        "--portfolio-value", "200000",
        "--current-holdings-file", str(holdings_file),
        "--output-dir", str(out_dir),
        "--no-cache",
        "--no-strict-market-clock",
        "--no-strict-freshness",
        "--allow-stale-prices",
    ]
    if allow_intraday:
        cli.append("--allow-intraday")
        orig_resolve = rls.resolve_live_clock_context

        def _intraday_clock(*a, **kw):
            ctx = orig_resolve(*a, **kw)
            return dataclasses.replace(ctx, window_gate="intraday_allowed")

        monkeypatch.setattr(rls, "resolve_live_clock_context", _intraday_clock)

    rls.main(cli)
    return json.loads((out_dir / "live_trading_ticket.json").read_text(encoding="utf-8"))


def test_stage2_default_post_close_emits_official_close_zero_sizing_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket_close = _run_stage2_synthetic(tmp_path, monkeypatch, allow_intraday=False)
    ticket_intraday = _run_stage2_synthetic(tmp_path, monkeypatch, allow_intraday=True)

    assert ticket_close["price_basis"] == "official_close"
    assert ticket_intraday["price_basis"] == "provisional_intraday"
    assert ticket_close["price_basis"] != ticket_intraday["price_basis"]

    assert len(ticket_close["orders"]) == len(ticket_intraday["orders"])
    for r_close, r_intra in zip(ticket_close["orders"], ticket_intraday["orders"]):
        assert r_close["symbol"] == r_intra["symbol"]
        assert r_close["price_basis"] == "official_close"
        assert r_close["detail_reason"]["price_basis"] == "official_close"
        assert r_intra["price_basis"] == "provisional_intraday"
        assert r_intra["detail_reason"]["price_basis"] == "provisional_intraday"

        # Zero drift on price, target_weight, target_shares, delta_shares, trade_value
        assert r_close["price"] == r_intra["price"]
        assert r_close["target_weight"] == r_intra["target_weight"]
        assert r_close["target_shares"] == r_intra["target_shares"]
        assert r_close["delta_shares"] == r_intra["delta_shares"]
        assert r_close["trade_value"] == r_intra["trade_value"]


def test_stage1_generate_reports_records_nav_price_basis_without_math_change(tmp_path: Path) -> None:
    dd_info = {
        "current_nav": 195_000.0,
        "peak_nav": 200_000.0,
        "drawdown_pct": -0.025,
        "tier": "NORMAL",
        "tier_label": "NORMAL",
        "linear_equity_scale": 1.0,
        "tier1_counter": 0,
        "tier1_max": 15,
        "freeze_remaining_bars": 0,
        "max_exposure": 1.0,
        "recovery_10d_pct": 0.01,
        "tier_status": "MEASURED",
    }
    macro_info = {
        "breadth": 0.65,
        "thrust": 0.70,
        "macro_bull": True,
        "breadth_pct": 0.65,
        "thrust_pct": 0.70,
        "breadth_passed": True,
        "thrust_passed": True,
        "breadth_active": True,
        "thrust_active": True,
        "target_exposure": 0.80,
        "top_momentum": [],
    }
    vol_info = {
        "realized_vol_21d": 0.14,
        "vol_21d": 0.14,
        "vol_target": 0.12,
        "vol_elevated": False,
        "target_vol": 0.12,
        "vol_scalar": 0.857,
        "vol_scaling_factor": 0.857,
        "scale_factor": 0.857,
    }
    strategy_info = {"strategy_key": "chan_four_state_blend", "strategy_version": "1.8.0", "base_version": "2.7.0"}

    def _run_stage1(sub: str, window_gate: str, allow_intraday: bool) -> dict:
        out_dir = tmp_path / sub
        clock_ctx = SimpleNamespace(
            allow_intraday=allow_intraday,
            window_gate=window_gate,
            stamp_fields=lambda: {
                "allow_intraday": allow_intraday,
                "run_window_gate": window_gate,
                "as_of": "2026-11-06",
            },
        )
        json_path, _ = clph.generate_reports(
            output_dir=str(out_dir),
            as_of_date="2026-11-06",
            gate_code="ALL_CLEAR",
            gate_headline="All clear",
            dd_info=dd_info,
            macro_info=macro_info,
            vol_info=vol_info,
            intraday_5m_info=None,
            actions=[],
            strategy_info=strategy_info,
            clock_ctx=clock_ctx,
        )
        return json.loads(Path(json_path).read_text(encoding="utf-8"))

    # Default Stage-1 post-close run has allow_intraday=True by default but window_gate="in_window" -> must be "official_close"
    rep_close = _run_stage1("s1_close", window_gate="in_window", allow_intraday=True)
    rep_intra = _run_stage1("s1_intra", window_gate="intraday_allowed", allow_intraday=True)

    assert rep_close["nav_price_basis"] == "official_close"
    assert rep_intra["nav_price_basis"] == "provisional_intraday"
    assert rep_close["nav_price_basis"] != rep_intra["nav_price_basis"]

    # NAV & drawdown math unchanged
    assert rep_close["portfolio_health"] == rep_intra["portfolio_health"] == dd_info
