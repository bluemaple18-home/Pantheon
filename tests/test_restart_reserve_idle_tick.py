"""原finalizer：EX已拒絕真工作時，原生例行tick計數仍會前進。"""
import json
from copy import deepcopy
from pathlib import Path
import pytest
import test_restart_reserve_handoff as original
from test_restart_reserve_handoff import completed_rollback
from scripts import pantheon_capacity_stop_handoff as cap


def test_original_finalizer_accepts_owned_blocked_tick_during_capacity_sample(completed_rollback, tmp_path, monkeypatch):
    native_finalize = cap.finalize
    seen = []
    def finalize_with_native_idle_tick(request, receipt, manifest, commands):
        services = cap._services
        snapshot = cap.guard._snapshot
        ticks = [1]
        def read_services(*args, **kwargs):
            rows = deepcopy(services(*args, **kwargs))
            for row in rows.values(): row["runs"] = [ticks[0]]
            return rows
        def sample_under_original_ex(*args, **kwargs):
            result = snapshot(*args, **kwargs)
            cap.runtime.assert_runtime_shutdown_lease(Path(manifest["publisher_state_root"]))
            ticks[0] += 1
            seen.append(ticks[0])
            return result
        with monkeypatch.context() as context:
            context.setattr(cap, "_services", read_services)
            context.setattr(cap.guard, "_snapshot", sample_under_original_ex)
            return native_finalize(request, receipt, manifest, commands)
    monkeypatch.setattr(cap, "finalize", finalize_with_native_idle_tick)
    original.test_completed_rollback_finalizer_and_real_runtime_reader_share_one_proof(completed_rollback, tmp_path, monkeypatch, None)
    assert len(seen) >= 2


def test_current_owner_never_skips_original_stop_proof(completed_rollback, tmp_path):
    c = completed_rollback
    Path(c.incident["stop_action_receipt"]["path"]).unlink()
    from types import SimpleNamespace
    request = SimpleNamespace(old_manifest_path=tmp_path / "current.json")
    with pytest.raises((cap.Preserve, OSError, cap.activation.RuntimeActivationError)):
        cap.verify_old(request, c.manifest, lambda argv: None)
    assert json.loads(c.state.read_bytes())["status"] == "OPERATOR_REQUIRED"
