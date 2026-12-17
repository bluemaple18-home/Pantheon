from __future__ import annotations

from pathlib import Path
import json
import os
import plistlib
import subprocess
import sys
import time

import pytest

from scripts import pantheon_content_runtime_manifest as runtime


REGRESSION_ID = "REG-PANTHEON-CROSS-ACTOR-PATH-IDENTITY-001"


def _run_git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _git_actor_repo(tmp_path: Path) -> tuple[Path, str]:
    actor = tmp_path / "actor"
    actor.mkdir()
    _run_git(actor, "init", "--initial-branch", "main")
    _run_git(actor, "config", "user.email", "runtime@example.com")
    _run_git(actor, "config", "user.name", "Pantheon Runtime")
    (actor / "runtime.txt").write_text("A\n", encoding="utf-8")
    _run_git(actor, "add", ".")
    _run_git(actor, "commit", "-m", "runtime A")
    return actor, _run_git(actor, "rev-parse", "HEAD")


def test_runtime_manifest_canonicalizes_one_shared_cross_actor_contract(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = actor / ".work" / "content-publisher"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir(parents=True, exist_ok=True)

    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="synthetic-operator:501",
    )
    receipts = [runtime.receipt_for_label(manifest, label) for label in runtime.SERVICE_LABELS]

    assert runtime.validate_receipts(manifest, receipts)["status"] == "PASS"
    assert manifest["regression_id"] == REGRESSION_ID


def test_manifest_actor_head_must_match_clean_actor_git_head(tmp_path: Path) -> None:
    actor, head_a = _git_actor_repo(tmp_path)
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="canary-actor:head-a",
        actor_head=head_a,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)

    assert (
        runtime.load_manifest(manifest_path, manifest["manifest_digest"])["actor_head"]
        == head_a
    )

    (actor / "runtime.txt").write_text("B\n", encoding="utf-8")
    _run_git(actor, "add", ".")
    _run_git(actor, "commit", "-m", "runtime B")
    with pytest.raises(runtime.RuntimeManifestError, match="actor head drift"):
        runtime.load_manifest(manifest_path, manifest["manifest_digest"])


@pytest.mark.parametrize("identity", ["g8-live", "g8-staged"])
def test_manifest_accepts_opaque_identity_with_separate_actor_head(
    tmp_path: Path, identity: str
) -> None:
    actor, head = _git_actor_repo(tmp_path)
    roots = [tmp_path / name for name in ("queue", "state", "logs")]
    for root in roots:
        root.mkdir()

    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=roots[0],
        publisher_state_root=roots[1],
        log_root=roots[2],
        identity=identity,
        actor_head=head,
    )
    manifest_path = tmp_path / f"{identity}.json"
    runtime.write_manifest(manifest_path, manifest)

    loaded = runtime.load_manifest(manifest_path, manifest["manifest_digest"])

    assert loaded["identity"] == identity
    assert loaded["actor_head"] == head


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("dirty", "actor worktree is dirty"),
        ("non-repo", "actor root must be a git worktree"),
        ("git-failure", "actor git validation failed"),
    ],
)
def test_manifest_actor_head_git_negative_matrix_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    message: str,
) -> None:
    actor, head = _git_actor_repo(tmp_path)
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity=f"canary-actor:{mutation}",
        actor_head=head,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    if mutation == "dirty":
        (actor / "runtime.txt").write_text("dirty\n", encoding="utf-8")
    elif mutation == "non-repo":
        actor = tmp_path / "plain-actor"
        actor.mkdir()
        manifest["actor_root"] = str(actor)
        manifest["runtime_identity_digest"] = runtime._runtime_identity_digest(manifest)
        digest_payload = dict(manifest)
        digest_payload.pop("manifest_digest")
        manifest["manifest_digest"] = runtime._manifest_digest(digest_payload)
        runtime.write_manifest(manifest_path, manifest)
    else:
        monkeypatch.setattr(
            runtime.subprocess,
            "run",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                OSError("git unavailable")
            ),
        )

    with pytest.raises(runtime.RuntimeManifestError, match=message):
        runtime.load_manifest(manifest_path, manifest["manifest_digest"])


def test_manifest_python_expected_executable_must_match_exact_realpath(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    expected_python = tmp_path / "python-expected"
    drift_python = tmp_path / "python-drift"
    for path in (actor, queue, state, logs):
        path.mkdir()
    for executable in (expected_python, drift_python):
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="canary-python:expected",
        python_executable=expected_python,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)

    assert runtime.load_manifest(
        manifest_path,
        manifest["manifest_digest"],
        expected_python_executable=expected_python,
    )["python_executable"] == str(expected_python)
    with pytest.raises(runtime.RuntimeManifestError, match="python executable drift"):
        runtime.load_manifest(
            manifest_path,
            manifest["manifest_digest"],
            expected_python_executable=drift_python,
        )


def test_manifest_uv_expected_executable_must_match_exact_realpath(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    expected_uv = tmp_path / "uv-expected"
    drift_uv = tmp_path / "uv-drift"
    for path in (actor, queue, state, logs):
        path.mkdir()
    for executable in (expected_uv, drift_uv):
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="canary-uv:expected",
        uv_executable=expected_uv,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)

    assert runtime.load_manifest(
        manifest_path,
        manifest["manifest_digest"],
        expected_uv_executable=expected_uv,
    )["uv_executable"] == str(expected_uv)
    with pytest.raises(runtime.RuntimeManifestError, match="uv executable drift"):
        runtime.load_manifest(
            manifest_path,
            manifest["manifest_digest"],
            expected_uv_executable=drift_uv,
        )


@pytest.mark.parametrize("case", ["missing", "extra", "mismatch"])
def test_formal_runtime_uv_presence_and_value_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    uv = tmp_path / "uv"
    drift_uv = tmp_path / "uv-drift"
    for path in (actor, queue, state, logs):
        path.mkdir()
    for executable in (uv, drift_uv):
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
    label = (
        "com.pantheon.agy-gemini-coordinator"
        if case == "extra"
        else "com.pantheon.agy-content-publisher"
    )
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity=f"uv-{case}",
        uv_executable=uv if case == "mismatch" else None,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    environment = {
        "PANTHEON_FORMAL_RUNTIME": "1",
        "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
        "PANTHEON_RUNTIME_IDENTITY": manifest["identity"],
        "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"],
        "PANTHEON_RUNTIME_CODE_DIGEST": manifest["runtime_digest"],
        "PANTHEON_RUNTIME_CONFIG_VERSION": manifest["config_version"],
        "PANTHEON_RUNTIME_GENERATION": manifest["generation"],
        "PANTHEON_RUNTIME_SERVICE_LABEL": label,
        "PANTHEON_RUNTIME_ACTOR_ROOT": manifest["actor_root"],
        "PANTHEON_RUNTIME_QUEUE_ROOT": manifest["queue_root"],
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest["publisher_state_root"],
        "PANTHEON_RUNTIME_LOG_ROOT": manifest["log_root"],
    }
    if case != "missing":
        environment["PANTHEON_RUNTIME_UV_EXECUTABLE"] = str(drift_uv)
    for key, value in environment.items():
        monkeypatch.setenv(key, str(value))

    with pytest.raises(runtime.RuntimeManifestError, match="uv|hardened|identity"):
        runtime.validate_runtime_tick(
            label,
            queue_root=queue,
            state_root=state,
            actor_root=actor,
            log_root=logs,
            require_activation_token=False,
        )


def test_manifest_create_cli_requires_and_validates_hardened_identity(
    tmp_path: Path,
) -> None:
    actor, actor_head = _git_actor_repo(tmp_path)
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    manifest_path = tmp_path / "runtime-manifest.json"
    for path in (queue, state, logs):
        path.mkdir()
    python_executable = Path(sys.executable).resolve(strict=True)
    base_command = [
        sys.executable,
        "-m",
        "scripts.pantheon_content_runtime_manifest",
        "create",
        "--actor-root",
        str(actor),
        "--queue-root",
        str(queue),
        "--publisher-state-root",
        str(state),
        "--log-root",
        str(logs),
        "--identity",
        "repair-create-hardened",
        "--runtime-digest",
        "1" * 64,
        "--config-version",
        "runtime-v2",
        "--generation",
        "generation-create",
        "--output",
        str(manifest_path),
    ]

    missing = subprocess.run(base_command, check=False, capture_output=True, text=True)
    created = subprocess.run(
        [
            *base_command,
            "--actor-head",
            actor_head,
            "--python-executable",
            str(python_executable),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert missing.returncode != 0
    assert "actor-head" in missing.stderr
    assert created.returncode == 0, created.stderr
    manifest = json.loads(created.stdout)
    assert manifest["actor_head"] == actor_head
    assert manifest["python_executable"] == str(python_executable)
    validate = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "validate",
            "--manifest",
            str(manifest_path),
            "--expected-digest",
            manifest["manifest_digest"],
            "--expected-python-executable",
            str(python_executable),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stdout + validate.stderr


@pytest.mark.parametrize(
    ("actor_head", "python_mode", "message"),
    [
        ("not-a-sha", "valid", "actor head"),
        ("valid", "missing", "python_executable"),
        ("valid", "non-executable", "python_executable"),
    ],
)
def test_manifest_create_cli_hardened_identity_negative_matrix_fails_closed(
    tmp_path: Path,
    actor_head: str,
    python_mode: str,
    message: str,
) -> None:
    actor, actual_head = _git_actor_repo(tmp_path)
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    manifest_path = tmp_path / "runtime-manifest.json"
    for path in (queue, state, logs):
        path.mkdir()
    python_path = tmp_path / "python-target"
    if python_mode == "missing":
        pass
    else:
        python_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        python_path.chmod(0o644 if python_mode == "non-executable" else 0o755)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "create",
            "--actor-root",
            str(actor),
            "--queue-root",
            str(queue),
            "--publisher-state-root",
            str(state),
            "--log-root",
            str(logs),
            "--identity",
            "repair-create-negative",
            "--runtime-digest",
            "2" * 64,
            "--config-version",
            "runtime-v2",
            "--generation",
            "generation-create-negative",
            "--output",
            str(manifest_path),
            "--actor-head",
            actual_head if actor_head == "valid" else actor_head,
            "--python-executable",
            str(python_path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode != 0
    assert message in completed.stdout
    assert not manifest_path.exists()


def test_runtime_manifest_rejects_alias_and_cross_installer_drift(tmp_path: Path) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    alias = tmp_path / "queue-alias"
    alias.symlink_to(queue, target_is_directory=True)

    with pytest.raises(runtime.RuntimeManifestError, match="canonical"):
        runtime.build_manifest(
            actor_root=actor,
            queue_root=alias,
            publisher_state_root=state,
            log_root=logs,
            identity="synthetic-operator:501",
        )

    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="synthetic-operator:501",
    )
    receipt = runtime.receipt_for_label(manifest, runtime.SERVICE_LABELS[0])
    receipt["queue_root"] = str(tmp_path / "other-queue")
    with pytest.raises(runtime.RuntimeManifestError, match="queue_root"):
        runtime.validate_receipts(manifest, [receipt])


def test_all_formal_installers_and_plists_consume_shared_manifest_identity() -> None:
    repo = Path(__file__).resolve().parents[1]
    installers = [
        repo / "scripts/install_agy_content_publisher_launchd.sh",
        repo / "scripts/install_agy_gemini_coordinator_launchd.sh",
        repo / "scripts/install_pantheon_content_capacity_guard_launchd.sh",
    ]
    plists = [
        repo / "ops/launchd/com.pantheon.agy-content-publisher.plist.example",
        repo / "ops/launchd/com.pantheon.agy-gemini-coordinator.plist.example",
        repo / "ops/launchd/com.pantheon.agy-gemini-lane.plist.example",
        repo / "ops/launchd/com.pantheon.content-capacity-guard.plist.example",
    ]

    for installer in installers:
        body = installer.read_text(encoding="utf-8")
        assert "PANTHEON_RUNTIME_MANIFEST_FILE" in body
        assert "scripts.pantheon_content_runtime_manifest field" in body
        assert "PANTHEON_RUNTIME_MANIFEST_DIGEST" in body
        assert "PANTHEON_RUNTIME_IDENTITY" in body
        assert "PANTHEON_EXPECTED_RUNTIME_MANIFEST_DIGEST" in body
        if installer.name == "install_agy_content_publisher_launchd.sh":
            assert "manifest_field actor_head" in body
        else:
            assert "optional_manifest_field actor_head" in body
        assert "optional_manifest_field python_executable" in body
        assert "manifest_field uv_executable" in body
        assert "PANTHEON_RUNTIME_ACTOR_HEAD" in body
        assert "PANTHEON_RUNTIME_PYTHON_EXECUTABLE" in body
        assert "PANTHEON_RUNTIME_UV_EXECUTABLE" in body
    capacity_installer = installers[2].read_text(encoding="utf-8")
    assert capacity_installer.count(
        'PANTHEON_RUNTIME_UV_EXECUTABLE="${RUNTIME_UV_EXECUTABLE}"'
    ) == 1
    coordinator = installers[1].read_text(encoding="utf-8")
    assert coordinator.count('add_hardened_runtime_identity "${TEMP_PLIST}"') == 1
    assert coordinator.count('add_hardened_runtime_identity "${LANE_TEMP_PLIST}"') == 1
    assert "scripts.pantheon_content_runtime_manifest aggregate" in installers[1].read_text(
        encoding="utf-8"
    )
    assert "launchctl bootstrap" not in installers[0].read_text(encoding="utf-8")
    assert "launchctl bootstrap" not in installers[2].read_text(encoding="utf-8")
    for plist in plists:
        body = plist.read_text(encoding="utf-8")
        assert "PANTHEON_RUNTIME_MANIFEST_DIGEST" in body
        assert "PANTHEON_RUNTIME_IDENTITY" in body


def test_coordinator_installer_routes_mutations_through_shutdown_lease() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "scripts/install_agy_gemini_coordinator_launchd.sh"
    )
    body = script.read_text(encoding="utf-8")

    assert "shutdown-lease-exec" in body
    assert "shutdown-lease-assert" in body
    assert "PANTHEON_RUNTIME_INSTALLER_SHUTDOWN_LEASE_HELD" in body
    assert body.index("shutdown-lease-exec") < body.index("launchctl bootout")


def test_shutdown_lease_exec_blocks_while_shared_runtime_work_is_active(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    marker = tmp_path / "must-not-exec"

    with runtime.runtime_work_lease(state):
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "scripts.pantheon_content_runtime_manifest",
                "shutdown-lease-exec",
                "--state-root",
                str(state),
                "--timeout",
                "0",
                "--",
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
            ],
            check=False,
        )

    assert completed.returncode == 75
    assert not marker.exists()


def test_shutdown_lease_assert_rejects_matching_unlocked_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    lock_path = state / "runtime-work.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        monkeypatch.setenv("PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD", str(fd))
        with pytest.raises(runtime.RuntimeManifestError, match="not exclusive"):
            runtime.assert_runtime_shutdown_lease(state)
    finally:
        os.close(fd)


@pytest.mark.parametrize(
    "unsafe_status",
    ["STOPPING", "STOP_FAILED", "OPERATOR_REQUIRED", "ROLLBACK_IN_PROGRESS"],
)
def test_capacity_stop_intent_blocks_new_formal_work_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unsafe_status: str,
) -> None:
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    queue.mkdir()
    state.mkdir()
    receipt = queue / "capacity-guard-state.json"
    receipt.write_text(json.dumps({"status": unsafe_status}) + "\n", encoding="utf-8")
    receipt.chmod(0o600)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_QUEUE_ROOT", str(queue))
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_SERVICE_LABEL", "com.pantheon.agy-content-publisher"
    )
    with pytest.raises(runtime.RuntimeWorkBusy, match="capacity stop is unresolved"):
        with runtime.runtime_work_lease(state):
            pytest.fail("不得開始新的正式工作")
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_SERVICE_LABEL", "com.pantheon.content-capacity-guard"
    )
    with runtime.runtime_work_lease(state):
        pass


def test_aggregate_gate_rejects_mixed_manifest_plists(tmp_path: Path) -> None:
    """REG-PANTHEON-CROSS-ACTOR-PATH-IDENTITY-001 Repair-2。"""
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest_a = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="repair-2-a",
    )
    manifest_b = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="repair-2-b",
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest_a)
    plists: list[Path] = []
    for label in runtime.SERVICE_LABELS:
        path = tmp_path / f"{label}.plist"
        with path.open("wb") as stream:
            plistlib.dump(
                {
                    "Label": label,
                    "WorkingDirectory": str(actor),
                    "EnvironmentVariables": {
                        "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest_a[
                            "manifest_digest"
                        ],
                        "PANTHEON_RUNTIME_IDENTITY": manifest_a["identity"],
                        "PANTHEON_RUNTIME_SERVICE_LABEL": label,
                        "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest_a[
                            "runtime_identity_digest"
                        ],
                        "PANTHEON_RUNTIME_CODE_DIGEST": manifest_a[
                            "runtime_digest"
                        ],
                        "PANTHEON_RUNTIME_CONFIG_VERSION": manifest_a[
                            "config_version"
                        ],
                        "PANTHEON_RUNTIME_GENERATION": manifest_a["generation"],
                        "PANTHEON_RUNTIME_ACTOR_ROOT": manifest_a["actor_root"],
                        "PANTHEON_RUNTIME_QUEUE_ROOT": manifest_a["queue_root"],
                        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest_a[
                            "publisher_state_root"
                        ],
                        "PANTHEON_RUNTIME_LOG_ROOT": manifest_a["log_root"],
                    },
                },
                stream,
            )
        path.chmod(0o600)
        plists.append(path)

    command = [
        sys.executable,
        "-m",
        "scripts.pantheon_content_runtime_manifest",
        "aggregate",
        "--manifest",
        str(manifest_path),
        "--expected-digest",
        manifest_a["manifest_digest"],
        *sum((["--plist", str(path)] for path in plists), []),
    ]
    positive = subprocess.run(command, check=False, capture_output=True, text=True)
    with plists[-1].open("rb") as stream:
        mixed = plistlib.load(stream)
    mixed["EnvironmentVariables"]["PANTHEON_RUNTIME_MANIFEST_DIGEST"] = manifest_b[
        "manifest_digest"
    ]
    with plists[-1].open("wb") as stream:
        plistlib.dump(mixed, stream)
    negative = subprocess.run(command, check=False, capture_output=True, text=True)

    assert positive.returncode == 0, positive.stderr
    assert negative.returncode != 0
    assert "mismatch" in negative.stdout


def _write_hardened_aggregate_fixture(
    tmp_path: Path,
) -> tuple[dict[str, object], list[Path]]:
    actor, actor_head = _git_actor_repo(tmp_path)
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    python_executable = Path(sys.executable).resolve(strict=True)
    for path in (queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="repair-3-hardened",
        actor_head=actor_head,
        python_executable=python_executable,
    )
    plists: list[Path] = []
    for label in runtime.SERVICE_LABELS:
        path = tmp_path / f"{label}.plist"
        receipt = runtime.receipt_for_label(manifest, label)
        program_arguments = [
            receipt["python_executable"],
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(state / f"four-lane-activation-{manifest['generation']}.barrier"),
            "--expected-digest",
            receipt["manifest_digest"],
            "--manifest",
            str(tmp_path / "runtime-manifest.json"),
            "--service-label",
            label,
            "--ready-root",
            str(tmp_path / "ready" / str(manifest["generation"])),
            "--timeout",
            "90",
            "--",
            receipt["python_executable"],
            "-m",
            "scripts.agy_gemini_runner",
        ]
        environment = {
            "PANTHEON_RUNTIME_SERVICE_LABEL": receipt["service_label"],
            "PANTHEON_RUNTIME_IDENTITY": receipt["identity"],
            "PANTHEON_RUNTIME_MANIFEST_DIGEST": receipt["manifest_digest"],
            "PANTHEON_RUNTIME_IDENTITY_DIGEST": receipt["runtime_identity_digest"],
            "PANTHEON_RUNTIME_CODE_DIGEST": receipt["runtime_digest"],
            "PANTHEON_RUNTIME_CONFIG_VERSION": receipt["config_version"],
            "PANTHEON_RUNTIME_GENERATION": receipt["generation"],
            "PANTHEON_RUNTIME_ACTOR_ROOT": receipt["actor_root"],
            "PANTHEON_RUNTIME_QUEUE_ROOT": receipt["queue_root"],
            "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": receipt[
                "publisher_state_root"
            ],
            "PANTHEON_RUNTIME_LOG_ROOT": receipt["log_root"],
            "PANTHEON_RUNTIME_ACTOR_HEAD": receipt["actor_head"],
            "PANTHEON_RUNTIME_PYTHON_EXECUTABLE": receipt["python_executable"],
        }
        with path.open("wb") as stream:
            plistlib.dump(
                {
                    "Label": label,
                    "ProgramArguments": program_arguments,
                    "WorkingDirectory": manifest["actor_root"],
                    "EnvironmentVariables": environment,
                },
                stream,
            )
        path.chmod(0o600)
        plists.append(path)

    return manifest, plists


def test_hardened_aggregate_reads_actor_and_python_identity_from_all_plists(
    tmp_path: Path,
) -> None:
    manifest, plists = _write_hardened_aggregate_fixture(tmp_path)

    result = runtime.aggregate_plist_preflight(manifest, plists)

    assert result["status"] == "PASS"
    assert len(result["receipts"]) == len(runtime.SERVICE_LABELS)
    assert all(
        receipt["actor_head"] == manifest["actor_head"]
        and receipt["python_executable"] == manifest["python_executable"]
        and receipt["program_python_executable"] == manifest["python_executable"]
        and receipt["barrier_child_python_executable"] == manifest["python_executable"]
        for receipt in result["receipts"]
    )


def test_hardened_aggregate_rejects_activation_only_token_in_normal_mode(
    tmp_path: Path,
) -> None:
    manifest, plists = _write_hardened_aggregate_fixture(tmp_path)
    target = plists[-1]
    with target.open("rb") as stream:
        payload = plistlib.load(stream)
    payload["ProgramArguments"].insert(
        payload["ProgramArguments"].index("--"),
        "--activation-only",
    )
    with target.open("wb") as stream:
        plistlib.dump(payload, stream)

    with pytest.raises(runtime.RuntimeManifestError, match="activation mode"):
        runtime.aggregate_plist_preflight(manifest, plists)


def test_hardened_aggregate_accepts_activation_only_token_only_when_expected(
    tmp_path: Path,
) -> None:
    manifest, plists = _write_hardened_aggregate_fixture(tmp_path)
    for path in plists:
        with path.open("rb") as stream:
            payload = plistlib.load(stream)
        payload["ProgramArguments"].insert(
            payload["ProgramArguments"].index("--"),
            "--activation-only",
        )
        with path.open("wb") as stream:
            plistlib.dump(payload, stream)

    result = runtime.aggregate_plist_preflight(
        manifest,
        plists,
        expected_activation_mode="activation-only",
    )

    assert result["status"] == "PASS"
    assert all(
        receipt["activation_mode"] == "activation-only"
        for receipt in result["receipts"]
    )


@pytest.mark.parametrize(
    ("argument_index", "failure_kind"),
    [
        (0, "missing"),
        (17, "missing"),
        (0, "mismatch"),
        (17, "mismatch"),
        (0, "non-executable"),
        (17, "non-executable"),
    ],
)
def test_hardened_aggregate_effective_python_arguments_fail_closed(
    tmp_path: Path,
    argument_index: int,
    failure_kind: str,
) -> None:
    manifest, plists = _write_hardened_aggregate_fixture(tmp_path)
    if failure_kind == "missing":
        replacement = ""
    else:
        drift_python = tmp_path / f"python-{failure_kind}"
        drift_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        drift_python.chmod(0o755 if failure_kind == "mismatch" else 0o644)
        replacement = str(drift_python)
    target = plists[-1]
    with target.open("rb") as stream:
        payload = plistlib.load(stream)
    payload["ProgramArguments"][argument_index] = replacement
    with target.open("wb") as stream:
        plistlib.dump(payload, stream)

    with pytest.raises(runtime.RuntimeManifestError, match="python_executable"):
        runtime.aggregate_plist_preflight(manifest, plists)


@pytest.mark.parametrize(
    ("field", "environment_name", "remove"),
    [
        ("actor_head", "PANTHEON_RUNTIME_ACTOR_HEAD", True),
        ("actor_head", "PANTHEON_RUNTIME_ACTOR_HEAD", False),
        ("python_executable", "PANTHEON_RUNTIME_PYTHON_EXECUTABLE", True),
        ("python_executable", "PANTHEON_RUNTIME_PYTHON_EXECUTABLE", False),
    ],
)
def test_hardened_aggregate_identity_negative_matrix_fails_closed(
    tmp_path: Path,
    field: str,
    environment_name: str,
    remove: bool,
) -> None:
    manifest, plists = _write_hardened_aggregate_fixture(tmp_path)
    target = plists[-1]
    with target.open("rb") as stream:
        payload = plistlib.load(stream)
    if remove:
        payload["EnvironmentVariables"].pop(environment_name)
    else:
        payload["EnvironmentVariables"][environment_name] = "wrong-identity"
    with target.open("wb") as stream:
        plistlib.dump(payload, stream)

    with pytest.raises(runtime.RuntimeManifestError, match=field):
        runtime.aggregate_plist_preflight(manifest, plists)


def test_stale_or_malformed_activation_barrier_fails_closed(tmp_path: Path) -> None:
    """REG-PANTHEON-FOUR-LANE-INSTALL-ROLLBACK-001 barrier identity。"""
    barrier = tmp_path / "activation.barrier"
    barrier.write_text("stale\n", encoding="utf-8")
    barrier.chmod(0o600)
    command = [
        sys.executable,
        "-m",
        "scripts.pantheon_content_runtime_manifest",
        "barrier-exec",
        "--barrier",
        str(barrier),
        "--expected-digest",
        "a" * 64,
        "--timeout",
        "1",
        "--",
        "/usr/bin/true",
    ]

    completed = subprocess.run(command, check=False)

    assert completed.returncode == 78


def test_runtime_identity_contract_contains_generation_and_runtime_digest(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()

    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="formal-runtime:test",
        runtime_digest="a" * 64,
        config_version="runtime-v2",
        generation="generation-001",
    )

    assert manifest["schema_version"] == 2
    assert manifest["runtime_digest"] == "a" * 64
    assert manifest["config_version"] == "runtime-v2"
    assert manifest["generation"] == "generation-001"
    assert len(manifest["runtime_identity_digest"]) == 64
    receipt = runtime.receipt_for_label(manifest, runtime.SERVICE_LABELS[0])
    assert receipt["service_label"] == runtime.SERVICE_LABELS[0]
    assert receipt["runtime_identity_digest"] == manifest["runtime_identity_digest"]


def test_seven_service_barrier_requires_complete_matching_acknowledgements(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    ready = tmp_path / "ready"
    barrier = tmp_path / "activation.barrier"
    for path in (actor, queue, state, logs, ready):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="formal-runtime:test",
        runtime_digest="b" * 64,
        config_version="runtime-v2",
        generation="generation-002",
    )
    for label in runtime.SERVICE_LABELS[:-1]:
        runtime.write_readiness_ack(ready, manifest, label)

    with pytest.raises(runtime.RuntimeManifestError, match="incomplete"):
        runtime.activate_barrier(barrier, ready, manifest)
    assert not barrier.exists()

    runtime.write_readiness_ack(ready, manifest, runtime.SERVICE_LABELS[-1])
    activation = runtime.activate_barrier(barrier, ready, manifest)

    assert activation["status"] == "PASS"
    assert runtime.validate_barrier(barrier, manifest)["status"] == "PASS"
    assert len(activation["acknowledgements"]) == 7


def test_runtime_tick_rejects_drift_before_queue_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="formal-runtime:test",
        runtime_digest="c" * 64,
        config_version="runtime-v2",
        generation="generation-003",
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    monkeypatch.setenv("PANTHEON_FORMAL_RUNTIME", "1")
    monkeypatch.setenv("PANTHEON_RUNTIME_MANIFEST", str(manifest_path))
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_MANIFEST_DIGEST", manifest["manifest_digest"]
    )
    monkeypatch.setenv("PANTHEON_RUNTIME_GENERATION", manifest["generation"])
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_IDENTITY_DIGEST",
        manifest["runtime_identity_digest"],
    )
    monkeypatch.setenv(
        "PANTHEON_RUNTIME_SERVICE_LABEL", runtime.SERVICE_LABELS[1]
    )
    tampered = json.loads(manifest_path.read_text(encoding="utf-8"))
    tampered["generation"] = "generation-stale"
    manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
    marker = queue / "must-not-exist"

    with pytest.raises(runtime.RuntimeManifestError):
        runtime.validate_runtime_tick(
            runtime.SERVICE_LABELS[1],
            queue_root=queue,
            state_root=state,
            actor_root=actor,
            log_root=logs,
        )

    assert not marker.exists()


def test_rollback_identity_requires_saved_actual_control_plane_match() -> None:
    expected = {
        label: {
            "loaded": True,
            "config_digest": f"{ordinal:064x}",
            "control_identity_digest": f"{ordinal + 10:064x}",
        }
        for ordinal, label in enumerate(runtime.SERVICE_LABELS, 1)
    }
    actual = json.loads(json.dumps(expected))

    assert runtime.validate_rollback_identities(expected, actual)["status"] == "PASS"

    actual[runtime.SERVICE_LABELS[-1]]["control_identity_digest"] = "f" * 64
    with pytest.raises(runtime.RuntimeManifestError, match="ROLLBACK_FAILED"):
        runtime.validate_rollback_identities(expected, actual)


@pytest.mark.parametrize("service_label", runtime.SERVICE_LABELS)
def test_each_service_identity_mismatch_fails_before_first_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service_label: str,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="seven-service-matrix",
        runtime_digest="d" * 64,
        config_version="runtime-v2",
        generation="generation-matrix",
        uv_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    environment = {
        "PANTHEON_FORMAL_RUNTIME": "1",
        "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
        "PANTHEON_RUNTIME_IDENTITY": manifest["identity"],
        "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"],
        "PANTHEON_RUNTIME_CODE_DIGEST": manifest["runtime_digest"],
        "PANTHEON_RUNTIME_CONFIG_VERSION": manifest["config_version"],
        "PANTHEON_RUNTIME_GENERATION": manifest["generation"],
        "PANTHEON_RUNTIME_SERVICE_LABEL": service_label,
        "PANTHEON_RUNTIME_ACTOR_ROOT": manifest["actor_root"],
        "PANTHEON_RUNTIME_QUEUE_ROOT": manifest["queue_root"],
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest["publisher_state_root"],
        "PANTHEON_RUNTIME_LOG_ROOT": manifest["log_root"],
        "PANTHEON_RUNTIME_UV_EXECUTABLE": manifest["uv_executable"],
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PANTHEON_RUNTIME_CONFIG_VERSION", "stale-config")
    lane = service_label.removeprefix("com.pantheon.agy-gemini-")
    service_queue = (
        queue / "lanes" / lane
        if service_label.startswith("com.pantheon.agy-gemini-")
        and service_label != "com.pantheon.agy-gemini-coordinator"
        else queue
    )
    marker = queue / "must-not-exist"

    with pytest.raises(runtime.RuntimeManifestError, match="identity mismatch"):
        runtime.validate_runtime_tick(
            service_label,
            queue_root=service_queue,
            state_root=state,
            actor_root=actor,
            log_root=logs,
        )

    assert not marker.exists()


def _write_formal_activation_barrier(
    tmp_path: Path,
    manifest: dict[str, object],
) -> tuple[Path, Path]:
    ready = tmp_path / "ready"
    barrier = tmp_path / "activation.barrier"
    ready.mkdir()
    for label in runtime.SERVICE_LABELS:
        runtime.write_readiness_ack(ready, manifest, label)
    runtime.activate_barrier(barrier, ready, manifest)
    return ready, barrier


def _formal_barrier_exec_environment(
    manifest_path: Path,
    manifest: dict[str, object],
    label: str,
    barrier: Path,
    *,
    include_activation_token: bool = True,
) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "PANTHEON_FORMAL_RUNTIME": "1",
            "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
            "PANTHEON_RUNTIME_MANIFEST_DIGEST": str(manifest["manifest_digest"]),
            "PANTHEON_RUNTIME_IDENTITY": str(manifest["identity"]),
            "PANTHEON_RUNTIME_IDENTITY_DIGEST": str(
                manifest["runtime_identity_digest"]
            ),
            "PANTHEON_RUNTIME_CODE_DIGEST": str(manifest["runtime_digest"]),
            "PANTHEON_RUNTIME_CONFIG_VERSION": str(manifest["config_version"]),
            "PANTHEON_RUNTIME_GENERATION": str(manifest["generation"]),
            "PANTHEON_RUNTIME_SERVICE_LABEL": label,
            "PANTHEON_RUNTIME_ACTOR_ROOT": str(manifest["actor_root"]),
            "PANTHEON_RUNTIME_QUEUE_ROOT": str(manifest["queue_root"]),
            "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": str(
                manifest["publisher_state_root"]
            ),
            "PANTHEON_RUNTIME_LOG_ROOT": str(manifest["log_root"]),
        }
    )
    if include_activation_token:
        environment["PANTHEON_RUNTIME_ACTIVATION_TOKEN"] = str(barrier)
    if "python_executable" in manifest:
        environment["PANTHEON_RUNTIME_PYTHON_EXECUTABLE"] = str(
            manifest["python_executable"]
        )
    return environment


def test_barrier_exec_activation_only_acknowledges_without_preexisting_token(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    ready = tmp_path / "activation-only-ready"
    for path in (actor, queue, state, logs, ready):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="barrier-activation-only-no-pre-token",
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    barrier = tmp_path / "activation.barrier"
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "must-not-exec"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(barrier),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(ready),
            "--timeout",
            "3",
            "--activation-only",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
        ],
        env=_formal_barrier_exec_environment(
            manifest_path,
            manifest,
            label,
            barrier,
            include_activation_token=False,
        ),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        ack = ready / f"{label}.json"
        deadline = time.monotonic() + 2
        while not ack.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ack.exists()
        for other_label in runtime.SERVICE_LABELS:
            if other_label != label:
                runtime.write_readiness_ack(ready, manifest, other_label)
        runtime.activate_barrier(barrier, ready, manifest)
        stdout, stderr = process.communicate(timeout=3)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()

    assert process.returncode == 0, stderr
    assert json.loads(stdout)["activation_only"] is True
    assert not marker.exists()


@pytest.mark.parametrize("timeout_seconds", [1, 1200, 1801])
def test_barrier_exec_normal_propagates_activation_token_to_child(
    tmp_path: Path, timeout_seconds: int,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="barrier-child-token-propagation",
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    ready, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    exec_ready = tmp_path / "exec-ready"
    exec_ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    child_token = tmp_path / "child-token.txt"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(barrier),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(exec_ready),
            "--timeout",
            str(timeout_seconds),
            "--",
            sys.executable,
            "-c",
            (
                "import os; from pathlib import Path; "
                f"Path({str(child_token)!r}).write_text("
                "os.environ.get('PANTHEON_RUNTIME_ACTIVATION_TOKEN', ''), "
                "encoding='utf-8')"
            ),
        ],
        check=False,
        env=_formal_barrier_exec_environment(
            manifest_path,
            manifest,
            label,
            barrier,
            include_activation_token=False,
        ),
    )

    if timeout_seconds > 1800:
        assert completed.returncode == 64
        assert not (exec_ready / f"{label}.json").exists()
        assert not child_token.exists()
        return
    assert completed.returncode == 0
    assert (exec_ready / f"{label}.json").exists()
    assert child_token.read_text(encoding="utf-8") == str(barrier)


def test_barrier_exec_rejects_runtime_python_drift_before_ack_or_exec(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    drift_python = tmp_path / "python-manifest"
    for path in (actor, queue, state, logs):
        path.mkdir()
    drift_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    drift_python.chmod(0o755)
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="barrier-python-runtime-drift",
        python_executable=drift_python,
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    _token_ready, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    ready = tmp_path / "exec-ready"
    ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "must-not-exec"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(barrier),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(ready),
            "--timeout",
            "1",
            "--",
            str(drift_python),
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
        ],
        check=False,
        env=_formal_barrier_exec_environment(manifest_path, manifest, label, barrier),
    )

    assert completed.returncode == 78
    assert not (ready / f"{label}.json").exists()
    assert not marker.exists()


def test_barrier_exec_rejects_child_python_drift_before_ack_or_exec(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    drift_python = tmp_path / "python-child"
    for path in (actor, queue, state, logs):
        path.mkdir()
    drift_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    drift_python.chmod(0o755)
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="barrier-python-child-drift",
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    _token_ready, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    ready = tmp_path / "exec-ready"
    ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "must-not-exec"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(barrier),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(ready),
            "--timeout",
            "1",
            "--",
            str(drift_python),
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
        ],
        check=False,
        env=_formal_barrier_exec_environment(manifest_path, manifest, label, barrier),
    )

    assert completed.returncode == 78
    assert not (ready / f"{label}.json").exists()
    assert not marker.exists()


def test_barrier_exec_activation_only_acknowledges_without_child_exec(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    for path in (actor, queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="barrier-activation-only",
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    _token_ready, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    ready = tmp_path / "activation-only-ready"
    ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "must-not-exec"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(barrier),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(ready),
            "--timeout",
            "1",
            "--activation-only",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=_formal_barrier_exec_environment(manifest_path, manifest, label, barrier),
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["activation_only"] is True
    assert (ready / f"{label}.json").exists()
    assert not marker.exists()


def test_early_service_acknowledges_but_cannot_run_before_barrier(
    tmp_path: Path,
) -> None:
    actor = tmp_path / "actor"
    queue = tmp_path / "queue"
    state = tmp_path / "state"
    logs = tmp_path / "logs"
    ready = tmp_path / "ready"
    for path in (actor, queue, state, logs, ready):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor,
        queue_root=queue,
        publisher_state_root=state,
        log_root=logs,
        identity="early-service",
        runtime_digest="e" * 64,
        config_version="runtime-v2",
        generation="generation-early",
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "early-mutation"
    environment = os.environ.copy()
    environment.update(
        {
            "PANTHEON_FORMAL_RUNTIME": "1",
            "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
            "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
            "PANTHEON_RUNTIME_IDENTITY": manifest["identity"],
            "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"],
            "PANTHEON_RUNTIME_CODE_DIGEST": manifest["runtime_digest"],
            "PANTHEON_RUNTIME_CONFIG_VERSION": manifest["config_version"],
            "PANTHEON_RUNTIME_GENERATION": manifest["generation"],
            "PANTHEON_RUNTIME_SERVICE_LABEL": label,
            "PANTHEON_RUNTIME_ACTOR_ROOT": manifest["actor_root"],
            "PANTHEON_RUNTIME_QUEUE_ROOT": manifest["queue_root"],
            "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest["publisher_state_root"],
            "PANTHEON_RUNTIME_LOG_ROOT": manifest["log_root"],
        }
    )
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
            "--barrier",
            str(tmp_path / "missing.barrier"),
            "--expected-digest",
            manifest["manifest_digest"],
            "--manifest",
            str(manifest_path),
            "--service-label",
            label,
            "--ready-root",
            str(ready),
            "--timeout",
            "1",
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(marker)!r}).write_text('bad')",
        ],
        check=False,
        env=environment,
    )

    assert completed.returncode == 75
    assert (ready / f"{label}.json").exists()
    assert not marker.exists()


@pytest.mark.parametrize("activation_only,permitted", [(True, True), (False, True), (False, False)])
def test_git_identity_readiness_under_exclusive_preserves_payload_lease(
    tmp_path: Path, activation_only: bool, permitted: bool,
) -> None:
    """真 Git identity 在 installer exclusive 下可就緒；payload 仍需 shared lease。"""
    actor, head = _git_actor_repo(tmp_path)
    queue, state, logs = (tmp_path / name for name in ("queue", "state", "logs"))
    for path in (queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(
        actor_root=actor, queue_root=queue, publisher_state_root=state,
        log_root=logs, identity="real-git-exclusive-readiness", actor_head=head,
        python_executable=Path(sys.executable).resolve(strict=True),
    )
    manifest_path = tmp_path / "manifest.json"
    runtime.write_manifest(manifest_path, manifest)
    _, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    ready = tmp_path / "actual-ready"
    ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    marker = queue / "payload-with-valid-lease"
    env = _formal_barrier_exec_environment(manifest_path, manifest, label, barrier)
    env["PANTHEON_RUNTIME_ACTOR_HEAD"] = head
    env.pop("PANTHEON_RUNTIME_WORK_LEASE_FD", None)
    env.pop("PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD", None)
    payload = (
        "import os; from pathlib import Path; "
        "from scripts import pantheon_content_runtime_manifest as r; "
        "assert r.runtime_work_child_transport()['pass_fds']; "
        f"Path({str(marker)!r}).write_text('valid-shared-lease')"
    )
    command = [
        sys.executable, "-m", "scripts.pantheon_content_runtime_manifest", "barrier-exec",
        "--barrier", str(barrier), "--expected-digest", manifest["manifest_digest"],
        "--manifest", str(manifest_path), "--service-label", label,
        "--ready-root", str(ready), "--timeout", "5",
    ]
    if activation_only:
        command.append("--activation-only")
    command.extend(["--", sys.executable, "-c", payload])
    process = None
    try:
        with runtime.runtime_shutdown_lease(state):
            if permitted:
                runtime.create_shutdown_readiness_permit(
                    state, manifest, barrier=barrier, ready_root=ready,
                    labels=[label], timeout_seconds=5, owner_pid=os.getpid(),
                )
            process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 3
            ack = ready / f"{label}.json"
            while not ack.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if not permitted:
                stdout, stderr = process.communicate(timeout=2)
                assert process.returncode == 75, (stdout, stderr)
                assert not ack.exists()
            else:
                assert ack.exists(), f"readiness missing; exit={process.poll()}"
                assert not marker.exists(), "exclusive 釋放前 payload 已執行"
                if activation_only:
                    stdout, stderr = process.communicate(timeout=2)
                    assert process.returncode == 0, (stdout, stderr)
                else:
                    assert process.poll() is None
                runtime.revoke_shutdown_readiness_permit(state)
        if permitted and not activation_only:
            stdout, stderr = process.communicate(timeout=3)
            assert process.returncode == 0, (stdout, stderr)
            assert marker.read_text() == "valid-shared-lease"
        else:
            assert not marker.exists()
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.communicate(timeout=3)


def _publisher_route_plist(tmp_path):
    """沿原 Publisher 範本，固定與 Coordinator 相同的路由配置。"""
    import shutil
    from scripts import agy_seo_copy_pipeline as pipeline
    repo = Path(__file__).resolve().parents[1]
    route = pipeline.load_model_route_config(repo / "config/agy_gemini_model_routes.v1.json")
    actor = tmp_path / "actor"
    (actor / "config").mkdir(parents=True)
    shutil.copyfile(route.path, actor / "config/agy_gemini_model_routes.v1.json")
    queue, state, logs = (tmp_path / name for name in ("queue", "state", "logs"))
    for path in (queue, state, logs):
        path.mkdir()
    manifest = runtime.build_manifest(actor_root=actor, queue_root=queue,
        publisher_state_root=state, log_root=logs, identity="publisher-route-fixture")
    pin = tmp_path / f"model-route-config-{route.digest}.json"
    shutil.copyfile(route.path, pin)
    payload = plistlib.loads((repo / "ops/launchd/com.pantheon.agy-content-publisher.plist.example").read_bytes())
    fields = {"REPO_ROOT": str(actor), "QUEUE_ROOT": str(queue), "PUBLISHER_STATE_ROOT": str(state),
        "LOG_ROOT": str(logs), "RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
        "RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"], "RUNTIME_IDENTITY": manifest["identity"],
        "RUNTIME_CODE_DIGEST": manifest["runtime_digest"], "RUNTIME_CONFIG_VERSION": manifest["config_version"],
        "RUNTIME_GENERATION": manifest["generation"], "MAX_RUNS": "1"}
    raw = plistlib.dumps(payload).decode()
    for key, value in fields.items():
        raw = raw.replace("__" + key + "__", value)
    payload = plistlib.loads(raw.encode())
    payload["EnvironmentVariables"].update(AGY_GEMINI_MODEL_ROUTE_CONFIG=str(pin),
        AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST=route.digest)
    path = tmp_path / "publisher.plist"
    path.write_bytes(plistlib.dumps(payload))
    path.chmod(0o600)
    return manifest, path, route


def test_publisher_route_pin_matches_coordinator_identity(tmp_path, monkeypatch):
    from scripts import agy_seo_copy_pipeline as pipeline
    manifest, path, route = _publisher_route_plist(tmp_path)
    assert route.digest == "b1a26d51666346f91cee79b9f298cbb7b0a52cba30fe6aa08d2a6f1f5325901a"
    assert route.routes["writer"][0] == "gemini-3.5-flash"
    assert route.routes["reviewer"][0] == "gemini-3.1-flash-lite"
    assert runtime.publisher_plist_preflight(manifest, path)["status"] == "PASS"
    for key, value in plistlib.loads(path.read_bytes())["EnvironmentVariables"].items():
        monkeypatch.setenv(key, value)
    assert pipeline.model_route_config_from_environment().digest == route.digest


@pytest.mark.parametrize("defect", ["missing_path", "missing_digest", "wrong_digest", "wrong_config", "noncanonical", "missing_file"])
def test_publisher_route_pin_fails_closed(tmp_path, defect):
    manifest, path, route = _publisher_route_plist(tmp_path)
    payload = plistlib.loads(path.read_bytes())
    env = payload["EnvironmentVariables"]
    if defect == "missing_path":
        del env["AGY_GEMINI_MODEL_ROUTE_CONFIG"]
    elif defect == "missing_digest":
        del env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"]
    elif defect == "wrong_digest":
        env["AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"] = "0" * 64
    elif defect == "noncanonical":
        env["AGY_GEMINI_MODEL_ROUTE_CONFIG"] = str(tmp_path / "absent" / ".." / Path(env["AGY_GEMINI_MODEL_ROUTE_CONFIG"]).name)
    elif defect == "missing_file":
        Path(env["AGY_GEMINI_MODEL_ROUTE_CONFIG"]).unlink()
    else:
        from scripts import agy_seo_copy_pipeline as pipeline
        pin = Path(env["AGY_GEMINI_MODEL_ROUTE_CONFIG"])
        data = json.loads(pin.read_bytes())
        data["routes"]["writer"] = ["gemini-3.5-flash-lite"]
        pin.write_text(json.dumps(data))
        changed = pipeline.load_model_route_config(pin)
        other = pin.with_name(f"model-route-config-{changed.digest}.json")
        pin.rename(other)
        env.update(AGY_GEMINI_MODEL_ROUTE_CONFIG=str(other), AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST=changed.digest)
    path.write_bytes(plistlib.dumps(payload))
    with pytest.raises(runtime.RuntimeManifestError, match="model route"):
        runtime.publisher_plist_preflight(manifest, path)


def test_old_publisher_receipt_without_route_pin_remains_readable(tmp_path):
    manifest, path, _route = _publisher_route_plist(tmp_path)
    payload = plistlib.loads(path.read_bytes())
    for key in ("AGY_GEMINI_MODEL_ROUTE_CONFIG", "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST"):
        del payload["EnvironmentVariables"][key]
    path.write_bytes(plistlib.dumps(payload))
    before = path.read_bytes()
    receipt = runtime.publisher_plist_receipt(path, expected_activation_mode="normal")
    assert receipt["label"] == "com.pantheon.agy-content-publisher"
    assert receipt["manifest_digest"] == manifest["manifest_digest"]
    with pytest.raises(runtime.RuntimeManifestError, match="model route identity is incomplete"):
        runtime.publisher_plist_preflight(manifest, path)
    assert path.read_bytes() == before


def _stopped_exact_case(tmp_path, monkeypatch, fault=None):
    """用兩個獨立 actor 與 tmp 私有收據；只替換系統觀測的輸出。"""
    from scripts import pantheon_runtime_activation as a
    from scripts import pantheon_content_capacity_guard as guard

    old, head = _git_actor_repo(tmp_path)
    q, s, logs = [tmp_path / name for name in ("queue", "state", "logs")]
    for path in (q, s, logs):
        path.mkdir()
    def write(path, payload):
        a._write_private_json(path, payload)
        return a.capture_file_identity(path)

    labels = list(runtime.SERVICE_LABELS)
    producers = labels[1:-1]
    manifest = runtime.build_manifest(actor_root=old, queue_root=q, publisher_state_root=s,
        log_root=logs, identity="offline-stop", actor_head=head, uv_executable=Path(sys.executable).resolve())
    mp = tmp_path / "manifest.json"
    manifest_id = write(mp, manifest)
    _, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    env = _formal_barrier_exec_environment(mp, manifest, labels[0], barrier)
    env["PANTHEON_RUNTIME_UV_EXECUTABLE"] = manifest["uv_executable"]
    env["PANTHEON_RUNTIME_ACTOR_HEAD"] = head
    for key, value in env.items():
        if key.startswith("PANTHEON_"):
            monkeypatch.setenv(key, value)
    roots = {k: manifest[k] for k in runtime.PATH_FIELDS}
    common = {k: manifest[k] for k in ("generation", "manifest_digest", "runtime_identity_digest")}
    common.update(incident_id="capacity-fixture", owned_roots=roots, domain=f"gui/{os.getuid()}")
    plists = {label:write(tmp_path / (label + ".plist"), {"label":label}) for label in labels}
    auth = dict(schema_version=1, manifest_file=manifest_id, barrier=a.capture_file_identity(barrier),
                generation=manifest["generation"], manifest_digest=manifest["manifest_digest"],
                runtime_identity_digest=manifest["runtime_identity_digest"])
    def action_base(path, cohort):
        return dict(common, schema_version=1, receipt_path=str(path), labels=cohort,
                    authority=dict(auth, plists={k:plists[k] for k in cohort}))

    journal = dict(schema_version=1, status="DRAINED", processes={}, groups=[], active=[],
                   resample_required=False, seen_labels=[])
    resume_path = q / "resume.json"
    source = q / ".resume.json.verification-processes.json"
    write(source, journal)
    resume = write(resume_path, dict(action_base(resume_path, producers), status="STARTED",
        action="capacity-resume", started_labels=producers, attempted_labels=producers, process_journal_path=str(source)))
    def stop(path, cohort):
        jp = path.with_name(f".{path.name}.processes.json")
        write(jp, journal)
        drain = dict(status="DRAINED", active=[], seen_labels=[], journal=str(jp))
        data = dict(action_base(path, cohort), action="capacity-stop", status="STOPPED",
                    stopped_labels=cohort, services={k:{"post_stop":{"topology":"ABSENT"}} for k in cohort},
                    process_journal_path=str(jp),
                    process_drain=dict(before_bootout=drain, after_bootout=drain))
        if cohort == producers:
            data["prior_lineage"] = dict(resume_action_receipt=resume, process_journal_path=str(source))
            if fault == "lineage":
                data["prior_lineage"]["resume_action_receipt"] = {}
            if fault == "roots":
                data["owned_roots"] = dict(roots, actor_root=str(s))
            if fault == "cohort":
                write(source, dict(journal, groups=[19]))
            if fault == "drain":
                write(jp, dict(journal, status="OBSERVED"))
        return write(path, data)
    rollback_id = stop(q / "rollback.json", producers)
    guard_id = stop(tmp_path / "guard-stop.json", labels[-1:])
    incident = dict(common, **{k:auth[k] for k in ("barrier","manifest_file")}, schema_version=2,
        status="OPERATOR_REQUIRED", owned_labels=producers, stop_targets=producers, stopped_by_guard=producers,
        attempts_started=1, max_attempts=1, automatic_recovery_authorized=False, healthy_samples=4,
        attempted_labels=producers, started_labels=producers, resume_action_receipt=resume,
        plists={k:plists[k] for k in labels[:-1]})
    sid = write(q / "capacity-guard-state.json", dict(status="OPERATOR_REQUIRED", recovery_incident=incident))
    proof = tmp_path / "all-stop.json"
    pin = write(proof, dict(incident_id=common["incident_id"], status="STOPPED", all_absent=True,
        all_disabled=True, guard_state_unchanged=True, plists_unchanged=True, labels=labels, plists=plists,
        state_identity=sid, previous_completed_rollback=rollback_id, guard_action=guard_id))["sha256"]
    if fault == "drift":
        write(q / "rollback.json", {"status":"STOPPED"})
    if fault == "token":
        monkeypatch.setenv("PANTHEON_RUNTIME_ACTIVATION_TOKEN", str(mp))
    seen = []
    real_run = subprocess.run
    def system(argv, **kwargs):
        if Path(argv[0]).name != "launchctl":
            return real_run(argv, **kwargs)
        (fd,) = kwargs["pass_fds"]
        assert int(kwargs["env"]["PANTHEON_RUNTIME_WORK_LEASE_FD"]) == fd
        assert os.path.samestat(os.fstat(fd), (s / "runtime-work.lock").stat())
        domain = common["domain"]
        if argv[1:] == ["print-disabled", domain]:
            disabled = labels[:-1] if fault == "enabled" else labels
            output = "disabled services = {\n" + "".join(f'"{k}" => true\n' for k in disabled) + "}\n"
            return subprocess.CompletedProcess(argv, 0, output, "")
        assert argv[1] == "print" and argv[2] in [domain + "/" + label for label in labels]
        seen.append(argv[2].split("/")[-1])
        code = 0 if fault == "reappeared" and seen[-1] == labels[-1] else 113
        return subprocess.CompletedProcess(argv, code, "", "")
    monkeypatch.setattr(subprocess, "run", system)
    monkeypatch.setattr(guard, "_host_capacity_sample", lambda path:dict(capacity_available=True,
        disk_total_bytes=100*1024**3, admission_available_bytes=0 if fault=="capacity" else 80*1024**3))
    return q, s, proof, pin, seen


def test_stopped_exact_shared_lease(tmp_path, monkeypatch):
    q, s, proof, pin, seen = _stopped_exact_case(tmp_path, monkeypatch)
    before = (q / "capacity-guard-state.json").read_bytes()
    with pytest.raises(runtime.RuntimeManifestError):
        runtime._validate_stopped_exact(q, s, proof, pin)
    for run in ("first-run", "second-run"):
        with runtime.stopped_exact_publish_lease(q, s, run, proof, pin):
            assert runtime.runtime_work_pass_fds()
            with pytest.raises(runtime.RuntimeWorkBusy):
                with runtime.runtime_work_lease(s):
                    pytest.fail("普通 formal 入口仍應停線")
    assert seen == list(runtime.SERVICE_LABELS) * 2
    assert (q / "capacity-guard-state.json").read_bytes() == before
    assert not runtime.runtime_work_pass_fds()


@pytest.mark.parametrize("fault", ["roots","lineage","drain","cohort","drift","enabled","reappeared","token","capacity","digest","exclusive"])
def test_stopped_exact_rejects_before_transaction(tmp_path, monkeypatch, fault):
    q, s, proof, pin, _ = _stopped_exact_case(tmp_path, monkeypatch, fault)
    from contextlib import nullcontext
    from scripts.pantheon_runtime_activation import RuntimeActivationError
    with runtime.runtime_shutdown_lease(s) if fault == "exclusive" else nullcontext():
        with pytest.raises((runtime.RuntimeManifestError, RuntimeActivationError)):
            with runtime.stopped_exact_publish_lease(q, s, "a-run", proof, "f"*64 if fault=="digest" else pin):
                pytest.fail("不完整證據不得准入")
