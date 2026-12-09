"""`D7` (2026-11-30) -- `fill_deviation`: reference close vs NEXT-OPEN fill, audit only.

THE INCIDENT UNDER TEST. The 2026-11-30 ticket priced `300394.SZ` at 160.52 (the 11-27 close)
and the order went off at 148.25 at the next open (-7.64%), while
`vol_overlay_delivery_ok` / `vol_overlay_lifecycle_ok` were both `true` and nothing on the
ticket mentioned an overnight gap. Every equity number was computed from REFERENCE-PRICE
weights, so the whole risk chain silently assumed "close == fill".

What is pinned here:

* B2 -- the severity bracket is a FRACTION OF THE BOARD LIMIT, not a flat 10%: `-0.0764` is a
  WARN on a ChiNext/STAR 20% board and a HIGH on a main-board 10% board. Both directions are
  asserted separately so deleting the board logic cannot pass;
* a small gap (+0.5%) writes NO row and `exceeded=false` (INFO rows are never emitted);
* an IMPOSSIBLE gap (+15% on a 10% board) is `ERROR` and degrades the two delivery verdicts to
  `None` (= not judgeable), never a stale `true`;
* an unavailable next open is `{"checked": false, "reason": "next_open_unavailable"}` and the
  delivery verdicts keep their original values -- missing data is not evidence;
* end-to-end on a synthetic round with one real SELL: injecting MEASURED next opens leaves the
  ticket byte-identical except for `fill_deviation` itself (no order field, weight, share
  count or timestamp moves).

100% offline: hand-written rows for the helpers, `--data-provider synthetic --no-cache` for the
end-to-end round, frozen market clock (no `freezegun`), every write into pytest's `tmp_path`.
"""

import contextlib
import datetime as dt
import io
import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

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



import common.cli_utils as cli_utils
from scripts.run_live_strategy import (
    DEFAULT_PRICE_LIMIT_PCT,
    FILL_DEVIATION_INFO_RATIO,
    GROWTH_BOARD_PRICE_LIMIT_PCT,
    classify_fill_deviation_severity,
    classify_price_limit_pct,
    degrade_vol_overlay_verdicts_on_fill_error,
    evaluate_fill_deviation,
    fill_deviation_has_error,
    format_fill_deviation_lines,
    resolve_next_open_prices,
)

_UTC = dt.timezone.utc
#: Beijing 15:30 on 2026-10-23 -> published close + 30min grace, as_of = 2026-10-23.
_BEIJING_1530 = dt.datetime(2026, 10, 23, 7, 30, tzinfo=_UTC)


def _freeze(monkeypatch, instant):
    """Freeze every live script's clock at `instant` (one wall-clock read in production)."""
    real_market_now = cli_utils.market_now

    def _frozen(market, now=None, holidays=None, publication_grace_minutes=None):
        return real_market_now(
            market,
            now=now if now is not None else instant,
            holidays=holidays,
            publication_grace_minutes=publication_grace_minutes,
        )

    monkeypatch.setattr(cli_utils, "market_now", _frozen)


def _sell_row(symbol="300394.SZ", price=160.52, shares=100):
    """One hand-written order row, the shape `main()` puts into the ticket's `orders`."""
    return {
        "symbol": symbol,
        "action": "SELL",
        "shares": shares,
        "price": price,
        "target_weight": 0.0,
        "current_weight": 0.15,
    }


# --------------------------------------------------------------------------- #
# B2 -- the board limit decides the severity (never a flat 10%)
# --------------------------------------------------------------------------- #
def test_chinext_gap_is_warn_under_the_20pct_board():
    """300394.SZ (-7.64%) on ChiNext: 38.2% of the 20% band -> WARN."""
    block = evaluate_fill_deviation(
        [_sell_row()],
        as_of="2026-11-27",
        next_open_by_symbol={"300394.SZ": 148.25},
    )
    assert block["checked"] is True
    assert block["exceeded"] is True
    assert block["proxy"] == "next_open"
    assert block["as_of"] == "2026-11-27"
    assert len(block["rows"]) == 1
    row = block["rows"][0]
    assert row["symbol"] == "300394.SZ"
    assert row["reference_price"] == pytest.approx(160.52)
    assert row["next_open"] == pytest.approx(148.25)
    assert row["deviation_pct"] == pytest.approx(-0.0764)
    assert row["limit_pct"] == pytest.approx(0.20)
    assert row["severity"] == "WARN"


def test_the_same_gap_is_high_under_the_main_board_10pct():
    """Same -7.64% on a 10% board: 76.4% of the band -> HIGH.

    This is the guard against "delete the board logic and use a flat 10%": with the 20% band
    the row above is WARN, and it can only become HIGH if `limit_pct_fn` really moved.
    """
    block = evaluate_fill_deviation(
        [_sell_row(symbol="600000.SH", price=160.52)],
        as_of="2026-11-27",
        next_open_by_symbol={"600000.SH": 148.25},
        limit_pct_fn=lambda _sym: DEFAULT_PRICE_LIMIT_PCT,
    )
    assert len(block["rows"]) == 1
    row = block["rows"][0]
    assert row["limit_pct"] == pytest.approx(0.10)
    assert row["deviation_pct"] == pytest.approx(-0.0764)
    assert row["severity"] == "HIGH"


def test_board_classification_by_code_prefix():
    """Market & board classification: US/HK -> None; BSE -> 30%; ChiNext/STAR/STAR-ETF -> 20%; A-share main -> 10%."""
    assert classify_price_limit_pct("300394.SZ") == GROWTH_BOARD_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("301000.SZ") == GROWTH_BOARD_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("688981.SH") == GROWTH_BOARD_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("689009.SH") == GROWTH_BOARD_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("588000.SH") == GROWTH_BOARD_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("430047.BJ") == 0.30
    assert classify_price_limit_pct("830799.BJ") == 0.30
    assert classify_price_limit_pct("870299.BJ") == 0.30
    assert classify_price_limit_pct("920001.BJ") == 0.30
    assert classify_price_limit_pct("600000.SH") == DEFAULT_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("000001.SZ") == DEFAULT_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("BIL") is None
    for non_cn in ("AAPL", "SPY", "00700.HK", "3033.HK"):
        assert classify_price_limit_pct(non_cn) is None
        assert classify_price_limit_pct(non_cn, is_st=True) is None
    # ST cannot be detected without a status feed: the default band, never a guessed 5%.
    assert classify_price_limit_pct("600000.SH", is_st=None) == DEFAULT_PRICE_LIMIT_PCT
    assert classify_price_limit_pct("600000.SH", is_st=True) == 0.05


def test_us_hk_unlimited_large_gap_caps_at_high_and_renders_limit_na():
    """High #7: A +18% overnight earnings gap on a US/HK symbol (`limit_pct is None`)
    must report `severity == 'HIGH'` (never A-share board-violation `'ERROR'`), keep
    `vol_overlay_*_ok` untouched, and render `limit N/A` in `format_fill_deviation_lines`.
    """
    block = evaluate_fill_deviation(
        [_sell_row(symbol="AAPL", price=100.0, shares=10), _sell_row(symbol="00700.HK", price=300.0, shares=100)],
        as_of="2026-11-27",
        next_open_by_symbol={"AAPL": 118.0, "00700.HK": 354.0},
    )
    assert block["checked"] is True
    assert block["exceeded"] is True
    assert fill_deviation_has_error(block) is False
    assert len(block["rows"]) == 2
    for row in block["rows"]:
        assert row["limit_pct"] is None
        assert row["severity"] == "HIGH"

    payload = {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": True}
    assert degrade_vol_overlay_verdicts_on_fill_error(payload, block) == []
    assert payload == {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": True}

    lines = format_fill_deviation_lines(block)
    assert len(lines) == 1
    assert "limit N/A[HIGH]" in lines[0]
    assert "limit 0%" not in lines[0]


def test_severity_brackets_are_fractions_of_the_board_limit():
    """30% / 70% / 100% of the band, lower bracket inclusive; junk input is never INFO."""
    assert classify_fill_deviation_severity(0.03, 0.10) == "INFO"
    assert classify_fill_deviation_severity(0.0301, 0.10) == "WARN"
    assert classify_fill_deviation_severity(0.07, 0.10) == "WARN"
    assert classify_fill_deviation_severity(0.0701, 0.10) == "HIGH"
    assert classify_fill_deviation_severity(0.10, 0.10) == "HIGH"
    assert classify_fill_deviation_severity(0.1001, 0.10) == "ERROR"
    assert classify_fill_deviation_severity(0.06, 0.20) == "INFO"
    assert classify_fill_deviation_severity(0.14, 0.20) == "WARN"
    # a limit that cannot bound anything is an ERROR, not a silent INFO
    assert classify_fill_deviation_severity(0.01, 0.0) == "ERROR"
    assert classify_fill_deviation_severity(0.01, None) == "ERROR"


# --------------------------------------------------------------------------- #
# INFO / ERROR / unavailable
# --------------------------------------------------------------------------- #
def test_small_gap_writes_no_row():
    block = evaluate_fill_deviation(
        [_sell_row(symbol="600000.SH")],
        as_of="2026-11-27",
        next_open_by_symbol={"600000.SH": 160.52 * 1.005},
    )
    assert block["checked"] is True
    assert block["exceeded"] is False
    assert block["rows"] == []


def test_impossible_gap_is_error_and_degrades_the_delivery_verdicts():
    block = evaluate_fill_deviation(
        [_sell_row(symbol="600000.SH")],
        as_of="2026-11-27",
        next_open_by_symbol={"600000.SH": 160.52 * 1.15},
    )
    assert len(block["rows"]) == 1
    assert block["rows"][0]["severity"] == "ERROR"
    assert fill_deviation_has_error(block) is True

    payload = {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": True}
    degraded = degrade_vol_overlay_verdicts_on_fill_error(payload, block)
    assert degraded == ["vol_overlay_delivery_ok", "vol_overlay_lifecycle_ok"]
    assert payload["vol_overlay_delivery_ok"] is None
    assert payload["vol_overlay_lifecycle_ok"] is None


def test_warn_and_high_never_touch_the_delivery_verdicts():
    """Only ERROR degrades. A WARN (or HIGH) is a finding, not a basis error."""
    for next_open in (160.52 * 1.05, 160.52 * 1.08):
        block = evaluate_fill_deviation(
            [_sell_row(symbol="600000.SH")],
            as_of="2026-11-27",
            next_open_by_symbol={"600000.SH": next_open},
        )
        assert block["rows"][0]["severity"] in ("WARN", "HIGH")
        payload = {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": False}
        assert degrade_vol_overlay_verdicts_on_fill_error(payload, block) == []
        assert payload == {
            "vol_overlay_delivery_ok": True,
            "vol_overlay_lifecycle_ok": False,
        }


def test_missing_next_open_is_unchecked_and_leaves_the_verdicts_alone():
    block = evaluate_fill_deviation(
        [_sell_row()],
        as_of="2026-11-27",
        next_open_by_symbol={},
    )
    assert block == {"checked": False, "reason": "next_open_unavailable"}
    payload = {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": True}
    assert degrade_vol_overlay_verdicts_on_fill_error(payload, block) == []
    assert payload == {"vol_overlay_delivery_ok": True, "vol_overlay_lifecycle_ok": True}


def test_non_fill_rows_are_never_checked():
    """HOLD / cash rows are records, not fills -- and no order at all means no measurement."""
    rows = [
        {"symbol": "600000.SH", "action": "HOLD", "shares": 0, "price": 10.0},
        {"symbol": "BIL", "action": "SWEEP_CASH", "shares": 0, "price": 92.0},
        {"symbol": "601857.SH", "action": "SELL", "shares": 0, "price": 10.0},
    ]
    block = evaluate_fill_deviation(
        rows, as_of="2026-11-27", next_open_by_symbol={"600000.SH": 5.0}
    )
    assert block == {"checked": False, "reason": "no_order_rows"}


def test_warn_line_is_greppable_and_silent_for_info():
    block = evaluate_fill_deviation(
        [_sell_row()], as_of="2026-11-27", next_open_by_symbol={"300394.SZ": 148.25}
    )
    lines = format_fill_deviation_lines(block)
    assert len(lines) == 1
    assert lines[0].startswith("[WARN/FILL DEVIATION]")
    assert "300394.SZ" in lines[0]

    info_block = evaluate_fill_deviation(
        [_sell_row(symbol="600000.SH")],
        as_of="2026-11-27",
        next_open_by_symbol={"600000.SH": 160.52 * 1.005},
    )
    assert format_fill_deviation_lines(info_block) == []
    assert format_fill_deviation_lines({"checked": False, "reason": "next_open_unavailable"}) == []


# --------------------------------------------------------------------------- #
# next-open sourcing: in-memory bars only, never a substituted last close
# --------------------------------------------------------------------------- #
def _frame(dates, opens):
    import pandas as pd

    return pd.DataFrame(
        {"Open": opens, "Close": opens}, index=pd.to_datetime(list(dates))
    )


def test_next_open_comes_from_a_bar_strictly_after_as_of():
    frames = {
        "600000.SH": _frame(["2026-11-26", "2026-11-27", "2026-11-30"], [9.0, 10.0, 9.5]),
    }
    resolved = resolve_next_open_prices(
        ["600000.SH"], as_of_date="2026-11-27", frames=frames, use_cache=False
    )
    assert resolved == {"600000.SH": 9.5}


def test_no_future_bar_means_unavailable_not_the_last_close():
    """A frame that ends ON the as-of session must yield NOTHING (no last-close substitution)."""
    frames = {"600000.SH": _frame(["2026-11-26", "2026-11-27"], [9.0, 10.0])}
    resolved = resolve_next_open_prices(
        ["600000.SH"],
        as_of_date="2026-11-27",
        frames=frames,
        cache_dir=str("/nonexistent-d7-cache"),
        provider="marketdb",
        use_cache=True,
    )
    assert resolved == {}


def test_missing_cache_is_never_created(tmp_path):
    cache_dir = tmp_path / "d7_cache"
    resolved = resolve_next_open_prices(
        ["600000.SH"],
        as_of_date="2026-11-27",
        frames={},
        cache_dir=str(cache_dir),
        provider="marketdb",
        use_cache=True,
    )
    assert resolved == {}
    assert not cache_dir.exists()


def test_resolve_next_open_prices_handles_tz_aware_intraday_indices():
    """Low #1: Timezone-aware DatetimeIndex (`Asia/Shanghai` & `America/New_York`) with
    non-midnight `09:30` bars on `as_of_date` and `as_of_date + 1d` must not raise
    `TypeError` and must exclude the `as_of_date` 09:30 bar, returning the next-day open.
    """
    import pandas as pd

    cn_idx = pd.DatetimeIndex(
        ["2026-11-26 09:30:00", "2026-11-27 09:30:00", "2026-11-30 09:30:00"],
        tz="Asia/Shanghai",
    )
    us_idx = pd.DatetimeIndex(
        ["2026-11-26 09:30:00", "2026-11-27 09:30:00", "2026-11-30 09:30:00"],
        tz="America/New_York",
    )
    frames = {
        "600000.SH": pd.DataFrame({"Open": [9.0, 10.0, 10.45], "Close": [9.1, 10.1, 10.5]}, index=cn_idx),
        "AAPL": pd.DataFrame({"Open": [220.0, 225.0, 231.5], "Close": [221.0, 226.0, 232.0]}, index=us_idx),
    }
    resolved = resolve_next_open_prices(
        ["600000.SH", "AAPL"],
        as_of_date="2026-11-27",
        frames=frames,
        use_cache=False,
    )
    assert resolved == {"600000.SH": pytest.approx(10.45), "AAPL": pytest.approx(231.5)}


# --------------------------------------------------------------------------- #
# End-to-end: a measured next open changes NOTHING but the new block
# --------------------------------------------------------------------------- #
def _live_args(tmp_path, extra=None):
    universe_file = str(tmp_path / "universe.txt")
    with open(universe_file, "w") as f:
        f.write("600000.SH\n601857.SH\nBIL\n")
    args = [
        "--strategy", "equal_weight",
        "--universe-file", universe_file,
        "--start-date", "2026-01-01",
        "--data-provider", "synthetic",
        "--portfolio-value", "100000",
        "--no-cache",
        # force one real SELL (600000 over its 1/3 target) so the audit has a fill to measure
        "--current-holdings", '{"600000.SH": 0.5, "BIL": 0.5}',
    ]
    return args + list(extra or ())


def _run_main(tmp_path, out_name, extra=None):
    out_dir = tmp_path / out_name
    out_dir.mkdir()
    # (2026-12-08) A held leg needs a current-batch start from the run archive; declare the
    # book FLAT on an old session (`account_state.json` only, so `holding_bars` is
    # untouched). Contract pinned in `test_live_peak_window_batch_start.py`.
    (out_dir / "2000-01-03").mkdir(parents=True, exist_ok=True)
    (out_dir / "2000-01-03" / "account_state.json").write_text(
        json.dumps({"as_of_date": "2000-01-03", "holdings": {}}), encoding="utf-8"
    )
    from scripts.run_live_strategy import main as live_main

    live_main(_live_args(tmp_path, extra) + ["--output-dir", str(out_dir)])
    with open(out_dir / "live_trading_ticket.json", encoding="utf-8") as f:
        return json.load(f)


def test_measured_next_open_changes_only_the_fill_deviation_block(monkeypatch, tmp_path):
    """Ticket byte-identical except `fill_deviation`, and the block itself really differs.

    Run A: no next open available (`--no-cache`, synthetic) -> `checked: false`.
    Run B: the SAME round with the next open supplied at the reference price (a gap-free fill)
          -> `checked: true`, no row. Order rows, weights, shares, drags and parity checks must
          be identical, which is what makes this block safe to attach on every ticket.
    """
    import scripts.run_live_strategy as live_module

    _freeze(monkeypatch, _BEIJING_1530)
    ticket_a = _run_main(tmp_path, "a")
    block_a = ticket_a["fill_deviation"]
    assert block_a == {"checked": False, "reason": "next_open_unavailable"}

    sells = [r for r in ticket_a["orders"] if r.get("action") == "SELL" and r.get("shares")]
    assert sells, "fixture must contain one real SELL for this test to mean anything"

    references = {r["symbol"]: float(r["price"]) for r in sells}
    monkeypatch.setattr(
        live_module,
        "resolve_next_open_prices",
        lambda symbols, **_kw: {s: references[s] for s in symbols if s in references},
    )
    ticket_b = _run_main(tmp_path, "b")

    block_b = ticket_b["fill_deviation"]
    assert block_b["checked"] is True
    assert block_b["exceeded"] is False
    assert block_b["rows"] == []

    payload_a = dict(ticket_a)
    payload_b = dict(ticket_b)
    payload_a.pop("fill_deviation")
    payload_b.pop("fill_deviation")
    assert payload_a == payload_b
    # ... and the probe has discriminating power: the block itself is NOT the same object.
    assert block_a != block_b
