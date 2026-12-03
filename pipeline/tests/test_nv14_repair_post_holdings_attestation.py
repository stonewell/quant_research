"""100% offline unit tests for `NV14` -- fail-closed `post_holdings.meta.json` attestation in
`scripts/repair_live_run_snapshots.py`.

Pins:
1. Post-D5 restatement happy path (both existing sidecar and `summary.json.post_holdings_written`
   detection): writes `.orig` backup, restates `post_holdings.json`, writes complete sidecar with
   `source="repair_restate"` and accurate positive-share `n_symbols`; `storage.classify_post_holdings_meta`
   reports `available=True, legacy=False`; `audit_run_archive` reports 0 `POST_HOLDINGS_MISSING`.
2. Fail-closed mid-write failure (simulated `OSError` on 2nd write [`post_holdings.json`] and
   3rd write [final `complete=True` sidecar]): leaves `complete=False` on disk;
   `classify_post_holdings_meta` returns `available=False, legacy=False, reason="post_holdings_meta_incomplete"`;
   `audit_run_archive` reports `POST_HOLDINGS_MISSING` with `legacy=False`.
3. Dry-run zero disk writes (no files created or modified, including `.orig` and sidecar).
4. Idempotency: second call leaves files untouched (`written=False`), preserves `.orig`, and
   `_persistable_file_entry(first) == _persistable_file_entry(second)`.
5. Pre-D5 legacy consistency: both direct `write_restated_post_holdings` and
   `repair_2026_10_27_post_holdings` do NOT create `post_holdings.meta.json`, preserve `.orig`,
   keep `post_holdings.json` byte-identical to `post_holdings.recomputed.json`, and produce
   identical `_persistable_file_entry` across first and second runs.
6. Script version bumped to `"1.3.0"`.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _load_module(name: str, relative_path: str):
    """Load a repo module by file path so `pipeline/.venv` does not require fastapi."""
    path = _REPO_ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


rep = _load_module("repair_live_run_snapshots_nv14", "scripts/repair_live_run_snapshots.py")
storage = _load_module("web_livetrading_storage_nv14", "web/livetrading/storage.py")
integrity = _load_module("check_live_run_integrity_nv14", "scripts/check_live_run_integrity.py")

POST = rep.POST_HOLDINGS_FILENAME
META = rep.POST_HOLDINGS_META_FILENAME


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _make_post_d5_instance(
    root: Path,
    date_str: str = "2026-11-16",
    inst: str = "142959",
    *,
    mode: str = "existing_sidecar",
    initial_book: Dict[str, Any] | None = None,
) -> Path:
    run_dir = root / date_str / inst
    run_dir.mkdir(parents=True, exist_ok=True)
    summary: Dict[str, Any] = {"as_of": date_str, "deploy_status": "SUCCESS"}
    if mode == "summary_flag":
        summary["post_holdings_written"] = True
    _write_json(run_dir / "summary.json", summary)
    _write_json(
        run_dir / "live_trading_ticket.json",
        {
            "ticket_schema": "lv2",
            "as_of": date_str,
            "execution_date": "2026-11-17",
            "orders": [
                {"symbol": "600519.SH", "action": "BUY", "target_shares": 200, "current_shares": 100},
                {"symbol": "601728.SH", "action": "BUY", "target_shares": 500, "current_shares": 0},
            ],
        },
    )
    book = initial_book if initial_book is not None else {"600519.SH": 100}
    (run_dir / POST).write_bytes(rep.json_bytes(book))
    if mode == "existing_sidecar":
        _write_json(
            run_dir / META,
            {
                "as_of": date_str,
                "complete": True,
                "n_symbols": 1,
                "generated_at": "2026-11-16T15:00:00+08:00",
                "source": "ticket",
            },
        )
    return run_dir


# ---------------------------------------------------------------------------
# 1. Post-D5 restate happy path (existing sidecar & summary flag)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["existing_sidecar", "summary_flag"])
def test_nv14_post_d5_restate_writes_complete_sidecar_and_passes_audit(tmp_path, mode):
    """Post-D5 restatement writes book + `.orig` + complete `repair_restate` sidecar and audits clean."""
    run_dir = _make_post_d5_instance(tmp_path, mode=mode)
    restated_book = {"600519.SH": 200, "000001.SZ": 0, "601728.SH": 500}
    restated_bytes = rep.json_bytes(restated_book)

    entry = rep.write_restated_post_holdings(
        run_dir,
        restated_bytes,
        as_of="2026-11-16",
        dry_run=False,
        action="restate post_holdings for NV14 test",
    )

    assert entry["written"] is True
    assert entry["post_holdings_written"] is True
    assert entry["post_holdings_meta_source"] == "repair_restate"
    assert entry["post_holdings_meta_n_symbols"] == 2
    assert (run_dir / POST).read_bytes() == restated_bytes

    # .orig backup preserved
    orig_book = rep.orig_path(run_dir / POST)
    assert orig_book.exists()
    assert _read_json(orig_book) == {"600519.SH": 100}
    if mode == "existing_sidecar":
        assert rep.orig_path(run_dir / META).exists()

    # Sidecar schema & positive-share count (0-share row excluded)
    meta_path = run_dir / META
    assert meta_path.exists()
    meta = _read_json(meta_path)
    assert meta["complete"] is True
    assert meta["source"] == "repair_restate"
    assert meta["n_symbols"] == 2
    assert meta["as_of"] == "2026-11-16"

    # Storage classifier agrees: usable, not legacy
    cls = storage.classify_post_holdings_meta(meta, file_exists=True)
    assert cls["available"] is True
    assert cls["legacy"] is False

    # Integrity audit reports 0 POST_HOLDINGS_MISSING findings
    audit = integrity.audit_run_archive(tmp_path, trading_days=[dt.date(2026, 11, 16)])
    missing = [f for f in audit["findings"] if f["code"] == "POST_HOLDINGS_MISSING"]
    assert missing == []
    assert audit["summary"]["post_holdings_legacy_rounds"] == 0
    assert audit["summary"]["post_holdings_current_losses"] == 0


# ---------------------------------------------------------------------------
# 2. Fail-closed mid-write failure (2nd and 3rd atomic writes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fail_on_call", [2, 3])
def test_nv14_fail_closed_mid_write_leaves_incomplete_sidecar_not_legacy(
    tmp_path, monkeypatch, fail_on_call
):
    """Crashing on write #2 (`post_holdings.json`) or write #3 (final sidecar) fails closed."""
    run_dir = _make_post_d5_instance(tmp_path, mode="summary_flag")
    restated_bytes = rep.json_bytes({"600519.SH": 200, "601728.SH": 500})

    real_write = rep.write_bytes_atomic
    calls = {"n": 0}
    expected_fail_name = POST if fail_on_call == 2 else META

    def _flaky_write(path: Path, data: bytes) -> None:
        if Path(path).name in (POST, META):
            calls["n"] += 1
            if calls["n"] == fail_on_call:
                assert Path(path).name == expected_fail_name
                raise OSError(f"simulated atomic write failure on call #{fail_on_call}")
        return real_write(path, data)

    monkeypatch.setattr(rep, "write_bytes_atomic", _flaky_write)

    with pytest.raises(OSError, match=f"call #{fail_on_call}"):
        rep.write_restated_post_holdings(
            run_dir,
            restated_bytes,
            as_of="2026-11-16",
            dry_run=False,
            action="restate fail-closed test",
        )

    # On-disk sidecar must remain `complete: false`
    meta = _read_json(run_dir / META)
    assert meta["complete"] is False

    # Storage classifier rejects as incomplete (never legacy)
    cls = storage.classify_post_holdings_meta(meta, file_exists=(run_dir / POST).exists())
    assert cls["available"] is False
    assert cls["legacy"] is False
    assert cls["reason"] == "post_holdings_meta_incomplete"

    # Integrity audit flags POST_HOLDINGS_MISSING with legacy=False (current round loss)
    audit = integrity.audit_run_archive(tmp_path, trading_days=[dt.date(2026, 11, 16)])
    missing = [f for f in audit["findings"] if f["code"] == "POST_HOLDINGS_MISSING"]
    assert len(missing) == 1
    assert missing[0]["legacy"] is False


# ---------------------------------------------------------------------------
# 3. Dry-run zero disk writes
# ---------------------------------------------------------------------------


def test_nv14_dry_run_writes_nothing(tmp_path):
    """`dry_run=True` must not create or modify any file (including `.orig` and sidecar)."""
    run_dir = _make_post_d5_instance(tmp_path, mode="summary_flag")
    snapshot_before = {
        p.name: p.read_bytes() for p in sorted(run_dir.iterdir()) if p.is_file()
    }

    entry = rep.write_restated_post_holdings(
        run_dir,
        rep.json_bytes({"600519.SH": 999}),
        as_of="2026-11-16",
        dry_run=True,
        action="dry-run restate",
    )

    assert entry["written"] is False
    assert entry["post_holdings_written"] is False
    assert entry["note"] == "dry-run"
    assert not (run_dir / META).exists()
    assert not rep.orig_path(run_dir / POST).exists()

    snapshot_after = {
        p.name: p.read_bytes() for p in sorted(run_dir.iterdir()) if p.is_file()
    }
    assert snapshot_after == snapshot_before


# ---------------------------------------------------------------------------
# 4. Idempotency across repeated calls
# ---------------------------------------------------------------------------


def test_nv14_post_d5_restate_is_idempotent(tmp_path):
    """Second call on an already-restated post-D5 round is a no-op with identical manifest entry."""
    run_dir = _make_post_d5_instance(tmp_path, mode="existing_sidecar")
    restated_bytes = rep.json_bytes({"600519.SH": 200, "601728.SH": 500})

    first = rep.write_restated_post_holdings(
        run_dir,
        restated_bytes,
        as_of="2026-11-16",
        dry_run=False,
        action="idempotent restate",
    )
    assert first["written"] is True

    book_bytes_after_first = (run_dir / POST).read_bytes()
    meta_bytes_after_first = (run_dir / META).read_bytes()
    orig_bytes_after_first = rep.orig_path(run_dir / POST).read_bytes()

    second = rep.write_restated_post_holdings(
        run_dir,
        restated_bytes,
        as_of="2026-11-16",
        dry_run=False,
        action="idempotent restate",
    )
    assert second["written"] is False
    assert second["post_holdings_written"] is True
    assert (run_dir / POST).read_bytes() == book_bytes_after_first
    assert (run_dir / META).read_bytes() == meta_bytes_after_first
    assert rep.orig_path(run_dir / POST).read_bytes() == orig_bytes_after_first
    assert rep._persistable_file_entry(first) == rep._persistable_file_entry(second)


# ---------------------------------------------------------------------------
# 5. Pre-D5 legacy round consistency (direct helper & repair_2026_10_27)
# ---------------------------------------------------------------------------


def test_nv14_pre_d5_legacy_round_stays_sidecar_free_and_idempotent(tmp_path):
    """Pre-D5 legacy dirs (no sidecar, no `post_holdings_written`) never get a synthetic sidecar."""
    # (a) Generic pre-D5 legacy dir via write_restated_post_holdings
    legacy_dir = tmp_path / "2026-10-26"
    legacy_dir.mkdir(parents=True)
    _write_json(legacy_dir / "summary.json", {"as_of": "2026-10-26", "deploy_status": "SUCCESS"})
    (legacy_dir / POST).write_bytes(rep.json_bytes({"600519.SH": 100}))
    recomputed_bytes = rep.json_bytes({"600519.SH": 200})

    e1 = rep.write_restated_post_holdings(
        legacy_dir,
        recomputed_bytes,
        as_of="2026-10-26",
        dry_run=False,
        action="legacy restate",
    )
    e2 = rep.write_restated_post_holdings(
        legacy_dir,
        recomputed_bytes,
        as_of="2026-10-26",
        dry_run=False,
        action="legacy restate",
    )
    assert not (legacy_dir / META).exists()
    assert rep.orig_path(legacy_dir / POST).exists()
    assert (legacy_dir / POST).read_bytes() == recomputed_bytes
    assert e1["written"] is True and e2["written"] is False
    assert rep._persistable_file_entry(e1) == rep._persistable_file_entry(e2)

    # (b) Synthetic 2026-10-27 via repair_2026_10_27_post_holdings
    runs_root = tmp_path / "runs_1027"
    dir_1027 = runs_root / "2026-10-27"
    dir_1027.mkdir(parents=True)
    _write_json(dir_1027 / "summary.json", {"as_of": "2026-10-27", "deploy_status": "SUCCESS"})

    expected_book = dict(rep.PREV_POST_EXPECTED_BOOK)
    before_book = dict(expected_book)
    for sym in rep.PHANTOM_SYMBOLS:
        before_book[sym] = rep.PHANTOM_SHARES

    recomputed_path = dir_1027 / "post_holdings.recomputed.json"
    recomputed_path.write_bytes(rep.json_bytes(expected_book))
    (dir_1027 / POST).write_bytes(rep.json_bytes(before_book))

    r1 = rep.repair_2026_10_27_post_holdings(runs_root, dry_run=False, log=[])
    r2 = rep.repair_2026_10_27_post_holdings(runs_root, dry_run=False, log=[])

    assert not (dir_1027 / META).exists()
    assert rep.orig_path(dir_1027 / POST).exists()
    assert (dir_1027 / POST).read_bytes() == recomputed_path.read_bytes()
    assert r1["written"] is True and r2["written"] is False
    assert rep._persistable_file_entry(r1) == rep._persistable_file_entry(r2)


# ---------------------------------------------------------------------------
# 6. Script version check
# ---------------------------------------------------------------------------


def test_nv14_script_version_is_1_3_0():
    assert rep.SCRIPT_VERSION == "1.3.0"
