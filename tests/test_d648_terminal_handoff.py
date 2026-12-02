"""只驗本地終態交接，保留原 9cda 與普通容量守衛。"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_runtime_manifest as rt
from scripts import pantheon_content_runtime_promotion as promotion


def test_exact_historical_pair_and_current_seal(tmp_path, monkeypatch):
    path = tmp_path / "resume.json"
    path.write_bytes(b"historical action")
    path.chmod(0o600)
    current = cap.activation.capture_file_identity(path)
    monkeypatch.setattr(cap, "D648_CURRENT_DEVICE", current["device"])
    historical = {**current, "device": cap.D648_HISTORICAL_DEVICE}
    seal = cap._d648_historical_seal(historical)
    assert seal == current
    for key, value in (("device", 0), ("inode", 0), ("sha256", "0" * 64)):
        with pytest.raises(cap.Preserve):
            cap._d648_historical_seal({**historical, key: value})
        assert not cap.activation.file_identity_matches({**seal, key: value})


def test_closed_window_pair_is_exact():
    old = {"manifest_digest": cap.D648_OLD_MANIFEST, "attended_capacity_window": cap.D648_WINDOW}
    request = SimpleNamespace(capacity_stop_handoff=True, controlled_quiesce=True, attended_capacity_window=None)
    promotion._pg_window_pair(request, old, {})
    for changed in ({"manifest_digest": "f" * 64}, {"attended_capacity_window": "other"}):
        with pytest.raises(promotion.PromotionError):
            promotion._pg_window_pair(request, {**old, **changed}, {})
    with pytest.raises(promotion.PromotionError):
        promotion._pg_window_pair(request, old, old)
    request.capacity_stop_handoff = False
    with pytest.raises(promotion.PromotionError):
        promotion._pg_window_pair(request, old, {})


def test_d648_pass_without_proof_stays_closed(tmp_path, monkeypatch):
    state = tmp_path / "capacity-guard-state.json"
    state.write_text(json.dumps({"status": "PASS", "recovery_incident": {
        "incident_id": rt.ATTENDED_CAPACITY_INCIDENT, "status": "RECOVERED"}}))
    state.chmod(0o600)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", rt.SERVICE_LABELS[0])
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(tmp_path))
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    with pytest.raises(rt.RuntimeWorkBusy):
        rt._assert_capacity_stop_not_pending()


@pytest.fixture
def terminal_case(tmp_path, monkeypatch):
    """歷史封印另驗；此處注入七服務、Git、程序與系統感測，保留原 writer／EX／reader。"""
    labels = rt.SERVICE_LABELS
    queue, state, txn = (tmp_path / name for name in ("queue", "state", "txn"))
    for folder in (queue, state, txn):
        folder.mkdir(mode=0o700)
    actor = Path(cap.__file__).resolve().parents[1]
    origin = tmp_path / "old"
    request = SimpleNamespace(transaction_root=txn, target_sha="a" * 40, before_sha="b" * 40,
                              source_repo=tmp_path, release_tag="v0.0.9", remote_ref="refs/heads/main",
                              capacity_stop_handoff=True, launch_agents_dir=tmp_path / "LaunchAgents")
    manifest = {"queue_root": str(queue), "publisher_state_root": str(state), "log_root": str(tmp_path),
                "actor_root": str(actor), "actor_head": request.target_sha, "generation": "fixture-next"}
    manifest["manifest_digest"] = rt._manifest_digest(manifest)
    path = queue / "capacity-guard-state.json"
    target = txn / rt.D648_TARGET_NAME
    request.new_manifest_path = target
    cap.guard._write_state(target, manifest)
    services = {label: {"states": ["not running"], "pids": [], "paths": [str(request.launch_agents_dir / f"{label}.plist")],
                        "coalitions": {"resource": 1, "jetsam": 2}} for label in labels}
    incident = {"incident_id": rt.ATTENDED_CAPACITY_INCIDENT, "status": "OPERATOR_REQUIRED",
                "rollback": {"status": "ROLLBACK_UNKNOWN", "reason": "runtime_shutdown_lease_unavailable", "services": {}},
                "authorization_blocker": "partial_recovery_rollback_unknown", "automatic_recovery_authorized": False,
                "owned_roots": {**manifest, "actor_root": str(origin)}, "started_epoch": 100,
                "pre_stop_services": {labels[0]: {"topology": "LOADED"}},
                "plists": {label: {"path": services[label]["paths"][0]} for label in labels[:-1]},
                "resume_action_receipt": {"path": str(txn / "historical-resume.json")}}
    cap.guard._write_state(path, {"status": "OPERATOR_REQUIRED", "stop_floor_bytes": 24_510_719_591,
                                 "recovery_incident": incident})
    original = path.read_bytes()
    cap.guard._write_state(txn / "historical-resume.json", {"process_journal_path": str(txn / "historical-journal")})
    def read_current(root):
        assert root == queue
        current = json.loads(path.read_bytes())
        return path, cap.activation.capture_file_identity(path), current, current["recovery_incident"]
    monkeypatch.setattr(cap, "_read_state", read_current)
    cap.guard._write_state(origin, {**manifest, "actor_root": str(origin), "manifest_digest": cap.D648_OLD_MANIFEST,
                                    "attended_capacity_window": cap.D648_WINDOW})
    archive_seal = cap.activation.capture_file_identity(origin)
    authority = {"incident_id": incident["incident_id"], "current_seals": {"old_manifest": archive_seal}}
    monkeypatch.setattr(cap, "_d648_authority", lambda p, i: authority)
    with rt.runtime_shutdown_lease(state, timeout_seconds=1):
        lease = cap.activation.capture_file_identity(state / "runtime-work.lock")
    seal = {k: lease[k] for k in ("device", "inode")}
    installed = {label: {"path": services[label]["paths"][0], "sha256": cap.digest(label)} for label in labels}
    real_match = cap.guard._same_file_identity
    monkeypatch.setattr(cap.guard, "_same_file_identity",
                        lambda identity: identity in installed.values() or real_match(identity))
    ack = {label: {"ack_digest": cap.digest(label)} for label in labels}
    barrier = txn / "barrier.json"
    cap.guard._write_state(barrier, {"ack_digests": [ack[label]["ack_digest"] for label in labels]})
    monkeypatch.setattr(rt, "validate_barrier", lambda p, m: {"acknowledgements": list(ack.values())})
    monkeypatch.setattr(rt, "_load_readiness_ack", lambda p, m, label: ack[label])
    ready = txn / "ready"
    real_sha = cap.guard._file_sha256
    monkeypatch.setattr(cap.guard, "_file_sha256",
                        lambda p: cap.digest(p.stem) if p.parent == ready else real_sha(p))
    release = {"tag_ref": "refs/tags/v0.0.9", "tag_object_sha": "c" * 40, "tag_commit_sha": request.target_sha}
    remote = {"status": "TARGET", "sha": request.target_sha, "release_tag": {**release, "tag_kind": "annotated"}}
    plan = {"request": {"transaction_root": str(txn), "capacity_stop_handoff": True},
            "guard_stop_authority": authority, "shutdown_lease": lease, "manifest_digest": manifest["manifest_digest"],
            "actor_root": str(actor), "state_root": str(state), "target_labels": list(labels), "release": release,
            "old_manifest": archive_seal, "manifest": cap.activation.capture_file_identity(target),
            "barrier": str(barrier), "ready_root": str(ready), "staged_plists": installed,
            "helpers": promotion._pg_helper_identities(request)}
    events = [{"action": "d648-old-observed", "boot_epoch": 1, "lease": seal,
               "authority_digest": promotion._json_digest(authority)},
              {"action": "source-push", "outcome": "READBACK", "source_repo": str(tmp_path),
               "ref": request.remote_ref, "before_sha": request.before_sha, "target_sha": request.target_sha,
               "lease": seal, "release": release, "remote": remote},
              {"action": "command", "argv": promotion._pg_release_push_arguments(request), "outcome": "READBACK",
               "returncode": 0, "child_terminal": True, "group_terminal": True}]
    for label in labels:
        events += [{"action": "install-plist", "outcome": "READBACK", "label": label, "identity": installed[label]},
                   {"action": "bootstrap", "outcome": "READBACK", "label": label, "returncode": 0,
                    "capacity_target_binding": services[label]["coalitions"], "after": {"topology": "LOADED"}}]
    events.append({"action": "activate-barrier", "outcome": "READBACK", "acknowledgements": list(ack.values()),
                   "result": {"acknowledgements": list(ack.values())}, "ack_files": installed})
    receipt = {"plan": plan, "plan_digest": cap.digest(plan), "events": events, "lease": seal,
               "permit_revoked": True, "ex_releases": [{"fd_closed": True}]}
    sample = {"file_count": 239_892, "bytes": 3_420_984_500, "admission_available_bytes": 28_781_829_132,
              "disk_total_bytes": 245_107_195_904, "capacity_available": True, "rss_available": True,
              "swap_available": True, "rss_bytes": 100, "swap_used_bytes": 0,
              "capacity_source": "macos_foundation_important_usage" if sys.platform == "darwin" else "shutil.disk_usage",
              "disk_free_bytes": 27_000_000_000, "raw_disk_free_bytes": 27_000_000_000,
              "raw_disk_total_bytes": 245_107_195_904, "capacity_error": None}
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **kw: sample)
    monkeypatch.setattr(cap, "_services", lambda *a: services)
    monkeypatch.setattr(promotion, "_pg_remote", lambda *a, **kw: remote)
    line = {"groups": [], "seen_labels": [], "processes": {}}
    monkeypatch.setattr(cap.activation, "_load_boundary_record", lambda p: line)
    def census(*args):
        rt.assert_runtime_shutdown_lease(state)
        result = {"status": "OBSERVED", "active": [], "resample_required": False}
        return {**result, "observation": {**result, **line, "sampled_at": time.time()}}
    monkeypatch.setattr(cap, "_processes", census)
    class Commands:
        deadline = 0
        def __call__(self, args):
            assert args == ["/usr/sbin/sysctl", "-n", "kern.boottime"]
            return SimpleNamespace(returncode=0, stderr="", stdout="sec = 1,")
    for key, value in {"FORMAL_RUNTIME": "1", "RUNTIME_QUEUE_ROOT": str(queue),
                       "RUNTIME_PUBLISHER_STATE_ROOT": str(state), "RUNTIME_SERVICE_LABEL": labels[0],
                       "RUNTIME_MANIFEST": str(target), "RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"]}.items():
        monkeypatch.setenv("PANTHEON_" + key, value)
    return SimpleNamespace(args=(request, receipt, manifest, Commands()), path=path, original=original,
                           state=state, receipt=receipt, sample=sample, services=services, remote=remote)


def test_terminal_commit_readback_and_retry(terminal_case):
    c = terminal_case
    with pytest.raises(rt.RuntimeWorkBusy):
        rt._assert_capacity_stop_not_pending()

    with cap.terminal_writer(c.path):
        assert cap.finalize(*c.args)
    current = json.loads(c.path.read_bytes())
    assert current["status"] == "PASS" and current["recovery_incident"]["status"] == "RECOVERED"
    assert current["recovery_incident"]["rollback"] == json.loads(c.original)["recovery_incident"]["rollback"]
    with rt.runtime_work_lease(c.state):
        pass
    first = c.path.read_bytes()
    assert cap.finalize(*c.args) and c.path.read_bytes() == first
    c.receipt["events"][-1]["proof_digest"] = "0" * 64
    promotion._pg_save(c.args[0], c.receipt)
    with pytest.raises(rt.RuntimeWorkBusy):
        rt._assert_capacity_stop_not_pending()


def test_guard_parks_with_and_without_live_controller(terminal_case, monkeypatch):
    c = terminal_case
    request, receipt, target, _ = c.args
    promotion._pg_save(request, receipt)
    first = cap.activation.capture_file_identity(c.path)
    with cap.terminal_writer(c.path):
        with pytest.raises(rt.RuntimeWorkBusy), cap.guard._state_writer_lock(c.path):
            pytest.fail("第二位 writer 取得 guard state")
        assert cap.terminal_guard_pending(request.new_manifest_path, target)
    assert cap.terminal_guard_pending(request.new_manifest_path, target)
    acknowledgements = []
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", cap.GUARD)
    monkeypatch.setattr(rt, "load_manifest", lambda *args: target)
    monkeypatch.setattr(rt, "validate_runtime_tick", lambda *args, **kwargs: {})
    monkeypatch.setattr(rt, "validate_execution_python_identity", lambda *args: None)
    monkeypatch.setattr(rt, "write_readiness_ack", lambda *args: acknowledgements.append(args[-1]))
    monkeypatch.setattr(rt.os, "execv", lambda *args: pytest.fail("結案前執行 Guard payload"))
    monkeypatch.setattr(sys, "argv", ["manifest", "barrier-exec", "--manifest", str(request.new_manifest_path),
                                    "--barrier", receipt["plan"]["barrier"], "--expected-digest", target["manifest_digest"],
                                    "--ready-root", receipt["plan"]["ready_root"], "--service-label", cap.GUARD,
                                    "--timeout", "2", "--", "/offline/guard"])
    assert rt.main() == 0 and acknowledgements == [cap.GUARD]
    assert cap.activation.capture_file_identity(c.path) == first
    assert c.path.read_bytes() == c.original
    assert cap.finalize(*c.args)
    assert not cap.terminal_guard_pending(request.new_manifest_path, target)
    class GuardPayload(Exception):
        pass
    def enter_guard(path, argv):
        assert path == "/offline/guard" and argv == [path]
        raise GuardPayload
    monkeypatch.setattr(rt.os, "execv", enter_guard)
    with pytest.raises(GuardPayload):
        rt.main()


def test_pending_guard_rejects_malformed_plan_and_changed_current(terminal_case):
    c = terminal_case
    request, receipt, target, _ = c.args
    saved = receipt["plan_digest"]
    receipt["plan_digest"] = "0" * 64
    promotion._pg_save(request, receipt)
    with pytest.raises(cap.Preserve):
        cap.terminal_guard_pending(request.new_manifest_path, target)
    assert c.path.read_bytes() == c.original
    receipt["plan_digest"] = saved
    promotion._pg_save(request, receipt)
    cap.guard._write_state(c.path, {"status": "PASS"})
    with pytest.raises(cap.Preserve):
        cap.terminal_guard_pending(request.new_manifest_path, target)


@pytest.mark.parametrize("after_replace", [False, True])
def test_interrupted_current_commit_reconciles_without_republishing(terminal_case, monkeypatch, after_replace):
    c = terminal_case
    write = cap.guard._write_state
    def interrupt(path, value):
        if after_replace:
            write(path, value)
        raise OSError("模擬 current writer 中斷")
    with monkeypatch.context() as fault:
        fault.setattr(cap.guard, "_write_state", interrupt)
        with pytest.raises(OSError):
            cap.finalize(*c.args)
    if after_replace:
        rt._assert_capacity_stop_not_pending()
    else:
        assert c.path.read_bytes() == c.original
        with pytest.raises(rt.RuntimeWorkBusy):
            rt._assert_capacity_stop_not_pending()
    assert cap.finalize(*c.args)
    assert sum(event["action"] == "source-push" for event in c.receipt["events"]) == 1


@pytest.mark.parametrize("field", ["device", "inode", "sha256"])
def test_new_transaction_seal_drift_before_current_commit(terminal_case, monkeypatch, field):
    c = terminal_case
    original_event = promotion._pg_event
    original_authority = cap._d648_authority
    def drift(*args, **kwargs):
        event = original_event(*args, **kwargs)
        if args[2] == "d648-current-commit":
            def changed(*params):
                old = original_authority(*params)
                return {**old, "current_seals": {"old_manifest": {
                    **old["current_seals"]["old_manifest"], field: "different"}}}
            monkeypatch.setattr(cap, "_d648_authority", changed)
        return event
    monkeypatch.setattr(promotion, "_pg_event", drift)
    with pytest.raises(cap.Preserve, match="current seal"):
        cap.finalize(*c.args)
    assert c.path.read_bytes() == c.original


@pytest.mark.parametrize("failure", ["capacity", "host", "telemetry", "remote", "lease", "active", "pending", "ack"])
def test_precommit_failure_preserves_current(terminal_case, failure):
    c = terminal_case
    if failure == "capacity":
        c.sample["file_count"] = cap.guard.MAX_FILE_COUNT + 1
    elif failure == "host":
        c.sample["admission_available_bytes"] = 24_510_719_591 + 2**30 - 1
    elif failure == "telemetry":
        c.sample["rss_available"] = False
    elif failure == "remote":
        c.remote["status"] = "UNKNOWN"
    elif failure == "lease":
        c.receipt["plan"]["shutdown_lease"]["inode"] += 1
    elif failure == "active":
        c.services[rt.SERVICE_LABELS[0]]["pids"] = [123]
    elif failure == "pending":
        (c.state / "push-outcome-unresolved.json").touch(mode=0o600)
    else:
        c.receipt["events"][-1]["outcome"] = "INTENT"
    if failure == "active":
        assert cap.finalize(*c.args) is False
    else:
        with pytest.raises((cap.Preserve, promotion.PromotionError)):
            cap.finalize(*c.args)
    assert c.path.read_bytes() == c.original
