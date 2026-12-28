#!/usr/bin/env python3
"""建立並驗證 Pantheon 四軌共用 runtime identity manifest。"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import errno
import fcntl
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, ParamSpec, TypeVar


SCHEMA_VERSION = 2
REGRESSION_ID = "REG-PANTHEON-CROSS-ACTOR-PATH-IDENTITY-001"
SERVICE_LABELS = (
    "com.pantheon.agy-content-publisher",
    "com.pantheon.agy-gemini-coordinator",
    "com.pantheon.agy-gemini-new",
    "com.pantheon.agy-gemini-rewrite",
    "com.pantheon.agy-gemini-i18n-new",
    "com.pantheon.agy-gemini-i18n-rewrite",
    "com.pantheon.content-capacity-guard",
)
PATH_FIELDS = ("actor_root", "queue_root", "publisher_state_root", "log_root")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SHA1_PATTERN = re.compile(r"^[0-9a-f]{40}$")
GENERATION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PUBLISHER_EXACT_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
SHUTDOWN_READINESS_PERMIT_NAME = ".runtime-shutdown-readiness-permit.json"
POSTBOOT_CAPACITY_INCIDENT = "capacity-e6c3fc8f048ccfd65d62"
FAILED_RESUME_CAPACITY_INCIDENT = "capacity-9cda989bd741e1446ef5"
RESTART_RESERVE_CAPACITY_INCIDENT = "capacity-027ad7125d0cc3455ca1"
JA503_CAPACITY_INCIDENT = "capacity-2e2ad5a55b8d8aa215de"
COORDINATOR_CAPACITY_INCIDENT = "capacity-39ecdc79a038aed61607"
EB1B_CAPACITY_INCIDENT = "capacity-eb1b61f8c43fe1412da6"
FF9_CAPACITY_INCIDENT = "capacity-ff9cfaa8650168b57669"


class RuntimeManifestError(ValueError):
    """共用 runtime manifest 不完整或 identity 漂移。"""


class RuntimeWorkBusy(RuntimeManifestError):
    """停機持有獨占 lease；入口尚未開始受保護工作。"""


_WORK_LEASE: ContextVar[int | None] = ContextVar("runtime_work_lease", default=None)
_WORK_LEASE_ROOT: ContextVar[Path | None] = ContextVar("runtime_work_lease_root", default=None)
_SHUTDOWN_LEASE: ContextVar[int | None] = ContextVar(
    "runtime_shutdown_lease", default=None
)
_P = ParamSpec("_P")
_R = TypeVar("_R")


def _verify_work_lease(fd: int, path: Path) -> None:
    held, current = os.fstat(fd), path.lstat()
    if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
            or current.st_nlink != 1
            or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)):
        raise RuntimeManifestError("runtime work lease identity drift")


def _sync_attended_capacity_recovery(
    state_path: Path, descriptor: int, original: os.stat_result, incident: dict[str, Any]
) -> None:
    """恢復者可能在 rename 後中止。由准入者確認同一份收據已耐久。"""
    proof = incident.get("attended_recovery")
    services = proof.get("services") if isinstance(proof, dict) else None
    processes = proof.get("process_boundary") if isinstance(proof, dict) else None
    observation = processes.get("observation") if isinstance(processes, dict) else None
    plists = incident.get("plists")
    terminal_window = incident.get("incident_id") == ATTENDED_CAPACITY_INCIDENT
    current_handoff = terminal_window or incident.get("incident_id") in {
        FAILED_RESUME_CAPACITY_INCIDENT, RESTART_RESERVE_CAPACITY_INCIDENT, JA503_CAPACITY_INCIDENT, EB1B_CAPACITY_INCIDENT, COORDINATOR_CAPACITY_INCIDENT, FF9_CAPACITY_INCIDENT}
    expected_result = "ATTENDED_FAILED_RESUME_HANDOFF" if current_handoff else "ATTENDED_POSTBOOT_RECONCILED"
    if terminal_window:
        expected_result = "ATTENDED_D648_TERMINAL_HANDOFF"
    if incident.get("incident_id") == RESTART_RESERVE_CAPACITY_INCIDENT:
        expected_result = "ATTENDED_RESTART_RESERVE_HANDOFF"
    if incident.get("incident_id") == JA503_CAPACITY_INCIDENT:
        expected_result = "ATTENDED_JA503_HANDOFF"
    if incident.get("incident_id") == EB1B_CAPACITY_INCIDENT:
        expected_result = "ATTENDED_DEFERRED_STOP_POSTBOOT_HANDOFF"
    if incident.get("incident_id") == COORDINATOR_CAPACITY_INCIDENT:
        expected_result = "ATTENDED_COORDINATOR_HANDOFF"
    if incident.get("incident_id") == FF9_CAPACITY_INCIDENT:
        expected_result = "ATTENDED_FF9_ORDINARY_HANDOFF"
    if current_handoff:
        # 沿用原 helper 的同事故權威與換版 proof；不另設放行開關。
        try:
            from scripts import pantheon_capacity_stop_handoff as handoff
            _, identity, snapshot, sealed = handoff._read_state(state_path.parent)
            if (sealed != incident or snapshot["status"] != "PASS"
                    or (identity["device"], identity["inode"]) != (original.st_dev, original.st_ino)):
                raise RuntimeWorkBusy("capacity handoff receipt changed")
            plan = proof["handoff"]["plan"]
            target = handoff.activation.load_action_receipt(Path(plan["manifest"]["path"]))
            handoff._handoff_matches(proof, target)
        except (ImportError, RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            raise RuntimeWorkBusy("capacity handoff evidence is incomplete") from error
    if not (
        incident.get("status") == "RECOVERED"
        and (incident.get("incident_id") == POSTBOOT_CAPACITY_INCIDENT or current_handoff)
        and incident.get("automatic_recovery_authorized") is False
        and incident.get("recovery_result") == expected_result
        and isinstance(proof, dict)
        and proof.get("status") == "VERIFIED"
        and isinstance(proof.get("before"), dict)
        and proof["before"].get("path") == str(state_path)
        and SHA256_PATTERN.fullmatch(str(proof["before"].get("sha256", "")))
        and (proof.get("original_journal_sha256") is None
             if incident.get("incident_id") == EB1B_CAPACITY_INCIDENT
             else SHA256_PATTERN.fullmatch(str(proof.get("original_journal_sha256", ""))))
        and type(proof.get("boot_epoch")) is int
        and proof["boot_epoch"] > 0
        and isinstance(services, dict)
        and set(services) == set(SERVICE_LABELS)
        and isinstance(plists, dict)
        and set(plists) == set(SERVICE_LABELS[:-1])
        and all(isinstance(plist, dict) and isinstance(plist.get("path"), str) for plist in plists.values())
        and isinstance(processes, dict)
        and processes.get("status") == "OBSERVED"
        and processes.get("active") == []
        and processes.get("resample_required") is False
        and isinstance(observation, dict)
        and observation.get("status") == "OBSERVED"
        and observation.get("active") == []
        and observation.get("resample_required") is False
        and isinstance(observation.get("processes"), dict)
        and isinstance(observation.get("groups"), list)
        and isinstance(observation.get("seen_labels"), list)
        and type(observation.get("sampled_at")) in (int, float)
        and type(incident.get("updated_epoch")) in (int, float)
        and proof["boot_epoch"] <= observation["sampled_at"] <= incident["updated_epoch"] <= 1_000_000_000_000
        and incident.get("pre_stop_services", {}).get(SERVICE_LABELS[0], {}).get("topology")
        == ("LOADED" if current_handoff else "UNKNOWN")
    ):
        raise RuntimeWorkBusy("attended capacity recovery evidence is incomplete")
    for label, service in services.items():
        plist = plists.get(label)
        if label == SERVICE_LABELS[-1]:
            plist = {"path": str(Path(plists[SERVICE_LABELS[0]]["path"]).with_name(f"{label}.plist"))}
        coalitions = service.get("coalitions") if isinstance(service, dict) else None
        if not (
            isinstance(plist, dict) and isinstance(plist.get("path"), str)
            and isinstance(service, dict) and service.get("states") == ["not running"]
            and service.get("pids") == [] and service.get("paths") == [plist["path"]]
            and isinstance(coalitions, dict) and set(coalitions) == {"resource", "jetsam"}
            and all(type(value) is int and value > 0 for value in coalitions.values())
        ):
            raise RuntimeWorkBusy("attended capacity recovery service evidence is incomplete")
    directory = os.open(state_path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
        os.fsync(directory)
        current = os.stat(state_path.name, dir_fd=directory, follow_symlinks=False)
        parent = state_path.parent.lstat()
        pinned_parent = os.fstat(directory)
        if (
            (original.st_dev, original.st_ino, original.st_size, original.st_mtime_ns, original.st_ctime_ns)
            != (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns)
            or (parent.st_dev, parent.st_ino) != (pinned_parent.st_dev, pinned_parent.st_ino)
        ):
            raise RuntimeWorkBusy("capacity recovery receipt changed during durable admission")
    finally:
        os.close(directory)


ATTENDED_CAPACITY_INCIDENT = "capacity-d648a1fae8121bce88a8"
D648_TARGET_NAME = "d648-ordinary-manifest.json"


def _attended_window_fields(window: str) -> tuple[int, int, str, int, int]:
    if not isinstance(window, str) or not re.fullmatch(
        r"[0-9]{1,20}:[0-9]{1,20}:[0-9a-f]{64}:[0-9]{10}:[0-9]{10}(?::capacity-[0-9a-f]{20})?", window
    ):
        raise RuntimeManifestError("attended capacity window is invalid")
    device, inode, digest, start, end = window.split(":")[:5]
    opened, expires = int(start), int(end)
    if not 0 < expires - opened <= 7200:
        raise RuntimeManifestError("attended capacity window duration is invalid")
    return int(device), int(inode), digest, opened, expires


@contextmanager
def _attended_lock_file(window: str, state_root: Path, *, create: bool) -> Iterator[int]:
    """固定目錄與私有鎖檔的 inode。讀者只開既有檔，永不取得獨占鎖。"""
    _canonical_directory(state_root, "attended capacity state root")
    directory = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != os.getuid() or parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise RuntimeManifestError("attended capacity state root ownership or permissions are unsafe")
        name = ".attended-capacity-" + hashlib.sha256(window.encode("ascii")).hexdigest() + ".lock"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY
        fd = os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            _verify_work_lease(fd, state_root / name)
            if (stat.S_IMODE(os.fstat(fd).st_mode) != 0o600
                    or not os.path.samestat(parent, state_root.lstat())):
                raise RuntimeManifestError("attended capacity lock identity changed")
            if create:
                os.fsync(fd)
                os.fsync(directory)
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(directory)


@contextmanager
def hold_attended_capacity_window(window: str, state_root: Path) -> Iterator[None]:
    """每個完整窗口只可認領一次。離開時關閉描述符，保留已用窗口。"""
    _, _, _, opened, expires = _attended_window_fields(window)
    if not opened <= time.time() < expires:
        raise RuntimeWorkBusy("attended capacity window is closed")
    with _attended_lock_file(window, state_root, create=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def attended_capacity_window_open(window: str, state_root: Path) -> bool:
    _, _, _, opened, expires = _attended_window_fields(window)
    try:
        with _attended_lock_file(window, state_root, create=False) as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError as error:
                return error.errno == errno.EWOULDBLOCK and opened <= time.time() < expires
    except (OSError, RuntimeManifestError):
        pass
    return False


def validate_attended_capacity_window(
    window: str, queue_root: Path, state_root: Path, *, require_open: bool = True
) -> dict[str, Any]:
    """認領權杖綁定的事故；舊格式僅相容原 d648，資格與原收據不變。"""
    device, inode, digest, opened, expires = _attended_window_fields(window)
    fields = window.split(":")
    expected_incident = fields[5] if len(fields) == 6 else ATTENDED_CAPACITY_INCIDENT
    if require_open and not opened <= time.time() < expires:
        raise RuntimeWorkBusy("attended capacity window is closed")
    if not queue_root.is_absolute() or not state_root.is_absolute():
        raise RuntimeManifestError("attended capacity paths are invalid")
    path = queue_root / "capacity-guard-state.json"
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            before = os.fstat(stream.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                    or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                    or (before.st_dev, before.st_ino) != (device, inode)):
                raise RuntimeWorkBusy("attended capacity receipt identity changed")
            raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
                raise RuntimeWorkBusy("attended capacity receipt bytes changed")
            receipt = json.loads(raw)
            after = path.lstat()
            if (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns) != (
                device, inode, before.st_mtime_ns, before.st_ctime_ns
            ):
                raise RuntimeWorkBusy("attended capacity receipt changed during read")
    except RuntimeWorkBusy:
        raise
    except (OSError, ValueError) as error:
        raise RuntimeManifestError("attended capacity receipt is unreadable") from error
    incident = receipt.get("recovery_incident") if isinstance(receipt, dict) else None
    if (not isinstance(incident, dict) or receipt.get("status") != "OPERATOR_REQUIRED"
            or receipt.get("reasons") != [] or receipt.get("growth_streak") != 0
            or receipt.get("high_growth_streak") != 0
            or incident.get("incident_id") != expected_incident
            or incident.get("status") != "OPERATOR_REQUIRED"
            or incident.get("recovery_failure") != "restart_measurement_outside_reserve"
            or incident.get("authorization_blocker") != "partial_recovery_rollback_unknown"
            or incident.get("automatic_recovery_authorized") is not False
            or incident.get("rollback_action_receipt") is not None
            or incident.get("rollback") != {"status": "ROLLBACK_UNKNOWN",
                "reason": "runtime_shutdown_lease_unavailable", "services": {}}
            or os.path.lexists(state_root / "push-outcome-unresolved.json")):
        raise RuntimeWorkBusy("attended capacity incident is not eligible")
    if require_open and not attended_capacity_window_open(window, state_root):
        raise RuntimeWorkBusy("attended capacity window is closed")
    return {"status": "ATTENDED_CAPACITY_WINDOW", "incident_id": expected_incident,
            "incident_status": "OPERATOR_REQUIRED", "expires_epoch": expires, "sha256": digest}


def _configured_attended_capacity_manifest() -> dict[str, Any] | None:
    """只有既有正式 manifest 宣告的窗口可成為 admission 權威。"""
    path = Path(os.environ.get("PANTHEON_RUNTIME_MANIFEST", ""))
    if not path.is_absolute():
        return None
    try:
        declared = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(declared, dict) or "attended_capacity_window" not in declared:
        return None
    expected = os.environ.get("PANTHEON_RUNTIME_MANIFEST_DIGEST", "")
    if not SHA256_PATTERN.fullmatch(expected):
        raise RuntimeManifestError("attended capacity manifest digest is missing")
    manifest = load_manifest(path, expected)
    if (manifest.get("attended_capacity_window") != declared["attended_capacity_window"]
            or os.environ.get("PANTHEON_RUNTIME_GENERATION") != manifest["generation"]
            or os.environ.get("PANTHEON_RUNTIME_IDENTITY_DIGEST") != manifest["runtime_identity_digest"]
            or os.environ.get("PANTHEON_RUNTIME_QUEUE_ROOT") != manifest["queue_root"]
            or os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT") != manifest["publisher_state_root"]):
        raise RuntimeManifestError("attended capacity manifest authority changed")
    return manifest


def _assert_capacity_stop_not_pending(*, allow_recovery_probe: bool = False) -> bool | None:
    """Guard 已持久化待停機時，拒絕新的正式工作入口。"""
    if os.environ.get("PANTHEON_FORMAL_RUNTIME") != "1" or os.environ.get(
        "PANTHEON_RUNTIME_SERVICE_LABEL"
    ) == "com.pantheon.content-capacity-guard":
        return
    manifest = _configured_attended_capacity_manifest()
    if manifest is not None:
        if os.environ.get("PANTHEON_RUNTIME_SERVICE_LABEL") not in SERVICE_LABELS[:-1]:
            raise RuntimeManifestError("attended capacity service is not registered")
        validate_attended_capacity_window(manifest["attended_capacity_window"],
            Path(manifest["queue_root"]), Path(manifest["publisher_state_root"]))
        return
    queue_root = os.environ.get("PANTHEON_RUNTIME_QUEUE_ROOT")
    if not queue_root:
        return
    state_path = Path(queue_root) / "capacity-guard-state.json"
    if not state_path.is_absolute():
        raise RuntimeManifestError("capacity guard state path is invalid")
    try:
        descriptor = os.open(state_path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError as error:
        raise RuntimeManifestError("capacity guard state is unreadable") from error
    try:
        held, current = os.fstat(descriptor), state_path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or held.st_uid != os.getuid()
            or held.st_nlink != 1
            or stat.S_IMODE(held.st_mode) != 0o600
            or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)
        ):
            raise RuntimeManifestError("capacity guard state identity is untrusted")
        with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
            receipt = json.load(stream)
            status = receipt.get("status")
        incident = receipt.get("recovery_incident")
        if status == "PASS" and isinstance(incident, dict) and (
            incident.get("recovery_result") in {"ATTENDED_POSTBOOT_RECONCILED", "ATTENDED_FAILED_RESUME_HANDOFF"}
            or "attended_recovery" in incident
            or incident.get("incident_id") in {
                POSTBOOT_CAPACITY_INCIDENT, FAILED_RESUME_CAPACITY_INCIDENT, ATTENDED_CAPACITY_INCIDENT,
                RESTART_RESERVE_CAPACITY_INCIDENT, JA503_CAPACITY_INCIDENT, EB1B_CAPACITY_INCIDENT, COORDINATOR_CAPACITY_INCIDENT, FF9_CAPACITY_INCIDENT}
        ):
            if incident.get("incident_id") == ATTENDED_CAPACITY_INCIDENT:
                try:
                    plan = incident["attended_recovery"]["handoff"]["plan"]
                    bound = (plan["manifest"]["path"], plan["manifest_digest"], plan["state_root"])
                except (KeyError, TypeError) as error:
                    raise RuntimeWorkBusy("terminal handoff proof is incomplete") from error
                if bound != (os.environ.get("PANTHEON_RUNTIME_MANIFEST"),
                             os.environ.get("PANTHEON_RUNTIME_MANIFEST_DIGEST"),
                             os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT")):
                    raise RuntimeWorkBusy("terminal handoff belongs to another installed manifest")
            _sync_attended_capacity_recovery(state_path, descriptor, held, incident)
    except RuntimeWorkBusy:
        raise
    except (OSError, ValueError, AttributeError) as error:
        raise RuntimeManifestError("capacity guard state is unreadable") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if status in {"STOPPING", "STOP_FAILED", "OPERATOR_REQUIRED", "ROLLBACK_IN_PROGRESS"}:
        raise RuntimeWorkBusy("capacity stop is unresolved; new work is closed")
    if status in {"RECOVERY_PENDING", "RECOVERY_IN_PROGRESS", "RECOVERY_VERIFYING"}:
        # 啟動探測只核對程式身分與 barrier；恢復驗證完成之前禁止領取真實工作。
        if allow_recovery_probe:
            return True
        raise RuntimeWorkBusy("capacity recovery is unverified; new work is closed")
    return False


@contextmanager
def _shared_runtime_lock(state_root: Path) -> Iterator[int]:
    """跨 generation 共用同一 inode；正常工作共享，停機獨占。"""
    if _SHUTDOWN_LEASE.get() is not None:
        raise RuntimeManifestError("runtime work lease cannot nest under shutdown lease")
    if not state_root.is_absolute() or state_root.resolve(strict=True) != state_root:
        raise RuntimeManifestError("runtime work lease state root is invalid")
    path = state_root / "runtime-work.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    context_token = None
    root_token = None
    try:
        _verify_work_lease(fd, path)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeWorkBusy("runtime shutdown holds work exclusion") from error
        _verify_work_lease(fd, path)
        context_token = _WORK_LEASE.set(fd)
        root_token = _WORK_LEASE_ROOT.set(state_root)
        yield fd
    finally:
        if root_token is not None:
            _WORK_LEASE_ROOT.reset(root_token)
        if context_token is not None:
            _WORK_LEASE.reset(context_token)
        # fork/dup/pass_fds 共享 lock；LOCK_UN 會提早解除仍活著的後代。
        os.close(fd)


@contextmanager
def runtime_work_lease(state_root: Path) -> Iterator[int]:
    with _shared_runtime_lock(state_root) as fd:
        _assert_capacity_stop_not_pending()
        yield fd


def _stop_proof(ok: bool, field: str) -> None:
    if not ok:
        raise RuntimeManifestError(f"停止交接證據不符：{field}")


def _pinned_action(identity: dict[str, Any]) -> dict[str, Any]:
    from scripts import pantheon_runtime_activation as activation

    _stop_proof(activation.file_identity_matches(identity), "收據身分")
    path = Path(identity["path"])
    raw = path.read_bytes()
    _stop_proof(hashlib.sha256(raw).hexdigest() == identity["sha256"], "收據內容")
    payload = json.loads(raw)
    _stop_proof(isinstance(payload, dict), "收據格式")
    return payload


def _stopped_launchctl_read(command: list[str]) -> subprocess.CompletedProcess[str]:
    """全停快照只讀同一 gui domain 的七個 label，子程序沿用目前 SH。"""
    domain = f"gui/{os.getuid()}"
    targets = {f"{domain}/{label}" for label in SERVICE_LABELS}
    permitted = command == ["launchctl", "print-disabled", domain] or (
        len(command) == 3 and command[:2] == ["launchctl", "print"] and command[2] in targets
    )
    _stop_proof(permitted and _WORK_LEASE.get() is not None, "唯讀服務觀測")
    return subprocess.run(["/bin/launchctl", *command[1:]], capture_output=True, text=True,
                          timeout=10, **runtime_work_child_transport())


def _checked_action_scope(item, cohort, incident, plists):
    from scripts import pantheon_runtime_activation as a

    _stop_proof(item["schema_version"] == a.ACTION_RECEIPT_SCHEMA_VERSION
                and item["owned_roots"] == incident["owned_roots"] and sorted(item["labels"]) == sorted(cohort)
                and item["domain"] == f"gui/{os.getuid()}" and all(item[k] == incident[k] for k in
                    ("incident_id", "generation", "manifest_digest", "runtime_identity_digest")), "action 範圍")
    authority = item["authority"]
    _stop_proof(authority["schema_version"] == 1 and all(authority[k] == incident[k] for k in
                ("manifest_file", "barrier", "generation", "manifest_digest", "runtime_identity_digest"))
                and authority["plists"] == {k: plists[k] for k in cohort}, "action 權威")
    a._assert_static_authority(authority, labels=sorted(cohort))


def _validate_stopped_exact(queue: Path, state: Path, proof: Path, digest: str) -> dict[str, Any]:
    """限已持有本程序 SH；從固定全停收據沿原身分逐一回讀。"""
    from scripts import pantheon_content_capacity_guard as guard
    from scripts import pantheon_runtime_activation as a

    fd = _WORK_LEASE.get()
    _stop_proof(fd is not None and _WORK_LEASE_ROOT.get() == state, "工作租約")
    _verify_work_lease(fd, state / "runtime-work.lock")
    _stop_proof(proof.is_absolute() and proof.resolve(strict=True) == proof, "全停收據路徑")
    identity = a.capture_file_identity(proof)
    _stop_proof(identity["sha256"] == digest, "全停摘要")
    stop = _pinned_action(identity)
    labels = set(SERVICE_LABELS)
    producers = set(SERVICE_LABELS[1:-1])
    _stop_proof(stop["status"] == "STOPPED" and set(stop["labels"]) == labels
                and all(stop[k] is True for k in ("all_absent", "all_disabled",
                        "guard_state_unchanged", "plists_unchanged")), "全停")
    _stop_proof(stop["state_identity"]["path"] == str(queue / "capacity-guard-state.json"), "queue")
    previous = _pinned_action(stop["state_identity"])
    incident, error = guard._load_open_recovery_incident(previous, queue / "capacity-guard-state.json")
    _stop_proof(not error and incident and incident["status"] == "OPERATOR_REQUIRED"
                and incident["incident_id"] == stop["incident_id"]
                and incident["automatic_recovery_authorized"] is False
                and incident["attempts_started"] == incident["max_attempts"] == 1
                and set(incident["owned_labels"]) == producers, "原事故與額度")
    roots = incident["owned_roots"]
    _stop_proof(roots["queue_root"] == str(queue) and roots["publisher_state_root"] == str(state),
                "停止時的資料目錄")
    # 此處核對歷史服務身分；執行發布的新 actor 由 CLI 另驗 git/expected 契約。
    _stop_proof(os.environ.get("PANTHEON_RUNTIME_MANIFEST") == incident["manifest_file"]["path"]
                and os.environ.get("PANTHEON_RUNTIME_ACTIVATION_TOKEN") == incident["barrier"]["path"],
                "歷史 manifest/token")
    runtime = validate_runtime_tick(SERVICE_LABELS[0], queue_root=queue, state_root=state,
                                    actor_root=Path(roots["actor_root"]), log_root=Path(roots["log_root"]))
    _stop_proof(runtime["status"] == "PASS" and all(runtime[k] == incident[k] for k in
                ("generation", "manifest_digest", "runtime_identity_digest")), "歷史 runtime")
    plists = stop["plists"]
    _stop_proof(set(plists) == labels and all(a.file_identity_matches(v) for v in plists.values())
                and set(incident["plists"]) == labels - {SERVICE_LABELS[-1]}
                and all(plists[k] == v for k, v in incident["plists"].items()), "服務 plist")
    resume_id = incident["resume_action_receipt"]
    resume = _pinned_action(resume_id)
    _stop_proof(resume["status"] == "STARTED" and resume["action"] == "capacity-resume"
                and set(resume["attempted_labels"]) == set(resume["started_labels"]) == producers
                and resume["receipt_path"] == resume_id["path"] and Path(resume_id["path"]).parent == queue, "resume")
    _checked_action_scope(resume, producers, incident, plists)
    for field, cohort in (("previous_completed_rollback", producers), ("guard_action", {SERVICE_LABELS[-1]})):
        action_id = stop[field]
        action = _pinned_action(action_id)
        _stop_proof(action["receipt_path"] == action_id["path"] and action["action"] == "capacity-stop"
                    and action["status"] == "STOPPED" and set(action["stopped_labels"]) == cohort,
                    "canonical stop")
        _checked_action_scope(action, cohort, incident, plists)
        _stop_proof(set(action["services"]) == cohort and all(
            action["services"][k]["post_stop"]["topology"] == "ABSENT" for k in cohort), "停止觀測")
        path = Path(action_id["path"])
        journal = path.with_name(f".{path.name}.processes.json")
        _stop_proof(action["process_journal_path"] == str(journal), "停止 journal")
        for phase in ("before_bootout", "after_bootout"):
            drain = action["process_drain"][phase]
            _stop_proof(drain["status"] == "DRAINED" and drain["active"] == []
                        and drain["journal"] == str(journal), phase)
        record = a.load_action_receipt(journal)
        _stop_proof(record["schema_version"] == 1 and journal.stat().st_mtime_ns <= action_id["mtime_ns"],
                    "排空 journal 已改變")
        _stop_proof(record["status"] == "DRAINED" and record["active"] == []
                    and record["resample_required"] is False, "排空終態")
        if field == "previous_completed_rollback":
            source = Path(resume_id["path"])
            source = source.with_name(f".{source.name}.verification-processes.json")
            _stop_proof(path.parent == queue and action["prior_lineage"]["resume_action_receipt"] == resume_id
                        and action["prior_lineage"]["process_journal_path"] == resume["process_journal_path"]
                        == str(source), "resume 血緣")
            prior = a.load_action_receipt(source)
            _stop_proof(prior["schema_version"] == 1 and source.stat().st_mtime_ns <= action_id["mtime_ns"]
                        and prior["status"] in {"OBSERVED", "DRAINED"}
                        and set(prior["groups"]) <= set(record["groups"])
                        and set(prior["seen_labels"]) <= set(record["seen_labels"])
                        and all(isinstance(v["birth"], list) and len(v["birth"]) == 2
                                and v["birth"] == record["processes"][k]["birth"]
                                for k, v in prior["processes"].items()), "程序 cohort")
    _stop_proof(a.read_disabled_service_labels(SERVICE_LABELS, runner=_stopped_launchctl_read) == labels
                and a.verify_services_absent(SERVICE_LABELS, runner=_stopped_launchctl_read)[0], "即時停用與 absence")
    sample = guard._host_capacity_sample(queue)
    _stop_proof(sample["capacity_available"] is True and sample["disk_total_bytes"] > 0
                and sample["admission_available_bytes"] - guard.DEFAULT_PROJECTED_BYTES
                >= max(guard.HOST_RESERVE_MIN_BYTES, (sample["disk_total_bytes"] + 9) // 10),
                "即時容量")
    return runtime


@contextmanager
def stopped_exact_publish_lease(queue: Path, state: Path, run_id: str, proof: Path, digest: str):
    _stop_proof(PUBLISHER_EXACT_RUN_ID_PATTERN.fullmatch(run_id) and SHA256_PATTERN.fullmatch(digest)
                and os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1", "formal exact")
    with _shared_runtime_lock(state):
        try:
            receipt = _validate_stopped_exact(queue, state, proof, digest)
        except (KeyError, TypeError, OSError, json.JSONDecodeError) as error:
            raise RuntimeManifestError("不支援或不完整的停止交接證據") from error
        yield receipt


def _runtime_lock_observation(path: Path) -> dict[str, Any]:
    """逾時時只讀該鎖的開檔程序；未證明持鎖時保留為 opener，不臆稱根因。"""
    try:
        result = subprocess.run(["/usr/sbin/lsof", "-Fpcfl", str(path)],
                                capture_output=True, text=True, timeout=2, check=False)
        rows: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for line in result.stdout.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                current = {"pid": int(line[1:]), "command": None, "locks": []}
                rows.append(current)
            elif current is not None and line.startswith("c"):
                current["command"] = line[1:]
            elif current is not None and line.startswith("l"):
                current["locks"].append(line[1:])
        return {"status": "OBSERVED" if result.returncode in (0, 1) else "UNKNOWN",
                "path": str(path), "openers": rows[:64], "returncode": result.returncode}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {"status": "UNKNOWN", "path": str(path), "error": type(error).__name__}


@contextmanager
def runtime_shutdown_lease(
    state_root: Path,
    *,
    timeout_seconds: float = 5.0,
    poll_seconds: float = 0.05,
) -> Iterator[int]:
    """取得 bounded 獨占 mutation lease；禁止由 shared lease 原地升級。"""
    if _WORK_LEASE.get() is not None or os.environ.get(
        "PANTHEON_RUNTIME_WORK_LEASE_FD"
    ) is not None:
        raise RuntimeManifestError(
            "runtime shutdown lease cannot upgrade an active shared work lease"
        )
    if _SHUTDOWN_LEASE.get() is not None:
        raise RuntimeManifestError("runtime shutdown lease is already held")
    if (
        not state_root.is_absolute()
        or state_root.resolve(strict=True) != state_root
        or timeout_seconds < 0
        or timeout_seconds > 300
        or poll_seconds <= 0
        or poll_seconds > 1
    ):
        raise RuntimeManifestError("runtime shutdown lease arguments are invalid")
    path = state_root / "runtime-work.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    context_token = None
    deadline = time.monotonic() + timeout_seconds
    try:
        _verify_work_lease(fd, path)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    busy = RuntimeWorkBusy("runtime work did not quiesce before shutdown deadline")
                    busy.lock_observation = _runtime_lock_observation(path)
                    raise busy from error
                time.sleep(min(poll_seconds, max(0.0, deadline - time.monotonic())))
        _verify_work_lease(fd, path)
        context_token = _SHUTDOWN_LEASE.set(fd)
        yield fd
    finally:
        if context_token is not None:
            _SHUTDOWN_LEASE.reset(context_token)
        os.close(fd)


def assert_runtime_shutdown_lease(state_root: Path) -> None:
    """讓 mutation helper 驗證自己仍位於同一個獨占 control seam。"""
    fd = _SHUTDOWN_LEASE.get()
    if fd is None:
        inherited = os.environ.get("PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD")
        if inherited is None:
            raise RuntimeManifestError("runtime shutdown lease is not held")
        try:
            fd = int(inherited)
        except ValueError as error:
            raise RuntimeManifestError(
                "runtime shutdown lease descriptor is invalid"
            ) from error
    try:
        _verify_work_lease(fd, state_root / "runtime-work.lock")
    except OSError as error:
        raise RuntimeManifestError("runtime shutdown lease is unavailable") from error
    # 獨立 open 的 FD 必須被既有 LOCK_EX 擋住；單有相同 inode 的 FD 不算授權。
    probe_fd = os.open(state_root / "runtime-work.lock", os.O_RDWR | os.O_NOFOLLOW)
    try:
        _verify_work_lease(probe_fd, state_root / "runtime-work.lock")
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise RuntimeManifestError("runtime shutdown lease is not exclusive")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeManifestError("runtime shutdown lease is not owned") from error
    finally:
        os.close(probe_fd)


def shutdown_readiness_permit_path(state_root: Path) -> Path:
    if not state_root.is_absolute() or state_root.resolve(strict=True) != state_root:
        raise RuntimeManifestError("readiness permit state root is invalid")
    return state_root / SHUTDOWN_READINESS_PERMIT_NAME


def create_shutdown_readiness_permit(
    state_root: Path,
    manifest: dict[str, Any],
    *,
    barrier: Path,
    ready_root: Path,
    labels: list[str],
    timeout_seconds: float,
    owner_pid: int,
    before_write: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """installer 持 exclusive lease 時，僅授權 matching wrapper 寫 readiness。"""
    assert_runtime_shutdown_lease(state_root)
    if (
        Path(str(manifest.get("publisher_state_root", ""))) != state_root
        or not barrier.is_absolute()
        or not ready_root.is_absolute()
        or not labels
        or len(labels) != len(set(labels))
        or any(label not in activation_service_labels(manifest) for label in labels)
        or not 1 <= timeout_seconds <= 300
        or owner_pid <= 1
    ):
        raise RuntimeManifestError("readiness permit arguments are invalid")
    lock_path = state_root / "runtime-work.lock"
    metadata = lock_path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_nlink != 1
    ):
        raise RuntimeManifestError("readiness permit lock identity is invalid")
    now = time.time()
    payload = {
        "schema_version": 1,
        "status": "ACTIVE",
        "nonce": secrets.token_hex(16),
        "owner_uid": os.getuid(),
        "owner_pid": owner_pid,
        "created_epoch": now,
        "expires_epoch": now + timeout_seconds,
        "state_root": str(state_root),
        "lock_device": metadata.st_dev,
        "lock_inode": metadata.st_ino,
        "manifest_digest": manifest.get("manifest_digest"),
        "runtime_identity_digest": manifest.get("runtime_identity_digest"),
        "generation": manifest.get("generation"),
        "barrier_path": str(barrier),
        "ready_root": str(ready_root),
        "labels": labels,
    }
    path = shutdown_readiness_permit_path(state_root)
    if before_write is not None:
        # 先讓既有交易封存精確 nonce；封存失敗不得建立 permit。
        before_write({**payload, "labels": list(payload["labels"])})
    write_manifest(path, payload)
    if _read_private_json(path, "readiness permit writeback failed") != payload:
        raise RuntimeManifestError("readiness permit writeback mismatch")
    return payload


def validate_shutdown_readiness_permit(
    state_root: Path,
    manifest: dict[str, Any],
    *,
    barrier: Path,
    ready_root: Path,
    service_label: str,
) -> dict[str, Any]:
    """permit 只放行 readiness；不授權 payload 或一般 protected I/O。"""
    path = shutdown_readiness_permit_path(state_root)
    payload = _read_private_json(path, "shutdown readiness permit is unavailable")
    lock = (state_root / "runtime-work.lock").lstat()
    owner_pid = payload.get("owner_pid")
    if type(owner_pid) is not int or owner_pid <= 1:
        raise RuntimeManifestError("shutdown readiness permit owner is invalid")
    try:
        os.kill(owner_pid, 0)
    except OSError as error:
        raise RuntimeManifestError("shutdown readiness permit owner is gone") from error
    if (
        payload.get("schema_version") != 1
        or payload.get("status") != "ACTIVE"
        or payload.get("owner_uid") != os.getuid()
        or not isinstance(payload.get("nonce"), str)
        or len(str(payload.get("nonce"))) != 32
        or type(payload.get("created_epoch")) not in {int, float}
        or type(payload.get("expires_epoch")) not in {int, float}
        or float(payload["created_epoch"]) > time.time()
        or time.time() >= float(payload["expires_epoch"])
        or float(payload["expires_epoch"]) - float(payload["created_epoch"]) > 300
        or payload.get("state_root") != str(state_root)
        or payload.get("lock_device") != lock.st_dev
        or payload.get("lock_inode") != lock.st_ino
        or payload.get("manifest_digest") != manifest.get("manifest_digest")
        or payload.get("runtime_identity_digest")
        != manifest.get("runtime_identity_digest")
        or payload.get("generation") != manifest.get("generation")
        or payload.get("barrier_path") != str(barrier)
        or payload.get("ready_root") != str(ready_root)
        or not isinstance(payload.get("labels"), list)
        or service_label not in payload["labels"]
        or service_label not in activation_service_labels(manifest)
        or any(label not in activation_service_labels(manifest) for label in payload["labels"])
    ):
        raise RuntimeManifestError("shutdown readiness permit identity mismatch")
    return payload


def revoke_shutdown_readiness_permit(state_root: Path) -> None:
    assert_runtime_shutdown_lease(state_root)
    path = shutdown_readiness_permit_path(state_root)
    if not path.exists() and not path.is_symlink():
        return
    _read_private_json(path, "shutdown readiness permit is invalid")
    path.unlink()


def runtime_work_pass_fds() -> tuple[int, ...]:
    """只供明示接入的 subprocess 接點使用；不代表任意後代皆會繼承。"""
    fd = _WORK_LEASE.get()
    if fd is None:
        inherited = os.environ.get("PANTHEON_RUNTIME_WORK_LEASE_FD")
        if inherited is None:
            return ()
        try:
            fd = int(inherited)
        except ValueError as error:
            raise RuntimeManifestError("runtime work lease descriptor is invalid") from error
        root = Path(os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", ""))
        if not root.is_absolute():
            raise RuntimeManifestError("runtime work lease state root is invalid")
        _verify_work_lease(fd, root / "runtime-work.lock")
    else:
        root = _WORK_LEASE_ROOT.get()
        if root is None:
            raise RuntimeManifestError("runtime work lease state root is missing")
        _verify_work_lease(fd, root / "runtime-work.lock")
    return (fd,)


def runtime_work_child_transport(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """僅傳遞既有 lease；驗證明示 binding，複製環境且不改全域狀態。"""
    try:
        lease_fds = runtime_work_pass_fds()
    except OSError as error:
        # caller 的一般 I/O fallback 不可吞掉 lease binding 拒絕。
        raise RuntimeManifestError("runtime work lease descriptor is unavailable") from error
    if not lease_fds:
        if os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1":
            raise RuntimeManifestError("formal runtime child requires work lease")
        if env is not None and "PANTHEON_RUNTIME_WORK_LEASE_FD" in env:
            raise RuntimeManifestError("child runtime work lease has no parent binding")
        return {} if env is None else {"env": dict(env)}
    root = _WORK_LEASE_ROOT.get()
    if root is None:
        root = Path(os.environ["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"])
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise RuntimeManifestError("runtime work lease state root is invalid")
    child_env = dict(os.environ if env is None else env)
    # 外層仍開啟的同 inode FD 可重綁至當前 scope；不同 lease 不可靜默覆蓋。
    for binding in (os.environ, child_env):
        bound_root = binding.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT")
        if bound_root is not None and bound_root != str(root):
            raise RuntimeManifestError("child runtime work lease state binding differs")
        bound_fd = binding.get("PANTHEON_RUNTIME_WORK_LEASE_FD")
        if bound_fd is not None:
            try:
                _verify_work_lease(int(bound_fd), root / "runtime-work.lock")
            except (ValueError, OSError) as error:
                raise RuntimeManifestError("child runtime work lease descriptor binding differs") from error
    child_env["PANTHEON_RUNTIME_WORK_LEASE_FD"] = str(lease_fds[0])
    child_env["PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"] = str(root)
    return {"pass_fds": lease_fds, "env": child_env}


def with_runtime_work_lease(operation: Callable[_P, _R]) -> Callable[_P, _R]:
    """既有 formal caller 的薄 lifetime 邊界；不移動各 caller 的 mutation 鎖。"""
    @wraps(operation)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        if os.environ.get("PANTHEON_FORMAL_RUNTIME") != "1":
            return operation(*args, **kwargs)
        root = Path(os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", ""))
        with runtime_work_lease(root):
            return operation(*args, **kwargs)
    return guarded


def _canonical_directory(path: Path, field: str) -> str:
    if not path.is_absolute():
        raise RuntimeManifestError(f"{field} must be absolute")
    if not path.exists() or not path.is_dir():
        raise RuntimeManifestError(f"{field} is missing")
    resolved = path.resolve(strict=True)
    if path != resolved:
        raise RuntimeManifestError(f"{field} must use its canonical realpath")
    if path.is_symlink():
        raise RuntimeManifestError(f"{field} must not be a symlink alias")
    return str(resolved)


def _canonical_executable(path: Path, field: str) -> str:
    if not path.is_absolute():
        raise RuntimeManifestError(f"{field} must be absolute")
    if not path.exists() or not path.is_file():
        raise RuntimeManifestError(f"{field} is missing")
    resolved = path.resolve(strict=True)
    if path != resolved:
        raise RuntimeManifestError(f"{field} must use its canonical realpath")
    if path.is_symlink() or not os.access(resolved, os.X_OK):
        raise RuntimeManifestError(f"{field} must be an executable regular file")
    return str(resolved)


def _resolve_executable_reference(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeManifestError(f"{field} is missing")
    path = Path(value)
    if not path.is_absolute():
        raise RuntimeManifestError(f"{field} must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise RuntimeManifestError(f"{field} is missing") from error
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        raise RuntimeManifestError(f"{field} must be an executable regular file")
    return str(resolved)


def _git_output(repo: Path, *args: str) -> str:
    # bootstrap 在 installer exclusive 下只核對 identity；禁止 Git optional 寫入。
    if args not in (("rev-parse", "--show-toplevel"), ("rev-parse", "HEAD"), ("status", "--porcelain")):
        raise RuntimeManifestError("actor git validation command is not read-only")
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        # 已有 shared FD 仍驗證並傳遞；唯讀核對不另要求取得 shared lease。
        transport = (
            runtime_work_child_transport(environment)
            if runtime_work_pass_fds()
            else {"env": environment}
        )
        completed = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            text=True,
            **transport,
        )
    except OSError as error:
        raise RuntimeManifestError("actor git validation failed") from error
    if completed.returncode != 0:
        raise RuntimeManifestError("actor git command failed")
    return completed.stdout.strip()


def _validate_actor_head(actor_root: Path, expected_head: str) -> None:
    try:
        toplevel = Path(
            _git_output(actor_root, "rev-parse", "--show-toplevel")
        ).resolve(strict=True)
    except RuntimeManifestError as error:
        if str(error) == "actor git validation failed":
            raise
        raise RuntimeManifestError("actor root must be a git worktree") from error
    if toplevel != actor_root:
        raise RuntimeManifestError("actor root must be a git worktree")
    actual_head = _git_output(actor_root, "rev-parse", "HEAD")
    if actual_head != expected_head:
        raise RuntimeManifestError("runtime actor head drift")
    if _git_output(actor_root, "status", "--porcelain") != "":
        raise RuntimeManifestError("runtime actor worktree is dirty")


PUBLISHER_GUARD_SCOPE = "publisher_guard"
PUBLISHER_PAUSED_SCOPE = "publisher_paused"
PUBLISHER_PAUSED_LABELS = tuple(label for label in SERVICE_LABELS if label != SERVICE_LABELS[0])
PUBLISHER_GUARD_LABELS = (
    "com.pantheon.agy-content-publisher",
    "com.pantheon.content-capacity-guard",
)


def activation_service_labels(manifest: dict[str, Any]) -> tuple[str, ...]:
    """沿既有 scope 封定啟用集合；發布暫停只啟用五個 producer 與 Guard。"""
    if "activation_scope" not in manifest:
        return SERVICE_LABELS
    if manifest["activation_scope"] == PUBLISHER_GUARD_SCOPE:
        return PUBLISHER_GUARD_LABELS
    if manifest["activation_scope"] == PUBLISHER_PAUSED_SCOPE:
        return PUBLISHER_PAUSED_LABELS
    raise RuntimeManifestError("runtime activation scope is invalid")


def _manifest_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _runtime_identity_digest(payload: dict[str, Any]) -> str:
    identity = {
        "schema_version": payload["schema_version"],
        "identity": payload["identity"],
        "runtime_digest": payload["runtime_digest"],
        "config_version": payload["config_version"],
        "generation": payload["generation"],
        **{field: payload[field] for field in PATH_FIELDS},
    }
    for field in ("actor_head", "python_executable", "uv_executable", "activation_scope", "attended_capacity_window"):
        if field in payload:
            identity[field] = payload[field]
    return _manifest_digest(identity)


def build_manifest(
    *,
    actor_root: Path,
    queue_root: Path,
    publisher_state_root: Path,
    log_root: Path,
    identity: str,
    runtime_digest: str | None = None,
    config_version: str = "runtime-v2",
    generation: str = "legacy-generation",
    actor_head: str | None = None,
    python_executable: Path | None = None,
    uv_executable: Path | None = None,
    activation_scope: str | None = None,
    attended_capacity_window: str | None = None,
) -> dict[str, Any]:
    if not identity or identity.strip() != identity:
        raise RuntimeManifestError("identity is required")
    effective_runtime_digest = runtime_digest or hashlib.sha256(
        identity.encode("utf-8")
    ).hexdigest()
    if SHA256_PATTERN.fullmatch(effective_runtime_digest) is None:
        raise RuntimeManifestError("runtime digest must be exact sha256")
    if not config_version or config_version.strip() != config_version:
        raise RuntimeManifestError("config version is required")
    if GENERATION_PATTERN.fullmatch(generation) is None:
        raise RuntimeManifestError("generation is invalid")
    payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "regression_id": REGRESSION_ID,
        "identity": identity,
        "runtime_digest": effective_runtime_digest,
        "config_version": config_version,
        "generation": generation,
        "owner_uid": os.stat(actor_root).st_uid,
        "actor_root": _canonical_directory(actor_root, "actor_root"),
        "queue_root": _canonical_directory(queue_root, "queue_root"),
        "publisher_state_root": _canonical_directory(
            publisher_state_root, "publisher_state_root"
        ),
        "log_root": _canonical_directory(log_root, "log_root"),
        "service_labels": list(SERVICE_LABELS),
    }
    if activation_scope is not None:
        payload["activation_scope"] = activation_scope
        activation_service_labels(payload)
    if attended_capacity_window is not None:
        _attended_window_fields(attended_capacity_window)
        if activation_scope is not None or actor_head is None:
            raise RuntimeManifestError("attended capacity requires a sealed full actor")
        payload["attended_capacity_window"] = attended_capacity_window
    if actor_head is not None:
        if SHA1_PATTERN.fullmatch(actor_head) is None:
            raise RuntimeManifestError("actor head must be exact git sha")
        payload["actor_head"] = actor_head
    if python_executable is not None:
        payload["python_executable"] = _canonical_executable(
            python_executable,
            "python_executable",
        )
    if uv_executable is not None:
        payload["uv_executable"] = _canonical_executable(
            uv_executable,
            "uv_executable",
        )
    payload["runtime_identity_digest"] = _runtime_identity_digest(payload)
    payload["manifest_digest"] = _manifest_digest(payload)
    return payload


def write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temporary = Path(name)
    try:
        os.fchmod(descriptor, 0o600)
        body = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
        os.write(descriptor, body)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def load_manifest(
    path: Path,
    expected_digest: str | None = None,
    *,
    expected_python_executable: Path | None = None,
    expected_uv_executable: Path | None = None,
) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError) as error:
        raise RuntimeManifestError("runtime manifest is unavailable") from error
    if not isinstance(payload, dict):
        raise RuntimeManifestError("runtime manifest must be an object")
    digest = str(payload.pop("manifest_digest", ""))
    if payload.get("schema_version") != SCHEMA_VERSION or digest != _manifest_digest(payload):
        raise RuntimeManifestError("runtime manifest digest mismatch")
    if expected_digest is not None and digest != expected_digest:
        raise RuntimeManifestError("runtime manifest expected digest mismatch")
    payload["manifest_digest"] = digest
    if "attended_capacity_window" in payload:
        _attended_window_fields(payload["attended_capacity_window"])
        if "activation_scope" in payload or "actor_head" not in payload:
            raise RuntimeManifestError("attended capacity requires a sealed full actor")
    for field in PATH_FIELDS:
        if _canonical_directory(Path(str(payload.get(field, ""))), field) != payload[field]:
            raise RuntimeManifestError(f"{field} identity mismatch")
    if payload.get("service_labels") != list(SERVICE_LABELS):
        raise RuntimeManifestError("service label allowlist mismatch")
    if SHA256_PATTERN.fullmatch(str(payload.get("runtime_digest", ""))) is None:
        raise RuntimeManifestError("runtime digest is invalid")
    if GENERATION_PATTERN.fullmatch(str(payload.get("generation", ""))) is None:
        raise RuntimeManifestError("runtime generation is invalid")
    activation_service_labels(payload)
    actor_root = Path(str(payload["actor_root"]))
    if "actor_head" in payload:
        actor_head = str(payload["actor_head"])
        if SHA1_PATTERN.fullmatch(actor_head) is None:
            raise RuntimeManifestError("runtime actor head is invalid")
        _validate_actor_head(actor_root, actor_head)
    if "python_executable" in payload:
        if _canonical_executable(
            Path(str(payload["python_executable"])),
            "python_executable",
        ) != payload["python_executable"]:
            raise RuntimeManifestError("runtime python executable mismatch")
    if expected_python_executable is not None and "python_executable" in payload:
        expected_python = _canonical_executable(
            expected_python_executable,
            "expected_python_executable",
        )
        if payload["python_executable"] != expected_python:
            raise RuntimeManifestError("runtime python executable drift")
    if "uv_executable" in payload:
        if _canonical_executable(
            Path(str(payload["uv_executable"])),
            "uv_executable",
        ) != payload["uv_executable"]:
            raise RuntimeManifestError("runtime uv executable mismatch")
    if expected_uv_executable is not None and "uv_executable" in payload:
        expected_uv = _canonical_executable(
            expected_uv_executable,
            "expected_uv_executable",
        )
        if payload["uv_executable"] != expected_uv:
            raise RuntimeManifestError("runtime uv executable drift")
    identity_digest = str(payload.get("runtime_identity_digest", ""))
    if identity_digest != _runtime_identity_digest(payload):
        raise RuntimeManifestError("runtime identity digest mismatch")
    return payload


def receipt_for_label(manifest: dict[str, Any], label: str) -> dict[str, Any]:
    if label not in activation_service_labels(manifest):
        raise RuntimeManifestError("service label is not registered")
    receipt = {
        "label": label,
        "service_label": label,
        "identity": manifest["identity"],
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "runtime_digest": manifest["runtime_digest"],
        "config_version": manifest["config_version"],
        "generation": manifest["generation"],
        **{field: manifest[field] for field in PATH_FIELDS},
    }
    for field in ("actor_head", "python_executable", "uv_executable"):
        if field in manifest:
            receipt[field] = manifest[field]
    return receipt


def validate_receipts(
    manifest: dict[str, Any], receipts: list[dict[str, Any]]
) -> dict[str, Any]:
    allowed = set(activation_service_labels(manifest))
    seen: set[str] = set()
    for receipt in receipts:
        label = str(receipt.get("label", ""))
        if label not in allowed or label in seen:
            raise RuntimeManifestError("receipt label is missing, duplicated, or unregistered")
        seen.add(label)
        expected = receipt_for_label(manifest, label)
        for field, value in expected.items():
            if receipt.get(field) != value:
                raise RuntimeManifestError(f"{label} {field} mismatch")
    if seen != allowed:
        raise RuntimeManifestError("runtime receipts are incomplete")
    return {"status": "PASS", "manifest_digest": manifest["manifest_digest"]}


def plist_receipt(
    path: Path,
    *,
    expected_activation_mode: str = "normal",
) -> dict[str, Any]:
    if expected_activation_mode not in {"normal", "activation-only"}:
        raise RuntimeManifestError("unsupported activation mode")
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise RuntimeManifestError("plist must be an absolute regular file")
    canonical = path.resolve(strict=True)
    if canonical != path or os.stat(canonical).st_uid != os.getuid():
        raise RuntimeManifestError("plist canonical realpath or owner mismatch")
    if stat.S_IMODE(os.stat(canonical).st_mode) != 0o600:
        raise RuntimeManifestError("plist mode must be 0600")
    try:
        with canonical.open("rb") as stream:
            payload = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException) as error:
        raise RuntimeManifestError("plist is unreadable") from error
    environment = payload.get("EnvironmentVariables")
    if not isinstance(environment, dict):
        raise RuntimeManifestError("plist runtime environment is missing")
    receipt = {
        "label": payload.get("Label"),
        "service_label": environment.get("PANTHEON_RUNTIME_SERVICE_LABEL"),
        "identity": environment.get("PANTHEON_RUNTIME_IDENTITY"),
        "manifest_digest": environment.get("PANTHEON_RUNTIME_MANIFEST_DIGEST"),
        "runtime_identity_digest": environment.get(
            "PANTHEON_RUNTIME_IDENTITY_DIGEST"
        ),
        "runtime_digest": environment.get("PANTHEON_RUNTIME_CODE_DIGEST"),
        "config_version": environment.get("PANTHEON_RUNTIME_CONFIG_VERSION"),
        "generation": environment.get("PANTHEON_RUNTIME_GENERATION"),
        "actor_root": environment.get("PANTHEON_RUNTIME_ACTOR_ROOT"),
        "queue_root": environment.get("PANTHEON_RUNTIME_QUEUE_ROOT"),
        "publisher_state_root": environment.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT"),
        "log_root": environment.get("PANTHEON_RUNTIME_LOG_ROOT"),
        "plist_realpath": str(canonical),
    }
    optional_environment_fields = {
        "actor_head": "PANTHEON_RUNTIME_ACTOR_HEAD",
        "python_executable": "PANTHEON_RUNTIME_PYTHON_EXECUTABLE",
        "uv_executable": "PANTHEON_RUNTIME_UV_EXECUTABLE",
    }
    for field, environment_name in optional_environment_fields.items():
        if environment_name in environment:
            receipt[field] = environment[environment_name]
    arguments = payload.get("ProgramArguments")
    activation_only_argument = False
    if isinstance(arguments, list):
        try:
            child_separator_index = arguments.index("--")
        except ValueError:
            child_separator_index = len(arguments)
        activation_only_argument = "--activation-only" in arguments[:child_separator_index]
    if expected_activation_mode == "normal" and activation_only_argument:
        raise RuntimeManifestError("plist activation mode mismatch")
    if expected_activation_mode == "activation-only" and not activation_only_argument:
        raise RuntimeManifestError("plist activation mode mismatch")
    receipt["activation_mode"] = (
        "activation-only" if activation_only_argument else "normal"
    )
    if "python_executable" in receipt:
        if not isinstance(arguments, list) or len(arguments) <= 17:
            raise RuntimeManifestError("plist python_executable arguments are incomplete")
        separator_index = 16
        if len(arguments) > 17 and arguments[16] == "--activation-only":
            separator_index = 17
        if arguments[1:4] != [
            "-m",
            "scripts.pantheon_content_runtime_manifest",
            "barrier-exec",
        ] or len(arguments) <= separator_index + 1 or arguments[separator_index] != "--":
            raise RuntimeManifestError("plist barrier-exec arguments are invalid")
        outer_python = _resolve_executable_reference(
            arguments[0],
            "plist python_executable",
        )
        child_python = _resolve_executable_reference(
            arguments[separator_index + 1],
            "plist python_executable",
        )
        expected_python = _resolve_executable_reference(
            receipt["python_executable"],
            "plist python_executable",
        )
        if outer_python != expected_python or child_python != expected_python:
            raise RuntimeManifestError("plist python_executable mismatch")
        receipt["program_python_executable"] = outer_python
        receipt["barrier_child_python_executable"] = child_python
    if payload.get("WorkingDirectory") != receipt["actor_root"]:
        raise RuntimeManifestError("plist working directory actor mismatch")
    return receipt


def aggregate_plist_preflight(
    manifest: dict[str, Any],
    plist_paths: list[Path],
    *,
    expected_activation_mode: str = "normal",
) -> dict[str, Any]:
    receipts = [
        plist_receipt(path, expected_activation_mode=expected_activation_mode)
        for path in plist_paths
    ]
    result = validate_receipts(
        manifest,
        [{key: value for key, value in receipt.items() if key != "plist_realpath"} for receipt in receipts],
    )
    return {**result, "receipts": receipts}


def _plist_payload(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            payload = plistlib.load(stream)
    except (OSError, plistlib.InvalidFileException) as error:
        raise RuntimeManifestError("plist is unreadable") from error
    if not isinstance(payload, dict):
        raise RuntimeManifestError("plist is unreadable")
    return payload


def _single_argument_value(arguments: list[Any], name: str) -> str:
    positions = [index for index, value in enumerate(arguments) if value == name]
    if len(positions) != 1:
        raise RuntimeManifestError(f"publisher plist {name} contract mismatch")
    index = positions[0]
    if index + 1 >= len(arguments) or type(arguments[index + 1]) is not str:
        raise RuntimeManifestError(f"publisher plist {name} contract mismatch")
    return arguments[index + 1]


def publisher_plist_preflight(
    manifest: dict[str, Any],
    plist_path: Path,
    *,
    expected_exact_run_id: str | None = None,
    require_no_exact_run_id: bool = False,
    require_model_route_pin: bool = True,
) -> dict[str, Any]:
    """驗證 staged Publisher normal plist 的單筆 bounded contract。"""
    label = "com.pantheon.agy-content-publisher"
    receipt = publisher_plist_receipt(
        plist_path,
        expected_activation_mode="normal",
    )
    expected = receipt_for_label(manifest, label)
    if any(receipt.get(field) != value for field, value in expected.items()):
        raise RuntimeManifestError("publisher plist identity mismatch")

    # 新 target 預設嚴格；舊 cohort 僅允許兩個欄位皆缺席，半套／漂移仍驗。
    from scripts.agy_seo_copy_pipeline import load_model_route_config

    environment = _plist_payload(plist_path)["EnvironmentVariables"]
    if require_model_route_pin or any(key in environment for key in (
        "AGY_GEMINI_MODEL_ROUTE_CONFIG", "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST",
    )):
        route_path = Path(str(environment.get("AGY_GEMINI_MODEL_ROUTE_CONFIG") or ""))
        route_digest = str(environment.get("AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST") or "")
        if not route_path.is_absolute() or SHA256_PATTERN.fullmatch(route_digest) is None:
            raise RuntimeManifestError("publisher model route identity is incomplete")
        try:
            source = load_model_route_config(
                Path(manifest["actor_root"]) / "config/agy_gemini_model_routes.v1.json"
            )
            pinned = load_model_route_config(route_path)
        except ValueError as error:
            raise RuntimeManifestError("publisher model route config is unavailable") from error
        if (
            route_path != pinned.path or route_path.is_symlink()
            or route_path.name != f"model-route-config-{route_digest}.json"
            or pinned.digest != route_digest or source.digest != route_digest
        ):
            raise RuntimeManifestError("publisher model route identity mismatch")

    exact_run_id = str(receipt["exact_run_id"])
    if expected_exact_run_id is not None and exact_run_id != expected_exact_run_id:
        raise RuntimeManifestError("publisher plist exact-run-id receipt mismatch")
    if require_no_exact_run_id and exact_run_id:
        raise RuntimeManifestError("publisher plist exact-run-id receipt mismatch")
    return {
        "status": "PASS",
        "label": label,
        "manifest_digest": manifest["manifest_digest"],
        "generation": manifest["generation"],
        "max_runs": receipt["max_runs"],
        "exact_run_id": exact_run_id,
        "plist_realpath": receipt["plist_realpath"],
    }


def publisher_plist_receipt(
    plist_path: Path,
    *,
    expected_activation_mode: str,
) -> dict[str, Any]:
    """驗證 Publisher plist 結構，不把舊 live cohort 綁到下一代 manifest。"""
    label = "com.pantheon.agy-content-publisher"
    receipt = plist_receipt(
        plist_path,
        expected_activation_mode=expected_activation_mode,
    )
    if receipt.get("label") != label or receipt.get("service_label") != label:
        raise RuntimeManifestError("publisher plist label mismatch")
    payload = _plist_payload(plist_path)
    arguments = payload.get("ProgramArguments")
    if not isinstance(arguments, list):
        raise RuntimeManifestError("publisher plist arguments are invalid")
    try:
        separator = arguments.index("--")
    except ValueError as error:
        raise RuntimeManifestError("publisher plist arguments are invalid") from error
    expected_separator = 17 if expected_activation_mode == "activation-only" else 16
    outer = arguments[:separator]
    if (
        separator != expected_separator
        or outer[1:4]
        != ["-m", "scripts.pantheon_content_runtime_manifest", "barrier-exec"]
        or outer[4::2][:6]
        != [
            "--barrier",
            "--expected-digest",
            "--manifest",
            "--service-label",
            "--ready-root",
            "--timeout",
        ]
        or any(type(value) is not str or not value for value in outer[5::2][:6])
        or outer[11] != label
        or (
            expected_activation_mode == "activation-only"
            and outer[16] != "--activation-only"
        )
    ):
        raise RuntimeManifestError("publisher plist barrier-exec arguments are invalid")
    child = arguments[separator + 1 :]
    if len(child) < 3 or child[1:3] != ["-m", "scripts.agy_content_publisher"]:
        raise RuntimeManifestError("publisher plist child command mismatch")
    max_runs = _single_argument_value(child, "--max-runs")
    if max_runs != "1":
        raise RuntimeManifestError("publisher-only activation requires max-runs=1")
    exact_positions = [
        index for index, value in enumerate(child) if value == "--exact-run-id"
    ]
    exact_run_id = ""
    if len(exact_positions) > 1:
        raise RuntimeManifestError("publisher plist exact-run-id contract mismatch")
    if exact_positions:
        index = exact_positions[0]
        if index + 1 >= len(child) or type(child[index + 1]) is not str:
            raise RuntimeManifestError("publisher plist exact-run-id contract mismatch")
        exact_run_id = child[index + 1]
        if PUBLISHER_EXACT_RUN_ID_PATTERN.fullmatch(exact_run_id) is None:
            raise RuntimeManifestError("publisher plist exact-run-id contract mismatch")
    return {
        **receipt,
        "max_runs": max_runs,
        "exact_run_id": exact_run_id,
    }


def validate_runtime_tick(
    service_label: str,
    *,
    queue_root: Path,
    state_root: Path,
    actor_root: Path | None = None,
    log_root: Path | None = None,
    require_activation_token: bool = True,
) -> dict[str, Any]:
    """正式服務每次 tick 在任何 queue/state I/O 前驗證 runtime identity。"""
    if os.environ.get("PANTHEON_FORMAL_RUNTIME") != "1":
        return {"status": "SKIPPED", "service_label": service_label}
    manifest_path = Path(os.environ.get("PANTHEON_RUNTIME_MANIFEST", ""))
    expected_digest = os.environ.get("PANTHEON_RUNTIME_MANIFEST_DIGEST", "")
    expected_generation = os.environ.get("PANTHEON_RUNTIME_GENERATION", "")
    expected_identity_digest = os.environ.get(
        "PANTHEON_RUNTIME_IDENTITY_DIGEST", ""
    )
    configured_label = os.environ.get("PANTHEON_RUNTIME_SERVICE_LABEL", "")
    if (
        not manifest_path.is_absolute()
        or SHA256_PATTERN.fullmatch(expected_digest) is None
        or GENERATION_PATTERN.fullmatch(expected_generation) is None
        or SHA256_PATTERN.fullmatch(expected_identity_digest) is None
        or configured_label != service_label
    ):
        raise RuntimeManifestError("formal runtime environment is incomplete")
    manifest = load_manifest(manifest_path, expected_digest)
    expected_environment = {
        "PANTHEON_RUNTIME_SERVICE_LABEL": service_label,
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": manifest["manifest_digest"],
        "PANTHEON_RUNTIME_IDENTITY": manifest["identity"],
        "PANTHEON_RUNTIME_IDENTITY_DIGEST": manifest["runtime_identity_digest"],
        "PANTHEON_RUNTIME_CODE_DIGEST": manifest["runtime_digest"],
        "PANTHEON_RUNTIME_CONFIG_VERSION": manifest["config_version"],
        "PANTHEON_RUNTIME_GENERATION": manifest["generation"],
        "PANTHEON_RUNTIME_ACTOR_ROOT": manifest["actor_root"],
        "PANTHEON_RUNTIME_QUEUE_ROOT": manifest["queue_root"],
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": manifest["publisher_state_root"],
        "PANTHEON_RUNTIME_LOG_ROOT": manifest["log_root"],
    }
    for field, environment_name in (
        ("actor_head", "PANTHEON_RUNTIME_ACTOR_HEAD"),
        ("python_executable", "PANTHEON_RUNTIME_PYTHON_EXECUTABLE"),
        ("uv_executable", "PANTHEON_RUNTIME_UV_EXECUTABLE"),
    ):
        if field in manifest:
            expected_environment[environment_name] = manifest[field]
        elif environment_name in os.environ:
            raise RuntimeManifestError("formal runtime hardened environment mismatch")
    if (
        service_label == "com.pantheon.agy-content-publisher"
        and "uv_executable" not in manifest
    ):
        raise RuntimeManifestError("formal publisher uv_executable is required")
    if any(os.environ.get(key) != value for key, value in expected_environment.items()):
        raise RuntimeManifestError("formal runtime generation or identity mismatch")
    if service_label not in activation_service_labels(manifest):
        raise RuntimeManifestError("formal runtime service label is unregistered")
    expected_queue = Path(manifest["queue_root"])
    if service_label.startswith("com.pantheon.agy-gemini-") and service_label != SERVICE_LABELS[1]:
        lane = service_label.removeprefix("com.pantheon.agy-gemini-")
        expected_queue = expected_queue / "lanes" / lane
    expected_paths = {
        "queue_root": expected_queue,
        "publisher_state_root": Path(manifest["publisher_state_root"]),
    }
    actual_paths = {
        "queue_root": queue_root,
        "publisher_state_root": state_root,
    }
    if actor_root is not None:
        expected_paths["actor_root"] = Path(manifest["actor_root"])
        actual_paths["actor_root"] = actor_root
    if log_root is not None:
        expected_paths["log_root"] = Path(manifest["log_root"])
        actual_paths["log_root"] = log_root
    for field, expected in expected_paths.items():
        actual = actual_paths[field]
        if actual.resolve() != expected.resolve():
            raise RuntimeManifestError(f"formal runtime {field} mismatch")
    activation_token = os.environ.get("PANTHEON_RUNTIME_ACTIVATION_TOKEN", "")
    if not activation_token:
        if not require_activation_token:
            return {"status": "PASS", **receipt_for_label(manifest, service_label)}
        raise RuntimeManifestError("formal runtime activation token is required")
    token_path = Path(activation_token)
    if not token_path.is_absolute():
        raise RuntimeManifestError("formal runtime activation token is invalid")
    from scripts import pantheon_runtime_activation

    try:
        pantheon_runtime_activation.validate_token_payload(
            token_path,
            manifest,
        )
    except pantheon_runtime_activation.RuntimeActivationError as error:
        raise RuntimeManifestError(str(error)) from error
    receipt = {"status": "PASS", **receipt_for_label(manifest, service_label)}
    if service_label == SERVICE_LABELS[0] and "attended_capacity_window" in manifest:
        receipt["attended_capacity_window"] = manifest["attended_capacity_window"]
    return receipt


def _read_private_json(path: Path, message: str) -> dict[str, Any]:
    if not path.is_absolute() or not path.is_file() or path.is_symlink():
        raise RuntimeManifestError(message)
    try:
        if path.resolve(strict=True) != path:
            raise RuntimeManifestError(message)
        metadata = os.stat(path)
        if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o600:
            raise RuntimeManifestError(message)
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeManifestError(message) from error
    if not isinstance(payload, dict):
        raise RuntimeManifestError(message)
    return payload


def write_readiness_ack(
    ready_root: Path,
    manifest: dict[str, Any],
    service_label: str,
) -> dict[str, Any]:
    receipt = receipt_for_label(manifest, service_label)
    acknowledgement = {
        "schema_version": SCHEMA_VERSION,
        "service_label": service_label,
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
        "owner_uid": os.getuid(),
    }
    acknowledgement["ack_digest"] = _manifest_digest(acknowledgement)
    write_manifest(ready_root / f"{service_label}.json", acknowledgement)
    return {**receipt, **acknowledgement}


def _load_readiness_ack(
    path: Path,
    manifest: dict[str, Any],
    service_label: str,
) -> dict[str, Any]:
    acknowledgement = _read_private_json(path, "readiness acknowledgement is invalid")
    digest = str(acknowledgement.pop("ack_digest", ""))
    expected = {
        "schema_version": SCHEMA_VERSION,
        "service_label": service_label,
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
        "owner_uid": os.getuid(),
    }
    if acknowledgement != expected or digest != _manifest_digest(expected):
        raise RuntimeManifestError("readiness acknowledgement identity mismatch")
    return {**acknowledgement, "ack_digest": digest}


def activate_barrier(
    barrier_path: Path,
    ready_root: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    active_labels = activation_service_labels(manifest)
    if any(
        not (ready_root / f"{label}.json").is_file() for label in active_labels
    ):
        raise RuntimeManifestError("readiness acknowledgements are incomplete")
    acknowledgements = [
        _load_readiness_ack(
            ready_root / f"{label}.json",
            manifest,
            label,
        )
        for label in active_labels
    ]
    if len(acknowledgements) != len(active_labels):
        raise RuntimeManifestError("readiness acknowledgements are incomplete")
    barrier = {
        "schema_version": SCHEMA_VERSION,
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
        "owner_uid": os.getuid(),
        "service_labels": list(active_labels),
        "ack_digests": [item["ack_digest"] for item in acknowledgements],
    }
    write_manifest(barrier_path, barrier)
    return {
        "status": "PASS",
        "barrier": str(barrier_path),
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
        "acknowledgements": acknowledgements,
    }


def validate_barrier(path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    active_labels = activation_service_labels(manifest)
    payload = _read_private_json(path, "activation barrier is invalid")
    expected = {
        "schema_version": SCHEMA_VERSION,
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
        "owner_uid": os.getuid(),
        "service_labels": list(active_labels),
    }
    if any(payload.get(field) != value for field, value in expected.items()):
        raise RuntimeManifestError("activation barrier identity mismatch")
    digests = payload.get("ack_digests")
    if not isinstance(digests, list) or len(digests) != len(active_labels) or any(
        SHA256_PATTERN.fullmatch(str(value)) is None for value in digests
    ):
        raise RuntimeManifestError("activation barrier acknowledgements are incomplete")
    return {
        "status": "PASS",
        "manifest_digest": manifest["manifest_digest"],
        "runtime_identity_digest": manifest["runtime_identity_digest"],
        "generation": manifest["generation"],
    }


def validate_execution_python_identity(
    manifest: dict[str, Any], command: list[str]
) -> None:
    if "python_executable" not in manifest:
        return
    expected = str(manifest["python_executable"])
    runtime_python = _resolve_executable_reference(
        sys.executable,
        "runtime python_executable",
    )
    child_python = _resolve_executable_reference(
        command[0] if command else "",
        "child python_executable",
    )
    if runtime_python != expected or child_python != expected:
        raise RuntimeManifestError("runtime python_executable drift")


def validate_rollback_identities(
    expected: dict[str, dict[str, Any]],
    actual: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if set(expected) != set(SERVICE_LABELS) or set(actual) != set(SERVICE_LABELS):
        raise RuntimeManifestError("ROLLBACK_FAILED: service identity set mismatch")
    for label in SERVICE_LABELS:
        expected_identity = expected[label]
        actual_identity = actual[label]
        if actual_identity != expected_identity:
            raise RuntimeManifestError(f"ROLLBACK_FAILED: {label} identity mismatch")
        if type(actual_identity.get("loaded")) is not bool or any(
            SHA256_PATTERN.fullmatch(str(actual_identity.get(field, ""))) is None
            for field in ("config_digest", "control_identity_digest")
        ):
            raise RuntimeManifestError(f"ROLLBACK_FAILED: {label} identity invalid")
    return {"status": "PASS", "services": list(SERVICE_LABELS)}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    create = subparsers.add_parser("create")
    create.add_argument("--actor-root", type=Path, required=True)
    create.add_argument("--queue-root", type=Path, required=True)
    create.add_argument("--publisher-state-root", type=Path, required=True)
    create.add_argument("--log-root", type=Path, required=True)
    create.add_argument("--identity", required=True)
    create.add_argument("--runtime-digest", required=True)
    create.add_argument("--config-version", required=True)
    create.add_argument("--generation", required=True)
    create.add_argument("--actor-head", required=True)
    create.add_argument("--python-executable", type=Path, required=True)
    create.add_argument("--uv-executable", type=Path)
    create.add_argument("--activation-scope", choices=[PUBLISHER_GUARD_SCOPE, PUBLISHER_PAUSED_SCOPE])
    create.add_argument("--attended-capacity-window")
    create.add_argument("--output", type=Path, required=True)
    field = subparsers.add_parser("field")
    field.add_argument("--manifest", type=Path, required=True)
    field.add_argument("--expected-digest", required=True)
    field.add_argument(
        "--name",
        choices=(
            *PATH_FIELDS,
            "identity",
            "manifest_digest",
            "runtime_identity_digest",
            "runtime_digest",
            "config_version",
            "generation",
            "actor_head",
            "python_executable",
            "uv_executable",
        ),
        required=True,
    )
    field.add_argument("--optional", action="store_true")
    validate = subparsers.add_parser("validate")
    validate.add_argument("--manifest", type=Path, required=True)
    validate.add_argument("--expected-digest", required=True)
    validate.add_argument("--expected-python-executable", type=Path)
    validate.add_argument("--expected-uv-executable", type=Path)
    aggregate = subparsers.add_parser("aggregate")
    aggregate.add_argument("--manifest", type=Path, required=True)
    aggregate.add_argument("--expected-digest", required=True)
    aggregate.add_argument(
        "--activation-mode",
        choices=["normal", "activation-only"],
        default="normal",
    )
    aggregate.add_argument("--plist", type=Path, action="append", required=True)
    publisher_plist = subparsers.add_parser("publisher-plist")
    publisher_plist.add_argument("--manifest", type=Path, required=True)
    publisher_plist.add_argument("--expected-digest", required=True)
    publisher_plist.add_argument("--plist", type=Path, required=True)
    exact_run_group = publisher_plist.add_mutually_exclusive_group()
    exact_run_group.add_argument("--expected-exact-run-id")
    exact_run_group.add_argument("--require-no-exact-run-id", action="store_true")
    publisher_plist_receipt_parser = subparsers.add_parser(
        "publisher-plist-receipt"
    )
    publisher_plist_receipt_parser.add_argument("--plist", type=Path, required=True)
    publisher_plist_receipt_parser.add_argument(
        "--activation-mode",
        choices=["normal", "activation-only"],
        required=True,
    )
    shutdown_exec = subparsers.add_parser("shutdown-lease-exec")
    shutdown_exec.add_argument("--state-root", type=Path, required=True)
    shutdown_exec.add_argument("--timeout", type=float, default=30.0)
    shutdown_exec.add_argument("remainder", nargs=argparse.REMAINDER)
    shutdown_assert = subparsers.add_parser("shutdown-lease-assert")
    shutdown_assert.add_argument("--state-root", type=Path, required=True)
    permit_create = subparsers.add_parser("readiness-permit-create")
    permit_create.add_argument("--state-root", type=Path, required=True)
    permit_create.add_argument("--manifest", type=Path, required=True)
    permit_create.add_argument("--expected-digest", required=True)
    permit_create.add_argument("--barrier", type=Path, required=True)
    permit_create.add_argument("--ready-root", type=Path, required=True)
    permit_create.add_argument("--timeout", type=float, required=True)
    permit_create.add_argument("--owner-pid", type=int, required=True)
    permit_create.add_argument(
        "--label",
        choices=SERVICE_LABELS,
        action="append",
        required=True,
    )
    permit_revoke = subparsers.add_parser("readiness-permit-revoke")
    permit_revoke.add_argument("--state-root", type=Path, required=True)
    barrier = subparsers.add_parser("barrier-exec")
    barrier.add_argument("--barrier", type=Path, required=True)
    barrier.add_argument("--expected-digest", required=True)
    barrier.add_argument("--manifest", type=Path)
    barrier.add_argument("--service-label", choices=SERVICE_LABELS)
    barrier.add_argument("--ready-root", type=Path)
    barrier.add_argument("--timeout", type=int, default=90)
    barrier.add_argument("--activation-only", action="store_true")
    barrier.add_argument("remainder", nargs=argparse.REMAINDER)
    barrier_validate = subparsers.add_parser("barrier-validate")
    barrier_validate.add_argument("--barrier", type=Path, required=True)
    barrier_validate.add_argument("--manifest", type=Path, required=True)
    barrier_validate.add_argument("--expected-digest", required=True)
    activate = subparsers.add_parser("barrier-activate")
    activate.add_argument("--manifest", type=Path, required=True)
    activate.add_argument("--expected-digest", required=True)
    activate.add_argument("--ready-root", type=Path, required=True)
    activate.add_argument("--barrier", type=Path, required=True)
    activate.add_argument("--timeout", type=int, default=90)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.command == "shutdown-lease-assert":
        try:
            assert_runtime_shutdown_lease(args.state_root)
            return 0
        except RuntimeManifestError as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 78
    if args.command == "shutdown-lease-exec":
        command = list(args.remainder)
        if command[:1] == ["--"]:
            command = command[1:]
        if (
            not command
            or not args.state_root.is_absolute()
            or args.timeout < 0
            or args.timeout > 300
        ):
            return 64
        try:
            with runtime_shutdown_lease(
                args.state_root,
                timeout_seconds=args.timeout,
            ) as lease_fd:
                os.set_inheritable(lease_fd, True)
                environment = os.environ.copy()
                environment["PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD"] = str(lease_fd)
                os.execvpe(command[0], command, environment)
            return 70
        except RuntimeWorkBusy:
            return 75
        except (OSError, RuntimeManifestError):
            return 78
    if args.command == "readiness-permit-create":
        try:
            manifest = load_manifest(args.manifest, args.expected_digest)
            permit = create_shutdown_readiness_permit(
                args.state_root,
                manifest,
                barrier=args.barrier,
                ready_root=args.ready_root,
                labels=list(args.label),
                timeout_seconds=args.timeout,
                owner_pid=args.owner_pid,
            )
            print(json.dumps(permit, sort_keys=True))
            return 0
        except (OSError, RuntimeManifestError) as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 78
    if args.command == "readiness-permit-revoke":
        try:
            revoke_shutdown_readiness_permit(args.state_root)
            return 0
        except (OSError, RuntimeManifestError) as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 78
    if args.command == "barrier-activate":
        try:
            manifest = load_manifest(args.manifest, args.expected_digest)
            if not 1 <= args.timeout <= 300:
                raise RuntimeManifestError("activation timeout is invalid")
            deadline = time.monotonic() + args.timeout
            while any(
                not (args.ready_root / f"{label}.json").is_file()
                for label in SERVICE_LABELS
            ):
                if time.monotonic() >= deadline:
                    raise RuntimeManifestError("readiness acknowledgements are incomplete")
                time.sleep(0.2)
            print(
                json.dumps(
                    activate_barrier(args.barrier, args.ready_root, manifest),
                    sort_keys=True,
                )
            )
            return 0
        except RuntimeManifestError as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 1
    if args.command == "barrier-validate":
        try:
            manifest = load_manifest(args.manifest, args.expected_digest)
            result = validate_barrier(args.barrier, manifest)
            print(json.dumps(result, sort_keys=True))
            return 0
        except RuntimeManifestError as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 1
    if args.command == "barrier-exec":
        command = list(args.remainder)
        if command[:1] == ["--"]:
            command = command[1:]
        if (
            not command
            or not args.barrier.is_absolute()
            or not 1 <= args.timeout <= 1800
        ):
            return 64
        if args.manifest is None or args.service_label is None or args.ready_root is None:
            return 78
        if not args.ready_root.is_absolute():
            return 64
        state_root = Path(os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", ""))
        deadline = time.monotonic() + args.timeout

        def load_and_validate_runtime() -> dict[str, Any]:
            manifest = load_manifest(args.manifest, args.expected_digest)
            if ("attended_capacity_window" in manifest
                    and os.environ.get("PANTHEON_FORMAL_RUNTIME") != "1"):
                raise RuntimeManifestError("attended capacity requires formal service validation")
            if state_root != Path(manifest["publisher_state_root"]):
                raise RuntimeManifestError("runtime work lease state root mismatch")
            validate_runtime_tick(
                args.service_label,
                queue_root=(
                    Path(manifest["queue_root"])
                    / "lanes"
                    / args.service_label.removeprefix("com.pantheon.agy-gemini-")
                    if args.service_label.startswith("com.pantheon.agy-gemini-")
                    and args.service_label != "com.pantheon.agy-gemini-coordinator"
                    else Path(manifest["queue_root"])
                ),
                state_root=Path(manifest["publisher_state_root"]),
                actor_root=Path(manifest["actor_root"]),
                log_root=Path(manifest["log_root"]),
                require_activation_token=False,
            )
            validate_execution_python_identity(manifest, command)
            return manifest

        def acknowledge_and_wait(manifest: dict[str, Any]) -> None:
            write_readiness_ack(args.ready_root, manifest, args.service_label)
            while not args.barrier.exists():
                if time.monotonic() >= deadline:
                    raise RuntimeWorkBusy("activation barrier wait timed out")
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
            validate_barrier(args.barrier, manifest)
            validate_execution_python_identity(manifest, command)

        def activation_only_result(manifest: dict[str, Any]) -> int:
            if "attended_capacity_window" in manifest:
                validate_attended_capacity_window(manifest["attended_capacity_window"],
                    Path(manifest["queue_root"]), state_root)
            print(
                json.dumps(
                    {
                        "status": "PASS",
                        "activation_only": True,
                        "service_label": args.service_label,
                        "manifest_digest": manifest["manifest_digest"],
                        "generation": manifest["generation"],
                    },
                    sort_keys=True,
                )
            )
            return 0

        def exec_with_shared_lease(lease_fd: int, manifest: dict[str, Any]) -> int:
            # Wrapper 等 barrier 期間也可能到期。最後入場前再驗一次。
            if "attended_capacity_window" in manifest:
                validate_attended_capacity_window(manifest["attended_capacity_window"],
                    Path(manifest["queue_root"]), state_root)
            previous_fd = os.environ.get("PANTHEON_RUNTIME_WORK_LEASE_FD")
            os.environ["PANTHEON_RUNTIME_WORK_LEASE_FD"] = str(lease_fd)
            try:
                os.set_inheritable(lease_fd, True)
                os.execv(command[0], command)
            finally:
                if previous_fd is None:
                    os.environ.pop("PANTHEON_RUNTIME_WORK_LEASE_FD", None)
                else:
                    os.environ["PANTHEON_RUNTIME_WORK_LEASE_FD"] = previous_fd
            return 70

        try:
            def park_attended_guard(manifest: dict[str, Any]) -> bool:
                if args.service_label != SERVICE_LABELS[-1]:
                    return False
                if "attended_capacity_window" not in manifest:
                    from scripts import pantheon_capacity_stop_handoff as handoff
                    if args.manifest.name == D648_TARGET_NAME:
                        receipt_path = args.manifest.with_name("publisher-guard-receipt.json")
                    else:
                        # barrier 在共用 state，交易收據沿既有換版請求找，不能猜同一個 parent。
                        request_path = args.manifest.parent.parent / "request-promotion.json"
                        if not request_path.exists():
                            return False
                        request = _read_private_json(request_path, "capacity handoff request unreadable")
                        if request.get("capacity_stop_handoff") is not True:
                            return False
                        receipt_path = Path(request["transaction_root"]) / "publisher-guard-receipt.json"
                        receipt = _read_private_json(receipt_path, "capacity handoff receipt unreadable")
                        plan = receipt.get("plan", {})
                        if plan.get("guard_stop_authority", {}).get("incident_id") != FF9_CAPACITY_INCIDENT:
                            return False
                    try:
                        return handoff.terminal_guard_pending(args.manifest, manifest, receipt_path=receipt_path)
                    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                        raise RuntimeWorkBusy("terminal guard handoff readback incomplete") from error
                validate_attended_capacity_window(manifest["attended_capacity_window"],
                    Path(manifest["queue_root"]), state_root)
                return True

            capacity_guard_ready = False
            try:
                with _shared_runtime_lock(state_root) as lease_fd:
                    recovery_probe = _assert_capacity_stop_not_pending(allow_recovery_probe=True)
                    manifest = load_and_validate_runtime()
                    acknowledge_and_wait(manifest)
                    os.environ["PANTHEON_RUNTIME_ACTIVATION_TOKEN"] = str(
                        args.barrier
                    )
                    if args.activation_only or recovery_probe:
                        return activation_only_result(manifest)
                    if args.service_label == "com.pantheon.content-capacity-guard":
                        if os.environ.get("PANTHEON_RUNTIME_WORK_LEASE_FD") is not None:
                            raise RuntimeManifestError(
                                "capacity guard wrapper inherited a nested work lease"
                            )
                        if park_attended_guard(manifest):
                            return 0
                        capacity_guard_ready = True
                    else:
                        return exec_with_shared_lease(lease_fd, manifest)
                if capacity_guard_ready:
                    # Guard payload 自行切換 shared sampling 與 exclusive mutation。
                    os.execv(command[0], command)
                    return 70
            except RuntimeWorkBusy:
                manifest = load_and_validate_runtime()
                try:
                    validate_shutdown_readiness_permit(
                        state_root,
                        manifest,
                        barrier=args.barrier,
                        ready_root=args.ready_root,
                        service_label=args.service_label,
                    )
                except (OSError, RuntimeManifestError):
                    # 任意 shutdown exclusion 沒有 matching permit 時不得寫 readiness。
                    return 75
                acknowledge_and_wait(manifest)
                if args.activation_only:
                    os.environ["PANTHEON_RUNTIME_ACTIVATION_TOKEN"] = str(
                        args.barrier
                    )
                    return activation_only_result(manifest)
                # ACK／barrier 不代表 Guard 已解除；原准入若仍拒絕就讓本次 wrapper 排空。
                try:
                    _assert_capacity_stop_not_pending(allow_recovery_probe=True)
                except RuntimeWorkBusy:
                    return 75
                while True:
                    try:
                        capacity_guard_ready = False
                        with _shared_runtime_lock(state_root) as lease_fd:
                            recovery_probe = _assert_capacity_stop_not_pending(allow_recovery_probe=True)
                            manifest = load_and_validate_runtime()
                            validate_barrier(args.barrier, manifest)
                            validate_execution_python_identity(manifest, command)
                            if recovery_probe:
                                return activation_only_result(manifest)
                            os.environ["PANTHEON_RUNTIME_ACTIVATION_TOKEN"] = str(
                                args.barrier
                            )
                            if (
                                args.service_label
                                == "com.pantheon.content-capacity-guard"
                            ):
                                if park_attended_guard(manifest):
                                    return 0
                                capacity_guard_ready = True
                            else:
                                return exec_with_shared_lease(lease_fd, manifest)
                        if capacity_guard_ready:
                            os.execv(command[0], command)
                            return 70
                    except RuntimeWorkBusy:
                        if time.monotonic() >= deadline:
                            return 75
                        time.sleep(
                            min(0.05, max(0.0, deadline - time.monotonic()))
                        )
        except RuntimeWorkBusy:
            return 75
        except (RuntimeManifestError, OSError):
            return 78
    try:
        if args.command == "create":
            manifest = build_manifest(
                actor_root=args.actor_root,
                queue_root=args.queue_root,
                publisher_state_root=args.publisher_state_root,
                log_root=args.log_root,
                identity=args.identity,
                runtime_digest=args.runtime_digest,
                config_version=args.config_version,
                generation=args.generation,
                actor_head=args.actor_head,
                python_executable=args.python_executable,
                uv_executable=args.uv_executable,
                activation_scope=getattr(args, "activation_scope", None),
                attended_capacity_window=args.attended_capacity_window,
            )
            write_manifest(args.output, manifest)
            print(json.dumps(manifest, sort_keys=True))
        elif args.command == "publisher-plist-receipt":
            print(
                json.dumps(
                    publisher_plist_receipt(
                        args.plist,
                        expected_activation_mode=args.activation_mode,
                    ),
                    sort_keys=True,
                )
            )
        else:
            manifest = load_manifest(
                args.manifest,
                args.expected_digest,
                expected_python_executable=(
                    args.expected_python_executable
                    if args.command == "validate"
                    else None
                ),
                expected_uv_executable=(
                    args.expected_uv_executable
                    if args.command == "validate"
                    else None
                ),
            )
            if args.command == "field":
                if args.name not in manifest:
                    if args.optional and args.name in (
                        "actor_head",
                        "python_executable",
                    ):
                        return 0
                    raise RuntimeManifestError(f"{args.name} is missing")
                print(manifest[args.name])
            elif args.command == "aggregate":
                print(
                    json.dumps(
                        aggregate_plist_preflight(
                            manifest,
                            args.plist,
                            expected_activation_mode=args.activation_mode,
                        ),
                        sort_keys=True,
                    )
                )
            elif args.command == "publisher-plist":
                print(
                    json.dumps(
                        publisher_plist_preflight(
                            manifest,
                            args.plist,
                            expected_exact_run_id=args.expected_exact_run_id,
                            require_no_exact_run_id=args.require_no_exact_run_id,
                        ),
                        sort_keys=True,
                    )
                )
            else:
                print(json.dumps({"status": "PASS", **manifest}, sort_keys=True))
    except RuntimeManifestError as error:
        print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
