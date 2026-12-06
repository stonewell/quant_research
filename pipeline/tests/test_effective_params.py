"""AT8 -- `effective_params.json` provenance layer (offline, synthetic, no network).

The artifact answers "what did this live run really use?" for the parameters the
runner RE-RESOLVES at run time, as a ``{declared, resolved, source}`` triple per
parameter, plus two run-level discrete facts (instantiated sub-strategy classes,
effective blend weighting mode). It is a READ-ONLY projection of
``strategy_dumps/*.json``: these tests pin the pure builder, the strict-JSON rule,
the dump-hash helper (including its explicit ``"MISSING"`` sentinel) and the fact
that building a snapshot never writes the dump it projects.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import pathlib

import numpy as np
import pytest

from common.effective_params import (
    SOURCE_CONFIG,
    SOURCE_DEFAULT,
    SOURCE_DUMP,
    SOURCE_OVERRIDE,
    VALID_SOURCES,
    build_effective_params,
    finite,
    param_entry,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

EXPECTED_TOP_LEVEL_KEYS = {
    "strategy_id",
    "strategy_version",
    "base_version",
    "config_source",
    "strategy_dump_sha256",
    "as_of",
    "run_id",
    "params",
    "sub_strategy_classes",
    "effective_weighting_mode",
    "read_only_projection",
}


def _payload(**overrides):
    kwargs = dict(
        strategy_id="chan_four_state_blend",
        strategy_version="1.8.0",
        base_version="2.0.0",
        config_source="pipeline/research_strategy/results/strategy_dumps/chan_four_state_blend_strategy.json",
        strategy_dump_sha256="0" * 64,
        as_of="2026-11-06",
        run_id="2026-11-06_101500",
        params={},
        sub_strategy_classes={"core": "ChanFourStateExecutionStrategy"},
        effective_weighting_mode="regime_ic_ir_hybrid",
    )
    kwargs.update(overrides)
    return build_effective_params(**kwargs)


def test_build_effective_params_shape():
    payload = _payload(
        params={"min_holding_bars": param_entry(2, 3, SOURCE_DUMP)},
    )
    assert set(payload) == EXPECTED_TOP_LEVEL_KEYS
    assert payload["read_only_projection"] is True
    assert payload["strategy_id"] == "chan_four_state_blend"
    assert payload["params"]["min_holding_bars"] == {
        "declared": 2,
        "resolved": 3,
        "source": "dump",
    }
    assert payload["sub_strategy_classes"] == {"core": "ChanFourStateExecutionStrategy"}
    assert payload["effective_weighting_mode"] == "regime_ic_ir_hybrid"


def test_param_entry_declared_neq_resolved_both_nonempty():
    entry = param_entry(0.25, 0.30, SOURCE_DUMP)
    assert entry["declared"] == 0.25
    assert entry["resolved"] == 0.30
    assert entry["declared"] != entry["resolved"]
    # The point of the artifact: the two are preserved SEPARATELY, never collapsed.
    assert isinstance(entry["declared"], float) and isinstance(entry["resolved"], float)


def test_source_enum_validity():
    for source in (SOURCE_DEFAULT, SOURCE_CONFIG, SOURCE_DUMP, SOURCE_OVERRIDE):
        assert param_entry(None, 1, source)["source"] == source
    assert set(VALID_SOURCES) == {"default", "config", "dump", "override"}
    for bad in ("", "DEFAULT", "dumps", None, 7):
        with pytest.raises(ValueError):
            param_entry(None, 1, bad)
    with pytest.raises(ValueError):
        build_effective_params(
            strategy_id="x",
            strategy_version="1.0.0",
            base_version=None,
            config_source=None,
            strategy_dump_sha256="MISSING",
            as_of="2026-11-06",
            run_id="r",
            params={"bogus": {"declared": None, "resolved": 1, "source": "dumps"}},
        )


# ---------------------------------------------------------------------------
# Dump hashing -- the helper lives in the runner because it READS a file; the
# projection module itself stays pure.
# ---------------------------------------------------------------------------
def _dump_sha_helper():
    from scripts.run_live_strategy import effective_params_dump_sha256

    return effective_params_dump_sha256


def test_sha256_matches_actual_dump_bytes(tmp_path):
    dump_bytes = b'{"template_name": "chan_four_state_blend", "params": {"cfsb_inertia_relative_ratio": 0.30}}'
    dump = tmp_path / "chan_four_state_blend_strategy.json"
    dump.write_bytes(dump_bytes)
    expected = hashlib.sha256(dump_bytes).hexdigest()

    helper = _dump_sha_helper()
    assert helper(str(dump)) == expected
    # A repo-relative descriptor resolves against `repo_root` the same way.
    assert helper(str(dump), str(tmp_path.parent)) != "MISSING"
    assert helper(dump.name, str(tmp_path)) == expected

    payload = _payload(config_source=str(dump), strategy_dump_sha256=helper(str(dump)))
    assert payload["strategy_dump_sha256"] == expected
    assert len(payload["strategy_dump_sha256"]) == 64


def test_projection_never_writes_dump(tmp_path):
    dump_bytes = b'{"template_name": "x", "params": {"cfsb_inertia_relative_ratio": 0.30}}'
    dump = tmp_path / "x_strategy.json"
    dump.write_bytes(dump_bytes)
    before_stat = os.stat(dump)

    helper = _dump_sha_helper()
    payload = _payload(config_source=str(dump), strategy_dump_sha256=helper(str(dump)))
    out = tmp_path / "effective_params.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)

    after_stat = os.stat(dump)
    assert dump.read_bytes() == dump_bytes
    assert after_stat.st_mtime_ns == before_stat.st_mtime_ns
    assert after_stat.st_size == before_stat.st_size


def test_missing_dump_explicit_missing(tmp_path):
    helper = _dump_sha_helper()
    assert helper(None) == "MISSING"
    assert helper("") == "MISSING"
    # `strategies_config.json:` entries and static templates have no dump artifact.
    assert helper("strategies_config.json:chan_four_state_blend") == "MISSING"
    assert helper("static_template:equal_weight") == "MISSING"
    # A path that does not exist is MISSING, never a fabricated hash.
    assert helper(str(tmp_path / "nope.json")) == "MISSING"
    assert helper("pipeline/research_strategy/results/strategy_dumps/nope.json") == "MISSING"

    payload = _payload(config_source="static_template:equal_weight", strategy_dump_sha256="MISSING")
    assert payload["strategy_dump_sha256"] == "MISSING"


def test_storage_whitelist_contains_filename():
    """Parse `web/livetrading/storage.py` with `ast`.

    Importing the web module would pull `fastapi`/`pydantic` into the pipeline venv
    (a different environment by design), so the two literals are read from source.

    AT8 fix: provenance is written BEFORE the ticket, so it proves only that Stage 2
    STARTED. It must keep the directory listable (`is_run_dir`) while staying OUT of
    `has_stage2_artifact` -- otherwise a run that refuses/crashes after the provenance
    write would be trusted as a completed Stage-2 round.
    """
    source = REPO_ROOT / "web" / "livetrading" / "storage.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in ("is_run_dir", "has_stage2_artifact"):
            found[node.name] = {
                child.value
                for child in ast.walk(node)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)
            }
    assert found["is_run_dir"], "is_run_dir not found in storage.py"
    assert found["has_stage2_artifact"], "has_stage2_artifact not found in storage.py"
    assert "effective_params.json" in found["is_run_dir"]
    assert "effective_params.json" not in found["has_stage2_artifact"]


def test_strict_json_roundtrip():
    payload = _payload(
        params={
            "min_holding_bars": param_entry(2, 3, SOURCE_DUMP),
            # Non-finite numerics are coerced to None by `param_entry`/`finite`, so the
            # strict dump below cannot raise on NaN/Infinity.
            "vol_model": param_entry(None, np.nan, SOURCE_DEFAULT),
            "inertia_relative_ratio": param_entry(None, np.inf, SOURCE_DEFAULT),
        },
        strategy_dump_sha256="MISSING",
    )
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    assert "NaN" not in text and "Infinity" not in text
    assert json.loads(text) == payload
    assert payload["params"]["vol_model"]["resolved"] is None
    assert payload["params"]["inertia_relative_ratio"]["resolved"] is None


def test_wq_alpha_id_regression_shape():
    """The bare-name `resolve_param` collision: global default, NOT `config` provenance.

    `StrategyConfig.wq_alpha_id=101` leaks through the bare-name fallback, so the
    declaration is absent (`None`) and the origin is the global DEFAULT -- calling it
    `config` would misattribute it to `strategies_config.json`.
    """
    entry = param_entry(None, 101, SOURCE_DEFAULT)
    assert entry == {"declared": None, "resolved": 101, "source": "default"}
    assert json.dumps(entry) == '{"declared": null, "resolved": 101, "source": "default"}'
    assert type(entry["resolved"]) is int


def test_inertia_relative_ratio_declared_null_resolved():
    """Incident-2 anchor: declared bare key is null; the prefixed dump key supplied 0.30."""
    entry = param_entry(None, 0.30, SOURCE_DUMP)
    assert entry["declared"] is None
    assert entry["resolved"] == 0.30
    assert entry["source"] == "dump"
    text = json.dumps(entry, allow_nan=False)
    assert json.loads(text) == {"declared": None, "resolved": 0.30, "source": "dump"}
    assert "null" in text


def test_numpy_scalars_coerced():
    entry = param_entry(np.float64(0.25), np.float64(0.30), SOURCE_DUMP)
    assert type(entry["declared"]) is float
    assert type(entry["resolved"]) is float
    int_entry = param_entry(np.int64(2), np.int64(3), SOURCE_DUMP)
    assert type(int_entry["declared"]) is int
    assert type(int_entry["resolved"]) is int
    # The whole payload must be strict-JSON safe after coercion.
    payload = _payload(params={"p": entry, "q": int_entry})
    json.dumps(payload, allow_nan=False)


def test_finite_guard_nonfinite_to_none():
    assert finite(np.nan) is None
    assert finite(np.inf) is None
    assert finite(-np.inf) is None
    assert finite(float("nan")) is None
    assert finite(float("inf")) is None
    assert finite(0.30) == 0.30
    assert param_entry(np.nan, np.inf, SOURCE_DEFAULT) == {
        "declared": None,
        "resolved": None,
        "source": "default",
    }
    assert param_entry(-np.inf, np.nan, SOURCE_DUMP)["declared"] is None


# ---------------------------------------------------------------------------
# End-to-end: the ONE mandatory ordering invariant of the caller.
# `scripts/run_live_strategy.main()` freezes `declared_params = dict(params)` BEFORE
# it writes the resolved `params["min_entry_bars"]` / `params["guard_latency_bars"]`
# back into the same dict. Reading "declared" after that mutation would report the
# RESOLVED value as if the strategy had declared it -- the exact failure this test
# pins. It drives the real `main()` offline (synthetic provider, pinned past session,
# no network) with a static template whose strategy file declares 5 and a
# `--min-entry-bars 3` override.
# ---------------------------------------------------------------------------
def test_main_declared_is_frozen_not_mutated(tmp_path, monkeypatch):
    import scripts.run_live_strategy as runner

    # `equal_weight` is a static basket template: no dump-version axis to satisfy and
    # no blend sub-strategies, so the run is ~1s and fully deterministic.
    strategy_file = tmp_path / "strategy.json"
    strategy_file.write_text(
        json.dumps(
            {"template_name": "equal_weight", "params": {"min_entry_bars": 5}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "run"

    # A pinned PAST session is a replay (window gate skipped by design), which keeps the
    # test independent of the host clock and of the market session.
    monkeypatch.delenv("LIVETRADING_PREFER_INSTANCE_STATE", raising=False)
    runner.main(
        [
            "--strategy-file",
            str(strategy_file),
            "--data-provider",
            "synthetic",
            "--as-of-date",
            "2026-11-06",
            "--output-dir",
            str(out_dir),
            "--min-entry-bars",
            "3",
        ]
    )

    artifact = out_dir / "effective_params.json"
    assert artifact.is_file(), "the provenance artifact must still be written"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    entry = payload["params"]["min_entry_bars"]
    # Under the bug (`declared` read AFTER `params["min_entry_bars"] = 3`) both would be 3.
    assert entry["declared"] == 5
    assert entry["resolved"] == 3
    assert entry["source"] == SOURCE_OVERRIDE
    # Atomic write (Fix 3): the temp file must never survive a successful write.
    assert not (out_dir / "effective_params.json.tmp").exists()


# ---------------------------------------------------------------------------
# AT10: single-source latency clamp, orphan .tmp cleanup, 3-state summary status
# ---------------------------------------------------------------------------


def test_at10_normalize_guard_latency_bars_and_cli_override_single_source():
    """Single-source latency normalization clamps <=0 to 1 and drives provenance override checks."""
    from common.effective_params import (
        MIN_GUARD_LATENCY_BARS,
        normalize_guard_latency_bars,
        resolve_cli_latency_override,
    )

    assert MIN_GUARD_LATENCY_BARS == 1
    assert normalize_guard_latency_bars(0) == 1
    assert normalize_guard_latency_bars(-5) == 1
    assert normalize_guard_latency_bars(3) == 3

    # (a) `--min-entry-bars 0` clamps to 1 and matches resolved=1 -> override True
    cli_val, is_override = resolve_cli_latency_override(
        {"--min-entry-bars"},
        min_entry_bars_arg=0,
        guard_latency_bars_arg=2,
        resolved_guard_latency_bars=1,
    )
    assert (cli_val, is_override) == (1, True)

    # (b) `--min-entry-bars -3` clamps to 1, but dump won with resolved=4 -> override False
    cli_val, is_override = resolve_cli_latency_override(
        {"--min-entry-bars"},
        min_entry_bars_arg=-3,
        guard_latency_bars_arg=2,
        resolved_guard_latency_bars=4,
    )
    assert (cli_val, is_override) == (1, False)

    # (c) `--guard-latency-bars` explicit flag with None uses default_guard_latency=2
    cli_val, is_override = resolve_cli_latency_override(
        {"--guard-latency-bars"},
        min_entry_bars_arg=None,
        guard_latency_bars_arg=None,
        resolved_guard_latency_bars=2,
    )
    assert (cli_val, is_override) == (2, True)

    # (d) No explicit CLI flag -> (None, False)
    assert resolve_cli_latency_override(
        set(),
        min_entry_bars_arg=None,
        guard_latency_bars_arg=2,
        resolved_guard_latency_bars=2,
    ) == (None, False)

    # (e) Structural AST check: `resolve_min_entry_bars` and `main()` provenance share the helpers
    import inspect
    import scripts.run_live_strategy as runner

    resolve_src = inspect.getsource(runner.resolve_min_entry_bars)
    assert "normalize_guard_latency_bars(" in resolve_src
    assert "max(1, int(" not in resolve_src

    main_src = inspect.getsource(runner.main)
    assert "resolve_cli_latency_override(" in main_src


def test_at10_cleanup_orphan_effective_params_tmp_preserves_final_file(tmp_path):
    """`cleanup_orphan_effective_params_tmp` deletes only `.tmp`, never touches final JSON."""
    import scripts.run_live_strategy as runner

    final_file = tmp_path / "effective_params.json"
    tmp_file = tmp_path / "effective_params.json.tmp"
    final_file.write_text('{"strategy_id": "equal_weight", "params": {}}', encoding="utf-8")

    # No orphan -> False
    assert runner.cleanup_orphan_effective_params_tmp(str(tmp_path)) is False
    assert final_file.is_file()

    # Orphan present -> True, removed, final untouched
    tmp_file.write_text('{"partial": true', encoding="utf-8")
    assert runner.cleanup_orphan_effective_params_tmp(str(tmp_path)) is True
    assert not tmp_file.exists()
    assert final_file.read_text(encoding="utf-8") == '{"strategy_id": "equal_weight", "params": {}}'


def _at10_run_args(tmp_path, out_dir):
    strategy_file = tmp_path / "strategy_at10.json"
    strategy_file.write_text(
        json.dumps(
            {"template_name": "equal_weight", "params": {"min_entry_bars": 2}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return [
        "--strategy-file",
        str(strategy_file),
        "--data-provider",
        "synthetic",
        "--as-of-date",
        "2026-11-06",
        "--output-dir",
        str(out_dir),
    ]


def test_at10_summary_effective_params_status_three_states(tmp_path, monkeypatch):
    """Verify all three `summary.json['effective_params_status']` outcomes offline in `tmp_path`:
    CAPTURED (plus orphan `.tmp` cleanup), CAPTURE_FAILED (non-blocking), and NOT_CAPTURED (early return).
    """
    import pandas as pd
    import scripts.run_live_strategy as runner
    from common.allocation_templates import EqualWeightAllocation
    from common.effective_params import (
        STATUS_CAPTURED,
        STATUS_CAPTURE_FAILED,
        STATUS_NOT_CAPTURED,
    )

    monkeypatch.delenv("LIVETRADING_PREFER_INSTANCE_STATE", raising=False)

    # 1. CAPTURED: pre-seeded orphan `.tmp` is cleaned and status becomes CAPTURED
    out_ok = tmp_path / "run_captured"
    out_ok.mkdir()
    (out_ok / "effective_params.json.tmp").write_text("stale_orphan", encoding="utf-8")
    runner.main(_at10_run_args(tmp_path, out_ok))

    assert (out_ok / "effective_params.json").is_file()
    assert not (out_ok / "effective_params.json.tmp").exists()
    summary_ok = json.loads((out_ok / "summary.json").read_text(encoding="utf-8"))
    assert summary_ok["effective_params_status"] == STATUS_CAPTURED

    # 2. CAPTURE_FAILED: `_write_effective_params` returns None -> order path still succeeds
    out_fail = tmp_path / "run_failed"
    with monkeypatch.context() as mp:
        mp.setattr(runner, "_write_effective_params", lambda _out_dir, _payload: None)
        runner.main(_at10_run_args(tmp_path, out_fail))

    assert not (out_fail / "effective_params.json").exists()
    assert (out_fail / "live_trading_ticket.json").is_file()
    summary_fail = json.loads((out_fail / "summary.json").read_text(encoding="utf-8"))
    assert summary_fail["effective_params_status"] == STATUS_CAPTURE_FAILED

    # 3. NOT_CAPTURED: early return before capture point (`rebalances.empty`)
    out_early = tmp_path / "run_early"
    with monkeypatch.context() as mp:
        def _empty_weights(self, universe, params=None):
            dates = next(iter(universe.values())).index
            return pd.DataFrame(index=dates, columns=list(universe.keys()), dtype=float)

        mp.setattr(EqualWeightAllocation, "generate_weights", _empty_weights)
        runner.main(_at10_run_args(tmp_path, out_early))

    assert not (out_early / "effective_params.json").exists()
    summary_early = json.loads((out_early / "summary.json").read_text(encoding="utf-8"))
    assert summary_early["effective_params_status"] == STATUS_NOT_CAPTURED


def test_at11_explicit_cli_latency_flags_override_dump_pinned_values(tmp_path, monkeypatch):
    """AT11: explicit `--guard-latency-bars`, `--entry-confirm-bars`, `--exit-confirm-bars`
    must override dump-pinned `cfsb_min_entry_bars` / `guard_latency_bars` and record `source='override'`,
    while omitting them preserves `source='dump'`.
    """
    import scripts.run_live_strategy as runner

    monkeypatch.delenv("LIVETRADING_PREFER_INSTANCE_STATE", raising=False)
    strategy_file = tmp_path / "cfsb_dump.json"
    strategy_file.write_text(
        json.dumps(
            {
                "template_name": "equal_weight",
                "params": {"cfsb_min_entry_bars": 2, "guard_latency_bars": 2},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def _run_with_flags(sub_dir, extra_flags):
        out_dir = tmp_path / sub_dir
        runner.main(
            [
                "--strategy-file",
                str(strategy_file),
                "--data-provider",
                "synthetic",
                "--as-of-date",
                "2026-11-06",
                "--output-dir",
                str(out_dir),
                *extra_flags,
            ]
        )
        return json.loads((out_dir / "effective_params.json").read_text(encoding="utf-8"))

    # 1. No explicit flag -> dump wins, source="dump"
    ep_dump = _run_with_flags("dump_only", [])
    assert ep_dump["params"]["guard_latency_bars"]["declared"] == 2
    assert ep_dump["params"]["guard_latency_bars"]["resolved"] == 2
    assert ep_dump["params"]["guard_latency_bars"]["source"] == SOURCE_DUMP
    assert ep_dump["params"]["min_entry_bars"]["resolved"] == 2
    assert ep_dump["params"]["min_entry_bars"]["source"] == SOURCE_DUMP

    # 2. Explicit --guard-latency-bars 5 -> overrides dump, source="override"
    ep_guard = _run_with_flags("override_guard", ["--guard-latency-bars", "5"])
    assert ep_guard["params"]["guard_latency_bars"]["declared"] == 2
    assert ep_guard["params"]["guard_latency_bars"]["resolved"] == 5
    assert ep_guard["params"]["guard_latency_bars"]["source"] == SOURCE_OVERRIDE
    assert ep_guard["params"]["min_entry_bars"]["resolved"] == 5
    assert ep_guard["params"]["min_entry_bars"]["source"] == SOURCE_OVERRIDE

    # 3. Explicit --entry-confirm-bars 4 -> overrides dump, source="override"
    ep_entry = _run_with_flags("override_entry", ["--entry-confirm-bars", "4"])
    assert ep_entry["params"]["guard_latency_bars"]["resolved"] == 4
    assert ep_entry["params"]["guard_latency_bars"]["source"] == SOURCE_OVERRIDE

    # 4. Explicit --exit-confirm-bars 3 -> overrides dump, source="override"
    ep_exit = _run_with_flags("override_exit", ["--exit-confirm-bars", "3"])
    assert ep_exit["params"]["guard_latency_bars"]["resolved"] == 3
    assert ep_exit["params"]["guard_latency_bars"]["source"] == SOURCE_OVERRIDE


def test_at11_rule10_lifecycle_decision_delta_on_synthetic_fixture(tmp_path, monkeypatch):
    """AT11 Rule 10 probe: overriding dump `cfsb_min_entry_bars=2` with `--guard-latency-bars 5`
    produces a real, observable lifecycle/order delta on a 2-bar entry signal.
    """
    import pandas as pd
    import scripts.run_live_strategy as runner
    from common.allocation_templates import EqualWeightAllocation

    monkeypatch.delenv("LIVETRADING_PREFER_INSTANCE_STATE", raising=False)
    strategy_file = tmp_path / "cfsb_dump.json"
    strategy_file.write_text(
        json.dumps(
            {
                "template_name": "equal_weight",
                "params": {"cfsb_min_entry_bars": 2},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Emit target weight 0.25 on the last 2 bars only (confirms at latency=2, held back at latency=5)
    def _two_bar_entry_weights(self, universe, params=None):
        dates = next(iter(universe.values())).index
        cols = list(universe.keys())
        df = pd.DataFrame(0.0, index=dates, columns=cols, dtype=float)
        if len(dates) >= 2 and cols:
            df.iloc[-2:, 0] = 0.25
        return df

    monkeypatch.setattr(EqualWeightAllocation, "generate_weights", _two_bar_entry_weights)

    univ_file = tmp_path / "univ.txt"
    univ_file.write_text("600519.SH\n", encoding="utf-8")
    holdings_file = tmp_path / "holdings.json"
    holdings_file.write_text("{}", encoding="utf-8")
    state_file = tmp_path / "account_state.json"
    state_file.write_text(
        json.dumps(
            {
                "lifecycle_states": {
                    "600519.SH": {
                        "symbol": "600519.SH",
                        "state": "FLAT",
                        "entry_streak": 1,
                        "exit_streak": 0,
                        "held_bars": 0,
                        "cooldown_remaining": 0,
                        "current_weight": 0.0,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    def _run_case(sub_dir, extra_flags):
        out_dir = tmp_path / sub_dir
        runner.main(
            [
                "--strategy-file",
                str(strategy_file),
                "--universe-file",
                str(univ_file),
                "--data-provider",
                "synthetic",
                "--as-of-date",
                "2026-11-06",
                "--portfolio-value",
                "200000",
                "--current-holdings-file",
                str(holdings_file),
                "--account-state-file",
                str(state_file),
                "--output-dir",
                str(out_dir),
                *extra_flags,
            ]
        )
        return (
            json.loads((out_dir / "effective_params.json").read_text(encoding="utf-8")),
            json.loads((out_dir / "live_trading_ticket.json").read_text(encoding="utf-8")),
        )

    ep_dump, ticket_dump = _run_case("dump_case", [])
    ep_ovr, ticket_ovr = _run_case("override_case", ["--guard-latency-bars", "5"])

    assert ep_dump["params"]["guard_latency_bars"]["resolved"] == 2
    assert ep_dump["params"]["guard_latency_bars"]["source"] == SOURCE_DUMP
    assert ep_ovr["params"]["guard_latency_bars"]["resolved"] == 5
    assert ep_ovr["params"]["guard_latency_bars"]["source"] == SOURCE_OVERRIDE

    buy_dump = [r for r in ticket_dump["orders"] if r["action"] == "BUY"]
    buy_ovr = [r for r in ticket_ovr["orders"] if r["action"] == "BUY"]
    # At latency=2, the 2-bar entry confirms into a BUY; at latency=5, it is still confirming (0 BUYs)
    assert len(buy_dump) >= 1
    assert len(buy_ovr) == 0


