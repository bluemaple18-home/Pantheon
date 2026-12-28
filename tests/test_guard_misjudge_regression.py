"""守門員歸因、恢復領稿隔離及既有通知路徑的回歸。"""
import json
import os
import shutil
from pathlib import Path
import pytest
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_content_capacity_guard as guard

@pytest.mark.parametrize("status", ["RECOVERY_PENDING", "RECOVERY_IN_PROGRESS", "RECOVERY_VERIFYING"])
def test_unverified_recovery_cannot_enter_real_work(tmp_path, monkeypatch, status):
    queue = tmp_path / "queue"
    queue.mkdir()
    path = queue / "capacity-guard-state.json"
    path.write_text(json.dumps({"status": status}))
    path.chmod(0o600)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", runtime.SERVICE_LABELS[1])
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(queue))
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST_DIGEST", raising=False)
    with pytest.raises(runtime.RuntimeWorkBusy):
        runtime._assert_capacity_stop_not_pending()

@pytest.mark.parametrize("status", ["RECOVERY_PENDING", "RECOVERY_IN_PROGRESS", "RECOVERY_VERIFYING"])
def test_recovery_can_probe_without_granting_real_work(tmp_path, monkeypatch, status):
    queue = tmp_path / "queue"
    queue.mkdir()
    path = queue / "capacity-guard-state.json"
    path.write_text(json.dumps({"status": status}))
    path.chmod(0o600)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_SERVICE_LABEL", runtime.SERVICE_LABELS[1])
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(queue))
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST", raising=False)
    monkeypatch.delenv("PANTHEON_RUNTIME_MANIFEST_DIGEST", raising=False)
    assert runtime._assert_capacity_stop_not_pending(allow_recovery_probe=True) is True
    with pytest.raises(runtime.RuntimeWorkBusy):
        with runtime.runtime_work_lease(tmp_path):
            pytest.fail("驗證期間不得進入領稿區")
    with runtime.runtime_shutdown_lease(tmp_path, timeout_seconds=0):
        pass

@pytest.mark.parametrize("writable,expected", [("0K", 0), ("145.7M", 152777524), ("2G", 2147483648)])
def test_process_swap_comes_from_matching_pid_writable_regions(writable, expected):
    def runner(argv):
        return guard.subprocess.CompletedProcess(argv, 0,
            f"Process: python3.12 [123]\nWritable regions: Total=3G resident=1G swapped_out={writable}(3%) unallocated=0K\n", "")
    assert guard._process_swap_bytes(123, runner)["value"] == expected

@pytest.mark.parametrize("output", ["", "Process: python [124]\nWritable regions: swapped_out=2G(50%)\n", "Process: python [123]\nWritable regions: unknown\n"])
def test_process_swap_unknown_or_wrong_pid_never_becomes_zero(output):
    runner = lambda argv: guard.subprocess.CompletedProcess(argv, 0, output, "")
    assert guard._process_swap_bytes(123, runner)["available"] is False


def test_real_incident_host_swap_does_not_reject_service_restart():
    from scripts import pantheon_capacity_stop_handoff as cap
    # 來源：正式事故 restart_baseline/restart_measurement 的原始讀數，非生成的主機訊號。
    before = {"admission_available_bytes":34632892067,"bytes":100,"file_count":10,
        "disk_total_bytes":245107195904,"rss_bytes":0,"swap_used_bytes":10608642621,
        "service_swap_used_bytes":0,"capacity_available":True,"rss_available":True,
        "swap_available":True,"service_swap_available":True}
    after = {**before,"admission_available_bytes":34315120291,"rss_bytes":38223872,
        "swap_used_bytes":10761409658}
    manifest = {"manifest_digest":"candidate"}
    receipt = {"plan":{"guard_stop_authority":{"incident_id":"replay"}},
        "plan_digest":"plan","events":[]}
    phases = ["before-bootstrap", *["after-bootstrap:"+label for label in runtime.SERVICE_LABELS], "finalize"]
    for index,phase in enumerate(phases):
        receipt["events"].append({"action":"restart-capacity-sample","phase":phase,
            "outcome":"READBACK","plan_digest":"plan","manifest_digest":"candidate",
            "incident_id":"replay","sample":before if index==0 else after})
    measured = cap._restart_measurement(receipt,manifest)
    assert measured["swap_growth_bytes"] == 152767037
    assert measured["service_swap_growth_bytes"] == 0
    receipt["events"][-1]["sample"] = {**after,"service_swap_used_bytes":cap.guard.RECOVERY_SWAP_GROWTH_LIMIT_BYTES+1}
    with pytest.raises(cap.Preserve, match="超出原預留"):
        cap._restart_measurement(receipt,manifest)


def test_host_swap_and_normal_service_rss_replay_does_not_stop(tmp_path, monkeypatch):
    from test_pantheon_content_capacity_guard import _available_snapshot
    roots = [tmp_path / name for name in ("queue", "state", "logs")]
    for root in roots:
        root.mkdir()
    state = roots[0] / "capacity-guard-state.json"
    current = _available_snapshot()
    current.update(rss_bytes=115000000,swap_used_bytes=10338000000)
    guard._write_state(state,{**current,"schema_version":2,"status":"PASS","sampled_epoch":1000})
    monkeypatch.setattr(runtime,"validate_runtime_tick",lambda *a,**k:{"status":"PASS"})
    monkeypatch.setattr(guard,"_snapshot",lambda *a,**k:dict(current))
    for epoch,rss,swap in [(1300,522000000,10576000000),(1600,942000000,10912000000)]:
        current.update(rss_bytes=rss,swap_used_bytes=swap)
        result = guard.check_once(*roots,state,now=epoch,stop_runner=lambda argv: guard.subprocess.CompletedProcess(argv,0,"",""))
    assert result["status"] == "PASS"
    assert result["memory_streak"] == 0


@pytest.mark.parametrize("pid", ["0", "-1", "123;touch", "1,2", ""])
def test_formal_vmmap_rejects_unbounded_pid(pid):
    with pytest.raises(runtime.RuntimeManifestError):
        guard._guard_command_kind(["/usr/bin/vmmap", "-summary", pid])


def test_formal_vmmap_uses_existing_observation_transport():
    assert guard._guard_command_kind(["/usr/bin/vmmap", "-summary", "123"]) == "observe"


@pytest.mark.parametrize("field", ["inode", "size", "mtime_ns", "sha256"])
def test_reboot_device_compatibility_rejects_every_other_drift(tmp_path, monkeypatch, field):
    from scripts import pantheon_runtime_activation as activation
    p=tmp_path / "sealed"
    p.write_text("原件")
    expected=activation.capture_file_identity(p, require_private=False)
    expected["device"] += 1
    expected[field] = "0"*64 if field == "sha256" else expected[field]+1
    monkeypatch.setattr(guard, "_kernel_boot_time_ns", lambda: p.stat().st_mtime_ns+100)
    assert guard._same_file_identity(expected) is False


@pytest.mark.parametrize("boot", [None, -1, 0])
def test_device_mismatch_without_later_native_boot_stays_blocked(tmp_path, monkeypatch, boot):
    from scripts import pantheon_runtime_activation as activation
    p=tmp_path / "sealed"
    p.write_text("原件")
    expected=activation.capture_file_identity(p,require_private=False)
    expected["device"] += 1
    monkeypatch.setattr(guard,"_kernel_boot_time_ns",lambda:boot)
    assert guard._same_file_identity(expected) is False


def test_only_device_after_boot_can_change(tmp_path, monkeypatch):
    from scripts import pantheon_runtime_activation as activation
    p=tmp_path / "sealed"
    p.write_text("原件")
    expected=activation.capture_file_identity(p,require_private=False)
    expected["device"] += 1
    monkeypatch.setattr(guard,"_kernel_boot_time_ns",lambda:p.stat().st_mtime_ns+100)
    assert guard._same_file_identity(expected) is True
    assert activation.file_identity_matches(expected,require_private=False) is False


def test_attributable_swap_growth_still_stops_at_original_threshold(tmp_path, monkeypatch):
    from test_pantheon_content_capacity_guard import _available_snapshot
    roots=[tmp_path/name for name in ("queue","state","logs")]
    for root in roots:root.mkdir()
    state=roots[0]/"capacity-guard-state.json"
    current=_available_snapshot()
    current.update(rss_bytes=115000000,swap_used_bytes=10338000000,service_swap_used_bytes=0,service_swap_available=True)
    guard._write_state(state,{**current,"schema_version":2,"status":"PASS","sampled_epoch":1000})
    monkeypatch.setattr(runtime,"validate_runtime_tick",lambda *a,**k:{"status":"PASS"})
    monkeypatch.setattr(guard,"_snapshot",lambda *a,**k:dict(current))
    fake=lambda argv:guard.subprocess.CompletedProcess(argv,0,"","")
    for epoch,rss,service_swap in [(1300,522000000,200*guard.MIB),(1600,942000000,400*guard.MIB)]:
        current.update(rss_bytes=rss,service_swap_used_bytes=service_swap)
        result=guard.check_once(*roots,state,now=epoch,stop_runner=fake)
    assert "rss_and_swap_growth" in result["recovery_incident"]["trigger_reasons"]
    assert result["memory_streak"] == 2
    assert result["status"] != "PASS"
