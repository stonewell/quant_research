"""(Phase B, 2026-11-30) Web passthrough of `--use-operator-cost-basis`.

THE DEFECT THIS CLOSES
----------------------
`scripts/run_live_strategy.py` already owns `--use-operator-cost-basis` (Phase B, opt-in
there): with it, the lifecycle `entry_price` is re-anchored on the operator's persistent
weighted fill price (`account_state.entry_cost_basis`) instead of the decision-day
reference, which changes hard-stop / peak-drawdown / breakdown verdicts.  The web layer
never forwarded it -- `grep use_operator_cost_basis web/livetrading` had ZERO hits -- so a
ticket generated from the UI could only ever run the reference-price anchor.

The web layer therefore forwards it. Since 2026-12-08 (`BASE_VERSION 3.0.0`) the same
cost is a MANDATORY model input (`params["entry_cost_basis"]`), so the pydantic model
default flipped to `True` and the checkbox ships CHECKED + DISABLED -- there is no
reference-price arm left to opt into.  The SERVICE keeps its own `False` default so
direct/batch callers (and every pre-existing test that pins a full Stage-2 argv) keep the
old behaviour, and `server.py` re-lists the keyword EXPLICITLY (a model field that is not
re-listed there is silently dropped -- the trap that lost `cash` and `confirm_empty_book`).

WHAT IS PINNED HERE
-------------------
1. request omitting the field -> model default `True` (flipped 2026-12-08: the operator
   cost became a MANDATORY model input, `BASE_VERSION 3.0.0`) -> the child argv carries
   `--use-operator-cost-basis` and equals the legacy argv plus exactly that token;
2. explicit `true` -> the same argv as the default arm, and explicit `false` -> the
   legacy argv with no token (the compatibility path; the child uses the cost basis
   regardless, and only the kill-switch can stop it -- by refusing to ticket);
3. frontend contract: `index.html` ships `id="input-use-operator-cost-basis"` CHECKED and
   DISABLED, `getOperatorCostBasisInput()` falls back to `true` when the element is
   missing, and BOTH `/api/run-deploy` payload literals in `app.js` name the key;
4. the child's global kill-switch `LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` reaches
   the subprocess environment (the service env is a copy of `os.environ`), so the switch
   never requires a code change;
5. the service's own default stays `False` (argv unchanged for direct/batch callers that
   do not pass the keyword).

100% OFFLINE: throwaway `StorageManager` + a file-backed DuckDB cache under `tmp_path`,
`subprocess.run` monkeypatched (same harness shape as
`test_p1_intraday_publish_after.py`).  Nothing is written under the real `data/`.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pandas as pd
import pytest
from fastapi.testclient import TestClient

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_WEB_DIR = os.path.dirname(_TESTS_DIR)
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution_service  # noqa: E402
import server  # noqa: E402
import storage  # noqa: E402
from common.duckdb_cache import DuckDBCache  # noqa: E402
from models import RunDeployRequest  # noqa: E402

PROVIDER = "marketdb"
PREV_SESSION = "2026-01-05"
AS_OF = "2026-01-06"
START = "2025-01-02"
SHARES = 100
PRICE = 10.0
CASH = 42.5
FLAG = "--use-operator-cost-basis"
KILL_SWITCH = "LIVETRADING_DISABLE_OPERATOR_COST_BASIS"


# --------------------------------------------------------------------------- #
# fixtures / helpers (same shape as the neighbouring offline web tests)
# --------------------------------------------------------------------------- #
class _MockProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _patch_subprocess(monkeypatch):
    """Capture every child argv AND the kwargs (env) it was launched with."""
    captured = []

    def _run(cmd, *args, **kwargs):
        captured.append({"argv": list(cmd), "kwargs": kwargs})
        return _MockProc(returncode=0, stdout="mocked")

    monkeypatch.setattr(subprocess, "run", _run)
    return captured


def _flag(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else None


def _frame(rows, column="Close"):
    items = list(rows.items())
    idx = pd.DatetimeIndex(pd.to_datetime([d for d, _ in items]), name="date")
    series = pd.Series([float(v) for _, v in items], index=idx)
    return pd.DataFrame({column: series}, index=idx)


def _seed_book(cache, symbol="AAA", price=PRICE):
    cache.store_bars(
        PROVIDER,
        symbol,
        _frame({PREV_SESSION: price, AS_OF: price}).assign(
            Open=price, High=price, Low=price, Volume=1_000_000.0
        )[["Open", "High", "Low", "Close", "Volume"]],
        adjustflag="raw",
    )
    cache.store_adjust_factors(symbol, _frame({PREV_SESSION: 1.0, AS_OF: 1.0}, "factor_hfq"))


@pytest.fixture
def workspace(tmp_path):
    dirs = {}
    for name in ("data", "runs", "cache", "settings"):
        d = tmp_path / name
        d.mkdir(exist_ok=True)
        dirs[name] = d
    mgr = storage.StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=str(dirs["data"]),
        archive_dir=str(dirs["runs"]),
        cache_dir=str(dirs["cache"]),
        settings_dir=str(dirs["settings"]),
    )
    return {"storage": mgr, "dirs": dirs, "tmp_path": tmp_path}


def _strategy_file(workspace):
    path = os.path.join(str(workspace["tmp_path"]), "strat.json")
    workspace["storage"]._save_json(path, {"template_name": "dummy", "params": {}})
    return path


def _run_stage1(workspace, monkeypatch):
    """One REAL `run_health_check`; returns the Stage-1 argv (its run dir is consumed by
    Stage 2, which is exactly the live round sequence)."""
    _seed_book(DuckDBCache(db_path=str(workspace["dirs"]["cache"])))
    monkeypatch.setattr(
        workspace["storage"],
        "resolve_seed_holdings",
        lambda *a, **k: ({"AAA": SHARES}, "previous_post_holdings"),
    )
    captured = _patch_subprocess(monkeypatch)
    svc = execution_service.ExecutionService(storage=workspace["storage"])
    result = svc.run_health_check(
        strategy_file=_strategy_file(workspace),
        custom_symbols=["AAA"],
        as_of_date=AS_OF,
        start_date=START,
        data_provider=PROVIDER,
        refresh_data=False,
        cash=CASH,
    )
    assert result["status"] == "success", result
    assert len(captured) == 1, captured
    return captured[0]["argv"], svc


def _run_stage2_via_route(workspace, monkeypatch, **overrides):
    """POST `/api/run-deploy` (the REAL route -> service -> argv chain).

    Returns `(argv, captured_entries)`.  `overrides` are merged into the JSON body, so the
    "field omitted" case really is omitted from the request -- the model default decides.
    """
    _seed_book(DuckDBCache(db_path=str(workspace["dirs"]["cache"])))
    monkeypatch.setattr(
        workspace["storage"],
        "resolve_seed_holdings",
        lambda *a, **k: ({"AAA": SHARES}, "previous_post_holdings"),
    )
    app = server.create_app(workspace["storage"])
    client = TestClient(app)

    body = {
        "strategy_file": _strategy_file(workspace),
        "custom_symbols": ["AAA"],
        "as_of_date": AS_OF,
        "start_date": START,
        "portfolio_value": 100_000.0,
        "current_holdings": {"AAA": SHARES},
        "cash": CASH,
        "data_provider": PROVIDER,
    }
    body.update(overrides)

    # Stage 1 first (the live round sequence); its argv is not the subject here.
    captured = _patch_subprocess(monkeypatch)
    health = client.post("/api/run-health", json=body)
    assert health.status_code == 200, health.text
    stage1 = captured[-1]["argv"]

    deploy = client.post("/api/run-deploy", json=body)
    assert deploy.status_code == 200, deploy.text
    payload = deploy.json()
    assert payload["status"] == "success", payload

    stage2_entries = [
        e for e in captured if e["argv"][1] == workspace["storage"].stage2_script
    ]
    assert len(stage2_entries) == 1, captured
    argv = stage2_entries[0]["argv"]
    assert _flag(argv, "--output-dir") == _flag(stage1, "--output-dir"), (
        "Stage 2 must reuse the Stage-1 round directory"
    )
    return argv, captured


def _normalized(argv, run_dir):
    """The token list with this round's directory (and any path inside it) marked."""
    return [tok.replace(run_dir, "<RUN_DIR>") for tok in argv]


def _expected_reference_argv(workspace, run_dir):
    """The PRE-TOGGLE Stage-2 argv (what `false`/unsupplied must reproduce exactly).

    Pinned as a FULL token list, not "the flag is absent": anything appended, reordered,
    or normalised by the new field shows up here.
    """
    st = workspace["storage"]
    return [
        st.python_executable,
        st.stage2_script,
        "--strategy-file",
        os.path.join(_strategy_file(workspace)),
        "--universe-file",
        os.path.join(run_dir, "resolved_universe.txt"),
        "--portfolio-value",
        f"{SHARES * PRICE + CASH}",
        "--current-holdings-file",
        os.path.join(run_dir, "holdings.json"),
        "--output-dir",
        run_dir,
        "--account-state-file",
        os.path.join(run_dir, "account_state.json"),
        "--data-provider",
        PROVIDER,
        "--as-of-date",
        AS_OF,
        "--start-date",
        START,
        "--cache-dir",
        st.cache_dir,
        "--enable-intraday-5m",
        "--guard-latency-bars",
        "2",
        # (`NV16`) TICKETING path default: an unsupplied caller is told NOT to relax the
        # run window.
        "--no-allow-intraday",
    ]


# --------------------------------------------------------------------------- #
# 1. Model default (ON, mandatory since `BASE_VERSION 3.0.0`) -> the flag is sent
# --------------------------------------------------------------------------- #
def test_model_default_is_true():
    assert RunDeployRequest(strategy_file="s.json").use_operator_cost_basis is True


def test_omitted_field_still_sends_the_flag(workspace, monkeypatch):
    """No `use_operator_cost_basis` in the JSON at all -> model default True -> token.

    (2026-12-08) The operator cost became a MANDATORY model input, so the web default
    flipped: an omitting client must still ask the child for the cost-basis path.
    re-break: flip the model default back to False -- this fires.
    """
    argv, _captured = _run_stage2_via_route(workspace, monkeypatch)
    run_dir = _flag(argv, "--output-dir")

    assert FLAG in argv, (
        "the model default is True, so an omitting request MUST append "
        f"`{FLAG}`; argv={argv}"
    )
    assert argv == _expected_reference_argv(workspace, run_dir) + [FLAG], (
        "the default arm must equal the legacy argv plus exactly the cost-basis token"
    )


def test_explicit_false_keeps_the_legacy_argv(workspace, monkeypatch):
    """Explicit `false` -> NO token (compatibility path): the child uses the cost anyway."""
    argv, _captured = _run_stage2_via_route(
        workspace, monkeypatch, use_operator_cost_basis=False
    )
    run_dir = _flag(argv, "--output-dir")

    assert FLAG not in argv
    assert argv == _expected_reference_argv(workspace, run_dir), (
        "an unticked box must reproduce the legacy argv byte for byte"
    )


def test_explicit_true_matches_the_default_arm(workspace, monkeypatch):
    """THE DISCRIMINATING PROBE: after the 2026-12-08 default flip both arms agree.

    Same request, only the field differs. The default (omitted field -> model default
    `True`) and an explicit `true` must produce the SAME argv: the flag can no longer be
    the thing an omitting client silently loses. The legacy no-token arm is pinned
    separately (`test_explicit_false_keeps_the_legacy_argv`), so this comparison still
    has a token-differing counterpart.
    """
    ticked, _ = _run_stage2_via_route(
        workspace, monkeypatch, use_operator_cost_basis=True
    )
    default_arm, _ = _run_stage2_via_route(workspace, monkeypatch)

    ticked_n = _normalized(ticked, _flag(ticked, "--output-dir"))
    default_n = _normalized(default_arm, _flag(default_arm, "--output-dir"))

    assert default_n == _normalized(
        _expected_reference_argv(workspace, _flag(default_arm, "--output-dir")),
        _flag(default_arm, "--output-dir"),
    ) + [FLAG]
    assert ticked_n == default_n, (
        "an explicit `true` and the model default must be the same argv: "
        f"ticked={ticked_n} default={default_n}"
    )


def test_service_default_is_off_for_non_web_callers(workspace, monkeypatch):
    """The SERVICE default stays `False`: only the web/model default flipped.

    re-break: make `run_live_deploy(use_operator_cost_basis=True)` the default -- every
    pre-existing full-argv pin (e.g. `test_p1_intraday_publish_after.py`) turns red and
    this fires as well.
    """
    stage1_argv, svc = _run_stage1(workspace, monkeypatch)
    run_dir = _flag(stage1_argv, "--output-dir")

    captured = _patch_subprocess(monkeypatch)
    result = svc.run_live_deploy(
        strategy_file=_strategy_file(workspace),
        custom_symbols=["AAA"],
        as_of_date=AS_OF,
        start_date=START,
        portfolio_value=100_000.0,
        current_holdings={"AAA": SHARES},
        cash=CASH,
        data_provider=PROVIDER,
    )
    assert result["status"] == "success", result
    assert len(captured) == 1, captured
    assert FLAG not in captured[0]["argv"]


# --------------------------------------------------------------------------- #
# 2. Kill-switch reaches the child environment
# --------------------------------------------------------------------------- #
def test_kill_switch_inherited_by_the_child_environment(workspace, monkeypatch):
    """`LIVETRADING_DISABLE_OPERATOR_COST_BASIS=1` in the web process env -> child env.

    `_get_subprocess_env` starts from `dict(os.environ)`, so the host's kill-switch is
    handed to `run_live_strategy.py`, whose `operator_cost_basis_enabled()` checks the env
    BEFORE the CLI flag.  The argv is deliberately untouched here (the child neutralises
    it), so opting out never requires editing code or re-deploying.
    """
    monkeypatch.setenv(KILL_SWITCH, "1")
    argv, captured = _run_stage2_via_route(
        workspace, monkeypatch, use_operator_cost_basis=True
    )

    assert FLAG in argv
    stage2 = next(
        e for e in captured if e["argv"][1] == workspace["storage"].stage2_script
    )
    env = stage2["kwargs"]["env"]
    assert env[KILL_SWITCH] == "1", (
        "the child would not see the kill-switch, so a ticked box could not be "
        "neutralised from the host environment"
    )


def test_kill_switch_absent_when_not_set(workspace, monkeypatch):
    """No fabricated value: the switch is forwarded only because the host set it."""
    monkeypatch.delenv(KILL_SWITCH, raising=False)
    _argv, captured = _run_stage2_via_route(workspace, monkeypatch)

    stage2 = next(
        e for e in captured if e["argv"][1] == workspace["storage"].stage2_script
    )
    assert KILL_SWITCH not in stage2["kwargs"]["env"]


# --------------------------------------------------------------------------- #
# 3. Frontend contract (static source assertions -- no JS runtime here)
# --------------------------------------------------------------------------- #
_INDEX_HTML = os.path.join(_WEB_DIR, "static", "index.html")
_APP_JS = os.path.join(_WEB_DIR, "static", "js", "app.js")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_index_html_ships_a_checked_and_locked_checkbox():
    html = _read(_INDEX_HTML)

    tag = re.search(
        r"<input[^>]*id=\"input-use-operator-cost-basis\"[^>]*>", html
    )
    assert tag, "index.html has no `id=\"input-use-operator-cost-basis\"` checkbox"
    assert re.search(r"\bchecked\b", tag.group(0)), (
        "the checkbox must ship CHECKED (the cost basis is a mandatory model input "
        "since `BASE_VERSION 3.0.0`): " + tag.group(0)
    )
    assert re.search(r"\bdisabled\b", tag.group(0)), (
        "the checkbox must ship DISABLED: there is no reference-price arm left to opt "
        "out into, so the control must not look like a choice: " + tag.group(0)
    )
    assert "<span>成本锚使用加权成交价（强制）</span>" in html, "checkbox label text changed"
    assert (
        "持仓标的缺少成本时本轮直接拒绝出票，不再回落参考价。"
        "请在保存持仓时填写每个持仓标的的加权成本。"
    ) in html, "checkbox tooltip text changed"


def _literal_block(lines, start_idx):
    """The object literal opening on `start_idx`, through its `};` line."""
    for j in range(start_idx + 1, len(lines)):
        if lines[j].strip().startswith("};"):
            return "\n".join(lines[start_idx : j + 1])
    raise AssertionError(
        f"{_APP_JS}:{start_idx + 1}: object literal never closed by a `}};` line"
    )


def test_both_deploy_payload_literals_name_the_key():
    """BOTH `/api/run-deploy` payloads carry `use_operator_cost_basis`.

    Each deploy payload is a FLAT literal (the second one spreads `baseParams`, the Stage-1
    object, which does NOT carry this deploy-only key), so the property has to be named in
    the literal itself.  The counts keep a future deploy site from being added silently
    without it.
    """
    source = _read(_APP_JS)
    lines = source.splitlines()

    property_re = re.compile(
        r"^[ \t]*use_operator_cost_basis[ \t]*:[ \t]*getOperatorCostBasisInput\(\)[ \t]*,?[ \t]*$",
        re.M,
    )
    assert len(property_re.findall(source)) == 2, (
        "expected exactly 2 `use_operator_cost_basis: getOperatorCostBasisInput()` "
        "properties (one per `/api/run-deploy` payload literal); update this count once "
        "a new deploy path names it too"
    )

    # ... and each one sits INSIDE the literal that is stringified to `/api/run-deploy`.
    fetch_sites = [
        i
        for i, line in enumerate(lines)
        if re.search(r"fetch\(\s*['\"`]/api/run-deploy['\"`]", line)
    ]
    assert len(fetch_sites) == 2, f"unexpected `/api/run-deploy` site count: {fetch_sites}"

    for fetch_idx in fetch_sites:
        var = None
        for j in range(fetch_idx, min(fetch_idx + 20, len(lines))):
            m = re.search(r"body:\s*JSON\.stringify\(\s*([A-Za-z_$][\w$]*)\s*\)", lines[j])
            if m:
                var = m.group(1)
                break
        assert var, f"{_APP_JS}:{fetch_idx + 1}: no stringify of a payload variable"

        decl_idx = next(
            (
                i
                for i in range(min(fetch_idx, len(lines) - 1), -1, -1)
                if re.match(r"^[ \t]*(?:const|let|var)[ \t]+" + re.escape(var) + r"[ \t]*=", lines[i])
            ),
            None,
        )
        assert decl_idx is not None, f"no declaration of `{var}` above line {fetch_idx + 1}"

        block = _literal_block(lines, decl_idx)
        assert property_re.search(block), (
            f"{_APP_JS}: the `/api/run-deploy` payload `{var}` (line {decl_idx + 1}) "
            "does not send `use_operator_cost_basis`, so the checkbox would be cosmetic"
        )

    # The value comes from the checkbox, and a missing element reads as the ON default.
    helper = re.search(
        r"function[ \t]+getOperatorCostBasisInput\(\)[ \t]*\{(.*?)\n[ \t]*\}",
        source,
        re.S,
    )
    assert helper, "`getOperatorCostBasisInput()` is gone"
    assert "inputUseOperatorCostBasis" in helper.group(1)
    assert ".checked" in helper.group(1)
    assert "return true" in helper.group(1), (
        "a missing checkbox must read as ON (the cost basis is mandatory since "
        "`BASE_VERSION 3.0.0`), never silently OFF"
    )
    assert "return false" not in helper.group(1), (
        "the pre-3.0.0 OFF fallback must not come back"
    )
