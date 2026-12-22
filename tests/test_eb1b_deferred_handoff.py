"""事故限定的零次恢復交接；所有收據與原生觀測均為離線合成。"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import pantheon_capacity_stop_handoff as cap


@pytest.fixture
def deferred_case(tmp_path, monkeypatch):
    roots = {name: str(tmp_path / name) for name in cap.runtime.PATH_FIELDS}
    for path in roots.values():
        Path(path).mkdir()
    queue = Path(roots["queue_root"])
    labels = list(cap.runtime.SERVICE_LABELS[:-1])
    def write(path, value):
        cap.activation._write_private_json(path, value)
        return cap.activation.capture_file_identity(path, require_private=False)
    manifest = {**roots, "manifest_digest": "a" * 64, "generation": "eb1b-offline-fixture"}
    mf = write(tmp_path / "manifest.json", manifest)
    barrier = write(tmp_path / "barrier.json", {"status": "ACTIVE"})
    plists = {label: write(tmp_path / (label + ".plist"), {"Label": label}) for label in labels}
    from_device, device = 110, queue.stat().st_dev
    for record in [barrier, *plists.values()]:
        record["device"] = from_device
    state_path = queue / "capacity-guard-state.json"
    incident = {"schema_version": 2, "incident_id": "capacity-eb1b61f8c43fe1412da6",
        "status": "OPERATOR_REQUIRED", "automatic_recovery_authorized": False,
        "authorization_blocker": "deferred_stop_authority_drift", "stop_deferred_for_work": True,
        "attempts_started": 0, "max_attempts": 1, "started_epoch": cap.BOOT + 100,
        "stop_targets": labels, "stopped_services": [], "stopped_by_guard": [],
        "pre_stop_loaded_labels": labels, "disabled_labels_before_stop": [], "owned_labels": labels,
        "pre_stop_services": {label: {"topology": "LOADED"} for label in labels},
        "attempted_labels": [], "started_labels": [], "rollback": None,
        "stop_action_receipt": None, "resume_action_receipt": None, "rollback_action_receipt": None,
        "generation": manifest["generation"], "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": "b" * 64, "manifest_file": mf, "barrier": barrier,
        "plists": plists, "owned_roots": roots,
        "restart_projected_bytes": cap.guard.RECOVERY_PROJECTED_RESTART_BYTES}
    snapshot = {"status": "OPERATOR_REQUIRED", "recovery_incident": incident,
        "stop_floor_bytes": cap.guard.HOST_RESERVE_MIN_BYTES, "reasons": [],
        "telemetry_gaps": [], "bytes": 100, "file_count": 10}
    write(state_path, snapshot)
    proof = cap._IncidentProof(incident["incident_id"], cap.original_digest(incident), None, None,
        "NATIVE_PROMOTION_DEFERRED_STOP_POSTBOOT", "ATTENDED_DEFERRED_STOP_POSTBOOT_HANDOFF",
        boot_epoch=cap.BOOT + 200)
    original_policy = cap._policy
    monkeypatch.setattr(cap, "_policy", lambda ident: proof if ident == proof.incident else original_policy(ident))
    for name, value in {"EB1B_FROM_DEVICE": from_device, "EB1B_DEVICE": device,
            "EB1B_BOOT_EPOCH": proof.boot_epoch, "EB1B_VOLUME_UUID": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA",
            "EB1B_BOOT_UUID": "BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB"}.items():
        monkeypatch.setattr(cap, name, value, raising=False)
    capture = cap.activation.capture_file_identity
    internal = {state_path, Path(barrier["path"]), *(Path(x["path"]) for x in plists.values())}
    def mapped_capture(path, **kwargs):
        result = capture(path, **kwargs)
        return {**result, "device": device} if Path(path) in internal else result
    monkeypatch.setattr(cap.activation, "capture_file_identity", mapped_capture)
    monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity", lambda _p: {
        "device": device, "volume_uuid": "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA", "boot_uuid": "BBBBBBBB-BBBB-BBBB-BBBB-BBBBBBBBBBBB",
        "mount_point": "/System/Volumes/Data"})
    monkeypatch.setattr(cap, "_boot", lambda *_a, **_k: proof.boot_epoch)
    return SimpleNamespace(state=state_path, queue=queue, manifest=manifest, incident=incident, write=write, proof=proof)


@pytest.mark.parametrize("fault", [None, "changed_barrier", "changed_attempts", "stray_stop", "wrong_volume", "wrong_boot", "unobserved_epoch"])
def test_zero_attempt_handoff_preserves_original_and_rejects_drift(deferred_case, monkeypatch, fault):
    c = deferred_case
    if fault == "changed_barrier":
        Path(c.incident["barrier"]["path"]).write_text("tampered")
    elif fault == "changed_attempts":
        snapshot = json.loads(c.state.read_text())
        snapshot["recovery_incident"]["attempts_started"] = 1
        c.write(c.state, snapshot)
    elif fault == "stray_stop":
        c.write(cap.guard._recovery_action_receipt_path(c.state, c.incident, "stop"), {})
    if fault in {"wrong_volume", "wrong_boot", "unobserved_epoch"}:
        read_epoch = cap.activation.retired_postboot_volume_identity
        def changed_epoch(path):
            value = read_epoch(path)
            if fault == "unobserved_epoch":
                raise cap.activation.RuntimeActivationError("原生觀測不可用")
            value["volume_uuid" if fault == "wrong_volume" else "boot_uuid"] = "CCCCCCCC-CCCC-CCCC-CCCC-CCCCCCCCCCCC"
            return value
        monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity", changed_epoch)
    before = c.state.read_bytes()
    if fault:
        with pytest.raises((cap.Preserve, cap.activation.RuntimeActivationError, OSError)):
            cap.inspect(c.manifest, require_capacity=False)
    else:
        result = cap.inspect(c.manifest, require_capacity=False)
        assert result["closed"] is False
        assert result["authority"]["incident_id"] == c.incident["incident_id"]
        original = json.loads(c.state.read_text())["recovery_incident"]
        assert original["attempts_started"] == 0 and original["max_attempts"] == 1
        assert original["barrier"]["device"] == 110 and original["stop_action_receipt"] is None
    assert c.state.read_bytes() == before


def sample(**changes):
    return {"bytes": 100, "file_count": 10, "disk_total_bytes": 200 * cap.guard.GIB,
        "admission_available_bytes": 80 * cap.guard.GIB, "rss_bytes": 0, "swap_used_bytes": 0,
        "capacity_available": True, "rss_available": True, "swap_available": True, **changes}


def test_deferred_finalizer_and_real_runtime_reader_preserve_zero_attempt(deferred_case, tmp_path, monkeypatch):
    """原 finalizer→原事故判讀→正式准入均實跑；僅注入 OS/Git/未變的ACK感測。"""
    import time
    from scripts import pantheon_content_runtime_promotion as promotion
    c = deferred_case
    write = c.write
    from copy import deepcopy
    root = tmp_path / "chain"
    root.mkdir(mode=0o700)
    actor = Path(cap.__file__).resolve().parents[1]
    target = "c" * 40
    manifest = cap.runtime.build_manifest(actor_root=actor, queue_root=c.queue,
        publisher_state_root=Path(c.manifest["publisher_state_root"]), log_root=Path(c.manifest["log_root"]),
        identity="complete-rollback-next", generation="complete-rollback-next", actor_head=target)
    manifest_path = root / "target.json"
    write(manifest_path, manifest)
    ready = root / "ready"
    ready.mkdir()
    acknowledgements = {label: {"ack_digest": cap.digest(label)} for label in cap.runtime.SERVICE_LABELS}
    for label, ack in acknowledgements.items(): write(ready / (label + ".json"), ack)
    barrier = root / "active.barrier"
    write(barrier, {"ack_digests": [a["ack_digest"] for a in acknowledgements.values()]})
    barrier_result = {"acknowledgements": list(acknowledgements.values())}
    monkeypatch.setattr(cap.runtime, "validate_barrier", lambda *a, **k: barrier_result)
    monkeypatch.setattr(cap.runtime, "_load_readiness_ack", lambda path, m, label: acknowledgements[label])
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: sample())
    monkeypatch.setattr(cap.guard, "_host_capacity_sample", lambda *a, **k: sample())
    monkeypatch.setattr(promotion, "_pg_capacity_stop_source_proof", lambda *a, **k: None)
    monkeypatch.setattr(promotion, "_pg_remote", lambda *a, **k: {"status": "TARGET"})
    request = SimpleNamespace(transaction_root=root, source_repo=actor, target_sha=target,
        new_manifest_path=manifest_path, launch_agents_dir=tmp_path, capacity_stop_handoff=True)
    state = Path(manifest["publisher_state_root"])
    with cap.runtime.runtime_shutdown_lease(state, timeout_seconds=1):
        lock = cap.activation.capture_file_identity(state / "runtime-work.lock")
    lease = {key: lock[key] for key in ("device", "inode")}
    services = {label: {"states": ["not running"], "pids": [],
        "paths": [(c.incident["plists"][label]["path"] if label in c.incident["plists"] else str(tmp_path / (label + ".plist")))], "coalitions": {"resource": n + 1, "jetsam": n + 100}}
        for n, label in enumerate(cap.runtime.SERVICE_LABELS)}
    installed = {}
    staged = {}
    stage = root / "staged"
    stage.mkdir()
    for label in cap.runtime.SERVICE_LABELS:
        staged[label] = write(stage / (label + ".plist"),
            {"Label": label, "generation": manifest["generation"]})
    guard_plist = tmp_path / (cap.GUARD + ".plist")
    write(guard_plist, {"Label": cap.GUARD, "generation": c.manifest["generation"]})
    monkeypatch.setattr(cap, "EB1B_GUARD_PLIST", cap.guard._file_sha256(guard_plist))
    monkeypatch.setattr(cap, "EB1B_COALITIONS", {
        label: (service["coalitions"]["resource"], service["coalitions"]["jetsam"])
        for label, service in services.items()})
    monkeypatch.setattr(cap, "_services", lambda *a, **k: services)
    def processes(*args):
        observation = {"status": "OBSERVED", "active": [], "resample_required": False,
            "processes": {}, "groups": [], "seen_labels": list(cap.runtime.SERVICE_LABELS[:-1]),
            "sampled_at": time.time()}
        return {**observation, "observation": observation}
    monkeypatch.setattr(cap, "_processes", processes)
    def commands(argv):
        assert argv == ["/usr/sbin/sysctl", "-n", "kern.boottime"]
        return SimpleNamespace(returncode=0, stderr="", stdout=f"{{ sec = {c.proof.boot_epoch}, usec = 0 }}")
    request.old_manifest_path = Path(c.incident["manifest_file"]["path"])
    assert cap.verify_old(request, c.manifest, commands) is None
    release = {"tag_ref": "refs/tags/v0.0.9", "tag_object_sha": "d" * 40, "tag_commit_sha": target}
    plan = {"request": {"transaction_root": str(root), "capacity_stop_handoff": True},
        "guard_stop_authority": cap._authority(c.state, c.incident),
        "helpers": promotion._pg_helper_identities(request), "manifest": cap.activation.capture_file_identity(manifest_path),
        "manifest_digest": manifest["manifest_digest"], "actor_root": str(actor), "state_root": str(state),
        "target_labels": list(cap.runtime.SERVICE_LABELS), "shutdown_lease": lease,
        "ready_root": str(ready), "barrier": str(barrier),
        "staged_plists": staged, "release": release}
    receipt = {"plan": plan, "plan_digest": cap.digest(plan), "events": [],
        "permit_revoked": True, "ex_releases": [{"fd_closed": True}], "lease": lease}
    receipt["events"].append({"action": "source-push", "outcome": "READBACK", "target_sha": target,
        "release": release, "remote": {"status": "TARGET"}})
    cap.record_restart_sample(request, receipt, manifest, "before-bootstrap")
    for label in cap.runtime.SERVICE_LABELS:
        # 原 install-plist 會以原子 replace 換上新世代，而非沿用舊 inode。
        path = tmp_path / (label + ".plist")
        replacement = path.with_suffix(".replacement")
        write(replacement, json.loads(Path(staged[label]["path"]).read_text()))
        replacement.replace(path)
        installed[label] = cap.activation.capture_file_identity(path)
        receipt["events"].extend([
            {"action": "install-plist", "outcome": "READBACK", "label": label, "identity": installed[label]},
            {"action": "bootstrap", "outcome": "READBACK", "label": label, "returncode": 0,
             "after": {"topology": "LOADED"}, "capacity_target_binding": services[label]["coalitions"]}])
        cap.record_restart_sample(request, receipt, manifest, "after-bootstrap:" + label)
    receipt["events"].append({"action": "activate-barrier", "outcome": "READBACK", "result": barrier_result,
        "ack_files": {label: cap.activation.capture_file_identity(ready / (label + ".json"))
                      for label in cap.runtime.SERVICE_LABELS}, "acknowledgements": list(acknowledgements.values())})
    promotion._pg_save(request, receipt)
    original = deepcopy(c.incident)
    assert cap.finalize(request, receipt, manifest, commands) is True
    result = json.loads(c.state.read_text())
    closed = result["recovery_incident"]
    assert result["status"] == "PASS" and closed["status"] == "RECOVERED"
    assert closed["attended_recovery"]["original_journal_sha256"] is None
    assert closed["stop_action_receipt"] is closed["resume_action_receipt"] is None
    assert closed["barrier"] == original["barrier"]
    assert closed["attempts_started"] == 0 and closed["automatic_recovery_authorized"] is False
    assert cap.original_digest(closed) == c.proof.original
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", cap.runtime.SERVICE_LABELS[0])
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(c.queue))
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    before = c.state.read_bytes()
    cap.runtime._assert_capacity_stop_not_pending()
    assert c.state.read_bytes() == before
    assert cap.finalize(request, receipt, manifest, commands) is True
    assert c.state.read_bytes() == before
    closed["attended_recovery"]["restart_measurement"]["measured_restart_bytes"] += 1
    write(c.state, result)
    with pytest.raises(cap.runtime.RuntimeWorkBusy):
        cap.runtime._assert_capacity_stop_not_pending()


def test_old_plist_drift_rejected_before_original_install(deferred_case):
    c = deferred_case
    label = cap.runtime.SERVICE_LABELS[0]
    Path(c.incident["plists"][label]["path"]).write_text("wrong generation")
    request = SimpleNamespace(old_manifest_path=Path(c.incident["manifest_file"]["path"]),
        launch_agents_dir=Path(c.incident["plists"][label]["path"]).parent)
    before = c.state.read_bytes()
    with pytest.raises(cap.Preserve, match="原件內容"):
        cap.verify_old(request, c.manifest, None)
    assert c.state.read_bytes() == before
