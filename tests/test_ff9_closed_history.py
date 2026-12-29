"""FF9 真實結案沿既有換版交易退場的回歸。"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import pantheon_capacity_stop_handoff as cap
from scripts import pantheon_content_release_preservation as preservation
from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_content_runtime_promotion as promotion
from test_ff9_ordinary_handoff import current_case
from test_ff9_ordinary_handoff import test_ff9_real_finalizer_and_real_normal_admission_share_one_proof as run_ff9_chain
from test_restart_reserve_handoff import completed_rollback, sample, write


@pytest.fixture
def closed_ff9(current_case, tmp_path, monkeypatch):
    case = current_case
    write(case.state, {**json.loads(case.state.read_bytes()), "schema_version": 2})
    save = promotion._pg_save
    validate_barrier = runtime.validate_barrier
    load_ack = runtime._load_readiness_ack

    def save_with_real_barrier(request, receipt):
        event = next((row for row in receipt["events"] if row["action"] == "activate-barrier"), None)
        if event is not None and "status" not in event["result"]:
            # 沿用 FF9 既有感測替身與布局，將原測試的占位 ACK 換成正式原件。
            monkeypatch.setattr(runtime, "validate_barrier", validate_barrier)
            monkeypatch.setattr(runtime, "_load_readiness_ack", load_ack)
            manifest = json.loads(request.new_manifest_path.read_bytes())
            ready = Path(receipt["plan"]["ready_root"])
            barrier = Path(receipt["plan"]["barrier"])
            for label in runtime.SERVICE_LABELS:
                runtime.write_readiness_ack(ready, manifest, label)
            result = runtime.activate_barrier(barrier, ready, manifest)
            event.update(result=result, acknowledgements=result["acknowledgements"],
                         ack_files={label: cap.activation.capture_file_identity(ready / f"{label}.json")
                                    for label in runtime.SERVICE_LABELS})
        save(request, receipt)

    monkeypatch.setattr(promotion, "_pg_save", save_with_real_barrier)
    run_ff9_chain(case, tmp_path, monkeypatch, None)
    monkeypatch.setattr(promotion, "_pg_save", save)

    # 原測試最後故意改壞新量測，還原那一個變更並保留原交易的結案讀回。
    closed = json.loads(case.state.read_bytes())
    closed["recovery_incident"]["attended_recovery"]["restart_measurement"]["measured_restart_bytes"] -= 1
    write(case.state, closed)
    terminal_request = SimpleNamespace(transaction_root=tmp_path / "chain")
    terminal_path = promotion._pg_receipt_path(terminal_request)
    terminal = cap.activation.load_action_receipt(terminal_path)
    event = promotion._pg_event(terminal_request, terminal, "finalize-capacity-stop-handoff")
    promotion._pg_finish(terminal_request, terminal, event, closed=True)
    manifest_path = tmp_path / "release" / "staged" / "formal-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    state_root = Path(manifest["publisher_state_root"])
    monkeypatch.setenv("PANTHEON_RUNTIME_MANIFEST", str(manifest_path))
    monkeypatch.delenv("PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD", raising=False)
    assert runtime._assert_capacity_stop_not_pending() is False

    transaction = tmp_path / "ordinary-transaction"
    transaction.mkdir(mode=0o700)
    request = SimpleNamespace(transaction_root=transaction, old_manifest_path=manifest_path,
                              controlled_quiesce=True, capacity_stop_handoff=False, attended_capacity_window=None)
    return SimpleNamespace(state=case.state, state_root=state_root, manifest=manifest, request=request,
                           terminal=terminal_path, before=case.state.read_bytes(),
                           original=Path(case.incident["stop_action_receipt"]["path"]))


def _plan(case):
    return preservation.closed_history_plan(case.request, case.manifest)


def _prepare(case):
    plan = _plan(case)
    assert plan is not None, "已完整結案的 FF9 未進入原退休路徑"
    receipt = {"plan": {"closed_capacity_history": plan}, "events": [], "status": "PREPARED"}
    promotion._pg_save(case.request, receipt)
    return plan, receipt


def _retire(case, receipt):
    with runtime.runtime_shutdown_lease(case.state_root, timeout_seconds=1):
        return preservation.retire_closed_history(case.request, receipt, case.manifest)


def _sealed_inputs(case, *extra):
    return {path: cap.activation.capture_file_identity(path)
            for path in (case.state, case.request.old_manifest_path, case.terminal, case.original, *extra)}


def test_closed_ff9_enters_existing_readonly_plan(closed_ff9):
    case = closed_ff9
    before = _sealed_inputs(case)
    plan = _plan(case)
    assert plan is not None, "已完整結案的 FF9 未進入原退休路徑"
    assert plan["authority"]["incident_id"] == runtime.FF9_CAPACITY_INCIDENT
    assert plan["before"] == before[case.state]
    assert plan["before_sha256"] == before[case.state]["sha256"]
    assert plan["old_manifest"] == before[case.request.old_manifest_path]
    assert plan["terminal_receipt"] == before[case.terminal]
    assert _sealed_inputs(case) == before
    assert not list(case.request.transaction_root.iterdir())


def test_closed_ff9_requires_ex_and_retires_to_ordinary_reader(closed_ff9, monkeypatch):
    case = closed_ff9
    plan, receipt = _prepare(case)
    archive, ordinary = Path(plan["archive"]), Path(plan["after_image"])
    receipt_path = promotion._pg_receipt_path(case.request)
    prepared = cap.activation.capture_file_identity(receipt_path)
    with pytest.raises(runtime.RuntimeManifestError, match="shutdown lease is not held"):
        preservation.retire_closed_history(case.request, receipt, case.manifest)
    assert cap.activation.capture_file_identity(case.state) == plan["before"]
    assert cap.activation.capture_file_identity(receipt_path) == prepared
    assert not archive.exists() and not ordinary.exists()

    assert _retire(case, receipt)["status"] == "AFTER"
    assert archive.read_bytes() == case.before
    assert case.state.read_bytes() == ordinary.read_bytes()
    after = json.loads(ordinary.read_bytes())
    assert after["status"] == "PASS" and "recovery_incident" not in after

    def unexpected_history(*args, **kwargs):
        pytest.fail("普通准入重新核對已封存的 FF9")

    monkeypatch.setattr(runtime, "_sync_attended_capacity_recovery", unexpected_history)
    assert runtime._assert_capacity_stop_not_pending() is False
    assert cap.activation.file_identity_matches(plan["old_manifest"])
    assert cap.activation.file_identity_matches(plan["terminal_receipt"])
    assert case.state.read_bytes() == ordinary.read_bytes()

    cap.guard._write_state(case.state, {**after, "status": "STOPPING"})
    stopped = case.state.read_bytes()
    with pytest.raises(runtime.RuntimeWorkBusy, match="capacity stop is unresolved"):
        runtime._assert_capacity_stop_not_pending()
    assert case.state.read_bytes() == stopped
    assert archive.read_bytes() == case.before and json.loads(ordinary.read_bytes()) == after


@pytest.mark.parametrize(("fault", "error", "message"), [
    ("incident", None, None),
    ("digest", cap.Preserve, "結案計畫或 barrier 漂移"),
    ("original", cap.Preserve, "原動作收據、manifest 或 barrier 已漂移"),
    ("terminal", promotion.PromotionError, "outer terminal READBACK missing"),
    ("push", cap.Preserve, "push-outcome-unresolved.json"),
    ("ack", runtime.RuntimeManifestError, "readiness acknowledgement identity mismatch"),
])
def test_closed_ff9_rejects_unproven_history_without_writes(closed_ff9, fault, error, message):
    case = closed_ff9
    extra = ()
    if fault in {"incident", "digest"}:
        state = json.loads(case.state.read_bytes())
        incident = state["recovery_incident"]
        if fault == "incident":
            incident["incident_id"] = "capacity-foreign"
        else:
            incident["attended_recovery"]["handoff"]["plan_digest"] = "0" * 64
        write(case.state, state)
    elif fault == "original":
        write(case.original, {"changed": True})
    elif fault == "terminal":
        terminal = cap.activation.load_action_receipt(case.terminal)
        event = next(row for row in terminal["events"] if row["action"] == "finalize-capacity-stop-handoff")
        event["outcome"] = "INTENT"
        write(case.terminal, terminal)
    elif fault == "push":
        pending_push = case.state_root / "push-outcome-unresolved.json"
        write(pending_push, {"status": "UNKNOWN"})
        extra = (pending_push,)
    else:
        terminal = cap.activation.load_action_receipt(case.terminal)
        ack = Path(terminal["plan"]["ready_root"]) / f"{runtime.SERVICE_LABELS[0]}.json"
        write(ack, {"ack_digest": "0" * 64})
        extra = (ack,)

    before = _sealed_inputs(case, *extra)
    if fault == "incident":
        assert _plan(case) is None
        with pytest.raises(runtime.RuntimeWorkBusy, match="attended capacity recovery evidence is incomplete"):
            runtime._assert_capacity_stop_not_pending()
    else:
        with pytest.raises(error, match=message):
            _plan(case)
    assert _sealed_inputs(case, *extra) == before
    assert not list(case.request.transaction_root.iterdir())


def test_closed_ff9_capacity_shortfall_cannot_archive(closed_ff9, monkeypatch):
    case = closed_ff9
    plan, receipt = _prepare(case)
    monkeypatch.setattr(cap.guard, "_snapshot", lambda *a, **k: sample(admission_available_bytes=0))
    receipt_path = promotion._pg_receipt_path(case.request)
    before = cap.activation.capture_file_identity(receipt_path)
    with pytest.raises(promotion.PromotionError, match="capacity budget exceeded"):
        _retire(case, receipt)
    assert cap.activation.file_identity_matches(plan["before"])
    assert cap.activation.capture_file_identity(receipt_path) == before
    assert not Path(plan["archive"]).exists() and not Path(plan["after_image"]).exists()


def test_closed_ff9_interruption_recovers_forward_on_same_receipt(closed_ff9, monkeypatch):
    case = closed_ff9
    plan, receipt = _prepare(case)
    archive, ordinary = Path(plan["archive"]), Path(plan["after_image"])
    original_atomic = cap.activation.maintenance_atomic

    def interrupt_after_replace(path, raw):
        original_atomic(path, raw)
        if path == case.state:
            raise OSError("模擬替換後中斷")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(cap.activation, "maintenance_atomic", interrupt_after_replace)
        with pytest.raises(OSError, match="模擬替換後中斷"):
            _retire(case, receipt)

    receipt = cap.activation.load_action_receipt(promotion._pg_receipt_path(case.request))
    event = next(row for row in receipt["events"] if row["action"] == "retire-closed-capacity")
    assert event["outcome"] == "INTENT"
    paths = (archive, ordinary, case.state)
    identities = [cap.activation.capture_file_identity(path) for path in paths]
    assert _retire(case, receipt)["status"] == "AFTER"
    assert [cap.activation.capture_file_identity(path) for path in paths] == identities
    assert archive.read_bytes() == case.before
    assert ordinary.read_bytes() == case.state.read_bytes()
    persisted = cap.activation.load_action_receipt(promotion._pg_receipt_path(case.request))
    events = [row for row in persisted["events"] if row["action"] == "retire-closed-capacity"]
    assert len(events) == 1 and events[0]["outcome"] == "READBACK" and events[0]["committed"] is True
