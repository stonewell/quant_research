"""Stage-2 5m reporting: real attribution + freshness, never "provider does not support 5m".

FORENSIC CONTEXT (2026-11-11, `六` item 6)
-----------------------------------------
The zero-row branch of `scripts/run_live_strategy.py` printed

    [WARN] 5m 日内特征不可用：... 常见原因：provider does not support 5m (该数据源仅支持日线 interval='1d')

That diagnosis was DISPROVEN. The live run used a 5m-capable provider whose cache reached
2026-11-10, but the fallback queried a *different* provider whose 5m rows stopped at
2026-11-09, so the 5m layer was silently one session older than the daily data. Downstream
`RS_Down_5m` froze (via `dropna().iloc[-21:]`) and `realized_vol_21d` came out identical for
three consecutive sessions -- while the log blamed the provider's capabilities.

`common/intraday_features.load_intraday_5m_universe` now stamps each frame's `df.attrs`
with its provenance (`intraday_5m_provider` / `_source` / `_latest_ts`, `fallback_from` /
`fallback_to` / `fallback_reason`, and -- when `expected_last_session` is supplied --
`intraday_5m_stale` / `intraday_5m_lag_calendar_days`). `summarize_intraday_5m_loading`
turns exactly those attrs into the lines the runner prints:

* zero rows -> "该 provider 无这批标的的 5m 行" + the fallback chain it tried,
  and the discredited one-liner is NOT emitted as a diagnosis;
* rows present -> the `[INFO]` line carries `provider` / `source` / `fallback_reason` /
  `stale` / `lag_calendar_days` instead of only a timestamp;
* rows present but frozen -> an explicit "5m 缓存陈旧 (lag=N)" warning.

100% offline: synthetic frames and attrs only; no provider, no cache, no network.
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



from scripts.run_live_strategy import (
    INTRADAY_5M_UNDERSAMPLED_KEY,
    format_intraday_5m_undersampled,
    main,
    summarize_intraday_5m_loading,
)


def _empty_frame():
    df = pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
    df.attrs["intraday_5m_available"] = False
    return df


def _frame(index, **attrs):
    df = pd.DataFrame(
        {"Open": 1.0, "High": 1.1, "Low": 0.9, "Close": 1.0, "Volume": 100.0},
        index=pd.DatetimeIndex(index),
    )
    df.attrs.update({"intraday_5m_available": True, **attrs})
    return df


def _load(frames, symbols, **kwargs):
    return summarize_intraday_5m_loading(
        frames,
        symbols,
        provider_label=kwargs.pop("provider_label", "fuyao"),
        cutoff_time=kwargs.pop("cutoff_time", "14:15"),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. Zero rows: the real attribution replaces the disproven one
# ---------------------------------------------------------------------------


def test_zero_rows_names_missing_coverage_and_the_fallback_chain():
    frames = {"AAA": _empty_frame(), "BBB": _empty_frame()}

    text = "\n".join(_load(frames, ["AAA", "BBB"]))

    assert "5m 日内特征不可用" in text
    assert "该 provider 无这批标的的 5m 行" in text
    assert "provider=fuyao" in text
    # The fallback chain it actually walked is named, not guessed.
    assert "DuckDB 缓存" in text and "parquet" in text
    # The disproven diagnosis is gone (neither as a claim nor as a "常见原因").
    assert "provider does not support 5m" not in text
    assert "常见原因" not in text
    # ...and the consequence is still spelled out.
    assert "仅按日线信号生成工单" in text


def test_zero_rows_still_emits_the_web_marker_prefix():
    """`execution_service.INTRADAY_5M_WARN_MARKER` parses the child's stdout by this text."""
    lines = _load({"AAA": None}, ["AAA"])

    assert len(lines) == 1
    assert lines[0].startswith("[WARN] 5m 日内特征不可用")


# ---------------------------------------------------------------------------
# 2. Rows present: the INFO line carries provenance + freshness
# ---------------------------------------------------------------------------


def test_info_line_reports_provider_source_fallback_stale_and_lag():
    frames = {
        "AAA": _frame(
            ["2026-11-10 14:15:00"],
            intraday_5m_source="duckdb_cache",
            intraday_5m_provider="BaoStockDataProvider",
            intraday_5m_latest_ts="2026-11-10T14:15:00",
            fallback_from="FuyaoDataProvider",
            fallback_to="BaoStockDataProvider",
            fallback_reason="provider_unsupported_5m",
            intraday_5m_stale=False,
            intraday_5m_lag_calendar_days=0,
        ),
        "BBB": _frame(
            ["2026-11-10 14:15:00"],
            intraday_5m_source="duckdb_cache",
            intraday_5m_provider="BaoStockDataProvider",
            fallback_reason="provider_unsupported_5m",
            intraday_5m_stale=False,
            intraday_5m_lag_calendar_days=0,
        ),
    }

    lines = _load(frames, ["AAA", "BBB"])
    info = next(line for line in lines if line.startswith("[INFO] 5m 日内特征已聚合"))

    assert "有效标的数 2/2" in info
    assert "provider=BaoStockDataProviderx2" in info
    assert "source=duckdb_cachex2" in info
    assert "fallback_reason=provider_unsupported_5m x2".replace(" ", "") in info.replace(" ", "")
    assert "stale=False" in info
    assert "lag_calendar_days=0" in info
    # The fallback itself is called out, never silently absorbed.
    fallback_warn = [line for line in lines if "5m 数据来源回退" in line]
    assert fallback_warn, lines
    assert "FuyaoDataProvider->BaoStockDataProvider" in fallback_warn[0]
    assert "不等于所配置 provider 已交付" in fallback_warn[0]


def test_frozen_cache_is_reported_as_stale_with_its_lag():
    """THE FALSE DIAGNOSIS: rows exist, one session old -- not "no 5m support"."""
    frames = {
        "AAA": _frame(
            ["2026-11-06 14:15:00"],
            intraday_5m_source="duckdb_cache",
            intraday_5m_provider="BaoStockDataProvider",
            intraday_5m_stale=True,
            intraday_5m_lag_calendar_days=4,
        ),
        "BBB": _frame(
            ["2026-11-06 14:15:00"],
            intraday_5m_source="duckdb_cache",
            intraday_5m_provider="BaoStockDataProvider",
            intraday_5m_stale=True,
            intraday_5m_lag_calendar_days=4,
        ),
    }

    lines = _load(frames, ["AAA", "BBB"], expected_last_session="2026-11-10")
    info = next(line for line in lines if line.startswith("[INFO]"))

    assert "stale=True" in info
    assert "lag_calendar_days=4" in info
    stale_warn = [line for line in lines if "5m 缓存陈旧" in line]
    assert stale_warn, lines
    assert "2026-11-10" in stale_warn[0]
    assert "lag_calendar_days=4" in stale_warn[0]
    assert "5m 日内特征不可用" not in "\n".join(lines)


def test_missing_symbols_are_listed_without_blaming_the_provider():
    frames = {
        "AAA": _frame(
            ["2026-11-10 14:15:00"],
            intraday_5m_provider="FuyaoDataProvider",
            intraday_5m_stale=False,
            intraday_5m_lag_calendar_days=0,
        ),
        "BBB": _empty_frame(),
    }

    lines = _load(frames, ["AAA", "BBB", "CCC"])
    text = "\n".join(lines)

    assert "有效标的数 1/3" in text
    missing = [line for line in lines if "缺少 5m 数据" in line]
    assert missing, lines
    assert "BBB" in missing[0] and "CCC" in missing[0]
    assert "AAA" not in missing[0]


# ---------------------------------------------------------------------------
# 3. Frames loaded WITHOUT `expected_last_session` are measured, not assumed fresh
# ---------------------------------------------------------------------------


def test_freshness_is_measured_when_the_frames_carry_no_stale_attrs(monkeypatch):
    """A caller that forgot the flag must not make a frozen cache look fresh."""
    frame = _frame(["2026-11-06 14:15:00"], intraday_5m_provider="BaoStockDataProvider")

    lines = _load({"AAA": frame}, ["AAA"], expected_last_session="2026-11-10")
    info = next(line for line in lines if line.startswith("[INFO]"))

    # 2026-11-06 -> 2026-11-10 is a 4-calendar-day lag, measured by the shared owner.
    assert "stale=True" in info
    assert "lag_calendar_days=4" in info
    assert any("5m 缓存陈旧" in line for line in lines)


def test_no_expected_session_means_no_freshness_claim():
    """Without a session to compare against, `stale=False` would be a guess -- so: `None`."""
    frames = {"AAA": _frame(["2026-11-10 14:15:00"], intraday_5m_provider="FuyaoDataProvider")}

    lines = _load(frames, ["AAA"])
    info = next(line for line in lines if line.startswith("[INFO]"))

    assert "stale=None" in info, "no staleness evidence must not be reported as 'fresh'"
    assert "lag_calendar_days=None" in info
    assert not any("5m 缓存陈旧" in line for line in lines)


# ---------------------------------------------------------------------------
# 4. (2026-11-18, defect D2) An UNDERsampled 5m day must reach the artifacts
# ---------------------------------------------------------------------------
# FORENSIC CONTEXT. A 缺根日 (a session whose 5m sample is short of the 48 bars a normal China
# session prints) is SKIPPED, not extrapolated: no feature row, so every 5m-derived column
# joins as NaN. Until now the only trace was a console/log line -- nothing machine-readable
# reached the ticket or `summary.json`, so an archive could not answer "was the 5m layer fully
# measured today?" without scraping stdout.
#
# The channel added is deliberately ADDITIVE and CONDITIONAL: `intraday_5m_undersampled`
# (count + per-symbol-day list) appears in the ticket and in `summary.json` ONLY when at least
# one symbol-day was skipped. The 5m layer is OFF in the production default, so the default
# path must stay byte-identical -- pinned by the end-to-end `(...absent...)` test below.


def test_undersampled_formatter_is_silent_for_an_empty_report():
    """`{}` / `None` -> NO lines. This is the default-path guarantee, as a pure function."""
    assert format_intraday_5m_undersampled({}) == []
    assert format_intraday_5m_undersampled(None) == []
    assert format_intraday_5m_undersampled({"count": 0, "symbol_days": []}) == []


def test_undersampled_formatter_names_symbol_date_bars_and_the_machine_field():
    lines = format_intraday_5m_undersampled(
        {
            "count": 2,
            "symbol_days": [
                {"symbol": "600000.SH", "date": "2026-11-12", "bars": 39},
                {"symbol": "600036.SH", "date": "2026-11-12", "bars": 12},
            ],
        }
    )
    text = "\n".join(lines)

    assert lines[0].startswith("[WARN] 5m 日内特征欠采样")
    assert "INTRADAY 5M UNDERSAMPLED" in lines[0]
    assert "2 个 symbol-day" in text
    assert "600000.SH 2026-11-12: 39/48 bars" in text
    assert "600036.SH 2026-11-12: 12/48 bars" in text
    assert INTRADAY_5M_UNDERSAMPLED_KEY in text
    assert "count=2" in text
    # The daily bar was NOT touched -- the line says so instead of implying a fix.
    assert "日线未被改动" in text


# -- end-to-end: one real `main()` run, 100% synthetic ------------------------------


def _five_minute_panel(days, bars_per_day):
    """`days` sessions of 5m bars, `bars_per_day[i]` bars each (48 = a full session)."""
    frames = []
    price = 100.0
    for day, n in zip(days, bars_per_day):
        ds = day.strftime("%Y-%m-%d")
        times = pd.date_range(f"{ds} 09:35", f"{ds} 11:30", freq="5min").append(
            pd.date_range(f"{ds} 13:05", f"{ds} 15:00", freq="5min")
        )[: int(n)]
        close = price + np.linspace(0.0, 0.4 * len(times), len(times))
        open_ = np.concatenate([[price], close[:-1]])
        frames.append(
            pd.DataFrame(
                {
                    "Open": open_,
                    "High": np.maximum(open_, close) + 0.05,
                    "Low": np.minimum(open_, close) - 0.05,
                    "Close": close,
                    "Volume": np.full(len(times), 1000.0),
                },
                index=times,
            )
        )
        price = float(close[-1])
    return pd.concat(frames, axis=0)


def _run_main(tmp_path, monkeypatch, extra_argv=()):
    """Run `main()` against a throwaway archive dir with 2 synthetic symbols."""
    import sys as _sys

    out_dir = os.path.join(str(tmp_path), "archive", "equal_weight", "univ")
    os.makedirs(out_dir, exist_ok=True)
    # (2026-12-08) A held leg needs a current-batch start from the run archive; declare the
    # book FLAT on an old session (`account_state.json` only, so `holding_bars` is
    # untouched). Contract pinned in `test_live_peak_window_batch_start.py`.
    _seed_dir = os.path.join(out_dir, "2000-01-03")
    os.makedirs(_seed_dir, exist_ok=True)
    with open(os.path.join(_seed_dir, "account_state.json"), "w", encoding="utf-8") as f:
        json.dump({"as_of_date": "2000-01-03", "holdings": {}}, f)
    universe_file = os.path.join(str(tmp_path), "univ.txt")
    with open(universe_file, "w", encoding="utf-8") as f:
        f.write("600000.SH\n600036.SH\n")
    holdings_file = os.path.join(str(tmp_path), "holdings.json")
    with open(holdings_file, "w", encoding="utf-8") as f:
        json.dump({"600000.SH": 1000}, f)

    monkeypatch.setattr(
        _sys,
        "argv",
        [
            "run_live_strategy.py",
            "--strategy", "equal_weight",
            "--universe-file", universe_file,
            "--current-holdings-file", holdings_file,
            "--account-state-file", os.path.join(out_dir, "account_state.json"),
            "--output-dir", out_dir,
            "--as-of-date", "2024-05-10",
            "--start-date", "2024-01-01",
            "--data-provider", "synthetic",
            "--portfolio-value", "100000",
            *extra_argv,
        ],
    )
    main()
    with open(os.path.join(out_dir, "live_trading_ticket.json"), "r", encoding="utf-8") as f:
        ticket = json.load(f)
    with open(os.path.join(out_dir, "summary.json"), "r", encoding="utf-8") as f:
        summary = json.load(f)
    return ticket, summary


def test_default_run_ticket_and_summary_carry_no_undersampled_field(tmp_path, monkeypatch, capsys):
    """THE DEFAULT PATH (5m OFF): the new field must NOT exist in either artifact.

    This is the byte-identity bar for the whole change: the production default never loads a
    5m layer, so a reader diffing today's archive against yesterday's must see nothing new.
    `capsys` is also checked -- no `[WARN] 5m 日内特征欠采样` line may appear.
    """
    ticket, summary = _run_main(tmp_path, monkeypatch)
    stdout = capsys.readouterr().out

    assert INTRADAY_5M_UNDERSAMPLED_KEY not in ticket
    assert INTRADAY_5M_UNDERSAMPLED_KEY not in summary
    assert "5m 日内特征欠采样" not in stdout
    # ... while the pre-existing gate block is untouched on this path.
    assert "intraday_gate_status" in ticket and "intraday_gate_status" in summary


def test_undersampled_5m_day_reaches_the_ticket_and_the_summary(tmp_path, monkeypatch, capsys):
    """5m ON with one 39-bar session: ticket + summary carry count/date/bars, operator sees it.

    `load_intraday_5m_universe` is monkeypatched (the loader's own three-tier pipeline is
    covered elsewhere); everything downstream -- enrichment, the warning, the report, the
    ticket row, `summary.json` -- is the real production code path.
    """
    import common.intraday_features as intraday_features

    days = [pd.Timestamp(d) for d in ("2024-05-08", "2024-05-09", "2024-05-10")]
    sessions = _five_minute_panel(days, [48, 48, 39])  # 2024-05-10 is 缺根日
    universe_5m = {"600000.SH": sessions.copy(), "600036.SH": sessions.copy()}
    calls = []

    def _fake_loader(symbols, **kwargs):
        calls.append(list(symbols))
        return {sym: df.copy() for sym, df in universe_5m.items() if sym in list(symbols)}

    monkeypatch.setattr(intraday_features, "load_intraday_5m_universe", _fake_loader)

    with pytest.warns(intraday_features.IntradayIncompleteWarning):
        ticket, summary = _run_main(
            tmp_path, monkeypatch, extra_argv=("--enable-intraday-5m",)
        )
    stdout = capsys.readouterr().out

    assert calls, "the 5m loader was never consulted with --enable-intraday-5m"
    expected = {"count": 2}
    for payload, where in ((ticket, "ticket"), (summary, "summary.json")):
        block = payload[INTRADAY_5M_UNDERSAMPLED_KEY]
        assert block["count"] == expected["count"], where
        assert block["symbol_days"] == [
            {"symbol": "600000.SH", "date": "2024-05-10", "bars": 39},
            {"symbol": "600036.SH", "date": "2024-05-10", "bars": 39},
        ], where
    # ... and the operator read it, in the file's own warning idiom.
    assert "[WARN] 5m 日内特征欠采样" in stdout
    assert "600000.SH 2024-05-10: 39/48 bars" in stdout
    assert INTRADAY_5M_UNDERSAMPLED_KEY in stdout
