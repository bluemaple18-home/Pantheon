"""換版後沿原交易封存舊權威，不再把舊owner等同即時plist。"""
import json
from pathlib import Path
from types import SimpleNamespace
import pytest
from test_restart_reserve_handoff import completed_rollback
from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_runtime_promotion as promotion


@pytest.mark.parametrize("drift", [None, "target_manifest", "old_manifest", "no_target_proof", "missing_plan"])
def test_post_install_pending_recovery_uses_sealed_target_and_old_authority(completed_rollback, tmp_path, monkeypatch, drift):
    c = completed_rollback
    old_actor = tmp_path / "old-installed-actor"
    source = old_actor / "scripts"
    source.mkdir(parents=True)
    reader = source / "pantheon_content_runtime_manifest.py"
    reader.write_bytes(b"previous-approved-reader")
    monkeypatch.setattr(cap, "RESTART_RESERVE_PREVIOUS_READER", cap.guard._file_sha256(reader))
    c.proof.reader = cap.guard._file_sha256(Path(cap.runtime.__file__))
    original_sha = cap.guard._file_sha256
    old_guard = source / "pantheon_content_capacity_guard.py"
    monkeypatch.setattr(cap.guard, "_file_sha256", lambda path: cap.GUARD_CODE if path == old_guard else original_sha(path))
    old = {**c.manifest, "actor_root": str(old_actor)}
    target = {**c.manifest, "actor_root": str(Path(cap.__file__).resolve().parents[1])}
    def private(name, payload):
        path = tmp_path / name
        path.write_text(json.dumps(payload))
        path.chmod(0o600)
        return cap.activation.capture_file_identity(path)
    old_id, target_id = private("old.json", old), private("target.json", target)
    request = SimpleNamespace(old_manifest_path=Path(old_id["path"]), capacity_stop_handoff=True,
        attended_capacity_window=None, admission_mode="passive")
    files = {"guard_stop_authority": cap._authority(c.state, c.incident), "roots": {},
        "old_manifest": old_id, "shutdown_lease": private("work.lock", {}),
        "controller": private("controller.py", {}), "capacity_receipt": private("capacity.json", {}),
        "helpers": promotion._pg_helper_identities(request), "previous_authorities": {}}
    authority = {"request": promotion._pg_request_payload(request), "injected_runner": False,
        "files": files, "original_services": {label: {"topology": "LOADED"} for label in cap.runtime.SERVICE_LABELS},
        "original_disabled": []}
    receipt = {"plan": {"manifest": target_id, "manifest_digest": target["manifest_digest"]},
        "quiesce": {"authority": authority, "authority_digest": promotion._json_digest(authority)}}
    monkeypatch.setattr(promotion, "_pg_load_manifest", lambda path, *args: old if path == request.old_manifest_path else target)
    monkeypatch.setattr(cap, "_capacity", lambda roots: cap.guard.HOST_RESERVE_MIN_BYTES)
    def replaced(*args):
        raise cap.runtime.RuntimeManifestError("live plists already belong to target")
    monkeypatch.setattr(cap, "_installed_owner_manifest", replaced)
    observed = cap.inspect(target, require_capacity=False)
    assert not observed["closed"]
    before = c.state.read_bytes()
    if drift is not None:
        if drift in {"target_manifest", "old_manifest"}:
            identity = target_id if drift == "target_manifest" else old_id
            Path(identity["path"]).write_text("changed")
        elif drift == "no_target_proof":
            observed = None
        else:
            receipt.pop("plan")
        with pytest.raises((promotion.PromotionError, cap.Preserve, cap.runtime.RuntimeManifestError)):
            promotion._pg_q_authority(request, receipt, SimpleNamespace(runner=None), current_old=False,
                                      capacity_stop_target=observed)
    else:
        verified, _ = promotion._pg_q_authority(request, receipt, SimpleNamespace(runner=None), current_old=False,
                                              capacity_stop_target=observed)
        assert verified == old
    assert c.state.read_bytes() == before
