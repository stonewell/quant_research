"""100% offline unit tests for `AT10` -- `web/livetrading/storage.py` effective_params
inspection, orphan `.tmp` isolation, and cleanup.
"""

from __future__ import annotations

import json
import os
import sys

_WEB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(os.path.dirname(_WEB_DIR))
for _p in (_WEB_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import storage  # noqa: E402


def _write_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)


def test_at10_is_run_dir_ignores_orphan_effective_params_tmp(tmp_path):
    """An orphan `effective_params.json.tmp` alone must NEVER make `is_run_dir` return True."""
    orphan_dir = tmp_path / "orphan_only"
    orphan_dir.mkdir()
    (orphan_dir / storage.EFFECTIVE_PARAMS_TMP_FILENAME).write_text(
        '{"strategy_id": "x", "params": {}}', encoding="utf-8"
    )

    assert storage.is_run_dir(str(orphan_dir)) is False
    assert storage.has_stage2_artifact(str(orphan_dir)) is False


def test_at10_inspect_effective_params_four_states(tmp_path):
    """`inspect_effective_params` distinguishes valid, corrupt, orphan-tmp, and absent/summary states."""
    # 1. Valid effective_params.json -> CAPTURED / ok
    d_ok = tmp_path / "ok"
    d_ok.mkdir()
    payload = {"strategy_id": "equal_weight", "params": {"min_entry_bars": {"resolved": 2}}}
    _write_json(d_ok / storage.EFFECTIVE_PARAMS_FILENAME, payload)
    info_ok = storage.inspect_effective_params(str(d_ok))
    assert info_ok["available"] is True
    assert info_ok["status"] == storage.EFFECTIVE_PARAMS_STATUS_CAPTURED
    assert info_ok["reason"] == "ok"
    assert info_ok["orphan_tmp_present"] is False
    assert info_ok["payload"] == payload

    # 2. Corrupt JSON effective_params.json -> CAPTURE_FAILED / corrupt_effective_params
    d_corrupt = tmp_path / "corrupt"
    d_corrupt.mkdir()
    (d_corrupt / storage.EFFECTIVE_PARAMS_FILENAME).write_text("{broken json", encoding="utf-8")
    info_corrupt = storage.inspect_effective_params(str(d_corrupt))
    assert info_corrupt["available"] is False
    assert info_corrupt["status"] == storage.EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED
    assert info_corrupt["reason"] == "corrupt_effective_params"

    # 3. Missing final file, orphan .tmp present -> CAPTURE_FAILED / orphan_tmp_without_final
    d_orphan = tmp_path / "orphan"
    d_orphan.mkdir()
    (d_orphan / storage.EFFECTIVE_PARAMS_TMP_FILENAME).write_text(
        json.dumps(payload), encoding="utf-8"
    )
    info_orphan = storage.inspect_effective_params(str(d_orphan))
    assert info_orphan["available"] is False
    assert info_orphan["status"] == storage.EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED
    assert info_orphan["orphan_tmp_present"] is True
    assert info_orphan["reason"] == "orphan_tmp_without_final"

    # 4a. Both missing, summary has CAPTURE_FAILED -> CAPTURE_FAILED / capture_failed_in_summary
    d_sum_fail = tmp_path / "sum_fail"
    d_sum_fail.mkdir()
    _write_json(
        d_sum_fail / "summary.json",
        {"effective_params_status": storage.EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED},
    )
    info_sum_fail = storage.inspect_effective_params(str(d_sum_fail))
    assert info_sum_fail["available"] is False
    assert info_sum_fail["status"] == storage.EFFECTIVE_PARAMS_STATUS_CAPTURE_FAILED
    assert info_sum_fail["reason"] == "capture_failed_in_summary"

    # 4b. Both missing, no failure in summary -> NOT_CAPTURED / not_captured
    d_empty = tmp_path / "empty"
    d_empty.mkdir()
    info_empty = storage.inspect_effective_params(str(d_empty))
    assert info_empty["available"] is False
    assert info_empty["status"] == storage.EFFECTIVE_PARAMS_STATUS_NOT_CAPTURED
    assert info_empty["reason"] == "not_captured"


def test_at10_storage_cleanup_orphan_tmp_preserves_final_file(tmp_path):
    """`storage.cleanup_orphan_effective_params_tmp` deletes `.tmp` and never touches final JSON."""
    final_path = tmp_path / storage.EFFECTIVE_PARAMS_FILENAME
    tmp_path_file = tmp_path / storage.EFFECTIVE_PARAMS_TMP_FILENAME
    final_path.write_text('{"strategy_id": "x", "params": {}}', encoding="utf-8")

    assert storage.cleanup_orphan_effective_params_tmp(str(tmp_path)) is False

    tmp_path_file.write_text('{"partial": 1', encoding="utf-8")
    assert storage.cleanup_orphan_effective_params_tmp(str(tmp_path)) is True
    assert not tmp_path_file.exists()
    assert final_path.read_text(encoding="utf-8") == '{"strategy_id": "x", "params": {}}'
