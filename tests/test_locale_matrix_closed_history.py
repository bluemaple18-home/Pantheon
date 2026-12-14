from __future__ import annotations

from pathlib import Path
import json

import pytest

from scripts import agy_content_publisher as publisher
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_snapshot import snapshot_repo


def _closed_history(queue: Path, run_id: str = "closed-legacy") -> tuple[Path, Path, dict]:
    """沿既有終態器建立無 identity 的封定歷史，不偽造 proof。"""
    missing = queue / "gsc-copy" / run_id
    state = {"schema_version": 1, "run_id": run_id, "run_dir": str(missing),
             "status": "active", "correlation_id": run_id + "-correlation"}
    path = coordinator._state_path(run_id, queue)
    coordinator.atomic_write_json(path, state)
    digest = coordinator._canonical_json_file_sha256(state)
    result = coordinator.terminalize_dangling_active_run(
        queue, expected_run_id=run_id, expected_run_dir=missing,
        expected_registry_digest=digest, reason="UNRECOVERABLE_RUN_DIR_MISSING", execute=True,
    )
    receipt = queue / result["receipt"]
    proof = coordinator.read_dangling_active_terminalization(
        queue, expected_run_id=run_id, expected_run_dir=missing,
        expected_registry_digest=digest, reason="UNRECOVERABLE_RUN_DIR_MISSING",
    )
    assert result["status"] == "terminalized" and proof["status"] == "already_terminalized"
    return path, receipt, json.loads(path.read_text())


def test_closed_legacy_history_does_not_reserve_unrelated_native_slot(snapshot_repo, tmp_path: Path) -> None:
    """canonical proof 已閉合的無身份歷史不得封鎖新語系准入或被回填。"""
    root, _ = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "publisher-state"
    path, receipt, state = _closed_history(queue)
    assert state["status"] == "failed" and state["error_type"] == "DanglingActiveRunTerminalized"
    assert "identity_envelope" not in state
    before = {p: p.read_bytes() for p in (path, receipt)}
    assert publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", "en") == []
    assert {p: p.read_bytes() for p in before} == before


def _snapshot(queue: Path) -> dict[str, bytes]:
    return {str(path.relative_to(queue)): path.read_bytes() for path in queue.rglob("*") if path.is_file()}


def test_four_closed_histories_remain_byte_identical(snapshot_repo, tmp_path: Path) -> None:
    """對照現役四筆封定歷史：八份 state/proof 不回填、不刪除。"""
    root, _ = snapshot_repo
    queue = tmp_path / "queue"
    for index in range(4):
        _closed_history(queue, f"closed-legacy-{index}")
    before = _snapshot(queue)
    assert publisher.locale_slot_owners(root, queue, tmp_path / "state", "TOPIC-FIRST", "en") == []
    assert _snapshot(queue) == before


@pytest.mark.parametrize("defect", [
    "missing_receipt", "tampered_receipt", "state_drift", "unclosed_failed", "active",
    "missing_terminal", "invalid_identity", "noncanonical_state", "executable_work",
])
def test_unproven_or_executable_history_still_blocks(snapshot_repo, tmp_path: Path, defect: str) -> None:
    """沒有閉合 canonical proof 或仍有執行工作時，維持原 fail-closed。"""
    import hashlib

    root, _ = snapshot_repo
    queue = tmp_path / "queue"
    path, receipt, state = _closed_history(queue)
    if defect == "missing_receipt":
        receipt.unlink()
    elif defect == "tampered_receipt":
        changed = json.loads(receipt.read_text())
        changed["after_digest"] = "0" * 64
        pipeline.write_json(receipt, changed)
    elif defect == "noncanonical_state":
        pipeline.write_json(path.parent / "duplicate.json", state)
    elif defect == "executable_work":
        namespace = hashlib.sha256(state["run_id"].encode()).hexdigest()[:24]
        pipeline.write_json(queue / "outbox" / "still-pending.json", {"namespace": namespace})
    else:
        if defect == "state_drift":
            state["correlation_id"] = "changed-after-terminalization"
        elif defect == "unclosed_failed":
            state["error_type"] = "ValueError"
        elif defect == "active":
            state["status"] = "active"
        elif defect == "missing_terminal":
            state.pop("dangling_active_terminalization")
        elif defect == "invalid_identity":
            state["identity_envelope"] = {}
        pipeline.write_json(path, state)
    before = _snapshot(queue)
    with pytest.raises(publisher.PublishBlocked, match="identity|unknown"):
        publisher.locale_slot_owners(root, queue, tmp_path / "state", "TOPIC-FIRST", "en")
    assert _snapshot(queue) == before


def test_closed_history_allows_registration_but_keeps_true_owner(snapshot_repo, tmp_path: Path, monkeypatch) -> None:
    """正常登記可通過封定歷史；真正同 slot owner 仍拒絕後來的 run。"""
    from test_locale_matrix_ownership import _register_native

    root, sha = snapshot_repo
    queue, state_root = tmp_path / "queue", tmp_path / "state"
    path, receipt, _ = _closed_history(queue)
    before = {p: p.read_bytes() for p in (path, receipt)}
    monkeypatch.setattr(pipeline, "CREATE_INPUT_REPO_ROOT", root)
    context = {"root": root, "sha": sha, "queue": queue, "state_root": state_root, "tmp": tmp_path}
    brief, owner = _register_native(context, "first-native")
    target = json.loads(brief.read_text())["articles"][0]["target"]
    owners = publisher.locale_slot_owners(root, queue, state_root, "TOPIC-FIRST", "en", target=target)
    assert any(fact["run_id"] == owner["run_id"] for fact in owners)
    with pytest.raises(ValueError, match="owner|reservation"):
        _register_native(context, "competing-native")
    assert {p: p.read_bytes() for p in before} == before
