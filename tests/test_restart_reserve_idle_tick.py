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


@pytest.mark.parametrize("fault", [None, "unknown_reader", "uninstalled_owner"])
def test_same_incident_inspect_accepts_prior_approved_reader_only(completed_rollback, tmp_path, monkeypatch, fault):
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
    owners = []
    def installed(value, folder):
        if fault == "uninstalled_owner": raise cap.Preserve("uninstalled owner")
        owners.append(value)
        return tmp_path / "installed.json"
    monkeypatch.setattr(cap, "_installed_owner_manifest", installed)
    if fault is not None:
        if fault == "unknown_reader": reader.write_bytes(b"unknown-reader")
        with pytest.raises(cap.Preserve):
            cap.inspect(manifest, require_capacity=False)
    else:
        from types import SimpleNamespace
        from scripts import pantheon_content_runtime_promotion as promotion
        authority = promotion._pg_q_clear(SimpleNamespace(capacity_stop_handoff=True), manifest, require_capacity=False)
        assert authority["incident_id"] == c.incident["incident_id"]
        assert owners == [manifest]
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


def test_current_owner_query_inherits_remaining_native_deadline(completed_rollback, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import pantheon_content_runtime_promotion as promotion
    c = completed_rollback
    request = SimpleNamespace(old_manifest_path=tmp_path / "current.json")
    commands = promotion._PublisherGuardCommands(request)
    commands.deadline = 123.456
    seen = []
    def refuse(path, query, expected_digest):
        seen.append(query)
        assert query is not commands and query.receipt is None and query.runner is None
        assert query.deadline == commands.deadline
        raise cap.Preserve("bounded-validation-failed")
    monkeypatch.setattr(promotion, "_pg_load_manifest", refuse)
    with pytest.raises(cap.Preserve, match="bounded-validation-failed"):
        cap.verify_old(request, c.manifest, commands)
    assert len(seen) == 1


@pytest.mark.parametrize("fault", [None, "dirty", "runtime_drift", "orphan", "plist"])
def test_current_owner_branch_preserves_runtime_and_process_rejection(completed_rollback, tmp_path, monkeypatch, fault):
    from types import SimpleNamespace
    from scripts import pantheon_content_runtime_promotion as promotion
    c = completed_rollback
    actor = tmp_path / "installed-actor"
    actor.mkdir()
    manifest = {**c.manifest, "actor_root": str(actor), "actor_head": "c" * 40}
    request = SimpleNamespace(old_manifest_path=tmp_path / "installed.json", launch_agents_dir=tmp_path,
        source_repo=tmp_path, transaction_root=tmp_path, expected_remote="official-origin")
    before = c.state.read_bytes()
    monkeypatch.setattr(promotion, "_pg_load_manifest", lambda *args: manifest)
    def installed(*args):
        if fault == "plist": raise cap.Preserve("plist owner drift")
        return request.old_manifest_path
    monkeypatch.setattr(cap, "_installed_owner_manifest", installed)
    monkeypatch.setattr(promotion, "_pg_q_remote", lambda *args: "d" * 40)
    def git(query, repo, *args):
        if args[:2] == ("diff", "--quiet"):
            for name in ("pantheon_content_runtime_manifest.py", "pantheon_runtime_activation.py",
                         "pantheon_content_runtime_promotion.py", "pantheon_capacity_stop_handoff.py", "agy_gemini_runner.py"):
                assert "scripts/" + name in args
            if fault == "runtime_drift": raise promotion.PromotionError("runtime drift")
        if args[0] == "rev-parse": return manifest["actor_head"]
        if args[0] == "remote": return request.expected_remote
        if args[0] == "status": return " M runtime.py" if fault == "dirty" else ""
        return ""
    monkeypatch.setattr(promotion, "_pg_git", git)
    from scripts import agy_content_publisher as publisher
    monkeypatch.setattr(publisher, "validate_runtime_checkout", lambda *args: None)
    original_sha = cap.guard._file_sha256
    target_guard = actor / "scripts/pantheon_content_capacity_guard.py"
    monkeypatch.setattr(cap.guard, "_file_sha256", lambda path: cap.GUARD_CODE if path == target_guard else original_sha(path))
    boots, owners = [], []
    monkeypatch.setattr(cap, "_boot", lambda query, expected: boots.append(expected))
    monkeypatch.setattr(cap, "_services", lambda *args, **kwargs: {"service": {"pids": []}})
    def processes(owner, *args):
        owners.append(owner["actor_root"])
        if fault == "orphan": raise cap.Preserve("active orphan")
    monkeypatch.setattr(cap, "_processes", processes)
    if fault is None:
        assert cap.verify_old(request, manifest, lambda argv: None) is None
        assert owners == [c.incident["owned_roots"]["actor_root"], manifest["actor_root"]]
        assert boots == [c.proof.boot_epoch]
    else:
        with pytest.raises((cap.Preserve, promotion.PromotionError)):
            cap.verify_old(request, manifest, lambda argv: None)
    assert c.state.read_bytes() == before


def test_native_finalizer_query_preserves_outer_readback_receipt(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import pantheon_content_runtime_promotion as promotion
    request = SimpleNamespace(new_manifest_path=tmp_path / "new.json", transaction_root=tmp_path)
    receipt = {"plan": {"manifest_digest": "a" * 64,
        "guard_stop_authority": {"incident_id": cap.runtime.RESTART_RESERVE_CAPACITY_INCIDENT}}, "events": []}
    commands = promotion._PublisherGuardCommands(request, receipt=receipt)
    closed = [False]
    monkeypatch.setattr(promotion, "_pg_load_manifest", lambda *args: {})
    monkeypatch.setattr(promotion, "_pg_capacity_stop_barrier", lambda *args: None)
    monkeypatch.setattr(promotion, "_pg_published_remote", lambda *args: {"status": "TARGET"})
    monkeypatch.setattr(promotion, "_pg_capacity_stop_match", lambda *args, **kwargs: {"closed": closed[0]})
    monkeypatch.setattr(promotion, "_pg_capacity_stop_target_service", lambda *args: {"identity": {"runs": [1]}})
    def finalize(req, outer, manifest, query):
        assert req is request and outer is receipt
        assert isinstance(query, promotion._PublisherGuardCommands) and query is not commands
        assert query.receipt is None and query.runner is None
        closed[0] = True
        return True
    monkeypatch.setattr(cap, "finalize", finalize)
    assert promotion._pg_capacity_stop_finalize(request, receipt, commands) is True
    saved = json.loads((tmp_path / "publisher-guard-receipt.json").read_bytes())
    assert len(saved["events"]) == 1
    assert saved["events"][0]["action"] == "finalize-capacity-stop-handoff"
    assert saved["events"][0]["outcome"] == "READBACK" and saved["events"][0]["closed"] is True
