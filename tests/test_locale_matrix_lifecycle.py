from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
from test_locale_matrix_ownership import owner_context, _register_native
from test_locale_matrix_snapshot import snapshot_repo


def _failed_native(context: dict, name: str = "released") -> tuple[Path, Path]:
    """只保留 brief 的已知 failed fixture；沒有具名 retry／stage／job。"""
    brief_path, state = _register_native(context, name)
    state["status"] = "failed"
    state_path = coordinator._state_path(state["run_id"], context["queue"])
    pipeline.write_json(state_path, state)
    return brief_path, state_path


def _exact_fixture(context: dict, name: str = "exact-request") -> tuple[Path, Path, Path]:
    source = pipeline.build_locale_matrix_source(context["root"], "en", context["sha"])
    staging_root = context["tmp"] / "staging" / name
    path = pipeline.prepare_matrix_runs(
        context["root"], name, output_root=staging_root, exact_run_id=name, limit=1,
        matrix_source=source, inventory_snapshot=[], as_of_date="2026-12-13",
    )[0]
    target = context["tmp"] / "activated" / name
    target.parent.mkdir(exist_ok=True)
    reservation = coordinator._reserve_run_identity(name, target, context["queue"], "correlation", "token")
    return path, target, reservation


def test_resume_rejects_released_slot_taken_by_new_run_without_mutation(owner_context: dict) -> None:
    context = owner_context
    old_brief, old_state = _failed_native(context)
    new_brief, new_state = _register_native(context, "new-owner")
    new_path = coordinator._state_path(new_state["run_id"], context["queue"])
    before = {path: path.read_bytes() for path in (old_brief, old_state, new_brief, new_path)}
    error = None
    try:
        coordinator.resume_run(old_brief.parent, context["queue"], publisher_state_root=context["state_root"])
    except ValueError as rejected:
        error = str(rejected)
    active = [json.loads(path.read_text())["run_id"] for path in (context["queue"] / "runs").glob("*.json")
              if json.loads(path.read_text())["status"] == "active"]
    print(json.dumps({"rejected": error, "active_owners": active}))
    assert error is not None and "locale slot" in error
    assert {path: path.read_bytes() for path in before} == before
    assert active == [new_state["run_id"]]


def test_exact_owner_rejection_happens_before_active_marker_or_move(owner_context: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    context = owner_context
    owner_brief, owner_state = _register_native(context, "existing-owner")
    owner_path = coordinator._state_path(owner_state["run_id"], context["queue"])
    staging, target, reservation = _exact_fixture(context)
    before = {path: path.read_bytes() for path in (owner_brief, owner_path, staging, reservation)}
    reservation_inode = reservation.stat().st_ino
    moves, active_writes = [], []
    real_rename, real_write = coordinator.os.rename, coordinator._write_json_exclusive
    def rename(source, destination):
        moves.append((str(source), str(destination)))
        return real_rename(source, destination)
    def write(path, payload):
        if payload.get("status") == "active":
            active_writes.append(str(path))
        return real_write(path, payload)
    monkeypatch.setattr(coordinator.os, "rename", rename)
    monkeypatch.setattr(coordinator, "_write_json_exclusive", write)
    error = None
    try:
        coordinator._activate_run_reservation(target.name, staging.parent, target, context["queue"], "correlation", "token", publisher_state_root=context["state_root"])
    except ValueError as rejected:
        error = str(rejected)
    print(json.dumps({"rejected": error, "moves": moves, "active_writes": active_writes}))
    assert error is not None and "locale slot" in error
    assert active_writes == []
    assert moves == []
    assert not target.exists()
    assert reservation.stat().st_ino == reservation_inode
    assert {path: path.read_bytes() for path in before} == before


def test_invalid_formal_runtime_rejected_before_owner_scope_side_effect(owner_context: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    context = owner_context
    brief, state_path = _failed_native(context)
    before = state_path.read_bytes()
    unvalidated = context["tmp"] / "unvalidated-control-root"
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", str(unvalidated))
    observed = []
    real_validate = coordinator._validate_formal_runtime
    def validate(queue):
        observed.append(unvalidated.exists())
        return real_validate(queue)
    monkeypatch.setattr(coordinator, "_validate_formal_runtime", validate)
    with pytest.raises((coordinator.formal_runtime.RuntimeManifestError, ValueError, OSError)):
        coordinator.resume_run(brief.parent, context["queue"], publisher_state_root=unvalidated)
    assert observed == [False]
    assert not unvalidated.exists()
    assert state_path.read_bytes() == before



def test_resume_without_competitor_preserves_first_pin_and_brief(owner_context: dict) -> None:
    context = owner_context
    brief, state_path = _failed_native(context)
    before_brief = brief.read_bytes()
    before_pin = json.loads(state_path.read_text())["create_input"]
    resumed = coordinator.resume_run(brief.parent, context["queue"], publisher_state_root=context["state_root"])
    assert resumed["status"] == "active"
    assert resumed["create_input"] == before_pin
    assert brief.read_bytes() == before_brief


def test_exact_without_competitor_keeps_same_input_pin(owner_context: dict) -> None:
    context = owner_context
    staging, target, _ = _exact_fixture(context)
    brief_bytes = staging.read_bytes()
    brief = json.loads(brief_bytes)
    state = coordinator._activate_run_reservation(
        target.name, staging.parent, target, context["queue"], "correlation", "token",
        publisher_state_root=context["state_root"],
    )
    assert state["status"] == "active"
    assert state["create_input"] == pipeline.create_input_from_brief(brief)
    assert (target / "brief.json").read_bytes() == brief_bytes
    assert not staging.parent.exists()


def test_resume_with_own_named_outbox_keeps_same_owner(owner_context: dict) -> None:
    from scripts.agy_gemini_outbox import create_external_request
    context = owner_context
    brief_path, state_path = _failed_native(context)
    brief = json.loads(brief_path.read_text())
    before_pin = json.loads(state_path.read_text())["create_input"]
    jobs = context["queue"] / "lanes" / "new"
    request = create_external_request(
        jobs, namespace=hashlib.sha256(brief["run_id"].encode()).hexdigest()[:24], role="writer",
        model="gemini-3.5-flash-lite", prompt=pipeline._writer_prompt(brief), response_schema={"type": "object"},
    )
    job_path = jobs / "outbox" / (request["job_id"] + ".json")
    job_bytes = job_path.read_bytes()
    resumed = coordinator.resume_run(brief_path.parent, context["queue"], publisher_state_root=context["state_root"])
    assert resumed["status"] == "active"
    assert resumed["create_input"] == before_pin
    assert job_path.read_bytes() == job_bytes


def test_resume_pin_mismatch_precedes_other_owner_error(owner_context: dict) -> None:
    context = owner_context
    old_brief, old_state = _failed_native(context)
    _, new_owner = _register_native(context, "new-owner")
    changed = json.loads(old_brief.read_text())
    changed["articles"][0]["policy"]["fixture_drift"] = "different policy"
    pipeline.validate_new_brief(changed)
    pipeline.write_json(old_brief, changed)
    before = old_state.read_bytes()
    new_path = coordinator._state_path(new_owner["run_id"], context["queue"])
    new_bytes = new_path.read_bytes()
    with pytest.raises(ValueError, match="create input"):
        coordinator.resume_run(old_brief.parent, context["queue"], publisher_state_root=context["state_root"])
    assert old_state.read_bytes() == before
    assert new_path.read_bytes() == new_bytes


_BORROW_WORKER = r'''
import fcntl, json, os, sys
from pathlib import Path
from scripts import agy_gemini_coordinator as coordinator
from scripts import agy_content_publisher as publisher
from scripts import agy_seo_copy_pipeline as pipeline
operation, repo, queue, state_root, run_dir, staging = sys.argv[1:]
repo, queue, state_root, run_dir = map(Path, (repo, queue, state_root, run_dir))
pipeline.CREATE_INPUT_REPO_ROOT = repo
journal = publisher.MutationJournal(repo, publisher.run_git)
events = []
with journal.state_scope(state_root, blocking=True) as admitted:
    assert admitted
    common = publisher._repo_lock_path(repo, publisher.run_git)
    paths = [common, state_root / "publisher.lock"]
    identities = {(p.stat().st_dev, p.stat().st_ino) for p in paths}
    held = journal._locks
    real_flock = fcntl.flock
    def observe(fd, option):
        stat = os.fstat(fd)
        if (stat.st_dev, stat.st_ino) in identities:
            events.append(option)
        return real_flock(fd, option)
    fcntl.flock = observe
    if operation == "resume":
        result = coordinator.resume_run(run_dir, queue, publisher_journal=journal)
    else:
        result = coordinator._activate_run_reservation(run_dir.name, Path(staging), run_dir, queue,
            "correlation", "token", publisher_journal=journal)
    assert journal._locks is held and journal._scope_active
    assert result["status"] == "active"
    assert events == [], events
    evidence = {"operation": operation, "same_journal_locks": True, "common_reflock_calls": events,
        "status": result["status"], "create_input": result["create_input"],
        "mutexes": [{"path": str(p), "inode": p.stat().st_ino} for p in paths]}
assert journal._locks is None
print(json.dumps(evidence))
'''


@pytest.mark.parametrize("operation", ["resume", "exact"])
def test_same_journal_borrow_reenters_without_reflock_or_deadlock(owner_context: dict, operation: str) -> None:
    """真 process／flock；20 秒上限抓出另開 FD 對自己重鎖的死鎖。"""
    context = owner_context
    if operation == "resume":
        brief, _ = _failed_native(context)
        target, staging = brief.parent, "unused"
    else:
        brief, target, _ = _exact_fixture(context)
        staging = str(brief.parent)
    result = subprocess.run(
        [sys.executable, "-B", "-c", _BORROW_WORKER, operation, str(context["root"]), str(context["queue"]),
         str(context["state_root"]), str(target), staging],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    evidence = json.loads(result.stdout)
    assert evidence["same_journal_locks"]
    assert evidence["common_reflock_calls"] == []
    (context["tmp"] / f"same-journal-{operation}.json").write_text(json.dumps(evidence, indent=2))
    # 子 process 結束後由另一個真 journal 確認 OS 鎖已可取得。
    other = publisher.MutationJournal(context["root"], publisher.run_git)
    with other.state_scope(context["state_root"]) as admitted:
        assert admitted


@pytest.mark.parametrize("operation", ["resume", "exact"])
def test_new_native_lifecycle_requires_explicit_owner_root(owner_context: dict, operation: str) -> None:
    context = owner_context
    if operation == "resume":
        brief, state_path = _failed_native(context)
        before = state_path.read_bytes()
        with pytest.raises(ValueError, match="explicit publisher_state_root"):
            coordinator.resume_run(brief.parent, context["queue"])
        assert state_path.read_bytes() == before
    else:
        brief, target, reservation = _exact_fixture(context)
        before = reservation.read_bytes()
        with pytest.raises(ValueError, match="explicit publisher_state_root"):
            coordinator._activate_run_reservation(target.name, brief.parent, target, context["queue"], "correlation", "token")
        assert reservation.read_bytes() == before
        assert brief.exists() and not target.exists()


def test_legacy_unpinned_resume_preserves_existing_behavior(owner_context: dict) -> None:
    context = owner_context
    run = context["tmp"] / "legacy-run"
    brief = {"schema_version": 1, "run_id": run.name, "mode": "create", "articles": [{"id": "LEGACY-A"}]}
    pipeline.write_json(run / "brief.json", brief)
    state = coordinator.register_run(run, context["queue"])
    state.update(status="failed", error_type="ValueError", result={"status": "failed"})
    pipeline.write_json(coordinator._state_path(run.name, context["queue"]), state)
    before = (run / "brief.json").read_bytes()
    resumed = coordinator.resume_run(run, context["queue"])
    assert resumed["status"] == "active"
    assert "result" not in resumed and "error_type" not in resumed and "create_input" not in resumed
    assert (run / "brief.json").read_bytes() == before
