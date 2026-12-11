"""(`DA1`) Observation-layer sub-strategy attribution must consume the ENGINE's params.

WHY THIS FILE EXISTS
--------------------
`docs/development_plan.md` §2.44 (`DA1`): the blend engine calls
`template.generate_weights(universe, _gen_params)` (`scripts/run_live_strategy.py:9250`)
where `_gen_params = dict(params)` plus the transient side-channel keys the engine needs
(`market`, `chan_vaa_canary_bars`, `risk_book_source="caller_book"`, `live_book`, ...).
The observation layer that WRITES `detail_reason.dimension_signals` (`:9896-9928`) used to
call `template.get_sub_strategies(universe, params)` / `s_strat.generate_weights(universe,
params)` with the RAW `params`, i.e. a different input set for the same sub-strategy class
in the same run.

The measured consequence (archived 2026-12-10 `chan_four_state_blend` ticket): the VAA
leg re-derived its regime without `market` / `chan_vaa_canary_bars`, degraded to a
defensive bucket, and recorded `601919.SH -> chan_vaa_compound = 0.0` while the SAME leg
recorded `0.1667` for the two BUYs in the same ticket. The engine's own weights were fine
-- only the attribution input was wrong.

THE CONTRACT PINNED HERE
------------------------
1. The engine call site and the observation-layer call site receive the SAME mapping:
   one object, identical key set, identical values. `obs_params` is an alias, not a copy.
2. The deliberate NON-change: `resolve_param(params, "weighting_mode", ...)` keeps the
   RAW `params` (that resolver is pure and the engine uses the same raw input for it).
3. FAIL CLOSED: if the engine params lack `market`, the observation block must RAISE. The
   `assert` therefore has to sit BEFORE the block's `try:` -- an `assert` inside the
   `try` would be swallowed by `except Exception: pass` and the run would silently go back
   to recording pseudo-zeros.

HOW THE PRODUCTION CODE IS EXERCISED (no hooks added to production code)
-----------------------------------------------------------------------
The observation block is not a function, so it cannot be called directly and this file
must not refactor it into one (that would be a production change beyond DA1). Instead the
block's SOURCE -- the `if hasattr(template, "get_sub_strategies"):` statement, located by
AST and read from the real file -- is compiled and `exec`'d against spy objects that record
which params object each production call hands over. The code under test is literally the
file's own text; no copy of the logic is maintained here. The block's own first two
statements are pinned by structure (alias, then the fail-closed `assert`, then the `try`),
so "the assert slid inside the try" cannot pass unnoticed.

100% offline (AGENTS Rule 1): no provider, no network, no cache -- stubs only.
"""

import ast
import os
import sys
import textwrap

import pandas as pd

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

_RUNNER_PATH = os.path.join(_REPO_ROOT, "scripts", "run_live_strategy.py")

#: The transient keys the engine needs and the observation layer used to lack. Kept as a
#: literal so the test does not import the runner (import cost) just to read a constant.
_ENGINE_ONLY_KEYS = ("market", "chan_vaa_canary_bars", "risk_book_source", "live_book")


def _observation_block() -> ast.If:
    """The `if hasattr(template, "get_sub_strategies"):` statement inside `main`.

    Located structurally (assert-found, no line numbers), so later edits above the block
    cannot silently point this test at the wrong code.
    """
    with open(_RUNNER_PATH, "r", encoding="utf-8") as handle:
        source = handle.read()
    tree = ast.parse(source, filename=_RUNNER_PATH)

    main_fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    for node in main_fn.body:
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Call)
            and getattr(node.test.func, "id", "") == "hasattr"
            and len(node.test.args) == 2
            and getattr(node.test.args[0], "id", "") == "template"
            and getattr(node.test.args[1], "value", "") == "get_sub_strategies"
        ):
            return node
    raise AssertionError("DA1: observation block (`hasattr(template, 'get_sub_strategies')`) not found")


def _observation_segment() -> str:
    """Source of the observation block, read from the real file."""
    with open(_RUNNER_PATH, "r", encoding="utf-8") as handle:
        lines = handle.read().splitlines(keepends=True)
    node = _observation_block()
    return textwrap.dedent("".join(lines[node.lineno - 1 : node.end_lineno]))


class _RecordingTemplate:
    """Blend-template spy: records the params object it is handed, per call site."""

    def __init__(self, sub_strats):
        self._sub_strats = sub_strats
        self.calls = []

    def get_sub_strategies(self, universe, params):
        self.calls.append(("get_sub_strategies", params))
        return self._sub_strats

    def resolve_param(self, params, name, default, cast):
        self.calls.append(("resolve_param", params))
        return default


class _RecordingSubStrategy:
    """Leaf-leg spy: returns a one-row sparse weights frame and records its params."""

    def __init__(self, name, symbol="601919.SH"):
        self.name = name
        self.symbol = symbol
        self.calls = []

    def generate_weights(self, universe, params):
        self.calls.append(("generate_weights", params))
        return pd.DataFrame(
            {self.symbol: [0.1667]},
            index=[pd.Timestamp("2026-12-10")],
        )


def _exec_block(gen_params, params, template, universe, latest_rows=None):
    """Execute the REAL observation block source against the given stubs."""
    namespace = {
        "pd": pd,
        "np": __import__("numpy"),
        "template": template,
        "universe": universe,
        "params": params,
        "_gen_params": gen_params,
        # (DA2) the block now reads the leg state at the blend's own instruction date, so it
        # needs the engine's already-dropped `rebalances` frame plus the two audit labels.
        # A one-row 2026-12-10 instruction keeps this DA1 test's expected values unchanged.
        "rebalances": pd.DataFrame(
            {"601919.SH": [0.1667]}, index=[pd.Timestamp("2026-12-10")]
        ),
        "_dim_signals_as_of": None,
        "_dim_signals_row_dates": {},
        "sub_strategy_weights_by_symbol": {},
        "_sub_strategy_classes": None,
        "_effective_weighting_mode": None,
        "latest_rebalance_rows": latest_rows or (lambda frame: frame),
        "Dict": dict,
        "Optional": type(None),
    }
    segment = _observation_segment()
    code = compile(segment, _RUNNER_PATH, "exec")
    exec(code, namespace)  # noqa: S102 - executes the file's own block, not test logic
    return namespace


def _engine_params(payload):
    """The engine's `_gen_params` shape: raw params plus the transient keys."""
    gen = dict(payload)
    gen["market"] = "china"
    gen["chan_vaa_canary_bars"] = {"000300.SH": pd.DataFrame({"Close": [1.0]})}
    gen["risk_book_source"] = "caller_book"
    gen["live_book"] = {"601919.SH": {"cost": 18.19, "peak": 19.0}}
    return gen


def test_engine_and_observation_calls_receive_the_same_params_object():
    """The one-object contract: engine `_gen_params` is what every observation leg sees."""
    raw = {"cfsb_vaa_weight": 0.4, "blend_weighting_mode": "regime_ic_ir_hybrid"}
    gen = _engine_params(raw)
    sub = _RecordingSubStrategy("chan_vaa_compound")
    template = _RecordingTemplate({"chan_vaa_compound": sub})

    namespace = _exec_block(gen, raw, template, universe={"601919.SH": object()})

    # 1. the observation layer's own alias is the engine mapping, not a copy
    assert namespace["obs_params"] is gen
    assert list(namespace["obs_params"].keys()) == list(gen.keys())
    assert namespace["obs_params"] == gen

    # 2. both attribution call sites were handed that exact object (identity, not equality)
    assert [name for name, _ in template.calls] == ["get_sub_strategies", "resolve_param"]
    assert template.calls[0][1] is gen
    assert template.calls[1][1] is raw  # pinned separately: the pure mode resolver keeps raw
    assert [name for name, _ in sub.calls] == ["generate_weights"]
    assert sub.calls[0][1] is gen
    for key in _ENGINE_ONLY_KEYS:
        assert key in sub.calls[0][1]

    # 3. the raw `params` object was never mutated by the observation layer (the engine's
    #    input must stay byte-identical: DA1 is an attribution fix, never a sizing one)
    assert raw == {"cfsb_vaa_weight": 0.4, "blend_weighting_mode": "regime_ic_ir_hybrid"}

    # 4. attribution is recorded from the leg's own frame (semantics unchanged)
    assert namespace["sub_strategy_weights_by_symbol"]["601919.SH"] == {
        "chan_vaa_compound": 0.1667
    }


def test_weighting_mode_resolver_deliberately_keeps_raw_params():
    """`:9915-9917` is NOT part of DA1: the pure resolver keeps the raw `params`."""
    raw = {"blend_weighting_mode": "regime_ic_ir_hybrid"}
    gen = _engine_params(raw)
    sub = _RecordingSubStrategy("chan_three_type")
    template = _RecordingTemplate({"chan_three_type": sub})

    _exec_block(gen, raw, template, universe={"601919.SH": object()})

    resolve_calls = [p for name, p in template.calls if name == "resolve_param"]
    assert resolve_calls == [raw]
    assert resolve_calls[0] is not gen


def test_missing_market_fails_closed_instead_of_recording_pseudo_zeros():
    """Fail-closed: no `market` in the engine params => the observation path RAISES.

    This is the regression that keeps the `assert` OUTSIDE the block's `try: ... except
    Exception: pass`. If it slid inside, the exception would be swallowed and
    `sub_strategy_weights_by_symbol` would be populated from a degraded re-computation --
    exactly the archived defect. The spy therefore also asserts it was never called.
    """
    raw = {"cfsb_vaa_weight": 0.4}
    gen = {"cfsb_vaa_weight": 0.4}  # engine params WITHOUT `market`
    sub = _RecordingSubStrategy("chan_vaa_compound")
    template = _RecordingTemplate({"chan_vaa_compound": sub})

    try:
        _exec_block(gen, raw, template, universe={"601919.SH": object()})
    except AssertionError as exc:
        assert "market" in str(exc)
    else:  # pragma: no cover - the defect this test exists to prevent
        raise AssertionError(
            "observation layer silently degraded without `market`: the assert is inside "
            "the block's try/except and is being swallowed"
        )

    assert template.calls == [], "sub-strategies were enumerated before the fail-closed check"
    assert sub.calls == []


def test_block_source_reads_engine_params_at_both_call_sites():
    """Static companion: both call sites name `obs_params`; the raw `params` is gone.

    Cheap guard against a future edit reverting one of the two call sites while the other
    still passes -- which would re-introduce a same-run, two-inputs split.
    """
    segment = _observation_segment()
    assert "template.get_sub_strategies(universe, obs_params)" in segment
    assert "s_strat.generate_weights(universe, obs_params)" in segment
    assert "get_sub_strategies(universe, params)" not in segment
    assert "generate_weights(universe, params)" not in segment


def test_block_head_is_alias_then_assert_then_try():
    """Structure: the fail-closed `assert` sits BEFORE the block's swallowing `try`.

    The block ends in `except Exception: pass`. An `assert` placed inside that `try` would
    be caught and the run would continue with a degraded attribution -- the archived
    defect. This pins the statement ORDER, which the behavioural test above also depends on.
    """
    node = _observation_block()
    head = node.body[:3]
    assert len(head) == 3, "DA1: expected alias + assert + try at the top of the block"

    alias = head[0]
    assert isinstance(alias, ast.Assign)
    assert [getattr(t, "id", None) for t in alias.targets] == ["obs_params"]
    assert isinstance(alias.value, ast.Name) and alias.value.id == "_gen_params", (
        "DA1: obs_params must ALIAS `_gen_params` (one object), never a copy"
    )

    guard = head[1]
    assert isinstance(guard, ast.Assert), "DA1: the fail-closed check must be an `assert`"
    assert "'market'" in ast.unparse(guard.test)

    assert isinstance(head[2], ast.Try), "DA1: alias/assert must be OUTSIDE the try"
    assert any(isinstance(h, ast.ExceptHandler) for h in head[2].handlers)

