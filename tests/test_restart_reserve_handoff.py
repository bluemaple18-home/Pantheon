"""同事故完成回退的唯讀承接，不觸碰正式服務或改寫原事故。"""
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import os
import pytest
from scripts import pantheon_capacity_stop_handoff as cap


def write(path, data):
    path.write_text(json.dumps(data, sort_keys=True))
    path.chmod(0o600)
    return cap.activation.capture_file_identity(path)


@pytest.fixture
def completed_rollback(tmp_path, monkeypatch):
    q, state, actor, logs = (tmp_path / n for n in ("queue", "state", "actor", "logs"))
    for p in (q, state, actor, logs): p.mkdir(mode=0o700)
    labels = list(cap.runtime.SERVICE_LABELS[:-1])
    roots = dict(zip(cap.runtime.PATH_FIELDS, map(str, (actor, q, state, logs))))
    manifest = {**roots, "manifest_digest": "a" * 64, "generation": "completed-rollback-fixture"}
    mf = write(tmp_path / "manifest.json", manifest)
    barrier = write(tmp_path / "barrier.json", {"status": "ACTIVE"})
    plists = {label: write(tmp_path / (label + ".plist"), {"Label": label}) for label in labels}
    incident = {"incident_id": "capacity-027ad7125d0cc3455ca1", "status": "OPERATOR_REQUIRED",
        "automatic_recovery_authorized": False, "authorization_blocker": "restart_measurement_outside_reserve",
        "attempts_started": 1, "max_attempts": 1, "started_epoch": cap.BOOT + 100,
        "pre_stop_services": {labels[0]: {"topology": "LOADED"}},
        "stop_targets": labels, "stopped_services": labels, "attempted_labels": labels, "started_labels": labels,
        "generation": manifest["generation"], "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": "b" * 64, "manifest_file": mf, "barrier": barrier,
        "plists": plists, "owned_roots": roots, "activation_verification": {},
        "restart_projected_bytes": cap.guard.RECOVERY_PROJECTED_RESTART_BYTES,
        "restart_measurement": {"measured_restart_bytes": cap.guard.RECOVERY_PROJECTED_RESTART_BYTES + 32505856,
            "projected_restart_bytes": cap.guard.RECOVERY_PROJECTED_RESTART_BYTES}}
    current = q / "capacity-guard-state.json"
    authority = {"schema_version": 1, **{k: incident[k] for k in (
        "generation", "manifest_digest", "runtime_identity_digest", "manifest_file", "barrier", "plists")}}
    journals = {}
    for action, status, suffix in (("stop", "STOPPED", "processes"),
                                   ("resume", "STARTED", "verification-processes"),
                                   ("rollback", "STOPPED", "processes")):
        path = cap.guard._recovery_action_receipt_path(current, incident, action)
        journal = path.with_name(f".{path.name}.{suffix}.json")
        seal = write(journal, {"schema_version": 1, "processes": {}, "groups": [],
            "seen_labels": labels, "resample_required": False, "boot_epoch": 90})
        journals[action] = seal["sha256"]
        drain = {"after_bootout": {"status": "DRAINED", "active": [], "journal": str(journal)}}
        doc = {"schema_version": 1, "action": "capacity-" + ("stop" if action == "rollback" else action),
            "status": status, "receipt_path": str(path), "incident_id": incident["incident_id"],
            "authority": authority, "domain": f"gui/{os.getuid()}", "labels": labels,
            "process_journal_path": str(journal), **{k: incident[k] for k in (
                "generation", "manifest_digest", "runtime_identity_digest", "owned_roots")}}
        if action == "resume":
            doc.update(attempted_labels=labels, started_labels=labels, services={})
        else:
            doc.update(stopped_labels=labels, process_drain=drain)
            if action == "stop": incident["canonical_process_drain"] = drain
            else:
                incident["rollback"] = {"status": "ROLLBACK_COMPLETE", "launchd_absent": True,
                    "stopped_labels": labels, "process_drain": drain,
                    "services": {l: {"post_stop": {"topology": "ABSENT"}} for l in labels}}
        incident[action + "_action_receipt"] = write(path, doc)
    snapshot = {"status": "OPERATOR_REQUIRED", "recovery_incident": incident,
        "stop_floor_bytes": cap.guard.HOST_RESERVE_MIN_BYTES, "reasons": [], "telemetry_gaps": [],
        "bytes": 100, "file_count": 10}
    write(current, snapshot)
    proof = SimpleNamespace(incident=incident["incident_id"], original=cap.original_digest(incident),
        stop_journal=journals["stop"], resume_journal=journals["resume"], rollback_journal=journals["rollback"],
        boot_epoch=90, completed_rollback=True, terminal_window=False,
        mode="RESTART_RESERVE_COMPLETE_ROLLBACK", result="ATTENDED_RESTART_RESERVE_HANDOFF")
    monkeypatch.setattr(cap, "RESTART_RESERVE_PROOF", proof, raising=False)
    return SimpleNamespace(queue=q, state=current, manifest=manifest, incident=incident, proof=proof)


def test_original_inspect_accepts_exact_completed_rollback_without_mutation(completed_rollback):
    c = completed_rollback
    before = c.state.read_bytes()
    result = cap.inspect(c.manifest, require_capacity=False)
    assert result["closed"] is False
    assert result["authority"]["incident_id"] == c.incident["incident_id"]
    assert c.state.read_bytes() == before


@pytest.mark.parametrize("fault", ["missing_rollback", "changed_rollback", "wrong_incident", "missing_resume", "changed_journal"])
def test_completed_rollback_keeps_missing_or_changed_proofs_closed(completed_rollback, fault):
    c = completed_rollback
    if fault == "wrong_incident":
        data = json.loads(c.state.read_text()); data["recovery_incident"]["incident_id"] = "capacity-unrelated"
        write(c.state, data)
    elif fault == "changed_journal":
        p = Path(c.incident["rollback_action_receipt"]["path"])
        j = Path(json.loads(p.read_text())["process_journal_path"]); write(j, {"schema_version": 0})
    else:
        key = "resume_action_receipt" if fault == "missing_resume" else "rollback_action_receipt"
        p = Path(c.incident[key]["path"])
        if fault.startswith("missing"): p.unlink()
        else: p.write_text("{}")
    before = c.state.read_bytes()
    with pytest.raises((cap.Preserve, cap.activation.RuntimeActivationError, OSError)):
        cap.inspect(c.manifest, require_capacity=False)
    assert c.state.read_bytes() == before


def sample(**changes):
    return {"bytes": 100, "file_count": 10, "disk_total_bytes": 200 * cap.guard.GIB,
        "admission_available_bytes": 80 * cap.guard.GIB, "rss_bytes": 0, "swap_used_bytes": 0,
        "capacity_available": True, "rss_available": True, "swap_available": True,
        "service_swap_used_bytes": 0, "service_swap_available": True, **changes}


def transaction(c, tmp_path):
    root = tmp_path / "transaction"
    root.mkdir(mode=0o700)
    plan = {"guard_stop_authority": cap._authority(c.state, c.incident)}
    return SimpleNamespace(transaction_root=root), {"plan": plan, "plan_digest": cap.digest(plan), "events": []}


def test_original_transaction_records_new_restart_proof_without_changing_incident(completed_rollback, tmp_path, monkeypatch):
    c = completed_rollback
    request, receipt = transaction(c, tmp_path)
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: sample())
    original = c.state.read_bytes()
    cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    with pytest.raises(cap.Preserve, match="量測未齊"):
        cap._restart_measurement(receipt, c.manifest)
    for label in cap.runtime.SERVICE_LABELS:
        cap.record_restart_sample(request, receipt, c.manifest, "after-bootstrap:" + label)
    cap.record_restart_sample(request, receipt, c.manifest, "finalize")
    result = cap._restart_measurement(receipt, c.manifest)
    assert result["measured_restart_bytes"] == 0
    assert result["projected_restart_bytes"] == cap.guard.RECOVERY_PROJECTED_RESTART_BYTES
    durable = json.loads((request.transaction_root / "publisher-guard-receipt.json").read_text())
    assert cap._restart_measurement(durable, c.manifest) == result
    assert c.state.read_bytes() == original


@pytest.mark.parametrize("change", [
    {"admission_available_bytes": 80 * cap.guard.GIB - cap.guard.RECOVERY_PROJECTED_RESTART_BYTES - 1},
    {"rss_bytes": cap.guard.RECOVERY_RSS_GROWTH_LIMIT_BYTES + 1},
    {"service_swap_used_bytes": cap.guard.RECOVERY_SWAP_GROWTH_LIMIT_BYTES + 1},
    {"rss_available": False}, {"bytes": cap.guard.MAX_BYTES + 1},
    {"file_count": cap.guard.MAX_FILE_COUNT + 1}, {"admission_available_bytes": None},
])
def test_unknown_or_over_budget_restart_is_durable_and_never_closes(completed_rollback, tmp_path, monkeypatch, change):
    c = completed_rollback
    request, receipt = transaction(c, tmp_path)
    current = sample()
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: current)
    original = c.state.read_bytes()
    cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    current = sample(**change)
    with pytest.raises(cap.Preserve):
        cap.record_restart_sample(request, receipt, c.manifest, "after-bootstrap:" + cap.runtime.SERVICE_LABELS[0])
    durable = json.loads((request.transaction_root / "publisher-guard-receipt.json").read_text())
    assert durable["events"][-1]["sample"] == current
    assert c.state.read_bytes() == original


def test_reentry_cannot_reset_failed_restart_high_water(completed_rollback, tmp_path, monkeypatch):
    c = completed_rollback
    request, receipt = transaction(c, tmp_path)
    current = sample()
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: current)
    cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    baseline = deepcopy(receipt["events"][0])
    current = sample(admission_available_bytes=80 * cap.guard.GIB - cap.guard.RECOVERY_PROJECTED_RESTART_BYTES - 1)
    with pytest.raises(cap.Preserve):
        cap.record_restart_sample(request, receipt, c.manifest, "after-bootstrap:" + cap.runtime.SERVICE_LABELS[0])
    current = sample()
    with pytest.raises(cap.Preserve, match="超出原預留"):
        cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    assert receipt["events"][0] == baseline


def test_bootstrapped_transaction_cannot_invent_a_restart_baseline(completed_rollback, tmp_path, monkeypatch):
    c = completed_rollback
    request, receipt = transaction(c, tmp_path)
    receipt["events"].append({"action": "bootstrap", "outcome": "READBACK"})
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: pytest.fail("不得補取假基線"))
    with pytest.raises(cap.Preserve, match="不得補造基線"):
        cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")


def test_old_incident_does_not_gain_a_new_sampling_requirement(monkeypatch):
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: pytest.fail("舊事故不可多跑取樣"))
    receipt = {"plan": {"guard_stop_authority": {"incident_id": cap.INCIDENT}}, "events": []}
    assert cap.record_restart_sample(None, receipt, {}, "before-bootstrap") is None


def test_bare_pass_does_not_reopen_completed_rollback_runtime(completed_rollback, monkeypatch):
    c = completed_rollback
    data = json.loads(c.state.read_text())
    data["status"] = "PASS"
    data["recovery_incident"]["status"] = "RECOVERED"
    write(c.state, data)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", cap.runtime.SERVICE_LABELS[0])
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(c.queue))
    before = c.state.read_bytes()
    with pytest.raises(cap.runtime.RuntimeWorkBusy):
        cap.runtime._assert_capacity_stop_not_pending()
    assert c.state.read_bytes() == before


@pytest.mark.parametrize("fault", [None, "wrong_volume", "wrong_boot", "replaced_file", "bad_plist"])
def test_manifest_device_mapping_requires_exact_original_and_native_epoch(tmp_path, monkeypatch, fault):
    import plistlib
    path = tmp_path / "original.json"
    real = write(path, {"manifest": "unchanged"})
    original = {**real, "device": real["device"] - 1}
    monkeypatch.setattr(cap, "RESTART_MANIFEST_SEAL", original)
    monkeypatch.setattr(cap, "RESTART_MOUNT", tmp_path)
    monkeypatch.setattr(cap, "RESTART_CURRENT_DEVICE", real["device"])
    def native(argv, **kwargs):
        if argv[0].endswith("diskutil"):
            payload = plistlib.dumps({"MountPoint": str(tmp_path), "FilesystemType": "apfs",
                "VolumeUUID": "other" if fault == "wrong_volume" else "30802630-CBA5-404D-8045-7B9952C7658D"})
            return SimpleNamespace(returncode=0, stderr=b"", stdout=b"bad" if fault == "bad_plist" else payload)
        return SimpleNamespace(returncode=0, stderr="", stdout="other" if fault == "wrong_boot" else "B8925FF5-A605-4551-BB9A-602944809747")
    monkeypatch.setattr(cap.subprocess, "run", native)
    if fault == "replaced_file":
        replacement = tmp_path / "replacement"
        replacement.write_bytes(path.read_bytes()); replacement.chmod(0o600); replacement.replace(path)
    if fault is None:
        assert cap._restart_manifest_seal(original)["inode"] == real["inode"]
        for key, value in (("inode", 0), ("sha256", "0" * 64), ("path", str(tmp_path / "foreign"))):
            with pytest.raises(cap.Preserve): cap._restart_manifest_seal({**original, key: value})
    else:
        with pytest.raises(cap.Preserve): cap._restart_manifest_seal(original)


def test_replayed_restart_sample_cannot_move_baseline_after_bootstrap(completed_rollback, tmp_path, monkeypatch):
    c = completed_rollback
    request, receipt = transaction(c, tmp_path)
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: sample())
    cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    receipt["events"].insert(0, {"action": "bootstrap", "outcome": "READBACK"})
    with pytest.raises(cap.Preserve, match="基線晚於啟動"):
        cap._restart_measurement(receipt, c.manifest, complete=False)


@pytest.mark.parametrize("finalizer_fault", [None, "over_budget", "missing_baseline", "foreign_plan"])
def test_completed_rollback_finalizer_and_real_runtime_reader_share_one_proof(completed_rollback, tmp_path, monkeypatch, finalizer_fault, separate_manifest=False):
    """原 finalizer→原事故判讀→正式准入均實跑；僅注入 OS/Git/未變的ACK感測。"""
    import time
    from scripts import pantheon_content_runtime_promotion as promotion
    c = completed_rollback
    root = tmp_path / "chain"
    root.mkdir(mode=0o700)
    actor = Path(cap.__file__).resolve().parents[1]
    target = "c" * 40
    manifest = cap.runtime.build_manifest(actor_root=actor, queue_root=c.queue,
        publisher_state_root=Path(c.manifest["publisher_state_root"]), log_root=Path(c.manifest["log_root"]),
        identity="complete-rollback-next", generation="complete-rollback-next", actor_head=target)
    manifest_path = (tmp_path / "release/staged/formal-manifest.json") if separate_manifest else root / "target.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    write(manifest_path, manifest)
    reader_sha = cap.guard._file_sha256(Path(cap.runtime.__file__))
    c.proof.reader = reader_sha
    c.proof.boot_epoch = cap.BOOT + 1000
    ready = root / "ready"
    ready.mkdir()
    acknowledgements = {label: {"ack_digest": cap.digest(label)} for label in cap.runtime.SERVICE_LABELS}
    for label, ack in acknowledgements.items(): write(ready / (label + ".json"), ack)
    barrier = (Path(manifest["publisher_state_root"]) / "four-lane-activation.barrier") if separate_manifest else root / "active.barrier"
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
        "paths": [str(tmp_path / (label + ".plist"))], "coalitions": {"resource": n + 1, "jetsam": n + 100}}
        for n, label in enumerate(cap.runtime.SERVICE_LABELS)}
    installed = {}
    for label in cap.runtime.SERVICE_LABELS:
        path = tmp_path / (label + ".plist")
        if not path.exists(): write(path, {"Label": label})
        installed[label] = cap.activation.capture_file_identity(path)
    release = {"tag_ref": "refs/tags/v0.0.9", "tag_object_sha": "d" * 40, "tag_commit_sha": target}
    plan = {"request": {"transaction_root": str(root), "capacity_stop_handoff": True, "new_manifest_path": str(manifest_path)},
        "guard_stop_authority": cap._authority(c.state, c.incident),
        "helpers": promotion._pg_helper_identities(request), "manifest": cap.activation.capture_file_identity(manifest_path),
        "manifest_digest": manifest["manifest_digest"], "actor_root": str(actor), "state_root": str(state),
        "target_labels": list(cap.runtime.SERVICE_LABELS), "shutdown_lease": lease,
        "ready_root": str(ready), "barrier": str(barrier),
        "staged_plists": installed, "release": release}
    if separate_manifest:
        old = deepcopy(c.manifest)
        original = cap.activation.capture_file_identity(c.state)
        opened = int(time.time()) - 2
        old["attended_capacity_window"] = f"{original['device']}:{original['inode']}:{original['sha256']}:{opened}:{opened+1}:{c.incident['incident_id']}"
        old["manifest_digest"] = cap.runtime._manifest_digest({k:v for k,v in old.items() if k != "manifest_digest"})
        old_path = root / "old-manifest.json"
        plan["old_manifest"] = write(old_path, old)
        request.old_manifest_path = old_path
        request.controlled_quiesce = True
        request.attended_capacity_window = None
        write(manifest_path.parent.parent / "request-promotion.json", plan["request"])
    receipt = {"plan": plan, "plan_digest": cap.digest(plan), "events": [],
        "permit_revoked": True, "ex_releases": [{"fd_closed": True}], "lease": lease}
    receipt["events"].append({"action": "source-push", "outcome": "READBACK", "target_sha": target,
        "release": release, "remote": {"status": "TARGET"}})
    cap.record_restart_sample(request, receipt, manifest, "before-bootstrap")
    for label in cap.runtime.SERVICE_LABELS:
        receipt["events"].extend([
            {"action": "install-plist", "outcome": "READBACK", "label": label, "identity": installed[label]},
            {"action": "bootstrap", "outcome": "READBACK", "label": label, "returncode": 0,
             "after": {"topology": "LOADED"}, "capacity_target_binding": services[label]["coalitions"]}])
        cap.record_restart_sample(request, receipt, manifest, "after-bootstrap:" + label)
    receipt["events"].append({"action": "activate-barrier", "outcome": "READBACK", "result": barrier_result,
        "ack_files": {label: cap.activation.capture_file_identity(ready / (label + ".json"))
                      for label in cap.runtime.SERVICE_LABELS}, "acknowledgements": list(acknowledgements.values())})
    promotion._pg_save(request, receipt)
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
    original = deepcopy(c.incident)
    if separate_manifest:
        import ast
        rt = cap.runtime
        node = next(n for n in ast.walk(ast.parse(Path(rt.__file__).read_text()))
                    if isinstance(n, ast.FunctionDef) and n.name == "park_attended_guard")
        namespace = dict(vars(rt))
        namespace.update(args=SimpleNamespace(service_label=rt.SERVICE_LABELS[-1], manifest=manifest_path, barrier=barrier), state_root=state)
        exec(compile(ast.Module(body=[node], type_ignores=[]), rt.__file__, 'exec'), namespace)
        park_guard = namespace['park_attended_guard']
        assert park_guard(manifest) is True
        saved_plan = deepcopy(receipt["plan"])
        saved_digest = receipt["plan_digest"]
        for fault in ("new_manifest_path", "manifest", "transaction_root", "incident_id"):
            receipt["plan"] = deepcopy(saved_plan)
            if fault == "manifest": receipt["plan"]["manifest"]["inode"] += 1
            elif fault == "incident_id": receipt["plan"]["guard_stop_authority"]["incident_id"] = "capacity-foreign"
            else: receipt["plan"]["request"][fault] = str(tmp_path / "foreign")
            receipt["plan_digest"] = cap.digest(receipt["plan"])
            promotion._pg_save(request, receipt)
            with pytest.raises(cap.Preserve):
                cap.terminal_guard_pending(manifest_path, manifest, receipt_path=root / "publisher-guard-receipt.json")
        receipt["plan"] = saved_plan; receipt["plan_digest"] = saved_digest
        promotion._pg_save(request, receipt)
    if finalizer_fault is not None:
        if finalizer_fault == "over_budget":
            monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: sample(
                admission_available_bytes=80 * cap.guard.GIB - cap.guard.RECOVERY_PROJECTED_RESTART_BYTES - 1))
        elif finalizer_fault == "missing_baseline":
            receipt["events"] = [e for e in receipt["events"] if e.get("phase") != "before-bootstrap"]
        else:
            next(e for e in receipt["events"] if e.get("phase") == "before-bootstrap")["plan_digest"] = "f" * 64
        before = c.state.read_bytes()
        with pytest.raises(cap.Preserve): cap.finalize(request, receipt, manifest, commands)
        assert c.state.read_bytes() == before
        return
    assert cap.finalize(request, receipt, manifest, commands) is True
    result = json.loads(c.state.read_text())
    closed = result["recovery_incident"]
    assert result["status"] == "PASS" and closed["status"] == "RECOVERED"
    assert closed["restart_measurement"] == original["restart_measurement"]
    assert closed["attempts_started"] == 1 and closed["automatic_recovery_authorized"] is False
    assert cap.original_digest(closed) == c.proof.original
    if separate_manifest:
        assert park_guard(manifest) is False
        promotion._pg_window_pair(request, old, manifest, receipt=receipt)
        for fault in ("old_window", "before", "new_window"):
            changed_old = deepcopy(old); changed_new = deepcopy(manifest)
            saved_result = deepcopy(result)
            if fault == "old_window": changed_old["attended_capacity_window"] += ":foreign"
            elif fault == "before":
                result["recovery_incident"]["attended_recovery"]["before"]["inode"] += 1
                write(c.state, result)
            else: changed_new["attended_capacity_window"] = old["attended_capacity_window"]
            with pytest.raises(promotion.PromotionError):
                promotion._pg_window_pair(request, changed_old, changed_new, receipt=receipt)
            result = saved_result; write(c.state, result)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", cap.runtime.SERVICE_LABELS[0])
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(c.queue))
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    before = c.state.read_bytes()
    cap.runtime._assert_capacity_stop_not_pending()
    assert c.state.read_bytes() == before
    closed = result["recovery_incident"]
    closed["attended_recovery"]["restart_measurement"]["measured_restart_bytes"] += 1
    write(c.state, result)
    with pytest.raises(cap.runtime.RuntimeWorkBusy):
        cap.runtime._assert_capacity_stop_not_pending()


@pytest.fixture(params=["capacity-2e2ad5a55b8d8aa215de", "capacity-39ecdc79a038aed61607"])
def rollback_unknown_handoff(completed_rollback, monkeypatch, request):
    """只在合成目錄綁定新事故；不改原事故的自動授權或計次。"""
    c = completed_rollback
    incident = deepcopy(c.incident)
    incident.update(incident_id=request.param,
        authorization_blocker="partial_recovery_rollback_unknown",
        recovery_failure="restart_measurement_outside_reserve", rollback_action_receipt=None,
        rollback={"reason": "runtime_shutdown_lease_unavailable", "services": {}, "status": "ROLLBACK_UNKNOWN"})
    journals = {}
    for action, suffix in (("stop", "processes"), ("resume", "verification-processes")):
        source = Path(incident[action + "_action_receipt"]["path"])
        document = json.loads(source.read_text())
        target = cap.guard._recovery_action_receipt_path(c.state, incident, action)
        journal = target.with_name("." + target.name + "." + suffix + ".json")
        write(journal, json.loads(Path(document["process_journal_path"]).read_text()))
        document.update(incident_id=incident["incident_id"], receipt_path=str(target), process_journal_path=str(journal))
        if action == "stop":
            document["process_drain"]["after_bootout"]["journal"] = str(journal)
            incident["canonical_process_drain"] = document["process_drain"]
        incident[action + "_action_receipt"] = write(target, document)
        journals[action] = cap.guard._file_sha256(journal)
    snapshot = json.loads(c.state.read_text()); snapshot["recovery_incident"] = incident
    write(c.state, snapshot)
    current = request.param == "capacity-39ecdc79a038aed61607"
    proof = cap._IncidentProof(incident["incident_id"], cap.original_digest(incident),
        journals["stop"], journals["resume"],
        "NATIVE_PROMOTION_COORDINATOR_ROLLBACK_UNKNOWN" if current else "NATIVE_PROMOTION_JA503_ROLLBACK_UNKNOWN",
        "ATTENDED_COORDINATOR_HANDOFF" if current else "ATTENDED_JA503_HANDOFF", boot_epoch=90)
    monkeypatch.setattr(cap, "COORDINATOR_PROOF" if current else "JA503_PROOF", proof, raising=False)
    return SimpleNamespace(queue=c.queue, state=c.state, manifest=c.manifest, incident=incident, proof=proof)


def test_single_incident_unknown_rollback_handoff_preserves_original(rollback_unknown_handoff):
    c = rollback_unknown_handoff
    before = c.state.read_bytes()
    result = cap.inspect(c.manifest, require_capacity=False)
    assert result["closed"] is False
    assert c.state.read_bytes() == before
    assert c.incident["attempts_started"] == c.incident["max_attempts"] == 1
    assert c.incident["automatic_recovery_authorized"] is False
    assert c.incident["rollback"]["status"] == "ROLLBACK_UNKNOWN"


@pytest.mark.parametrize("change", [{"automatic_recovery_authorized": True}, {"attempts_started": 0}, {"incident_id": "capacity-unrelated"}])
def test_single_incident_binding_rejects_changed_original(rollback_unknown_handoff, change):
    c = rollback_unknown_handoff
    snapshot = json.loads(c.state.read_text()); snapshot["recovery_incident"].update(change);write(c.state, snapshot)
    before = c.state.read_bytes()
    with pytest.raises(cap.Preserve):
        cap.inspect(c.manifest, require_capacity=False)
    assert c.state.read_bytes() == before


def test_single_incident_restart_measurement_uses_original_reserve(rollback_unknown_handoff, tmp_path, monkeypatch):
    c = rollback_unknown_handoff
    request, receipt = transaction(c, tmp_path)
    current = sample()
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: current)
    before = c.state.read_bytes()
    observed = cap.record_restart_sample(request, receipt, c.manifest, "before-bootstrap")
    assert observed is not None
    current = sample(admission_available_bytes=80 * cap.guard.GIB - cap.guard.RECOVERY_PROJECTED_RESTART_BYTES - 1)
    with pytest.raises(cap.Preserve, match="超出原預留"):
        cap.record_restart_sample(request, receipt, c.manifest, "after-bootstrap:" + cap.runtime.SERVICE_LABELS[0])
    assert c.state.read_bytes() == before

@pytest.mark.parametrize("finalizer_fault", [None, "over_budget", "missing_baseline", "wrong_plan"])
def test_unknown_rollback_finalizer_and_real_reader_keep_original(
    rollback_unknown_handoff, tmp_path, monkeypatch, finalizer_fault
):
    """同型UNKNOWN事故共用原finalizer與正式reader；原1/1與未知歷史不可改。"""
    c = rollback_unknown_handoff
    proof = SimpleNamespace(**vars(c.proof), completed_rollback=False,
        terminal_window=False, reader=cap.guard._file_sha256(Path(cap.runtime.__file__)))
    c.proof = proof
    name = "COORDINATOR_PROOF" if c.incident["incident_id"] == cap.runtime.COORDINATOR_CAPACITY_INCIDENT else "JA503_PROOF"
    monkeypatch.setattr(cap, name, proof)
    test_completed_rollback_finalizer_and_real_runtime_reader_share_one_proof(
        c, tmp_path, monkeypatch, finalizer_fault
    )
