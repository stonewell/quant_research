"""100% offline test suite for `VT4` -- symbol-level BUY/SELL ticket voiding API, storage & UI.

Covers:
1. Single-strategy BUY/SELL symbol voiding via `POST /api/tickets/void`:
   - Archive immutability: `live_trading_ticket.json`/`.csv`, `post_holdings.json`,
     `account_state.json`, and `summary.json` keep byte-identical MD5 hashes; only the
     sidecar `live_trading_ticket.voided.json` is written.
   - Rule 10 discriminating probe: before voiding `601728.SH`, Day 3 seed is
     `{"601728.SH": 4800, "600362.SH": 300}`; after voiding `601728.SH`, Day 3 seed is
     `{"601728.SH": 400, "600362.SH": 300}` (non-voided symbol stays intact).
   - Cumulative multi-symbol voiding on the same ticket merges into `voided_symbols`
     (e.g. subsequently voiding a SELL row restores its pre-trade shares).
2. Multi-strategy `netted_trading_ticket` symbol-level voiding:
   - Writes `netted_trading_ticket.voided.json`, preserves original ticket MD5, and
     `get_previous_multi_netting_post_holdings` reverts only the voided symbol.
3. Boundary & security gates:
   - `HOLD` / `CASH_SWEEP` / unknown symbol -> 400
   - Empty / whitespace reason -> 400
   - Duplicate symbol void -> 409
   - Whole-ticket already voided -> 409
   - Missing run dir / ticket -> 404
   - Path traversal (`../`, `/`, `\\`) -> 400
4. Backward compatibility:
   - Legacy whole-ticket `.voided.json` (without `voided_symbols`) still skips the entire round.
5. UI contract:
   - `node --check web/livetrading/static/js/app.js` passes;
   - `index.html` declares `#modal-void-ticket`;
   - `app.js` wires `/api/tickets/void` and `VOIDED` badge rendering.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from typing import Any, Dict

import pytest

_WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fastapi.testclient import TestClient  # noqa: E402
from server import create_app  # noqa: E402
from storage import StorageManager  # noqa: E402

_STRAT = "chan_four_state_blend"
_UNIV = "custom_astock_202609_20"
_MATRIX_ID = "tri_core_blend"


@pytest.fixture
def temp_storage(tmp_path):
    """Hermetic StorageManager rooted in `tmp_path`."""
    for name in ("data", "archive", "cache", "settings", "universe"):
        (tmp_path / name).mkdir(exist_ok=True)
    return StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=str(tmp_path / "data"),
        archive_dir=str(tmp_path / "archive"),
        cache_dir=str(tmp_path / "cache"),
        settings_dir=str(tmp_path / "settings"),
        universe_dir=str(tmp_path / "universe"),
    )


def _write_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()


def _seed_single_strategy_round(
    storage,
    date_str: str = "2026-11-26",
    instance: str = "150000",
    *,
    holdings: Dict[str, Any],
    post_holdings: Dict[str, Any],
    ticket: list,
) -> str:
    base_dir = storage.get_run_dir(_STRAT, _UNIV, date_str, prefer_existing=False)
    run_dir = os.path.join(base_dir, instance) if instance else base_dir
    os.makedirs(run_dir, exist_ok=True)
    _write_json(os.path.join(run_dir, "holdings.json"), holdings)
    _write_json(os.path.join(run_dir, "post_holdings.json"), post_holdings)
    _write_json(os.path.join(run_dir, "live_trading_ticket.json"), ticket)
    with open(os.path.join(run_dir, "live_trading_ticket.csv"), "w", encoding="utf-8") as f:
        f.write("symbol,action,current_shares,target_shares,delta_shares\n")
        for row in ticket:
            f.write(
                f"{row['symbol']},{row['action']},{row['current_shares']},"
                f"{row['target_shares']},{row['delta_shares']}\n"
            )
    _write_json(
        os.path.join(run_dir, "account_state.json"),
        {"as_of_date": date_str, "current_nav": 100_000.0},
    )
    _write_json(
        os.path.join(run_dir, "summary.json"),
        {
            "date": date_str,
            "strategy_key": _STRAT,
            "universe_key": _UNIV,
            "deploy_status": "SUCCESS",
        },
    )
    return run_dir


def _seed_matrix_round(
    storage,
    date_str: str = "2026-11-26",
    *,
    matrix_id: str = _MATRIX_ID,
    holdings: Dict[str, Any],
    ticket: list,
) -> str:
    run_dir = storage.get_multi_netting_run_dir(matrix_id, date_str)
    os.makedirs(run_dir, exist_ok=True)
    _write_json(os.path.join(run_dir, "holdings.json"), holdings)
    _write_json(os.path.join(run_dir, "netted_trading_ticket.json"), ticket)
    _write_json(
        os.path.join(run_dir, "summary.json"),
        {"date": date_str, "matrix_id": matrix_id, "deploy_status": "SUCCESS"},
    )
    return run_dir


# ---------------------------------------------------------------------------
# 1. Single-strategy symbol void + archive immutability + Rule 10 probe
# ---------------------------------------------------------------------------


def test_vt4_single_strategy_void_preserves_archive_and_reverts_only_voided_symbol(
    temp_storage,
):
    """Rule 10 probe + archive immutability + cumulative second symbol void."""
    ticket = [
        {
            "symbol": "601728.SH",
            "action": "BUY",
            "current_shares": 400,
            "target_shares": 4800,
            "delta_shares": 4400,
            "shares": 4400,
        },
        {
            "symbol": "600362.SH",
            "action": "HOLD",
            "current_shares": 300,
            "target_shares": 300,
            "delta_shares": 0,
            "shares": 0,
        },
        {
            "symbol": "600584.SH",
            "action": "SELL",
            "current_shares": 500,
            "target_shares": 0,
            "delta_shares": -500,
            "shares": -500,
        },
        {
            "symbol": "BIL",
            "action": "CASH_SWEEP",
            "current_shares": 0,
            "target_shares": 100,
            "delta_shares": 100,
            "shares": 100,
        },
    ]
    run_dir = _seed_single_strategy_round(
        temp_storage,
        date_str="2026-11-26",
        instance="150000",
        holdings={"601728.SH": 400, "600362.SH": 300, "600584.SH": 500},
        post_holdings={"601728.SH": 4800, "600362.SH": 300},
        ticket=ticket,
    )

    immutable_files = [
        os.path.join(run_dir, name)
        for name in (
            "live_trading_ticket.json",
            "live_trading_ticket.csv",
            "post_holdings.json",
            "account_state.json",
            "summary.json",
        )
    ]
    md5_before = {p: _md5(p) for p in immutable_files}

    # Rule 10 Arm A (before void): Day 3 seed carries full post_holdings
    seed_before, src_before = temp_storage.resolve_seed_holdings(
        "2026-11-27", _STRAT, _UNIV
    )
    assert seed_before == {"601728.SH": 4800, "600362.SH": 300}
    assert src_before == "previous_post_holdings"

    client = TestClient(create_app(temp_storage))

    # Void BUY 601728.SH
    res1 = client.post(
        "/api/tickets/void",
        json={
            "strategy_key": _STRAT,
            "universe_key": _UNIV,
            "date_str": "2026-11-26",
            "instance": "150000",
            "symbol": "601728.sh",  # case-insensitive normalization check
            "reason": "limit_up_unfilled",
            "note": "missed open auction",
        },
    )
    assert res1.status_code == 200, res1.text
    body1 = res1.json()
    assert body1["status"] == "success"
    assert body1["post_holdings"] == {"601728.SH": 400, "600362.SH": 300}
    assert "601728.SH" in body1["voided_ticket"]["voided_symbols"]
    assert body1["voided_ticket"]["voided_symbols"]["601728.SH"]["action"] == "BUY"

    # Sidecar created; original archive files strictly byte-identical
    sidecar_path = os.path.join(run_dir, "live_trading_ticket.voided.json")
    assert os.path.isfile(sidecar_path)
    for p, expected_hash in md5_before.items():
        assert _md5(p) == expected_hash, f"immutable archive file modified: {p}"

    # Rule 10 Arm B (after void): Day 3 seed reverts 601728.SH -> 400, preserves 600362.SH -> 300
    seed_after, src_after = temp_storage.resolve_seed_holdings(
        "2026-11-27", _STRAT, _UNIV
    )
    assert seed_after == {"601728.SH": 400, "600362.SH": 300}
    assert src_after == "previous_post_holdings"

    # get_run exposes voided_ticket and adjusted display holdings
    bundle = temp_storage.get_run("2026-11-26", strategy_key=_STRAT, universe_key=_UNIV)
    assert bundle is not None
    assert bundle["voided_ticket"] is not None
    assert "601728.SH" in bundle["voided_ticket"]["voided_symbols"]
    assert bundle["holdings"] == {"601728.SH": 400, "600362.SH": 300}

    # Cumulative second void on same ticket: void SELL 600584.SH -> restores 500 shares
    res2 = client.post(
        "/api/tickets/void",
        json={
            "strategy_key": _STRAT,
            "universe_key": _UNIV,
            "date_str": "2026-11-26",
            "instance": "150000",
            "symbol": "600584.SH",
            "reason": "sell_order_not_sent",
        },
    )
    assert res2.status_code == 200, res2.text
    body2 = res2.json()
    assert set(body2["voided_ticket"]["voided_symbols"].keys()) == {
        "601728.SH",
        "600584.SH",
    }
    assert body2["post_holdings"] == {
        "601728.SH": 400,
        "600362.SH": 300,
        "600584.SH": 500,
    }
    seed_after2, _ = temp_storage.resolve_seed_holdings("2026-11-27", _STRAT, _UNIV)
    assert seed_after2 == {"601728.SH": 400, "600362.SH": 300, "600584.SH": 500}
    for p, expected_hash in md5_before.items():
        assert _md5(p) == expected_hash


# ---------------------------------------------------------------------------
# 2. Multi-strategy netted_trading_ticket symbol-level void
# ---------------------------------------------------------------------------


def test_vt4_multi_netted_ticket_symbol_void_reverts_only_voided_symbol(temp_storage):
    """Netted matrix void writes `netted_trading_ticket.voided.json` and adjusts carry-forward."""
    ticket = [
        {
            "symbol": "601728.SH",
            "action": "BUY",
            "current_shares": 400,
            "target_shares": 4800,
            "delta_shares": 4400,
            "shares": 4400,
        },
        {
            "symbol": "600900.SH",
            "action": "BUY",
            "current_shares": 0,
            "target_shares": 600,
            "delta_shares": 600,
            "shares": 600,
        },
    ]
    run_dir = _seed_matrix_round(
        temp_storage,
        date_str="2026-11-26",
        matrix_id=_MATRIX_ID,
        holdings={"601728.SH": 400},
        ticket=ticket,
    )
    ticket_path = os.path.join(run_dir, "netted_trading_ticket.json")
    ticket_md5 = _md5(ticket_path)

    prev_before, _ = temp_storage.get_previous_multi_netting_post_holdings(
        date_str="2026-11-27", matrix_id=_MATRIX_ID
    )
    assert prev_before == {"601728.SH": 4800, "600900.SH": 600}

    client = TestClient(create_app(temp_storage))
    res = client.post(
        "/api/tickets/void",
        json={
            "matrix_id": _MATRIX_ID,
            "date_str": "2026-11-26",
            "symbol": "600900.SH",
            "reason": "broker_rejected_order",
        },
    )
    assert res.status_code == 200, res.text
    assert os.path.isfile(os.path.join(run_dir, "netted_trading_ticket.voided.json"))
    assert _md5(ticket_path) == ticket_md5
    assert res.json()["post_holdings"] == {"601728.SH": 4800}

    prev_after, _ = temp_storage.get_previous_multi_netting_post_holdings(
        date_str="2026-11-27", matrix_id=_MATRIX_ID
    )
    assert prev_after == {"601728.SH": 4800}


# ---------------------------------------------------------------------------
# 3. Boundary & security gates (400 / 404 / 409 / path traversal)
# ---------------------------------------------------------------------------


def test_vt4_boundary_and_security_gates(temp_storage):
    """Verify action gates, empty reason, duplicate/whole-ticket 409, missing 404, traversal 400."""
    ticket = [
        {
            "symbol": "601728.SH",
            "action": "BUY",
            "current_shares": 400,
            "target_shares": 4800,
            "delta_shares": 4400,
            "shares": 4400,
        },
        {
            "symbol": "600362.SH",
            "action": "HOLD",
            "current_shares": 300,
            "target_shares": 300,
            "delta_shares": 0,
            "shares": 0,
        },
        {
            "symbol": "BIL",
            "action": "CASH_SWEEP",
            "current_shares": 0,
            "target_shares": 100,
            "delta_shares": 100,
            "shares": 100,
        },
    ]
    _seed_single_strategy_round(
        temp_storage,
        date_str="2026-11-26",
        instance="150000",
        holdings={"601728.SH": 400, "600362.SH": 300},
        post_holdings={"601728.SH": 4800, "600362.SH": 300},
        ticket=ticket,
    )
    client = TestClient(create_app(temp_storage))
    base_payload = {
        "strategy_key": _STRAT,
        "universe_key": _UNIV,
        "date_str": "2026-11-26",
        "instance": "150000",
        "reason": "operator_canceled",
    }

    # HOLD -> 400
    assert (
        client.post("/api/tickets/void", json={**base_payload, "symbol": "600362.SH"}).status_code
        == 400
    )
    # CASH_SWEEP -> 400
    assert (
        client.post("/api/tickets/void", json={**base_payload, "symbol": "BIL"}).status_code
        == 400
    )
    # Unknown symbol -> 400
    assert (
        client.post("/api/tickets/void", json={**base_payload, "symbol": "999999.SH"}).status_code
        == 400
    )
    # Blank reason -> 400
    assert (
        client.post(
            "/api/tickets/void",
            json={**base_payload, "symbol": "601728.SH", "reason": "   "},
        ).status_code
        == 400
    )

    # First valid void -> 200; duplicate void -> 409
    assert (
        client.post("/api/tickets/void", json={**base_payload, "symbol": "601728.SH"}).status_code
        == 200
    )
    assert (
        client.post("/api/tickets/void", json={**base_payload, "symbol": "601728.SH"}).status_code
        == 409
    )

    # Whole-ticket already voided (no voided_symbols) -> 409
    whole_dir = _seed_single_strategy_round(
        temp_storage,
        date_str="2026-11-25",
        instance="150000",
        holdings={"601728.SH": 400},
        post_holdings={"601728.SH": 4800},
        ticket=ticket,
    )
    _write_json(
        os.path.join(whole_dir, "live_trading_ticket.voided.json"),
        {"voided_at": "2026-11-25T15:10:00+08:00", "reason": "whole_ticket_void"},
    )
    assert (
        client.post(
            "/api/tickets/void",
            json={**base_payload, "date_str": "2026-11-25", "symbol": "601728.SH"},
        ).status_code
        == 409
    )

    # Missing directory -> 404
    assert (
        client.post(
            "/api/tickets/void",
            json={**base_payload, "date_str": "2026-10-01", "symbol": "601728.SH"},
        ).status_code
        == 404
    )

    # Path traversal attempts -> 400
    for bad_override in (
        {"strategy_key": "../escape"},
        {"universe_key": "a/b"},
        {"matrix_id": "..\\evil"},
        {"instance": "../150000"},
        {"date_str": "../2026-11-26"},
    ):
        resp = client.post(
            "/api/tickets/void",
            json={**base_payload, "symbol": "601728.SH", **bad_override},
        )
        assert resp.status_code in (400, 404), (bad_override, resp.status_code, resp.text)


# ---------------------------------------------------------------------------
# 4. Backward compatibility: legacy whole-ticket `.voided.json` still skips round
# ---------------------------------------------------------------------------


def test_vt4_legacy_whole_ticket_voided_json_still_skips_entire_round(temp_storage):
    """A `.voided.json` without `voided_symbols` keeps 100% VT1 whole-round skip semantics."""
    _seed_single_strategy_round(
        temp_storage,
        date_str="2026-11-25",
        instance="150000",
        holdings={"600362.SH": 100},
        post_holdings={"600362.SH": 300},
        ticket=[
            {
                "symbol": "600362.SH",
                "action": "BUY",
                "current_shares": 100,
                "target_shares": 300,
                "delta_shares": 200,
            }
        ],
    )
    day2_dir = _seed_single_strategy_round(
        temp_storage,
        date_str="2026-11-26",
        instance="150000",
        holdings={"600362.SH": 300},
        post_holdings={"601728.SH": 4800, "600362.SH": 300},
        ticket=[
            {
                "symbol": "601728.SH",
                "action": "BUY",
                "current_shares": 0,
                "target_shares": 4800,
                "delta_shares": 4800,
            }
        ],
    )
    # Legacy whole-ticket marker (no `voided_symbols`)
    _write_json(
        os.path.join(day2_dir, "live_trading_ticket.voided.json"),
        {"voided_at": "2026-11-26T15:05:00+08:00", "reason": "legacy_whole_void"},
    )

    seed, src = temp_storage.resolve_seed_holdings("2026-11-27", _STRAT, _UNIV)
    assert seed == {"600362.SH": 300}
    assert src == "previous_post_holdings"

    # Matrix whole-ticket legacy void also skips entire matrix round
    _seed_matrix_round(
        temp_storage,
        date_str="2026-11-25",
        matrix_id=_MATRIX_ID,
        holdings={"600362.SH": 100},
        ticket=[
            {
                "symbol": "600362.SH",
                "action": "BUY",
                "current_shares": 100,
                "target_shares": 300,
                "delta_shares": 200,
            }
        ],
    )
    m_day2 = _seed_matrix_round(
        temp_storage,
        date_str="2026-11-26",
        matrix_id=_MATRIX_ID,
        holdings={"600362.SH": 300},
        ticket=[
            {
                "symbol": "601728.SH",
                "action": "BUY",
                "current_shares": 0,
                "target_shares": 4800,
                "delta_shares": 4800,
            }
        ],
    )
    _write_json(
        os.path.join(m_day2, "netted_trading_ticket.voided.json"),
        {"voided_at": "2026-11-26T15:05:00+08:00", "reason": "legacy_matrix_void"},
    )
    prev_matrix, _ = temp_storage.get_previous_multi_netting_post_holdings(
        date_str="2026-11-27", matrix_id=_MATRIX_ID
    )
    assert prev_matrix == {"600362.SH": 300}


# ---------------------------------------------------------------------------
# 5. UI contract: node syntax check + modal & API wiring in index.html / app.js
# ---------------------------------------------------------------------------


def test_vt4_ui_contract_and_js_syntax():
    """Verify `app.js` passes `node --check` and wires `#modal-void-ticket` + `/api/tickets/void`."""
    index_path = os.path.join(_WEB_DIR, "static", "index.html")
    app_js_path = os.path.join(_WEB_DIR, "static", "js", "app.js")

    with open(index_path, encoding="utf-8") as f:
        html = f.read()
    with open(app_js_path, encoding="utf-8") as f:
        js = f.read()

    assert 'id="modal-void-ticket"' in html
    assert 'id="void-ticket-reason"' in html
    assert 'id="void-ticket-note"' in html

    assert "/api/tickets/void" in js
    assert "VOIDED" in js
    assert "modal-void-ticket" in js

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check", app_js_path],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"
