"""具名跨重啟交接：提交前封印、讀取競爭與原結案再准入。"""
import copy
import json
from pathlib import Path

import pytest
from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_runtime_manifest as rt
from scripts import pantheon_content_runtime_promotion as promotion
from test_d648_terminal_handoff import terminal_case


@pytest.fixture
def native_epoch(tmp_path, monkeypatch):
    path = tmp_path / "original.json"
    path.write_bytes(b"fixed original")
    path.chmod(0o600)
    identity = cap.activation.capture_file_identity(path)
    device = identity["device"]
    monkeypatch.setattr(cap, "D648_POSTBOOT_DEVICE", device)
    if device == cap.D648_CURRENT_DEVICE:
        monkeypatch.setattr(cap, "D648_CURRENT_DEVICE", device - 1)
    native = {"device": device, "volume_uuid": cap.D648_POSTBOOT_VOLUME_UUID,
              "boot_uuid": cap.D648_POSTBOOT_BOOT_UUID}
    monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity", lambda path: dict(native))
    return path, identity, native


@pytest.mark.parametrize("fault", [None, "boot_uuid", "volume_uuid", "device"])
def test_live_epoch_is_exact(native_epoch, fault):
    path, identity, native = native_epoch
    if fault:
        native[fault] = native[fault] + 1 if fault == "device" else "wrong"
        with pytest.raises(cap.Preserve):
            cap._d648_live_device(identity)
    else:
        assert cap._d648_live_device(identity) == identity["device"]
    assert cap.activation.file_identity_matches(identity)


@pytest.mark.parametrize("change", ["inode", "mtime"])
def test_native_query_rechecks_the_same_complete_identity(native_epoch, monkeypatch, change):
    path, identity, native = native_epoch
    def race(path):
        if change == "inode":
            replacement = path.with_name("replacement.json")
            replacement.write_bytes(path.read_bytes())
            replacement.chmod(0o600)
            replacement.replace(path)
        else:
            import os
            os.utime(path, ns=(identity["mtime_ns"] + 1000000, identity["mtime_ns"] + 1000000))
        return dict(native)
    monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity", race)
    with pytest.raises(cap.Preserve, match="原生卷查核"):
        cap._d648_live_device(identity)


def test_original_window_device_branch_is_preserved(native_epoch, monkeypatch):
    _, identity, _ = native_epoch
    monkeypatch.setattr(cap, "D648_CURRENT_DEVICE", identity["device"])
    monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity",
                        lambda path: pytest.fail("原窗口分支不得新增boot假設"))
    assert cap._d648_live_device(identity) == identity["device"]


def pin_before(monkeypatch, identity):
    monkeypatch.setattr(cap, "D648_WINDOW",
                        f"{cap.D648_CURRENT_DEVICE}:{identity['inode']}:{identity['sha256']}:1796183804:1796187404")
    monkeypatch.setattr(cap, "D648_POSTBOOT_CURRENT_SIZE", identity["size"])
    monkeypatch.setattr(cap, "D648_POSTBOOT_CURRENT_MTIME_NS", identity["mtime_ns"])


@pytest.mark.parametrize("fault", [None, "device", "inode", "sha256", "size", "mtime_ns"])
def test_recovered_before_uses_immutable_plan_not_pass_file(native_epoch, monkeypatch, fault):
    path, original, _ = native_epoch
    pin_before(monkeypatch, original)
    sealed = copy.deepcopy(original)
    before = copy.deepcopy(original)
    incident = {"status": "RECOVERED", "attended_recovery": {
        "before": before, "handoff": {"plan": {"guard_stop_authority": {
            "current_seals": {"guard_before": sealed}}}}}}
    path.write_bytes(b"new PASS file has a different size and hash")
    if fault:
        before[fault] = "0" * 64 if fault == "sha256" else before[fault] + 1
        with pytest.raises(cap.Preserve):
            cap._d648_guard_before(path, incident)
    else:
        monkeypatch.setattr(cap, "_d648_live_device", lambda identity: pytest.fail("封存before不能重新解live device"))
        assert cap._d648_guard_before(path, incident) == original
        assert cap.activation.capture_file_identity(path) != original


@pytest.fixture
def postboot_terminal(terminal_case, monkeypatch):
    c = terminal_case
    before = cap.activation.capture_file_identity(c.path)
    monkeypatch.setattr(cap, "D648_POSTBOOT_DEVICE", before["device"])
    if before["device"] == cap.D648_CURRENT_DEVICE:
        monkeypatch.setattr(cap, "D648_CURRENT_DEVICE", before["device"] - 1)
    monkeypatch.setattr(cap.activation, "retired_postboot_volume_identity", lambda path: {
        "device": before["device"], "volume_uuid": cap.D648_POSTBOOT_VOLUME_UUID,
        "boot_uuid": cap.D648_POSTBOOT_BOOT_UUID})
    pin_before(monkeypatch, before)
    archive_path = Path(c.receipt["plan"]["old_manifest"]["path"])
    previous = json.loads(archive_path.read_bytes())
    previous["attended_capacity_window"] = cap.D648_WINDOW
    cap.guard._write_state(archive_path, previous)
    archive = cap.activation.capture_file_identity(archive_path)
    c.receipt["plan"]["old_manifest"] = archive
    old_authority = cap._d648_authority
    def authority(path, incident):
        original = old_authority(path, incident)
        return {**original, "current_seals": {**original["current_seals"], "old_manifest": archive,
                                               "guard_before": cap._d648_guard_before(path, incident)}}
    monkeypatch.setattr(cap, "_d648_authority", authority)
    current = json.loads(c.path.read_bytes())
    updated = authority(c.path, current["recovery_incident"])
    c.receipt["plan"]["guard_stop_authority"] = updated
    c.receipt["plan_digest"] = promotion._json_digest(c.receipt["plan"])
    for event in c.receipt["events"]:
        if event["action"] == "d648-old-observed":
            event["authority_digest"] = promotion._json_digest(updated)
    promotion._pg_save(c.args[0], c.receipt)
    return c, before


def test_postboot_finalize_closed_reentry_and_normal_admission(postboot_terminal):
    c, before = postboot_terminal
    assert cap.finalize(*c.args)
    state = json.loads(c.path.read_bytes())
    proof = state["recovery_incident"]["attended_recovery"]
    assert proof["before"] == before == proof["handoff"]["plan"]["guard_stop_authority"]["current_seals"]["guard_before"]
    assert cap.activation.capture_file_identity(c.path) != before
    rt._assert_capacity_stop_not_pending()
    with rt.runtime_work_lease(c.state):
        pass
    saved = c.path.read_bytes()
    assert cap.finalize(*c.args) and c.path.read_bytes() == saved


@pytest.mark.parametrize("after_replace", [False, True])
def test_postboot_current_interruption_reconciles_without_second_push(postboot_terminal, monkeypatch, after_replace):
    c, before = postboot_terminal
    writer = cap.guard._write_state
    def interrupt(path, value):
        if after_replace:
            writer(path, value)
        raise OSError("有界提交中斷")
    with monkeypatch.context() as fault:
        fault.setattr(cap.guard, "_write_state", interrupt)
        with pytest.raises(OSError):
            cap.finalize(*c.args)
    assert cap.finalize(*c.args)
    assert json.loads(c.path.read_bytes())["recovery_incident"]["attended_recovery"]["before"] == before
    assert sum(row["action"] == "source-push" for row in c.receipt["events"]) == 1


def test_postboot_closed_rejects_before_substitution(postboot_terminal):
    c, before = postboot_terminal
    assert cap.finalize(*c.args)
    value = json.loads(c.path.read_bytes())
    value["recovery_incident"]["attended_recovery"]["before"] = cap.activation.capture_file_identity(c.path)
    cap.guard._write_state(c.path, value)
    with pytest.raises(rt.RuntimeWorkBusy):
        rt._assert_capacity_stop_not_pending()
