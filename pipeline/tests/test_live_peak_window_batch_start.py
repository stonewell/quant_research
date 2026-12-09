"""(2026-12-08) Peak window start = the CURRENT batch's first session (0 -> positive).

WHY THIS FILE EXISTS
--------------------
`live_book[sym]["peak"]` feeds the blend engine's trailing stop from "the beginning of the
current position batch" to today. It used to start at `entry_cost_basis_source_date` -- the
date the COST ROW was recorded, which is persistent and unbounded in time
(`resolve_operator_cost_basis`) and outlives a partial reduction, a bookkeeping residue or
a later cost re-entry. The window then swallowed the PREVIOUS batch's high, `peak` came out
too high, and the chandelier stop fired at a level this position never paid for.

RULE PINNED HERE (owner decision, 2026-12-08)
---------------------------------------------
The window start is the symbol's most recent 0 -> positive transition, read back out of the
archived `post_holdings.json` books: walk from the newest round backwards, stop at the first
book that shows 0 or omits the symbol, and take the first positive session after it (today
itself when the newest archived book is already flat). The cost-record date is NOT a window
start and NOT a fallback: when the boundary cannot be established -- unreadable archive, or
a positive book all the way to the oldest archived session -- the round REFUSES to ticket
(`BatchStartUndeterminedError`, every affected symbol listed at once).

100% offline (AGENTS Rule 1): synthetic close Series, `tmp_path` archive directories, and
one end-to-end run on the synthetic provider.
"""

import json
import os
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import numpy as np
import pandas as pd
import pytest

from scripts.run_live_strategy import (
    ENTRY_COST_BASIS_FIELD,
    ENTRY_COST_BASIS_SOURCE_FIELD,
    ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
    BatchStartUndeterminedError,
    build_live_book_entry,
    resolve_current_batch_start_date,
    resolve_current_batch_start_dates,
)

_SYM = "000938.SZ"
_REBUY = "601919.SH"
_AS_OF = "2024-05-10"


def _closes(pairs):
    """`[(date, close)]` -> a float close Series indexed by Timestamp."""
    index = pd.DatetimeIndex([pd.Timestamp(day) for day, _ in pairs])
    return pd.Series([float(close) for _, close in pairs], index=index)


def _write_book(run_dir, book):
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "post_holdings.json"), "w", encoding="utf-8") as f:
        json.dump(book, f)


def _archive(root, books):
    """`[(date, {symbol: shares})]` -> web archive layout; returns a date-shaped output_dir."""
    for day, book in books:
        _write_book(os.path.join(root, day), book)
    return os.path.join(root, _AS_OF)


def _run_dir_with_unreadable_book(root, day):
    run_dir = os.path.join(root, day)
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, "post_holdings.json"), "w", encoding="utf-8") as f:
        f.write("{not json")


# --------------------------------------------------------------------------- #
# 1. `000938` shape: sold out mid-way, then bought back
# --------------------------------------------------------------------------- #
def test_rebuy_after_a_flat_session_moves_the_window_to_the_rebuy(tmp_path):
    """Window start = the re-buy session; the old batch's high stays out of `peak`."""
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            (_AS_OF[:-2] + "09", {_SYM: 100}),  # re-buy session 2024-05-09
            ("2024-05-08", {_SYM: 0}),          # flat: boundary found here
            ("2024-05-07", {_SYM: 100}),        # previous batch
            ("2024-05-06", {_SYM: 100}),
        ],
    )
    batch_start = resolve_current_batch_start_date(_SYM, output_dir, _AS_OF)
    assert batch_start == "2024-05-09"

    closes = _closes(
        [
            ("2024-05-06", 140.0),  # previous batch's high
            ("2024-05-07", 135.0),
            ("2024-05-09", 90.0),   # re-buy
            ("2024-05-10", 95.0),
        ]
    )
    entry = build_live_book_entry(88.0, closes, batch_start)
    assert entry["cost"] == pytest.approx(88.0)
    assert entry["peak"] == pytest.approx(95.0), (
        "peak must be the max close of the CURRENT batch only; the 140.0 print of the "
        f"previous position is not this position's high: {entry}"
    )
    assert entry["peak"] != pytest.approx(140.0)


def test_partial_reduction_keeps_the_original_entry_as_the_window_start(tmp_path):
    """200 -> 100 never reaches zero: the batch is unchanged, the entry date stands."""
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100}),
            ("2024-05-08", {_SYM: 100}),
            ("2024-05-07", {_SYM: 200}),
            ("2024-05-06", {}),  # the real 0 -> positive boundary
        ],
    )
    assert resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF) == {
        _SYM: "2024-05-07"
    }


def test_already_flat_in_the_newest_archive_means_the_batch_started_today(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(root, [("2024-05-09", {}), ("2024-05-08", {_SYM: 100})])
    assert resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF) == {_SYM: _AS_OF}


def test_symbols_are_resolved_independently_in_one_walk(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100, _REBUY: 500}),
            ("2024-05-08", {_SYM: 100, _REBUY: 0}),
            ("2024-05-07", {_SYM: 100, _REBUY: 500}),
            ("2024-05-06", {_SYM: 0, _REBUY: 500}),
        ],
    )
    resolved = resolve_current_batch_start_dates([_SYM, _REBUY], output_dir, _AS_OF)
    assert resolved[_SYM] == "2024-05-07"
    assert resolved[_REBUY] == "2024-05-09"


def test_input_book_is_read_when_the_delivered_book_is_absent(tmp_path):
    """A round that only carries `holdings.json` (operator save / older archive) still dates."""
    root = str(tmp_path / "runs")
    output_dir = _archive(root, [("2024-05-09", {_SYM: 100}), ("2024-05-08", {})])
    # Replace the delivered book with the pre-trade input book on the older session.
    os.remove(os.path.join(root, "2024-05-09", "post_holdings.json"))
    with open(os.path.join(root, "2024-05-09", "holdings.json"), "w", encoding="utf-8") as f:
        json.dump({_SYM: 100}, f)
    assert resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF) == {
        _SYM: "2024-05-09"
    }


# --------------------------------------------------------------------------- #
# 2. Voided rounds did not move the book
# --------------------------------------------------------------------------- #
def test_whole_voided_round_is_skipped_not_treated_as_flat(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100}),
            ("2024-05-08", {}),  # would look like the boundary, but the round was voided
            ("2024-05-07", {_SYM: 100}),
            ("2024-05-06", {}),
        ],
    )
    with open(
        os.path.join(root, "2024-05-08", "live_trading_ticket.voided.json"),
        "w",
        encoding="utf-8",
    ) as f:
        json.dump({}, f)  # no `voided_symbols` key: the WHOLE ticket is void
    assert resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF) == {
        _SYM: "2024-05-07"
    }


def test_symbol_level_void_carries_the_leg_forward(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100}),
            ("2024-05-08", {_SYM: 100, _REBUY: 10}),
            ("2024-05-07", {_SYM: 100}),
            ("2024-05-06", {}),
        ],
    )
    with open(
        os.path.join(root, "2024-05-08", "netted_trading_ticket.voided.json"),
        "w",
        encoding="utf-8",
    ) as f:
        json.dump({"voided_symbols": {_SYM: "buy leg voided"}}, f)
    assert resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF) == {
        _SYM: "2024-05-07"
    }


# --------------------------------------------------------------------------- #
# 3. FAIL CLOSED: the two documented inability cases
# --------------------------------------------------------------------------- #
def test_positive_all_the_way_to_the_oldest_archive_raises(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100}),
            ("2024-05-08", {_SYM: 100}),
            ("2024-05-07", {_SYM: 300}),
        ],
    )
    with pytest.raises(BatchStartUndeterminedError) as excinfo:
        resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF)
    message = str(excinfo.value)
    assert _SYM in message
    assert _AS_OF in message
    assert "2024-05-07 .. 2024-05-09" in message, message
    assert "未找到零仓位边界" in message
    assert "补救路径" in message and "建仓日期" in message


def test_unreadable_archive_raises(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(root, [("2024-05-08", {_SYM: 100})])
    _run_dir_with_unreadable_book(root, "2024-05-09")
    with pytest.raises(BatchStartUndeterminedError) as excinfo:
        resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF)
    assert "归档不可读" in str(excinfo.value)


def test_missing_archive_raises(tmp_path):
    output_dir = str(tmp_path / "runs" / _AS_OF)  # date-shaped, but nothing exists
    with pytest.raises(BatchStartUndeterminedError) as excinfo:
        resolve_current_batch_start_dates([_SYM], output_dir, _AS_OF)
    assert _SYM in str(excinfo.value)
    assert "归档不可读" in str(excinfo.value)


def test_every_affected_symbol_is_listed_once_in_one_error(tmp_path):
    root = str(tmp_path / "runs")
    output_dir = _archive(
        root,
        [
            ("2024-05-09", {_SYM: 100, _REBUY: 500, "600900.SH": 100}),
            ("2024-05-08", {_SYM: 100, _REBUY: 0, "600900.SH": 100}),
            ("2024-05-07", {_SYM: 100, _REBUY: 500, "600900.SH": 100}),
            ("2024-05-06", {_SYM: 100, _REBUY: 500, "600900.SH": 100}),
        ],
    )
    with pytest.raises(BatchStartUndeterminedError) as excinfo:
        resolve_current_batch_start_dates([_SYM, _REBUY, "600900.SH"], output_dir, _AS_OF)
    error = excinfo.value
    assert sorted(error.reasons) == sorted([_SYM, "600900.SH"]), (
        "only the unresolved symbols may be listed; " f"{error.reasons}"
    )
    message = str(error)
    assert message.count(_SYM) == 1 and message.count("600900.SH") == 1
    assert _AS_OF in message and "未找到零仓位边界" in message


# --------------------------------------------------------------------------- #
# 4. The peak entry itself (window cut, cost relationship)
# --------------------------------------------------------------------------- #
def test_peak_is_the_window_max_and_is_never_raised_to_cost():
    closes = _closes([("2024-05-02", 80.0), ("2024-05-09", 82.0)])
    entry = build_live_book_entry(90.0, closes, "2024-05-02")
    assert entry == {"cost": 90.0, "peak": pytest.approx(82.0)}


def test_missing_close_frame_degrades_to_cost():
    assert build_live_book_entry(70.0, None, "2024-05-02") == {
        "cost": 70.0,
        "peak": 70.0,
    }


def test_window_starting_after_every_close_degrades_to_the_anchor():
    closes = _closes([("2024-05-02", 50.0), ("2024-05-09", 60.0)])
    entry = build_live_book_entry(55.0, closes, "2024-05-20")
    assert entry["peak"] == pytest.approx(60.0)  # max(cost, today's close)


# --------------------------------------------------------------------------- #
# 5. Wiring: the resolved start reaches the live book, and failures abort early
# --------------------------------------------------------------------------- #
def _run_main(tmp_path, out_dir, holdings, *, state_overrides=None):
    import scripts.run_live_strategy as rls

    universe_file = os.path.join(str(tmp_path), "univ.txt")
    with open(universe_file, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(holdings)) + "\n")
    holdings_file = os.path.join(str(tmp_path), "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump(holdings, f)
    os.makedirs(out_dir, exist_ok=True)
    state_file = os.path.join(out_dir, "account_state.json")
    state = {
        "as_of_date": "2024-05-09",
        "current_nav": 100000.0,
        "entry_prices": {symbol: 80.0 for symbol in holdings},
        ENTRY_COST_BASIS_FIELD: {symbol: 74.0 for symbol in holdings},
        ENTRY_COST_BASIS_SOURCE_FIELD: ENTRY_COST_BASIS_SOURCE_OPERATOR_FILL,
        "entry_cost_basis_source_date": "2024-04-01",
        "lifecycle_states": {},
        "holding_bars": {},
        "entry_signal_streak": {},
        "zero_target_streak": {},
        "last_exit_date": {},
    }
    state.update(state_overrides or {})
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f)
    rls.main(
        [
            "--strategy", "equal_weight",
            "--universe-file", universe_file,
            "--current-holdings-file", holdings_file,
            "--account-state-file", state_file,
            "--output-dir", out_dir,
            "--as-of-date", "2024-05-09",
            "--start-date", "2024-01-01",
            "--data-provider", "synthetic",
            "--portfolio-value", "100000",
        ]
    )
    return out_dir


def test_live_site_passes_the_resolved_batch_start_into_the_entry(tmp_path, monkeypatch):
    import scripts.run_live_strategy as rls

    captured = []
    real_entry = rls.build_live_book_entry
    real_resolve = rls.resolve_current_batch_start_dates

    def _resolve(symbols, output_dir, as_of_date, **kwargs):
        result = real_resolve(symbols, output_dir, as_of_date, **kwargs)
        return {symbol: "2024-05-06" for symbol in result}

    def _entry(cost, closes, batch_start_date=None):
        out = real_entry(cost, closes, batch_start_date)
        captured.append((float(cost), batch_start_date, out["peak"]))
        return out

    monkeypatch.setattr(rls, "resolve_current_batch_start_dates", _resolve)
    monkeypatch.setattr(rls, "build_live_book_entry", _entry)
    # The archive resolves (a flat prior day => today), then the start is overridden above.
    # The archive day must be STRICTLY before the run's `as_of` (2024-05-09).
    _write_book(os.path.join(str(tmp_path), "2024-05-08"), {})

    _run_main(tmp_path, str(tmp_path / "2024-05-10"), {_SYM: 100})

    assert captured, "the live site must build every held entry through the helper"
    cost, batch_start, peak = captured[0]
    assert cost == pytest.approx(74.0)
    assert batch_start == "2024-05-06", (
        f"the resolved batch start must reach the peak window; got {batch_start!r}"
    )
    assert np.isfinite(peak) and peak > 0


def test_undetermined_batch_start_writes_no_artifact(tmp_path):
    out_dir = str(tmp_path / "2024-05-10")
    with pytest.raises(BatchStartUndeterminedError):
        _run_main(tmp_path, out_dir, {_SYM: 100})  # no archive at all
    assert not os.path.exists(os.path.join(out_dir, "live_trading_ticket.json"))
    assert not os.path.exists(os.path.join(out_dir, "live_trading_ticket.csv"))
    assert not os.path.exists(os.path.join(out_dir, "post_holdings.json"))
