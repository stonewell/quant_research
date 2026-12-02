"""Cache-control contract for the Live Trading dashboard's static assets.

WHY THIS FILE EXISTS (2026-12-01)
---------------------------------
The operator's screen showed the holdings 「加权成交价」 input rendered under the 市值
column.  That is a *mixed build* symptom, not a rendering bug: a browser served the NEW
``app.js`` (7 cells per row) against a STALE ``index.html`` whose ``<thead>`` still had the
old column set, so every cell after the insertion point shifted one column left.

Two structural defences are pinned here:

(a) ``index.html`` names the exact build of ``cash_resolve.js`` / ``app.js`` / ``style.css``
    via ``?v=<date>``, so a new build is a new URL (a query string is part of the cache key).
(b) ``/static/index.html`` and ``/`` are served ``Cache-Control: no-store``, so the HTML
    shell itself is re-fetched on every navigation and can never point at a previous build;
    the versioned js/css keep the long-lived ``immutable`` cache because their URL changes
    whenever their content does.

No JS runtime is involved: (a) is a source assertion, (b) drives the real FastAPI app.
"""

import os
import re

import pytest
from fastapi.testclient import TestClient

_WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
import sys

for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from server import create_app  # noqa: E402
from storage import StorageManager  # noqa: E402

_INDEX_PATH = os.path.join(_WEB_DIR, "static", "index.html")

#: The build stamp the HTML shell must name on all three assets.
_BUILD = "20261201b"


@pytest.fixture
def static_client(tmp_path):
    """A real app over a throwaway workspace, used only to read static responses."""
    data_dir = tmp_path / "data"
    archive_dir = tmp_path / "runs"
    cache_dir = tmp_path / "duckdb_cache"
    settings_dir = tmp_path / "settings"
    for d in (data_dir, archive_dir, cache_dir, settings_dir):
        d.mkdir(parents=True, exist_ok=True)
    storage = StorageManager(
        repo_root=_REPO_ROOT,
        data_dir=str(data_dir),
        archive_dir=str(archive_dir),
        cache_dir=str(cache_dir),
        settings_dir=str(settings_dir),
    )
    return TestClient(create_app(storage))


def _index_html() -> str:
    with open(_INDEX_PATH, encoding="utf-8") as f:
        return f.read()


def test_index_html_version_stamps_every_static_asset():
    """(a) A build stamp on all three assets -- no unversioned reference may remain."""
    html = _index_html()
    for asset in ("/static/css/style.css", "/static/js/cash_resolve.js", "/static/js/app.js"):
        assert f'{asset}?v={_BUILD}' in html, (
            f"{asset} is not version-stamped in index.html; a stale shell would keep "
            "pointing the browser at the previous build"
        )
    # And the bare (unversioned) forms must be gone, otherwise the stamp is decorative.
    for asset in ("/static/css/style.css", "/static/js/cash_resolve.js", "/static/js/app.js"):
        bare = re.findall(re.escape(asset) + r'(?!\?v=)', html)
        assert not bare, f"{asset} is still referenced without a ?v= build stamp"


def test_index_html_keeps_the_weighted_cost_column():
    """The column itself is restored (7 headers, weighted cost between 参考价 and 市值)."""
    html = _index_html()
    holdings_block = html.split('id="table-holdings"')[1].split("</thead>")[0]
    th_lines = [ln for ln in holdings_block.splitlines() if re.search(r"<th[ >]", ln)]
    assert len(th_lines) == 7, f"expected 7 '<th>' lines in the holdings table, got {len(th_lines)}"
    labels = [re.sub(r"<[^>]*>", "", ln).strip() for ln in th_lines]
    assert labels == ["标的代码", "持仓(股)", "权重(%)", "参考价", "加权成交价", "市值", "操作"]


def test_static_index_is_served_no_store(static_client):
    """(b) The HTML shell must never be cached."""
    res = static_client.get("/static/index.html")
    assert res.status_code == 200
    assert res.headers.get("Cache-Control") == "no-store"


def test_root_document_is_served_no_store(static_client):
    res = static_client.get("/")
    assert res.status_code == 200
    assert res.headers.get("Cache-Control") == "no-store"


def test_versioned_javascript_keeps_the_long_cache(static_client):
    """The query string carries the version, so the file body may be cached forever."""
    res = static_client.get("/static/js/app.js", params={"v": _BUILD})
    assert res.status_code == 200
    cache_control = res.headers.get("Cache-Control", "")
    assert "no-store" not in cache_control
    assert "max-age=31536000" in cache_control
    assert "immutable" in cache_control


def test_unversioned_static_asset_revalidates_instead_of_immutable(static_client):
    """Med #12: an unversioned `/static/*` fetch must get `no-cache`, never `immutable`."""
    res = static_client.get("/static/js/app.js")
    assert res.status_code == 200
    cache_control = res.headers.get("Cache-Control", "")
    assert cache_control == "no-cache"
    assert "immutable" not in cache_control


def test_html_shell_with_query_or_wildcard_accept_is_still_no_store(static_client):
    """Med #12: `.html` always gets `no-store` regardless of `?v=` or `Accept: */*`."""
    res = static_client.get(
        "/static/index.html",
        params={"v": _BUILD},
        headers={"Accept": "*/*"},
    )
    assert res.status_code == 200
    assert res.headers.get("Cache-Control") == "no-store"


def test_app_js_warns_on_column_count_mismatch():
    """The row/header self-check exists and only warns -- it must not repair the DOM."""
    src = open(os.path.join(_WEB_DIR, "static", "js", "app.js"), encoding="utf-8").read()
    assert "checkHoldingsTableColumnAlignment" in src
    assert "静态资源版本不一致" in src
    assert "Ctrl+Shift+R" in src
    start = src.index("function checkHoldingsTableColumnAlignment")
    body = src[start:start + 1600]
    assert "console.warn" in body
    # Read-only guarantee: no DOM mutation inside the check.
    for forbidden in (".textContent =", ".innerHTML =", ".appendChild(", ".removeChild("):
        assert forbidden not in body, (
            f"the column self-check must never mutate the DOM ({forbidden!r} found); "
            "it exists only to point the operator at a hard refresh"
        )
