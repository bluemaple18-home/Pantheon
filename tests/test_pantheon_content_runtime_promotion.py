from __future__ import annotations

import hashlib
from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from scripts import pantheon_content_runtime_manifest as runtime
from scripts import pantheon_content_runtime_promotion as promotion


AUTHORIZATION_DIGEST = "a" * 64
REGRESSION_ID = "REG-PANTHEON-AGGREGATE-RUNTIME-PROMOTION-001"


def _normal_publisher_contract_fixture():
    """只建立 argv 身分契約輸入，不啟動 Publisher 或接觸正式 runtime。"""
    manifest = {
        "python_executable": "/synthetic/.venv/bin/python",
        "actor_root": "/synthetic/actor",
        "queue_root": "/synthetic/queue",
        "publisher_state_root": "/synthetic/state",
        "actor_head": "b" * 40,
        "runtime_digest": "c" * 64,
    }
    arguments = [
        manifest["python_executable"], "-m", "scripts.pantheon_content_runtime_manifest", "barrier-exec",
        "--barrier", "/synthetic/state/barrier", "--expected-digest", "d" * 64,
        "--manifest", "/synthetic/manifest.json", "--service-label", promotion.PUBGUARD_LABELS[0],
        "--ready-root", "/synthetic/ready", "--timeout", "360", "--",
        manifest["python_executable"], "-m", "scripts.agy_content_publisher",
        "--repo-root", manifest["actor_root"], "--queue-root", manifest["queue_root"],
        "--state-root", manifest["publisher_state_root"], "--max-runs", "1",
        "--continuous-tick", "--include-rewrites", "--push",
        "--expected-repo-root", manifest["actor_root"], "--expected-queue-root", manifest["queue_root"],
        "--expected-state-root", manifest["publisher_state_root"],
        "--expected-runtime-sha", manifest["actor_head"],
        "--expected-runtime-digest", manifest["runtime_digest"], "--expected-push-mode", "push",
    ]
    return manifest, arguments


def test_normal_publisher_contract_accepts_prefer_new_batch_size_two():
    manifest, arguments = _normal_publisher_contract_fixture()
    arguments.extend(["--prefer-new-batch-size", "2"])
    promotion._pg_publisher_normal_contract(manifest, arguments)


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize("reverse_flags", [False, True])
def test_normal_publisher_contract_preserves_legacy_and_flag_order(opt_in, reverse_flags):
    manifest, arguments = _normal_publisher_contract_fixture()
    if opt_in:
        arguments[20:20] = ["--prefer-new-batch-size", "2"]
    if reverse_flags:
        groups = []
        for value in arguments[20:]:
            if value.startswith("--"):
                groups.append([value])
            else:
                groups[-1].append(value)
        arguments[20:] = [value for group in reversed(groups) for value in group]
    promotion._pg_publisher_normal_contract(manifest, arguments)


@pytest.mark.parametrize("extra", [
    ["--prefer-new-batch-size", "1"],
    ["--prefer-new-batch-size", "3"],
    ["--prefer-new-batch-size", "10"],
    ["--prefer-new-batch-size", "02"],
    ["--prefer-new-batch-size", ""],
    ["--prefer-new-batch-size"],
    ["--prefer-new-batch-size", "--push"],
    ["--prefer-new-batch-size", "2", "--prefer-new-batch-size", "2"],
    ["--prefer-new-batch-size=2"],
    ["--prefer-new-batch", "2"],
    ["--prefer-new-batch-size", "2", "--unknown-flag"],
    ["--prefer-new-batch-size", "2", "--batch-new"],
])
def test_normal_publisher_contract_rejects_invalid_batch_option(extra):
    manifest, arguments = _normal_publisher_contract_fixture()
    with pytest.raises(promotion.PromotionError, match="normal Publisher"):
        promotion._pg_publisher_normal_contract(manifest, arguments + extra)


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize(("flag", "wrong_value"), [
    ("--repo-root", "/other/actor"),
    ("--queue-root", "/other/queue"),
    ("--state-root", "/other/state"),
    ("--max-runs", "2"),
    ("--max-runs", "10"),
    ("--expected-repo-root", "/other/actor"),
    ("--expected-queue-root", "/other/queue"),
    ("--expected-state-root", "/other/state"),
    ("--expected-runtime-sha", "e" * 40),
    ("--expected-runtime-digest", "f" * 64),
    ("--expected-push-mode", "no-push"),
])
def test_normal_publisher_contract_keeps_required_values_bound(opt_in, flag, wrong_value):
    manifest, arguments = _normal_publisher_contract_fixture()
    if opt_in:
        arguments.extend(["--prefer-new-batch-size", "2"])
    arguments[arguments.index(flag) + 1] = wrong_value
    with pytest.raises(promotion.PromotionError, match=f"normal Publisher identity mismatch: {flag}"):
        promotion._pg_publisher_normal_contract(manifest, arguments)


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize("mutation", ["missing", "duplicated"])
@pytest.mark.parametrize("flag", [
    "--repo-root", "--queue-root", "--state-root", "--max-runs",
    "--expected-repo-root", "--expected-queue-root", "--expected-state-root",
    "--expected-runtime-sha", "--expected-runtime-digest", "--expected-push-mode",
    "--continuous-tick", "--include-rewrites", "--push",
])
def test_normal_publisher_contract_keeps_required_flags(opt_in, mutation, flag):
    manifest, arguments = _normal_publisher_contract_fixture()
    if opt_in:
        arguments.extend(["--prefer-new-batch-size", "2"])
    index = arguments.index(flag)
    width = 1 if flag in {"--continuous-tick", "--include-rewrites", "--push"} else 2
    if mutation == "missing":
        del arguments[index:index + width]
        message = "normal Publisher flags incomplete"
    else:
        arguments.extend(arguments[index:index + width])
        message = "normal Publisher flag forbidden or duplicated"
    with pytest.raises(promotion.PromotionError, match=message):
        promotion._pg_publisher_normal_contract(manifest, arguments)


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize(("offset", "wrong_value"), [
    (0, "/other/python"), (1, "-c"), (2, "scripts.other_publisher"),
])
def test_normal_publisher_contract_keeps_runtime_command(opt_in, offset, wrong_value):
    manifest, arguments = _normal_publisher_contract_fixture()
    if opt_in:
        arguments.extend(["--prefer-new-batch-size", "2"])
    arguments[17 + offset] = wrong_value
    with pytest.raises(promotion.PromotionError, match="normal Publisher command mismatch"):
        promotion._pg_publisher_normal_contract(manifest, arguments)


def _finalize_fixture(tmp_path: Path):
    """普通檔案合成已驗收交易，不執行 installer、Git 或 provider。"""
    root = tmp_path.resolve()
    for name in ("actor", "stage", "queue", "state", "logs", "source"):
        (root / name).mkdir()
    request = promotion.PromotionRequest(
        source_repo=root / "source", source_sha="b" * 40, expected_origin="synthetic",
        actor_root=root / "actor", expected_current_actor_sha="c" * 40,
        manifest_path=root / "manifest.json", expected_current_manifest_digest="d" * 64,
        private_stage_root=root / "stage", expected_current_stage_digest="e" * 64,
        transaction_root=root / "tx", queue_root=root / "queue",
        publisher_state_root=root / "state", log_root=root / "logs",
        target_identity="synthetic", target_runtime_digest="f" * 64,
        target_config_version="synthetic", target_generation="synthetic",
        target_python_executable=Path(sys.executable).resolve(),
        target_uv_executable=Path(sys.executable).resolve(),
        authorization_digest=AUTHORIZATION_DIGEST, capacity_receipt_path=root / "capacity.json",
        capacity_receipt_digest="c" * 64, correlation_id="synthetic-finalize",
    )
    for path in (request.actor_root / "old", request.private_stage_root / "old",
                 request.manifest_path, promotion.barrier_path(request)):
        path.write_text("舊內容")
    plan = {"plan_digest": "d" * 64,
            "target_manifest_digest": promotion._target_manifest(request)["manifest_digest"]}
    request.transaction_root.mkdir()
    receipt = promotion._new_receipt(request, plan, "POSTCHECK_PASSED")
    promotion._prepare_rollback_bundle(request)
    promotion._mutation_intent(request, receipt, "actor", "manifest", "stage", "barrier")
    promotion.os.replace(request.actor_root, promotion._actor_backup_path(request))
    for directory in (request.actor_root, request.private_stage_root):
        directory.mkdir()
        (directory / "new").write_text("新內容")
    request.manifest_path.write_text("新 manifest")
    promotion.barrier_path(request).write_text("新 barrier")
    return request, plan["plan_digest"]


def test_finalize_commit_write_failure_preserves_bundle(tmp_path, monkeypatch):
    request, plan = _finalize_fixture(tmp_path)
    record = promotion._record_state

    def fail_commit(req, receipt, state, **extra):
        if state == "COMMITTED":
            raise OSError("commit-before-replace")
        record(req, receipt, state, **extra)

    with monkeypatch.context() as patch:
        patch.setattr(promotion, "_record_state", fail_commit)
        with pytest.raises(OSError, match="commit-before-replace"):
            promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert promotion.rollback_bundle_path(request).is_dir()
    assert promotion.load_receipt(request)["state"] == "POSTCHECK_PASSED"
    assert promotion.finalize_promotion(request, expected_plan_digest=plan)["status"] == "COMMITTED"


@pytest.mark.parametrize("write_number", [1, 2])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_finalize_receipt_replace_faults_retry(tmp_path, monkeypatch, write_number, timing):
    request, plan = _finalize_fixture(tmp_path)
    atomic_replace = promotion.os.replace
    calls = 0

    def fail_replace(source, target):
        nonlocal calls
        if target == promotion.receipt_path(request):
            calls += 1
            if calls == write_number:
                if timing == "after":
                    atomic_replace(source, target)
                raise OSError("receipt-replace-fault")
        return atomic_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(promotion.os, "replace", fail_replace)
        with pytest.raises(OSError, match="receipt-replace-fault"):
            promotion.finalize_promotion(request, expected_plan_digest=plan)
    receipt = promotion.load_receipt(request)
    assert promotion.rollback_bundle_path(request).exists() == (write_number == 1)
    assert receipt["state"] == ("POSTCHECK_PASSED" if (write_number, timing) == (1, "before") else "COMMITTED")
    if receipt["state"] == "COMMITTED":
        with pytest.raises(promotion.PromotionError, match="already COMMITTED"):
            promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert promotion.finalize_promotion(request, expected_plan_digest=plan)["status"] == "COMMITTED"
    stable = promotion.receipt_path(request).read_bytes()
    promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert promotion.receipt_path(request).read_bytes() == stable
    assert promotion.load_receipt(request)["rollback_bundle_finalized"] is True


@pytest.mark.parametrize("timing", ["before", "partial", "after"])
def test_finalize_cleanup_faults_retry_without_rollback(tmp_path, monkeypatch, timing):
    request, plan = _finalize_fixture(tmp_path)
    bundle = promotion.rollback_bundle_path(request)
    remove_tree = promotion.shutil.rmtree

    def fail_cleanup(path):
        assert promotion.load_receipt(request)["state"] == "COMMITTED"
        if timing == "partial":
            promotion._manifest_backup_path(request).unlink()
        elif timing == "after":
            remove_tree(path)
        raise OSError("cleanup-fault")

    with monkeypatch.context() as patch:
        patch.setattr(promotion.shutil, "rmtree", fail_cleanup)
        with pytest.raises(OSError, match="cleanup-fault"):
            promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert bundle.exists() == (timing != "after")
    receipt_before_rollback = promotion.receipt_path(request).read_bytes()
    with pytest.raises(promotion.PromotionError, match="already COMMITTED"):
        promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert promotion.receipt_path(request).read_bytes() == receipt_before_rollback
    promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert not bundle.exists()
    assert promotion.load_receipt(request)["rollback_bundle_finalized"] is True


@pytest.mark.parametrize("boundary", ["receipt", "parent"])
def test_finalize_fsync_failure_keeps_bundle_and_retry_resyncs(tmp_path, monkeypatch, boundary):
    request, plan = _finalize_fixture(tmp_path)
    fsync = promotion.os.fsync
    receipt_path = promotion.receipt_path(request)
    bundle = promotion.rollback_bundle_path(request)

    def fail_sync(fd):
        target = receipt_path if boundary == "receipt" else request.transaction_root
        if promotion.os.fstat(fd).st_ino == target.stat().st_ino:
            raise OSError("durability-fault")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(promotion.os, "fsync", fail_sync)
        with pytest.raises(OSError, match="durability-fault"):
            promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert bundle.exists()
    assert promotion.load_receipt(request)["state"] == "COMMITTED"
    synced = set()
    remove_tree = promotion.shutil.rmtree

    def observe_sync(fd):
        fsync(fd)
        synced.add(promotion.os.fstat(fd).st_ino)

    def observe_cleanup(path):
        assert {receipt_path.stat().st_ino, request.transaction_root.stat().st_ino} <= synced
        remove_tree(path)

    with monkeypatch.context() as patch:
        patch.setattr(promotion.os, "fsync", observe_sync)
        patch.setattr(promotion.shutil, "rmtree", observe_cleanup)
        promotion.finalize_promotion(request, expected_plan_digest=plan)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("drift", ["plan", "authorization_digest", "correlation_id", "source_sha",
                                   "target_generation", "private_stage_root", "transaction", "bundle", "receipt"])
def test_finalize_rejects_identity_drift(tmp_path, monkeypatch, committed, drift):
    request, plan = _finalize_fixture(tmp_path)
    bundle = promotion.rollback_bundle_path(request)
    if committed:
        with monkeypatch.context() as patch:
            patch.setattr(promotion.shutil, "rmtree", lambda path: (_ for _ in ()).throw(OSError("stop")))
            with pytest.raises(OSError):
                promotion.finalize_promotion(request, expected_plan_digest=plan)
    changed = request
    if drift == "plan":
        plan = "e" * 64
    elif drift in {"authorization_digest", "correlation_id", "source_sha", "target_generation"}:
        changed = replace(request, **{drift: "e" * 40 if drift == "source_sha" else "wrong"})
    elif drift == "private_stage_root":
        changed = replace(request, private_stage_root=tmp_path / "other-stage")
    elif drift == "transaction":
        moved = tmp_path / "other-tx"
        promotion.os.replace(request.transaction_root, moved)
        if committed:
            changed = replace(request, transaction_root=moved)
        else:
            request.transaction_root.symlink_to(moved, target_is_directory=True)
    elif drift == "bundle":
        moved = tmp_path / "other-bundle"
        promotion.os.replace(bundle, moved)
        if committed:
            bundle.mkdir()
            (bundle / "unowned").write_text("保留")
        else:
            bundle.symlink_to(moved, target_is_directory=True)
    elif drift == "receipt":
        moved = tmp_path / "other-receipt.json"
        promotion.os.replace(promotion.receipt_path(request), moved)
        promotion.receipt_path(request).symlink_to(moved)
    receipt_path = promotion.receipt_path(changed)
    before = receipt_path.read_bytes()
    with pytest.raises(promotion.PromotionError):
        promotion.finalize_promotion(changed, expected_plan_digest=plan)
    assert receipt_path.read_bytes() == before
    assert promotion.rollback_bundle_path(changed).exists()


@pytest.mark.parametrize("damage", ["missing", "unowned", "extra", "legacy-missing",
                                    "premature-marker", "premature-history", "rollback-null"])
def test_finalize_fails_closed_without_verified_authority(tmp_path, damage):
    request, plan = _finalize_fixture(tmp_path)
    bundle = promotion.rollback_bundle_path(request)
    receipt = promotion.load_receipt(request)
    if damage in {"missing", "legacy-missing"}:
        promotion.shutil.rmtree(bundle)
        if damage == "legacy-missing":
            receipt.update(state="COMMITTED", rollback_bundle_finalized=True)
    elif damage == "unowned":
        promotion._manifest_backup_path(request).write_text("其他交易")
    elif damage == "extra":
        (bundle / "unowned").write_text("其他交易")
    elif damage == "premature-marker":
        receipt["state"] = "COMMITTED"
    elif damage == "premature-history":
        receipt.update(state="COMMITTED", rollback_bundle_finalized=False,
                       finalize={"transaction": promotion._finalize_directory_identity(request.transaction_root),
                                 "bundle": promotion._finalize_directory_identity(bundle)},
                       history=[{"state": "STAGE_INSTALLED"}, {"state": "COMMITTED"}])
    else:
        receipt["rollback_status"] = None
    promotion._write_json(promotion.receipt_path(request), receipt)
    before = promotion.receipt_path(request).read_bytes()
    with pytest.raises(promotion.PromotionError):
        promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert promotion.receipt_path(request).read_bytes() == before
    assert bundle.exists() == (damage not in {"missing", "legacy-missing"})


@pytest.mark.parametrize("with_lease", [False, True])
def test_promotion_git_passes_context_lease_fd(tmp_path, monkeypatch, with_lease):
    monkeypatch.delenv("PANTHEON_RUNTIME_WORK_LEASE_FD", raising=False)
    with (tmp_path / "runtime-work.lock").open("w") as lease:
        token = runtime._WORK_LEASE.set(lease.fileno() if with_lease else None)
        root_token = runtime._WORK_LEASE_ROOT.set(tmp_path if with_lease else None)
        observed = []

        def run(command, **kwargs):
            observed.append(kwargs["pass_fds"])
            return subprocess.CompletedProcess(command, 0, stdout="synthetic\n", stderr="")

        try:
            monkeypatch.setattr(promotion.subprocess, "run", run)
            assert promotion._git(tmp_path, "status") == "synthetic"
        finally:
            runtime._WORK_LEASE_ROOT.reset(root_token)
            runtime._WORK_LEASE.reset(token)
        assert observed == [(lease.fileno(),) if with_lease else ()]


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _write_commit(repo: Path, name: str, body: str) -> str:
    (repo / "runtime.txt").write_text(body, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _write_json(path: Path, payload: dict[str, Any]) -> str:
    encoded = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
    path.write_bytes(encoded)
    return promotion.file_sha256(path)


def _identity_envelope(
    article_ids: list[str] | None = None,
    *,
    mode: str = "create",
    lane: str = "new",
) -> dict[str, object]:
    identity = {
        "schema_version": 1,
        "mode": mode,
        "lane": lane,
        "article_ids": sorted(article_ids or []),
    }
    digest = hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {**identity, "digest": digest}


def _preserved_brief(
    run_id: str,
    *,
    mode: str = "create",
    lane: str | None = None,
    article_ids: list[str] | None = None,
) -> dict[str, object]:
    articles: list[dict[str, object]] = []
    for article_id in article_ids or []:
        if mode == "create":
            articles.append({"target": {"id": article_id}})
        elif mode == "rewrite_existing_body":
            articles.append({"article_id": article_id})
        elif mode == "translate_existing":
            articles.append({"source_article_id": article_id})
    brief: dict[str, object] = {
        "schema_version": 1,
        "run_id": run_id,
        "mode": mode,
        "articles": articles,
    }
    if lane is not None:
        brief["lane"] = lane
    return brief


def _write_preserved_state(
    request: promotion.PromotionRequest,
    name: str,
    *,
    run_id: str,
    run_dir: Path,
    status: str,
    identity_envelope: dict[str, object],
) -> None:
    _write_json(
        request.queue_root / "runs" / name,
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": status,
            "identity_envelope": identity_envelope,
        },
    )


def _canonical_json_sha256(payload: object) -> str:
    encoded = (
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _terminalization_receipt_path(
    request: promotion.PromotionRequest,
    run_id: str,
) -> Path:
    return request.queue_root / "dangling-active-terminalizations" / f"{run_id}.json"


def _write_dangling_active_terminalization(
    request: promotion.PromotionRequest,
    *,
    run_id: str,
    run_dir: Path,
    receipt_patch: dict[str, object] | None = None,
    state_patch: dict[str, object] | None = None,
    write_receipt: bool = True,
) -> tuple[Path, Path]:
    receipt_relative = f"dangling-active-terminalizations/{run_id}.json"
    before_state = {
        "schema_version": 1,
        "run_id": run_id,
        "run_dir": str(run_dir),
        "status": "active",
    }
    before_digest = _canonical_json_sha256(before_state)
    after_state = {
        **before_state,
        "status": "failed",
        "error_type": "DanglingActiveRunTerminalized",
        "dangling_active_terminalization": {
            "receipt": receipt_relative,
            "reason": "UNRECOVERABLE_RUN_DIR_MISSING",
            "before_digest": before_digest,
        },
        "terminalized_at": "2026-08-26T00:00:00+00:00",
    }
    if state_patch:
        after_state.update(state_patch)
    after_digest = _canonical_json_sha256(after_state)
    receipt = {
        "schema_version": 1,
        "status": "terminalized",
        "action": "terminalize_dangling_active",
        "run_id": run_id,
        "run_dir": str(run_dir),
        "reason": "UNRECOVERABLE_RUN_DIR_MISSING",
        "before_digest": before_digest,
        "after_digest": after_digest,
        "before": before_state,
        "after": after_state,
        "terminalized_at": "2026-08-26T00:00:00+00:00",
    }
    if receipt_patch:
        receipt.update(receipt_patch)
    state_path = request.queue_root / "runs" / f"{run_id}.json"
    _write_json(state_path, after_state)
    receipt_path = _terminalization_receipt_path(request, run_id)
    if write_receipt:
        receipt_path.parent.mkdir(parents=True)
        _write_json(receipt_path, receipt)
    return state_path, receipt_path


def _write_capacity_receipt(path: Path, *, status: str = "PASS") -> str:
    payload = {
        "schema_version": 1,
        "regression_id": "REG-PANTHEON-CAPACITY-WRITE-CYCLES-001",
        "status": status,
        "mode": "bounded-synthetic-dry-run",
        "cycles": [
            {
                "before_bytes": 0,
                "after_bytes": 4096,
                "before_file_count": 0,
                "after_file_count": 1,
                "host_free_before": 100000000000,
                "host_free_after": 99999995904,
                "rss_before": 1000,
                "rss_after": 1000,
                "swap_before": 0,
                "swap_after": 0,
                "elapsed_seconds": 0.1,
                "growth_bytes": 4096,
                "rss_available": True,
                "swap_available": True,
            },
            {
                "before_bytes": 4096,
                "after_bytes": 8192,
                "before_file_count": 1,
                "after_file_count": 2,
                "host_free_before": 99999995904,
                "host_free_after": 99999991808,
                "rss_before": 1000,
                "rss_after": 1000,
                "swap_before": 0,
                "swap_after": 0,
                "elapsed_seconds": 0.1,
                "growth_bytes": 4096,
                "rss_available": True,
                "swap_available": True,
            },
        ],
        "reclamation": {
            "bytes_before": 8192,
            "bytes_after": 4096,
            "allowlist": ["<exercise-root>/cycle-1.bin"],
        },
        "stop_loss": {
            "status": "STOPPED" if status == "PASS" else "STOP_FAILED",
            "triggered": True,
            "registered_labels": [
                "com.pantheon.agy-content-publisher",
                "com.pantheon.agy-gemini-coordinator",
                "com.pantheon.agy-gemini-new",
                "com.pantheon.agy-gemini-rewrite",
                "com.pantheon.agy-gemini-i18n-new",
                "com.pantheon.agy-gemini-i18n-rewrite",
            ],
            "outcomes": {},
            "remaining_loaded": [],
            "cross_project_deletions": [],
        },
    }
    return _write_json(path, payload)


def _runtime_fixture(tmp_path: Path) -> tuple[promotion.PromotionRequest, dict[str, str]]:
    remote = tmp_path / "origin.git"
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(source)], check=True)
    _git(source, "config", "user.email", "promotion@example.invalid")
    _git(source, "config", "user.name", "Pantheon Promotion")
    old_sha = _write_commit(source, "old", "old\n")
    _write_commit(source, "new", "new\n")
    _git(source, "remote", "add", "origin", str(remote))
    _git(source, "push", "-qu", "origin", "main")
    new_sha = _git(source, "rev-parse", "HEAD")

    actor = tmp_path / "actor"
    subprocess.run(["git", "clone", "-q", str(remote), str(actor)], check=True)
    _git(actor, "checkout", "-q", "--detach", old_sha)
    _git(actor, "remote", "set-url", "origin", str(remote))

    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    stage = tmp_path / "private-stage"
    for path in (queue / "runs", state, logs, stage):
        path.mkdir(parents=True)
    (stage / "previous.txt").write_text("previous-stage\n", encoding="utf-8")

    current_manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity=f"gate2-actor:{old_sha}:activation-only",
        runtime_digest="1" * 64,
        config_version="formal-runtime-v2-gate2",
        generation=f"g2-{old_sha[:10]}",
        actor_head=old_sha,
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "runtime-manifest.json"
    runtime.write_manifest(manifest_path, current_manifest)
    capacity_receipt_path = tmp_path / "capacity-receipt.json"
    capacity_receipt_digest = _write_capacity_receipt(capacity_receipt_path)

    request = promotion.PromotionRequest(
        source_repo=source,
        source_sha=new_sha,
        expected_origin=str(remote),
        actor_root=actor,
        expected_current_actor_sha=old_sha,
        manifest_path=manifest_path,
        expected_current_manifest_digest=current_manifest["manifest_digest"],
        private_stage_root=stage,
        expected_current_stage_digest=promotion.tree_digest(stage),
        transaction_root=tmp_path / "promotion-tx",
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        target_identity=f"gate2-actor:{new_sha}:activation-only",
        target_runtime_digest="2" * 64,
        target_config_version="formal-runtime-v2-gate2",
        target_generation=f"g2-{new_sha[:10]}",
        target_python_executable=Path(sys.executable).resolve(strict=True),
        authorization_digest=AUTHORIZATION_DIGEST,
        capacity_receipt_path=capacity_receipt_path,
        capacity_receipt_digest=capacity_receipt_digest,
        correlation_id=f"apf004-runtime-promotion-{new_sha[:10]}",
        target_uv_executable=Path(sys.executable).resolve(strict=True),
    )
    return request, {"old_sha": old_sha, "new_sha": new_sha}


def _snapshot(request: promotion.PromotionRequest) -> dict[str, object]:
    return {
        "actor_head": _git(request.actor_root, "rev-parse", "HEAD"),
        "manifest": json.loads(request.manifest_path.read_text(encoding="utf-8")),
        "stage_digest": promotion.tree_digest(request.private_stage_root),
        "barrier_exists": promotion.barrier_path(request).exists(),
    }


def _planned_digest(request: promotion.PromotionRequest) -> str:
    return str(promotion.plan_promotion(request)["plan_digest"])


def test_plan_is_deterministic_and_zero_write(tmp_path: Path) -> None:
    request, identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)

    first = promotion.plan_promotion(request)
    second = promotion.plan_promotion(request)

    assert first == second
    assert first["status"] == "READY_TO_APPLY"
    assert first["regression_id"] == REGRESSION_ID
    assert first["plan_digest"] == second["plan_digest"]
    assert first["ordered_states"] == [
        "PREPARED",
        "ACTOR_PROMOTED",
        "MANIFEST_WRITTEN",
        "STAGE_INSTALLED",
        "POSTCHECK_PASSED",
        "COMMITTED",
    ]
    assert first["target_actor_sha"] == identities["new_sha"]
    assert first["git_tag_policy"] == "DISABLED"
    assert first["plan_authority"]["git_tag_policy"] == "DISABLED"
    assert not any(
        key in first
        for key in ("tag", "tag_name", "release_tag", "control_tag")
    )
    assert [item["stage"] for item in first["write_set"]] == [
        "ACTOR_PROMOTED",
        "MANIFEST_WRITTEN",
        "STAGE_INSTALLED",
        "STAGE_INSTALLED",
    ]
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_authority_digest_ignores_runtime_locator_paths(tmp_path: Path) -> None:
    request, identities = _runtime_fixture(tmp_path)
    alt_source = tmp_path / "alternate" / "source"
    subprocess.run(
        ["git", "clone", "-q", request.expected_origin, str(alt_source)],
        check=True,
    )
    _git(alt_source, "checkout", "-q", "--detach", identities["new_sha"])
    _git(alt_source, "remote", "set-url", "origin", request.expected_origin)
    alt_capacity = tmp_path / "alternate" / "capacity" / "capacity-receipt.json"
    alt_capacity.parent.mkdir(parents=True)
    alt_capacity.write_bytes(request.capacity_receipt_path.read_bytes())
    relocated = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "source_repo": alt_source,
            "capacity_receipt_path": alt_capacity,
            "transaction_root": tmp_path / "alternate" / "promotion-tx",
        }
    )

    original = promotion.plan_promotion(request)
    replayed = promotion.plan_promotion(relocated)

    assert original["source_repo"] != replayed["source_repo"]
    assert original["capacity_receipt_path"] != replayed["capacity_receipt_path"]
    assert original["plan_authority"] == replayed["plan_authority"]
    assert original["plan_digest"] == replayed["plan_digest"]
    assert original["plan_digest"] == promotion._json_digest(original["plan_authority"])


def test_plan_authority_digest_changes_when_stable_authority_changes(
    tmp_path: Path,
) -> None:
    request, identities = _runtime_fixture(tmp_path)
    baseline = promotion.plan_promotion(request)
    old_source = tmp_path / "old-source"
    subprocess.run(
        ["git", "clone", "-q", request.expected_origin, str(old_source)],
        check=True,
    )
    _git(old_source, "checkout", "-q", "--detach", identities["old_sha"])
    _git(old_source, "remote", "set-url", "origin", request.expected_origin)
    old_source_request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "source_repo": old_source,
            "source_sha": identities["old_sha"],
            "target_identity": f"gate2-actor:{identities['old_sha']}:activation-only",
            "target_generation": f"g2-{identities['old_sha'][:10]}",
            "transaction_root": tmp_path / "old-source-tx",
        }
    )
    old_source_plan = promotion.plan_promotion(old_source_request)
    capacity_payload = json.loads(
        request.capacity_receipt_path.read_text(encoding="utf-8")
    )
    capacity_payload["authority_probe"] = "changed"
    changed_capacity = tmp_path / "changed-capacity-receipt.json"
    changed_capacity_digest = _write_json(changed_capacity, capacity_payload)
    capacity_request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "capacity_receipt_path": changed_capacity,
            "capacity_receipt_digest": changed_capacity_digest,
            "transaction_root": tmp_path / "capacity-authority-tx",
        }
    )
    capacity_plan = promotion.plan_promotion(capacity_request)
    stage_probe = request.private_stage_root / "authority-probe.txt"
    stage_probe.write_text("stage authority changed\n", encoding="utf-8")
    stage_request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "expected_current_stage_digest": promotion.tree_digest(
                request.private_stage_root
            ),
            "transaction_root": tmp_path / "stage-authority-tx",
        }
    )

    assert old_source_plan["plan_digest"] != baseline["plan_digest"]
    assert promotion.plan_promotion(stage_request)["plan_digest"] != baseline[
        "plan_digest"
    ]
    assert capacity_plan["plan_digest"] != baseline["plan_digest"]


def test_apply_revalidates_source_locator_when_plan_digest_is_stable(
    tmp_path: Path,
) -> None:
    request, identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    plan = promotion.plan_promotion(request)
    wrong_source = tmp_path / "wrong-source"
    subprocess.run(
        ["git", "clone", "-q", request.expected_origin, str(wrong_source)],
        check=True,
    )
    _git(wrong_source, "checkout", "-q", "--detach", identities["old_sha"])
    _git(wrong_source, "remote", "set-url", "origin", request.expected_origin)
    wrong_locator = promotion.PromotionRequest(
        **{**request.__dict__, "source_repo": wrong_source}
    )

    with pytest.raises(promotion.PromotionError, match="source SHA drift"):
        promotion.apply_promotion(
            wrong_locator,
            expected_plan_digest=plan["plan_digest"],
        )

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_apply_success_keeps_rollback_bundle_until_finalize(tmp_path: Path) -> None:
    request, identities = _runtime_fixture(tmp_path)

    applied = promotion.apply_promotion(
        request,
        expected_plan_digest=_planned_digest(request),
    )

    assert applied["status"] == "POSTCHECK_PASSED"
    assert _git(request.actor_root, "rev-parse", "HEAD") == identities["new_sha"]
    assert runtime.load_manifest(
        request.manifest_path,
        applied["target_manifest_digest"],
        expected_python_executable=request.target_python_executable,
    )["actor_head"] == identities["new_sha"]
    assert promotion.barrier_path(request).exists()
    assert promotion.rollback_bundle_path(request).exists()

    finalized = promotion.finalize_promotion(
        request,
        expected_plan_digest=applied["plan_digest"],
    )

    assert finalized["status"] == "COMMITTED"
    assert not promotion.rollback_bundle_path(request).exists()
    status = promotion.status_promotion(request)
    assert status["state"] == "COMMITTED"
    assert status["audit_receipt_exists"] is True


def test_apply_preserves_exact_active_run_queue(tmp_path: Path) -> None:
    request, identities = _runtime_fixture(tmp_path)
    run_id = "apf-create-run-new-preserved"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    (run_dir / "draft.md").write_text("durable draft\n", encoding="utf-8")
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
            "identity_envelope": _identity_envelope(),
        },
    )
    (request.queue_root / "outbox").mkdir()
    _write_json(
        request.queue_root / "outbox" / "retry.json",
        {"schema_version": 1, "job_id": "fresh-retry-job"},
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before_run = promotion.tree_digest(run_dir)

    plan = promotion.plan_promotion(request)
    applied = promotion.apply_promotion(
        request,
        expected_plan_digest=plan["plan_digest"],
    )

    assert applied["status"] == "POSTCHECK_PASSED"
    assert plan["preserved_run_ids"] == [run_id]
    assert plan["postchecks"][3] == "queue_preserved"
    assert plan["queue_identity_snapshot"]["preserved_runs"] == [
        {
            "path": "state.json",
            "run_id": run_id,
            "run_dir": str(run_dir),
            "run_tree_digest": before_run,
            "status": "active",
        }
    ]
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert promotion.tree_digest(run_dir) == before_run
    assert _git(request.actor_root, "rev-parse", "HEAD") == identities["new_sha"]


def test_plan_rejects_dangling_preserved_run_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "dangling-active-run"
    (request.queue_root / "gsc-copy").mkdir()
    missing_run_dir = request.queue_root / "gsc-copy" / run_id
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(missing_run_dir),
            "status": "active",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="run directory is missing"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_preserved_run_outside_durable_root_before_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "actor-local-active-run"
    (request.queue_root / "gsc-copy").mkdir()
    run_dir = tmp_path / "actor-local-gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="outside durable root"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_actor_local_queue_root_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    actor_local_queue = request.actor_root / ".work" / "formal-queue"
    (request.actor_root / ".git" / "info" / "exclude").write_text(
        ".work/\n",
        encoding="utf-8",
    )
    actor_local_queue.parent.mkdir(parents=True)
    request.queue_root.replace(actor_local_queue)
    run_id = "actor-local-active-run"
    run_dir = actor_local_queue / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "create",
            "articles": [{"target": {"id": "V2-MBTI-INTJ-WORK"}}],
        },
    )
    _write_json(
        actor_local_queue / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
        },
    )
    current = json.loads(request.manifest_path.read_text(encoding="utf-8"))
    manifest = runtime.build_manifest(
        actor_root=request.actor_root,
        queue_root=actor_local_queue,
        publisher_state_root=request.publisher_state_root,
        log_root=request.log_root,
        identity=str(current["identity"]),
        runtime_digest=str(current["runtime_digest"]),
        config_version=str(current["config_version"]),
        generation=str(current["generation"]),
        actor_head=str(current["actor_head"]),
        python_executable=Path(str(current["python_executable"])),
        uv_executable=request.target_uv_executable,
    )
    runtime.write_manifest(request.manifest_path, manifest)
    request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "queue_root": actor_local_queue,
            "expected_current_manifest_digest": manifest["manifest_digest"],
            "preserved_run_ids": (run_id,),
        }
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="actor-local"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_preserved_run_brief_identity_mismatch_before_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "registered-active-run"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        {"schema_version": 1, "run_id": "drifted-active-run"},
    )
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="brief identity mismatch"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_preserved_article_envelope_drift_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "registered-article-drift"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "mode": "create",
            "articles": [{"target": {"id": "V2-MBTI-ENFP-LOVE"}}],
        },
    )
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
            "identity_envelope": _identity_envelope(["V2-MBTI-INTJ-WORK"]),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="brief identity mismatch"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_missing_identity_envelope_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-missing-envelope"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="identity envelope"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_reconstructs_failed_legacy_identity_from_queue_owned_brief(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-failed-translation-run"
    run_dir = request.queue_root / "translation-runs" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(
            run_id,
            mode="translate_existing",
            lane="i18n-new",
            article_ids=["SOURCE-ARTICLE-001"],
        ),
    )
    _write_json(
        request.queue_root / "runs" / "failed-legacy.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "failed",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before = _snapshot(request)

    plan = promotion.plan_promotion(request)

    classification = plan["queue_identity_snapshot"]["preservation_classification"]
    assert plan["status"] == "READY_TO_APPLY"
    assert classification[run_id]["mode"] == "translate_existing"
    assert classification[run_id]["lane"] == "i18n-new"
    assert classification[run_id]["article_ids"] == ["SOURCE-ARTICLE-001"]
    assert classification[run_id]["identity_source"] == "terminal_brief_reconstruction"
    assert classification[run_id]["durable_root"] == str(
        request.queue_root / "translation-runs"
    )
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_keeps_active_legacy_missing_envelope_failed_closed(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-active-translation-run"
    run_dir = request.queue_root / "translation-runs" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(
            run_id,
            mode="translate_existing",
            lane="i18n-new",
            article_ids=["SOURCE-ARTICLE-001"],
        ),
    )
    _write_json(
        request.queue_root / "runs" / "active-legacy.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "active",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="identity envelope"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_accepts_legacy_translation_brief_missing_lane_with_matching_state_lane(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "auto-i18n-ja-4a9da72316d5d368eeb5"
    run_dir = request.queue_root / "translation-runs" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(
            run_id,
            mode="translate_existing",
            article_ids=["ASTRO-BASE-01"],
        ),
    )
    _write_json(
        request.queue_root / "runs" / "legacy-translation.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "failed",
            "lane": "i18n-rewrite",
            "identity_envelope": _identity_envelope(
                ["ASTRO-BASE-01"],
                mode="translate_existing",
                lane="i18n-rewrite",
            ),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before = _snapshot(request)

    plan = promotion.plan_promotion(request)

    classification = plan["queue_identity_snapshot"]["preservation_classification"]
    assert plan["status"] == "READY_TO_APPLY"
    assert classification[run_id]["mode"] == "translate_existing"
    assert classification[run_id]["lane"] == "i18n-rewrite"
    assert classification[run_id]["article_ids"] == ["ASTRO-BASE-01"]
    assert classification[run_id]["identity_source"] == "current_identity_envelope"
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


@pytest.mark.parametrize("state_lane", [None, "i18n-new"])
def test_plan_rejects_legacy_translation_brief_missing_lane_without_matching_state_lane(
    tmp_path: Path,
    state_lane: str | None,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "auto-i18n-ja-4a9da72316d5d368eeb5"
    run_dir = request.queue_root / "translation-runs" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(
            run_id,
            mode="translate_existing",
            article_ids=["ASTRO-BASE-01"],
        ),
    )
    state: dict[str, object] = {
        "schema_version": 1,
        "run_id": run_id,
        "run_dir": str(run_dir),
        "status": "failed",
        "identity_envelope": _identity_envelope(
            ["ASTRO-BASE-01"],
            mode="translate_existing",
            lane="i18n-rewrite",
        ),
    }
    if state_lane is not None:
        state["lane"] = state_lane
    _write_json(request.queue_root / "runs" / "legacy-translation.json", state)
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="brief identity mismatch"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_preserves_exact_complete_run_queue(tmp_path: Path) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "completed-reviewer-run"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    _write_json(
        request.queue_root / "runs" / "completed.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "complete",
            "identity_envelope": _identity_envelope(),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )

    plan = promotion.plan_promotion(request)

    assert plan["status"] == "READY_TO_APPLY"
    assert plan["preserved_run_ids"] == [run_id]


def test_plan_preserves_137_production_shaped_translation_runs_without_source_diff(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_ids = [f"auto-i18n-en-preserved-{index:03d}-replacement-01" for index in range(137)]
    for index, run_id in enumerate(run_ids):
        article_id = f"ASTRO-BASE-{index:03d}"
        run_dir = request.queue_root / "translation-runs" / run_id
        run_dir.mkdir(parents=True)
        _write_json(
            run_dir / "brief.json",
            _preserved_brief(
                run_id,
                mode="translate_existing",
                lane="i18n-rewrite",
                article_ids=[article_id],
            ),
        )
        _write_json(run_dir / "candidate.json", {"run_id": run_id, "status": "complete"})
        _write_json(run_dir / "review.json", {"run_id": run_id, "status": "complete"})
        _write_preserved_state(
            request,
            f"{index:03d}.json",
            run_id=run_id,
            run_dir=run_dir,
            status="complete",
            identity_envelope=_identity_envelope([article_id], mode="translate_existing", lane="i18n-rewrite"),
        )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": tuple(run_ids)}
    )
    before_queue = promotion.tree_digest(request.queue_root)

    plan = promotion.plan_promotion(request)

    assert plan["status"] == "READY_TO_APPLY"
    assert len(plan["preserved_run_ids"]) == 137
    assert len(plan["queue_identity_snapshot"]["preserved_runs"]) == 137
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert _git(request.source_repo, "diff", "--stat") == ""


def test_plan_allows_ledger_terminal_history_without_execution_schema(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)

    active_id = "active-operational-run"
    active_dir = request.queue_root / "gsc-copy" / active_id
    active_dir.mkdir(parents=True)
    _write_json(active_dir / "brief.json", _preserved_brief(active_id))
    _write_preserved_state(
        request,
        "a-active.json",
        run_id=active_id,
        run_dir=active_dir,
        status="active",
        identity_envelope=_identity_envelope(),
    )

    published_id = "legacy-published-history"
    published_dir = request.queue_root / "gsc-copy" / published_id
    published_dir.mkdir(parents=True)
    _write_json(
        published_dir / "brief.json",
        _preserved_brief(published_id, article_ids=["PUBLISHED-HISTORY-001"]),
    )
    _write_json(
        request.queue_root / "runs" / "b-published.json",
        {
            "schema_version": 1,
            "run_id": published_id,
            "run_dir": str(published_dir),
            "status": "complete",
        },
    )

    superseded_id = "legacy-superseded-history"
    superseded_dir = request.queue_root.parent / "gsc-copy" / superseded_id
    superseded_dir.mkdir(parents=True)
    _write_json(
        superseded_dir / "brief.json",
        _preserved_brief(superseded_id, article_ids=["SUPERSEDED-HISTORY-001"]),
    )
    _write_json(
        request.queue_root / "runs" / "c-superseded.json",
        {
            "schema_version": 1,
            "run_id": superseded_id,
            "run_dir": str(superseded_dir),
            "status": "complete",
        },
    )

    released_id = "legacy-released-history"
    released_dir = request.queue_root.parent / "gsc-copy" / released_id
    released_dir.mkdir(parents=True)
    _write_json(
        released_dir / "brief.json",
        _preserved_brief(
            released_id,
            mode="rewrite_existing_body",
            article_ids=["RELEASED-HISTORY-001"],
        ),
    )
    _write_json(
        request.queue_root / "runs" / "d-released.json",
        {
            "schema_version": 1,
            "run_id": released_id,
            "run_dir": str(released_dir),
            "status": "complete",
        },
    )

    translation_id = "legacy-translation-history"
    translation_dir = request.queue_root / "translation-runs" / translation_id
    translation_dir.mkdir(parents=True)
    _write_json(
        translation_dir / "brief.json",
        _preserved_brief(
            translation_id,
            mode="translate_existing",
            lane="i18n-new",
            article_ids=["TRANSLATED-SOURCE-001"],
        ),
    )
    _write_json(
        request.queue_root / "runs" / "e-translation.json",
        {
            "schema_version": 1,
            "run_id": translation_id,
            "run_dir": str(translation_dir),
            "status": "complete",
        },
    )

    _write_json(
        request.publisher_state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [
                {
                    "run_id": published_id,
                    "article_ids": ["PUBLISHED-HISTORY-001"],
                    "published_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "rewrite_released_runs": [
                {
                    "run_id": released_id,
                    "article_ids": ["RELEASED-HISTORY-001"],
                    "published_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "superseded_runs": [
                {
                    "run_id": superseded_id,
                    "article_ids": ["SUPERSEDED-HISTORY-001"],
                    "recorded_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "translation_published_runs": [
                {
                    "run_id": translation_id,
                    "article_id": "TRANSLATED-SOURCE-001",
                    "published_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "quarantined_runs": [],
            "translation_deferred_runs": [],
        },
    )
    request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "preserved_run_ids": tuple(
                sorted(
                    [
                        active_id,
                        published_id,
                        released_id,
                        superseded_id,
                        translation_id,
                    ]
                )
            ),
        }
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before_ledger = promotion.file_sha256(request.publisher_state_root / "ledger.json")

    plan = promotion.plan_promotion(request)

    classification = plan["queue_identity_snapshot"]["preservation_classification"]
    assert plan["status"] == "READY_TO_APPLY"
    assert classification[published_id]["lifecycle"] == "published"
    assert classification[superseded_id]["lifecycle"] == "superseded_create"
    assert classification[released_id]["lifecycle"] == "released"
    assert classification[translation_id]["lifecycle"] == "published_translation"
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert promotion.file_sha256(request.publisher_state_root / "ledger.json") == before_ledger
    assert not request.transaction_root.exists()


def _write_complete_translation_history(
    request: promotion.PromotionRequest,
    *,
    run_id: str = "legacy-translation-history",
    article_id: str = "TRANSLATED-SOURCE-001",
    ledger_entry: dict[str, object] | None = None,
) -> None:
    run_dir = request.queue_root / "translation-runs" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(run_id, mode="translate_existing", lane="i18n-new", article_ids=[article_id]),
    )
    _write_json(
        request.queue_root / "runs" / f"{run_id}.json",
        {"schema_version": 1, "run_id": run_id, "run_dir": str(run_dir), "status": "complete"},
    )
    _write_json(
        request.publisher_state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [],
            "rewrite_released_runs": [],
            "superseded_runs": [],
            "translation_published_runs": [ledger_entry or {"run_id": run_id, "article_id": article_id}],
            "quarantined_runs": [],
            "translation_deferred_runs": [],
        },
    )


def test_plan_accepts_v0374_singular_translation_published_ledger_without_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "gemini-i18n-ja-fresh-v0374"
    article_id = "V2-MBTI-INTJ-WORK"
    _write_complete_translation_history(
        request,
        run_id=run_id,
        article_id=article_id,
        ledger_entry={
            "run_id": run_id,
            "locale": "ja",
            "article_id": article_id,
            "version": "0.3.374",
            "commit_sha": "5" * 40,
            "published_at": "2026-08-29T00:00:00+00:00",
            "staging_receipt_sha256": "6" * 64,
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)
    before_queue = promotion.tree_digest(request.queue_root)
    before_ledger = promotion.file_sha256(request.publisher_state_root / "ledger.json")

    first = promotion.plan_promotion(request)
    second = promotion.plan_promotion(request)

    classification = first["queue_identity_snapshot"]["preservation_classification"]
    assert first == second
    assert first["status"] == "READY_TO_APPLY"
    assert classification[run_id]["identity_source"] == "publisher_ledger"
    assert classification[run_id]["lifecycle"] == "published_translation"
    assert classification[run_id]["article_ids"] == [article_id]
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert promotion.file_sha256(request.publisher_state_root / "ledger.json") == before_ledger
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_allows_terminalized_dangling_active_history_without_execution_schema(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-terminalized-dangling-active"
    missing_run_dir = tmp_path / "retired-runtime" / "gsc-copy" / run_id
    _state_path, receipt_path = _write_dangling_active_terminalization(
        request,
        run_id=run_id,
        run_dir=missing_run_dir,
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before_receipt = promotion.file_sha256(receipt_path)

    plan = promotion.plan_promotion(request)

    classification = plan["queue_identity_snapshot"]["preservation_classification"]
    assert plan["status"] == "READY_TO_APPLY"
    assert classification[run_id]["lifecycle"] == "terminal_abandoned"
    assert classification[run_id]["mode"] == "terminal_abandoned"
    assert classification[run_id]["run_dir_exists"] is False
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert promotion.file_sha256(receipt_path) == before_receipt
    assert not request.transaction_root.exists()


@pytest.mark.parametrize(
    ("fixture_patch", "message"),
    [
        ({"write_receipt": False}, "terminalization receipt is missing"),
        (
            {"receipt_patch": {"run_id": "other-terminalized-run"}},
            "terminalization receipt identity mismatch",
        ),
        (
            {"receipt_patch": {"run_dir": "/tmp/other-missing-run"}},
            "terminalization receipt identity mismatch",
        ),
        (
            {"receipt_patch": {"before_digest": "b" * 64}},
            "terminalization receipt identity mismatch",
        ),
        (
            {"receipt_patch": {"after_digest": "c" * 64}},
            "terminalization receipt identity mismatch",
        ),
        (
            {
                "state_patch": {
                    "dangling_active_terminalization": {
                        "receipt": "../escape.json",
                        "reason": "UNRECOVERABLE_RUN_DIR_MISSING",
                        "before_digest": "d" * 64,
                    }
                }
            },
            "terminalization receipt identity mismatch",
        ),
    ],
)
def test_plan_rejects_invalid_terminalization_receipt_before_runtime_mutation(
    tmp_path: Path,
    fixture_patch: dict[str, object],
    message: str,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-terminalized-dangling-active"
    missing_run_dir = tmp_path / "retired-runtime" / "gsc-copy" / run_id
    _write_dangling_active_terminalization(
        request,
        run_id=run_id,
        run_dir=missing_run_dir,
        **fixture_patch,
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match=message):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_symlinked_terminalization_receipt_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-terminalized-dangling-active"
    missing_run_dir = tmp_path / "retired-runtime" / "gsc-copy" / run_id
    _state_path, receipt_path = _write_dangling_active_terminalization(
        request,
        run_id=run_id,
        run_dir=missing_run_dir,
    )
    receipt_payload = receipt_path.read_text(encoding="utf-8")
    receipt_path.unlink()
    target = tmp_path / "receipt-target.json"
    target.write_text(receipt_payload, encoding="utf-8")
    receipt_path.symlink_to(target)
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="terminalization receipt is invalid"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_symlinked_terminalization_receipt_parent_before_runtime_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-terminalized-dangling-active"
    missing_run_dir = tmp_path / "retired-runtime" / "gsc-copy" / run_id
    _state_path, receipt_path = _write_dangling_active_terminalization(
        request,
        run_id=run_id,
        run_dir=missing_run_dir,
    )
    receipt_payload = receipt_path.read_text(encoding="utf-8")
    receipt_dir = receipt_path.parent
    receipt_path.unlink()
    receipt_dir.rmdir()
    external_dir = tmp_path / "external-terminalizations"
    external_dir.mkdir()
    (external_dir / f"{run_id}.json").write_text(receipt_payload, encoding="utf-8")
    receipt_dir.symlink_to(external_dir, target_is_directory=True)
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)
    receipt_reads: list[Path] = []
    original_read_json_file = promotion._read_json_file

    def tracking_read_json_file(path: Path, label: str) -> dict[str, Any]:
        if path == receipt_path:
            receipt_reads.append(path)
        return original_read_json_file(path, label)

    monkeypatch.setattr(promotion, "_read_json_file", tracking_read_json_file)

    with pytest.raises(promotion.PromotionError, match="terminalization receipt is invalid"):
        promotion.plan_promotion(request)

    assert receipt_reads == []
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_rejects_unpublished_complete_candidate_without_identity_envelope(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "complete-unpublished-candidate"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    _write_json(
        request.queue_root / "runs" / "candidate.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "status": "complete",
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="identity envelope"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_classifies_preserved_lifecycle_contract_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)

    translation_id = "a-durable-translation-run"
    translation_dir = request.queue_root / "translation-runs" / translation_id
    translation_dir.mkdir(parents=True)
    _write_json(
        translation_dir / "brief.json",
        _preserved_brief(
            translation_id,
            mode="translate_existing",
            lane="i18n-new",
            article_ids=["V2-SOURCE-001"],
        ),
    )
    _write_preserved_state(
        request,
        "a-translation.json",
        run_id=translation_id,
        run_dir=translation_dir,
        status="complete",
        identity_envelope=_identity_envelope(
            ["V2-SOURCE-001"],
            mode="translate_existing",
            lane="i18n-new",
        ),
    )

    tombstone_id = "b-terminal-failed-tombstone"
    missing_tombstone_dir = tmp_path / "retired-runtime" / "gsc-copy" / tombstone_id
    _write_preserved_state(
        request,
        "b-tombstone.json",
        run_id=tombstone_id,
        run_dir=missing_tombstone_dir,
        status="failed",
        identity_envelope=_identity_envelope(["FAILED-001"]),
    )

    superseded_id = "c-superseded-create"
    superseded_dir = request.queue_root.parent / "gsc-copy" / superseded_id
    superseded_dir.mkdir(parents=True)
    _write_json(
        superseded_dir / "brief.json",
        _preserved_brief(superseded_id, article_ids=["SUPERSEDED-001"]),
    )
    _write_preserved_state(
        request,
        "c-superseded.json",
        run_id=superseded_id,
        run_dir=superseded_dir,
        status="complete",
        identity_envelope=_identity_envelope(["SUPERSEDED-001"]),
    )

    published_id = "d-published-create"
    published_dir = request.queue_root / "gsc-copy" / published_id
    published_dir.mkdir(parents=True)
    _write_json(
        published_dir / "brief.json",
        _preserved_brief(published_id, article_ids=["PUBLISHED-001"]),
    )
    _write_preserved_state(
        request,
        "d-published.json",
        run_id=published_id,
        run_dir=published_dir,
        status="complete",
        identity_envelope=_identity_envelope(["PUBLISHED-001"]),
    )

    released_id = "e-released-rewrite"
    released_dir = request.queue_root.parent / "gsc-copy" / released_id
    released_dir.mkdir(parents=True)
    _write_json(
        released_dir / "brief.json",
        _preserved_brief(
            released_id,
            mode="rewrite_existing_body",
            lane="rewrite",
            article_ids=["ASTRO-BASE-01"],
        ),
    )
    _write_preserved_state(
        request,
        "e-released.json",
        run_id=released_id,
        run_dir=released_dir,
        status="complete",
        identity_envelope=_identity_envelope(
            ["ASTRO-BASE-01"],
            mode="rewrite_existing_body",
            lane="rewrite",
        ),
    )
    _write_json(
        request.publisher_state_root / "ledger.json",
        {
            "schema_version": 1,
            "published_runs": [
                {
                    "run_id": published_id,
                    "article_ids": ["PUBLISHED-001"],
                    "published_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "rewrite_released_runs": [
                {
                    "run_id": released_id,
                    "article_ids": ["ASTRO-BASE-01"],
                    "published_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "superseded_runs": [
                {
                    "run_id": superseded_id,
                    "article_ids": ["SUPERSEDED-001"],
                    "recorded_at": "2026-08-26T00:00:00+00:00",
                }
            ],
            "translation_published_runs": [],
            "quarantined_runs": [],
            "translation_deferred_runs": [],
        },
    )
    request = promotion.PromotionRequest(
        **{
            **request.__dict__,
            "preserved_run_ids": tuple(
                sorted(
                    [
                        translation_id,
                        tombstone_id,
                        superseded_id,
                        published_id,
                        released_id,
                    ]
                )
            ),
        }
    )
    before = _snapshot(request)

    plan = promotion.plan_promotion(request)

    classification = plan["queue_identity_snapshot"]["preservation_classification"]
    assert classification[translation_id]["lifecycle"] == "durable_translation"
    assert classification[translation_id]["durable_root"] == str(request.queue_root / "translation-runs")
    assert classification[tombstone_id]["lifecycle"] == "terminal_failed_tombstone"
    assert classification[tombstone_id]["run_dir_exists"] is False
    assert classification[superseded_id]["lifecycle"] == "superseded_create"
    assert classification[superseded_id]["mode"] == "create"
    assert classification[published_id]["lifecycle"] == "published"
    assert classification[released_id]["lifecycle"] == "released"
    assert all(item["operational_selection"] is False for item in classification.values())
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


@pytest.mark.parametrize(
    ("ledger_patch", "message"),
    [
        (
            {"published_runs": [{"run_id": "published-create", "article_ids": "PUBLISHED-001"}]},
            "publisher ledger identity mismatch",
        ),
        (
            {
                "published_runs": [{"run_id": "published-create", "article_ids": ["PUBLISHED-001"]}],
                "superseded_runs": [{"run_id": "published-create", "article_ids": ["PUBLISHED-001"]}],
            },
            "publisher ledger lifecycle conflict",
        ),
        (
            {"superseded_runs": [{"run_id": "published-create", "article_ids": ["OTHER-001"]}]},
            "publisher ledger identity mismatch",
        ),
        (
            {"published_runs": [{"run_id": "published-create", "article_ids": ["PUBLISHED-001", "PUBLISHED-001"]}]},
            "publisher ledger identity mismatch",
        ),
    ],
)
def test_plan_rejects_invalid_lifecycle_ledger_before_runtime_mutation(
    tmp_path: Path,
    ledger_patch: dict[str, object],
    message: str,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "published-create"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief(run_id, article_ids=["PUBLISHED-001"]),
    )
    _write_preserved_state(
        request,
        "published.json",
        run_id=run_id,
        run_dir=run_dir,
        status="complete",
        identity_envelope=_identity_envelope(["PUBLISHED-001"]),
    )
    ledger = {
        "schema_version": 1,
        "published_runs": [],
        "rewrite_released_runs": [],
        "translation_published_runs": [],
        "superseded_runs": [],
        "quarantined_runs": [],
        "translation_deferred_runs": [],
    }
    ledger.update(ledger_patch)
    _write_json(request.publisher_state_root / "ledger.json", ledger)
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match=message):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


@pytest.mark.parametrize(
    "translation_entry",
    [
        {"run_id": "legacy-translation-history", "article_ids": ["TRANSLATED-SOURCE-001"]},
        {
            "run_id": "legacy-translation-history",
            "article_id": "TRANSLATED-SOURCE-001",
            "article_ids": ["TRANSLATED-SOURCE-001"],
        },
        {"run_id": "legacy-translation-history", "article_id": ["TRANSLATED-SOURCE-001"]},
        {"run_id": "legacy-translation-history"},
        {"run_id": "legacy-translation-history", "article_id": "OTHER-SOURCE-001"},
    ],
)
def test_plan_rejects_malformed_translation_lifecycle_ledger_before_runtime_mutation(
    tmp_path: Path,
    translation_entry: dict[str, object],
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "legacy-translation-history"
    _write_complete_translation_history(request, run_id=run_id, ledger_entry=translation_entry)
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="publisher ledger identity mismatch"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_plan_preserves_exact_failed_run_and_gsc_copy_queue(tmp_path: Path) -> None:
    request, identities = _runtime_fixture(tmp_path)
    run_id = "failed-reviewer-run"
    gsc_copy_run = request.queue_root / "gsc-copy" / run_id
    gsc_copy_run.mkdir(parents=True)
    _write_json(
        gsc_copy_run / "brief.json",
        _preserved_brief(run_id),
    )
    _write_json(
        gsc_copy_run / "candidate.json",
        {"schema_version": 1, "run_id": run_id, "status": "needs-review"},
    )
    (gsc_copy_run / "review.md").write_text("review stays private\n", encoding="utf-8")
    _write_json(
        request.queue_root / "runs" / "failed.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(gsc_copy_run),
            "status": "failed",
            "identity_envelope": _identity_envelope(),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)

    first = promotion.plan_promotion(request)
    second = promotion.plan_promotion(request)
    applied = promotion.apply_promotion(
        request,
        expected_plan_digest=first["plan_digest"],
    )

    assert first == second
    assert first["status"] == "READY_TO_APPLY"
    assert first["preserved_run_ids"] == [run_id]
    assert first["queue_identity_snapshot"]["preserved_runs"] == [
        {
            "path": "failed.json",
            "run_id": run_id,
            "run_dir": str(gsc_copy_run),
            "run_tree_digest": promotion.tree_digest(gsc_copy_run),
            "status": "failed",
        }
    ]
    assert {
        entry["path"]
        for entry in first["queue_identity_snapshot"]["gsc_copy"]
        if entry["type"] == "file"
    } == {
        f"{run_id}/brief.json",
        f"{run_id}/candidate.json",
        f"{run_id}/review.md",
    }
    assert applied["status"] == "POSTCHECK_PASSED"
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert _git(request.actor_root, "rev-parse", "HEAD") == identities["new_sha"]


def test_plan_accepts_gsc_copy_json_array_without_rewriting_bytes(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "failed-reviewer-run"
    gsc_copy_run = request.queue_root / "gsc-copy" / run_id
    review_dir = gsc_copy_run / "editorial-review"
    review_dir.mkdir(parents=True)
    _write_json(
        gsc_copy_run / "brief.json",
        _preserved_brief(run_id),
    )
    findings_path = review_dir / "deterministic-findings.json"
    findings_path.write_text("[]\n", encoding="utf-8")
    _write_json(
        request.queue_root / "runs" / "failed.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(gsc_copy_run),
            "status": "failed",
            "identity_envelope": _identity_envelope(),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    before_queue = promotion.tree_digest(request.queue_root)
    before = _snapshot(request)
    before_findings = findings_path.read_bytes()

    plan = promotion.plan_promotion(request)

    assert plan["status"] == "READY_TO_APPLY"
    assert {
        entry["path"]
        for entry in plan["queue_identity_snapshot"]["gsc_copy"]
        if entry["type"] == "file"
    } == {
        f"{run_id}/brief.json",
        f"{run_id}/editorial-review/deterministic-findings.json",
    }
    assert findings_path.read_bytes() == before_findings
    assert promotion.tree_digest(request.queue_root) == before_queue
    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_preserved_failed_run_requires_identity_snapshot(tmp_path: Path) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    (request.queue_root / "gsc-copy").mkdir()
    _write_json(
        request.queue_root / "runs" / "failed.json",
        {"schema_version": 1, "status": "failed"},
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": ("failed-reviewer-run",)}
    )

    with pytest.raises(promotion.PromotionError, match="not preservable"):
        promotion.plan_promotion(request)


def test_preserved_run_contract_rejects_unexpected_run(tmp_path: Path) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_dir = request.queue_root / "gsc-copy" / "unexpected-run"
    run_dir.mkdir(parents=True)
    _write_json(
        run_dir / "brief.json",
        _preserved_brief("unexpected-run"),
    )
    _write_json(
        request.queue_root / "runs" / "state.json",
        {
            "schema_version": 1,
            "run_id": "unexpected-run",
            "run_dir": str(run_dir),
            "status": "active",
            "identity_envelope": _identity_envelope(),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": ("expected-run",)}
    )

    with pytest.raises(promotion.PromotionError, match="identity mismatch"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()


def test_preserved_run_contract_rejects_duplicate_identity(tmp_path: Path) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    run_id = "preserved-run"
    run_dir = request.queue_root / "gsc-copy" / run_id
    run_dir.mkdir(parents=True)
    _write_json(run_dir / "brief.json", _preserved_brief(run_id))
    for name in ("one.json", "two.json"):
        _write_json(
            request.queue_root / "runs" / name,
            {
                "schema_version": 1,
                "run_id": run_id,
                "run_dir": str(run_dir),
                "status": "active",
                "identity_envelope": _identity_envelope(),
            },
        )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )

    with pytest.raises(promotion.PromotionError, match="duplicate identity"):
        promotion.plan_promotion(request)


def test_queue_snapshot_rejects_nested_symlink(tmp_path: Path) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    (request.queue_root / "linked-state").symlink_to(request.publisher_state_root)

    with pytest.raises(promotion.PromotionError, match="queue snapshot contains symlink"):
        promotion.plan_promotion(request)


def test_plan_rejects_gsc_copy_only_residue_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    gsc_copy = request.queue_root / "gsc-copy"
    gsc_copy.mkdir()
    (gsc_copy / "residue.json").write_text("{}", encoding="utf-8")

    with pytest.raises(promotion.PromotionError, match="queue residue"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_gsc_copy_invalid_json_fails_closed_before_runtime_mutation(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    run_id = "failed-reviewer-run"
    gsc_copy_run = request.queue_root / "gsc-copy" / run_id
    gsc_copy_run.mkdir(parents=True)
    _write_json(
        gsc_copy_run / "brief.json",
        _preserved_brief(run_id),
    )
    (gsc_copy_run / "candidate.json").write_text("{invalid", encoding="utf-8")
    _write_json(
        request.queue_root / "runs" / "failed.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(gsc_copy_run),
            "status": "failed",
            "identity_envelope": _identity_envelope(),
        },
    )
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )

    with pytest.raises(promotion.PromotionError, match="gsc-copy JSON is invalid"):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_gsc_copy_plan_apply_drift_rolls_back_without_rewriting_existing_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    run_id = "failed-reviewer-run"
    gsc_copy_run = request.queue_root / "gsc-copy" / run_id
    gsc_copy_run.mkdir(parents=True)
    _write_json(
        gsc_copy_run / "brief.json",
        _preserved_brief(run_id),
    )
    _write_json(
        gsc_copy_run / "candidate.json",
        {"schema_version": 1, "run_id": run_id, "status": "needs-review"},
    )
    _write_json(
        request.queue_root / "runs" / "failed.json",
        {
            "schema_version": 1,
            "run_id": run_id,
            "run_dir": str(gsc_copy_run),
            "status": "failed",
            "identity_envelope": _identity_envelope(),
        },
    )
    original_candidate = (gsc_copy_run / "candidate.json").read_bytes()
    request = promotion.PromotionRequest(
        **{**request.__dict__, "preserved_run_ids": (run_id,)}
    )
    plan = promotion.plan_promotion(request)
    real_install_private_stage = promotion._install_private_stage

    def drift_gsc_copy(
        promoted_request: promotion.PromotionRequest,
        manifest: dict[str, Any],
    ) -> None:
        real_install_private_stage(promoted_request, manifest)
        _write_json(
            gsc_copy_run / "drift.json",
            {"schema_version": 1, "run_id": run_id, "status": "unexpected-drift"},
        )

    monkeypatch.setattr(promotion, "_install_private_stage", drift_gsc_copy)

    with pytest.raises(promotion.PromotionError, match="ROLLBACK_COMPLETE"):
        promotion.apply_promotion(
            request,
            expected_plan_digest=plan["plan_digest"],
        )

    receipt = promotion.load_receipt(request)
    assert receipt["state"] == "ROLLED_BACK"
    assert receipt["state_before_rollback"] == "STAGE_INSTALLED"
    assert (gsc_copy_run / "candidate.json").read_bytes() == original_candidate
    assert (gsc_copy_run / "drift.json").is_file()
    assert _snapshot(request) == before


def test_queue_empty_directory_drift_rolls_back_without_rewriting_existing_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    anchor = request.queue_root / "anchor.txt"
    anchor.write_text("existing queue bytes\n", encoding="utf-8")
    original_anchor = anchor.read_bytes()
    plan = promotion.plan_promotion(request)
    real_install_private_stage = promotion._install_private_stage

    def drift_empty_queue_directory(
        promoted_request: promotion.PromotionRequest,
        manifest: dict[str, Any],
    ) -> None:
        real_install_private_stage(promoted_request, manifest)
        (promoted_request.queue_root / "outbox" / "empty-drift").mkdir(parents=True)

    monkeypatch.setattr(promotion, "_install_private_stage", drift_empty_queue_directory)

    with pytest.raises(promotion.PromotionError, match="ROLLBACK_COMPLETE"):
        promotion.apply_promotion(
            request,
            expected_plan_digest=plan["plan_digest"],
        )

    receipt = promotion.load_receipt(request)
    assert receipt["state"] == "ROLLED_BACK"
    assert receipt["state_before_rollback"] == "STAGE_INSTALLED"
    assert anchor.read_bytes() == original_anchor
    assert (request.queue_root / "outbox" / "empty-drift").is_dir()
    assert _snapshot(request) == before


def test_gsc_copy_root_existence_drift_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    plan = promotion.plan_promotion(request)
    real_install_private_stage = promotion._install_private_stage

    def drift_empty_gsc_copy_root(
        promoted_request: promotion.PromotionRequest,
        manifest: dict[str, Any],
    ) -> None:
        real_install_private_stage(promoted_request, manifest)
        (promoted_request.queue_root / "gsc-copy").mkdir()

    monkeypatch.setattr(promotion, "_install_private_stage", drift_empty_gsc_copy_root)

    with pytest.raises(promotion.PromotionError, match="ROLLBACK_COMPLETE"):
        promotion.apply_promotion(
            request,
            expected_plan_digest=plan["plan_digest"],
        )

    receipt = promotion.load_receipt(request)
    assert receipt["state"] == "ROLLED_BACK"
    assert receipt["state_before_rollback"] == "STAGE_INSTALLED"
    assert (request.queue_root / "gsc-copy").is_dir()
    assert _snapshot(request) == before


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("missing", "capacity receipt is missing"),
        ("noncanonical", "capacity receipt path must use canonical realpath"),
        ("failed", "capacity stop-loss is not PASS"),
        ("digest", "capacity receipt digest mismatch"),
    ],
)
def test_capacity_receipt_contract_fails_closed_before_runtime_mutation(
    tmp_path: Path,
    mutation: str,
    message: str,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    if mutation == "missing":
        request.capacity_receipt_path.unlink()
    elif mutation == "noncanonical":
        link = tmp_path / "capacity-receipt-link.json"
        link.symlink_to(request.capacity_receipt_path)
        request = promotion.PromotionRequest(
            **{**request.__dict__, "capacity_receipt_path": link}
        )
    elif mutation == "failed":
        digest = _write_capacity_receipt(request.capacity_receipt_path, status="NO-GO")
        request = promotion.PromotionRequest(
            **{**request.__dict__, "capacity_receipt_digest": digest}
        )
    else:
        request = promotion.PromotionRequest(
            **{**request.__dict__, "capacity_receipt_digest": "f" * 64}
        )

    with pytest.raises(promotion.PromotionError, match=message):
        promotion.plan_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


@pytest.mark.parametrize(
    ("failure", "expected_state"),
    [
        ("actor", "PREPARED"),
        ("manifest", "ACTOR_PROMOTED"),
        ("stage", "MANIFEST_WRITTEN"),
        ("postcheck", "STAGE_INSTALLED"),
    ],
)
def test_apply_failure_matrix_rolls_back_actor_manifest_and_stage(
    tmp_path: Path,
    failure: str,
    expected_state: str,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="ROLLBACK_COMPLETE"):
        promotion.apply_promotion(
            request,
            expected_plan_digest=_planned_digest(request),
            failure_injection=failure,
        )

    receipt = promotion.load_receipt(request)
    assert receipt["state_before_rollback"] == expected_state
    assert receipt["state"] == "ROLLED_BACK"
    assert _snapshot(request) == before


def test_actor_second_rename_failure_restores_actual_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第二次 rename 失敗時，即使仍為 PREPARED 也必須還原舊 actor。"""
    request, identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)
    replace = promotion.os.replace
    failed = False

    def fail_second_rename(source: Path, target: Path) -> None:
        nonlocal failed
        if source == request.transaction_root / "actor.stage" and target == request.actor_root:
            assert not request.actor_root.exists()
            failed = True
            raise OSError("injected second actor rename failure")
        replace(source, target)

    monkeypatch.setattr(promotion.os, "replace", fail_second_rename)
    with pytest.raises(promotion.PromotionError, match="injected second actor rename failure"):
        promotion.apply_promotion(request, expected_plan_digest=_planned_digest(request))

    assert failed
    assert request.actor_root.is_dir()
    assert _git(request.actor_root, "rev-parse", "HEAD") == identities["old_sha"]
    assert _snapshot(request) == before
    receipt = promotion.load_receipt(request)
    assert receipt["state_before_rollback"] == "PREPARED"
    assert receipt["state"] == "ROLLED_BACK"
    assert receipt["rollback_status"] == "ROLLBACK_COMPLETE"


def test_crash_recovery_status_and_explicit_rollback(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionCrashStop):
        promotion.apply_promotion(
            request,
            expected_plan_digest=_planned_digest(request),
            stop_after_state="ACTOR_PROMOTED",
        )

    status = promotion.status_promotion(request)
    assert status["state"] == "ACTOR_PROMOTED"
    assert status["rollback_required"] is True
    with pytest.raises(promotion.PromotionError, match="existing transaction"):
        promotion.apply_promotion(
            request,
            expected_plan_digest=status["plan_digest"],
        )

    rolled_back = promotion.rollback_promotion(
        request,
        expected_plan_digest=status["plan_digest"],
    )

    assert rolled_back["status"] == "ROLLED_BACK"
    assert _snapshot(request) == before


def test_authorization_drift_fails_finalize_and_rollback_closed(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    applied = promotion.apply_promotion(
        request,
        expected_plan_digest=_planned_digest(request),
    )
    drifted = promotion.PromotionRequest(
        **{**request.__dict__, "authorization_digest": "c" * 64}
    )

    with pytest.raises(promotion.PromotionError, match="authorization"):
        promotion.finalize_promotion(drifted, expected_plan_digest=applied["plan_digest"])
    with pytest.raises(promotion.PromotionError, match="authorization"):
        promotion.rollback_promotion(drifted, expected_plan_digest=applied["plan_digest"])


def test_apply_requires_expected_plan_digest_before_transaction(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)

    with pytest.raises(TypeError, match="expected_plan_digest"):
        promotion.apply_promotion(request)

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_apply_rejects_plan_digest_mismatch_before_transaction(
    tmp_path: Path,
) -> None:
    request, _identities = _runtime_fixture(tmp_path)
    before = _snapshot(request)

    with pytest.raises(promotion.PromotionError, match="plan digest mismatch"):
        promotion.apply_promotion(
            request,
            expected_plan_digest="0" * 64,
        )

    assert not request.transaction_root.exists()
    assert _snapshot(request) == before


def test_cli_apply_help_requires_expected_plan_digest() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_promotion",
            "apply",
            "--help",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    assert "--expected-plan-digest" in completed.stdout


def test_cli_help_exposes_public_transaction_commands() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "scripts.pantheon_content_runtime_promotion", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0
    for command in ("plan", "apply", "rollback", "finalize", "status"):
        assert command in completed.stdout


def _rollback_originals(request: promotion.PromotionRequest) -> dict[str, object]:
    """獨立檢查原件 bytes/mode 與搬移目錄 inode，不使用產品 rollback helper。"""
    roots = {"manifest": request.manifest_path, "stage": request.private_stage_root,
             "barrier": promotion.barrier_path(request), "actor": request.actor_root}
    result = {}
    for name, root in roots.items():
        if not root.exists():
            result[name] = None
            continue
        entries = {}
        for path in [root, *sorted(root.rglob("*"))] if root.is_dir() else [root]:
            entries[str(path.relative_to(root))] = (
                path.stat().st_mode & 0o7777,
                path.read_bytes() if path.is_file() else None,
            )
        result[name] = (root.stat().st_ino if root.is_dir() else None, entries)
    return result


@pytest.mark.parametrize("fault", ["mkdir", "manifest_read", "write_before", "write_partial", "stage_rename", "barrier_rename"])
def test_backup_io_failure_preserves_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """備份未完成時不得刪除原件或提升 partial backup。"""
    request, _ = _runtime_fixture(tmp_path)
    barrier = promotion.barrier_path(request)
    barrier.write_bytes(b"original-barrier\n")
    barrier.chmod(0o640)
    request.manifest_path.chmod(0o640)
    plan = _planned_digest(request)
    before = _rollback_originals(request)
    mkdir, read, write, replace = Path.mkdir, Path.read_bytes, Path.write_bytes, promotion.os.replace
    injected = False

    def fail() -> None:
        nonlocal injected
        injected = True
        raise OSError("backup-io-" + fault)

    def faulty_mkdir(path, *args, **kwargs):
        if not injected and fault == "mkdir" and path == promotion.rollback_bundle_path(request):
            fail()
        return mkdir(path, *args, **kwargs)

    def faulty_read(path):
        if not injected and fault == "manifest_read" and path == request.manifest_path and promotion.rollback_bundle_path(request).exists():
            fail()
        return read(path)

    def faulty_write(path, body):
        if not injected and path == promotion._manifest_backup_path(request) and fault.startswith("write_"):
            if fault == "write_partial":
                write(path, body[:7])
            fail()
        return write(path, body)

    def faulty_replace(source, target):
        if not injected and ((fault == "stage_rename" and source == request.private_stage_root)
                             or (fault == "barrier_rename" and source == barrier)):
            fail()
        return replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", faulty_mkdir)
        patch.setattr(Path, "read_bytes", faulty_read)
        patch.setattr(Path, "write_bytes", faulty_write)
        patch.setattr(promotion.os, "replace", faulty_replace)
        with pytest.raises(promotion.PromotionError, match="backup-io-"):
            promotion.apply_promotion(request, expected_plan_digest=plan)
    assert injected
    assert _rollback_originals(request) == before
    receipt = promotion.load_receipt(request)
    assert receipt["rollback_status"] == "ROLLBACK_COMPLETE"


@pytest.mark.parametrize("moved", ["stage", "barrier", "actor"])
def test_crash_after_backup_rename_before_receipt_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moved: str,
) -> None:
    """真 rename 已完成但 coarse state 尚未落盤，explicit rollback 仍須認出原件。"""
    request, _ = _runtime_fixture(tmp_path)
    promotion.barrier_path(request).write_bytes(b"old-barrier")
    plan = _planned_digest(request)
    before = _rollback_originals(request)
    target = {"stage": promotion._stage_backup_path(request),
              "barrier": promotion._barrier_backup_path(request),
              "actor": promotion._actor_backup_path(request)}[moved]
    replace = promotion.os.replace

    def crash_after_move(source, destination):
        replace(source, destination)
        if destination == target:
            raise promotion.PromotionCrashStop("after real backup rename")

    with monkeypatch.context() as patch:
        patch.setattr(promotion.os, "replace", crash_after_move)
        with pytest.raises(promotion.PromotionCrashStop):
            promotion.apply_promotion(request, expected_plan_digest=plan)
    assert promotion.load_receipt(request)["state"] == "PREPARED"
    assert promotion.status_promotion(request)["rollback_required"] is True
    promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert _rollback_originals(request) == before


def test_rollback_failure_retains_promotion_error_and_restore_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _runtime_fixture(tmp_path)
    plan = _planned_digest(request)

    def broken_restore(_request):
        raise OSError("restore-io-failed")

    with monkeypatch.context() as patch:
        patch.setattr(promotion, "_restore_manifest", broken_restore)
        with pytest.raises(promotion.PromotionError) as caught:
            promotion.apply_promotion(request, expected_plan_digest=plan, failure_injection="stage")
    assert "injected stage failure" in str(caught.value)
    assert "restore-io-failed" in str(caught.value)
    assert "ROLLBACK_COMPLETE" not in str(caught.value)
    assert "injected stage failure" in str(caught.value.__cause__)
    receipt = promotion.load_receipt(request)
    assert receipt["state"] != "ROLLED_BACK"
    assert receipt["rollback_status"] == "ROLLBACK_FAILED"
    assert "injected stage failure" in receipt["error"]
    assert "restore-io-failed" in receipt["rollback_error"]
    promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert promotion.load_receipt(request)["rollback_status"] == "ROLLBACK_COMPLETE"


@pytest.mark.parametrize("point", ["manifest", "stage", "barrier"])
@pytest.mark.parametrize("crash", [False, True])
def test_partial_runtime_write_recovers_before_state_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, crash: bool,
) -> None:
    """原函式真正寫入後立即故障；持久化 intent 必須足以安全恢復。"""
    request, _ = _runtime_fixture(tmp_path)
    promotion.barrier_path(request).write_bytes(b"original-barrier")
    plan = _planned_digest(request)
    before = _rollback_originals(request)
    owner, name = {
        "manifest": (promotion, "_write_runtime_manifest"),
        "stage": (runtime, "write_readiness_ack"),
        "barrier": (runtime, "activate_barrier"),
    }[point]
    original = getattr(owner, name)
    fired = False

    def write_then_fail(*args, **kwargs):
        nonlocal fired
        original(*args, **kwargs)
        fired = True
        if crash:
            raise promotion.PromotionCrashStop("after partial runtime write")
        raise OSError("after partial runtime write")

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, write_then_fail)
        with pytest.raises(promotion.PromotionCrashStop if crash else promotion.PromotionError):
            promotion.apply_promotion(request, expected_plan_digest=plan)
    assert fired
    if crash:
        promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert _rollback_originals(request) == before
    assert promotion.load_receipt(request)["rollback_status"] == "ROLLBACK_COMPLETE"


@pytest.mark.parametrize("damage", ["missing", "json", "record", "digest", "path", "backup"])
def test_explicit_rollback_rejects_missing_or_corrupt_evidence_without_touching_runtime(
    tmp_path: Path, damage: str,
) -> None:
    request, _ = _runtime_fixture(tmp_path)
    plan = _planned_digest(request)
    with pytest.raises(promotion.PromotionCrashStop):
        promotion.apply_promotion(request, expected_plan_digest=plan, stop_after_state="MANIFEST_WRITTEN")
    path = promotion.receipt_path(request)
    receipt = promotion.load_receipt(request)
    if damage == "missing":
        path.unlink()
    elif damage == "json":
        path.write_text("{invalid", encoding="utf-8")
    elif damage == "backup":
        promotion._manifest_backup_path(request).write_bytes(b"partial")
    else:
        if damage == "record":
            receipt.pop("rollback")
        elif damage == "digest":
            receipt["rollback"]["originals_digest"] = "0" * 64
        else:
            receipt["rollback"]["originals"]["stage"]["path"] = str(tmp_path / "other")
            receipt["rollback"]["originals_digest"] = promotion._json_digest(receipt["rollback"]["originals"])
        _write_json(path, receipt)
    before = _rollback_originals(request)
    with pytest.raises(promotion.PromotionError) as caught:
        promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert "ROLLBACK_COMPLETE" not in str(caught.value)
    assert _rollback_originals(request) == before


def test_restore_without_exception_still_verifies_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _runtime_fixture(tmp_path)
    plan = _planned_digest(request)
    with monkeypatch.context() as patch:
        patch.setattr(promotion, "_restore_manifest", lambda _request: None)
        with pytest.raises(promotion.PromotionError, match="restored identity/bytes mismatch"):
            promotion.apply_promotion(request, expected_plan_digest=plan, failure_injection="stage")
    receipt = promotion.load_receipt(request)
    assert receipt["rollback_status"] == "ROLLBACK_FAILED"
    assert receipt["state"] != "ROLLED_BACK"
    promotion.rollback_promotion(request, expected_plan_digest=plan)
    assert promotion.load_receipt(request)["rollback_status"] == "ROLLBACK_COMPLETE"


def test_restore_and_receipt_io_failures_do_not_hide_original_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, _ = _runtime_fixture(tmp_path)
    plan = _planned_digest(request)
    record = promotion._record_state

    def broken_restore(_request):
        raise OSError("restore-io")

    def broken_failure_receipt(*args, **kwargs):
        if kwargs.get("rollback_status") == "ROLLBACK_FAILED":
            raise OSError("receipt-io")
        return record(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(promotion, "_restore_manifest", broken_restore)
        patch.setattr(promotion, "_record_state", broken_failure_receipt)
        with pytest.raises(promotion.PromotionError) as caught:
            promotion.apply_promotion(request, expected_plan_digest=plan, failure_injection="stage")
    assert "injected stage failure" in str(caught.value.__cause__)
    assert all(text in str(caught.value) for text in ("restore-io", "receipt-io", "ROLLBACK_FAILED"))
    assert promotion.load_receipt(request)["state"] != "ROLLED_BACK"


@pytest.mark.parametrize("interruption", ["failed", "crash"])
def test_finalize_rejects_interrupted_rollback_and_preserves_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    request, _ = _runtime_fixture(tmp_path)
    plan = _planned_digest(request)
    original = _rollback_originals(request)
    promotion.apply_promotion(request, expected_plan_digest=plan)
    restore_stage = promotion._restore_stage
    observed_status = []

    def broken_manifest(_request):
        raise OSError("finalize-restore-error")

    def crash_after_first_restore(*args, **kwargs):
        observed_status.append(promotion.load_receipt(request).get("rollback_status"))
        restore_stage(*args, **kwargs)
        raise SystemExit("restore-crash")

    with monkeypatch.context() as patch:
        if interruption == "failed":
            patch.setattr(promotion, "_restore_manifest", broken_manifest)
        else:
            patch.setattr(promotion, "_restore_stage", crash_after_first_restore)
        with pytest.raises(promotion.PromotionError if interruption == "failed" else SystemExit):
            promotion.rollback_promotion(request, expected_plan_digest=plan)
    receipt = promotion.load_receipt(request)
    assert receipt["state"] == "POSTCHECK_PASSED"
    bundle = promotion.rollback_bundle_path(request)
    backup_bytes = {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob("*") if p.is_file()}
    receipt_bytes = promotion.receipt_path(request).read_bytes()
    runtime_before_finalize = _rollback_originals(request)
    with pytest.raises(promotion.PromotionError, match="rollback"):
        promotion.finalize_promotion(request, expected_plan_digest=plan)
    assert bundle.exists()
    assert {str(p.relative_to(bundle)): p.read_bytes() for p in bundle.rglob("*") if p.is_file()} == backup_bytes
    assert promotion.receipt_path(request).read_bytes() == receipt_bytes
    assert _rollback_originals(request) == runtime_before_finalize
    if interruption == "crash":
        assert observed_status == ["ROLLBACK_IN_PROGRESS"]
        assert receipt["rollback_status"] == "ROLLBACK_IN_PROGRESS"
    else:
        assert receipt["rollback_status"] == "ROLLBACK_FAILED"
        assert "finalize-restore-error" in receipt["error"]
    promotion.rollback_promotion(request, expected_plan_digest=plan)
    restored = promotion.load_receipt(request)
    assert restored["rollback_status"] == "ROLLBACK_COMPLETE"
    assert _rollback_originals(request) == original
    if "error" in receipt:
        assert restored["error"] == receipt["error"]


@pytest.mark.parametrize('phase', [1, 2])
@pytest.mark.parametrize('progress', ['short', 'zero', 'partial_then_error'])
def test_finalize_full_receipt_write_before_replace(tmp_path, monkeypatch, phase, progress):
    """COMMITTED與cleanup receipt均不得以短寫入取代原始authority。"""
    request, plan = _finalize_fixture(tmp_path)
    original = promotion.os.write
    calls = 0
    partial = False

    def write(fd, body):
        nonlocal calls, partial
        calls += 1
        if partial and progress == 'partial_then_error':
            raise OSError('receipt storage failure')
        if calls == phase:
            if progress == 'zero':
                return 0
            partial = True
            return original(fd, body[:17])
        return original(fd, body)

    with monkeypatch.context() as context:
        context.setattr(promotion.os, 'write', write)
        if progress == 'short':
            assert promotion.finalize_promotion(request, expected_plan_digest=plan)['status'] == 'COMMITTED'
        else:
            with pytest.raises(OSError):
                promotion.finalize_promotion(request, expected_plan_digest=plan)
    receipt = promotion.load_receipt(request)
    assert receipt['state'] in ('POSTCHECK_PASSED', 'COMMITTED')
    if receipt['state'] == 'POSTCHECK_PASSED':
        assert promotion.rollback_bundle_path(request).exists()
    assert promotion.finalize_promotion(request, expected_plan_digest=plan)['status'] == 'COMMITTED'


@pytest.mark.parametrize("case", ["published", "active", "missing-ledger", "outside-queue", "wrong-article"])
def test_preserve_registered_published_queue_input_without_relocation(tmp_path: Path, case: str) -> None:
    """發布完成的 queue-owned input 可跨版保留；其他 owner／lifecycle 不放行。"""
    request, _ = _runtime_fixture(tmp_path)
    run_id = "registered-single-published"
    run_dir = (tmp_path if case == "outside-queue" else request.queue_root) / "reviewed-input"
    run_dir.mkdir()
    _write_json(run_dir / "brief.json", _preserved_brief(run_id, article_ids=["V2-MBTI-INTJ-LOVE"]))
    _write_json(request.queue_root / "runs" / "published.json", {
        "schema_version": 1, "run_id": run_id, "run_dir": str(run_dir),
        "status": "active" if case == "active" else "complete",
        "identity_envelope": _identity_envelope(["V2-MBTI-INTJ-LOVE"]),
    })
    if case != "missing-ledger":
        _write_json(request.publisher_state_root / "ledger.json", {
            "schema_version": 1,
            "published_runs": [{"run_id": run_id, "article_ids": [
                "WRONG-ARTICLE" if case == "wrong-article" else "V2-MBTI-INTJ-LOVE"
            ]}],
        })
    request = replace(request, preserved_run_ids=(run_id,))
    before = _snapshot(request)
    queue_digest = promotion.tree_digest(request.queue_root)
    input_digest = promotion.tree_digest(run_dir)
    if case == "published":
        plan = promotion.plan_promotion(request)
        classification = plan["queue_identity_snapshot"]["preservation_classification"][run_id]
        assert classification["lifecycle"] == "published"
        assert classification["identity_source"] == "publisher_ledger"
        assert classification["durable_root"] == str(request.queue_root)
        result = promotion.apply_promotion(request, expected_plan_digest=plan["plan_digest"])
        assert result["status"] == "POSTCHECK_PASSED"
    else:
        with pytest.raises(promotion.PromotionError):
            promotion.plan_promotion(request)
        assert not request.transaction_root.exists()
        assert _snapshot(request) == before
    assert promotion.tree_digest(request.queue_root) == queue_digest
    assert promotion.tree_digest(run_dir) == input_digest


def _locale_coordinator_contract_fixture():
    """只建立原 producer argv 契約輸入，不查控正式服務。"""
    manifest = {"python_executable": "/synthetic/python", "actor_root": "/synthetic/actor",
                "queue_root": "/synthetic/queue", "publisher_state_root": "/synthetic/state"}
    child = [manifest["python_executable"], "-m", "scripts.agy_gemini_coordinator",
             "--repo-root", manifest["actor_root"], "--queue-root", manifest["queue_root"],
             "--legacy-state-root", manifest["publisher_state_root"],
             "--new-matrix-run-root", "/synthetic/queue/gsc-copy", "--legacy-run-root", "/synthetic/queue/gsc-copy",
             "--new-matrix-sweep", "--legacy-sweep", "--lane-mode", "cycle"]
    payload = {"ProgramArguments": ["outer-validated-separately"] * 17 + child, "EnvironmentVariables": {}}
    return manifest, payload


@pytest.mark.parametrize("locales", [[], ["zh-TW", "en"], ["en", "zh-TW"], ["ja", "ko"]])
def test_normal_coordinator_contract_accepts_optional_repeat_locale_values(locales):
    manifest, payload = _locale_coordinator_contract_fixture()
    for locale in locales:
        payload["ProgramArguments"][-1:-1] = ["--new-matrix-locales", locale]
    promotion._pg_producer_normal_contract(manifest, "com.pantheon.agy-gemini-coordinator", payload)


@pytest.mark.parametrize("extra", [
    ["--new-matrix-locales"], ["--new-matrix-locales", ""], ["--new-matrix-locales", "fr"],
    ["--new-matrix-locales", "en,zh-TW"], ["--new-matrix-locales=en"],
    ["--new-matrix-locales", "en", "--new-matrix-locales", "en"],
    ["--new-matrix-locales", "en", "--unknown"],
    ["--new-matrix-locales", "en", "--queue-root", "/different/queue"],
])
def test_normal_coordinator_contract_rejects_invalid_locale_argv(extra):
    manifest, payload = _locale_coordinator_contract_fixture()
    payload["ProgramArguments"][-1:-1] = extra
    with pytest.raises(promotion.PromotionError, match="normal coordinator"):
        promotion._pg_producer_normal_contract(manifest, "com.pantheon.agy-gemini-coordinator", payload)


def test_normal_coordinator_locale_option_keeps_required_sweep_contract():
    manifest, payload = _locale_coordinator_contract_fixture()
    payload["ProgramArguments"].remove("--new-matrix-sweep")
    payload["ProgramArguments"][-1:-1] = ["--new-matrix-locales", "en"]
    with pytest.raises(promotion.PromotionError, match="normal coordinator flags incomplete"):
        promotion._pg_producer_normal_contract(manifest, "com.pantheon.agy-gemini-coordinator", payload)


def test_normal_coordinator_rejects_parent_locale_after_cycle(monkeypatch):
    """原 parser 與 promotion 都必須拒絕原 finding 的 cycle 後 parent locale。"""
    from scripts import agy_gemini_coordinator as coordinator

    manifest, payload = _locale_coordinator_contract_fixture()
    payload["ProgramArguments"].extend(["--new-matrix-locales", "en"])
    monkeypatch.setattr(sys, "argv", payload["ProgramArguments"][19:])
    with pytest.raises(SystemExit) as error:
        coordinator.parse_args()
    assert error.value.code == 2
    with pytest.raises(promotion.PromotionError, match="normal coordinator"):
        promotion._pg_producer_normal_contract(manifest, "com.pantheon.agy-gemini-coordinator", payload)
