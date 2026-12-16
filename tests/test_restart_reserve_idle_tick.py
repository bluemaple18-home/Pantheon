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


@pytest.mark.parametrize("accepted", [True, False])
def test_same_incident_inspect_accepts_prior_approved_reader_only(completed_rollback, tmp_path, monkeypatch, accepted):
    c = completed_rollback
    actor = tmp_path / "current-owner"
    source = actor / "scripts"
    source.mkdir(parents=True)
    reader = source / "pantheon_content_runtime_manifest.py"
    reader.write_bytes(b"prior-approved-reader")
    prior = cap.guard._file_sha256(reader)
    monkeypatch.setattr(cap, "RESTART_RESERVE_PREVIOUS_READER", prior)
    c.proof.reader = "f" * 64
    guard_file = source / "pantheon_content_capacity_guard.py"
    original_sha = cap.guard._file_sha256
    monkeypatch.setattr(cap.guard, "_file_sha256", lambda path: cap.GUARD_CODE if path == guard_file else original_sha(path))
    manifest = {**c.manifest, "actor_root": str(actor)}
    before = c.state.read_bytes()
    if not accepted:
        reader.write_bytes(b"unknown-reader")
        with pytest.raises(cap.Preserve, match="目標工作入口未裝入審定修補"):
            cap.inspect(manifest, require_capacity=False)
    else:
        assert cap.inspect(manifest, require_capacity=False)["closed"] is False
    assert c.state.read_bytes() == before


def test_current_owner_manifest_validation_stays_on_bounded_cli(completed_rollback, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import pantheon_content_runtime_promotion as promotion
    c = completed_rollback
    request = SimpleNamespace(old_manifest_path=tmp_path / "current.json")
    commands = lambda argv: None
    seen = []
    def refuse(path, query, expected_digest):
        seen.append((path, query, expected_digest))
        raise cap.Preserve("bounded-validation-failed")
    monkeypatch.setattr(promotion, "_pg_load_manifest", refuse)
    before = c.state.read_bytes()
    with pytest.raises(cap.Preserve, match="bounded-validation-failed"):
        cap.verify_old(request, c.manifest, commands)
    assert seen == [(request.old_manifest_path, commands, c.manifest["manifest_digest"])]
    assert c.state.read_bytes() == before
