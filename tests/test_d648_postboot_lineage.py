"""具名開機血緣：原action全驗、歷史不丟失與持久收據消費。"""
import copy
from dataclasses import replace
import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile

import pytest
from scripts import pantheon_capacity_stop_handoff as h
from scripts import pantheon_runtime_activation as a
from scripts import pantheon_content_runtime_promotion as p
from test_pantheon_runtime_activation import _action_authority
from test_d648_terminal_handoff import terminal_case

_ORIGINAL_POLICY = h._policy
_ORIGINAL_BOUNDARY_LOAD = a._load_boundary_record


@pytest.fixture
def lineage_case(tmp_path, monkeypatch):
    label = h.runtime.SERVICE_LABELS[0]
    plist = tmp_path / "fixture.plist"
    plist.write_text("fixture")
    plist.chmod(0o600)
    roots = {key: str(tmp_path / key) for key in h.runtime.PATH_FIELDS}
    authority = _action_authority(tmp_path, labels=[label], plists={label: plist},
                                  generation="fixture", manifest_digest="e" * 64,
                                  runtime_identity_digest="f" * 64)
    resume_path = tmp_path / "resume.json"
    source = resume_path.with_name(f".{resume_path.name}.verification-processes.json")
    common = dict(incident_id=h.runtime.ATTENDED_CAPACITY_INCIDENT, generation="fixture",
                  manifest_digest="e" * 64, runtime_identity_digest="f" * 64,
                  labels=[label], owned_roots=roots, domain="gui/501")
    resume = a._action_identity(action="capacity-resume", receipt_path=resume_path, **common)
    resume.update(status="STARTED", attempted_labels=[label], started_labels=[label],
                  authority=authority, process_journal_path=str(source))
    a._write_private_json(resume_path, resume)
    stop = a._action_identity(action="capacity-stop", receipt_path=tmp_path / "stop.json", **common)
    stop["authority"] = copy.deepcopy(authority)
    data = {"schema_version": 1, "status": "OBSERVED", "sampled_at": 900,
            "processes": {"9439": {"birth": [800, 1], "ppid": 2, "pgid": 9439,
                                    "command": "old worker", "cwd": roots["actor_root"], "zombie": False}},
            "groups": [9439], "seen_labels": [label], "active": [9439], "resample_required": False}
    a._write_private_json(source, data)
    guard = tmp_path / "guard.json"
    a._write_private_json(guard, {})
    identity = a.capture_file_identity(guard)
    monkeypatch.setattr(h, "D648_POSTBOOT_DEVICE", identity["device"])
    if identity["device"] == h.D648_CURRENT_DEVICE:
        monkeypatch.setattr(h, "D648_CURRENT_DEVICE", identity["device"] - 1)
    monkeypatch.setattr(h, "D648_POSTBOOT_BOOT_EPOCH", 1000)
    native = {"device": identity["device"], "volume_uuid": h.D648_POSTBOOT_VOLUME_UUID,
              "boot_uuid": h.D648_POSTBOOT_BOOT_UUID}
    monkeypatch.setattr(a, "retired_postboot_volume_identity", lambda path: dict(native))
    # fixture可重封自身journal；production的case SHA仍是原固定常數。
    monkeypatch.setattr(h, "_policy", lambda incident: SimpleNamespace(
        resume_journal=hashlib.sha256(source.read_bytes()).hexdigest()))
    class Commands:
        receipt = None
        def __call__(self, argv):
            assert argv == ["/usr/sbin/sysctl", "-n", "kern.boottime"]
            return subprocess.CompletedProcess(argv, 0, "{ sec = 1000, usec = 0 }", "")
    return SimpleNamespace(root=tmp_path, source=source, data=data, resume_path=resume_path,
                           resume=a.capture_file_identity(resume_path), stop=stop,
                           incident={"incident_id": h.runtime.ATTENDED_CAPACITY_INCIDENT},
                           journal=tmp_path / "current.json", identity=identity, native=native,
                           commands=Commands(), guard=guard)


def call(c):
    return h._handoff_process_lineage(c.resume, c.stop, c.journal, c.commands, c.incident, c.identity)


def test_verified_previous_boot_preserves_all_history(lineage_case):
    c = lineage_case
    raw = c.source.read_bytes()
    witness = call(c)
    assert witness["previous_active"] == [9439] and witness["process_count"] == 1
    assert witness["previous_processes"] == c.data["processes"] and witness["groups"] == [9439]
    assert not c.journal.exists() and c.source.read_bytes() == raw
    assert "historical_copy" not in witness
    assert a.load_action_receipt(c.journal.with_name("previous-boot-processes.json"))["active"] == [9439]


@pytest.mark.parametrize("field", ["action", "status", "incident_id", "generation", "manifest_digest",
                                  "runtime_identity_digest", "owned_roots", "domain", "labels", "attempted_labels",
                                  "authority", "process_journal_path"])
def test_original_action_authority_is_verified_before_live_split(lineage_case, field):
    c = lineage_case
    resume = a.load_action_receipt(c.resume_path)
    resume[field] = {"bad": True} if field in ("owned_roots", "authority") else "bad"
    a._write_private_json(c.resume_path, resume)
    c.resume = a.capture_file_identity(c.resume_path)
    with pytest.raises((h.Preserve, a.RuntimeActivationError, KeyError, TypeError)):
        call(c)
    assert not c.journal.exists()


@pytest.mark.parametrize("fault", ["birth", "group", "label", "active", "unknown", "resample", "nan", "missing_sample", "boolean_sample"])
def test_malformed_or_unresolved_history_never_creates_empty_live(lineage_case, fault):
    c = lineage_case
    data = copy.deepcopy(c.data)
    if fault == "birth": data["processes"]["9439"]["birth"] = "bad"
    elif fault == "group": data["groups"] = [1]
    elif fault == "label": data["seen_labels"] = ["unknown"]
    elif fault == "active": data["active"] = [999]
    elif fault == "unknown": data["status"] = "UNKNOWN_OR_FAILED"
    elif fault == "resample": data["resample_required"] = True
    elif fault == "nan": data["sampled_at"] = float("nan")
    elif fault == "missing_sample": data.pop("sampled_at")
    else: data["sampled_at"] = True
    # 直接建立損壞fixture；原private writer已會先拒絕NaN耐久讀回。
    c.source.write_text(json.dumps(data))
    c.source.chmod(0o600)
    raw = c.source.read_bytes()
    with pytest.raises((h.Preserve, a.RuntimeActivationError)):
        call(c)
    assert not c.journal.exists() and c.source.read_bytes() == raw


@pytest.mark.parametrize("fault", ["same_boot", "mixed"])
def test_same_boot_and_mixed_history_keep_original_live_tracking(lineage_case, fault):
    c = lineage_case
    data = copy.deepcopy(c.data)
    data["sampled_at"] = 1100
    if fault == "mixed": data["processes"]["9439"]["birth"] = [1001, 1]
    a._write_private_json(c.source, data)
    assert call(c) is None
    assert a.load_action_receipt(c.journal)["processes"] == data["processes"]
    assert a.load_action_receipt(c.journal)["active"] == [9439]


@pytest.mark.parametrize("name", ["current.json", "previous-boot-processes.json"])
def test_existing_or_unknown_target_is_not_reset(lineage_case, name):
    c = lineage_case
    path = c.root / name
    path.write_bytes(b"UNKNOWN_KEEP")
    with pytest.raises(h.Preserve): call(c)
    assert path.read_bytes() == b"UNKNOWN_KEEP"


@pytest.mark.parametrize("field", ["device", "volume_uuid", "boot_uuid"])
def test_unknown_native_epoch_refuses_split(lineage_case, field):
    c = lineage_case
    c.native[field] = c.native[field] + 1 if field == "device" else "unknown"
    with pytest.raises(h.Preserve): call(c)
    assert not c.journal.exists()


@pytest.mark.parametrize("fault", ["hash", "source_race", "guard_race"])
def test_hash_and_full_identity_drift_preserve_history(lineage_case, monkeypatch, fault):
    c = lineage_case
    if fault == "hash":
        monkeypatch.setattr(h, "_policy", lambda incident: SimpleNamespace(resume_journal="0" * 64))
    else:
        original = a._inherit_resume_process_lineage
        def race(*args):
            value = original(*args)
            path = c.source if fault == "source_race" else c.guard
            path.write_bytes(path.read_bytes() + b" ")
            return value
        monkeypatch.setattr(a, "_inherit_resume_process_lineage", race)
    with pytest.raises(h.Preserve): call(c)
    assert not c.journal.exists()


def completed_boundary(c, witness):
    return {"status": "OBSERVED", "active": [], "resample_required": False,
            "observation": {"status": "OBSERVED", "active": [], "resample_required": False,
                            "processes": {}, "groups": [], "seen_labels": [], "sampled_at": 1100},
            "previous_boot_lineage": {**witness, "current_pid_intersection": []}}


def test_permanent_witness_can_be_revalidated_after_scratch_removed(lineage_case):
    c = lineage_case
    with tempfile.TemporaryDirectory(dir=c.root) as folder:
        c.journal = Path(folder) / "current.json"
        witness = call(c)
    boundary = completed_boundary(c, witness)
    c.incident["resume_action_receipt"] = {**c.resume, "device": h.D648_HISTORICAL_DEVICE}
    result = h._previous_boot_cohort(boundary, c.data, c.incident, {"boot_epoch": 1000})
    assert result["processes"] == c.data["processes"] and result["groups"] == [9439]
    assert c.source.exists() and c.resume_path.exists()


@pytest.mark.parametrize("field", ["epoch", "source", "cohort_sha256", "previous_active", "previous_processes", "seen_labels", "current_pid_intersection"])
def test_changed_witness_cannot_replace_current_or_historical_authority(lineage_case, field):
    c = lineage_case
    boundary = completed_boundary(c, call(c))
    c.incident["resume_action_receipt"] = {**c.resume, "device": h.D648_HISTORICAL_DEVICE}
    w = boundary["previous_boot_lineage"]
    if field == "epoch": w[field] = {**w[field], "boot_epoch": 1001}
    elif field == "source": w[field] = {**w[field], "sha256": "0" * 64}
    elif field == "cohort_sha256": w[field] = "0" * 64
    elif field == "previous_active": w[field] = []
    elif field == "previous_processes": w[field] = {}
    elif field == "seen_labels": w[field] = []
    else: w[field] = ["9439"]
    with pytest.raises(h.Preserve): h._previous_boot_cohort(boundary, c.data, c.incident, {"boot_epoch": 1000})


@pytest.mark.parametrize("kind", ["unrelated", "owned", "descendant", "orphan_root", "birth_unknown"])
def test_full_handoff_current_business_is_not_blind(lineage_case, monkeypatch, kind):
    c = lineage_case
    for root in c.stop["owned_roots"].values(): Path(root).mkdir(mode=0o700)
    stop_path = c.root / "stop.json"
    a._write_private_json(stop_path, c.stop)
    incident = {**c.incident, "stop_action_receipt": a.capture_file_identity(stop_path),
                "resume_action_receipt": {**c.resume, "device": h.D648_HISTORICAL_DEVICE}}
    monkeypatch.setattr(h, "_read_state", lambda queue:(c.guard, c.identity, {}, incident))
    pid = 9439 if kind == "unrelated" else 90001
    roots = c.stop["owned_roots"]
    own = kind != "unrelated"
    rows = [(os.getpid(), os.getppid(), os.getpgrp(), "observer", os.getcwd()),
            (pid, 1, pid, str(Path(roots["actor_root"]) / "worker") if own else "BatterySettings",
             roots["actor_root"] if own else str(c.root / "outside"))]
    if kind == "descendant": rows.append((90002, pid, 90002, "detached child", str(c.root / "outside")))
    if kind == "orphan_root": rows[-1] = (pid, 1, pid, "reparented worker", roots["actor_root"])
    def birth(pid, row, record):
        if kind == "birth_unknown": raise a.RuntimeActivationError("fixture birth UNKNOWN")
        return [1001, pid]
    monkeypatch.setattr(a, "_process_birth_identity", birth)
    class Commands:
        deadline = time.monotonic() + 60
        receipt = None
        def __call__(self, argv):
            if argv[0] == "/usr/sbin/sysctl": return c.commands(argv)
            if argv[:2] == ["launchctl", "print"]:
                return subprocess.CompletedProcess(argv, 113, "", "")
            if argv == ["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat=,command="]:
                body = "".join(f"{pid} {parent} {group} S {cmd}\n" for pid,parent,group,cmd,cwd in rows)
            elif argv == ["/bin/ps", "-axo", "uid=,pid=,state="]:
                body = "".join(f"{os.getuid()} {row[0]} S\n" for row in rows)
            elif argv[0] == "/usr/sbin/lsof":
                body = "".join(f"p{pid}\nfcwd\nn{cwd}\n" for pid,parent,group,cmd,cwd in rows)
            else: pytest.fail(f"禁止本fixture外部動作：{argv}")
            return subprocess.CompletedProcess(argv, 0, body, "")
    scratch = c.root / "full-observer"
    scratch.mkdir(mode=0o700)
    raw = c.source.read_bytes()
    if kind == "unrelated":
        result = h._processes(roots, scratch, Commands())
        assert result["active"] == [] and result["resample_required"] is False
        assert result["previous_boot_lineage"]["previous_active"] == [9439]
    else:
        with pytest.raises((h.Preserve, a.RuntimeActivationError)):
            h._processes(roots, scratch, Commands())
    assert c.source.read_bytes() == raw


@pytest.mark.parametrize("missing_event", [False, True])
def test_full_finalize_and_runtime_read_durable_epoch_witness(lineage_case, terminal_case, monkeypatch, missing_event):
    c = lineage_case
    t = terminal_case
    policy = replace(_ORIGINAL_POLICY(h.runtime.ATTENDED_CAPACITY_INCIDENT),
                     resume_journal=hashlib.sha256(c.source.read_bytes()).hexdigest())
    monkeypatch.setattr(h, "_policy", lambda incident: policy)
    # 原terminal fixture隔離的lineage reader，只對本測項永久journal恢復真reader。
    terminal_load = a._load_boundary_record
    monkeypatch.setattr(a, "_load_boundary_record", lambda path: _ORIGINAL_BOUNDARY_LOAD(path)
                        if Path(path) in {c.source, c.journal, c.journal.with_name("previous-boot-processes.json")}
                        else terminal_load(path))
    witness = call(c)
    value = json.loads(t.path.read_bytes())
    value["recovery_incident"]["resume_action_receipt"] = {**c.resume, "device": h.D648_HISTORICAL_DEVICE}
    h.guard._write_state(t.path, value)
    for event in t.receipt["events"]:
        if event["action"] == "d648-old-observed": event["boot_epoch"] = 1000
    manifest = t.args[2]
    def census(*args):
        h.runtime.assert_runtime_shutdown_lease(t.state)
        boundary = completed_boundary(c, copy.deepcopy(witness))
        boundary["observation"]["sampled_at"] = time.time()
        return boundary
    monkeypatch.setattr(h, "_processes", census)
    event_boundary = completed_boundary(c, copy.deepcopy(witness))
    event_boundary["observation"]["sampled_at"] = time.time()
    if not missing_event:
        event = p._pg_event(t.args[0], t.receipt, "d648-previous-boot-observed", boot_epoch=1000,
                            process_boundary=event_boundary, proof_digest=h.digest(event_boundary))
        p._pg_finish(t.args[0], t.receipt, event, evidence_readback=True)
    else:
        p._pg_save(t.args[0], t.receipt)
    class Commands:
        deadline = 0
        def __call__(self, argv):
            assert argv == ["/usr/sbin/sysctl", "-n", "kern.boottime"]
            return SimpleNamespace(returncode=0, stderr="", stdout="sec = 1000,")
    args = (*t.args[:3], Commands())
    if missing_event:
        saved = t.path.read_bytes()
        with pytest.raises(h.Preserve, match="耐久開機見證"): h.finalize(*args)
        assert t.path.read_bytes() == saved
        with pytest.raises(h.runtime.RuntimeWorkBusy): h.runtime._assert_capacity_stop_not_pending()
    else:
        assert h.finalize(*args)
        h.runtime._assert_capacity_stop_not_pending()
        saved = t.path.read_bytes()
        assert h.finalize(*args) and t.path.read_bytes() == saved


@pytest.mark.parametrize("changed", [False, True])
def test_verify_old_service_readback_precedes_durable_success(lineage_case, monkeypatch, changed):
    c = lineage_case
    witness = call(c)
    boundary = completed_boundary(c, copy.deepcopy(witness))
    incident = {**c.incident, "resume_action_receipt": {**c.resume, "device": h.D648_HISTORICAL_DEVICE}}
    monkeypatch.setattr(h, "_read_state", lambda queue: (c.guard, c.identity, {}, incident))
    monkeypatch.setattr(h, "_processes", lambda *args: copy.deepcopy(boundary))
    tx = c.root / "q-readback"; tx.mkdir(mode=0o700)
    agents = c.root / "agents-readback"; agents.mkdir(mode=0o700)
    hashes = {}
    for label in h.runtime.SERVICE_LABELS:
        path = agents / (label + ".plist"); path.write_bytes(b"fixture plist")
        hashes[label] = h.guard._file_sha256(path)
    monkeypatch.setattr(h, "D648_INSTALLED", h.digest(hashes))
    count = []
    def services(*args, **kwargs):
        count.append(1)
        return {label: {"pids": [], "runs": [2 if changed and len(count) > 1 else 1]}
                for label in h.runtime.SERVICE_LABELS}
    monkeypatch.setattr(h, "_services", services)
    request = SimpleNamespace(transaction_root=tx, launch_agents_dir=agents)
    receipt = {"status": "QUIESCING", "events": []}; p._pg_save(request, receipt)
    c.commands.receipt = receipt
    manifest = {"queue_root": str(c.root), "manifest_digest": h.D648_OLD_MANIFEST,
                "attended_capacity_window": h.D648_WINDOW}
    if changed:
        with pytest.raises(h.Preserve, match="程序在取樣中改變"):
            h.verify_old(request, manifest, c.commands)
        assert a.load_action_receipt(p._pg_receipt_path(request))["events"] == []
    else:
        assert h.verify_old(request, manifest, c.commands) == 1000
        events = a.load_action_receipt(p._pg_receipt_path(request))["events"]
        assert len(events) == 1 and events[0]["outcome"] == "READBACK"
