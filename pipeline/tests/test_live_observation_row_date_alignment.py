"""(`DA2`) Observation-layer attribution must be read on the WEIGHT-INSTRUCTION date.

WHY THIS FILE EXISTS
--------------------
`docs/development_plan.md` §2.45 (`DA2`): the ticket's `raw_target_weight` comes from the
blend engine's OWN last instruction row (`scripts/run_live_strategy.py:9251` `rebalances =
latest_rebalance_rows(sparse_weights)` -> `:9257` `current_targets` -> `:10113` `tgt_w` /
`:10129` `raw_tgt_w`), but the observation layer that writes
`detail_reason.dimension_signals` used to read **each leg's own last sparse row** -- a
different date per leg.

The measured consequence (archived 2026-12-10 `chan_four_state_blend` ticket): the blend's
last instruction was 2026-12-07, while `chan_three_type` / `chan_vaa_compound` had already
written 2026-12-10 rows and `chan_four_state` only went as far as 2026-12-04. For
`601919.SH` the legs read `0.0 / 0.0 / 0.0` (explicit zeros on 12-10) although the weight
the ticket carried (`0.1305268268453647`) was written on 12-07, when the legs said
`0.142857 / 0.042857 / 0.0`.

THE CONTRACT PINNED HERE
------------------------
1. Attribution is read from the leg state **as of the blend instruction date**
   (`w_sp.ffill()` then that date), which is the same transform the engine applies
   (`blend_base.py:1473-1478` `reindex(master_index).ffill().fillna(0.0)`).
   Per-leg VALUE semantics are untouched (LV8): still the leg's own raw sparse target,
   never a normalised contribution.
2. `detail_reason.dimension_signals_as_of` = the instruction date (ISO).
3. `detail_reason.dimension_signals_row_dates` = per leg, the date of the leg's last REAL
   sparse row at or before the instruction date -- the row ffill actually carried. A leg
   with an older row is therefore visibly labelled as older, not silently moved to today.
4. Fail closed, never silently degrade: an empty `rebalances` leaves the attribution empty
   and the date label `None`; an empty leg frame skips ONLY that leg.
5. The date comparison itself is never allowed to blank attribution: a tz-aware axis on
   either side is normalised on a COMPARISON COPY, and a leg whose axis cannot be resolved
   warns once on stderr (`[DA2] warning`) and skips only that leg -- the block's outer
   `except Exception: pass` must not be the thing a date bug lands in.
6. The two date labels describe LEG attribution, so rows without any (`BIL` cash sweep and
   any symbol no leg holds) keep the keys but carry `None` / `{}`.

HOW THE PRODUCTION CODE IS EXERCISED (no hooks added to production code)
-----------------------------------------------------------------------
The observation block is not a function, so -- same approach as the `DA1` companion
(`test_live_observation_params_parity.py`) -- its SOURCE is located by AST, read from the
real file, compiled and `exec`'d against stubs. No copy of the logic is maintained here;
the mutation test below edits that very source to prove the assertions discriminate.

100% offline (AGENTS Rule 1): synthetic sparse frames only -- no provider, no network,
no cache, no `data/runs/**`.
"""

import ast
import os
import sys
import textwrap

import pandas as pd

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
_PIPELINE = os.path.join(_REPO_ROOT, "pipeline")
if _PIPELINE not in sys.path:
    sys.path.insert(0, _PIPELINE)

from pipeline.live_signal.lsig.signal import latest_rebalance_rows  # noqa: E402

_RUNNER_PATH = os.path.join(_REPO_ROOT, "scripts", "run_live_strategy.py")

#: The blend's last instruction row is 3 calendar days before the frame's last index row
#: (which is all-NaN, exactly like the archived 2026-12-10 frame).
INSTRUCTION_TS = pd.Timestamp("2026-12-04")
FRAME_END = pd.Timestamp("2026-12-07")
_DAILY = pd.date_range("2026-11-18", FRAME_END, freq="D")


def _observation_block() -> ast.If:
    """The `if hasattr(template, "get_sub_strategies"):` statement inside `main`.

    Located structurally (no line numbers), identical predicate to the `DA1` companion
    test, so later edits above the block cannot point this test at the wrong code.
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
    raise AssertionError("DA2: observation block (`hasattr(template, 'get_sub_strategies')`) not found")


def _observation_segment() -> str:
    """Source of the observation block, read from the real file."""
    with open(_RUNNER_PATH, "r", encoding="utf-8") as handle:
        lines = handle.read().splitlines(keepends=True)
    node = _observation_block()
    return textwrap.dedent("".join(lines[node.lineno - 1 : node.end_lineno]))


class _FixedLeg:
    """Leaf-leg stub: returns a fixed sparse frame, and records how often it was called."""

    def __init__(self, frame):
        self._frame = frame
        self.calls = 0

    def generate_weights(self, universe, params):
        self.calls += 1
        return self._frame.copy()


class _RawLeg:
    """Leaf-leg stub that returns the SAME object, so tz/axis mutation would be visible."""

    def __init__(self, frame):
        self._frame = frame

    def generate_weights(self, universe, params):
        return self._frame


class _BrokenLeg:
    """Leaf-leg stub whose index cannot be parsed as a datetime axis (date-axis failure)."""

    def __init__(self):
        self.calls = 0

    def generate_weights(self, universe, params):
        self.calls += 1
        return pd.DataFrame({"AAA": [0.4], "BBB": [0.1]}, index=["not-a-date"])


class _FixedTemplate:
    """Blend-template stub: exposes the three legs and a pure `resolve_param`."""

    def __init__(self, sub_strats):
        self._sub_strats = sub_strats

    def get_sub_strategies(self, universe, params):
        return self._sub_strats

    def resolve_param(self, params, name, default, cast):
        return default


def _sparse_frame(writes):
    """A sparse-weights frame: NaN on every day except the given rebalance writes."""
    frame = pd.DataFrame(index=_DAILY, columns=["AAA", "BBB"], dtype=float)
    for date, row in writes.items():
        for symbol, value in row.items():
            frame.loc[pd.Timestamp(date), symbol] = value
    return frame


def _blend_frame():
    """The blend's own sparse frame: one real instruction row (12-04), all-NaN after it.

    A row exists on `FRAME_END` but is entirely NaN -- the archived 2026-12-10 shape.
    `main` feeds `latest_rebalance_rows(sparse_weights)` into this block, i.e. the
    already-dropped frame; both forms are returned so the fixture stays explicit.
    """
    writes = {INSTRUCTION_TS: {"AAA": 0.25, "BBB": 0.125}}
    sparse = _sparse_frame(writes)
    sparse.loc[FRAME_END, :] = float("nan")
    return sparse


def _legs():
    """Two legs with a row on the instruction date, one leg that only has an older row."""
    fresh_a = _FixedLeg(
        _sparse_frame(
            {
                INSTRUCTION_TS: {"AAA": 0.2, "BBB": 0.1},
                FRAME_END: {"AAA": 0.0, "BBB": 0.05},
            }
        )
    )
    fresh_b = _FixedLeg(
        _sparse_frame(
            {
                INSTRUCTION_TS: {"AAA": 0.05},  # BBB never written by this leg
                FRAME_END: {"AAA": 0.3},
            }
        )
    )
    stale = _FixedLeg(
        _sparse_frame(
            {
                "2026-11-20": {"AAA": 0.09, "BBB": 0.18},
                "2026-12-01": {"AAA": 0.11, "BBB": 0.22},  # last row BEFORE 12-04
            }
        )
    )
    return {"leg_fresh_a": fresh_a, "leg_fresh_b": fresh_b, "leg_stale": stale}


def _exec_block(
    patch=None,
    rebalances=None,
    legs=None,
    payload=None,
):
    """Execute the REAL observation block source against the stubs.

    `patch=(old, new)` mutates the block's OWN source before compiling it -- used by the
    mutation test to prove the assertions below discriminate on the date axis.
    """
    segment = _observation_segment()
    if patch is not None:
        old, new = patch
        assert old in segment, f"DA2 mutation target not found in block: {old!r}"
        segment = segment.replace(old, new, 1)

    raw = dict(payload or {})
    gen = dict(raw)
    gen["market"] = "china"
    gen["chan_vaa_canary_bars"] = {"000300.SH": pd.DataFrame({"Close": [1.0]})}
    gen["risk_book_source"] = "caller_book"
    gen["live_book"] = {}

    if rebalances is None:
        rebalances = latest_rebalance_rows(_blend_frame())

    sub_strats = _legs() if legs is None else legs
    namespace = {
        "pd": pd,
        "np": __import__("numpy"),
        "sys": sys,
        "template": _FixedTemplate(sub_strats),
        "universe": {"AAA": object(), "BBB": object()},
        "params": raw,
        "_gen_params": gen,
        "rebalances": rebalances,
        "latest_rebalance_rows": latest_rebalance_rows,
        "sub_strategy_weights_by_symbol": {},
        "_sub_strategy_classes": None,
        "_effective_weighting_mode": None,
        "_dim_signals_as_of": None,
        "_dim_signals_row_dates": {},
        "Dict": dict,
        "Optional": type(None),
    }
    code = compile(segment, _RUNNER_PATH, "exec")
    exec(code, namespace)  # noqa: S102 - executes the file's own block, not test logic
    return namespace


def test_values_are_read_at_the_instruction_date_not_each_legs_last_row():
    """(a) recorded values == the leg state on the blend instruction date."""
    namespace = _exec_block()

    recorded = namespace["sub_strategy_weights_by_symbol"]
    assert recorded, "observation block produced nothing (fail-closed path taken unexpectedly)"
    assert recorded["AAA"] == {
        "leg_fresh_a": 0.2,
        "leg_fresh_b": 0.05,
        "leg_stale": 0.11,
    }
    assert recorded["BBB"] == {
        "leg_fresh_a": 0.1,
        "leg_stale": 0.22,
    }

    # The pre-fix reading (each leg's own last row) would have produced these values
    # instead -- the two axes this test exists to separate.
    assert recorded["AAA"]["leg_fresh_a"] != 0.0
    assert recorded["AAA"]["leg_fresh_b"] != 0.3
    assert recorded["BBB"]["leg_fresh_a"] != 0.05


def test_instruction_date_label_is_emitted():
    """(b) `dimension_signals_as_of` == the blend instruction date."""
    namespace = _exec_block()
    assert namespace["_dim_signals_as_of"] == "2026-12-04"
    assert namespace["_dim_signals_as_of"] != FRAME_END.strftime("%Y-%m-%d")


def test_row_dates_point_at_the_leg_row_that_supplied_the_values():
    """(c) the stale leg is labelled with its OLD row, the fresh legs with 12-04."""
    namespace = _exec_block()
    row_dates = namespace["_dim_signals_row_dates"]
    assert row_dates == {
        "leg_fresh_a": "2026-12-04",
        "leg_fresh_b": "2026-12-04",
        "leg_stale": "2026-12-01",
    }


def test_removing_the_date_alignment_turns_these_assertions_red():
    """(d) mutation: read the leg's own last row and the contract above breaks.

    The mutation moves `instruction_ts` to the frame's last index row (= as_of), which is
    exactly what `latest_rebalance_rows(w_sp).iloc[-1]` did before DA2. The recorded
    values and the date labels must both stop matching, i.e. the assertions in the tests
    above are pulled by the date-alignment logic, not by the fixture.
    """
    old = "pd.Timestamp(rebalances.index[-1]) if len(rebalances) else None"
    new = "pd.Timestamp(rebalances.index[-1]) + pd.Timedelta(days=3) if len(rebalances) else None"
    namespace = _exec_block(patch=(old, new))

    mutated = namespace["sub_strategy_weights_by_symbol"]
    assert mutated["AAA"] == {
        "leg_fresh_a": 0.0,
        "leg_fresh_b": 0.3,
        "leg_stale": 0.11,
    }
    assert mutated["BBB"] == {
        "leg_fresh_a": 0.05,
        "leg_stale": 0.22,
    }
    # the same leg-state read that the defect produced: a fully-cancelled row
    assert mutated["AAA"]["leg_fresh_a"] == 0.0
    # ... and the date label moves with it
    assert namespace["_dim_signals_as_of"] == "2026-12-07"
    assert namespace["_dim_signals_row_dates"]["leg_stale"] == "2026-12-01"


def test_empty_rebalances_fails_closed():
    """No instruction row at all: attribution stays empty, date label stays `None`."""
    namespace = _exec_block(
        rebalances=pd.DataFrame(index=pd.DatetimeIndex([]), columns=["AAA", "BBB"], dtype=float),
    )
    assert namespace["sub_strategy_weights_by_symbol"] == {}
    assert namespace["_dim_signals_as_of"] is None
    assert namespace["_dim_signals_row_dates"] == {}


def test_empty_leg_frame_skips_only_that_leg():
    """A leg with no rows contributes nothing; the other legs are still attributed."""
    legs = _legs()
    legs["leg_empty"] = _FixedLeg(pd.DataFrame(index=pd.DatetimeIndex([]), columns=["AAA", "BBB"]))
    namespace = _exec_block(legs=legs)

    recorded = namespace["sub_strategy_weights_by_symbol"]
    assert recorded["AAA"] == {"leg_fresh_a": 0.2, "leg_fresh_b": 0.05, "leg_stale": 0.11}
    assert "leg_empty" not in namespace["_dim_signals_row_dates"]
    assert legs["leg_empty"].calls == 1, "the empty leg was never even queried"


def test_detail_reason_carries_the_two_audit_labels_next_to_dimension_signals():
    """Wiring guard: the labels are EMITTED beside `dimension_signals` (audit-only)."""
    with open(_RUNNER_PATH, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=_RUNNER_PATH)

    detail_dicts = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) == "detail_reason" for t in node.targets)
        and isinstance(node.value, ast.Dict)
    ]
    assert len(detail_dicts) == 1, "DA2: expected exactly one `detail_reason = {...}` literal"
    literal = detail_dicts[0]
    keys = [k.value for k in literal.keys if isinstance(k, ast.Constant)]
    assert "dimension_signals" in keys
    assert "dimension_signals_as_of" in keys
    assert "dimension_signals_row_dates" in keys
    # ... and they are adjacent to `dimension_signals`, so a reader of the audit block
    # cannot miss the date axis.
    idx = keys.index("dimension_signals")
    assert keys[idx + 1] == "dimension_signals_as_of"
    assert keys[idx + 2] == "dimension_signals_row_dates"


# --------------------------------------------------------------------------------------
# MINOR-1: the date comparison must never be able to blank attribution silently.
# --------------------------------------------------------------------------------------
def test_tz_aware_leg_index_still_produces_attribution():
    """A tz-aware leg index vs a naive instruction timestamp must still attribute.

    Before the MINOR-1 fix the naive `<=` raised `TypeError`, the outer
    `except Exception: pass` swallowed it, and `sub_strategy_weights_by_symbol` came back
    empty -- the whole block silently vanished. The comparison must normalise both sides
    on COPIES: the leg frame keeps its own tz axis afterwards.
    """
    base = _sparse_frame(
        {
            INSTRUCTION_TS: {"AAA": 0.2, "BBB": 0.1},
            FRAME_END: {"AAA": 0.0, "BBB": 0.05},
        }
    )
    tz_frame = base.copy()
    tz_frame.index = tz_frame.index.tz_localize("Asia/Shanghai")
    tz_leg = _RawLeg(tz_frame)

    legs = {"leg_fresh_b": _legs()["leg_fresh_b"], "leg_tz": tz_leg}
    namespace = _exec_block(legs=legs)

    recorded = namespace["sub_strategy_weights_by_symbol"]
    assert recorded, "tz-aware leg index blanked the whole attribution (MINOR-1 regression)"
    assert recorded["AAA"]["leg_tz"] == 0.2
    assert recorded["BBB"]["leg_tz"] == 0.1
    assert namespace["_dim_signals_as_of"] == "2026-12-04"
    assert namespace["_dim_signals_row_dates"]["leg_tz"] == "2026-12-04"

    # comparison ran on copies only -- never `tz_localize`-d the frames themselves
    assert tz_frame.index.tz is not None
    assert str(tz_frame.index.tz) == "Asia/Shanghai"


def test_tz_aware_instruction_axis_still_produces_attribution():
    """The mirror case: a tz-aware blend axis vs naive legs must still attribute."""
    sparse = _blend_frame()
    tz_aware = sparse.copy()
    tz_aware.index = tz_aware.index.tz_localize("UTC")
    rebalances = latest_rebalance_rows(tz_aware)

    namespace = _exec_block(rebalances=rebalances)
    recorded = namespace["sub_strategy_weights_by_symbol"]
    assert recorded == {
        "AAA": {"leg_fresh_a": 0.2, "leg_fresh_b": 0.05, "leg_stale": 0.11},
        "BBB": {"leg_fresh_a": 0.1, "leg_stale": 0.22},
    }
    assert namespace["_dim_signals_as_of"] == "2026-12-04"
    assert namespace["_dim_signals_row_dates"]["leg_stale"] == "2026-12-01"


def test_date_axis_failure_is_loud_and_only_skips_that_leg(capsys):
    """A leg whose axis cannot be resolved warns on stderr and skips ONLY that leg.

    The broken leg is FIRST on purpose: before the narrow handler its exception reached
    the block's outer `except Exception: pass`, which aborted everything (no warning, no
    attribution at all). After the fix the other three legs are still attributed.
    """
    legs = {"leg_broken": _BrokenLeg(), **_legs()}

    namespace = _exec_block(legs=legs)
    recorded = namespace["sub_strategy_weights_by_symbol"]
    assert recorded == {
        "AAA": {"leg_fresh_a": 0.2, "leg_fresh_b": 0.05, "leg_stale": 0.11},
        "BBB": {"leg_fresh_a": 0.1, "leg_stale": 0.22},
    }
    assert "leg_broken" not in namespace["_dim_signals_row_dates"]
    assert legs["leg_broken"].calls == 1, "the broken leg was never even queried"

    err = capsys.readouterr().err
    assert "[DA2] warning" in err, f"date-axis failure was silent (stderr={err!r})"
    assert "leg_broken" in err, "the warning must name the leg that was skipped"


# --------------------------------------------------------------------------------------
# MINOR-2: the two labels must not imply leg attribution on rows that have none.
# --------------------------------------------------------------------------------------
def _detail_literal_keys_values():
    """The one `detail_reason = {...}` literal, as {key: value-AST-node}."""
    with open(_RUNNER_PATH, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=_RUNNER_PATH)
    literals = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", None) == "detail_reason" for t in node.targets)
        and isinstance(node.value, ast.Dict)
    ]
    assert len(literals) == 1, "DA2: expected exactly one `detail_reason = {...}` literal"
    return {
        key.value: value
        for key, value in zip(literals[0].keys, literals[0].values)
        if isinstance(key, ast.Constant)
    }


def _eval_label(node, sym, leg_symbols, as_of="2026-12-07", row_dates=None):
    """Evaluate ONE `detail_reason` label expression with a minimal stub namespace."""
    namespace = {
        "sym": sym,
        "sub_strategy_weights_by_symbol": {name: {} for name in leg_symbols},
        "_dim_signals_as_of": as_of,
        "_dim_signals_row_dates": dict(row_dates or {}),
    }
    expression = ast.Expression(body=node)
    ast.fix_missing_locations(expression)
    return eval(compile(expression, _RUNNER_PATH, "eval"), namespace)  # noqa: S307


def test_labels_are_suppressed_on_rows_without_leg_attribution():
    """Cash-proxy / no-leg symbols must not carry a leg-attribution date axis."""
    values = _detail_literal_keys_values()
    as_of_node = values["dimension_signals_as_of"]
    row_dates_node = values["dimension_signals_row_dates"]
    row_dates = {
        "chan_three_type": "2026-12-07",
        "chan_vaa_compound": "2026-12-07",
        "chan_four_state": "2026-12-04",
    }

    # real leg attribution -> labels as before
    assert (
        _eval_label(as_of_node, "601919.SH", ("601919.SH",), row_dates=row_dates)
        == "2026-12-07"
    )
    assert (
        _eval_label(row_dates_node, "601919.SH", ("601919.SH",), row_dates=row_dates)
        == row_dates
    )

    # cash-proxy row: `dimension_signals` is the fallback `{strategy_key: tgt_w}`
    assert _eval_label(as_of_node, "BIL", ("601919.SH",), row_dates=row_dates) is None
    assert _eval_label(row_dates_node, "BIL", ("601919.SH",), row_dates=row_dates) == {}

    # any other symbol with no leg attribution gets the same empty labels
    assert _eval_label(as_of_node, "600000.SH", ("601919.SH",), row_dates=row_dates) is None
    assert (
        _eval_label(row_dates_node, "600000.SH", ("601919.SH",), row_dates=row_dates) == {}
    )

    # ... and the cash proxy really is absent from the block's leg book
    namespace = _exec_block()
    assert "BIL" not in namespace["sub_strategy_weights_by_symbol"]
    assert "601919.SH" not in namespace["sub_strategy_weights_by_symbol"]


def test_label_gate_is_a_per_row_membership_test():
    """Structural guard: an unconditional label would turn this red."""
    values = _detail_literal_keys_values()
    for key in ("dimension_signals_as_of", "dimension_signals_row_dates"):
        node = values[key]
        assert isinstance(
            node, ast.IfExp
        ), f"MINOR-2: `{key}` must be gated per row, not emitted unconditionally"
        test = node.test
        assert isinstance(test, ast.Compare), f"MINOR-2: `{key}` gate is not a comparison"
        assert isinstance(test.left, ast.Name) and test.left.id == "sym"
        assert len(test.ops) == 1 and isinstance(test.ops[0], ast.In)
        assert isinstance(test.comparators[0], ast.Name)
        assert test.comparators[0].id == "sub_strategy_weights_by_symbol"
