"""原barrier-exec收到matching permit後，原Guard拒絕即排空，不跑payload。"""
from pathlib import Path
import json, os, signal, subprocess, sys
from scripts import pantheon_content_runtime_manifest as runtime
from test_pantheon_content_runtime_manifest import _formal_barrier_exec_environment, _write_formal_activation_barrier


def test_pending_guard_wrapper_acknowledges_then_exits_without_payload(tmp_path):
    actor, queue, state, logs = [tmp_path / x for x in ("actor", "queue", "state", "logs")]
    for path in (actor, queue, state, logs): path.mkdir()
    manifest = runtime.build_manifest(actor_root=actor, queue_root=queue, publisher_state_root=state,
        log_root=logs, identity="pending-original-guard", python_executable=Path(sys.executable).resolve())
    mp = tmp_path / "manifest.json"
    runtime.write_manifest(mp, manifest)
    _, barrier = _write_formal_activation_barrier(tmp_path, manifest)
    ready = tmp_path / "wrapper-ready"
    ready.mkdir()
    label = runtime.SERVICE_LABELS[1]
    current = queue / "capacity-guard-state.json"
    current.write_text(json.dumps({"schema_version": 2, "status": "OPERATOR_REQUIRED"}))
    current.chmod(0o600)
    before = current.read_bytes()
    marker = tmp_path / "payload-ran"
    env = _formal_barrier_exec_environment(mp, manifest, label, barrier, include_activation_token=False)
    argv = [sys.executable, "-B", "-m", "scripts.pantheon_content_runtime_manifest", "barrier-exec",
        "--barrier", str(barrier), "--expected-digest", manifest["manifest_digest"], "--manifest", str(mp),
        "--service-label", label, "--ready-root", str(ready), "--timeout", "1200", "--", sys.executable,
        "-c", "from pathlib import Path; Path(" + repr(str(marker)) + ").touch()"]
    with runtime.runtime_shutdown_lease(state, timeout_seconds=1):
        runtime.create_shutdown_readiness_permit(state, manifest, barrier=barrier, ready_root=ready,
            labels=[label], timeout_seconds=10, owner_pid=os.getpid())
        child = subprocess.Popen(argv, cwd=Path(runtime.__file__).resolve().parents[1], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            try: child.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                raise AssertionError("matching ACK/barrier後仍等Guard，原finalizer無法排空")
            assert child.returncode == 75
            assert (ready / (label + ".json")).is_file()
            assert not marker.exists() and current.read_bytes() == before
        finally:
            if child.poll() is None: os.killpg(child.pid, signal.SIGKILL)
            child.communicate(timeout=3)
            runtime.revoke_shutdown_readiness_permit(state)
