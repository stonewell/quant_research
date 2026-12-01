"""Rule 11 parity: the batch's ONE shared universe load must use the SAME cache
policy as a direct `backtester/run_backtest.py` run.

The defect (fixed 2026-11-30, `scripts/run_batch_backtest.py`): the parent's
`load_universe_with_banner(...)` call omitted `cache_read_only` (and
`include_turn`), so a cached batch run opened `cache.duckdb` READ-WRITE while a
direct CLI run opens it READ-ONLY (CL1: `--allow-cache-write` defaults to False).
Consequence measured before the fix: with a cache holding only one of the two
universe symbols, a default batch run wrote the missing symbol into the cache
(390 -> 780 rows, mtime + md5 changed) although nobody asked for a write -- and
`walkforward_summary.json["data_load_telemetry"]["cache_read_only"]` still said
`true`, because that field is filled from `run_backtest.py`'s own argv, not from
the parent's load. That last point is why this file's discriminator is the CACHE
FILE (rows / md5 / mtime) and the opt-in run, not the summary boolean alone.

Tests (100% offline: a deterministic in-process provider registered below, plus
`common.testing` synthetic frames seeded into a temporary `cache.duckdb`):

1. default cached batch run leaves `cache.duckdb` byte-identical (no created
   symbol, no row growth, mtime unchanged);
2. `--allow-cache-write` still works (writes land, telemetry flips to
   `cache_read_only=false`) -- the fix does not simply disable writing;
3. direct CLI and batch report the SAME
   `walkforward_summary.json["data_load_telemetry"]["cache_read_only"]` on the
   same data (the visible Rule 11 criterion).
"""

import hashlib
import json
import os
import sys

import numpy as np
import pandas as pd

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from common.data import BaseDataProvider, register_provider  # noqa: E402
from common.duckdb_cache import DuckDBCache  # noqa: E402
from common.testing import make_ohlcv_from_closes  # noqa: E402
import backtester.run_backtest as rb  # noqa: E402
from scripts import run_batch_backtest as batch  # noqa: E402

PROVIDER = "_batch_cache_parity_provider"
SYMBOLS = ["AAA", "BBB"]
START = "2021-01-01"
END = "2022-06-30"


class _BatchCacheParityProvider(BaseDataProvider):
    """Deterministic, date-addressed offline provider (non-synthetic name, so the
    DuckDB cache layer is actually exercised)."""

    native_adjust_basis = "qfq"

    def fetch_ohlcv(self, symbol, start, end, interval="1d"):
        dates = pd.bdate_range("2020-12-01", "2022-12-30")
        offset = 5.0 if symbol[-1] == "B" else 0.0
        closes = 100.0 + offset + np.arange(len(dates)) * 0.02
        df = make_ohlcv_from_closes(closes, spread=0.5, start="2020-12-01")
        df["Volume"] = 1_000_000.0
        lo, hi = pd.Timestamp(start), pd.Timestamp(end)
        return df.loc[(df.index >= lo) & (df.index <= hi)]


register_provider(PROVIDER, _BatchCacheParityProvider)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _seed_cache(db_path, symbols, start=START, end=END):
    cache = DuckDBCache(str(db_path))
    for symbol in symbols:
        df = _BatchCacheParityProvider().fetch_ohlcv(symbol, start, end)
        cache.store_bars(type(_BatchCacheParityProvider()).__name__, symbol, df, adjustflag="qfq")
    del cache


def _db_state(db_path):
    """Byte-level + row-level fingerprint of the cache, read WITHOUT mutating it."""
    db_path = str(db_path)
    stat = os.stat(db_path)
    cache = DuckDBCache(db_path, read_only=True)
    con = cache._get_connection(read_only=True)
    try:
        rows = con.execute("SELECT count(*) FROM ohlcv_bars").fetchone()[0]
        symbols = sorted(
            row[0] for row in con.execute("SELECT DISTINCT symbol FROM ohlcv_bars").fetchall()
        )
    finally:
        con.close()
    return {
        "md5": hashlib.md5(open(db_path, "rb").read()).hexdigest(),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
        "rows": rows,
        "symbols": symbols,
    }


def _write_strategy(directory, name="eq"):
    path = os.path.join(str(directory), f"{name}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"template_name": "equal_weight",
                   "params": {"rebalance_freq_days": 21},
                   "strategy_name": "EQ"}, handle)
    return path


def _batch_argv(strategy, cache_dir, output_dir, extra=()):
    return [
        "--strategies", str(strategy),
        "--universe", *SYMBOLS,
        "--output-dir", str(output_dir),
        "--data-provider", PROVIDER,
        "--cache-dir", str(cache_dir),
        "--start", START, "--end", END,
        "--window-years", "0.25", "--step-years", "0.25",
        "--n-jobs", "1", "--no-plots", "--top", "3",
        *extra,
    ]


def _summary_telemetry(output_dir, stem="eq"):
    path = os.path.join(str(output_dir), *([stem] if stem else []), "walkforward_summary.json")
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)["data_load_telemetry"]


# --------------------------------------------------------------------------- #
# CLI surface
# --------------------------------------------------------------------------- #
def test_allow_cache_write_defaults_off_and_is_forwarded_to_run_backtest():
    args = batch.build_arg_parser().parse_args(["--strategies", "a.json"])
    assert args.allow_cache_write is False
    assert args.include_turn is True

    argv = batch._build_backtest_argv(args, {"path": "a.json", "results_dir": "out"})
    assert "--allow-cache-write" not in argv
    assert "--no-include-turn" not in argv

    opt_in = batch.build_arg_parser().parse_args(
        ["--strategies", "a.json", "--allow-cache-write", "--no-include-turn"]
    )
    argv_in = batch._build_backtest_argv(opt_in, {"path": "a.json", "results_dir": "out"})
    assert "--allow-cache-write" in argv_in
    assert "--no-include-turn" in argv_in


# --------------------------------------------------------------------------- #
# 1. Default: the shared load must NOT write the cache
# --------------------------------------------------------------------------- #
def test_default_batch_cached_run_does_not_create_or_mutate_cache(tmp_path):
    """Rule 10 discriminator: the cache holds ONLY `AAA`, the universe is
    `AAA BBB`. Before the fix this run wrote `BBB` into `cache.duckdb`
    (measured 390 -> 780 rows, md5/mtime changed); after the fix the file is
    byte-identical and `BBB` is still absent."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    db_path = cache_dir / "cache.duckdb"
    _seed_cache(db_path, ["AAA"])

    strategy = _write_strategy(tmp_path)
    before = _db_state(db_path)
    assert before["symbols"] == ["AAA"]

    batch.main(_batch_argv(strategy, cache_dir, tmp_path / "out"))

    after = _db_state(db_path)
    assert after == before, f"default batch run mutated the cache: {before} -> {after}"
    assert "BBB" not in after["symbols"]

    telem = _summary_telemetry(tmp_path / "out")
    assert telem["cache_read_only"] is True
    assert telem["cache_writes"] == 0
    assert telem["cache_written_rows"] == 0


# --------------------------------------------------------------------------- #
# 2. Opt-in write still works (the switch is real, not a blanket lock)
# --------------------------------------------------------------------------- #
def test_allow_cache_write_opt_in_writes_and_reports_not_read_only(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    db_path = cache_dir / "cache.duckdb"
    _seed_cache(db_path, ["AAA"])

    strategy = _write_strategy(tmp_path)
    before = _db_state(db_path)

    batch.main(_batch_argv(strategy, cache_dir, tmp_path / "out", extra=("--allow-cache-write",)))

    after = _db_state(db_path)
    assert "BBB" in after["symbols"], "opt-in cache write did not persist the missing symbol"
    assert after["rows"] > before["rows"]
    assert after["md5"] != before["md5"]

    telem = _summary_telemetry(tmp_path / "out")
    assert telem["cache_read_only"] is False


# --------------------------------------------------------------------------- #
# 3. Direct CLI and batch agree on the visible Rule 11 criterion
# --------------------------------------------------------------------------- #
def test_direct_and_batch_report_same_cache_read_only(tmp_path, monkeypatch):
    """Same data, same flags -> identical
    `data_load_telemetry["cache_read_only"]`.

    Note (Rule 10): this field is filled from `run_backtest.py`'s own argv, so it
    already read `true` on both sides BEFORE the fix -- this test pins the
    criterion rather than discriminating the defect (tests 1/2 carry the
    discriminating evidence: the cache file itself)."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    db_path = cache_dir / "cache.duckdb"
    _seed_cache(db_path, SYMBOLS)

    strategy = _write_strategy(tmp_path)
    batch_out = tmp_path / "batch_out"
    direct_out = tmp_path / "direct_out"

    monkeypatch.setattr(sys, "argv", [
        "run_backtest.py",
        "--strategy-file", strategy,
        "--mode", "walkforward",
        "--results-dir", str(direct_out),
        "--universe", *SYMBOLS,
        "--data-provider", PROVIDER,
        "--cache-dir", str(cache_dir),
        "--start", START, "--end", END,
        "--window-years", "0.25", "--step-years", "0.25",
        "--n-jobs", "1", "--no-plots",
    ])
    rb.main()

    batch.main(_batch_argv(strategy, cache_dir, batch_out))

    direct_telem = _summary_telemetry(direct_out, stem="")
    batch_telem = _summary_telemetry(batch_out)
    assert direct_telem["cache_read_only"] == batch_telem["cache_read_only"] is True


# --------------------------------------------------------------------------- #
# 4. Companion of the fix: an ABSENT cache must warn, not raise
# --------------------------------------------------------------------------- #
def test_absent_cache_without_allow_write_warns_and_creates_nothing(tmp_path):
    """`load_universe_with_banner(cache_read_only=True)` raises FileNotFoundError on
    a missing cache, so the read-only default needs `run_backtest.py`'s CL1 guard:
    warn and load in memory. Without it this fix would turn a first-ever batch run
    into a hard failure."""
    import pytest as _pytest

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    db_path = cache_dir / "cache.duckdb"
    assert not db_path.exists()

    strategy = _write_strategy(tmp_path)
    with _pytest.warns(UserWarning, match=r"\[WARN\]\[CL1\] Cache file .* does not exist"):
        batch.main(_batch_argv(strategy, cache_dir, tmp_path / "out"))

    assert not db_path.exists(), "read-only batch run created cache.duckdb"
    assert _summary_telemetry(tmp_path / "out")["cache_read_only"] is True
