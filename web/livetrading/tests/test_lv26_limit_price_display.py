"""Offline Web UI & storage pass-through tests for LV26 limit price display."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
WEB_ROOT = REPO_ROOT / "web" / "livetrading"
if str(WEB_ROOT) not in sys.path:
    sys.path.insert(0, str(WEB_ROOT))


def test_lv26_storage_preserves_limit_price_and_passive_support_basis(tmp_path: Path) -> None:
    import storage

    run_dir = tmp_path / "2026-11-06"
    run_dir.mkdir(parents=True)
    ticket = {
        "ticket_schema": "live_trading_ticket/v1",
        "as_of": "2026-11-06",
        "orders": [
            {
                "symbol": "600519.SH",
                "action": "BUY",
                "price": 100.0,
                "suggested_limit_price": 100.20,
                "passive_support_limit_price": 98.50,
                "passive_support_basis": "daily_support_5d_low_atr",
                "delta_shares": 100,
                "trade_value": 10020.0,
            }
        ],
    }
    (run_dir / "live_trading_ticket.json").write_text(json.dumps(ticket), encoding="utf-8")

    loaded = json.loads((run_dir / "live_trading_ticket.json").read_text(encoding="utf-8"))
    rows = storage.ticket_order_rows(loaded)
    assert len(rows) == 1
    assert rows[0]["suggested_limit_price"] == 100.20
    assert rows[0]["passive_support_limit_price"] == 98.50
    assert rows[0]["passive_support_basis"] == "daily_support_5d_low_atr"


def test_lv26_web_ui_html_and_js_contain_read_only_limit_price_display() -> None:
    html_text = (WEB_ROOT / "static" / "index.html").read_text(encoding="utf-8")
    js_text = (WEB_ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")

    assert "建议限价 / 被动支撑" in html_text
    assert 'colspan="14"' in html_text
    assert "suggested_limit_price" in js_text
    assert "passive_support_limit_price" in js_text
    assert "passive_support_basis" in js_text
    assert "limit_buffer_pct" in js_text
    assert "limit_buffer_source" in js_text
    assert "σ20" in js_text
