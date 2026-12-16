"""原同事故結案後，沿原封存入口恢復舊 reader 的隔離回歸。"""
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
import test_restart_reserve_handoff as original
from test_restart_reserve_handoff import completed_rollback
from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_release_preservation as preservation
from scripts import pantheon_content_runtime_promotion as promotion


@pytest.fixture
def closed_restart(completed_rollback, tmp_path, monkeypatch):
    c = completed_rollback
    initial = json.loads(c.state.read_bytes())
    initial["schema_version"] = 2
    cap.guard._write_state(c.state, initial)
    original.test_completed_rollback_finalizer_and_real_runtime_reader_share_one_proof(c, tmp_path, monkeypatch, None)
    current = json.loads(c.state.read_bytes())
    current["recovery_incident"]["attended_recovery"]["restart_measurement"]["measured_restart_bytes"] -= 1
    cap.guard._write_state(c.state, current)
    root = tmp_path / "chain"
    manifest_path = root / "target.json"
    manifest = json.loads(manifest_path.read_bytes())
    terminal_request = SimpleNamespace(transaction_root=root)
    terminal = cap.activation.load_action_receipt(root / "publisher-guard-receipt.json")
    event = promotion._pg_event(terminal_request, terminal, "finalize-capacity-stop-handoff")
    promotion._pg_finish(terminal_request, terminal, event, closed=True)
    request = SimpleNamespace(transaction_root=tmp_path / "rollback", old_manifest_path=manifest_path,
        controlled_quiesce=True, capacity_stop_handoff=False, attended_capacity_window=None)
    request.transaction_root.mkdir(mode=0o700)
    return SimpleNamespace(state=c.state, manifest=manifest, request=request, before=c.state.read_bytes())


def test_original_closed_history_allows_1826_reader_after_owned_retirement(closed_restart, tmp_path, monkeypatch):
    c = closed_restart
    source = subprocess.check_output(["git", "show", "8cbdfd9fed9e911735f22e8f937ff2bc1b6c472c:scripts/pantheon_content_runtime_manifest.py"], cwd=Path(__file__).resolve().parents[1])
    module_path = tmp_path / "previous_reader.py"
    module_path.write_bytes(source)
    spec = importlib.util.spec_from_file_location("previous_capacity_reader", module_path)
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    with pytest.raises(reader.RuntimeWorkBusy): reader._assert_capacity_stop_not_pending()
    plan = preservation.closed_history_plan(c.request, c.manifest)
    assert plan is not None, "新事故未進原結案封存入口，舊版仍拒絕，回退尚不相容"
    assert c.state.read_bytes() == c.before
    receipt = {"plan": {"closed_capacity_history": plan, "barrier": str(tmp_path / "not-published.barrier")}, "events": []}
    promotion._pg_save(c.request, receipt)
    with cap.runtime.runtime_shutdown_lease(Path(c.manifest["publisher_state_root"]), timeout_seconds=1):
        assert preservation.retire_closed_history(c.request, receipt, c.manifest)["status"] == "AFTER"
    assert Path(plan["archive"]).read_bytes() == c.before
    assert "recovery_incident" not in json.loads(c.state.read_bytes())
    before = c.state.read_bytes()
    reader._assert_capacity_stop_not_pending()
    assert c.state.read_bytes() == before


@pytest.mark.parametrize("fault", ["open", "telemetry", "terminal", "restart-proof", "unknown"])
def test_original_closed_history_preserves_unproven_restart(closed_restart, fault):
    c = closed_restart
    current = json.loads(c.state.read_bytes())
    if fault == "open": current["recovery_incident"]["status"] = "OPERATOR_REQUIRED"
    elif fault == "telemetry": current["telemetry_gaps"] = ["missing"]
    elif fault == "restart-proof": current["recovery_incident"]["attended_recovery"]["restart_measurement"]["measured_restart_bytes"] += 1
    elif fault == "unknown": current["recovery_incident"]["incident_id"] = "capacity-unowned"
    else:
        path = Path(current["recovery_incident"]["attended_recovery"]["handoff"]["plan"]["request"]["transaction_root"]) / "publisher-guard-receipt.json"
        terminal = json.loads(path.read_bytes())
        terminal["events"] = [e for e in terminal["events"] if e["action"] != "finalize-capacity-stop-handoff"]
        cap.guard._write_state(path, terminal)
    cap.guard._write_state(c.state, current)
    before = c.state.read_bytes()
    if fault == "unknown": assert preservation.closed_history_plan(c.request, c.manifest) is None
    else:
        with pytest.raises(Exception): preservation.closed_history_plan(c.request, c.manifest)
    assert c.state.read_bytes() == before
    assert not (c.request.transaction_root / "verified-closed-capacity.original.json").exists()
