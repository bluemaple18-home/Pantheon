#!/usr/bin/env python3
"""處理 sanitized Gemini outbox；本腳本由使用者自行啟用的 runner 執行。"""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Final

from scripts.agy_gemini_outbox import (
    SCHEMA_VERSION,
    MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES,
    MAX_FAILURE_RECEIPT_BYTES,
    build_external_request,
    JsonByteLimitExceeded,
    atomic_write_json,
    classify_external_failure,
    read_closed_json_artifact,
    validate_external_request,
)
from scripts.agy_gemini_allocator import (
    DAILY_PROVIDER_ADMISSION_CAP,
    DAILY_PROVIDER_ADMISSION_CAP_REASON,
    MAX_RATE_LIMIT_COOLDOWN_SECONDS,
    ProductionSlotAdmission,
    QUOTA_REASON,
    RATE_LIMIT_REASON,
    allocate_production_slot,
    production_slot_admission,
    record_production_rate_limit,
    record_production_quota_exhausted,
    validate_production_allocator_installation,
)
from scripts.agy_seo_copy_pipeline import (
    CLOSED_GEMINI_ERROR_CODES,
    GeminiClient,
    GeminiApiFailure,
    compact_json_bytes,
    closed_gemini_http_diagnostic,
    closed_gemini_provider_diagnostic,
    normalize_new_output_contract,
)
from scripts.agy_gemini_v4_broker import (
    ANTIGRAVITY_CLI_PROFILE,
    ExecutionReceipt,
    FileAnchorStore,
    V4BrokerFailure,
    RESULT_VALIDATION_STATES,
    SchemaDiagnostic,
    MAX_RESULT_BYTES,
    MAX_AGY_ENVELOPE_OVERHEAD_BYTES,
    _diagnose_json_schema,
    run_single_shot,
)
from scripts import pantheon_content_runtime_manifest as formal_runtime


GenerateJson = Callable[[str, str, str, dict[str, Any]], dict[str, Any]]
REPLAY_STATUS_STATES = frozenset({"COMPLETE", "BLOCKED", "AMBIGUOUS", "INVALID"})
PROCESS_COUNT_STATES = frozenset({0, 1, "UNKNOWN"})
OUTCOME_STATES = frozenset({
    "CLI_NOT_FOUND",
    "CRASH_BEFORE_FORK",
    "PERMISSION_DENIED",
    "EXEC_FORMAT",
    "EXEC_RACE",
    "SUCCESS",
    "CLI_NONZERO",
    "CLI_TIMEOUT",
})
JSON_DIAGNOSTIC_STATES = frozenset({
    "EMPTY",
    "UTF8_INVALID",
    "MARKDOWN_FENCE",
    "WRAPPED_JSON",
    "PARSE_ERROR_AT_END",
    "PARSE_ERROR_OTHER",
})
SCHEMA_DIAGNOSTIC_KEYWORDS = frozenset({
    "additionalProperties",
    "enum",
    "maxItems",
    "maxLength",
    "minItems",
    "minLength",
    "required",
    "schema",
    "type",
})
SAFE_SCHEMA_PATH_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
MAX_SCHEMA_DIAGNOSTICS = 3
MAX_SCHEMA_DIAGNOSTIC_DEPTH = 8
MAX_SCHEMA_ARRAY_INDEX = 1_048_576
MAX_SCHEMA_OBSERVATION_CHAR_COUNT = 2 * 1024 * 1024
STALE_PROCESSING_SECONDS = 10 * 60
MAX_CREDENTIAL_POOL_BYTES = 16 * 1024
MAX_PRODUCTION_ATTEMPT_BYTES = 4 * 1024
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 5 * 60
MAX_TRANSLATION_CONTENT_BYTES = 16 * 1024 * 1024
MAX_TRANSLATION_CONTENT_FILE_BYTES = 4 * 1024 * 1024
MAX_TRANSLATION_CONTENT_FILES = 2048
SOURCE_COMMIT_SHA = re.compile(r"^[0-9a-f]{40}$")
SAFE_CREDENTIAL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SAFE_ATTEMPT_JOB_ID = re.compile(r"^[0-9a-f]{40,64}$")
SAFE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
PRODUCTION_SLOT_IDS = ("account-1", "account-2", "account-3")
CONTENT_LANES = ("new", "rewrite", "i18n-new", "i18n-rewrite")
EXACT_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PRODUCTION_ATTEMPT_STATES = frozenset({"started", "succeeded", "failed"})
FORMAL_PRODUCTION_TRANSPORT_ENV = (
    "AGY_GEMINI_CREDENTIAL_POOL_FILE",
    "AGY_GEMINI_CREDENTIAL_POOL_STATE_FILE",
    "AGY_GEMINI_MODEL_ROUTE_CONFIG",
    "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST",
    "AGY_REVIEWER_MODEL",
    "AGY_WRITER_MODEL",
)
FORMAL_PRODUCTION_SECRET_ENV = frozenset({"AGY_GEMINI_CREDENTIAL_POOL_FILE"})
OPERATOR_SAFE_CHILD_RESULT_KEYS = frozenset({
    "status",
    "reason",
    "service_label",
    "missing_env",
    "job_id",
    "error_type",
    "error_code",
    "failure_category",
    "http_status",
    "http_status_class",
    "lane",
})
V4_ROLE_INSTRUCTIONS: Final = {
    "writer": "你是 Pantheon 繁體中文文章 Writer。只輸出符合 schema 的 JSON，不得加入未提供的事實或承諾。",
    "reviewer": "你是獨立 Pantheon 文章 Reviewer。依規範嚴格審查，只輸出符合 schema 的 JSON；不得假設 Writer 對話內容。",
}


@dataclass(frozen=True)
class ProductionCredentialSource:
    descriptor: int
    pool_id: str
    slot_id: str
    manifest_sha256: str
    ordinal: int


def _normalize_exact_run_ids(
    run_ids: Iterable[str] | None,
) -> frozenset[str] | None:
    if run_ids is None:
        return None
    if isinstance(run_ids, str):
        raise ValueError("exact run ids must be a collection")
    values = tuple(run_ids)
    if not values:
        raise ValueError("exact run ids must not be empty")
    if any(
        type(run_id) is not str or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None
        for run_id in values
    ):
        raise ValueError("exact run id format is invalid")
    if len(values) != len(set(values)):
        raise ValueError("exact run ids must be unique")
    return frozenset(values)


class ProductionAttemptEvidenceError(ValueError):
    """Production at-most-once evidence 不可信時的封閉錯誤。"""


class ProductionAttemptReplay(RuntimeError):
    """同一 production job 已有可信 attempt evidence。"""


@dataclass
class ProductionAttemptEvidence:
    directory_descriptor: int
    marker_descriptor: int
    marker_path: Path
    job_id: str
    request_sha256: str
    attempt_status: str
    is_new: bool


def _private_file_stat(
    path: Path,
    *,
    minimum_size: int,
    maximum_size: int,
    label: str = "production credential file",
) -> os.stat_result:
    try:
        current = path.lstat()
    except OSError as error:
        raise ValueError(f"{label} is unavailable") from error
    if (
        stat.S_ISLNK(current.st_mode)
        or not stat.S_ISREG(current.st_mode)
        or current.st_uid != os.getuid()
        or current.st_mode & 0o077
        or not minimum_size <= current.st_size <= maximum_size
    ):
        raise ValueError(f"{label} must be owner-only regular file")
    return current


def _open_private_file(
    path: Path,
    *,
    minimum_size: int,
    maximum_size: int,
    label: str = "production credential file",
) -> int:
    before = _private_file_stat(
        path,
        minimum_size=minimum_size,
        maximum_size=maximum_size,
        label=label,
    )
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ValueError(f"{label} cannot be opened") from error
    try:
        after = os.fstat(descriptor)
        if (
            not stat.S_ISREG(after.st_mode)
            or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
            or after.st_uid != os.getuid()
            or after.st_mode & 0o077
            or not minimum_size <= after.st_size <= maximum_size
        ):
            raise ValueError(f"{label} changed during validation")
    except Exception:
        os.close(descriptor)
        raise
    return descriptor


def _read_descriptor(
    descriptor: int,
    *,
    expected_size: int,
    maximum_size: int,
    label: str = "production credential file",
) -> bytes:
    chunks = bytearray()
    while len(chunks) <= maximum_size:
        chunk = os.read(descriptor, min(4096, maximum_size + 1 - len(chunks)))
        if not chunk:
            break
        chunks.extend(chunk)
    encoded = bytes(chunks)
    if len(encoded) != expected_size:
        raise ValueError(f"{label} size changed")
    return encoded


def _read_production_pool(path: Path) -> tuple[dict[str, Any], str]:
    if not path.is_absolute():
        raise ValueError("production credential pool path must be absolute")
    descriptor = _open_private_file(path, minimum_size=2, maximum_size=MAX_CREDENTIAL_POOL_BYTES)
    try:
        size = os.fstat(descriptor).st_size
        encoded = _read_descriptor(
            descriptor,
            expected_size=size,
            maximum_size=MAX_CREDENTIAL_POOL_BYTES,
        )
    finally:
        os.close(descriptor)
    try:
        payload = json.loads(
            encoded,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                ValueError("non-finite JSON constant")
            ),
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise ValueError("production credential pool JSON is invalid") from error
    if not isinstance(payload, dict) or set(payload) != {
        "pool_id",
        "schema_version",
        "slots",
    }:
        raise ValueError("production credential pool schema is invalid")
    pool_id = payload.get("pool_id")
    slots = payload.get("slots")
    if (
        type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or type(pool_id) is not str
        or SAFE_CREDENTIAL_ID.fullmatch(pool_id) is None
        or not isinstance(slots, list)
        or len(slots) != 3
    ):
        raise ValueError("production credential pool schema is invalid")
    slot_ids: set[str] = set()
    credential_paths: set[str] = set()
    for slot in slots:
        if not isinstance(slot, dict) or set(slot) != {"credential_file", "slot_id"}:
            raise ValueError("production credential pool slot is invalid")
        slot_id = slot.get("slot_id")
        credential_file = slot.get("credential_file")
        if (
            type(slot_id) is not str
            or SAFE_CREDENTIAL_ID.fullmatch(slot_id) is None
            or type(credential_file) is not str
            or not Path(credential_file).is_absolute()
            or slot_id in slot_ids
            or credential_file in credential_paths
        ):
            raise ValueError("production credential pool slot is invalid")
        _private_file_stat(Path(credential_file), minimum_size=20, maximum_size=512)
        slot_ids.add(slot_id)
        credential_paths.add(credential_file)
    if slot_ids != set(PRODUCTION_SLOT_IDS):
        raise ValueError("production credential pool slot ids are invalid")
    canonical_payload = {
        "pool_id": pool_id,
        "schema_version": payload["schema_version"],
        "slots": sorted(slots, key=lambda slot: slot["slot_id"]),
    }
    canonical = json.dumps(
        canonical_payload,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return payload, hashlib.sha256(canonical).hexdigest()


def _allocate_production_credential_source(
    manifest_path: Path,
    state_path: Path,
) -> ProductionCredentialSource:
    if not state_path.is_absolute():
        raise ValueError("production allocator state path must be absolute")
    payload, manifest_sha256 = _read_production_pool(manifest_path)
    slots = sorted(payload["slots"], key=lambda slot: slot["slot_id"])
    ordinal, selected_slot = allocate_production_slot(
        state_path,
        pool_id=str(payload["pool_id"]),
        manifest_sha256=manifest_sha256,
    )
    selected = next(slot for slot in slots if slot["slot_id"] == selected_slot)
    return ProductionCredentialSource(
        descriptor=_open_private_file(
            Path(selected["credential_file"]),
            minimum_size=20,
            maximum_size=512,
        ),
        pool_id=str(payload["pool_id"]),
        slot_id=str(selected["slot_id"]),
        manifest_sha256=manifest_sha256,
        ordinal=ordinal,
    )


def _transport_retry_503_slots(
    queue_root: Path,
    request: dict[str, Any],
    *,
    pool_id: str,
    manifest_sha256: str,
) -> frozenset[str]:
    """只讀本請求至多兩次原嘗試；避免跨語交錯使 503 重試固定同一 slot。"""
    if "replacement" in request:
        # 明示 replacement 沿原授權生命週期，不變更其選槽契約。
        return frozenset()
    excluded: set[str] = set()
    for attempt in range(request.get("transport_attempt", 0)):
        previous = build_external_request(
            namespace=request["namespace"], role=request["role"],
            model=request["model"], prompt=request["prompt"],
            response_schema=request["response_schema"], transport_attempt=attempt,
        )
        job_id = previous["job_id"]
        archived = read_closed_json_artifact(
            queue_root / "archive" / f"{job_id}.json",
            max_bytes=MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES, label="transport retry request",
        )
        if archived != previous:
            raise ValueError("transport retry request provenance mismatch")
        failed = read_closed_json_artifact(
            queue_root / "failed" / f"{job_id}.json",
            max_bytes=MAX_FAILURE_RECEIPT_BYTES, label="transport retry failure",
        )
        if (failed.get("schema_version") != SCHEMA_VERSION
                or failed.get("job_id") != job_id
                or failed.get("request_sha256") != previous["request_sha256"]):
            raise ValueError("transport retry failure provenance mismatch")
        if (failed.get("error_code") == "API_HTTP_ERROR"
                and failed.get("http_status") == 503):
            credential = failed.get("credential_pool")
            if (not isinstance(credential, dict)
                    or credential.get("pool_id") != pool_id
                    or credential.get("manifest_sha256") != manifest_sha256
                    or credential.get("slot_id") not in PRODUCTION_SLOT_IDS
                    or failed.get("error_type") != "GeminiApiFailure"
                    or failed.get("http_status_class") != "5xx"):
                raise ValueError("transport retry credential provenance mismatch")
            excluded.add(credential["slot_id"])
    return frozenset(excluded)


def _admission_blocked_result(admission: ProductionSlotAdmission) -> dict[str, Any]:
    """沿原拒絕欄位回報；單一請求 hold 不得擋住其他可派工作。"""
    reason = admission.receipt.get("reason")
    return {
        "status": ("quota_blocked" if reason == QUOTA_REASON
                   else "provider_admission_cap" if reason == DAILY_PROVIDER_ADMISSION_CAP_REASON
                   else "cooldown"),
        "admission": admission.receipt,
    }


def _credential_from_admission(
    payload: dict[str, Any],
    manifest_sha256: str,
    admission: ProductionSlotAdmission,
) -> tuple[str, dict[str, str]]:
    slots = sorted(payload["slots"], key=lambda slot: slot["slot_id"])
    selected = next(slot for slot in slots if slot["slot_id"] == admission.slot_id)
    _ordinal, selected_slot = admission.commit()
    descriptor = _open_private_file(
        Path(selected["credential_file"]),
        minimum_size=20,
        maximum_size=512,
    )
    try:
        api_key = _read_production_api_key(descriptor)
    finally:
        os.close(descriptor)
    return api_key, {
        "pool_id": str(payload["pool_id"]),
        "slot_id": selected_slot,
        "manifest_sha256": manifest_sha256,
    }


def _production_cooldown_seconds() -> int:
    raw = os.environ.get(
        "AGY_GEMINI_RATE_LIMIT_COOLDOWN_SECONDS",
        str(DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS),
    )
    if re.fullmatch(r"[1-9][0-9]*", raw) is None:
        raise ValueError("production cooldown duration is invalid")
    seconds = int(raw)
    if seconds > MAX_RATE_LIMIT_COOLDOWN_SECONDS:
        raise ValueError("production cooldown duration is invalid")
    return seconds


def _production_daily_provider_admission_cap() -> int:
    raw = os.environ.get("AGY_GEMINI_DAILY_PROVIDER_ADMISSION_CAP", "")
    if raw != str(DAILY_PROVIDER_ADMISSION_CAP):
        raise ValueError("production provider admission cap is invalid")
    return DAILY_PROVIDER_ADMISSION_CAP


def _new_only_enabled() -> bool:
    raw = os.environ.get("AGY_GEMINI_NEW_ONLY", "0")
    if raw not in {"0", "1"}:
        raise ValueError("AGY_GEMINI_NEW_ONLY must be 0 or 1")
    return raw == "1"


def _is_formal_production_gemini_service(service_label: str) -> bool:
    return (
        service_label.startswith("com.pantheon.agy-gemini-")
        and service_label != "com.pantheon.agy-gemini-coordinator"
        and service_label.removeprefix("com.pantheon.agy-gemini-") in CONTENT_LANES
    )


def _is_formal_gemini_transport_service(service_label: str) -> bool:
    return service_label == "com.pantheon.agy-gemini-coordinator" or (
        _is_formal_production_gemini_service(service_label)
    )


def _formal_production_transport_block(
    service_label: str,
    environment: dict[str, str] | os._Environ[str] = os.environ,
) -> dict[str, Any] | None:
    if environment.get("PANTHEON_FORMAL_RUNTIME") != "1":
        return None
    if not _is_formal_gemini_transport_service(service_label):
        return None
    missing = [
        name
        for name in FORMAL_PRODUCTION_TRANSPORT_ENV
        if not str(environment.get(name, "")).strip()
    ]
    if not missing:
        return None
    return {
        "status": "blocked",
        "reason": "formal_production_transport_env_missing",
        "service_label": service_label,
        "missing_env": missing,
    }


def _read_plist_environment(plist_path: Path, service_label: str) -> dict[str, str]:
    if not plist_path.is_absolute() or plist_path.is_symlink() or not plist_path.is_file():
        raise ValueError("formal operator plist is unavailable")
    payload = plistlib.loads(plist_path.read_bytes())
    if type(payload) is not dict or payload.get("Label") != service_label:
        raise ValueError("formal operator plist label mismatch")
    environment = payload.get("EnvironmentVariables")
    if type(environment) is not dict:
        raise ValueError("formal operator plist environment is missing")
    result: dict[str, str] = {}
    for key, value in environment.items():
        if type(key) is str and type(value) in {str, int, float, bool}:
            result[key] = str(value)
    return result


def _manifest_environment(
    manifest_path: Path,
    manifest: dict[str, Any],
    service_label: str,
) -> dict[str, str]:
    result = {
        "PANTHEON_FORMAL_RUNTIME": "1",
        "PANTHEON_RUNTIME_MANIFEST": str(manifest_path),
        "PANTHEON_RUNTIME_MANIFEST_DIGEST": str(manifest["manifest_digest"]),
        "PANTHEON_RUNTIME_IDENTITY": str(manifest["identity"]),
        "PANTHEON_RUNTIME_IDENTITY_DIGEST": str(manifest["runtime_identity_digest"]),
        "PANTHEON_RUNTIME_CODE_DIGEST": str(manifest["runtime_digest"]),
        "PANTHEON_RUNTIME_CONFIG_VERSION": str(manifest["config_version"]),
        "PANTHEON_RUNTIME_GENERATION": str(manifest["generation"]),
        "PANTHEON_RUNTIME_ACTOR_ROOT": str(manifest["actor_root"]),
        "PANTHEON_RUNTIME_QUEUE_ROOT": str(manifest["queue_root"]),
        "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT": str(manifest["publisher_state_root"]),
        "PANTHEON_RUNTIME_LOG_ROOT": str(manifest["log_root"]),
        "PANTHEON_RUNTIME_SERVICE_LABEL": service_label,
    }
    if "python_executable" in manifest:
        result["PANTHEON_RUNTIME_PYTHON_EXECUTABLE"] = str(
            manifest["python_executable"]
        )
    if "uv_executable" in manifest:
        result["PANTHEON_RUNTIME_UV_EXECUTABLE"] = str(manifest["uv_executable"])
    if "actor_head" in manifest:
        result["PANTHEON_RUNTIME_ACTOR_HEAD"] = str(manifest["actor_head"])
    return result


def _file_identity_receipt(path_value: str) -> dict[str, Any]:
    receipt: dict[str, Any] = {"present": bool(path_value.strip())}
    if not path_value.strip():
        return receipt
    path = Path(path_value)
    receipt["absolute"] = path.is_absolute()
    if path.is_absolute() and path.is_file() and not path.is_symlink():
        payload = path.read_bytes()
        receipt["size"] = len(payload)
        receipt["sha256"] = hashlib.sha256(payload).hexdigest()
    return receipt


def _operator_env_receipt(environment: dict[str, str]) -> dict[str, Any]:
    receipt: dict[str, Any] = {}
    for name in FORMAL_PRODUCTION_TRANSPORT_ENV:
        value = environment.get(name, "")
        if name in FORMAL_PRODUCTION_SECRET_ENV or name.endswith("_FILE") or name.endswith("_CONFIG"):
            receipt[name] = _file_identity_receipt(value)
        else:
            encoded = value.encode("utf-8", errors="replace")
            receipt[name] = {
                "present": bool(value.strip()),
                "sha256": hashlib.sha256(encoded).hexdigest(),
            }
    return receipt


def _stream_receipt(value: str) -> dict[str, Any]:
    encoded = value.encode("utf-8", errors="replace")
    return {
        "bytes": len(encoded),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "empty": not bool(value),
    }


def _safe_child_result_summary(stdout: str) -> tuple[str, dict[str, Any] | None]:
    for line in reversed(stdout.splitlines()):
        candidate = line.strip()
        if not candidate:
            continue
        if not candidate.startswith("{") or not candidate.endswith("}"):
            continue
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            return "invalid_last_json_line", None
        if type(parsed) is not dict:
            return "last_json_line_not_object", None
        return (
            "parsed_last_json_line",
            {
                key: parsed[key]
                for key in sorted(OPERATOR_SAFE_CHILD_RESULT_KEYS)
                if key in parsed
            },
        )
    return "no_json_object_line", None


def operator_exact_process_once(
    *,
    manifest_path: Path,
    expected_digest: str,
    barrier: Path,
    service_label: str,
    ready_root: Path,
    plist: Path,
    exact_run_id: str,
    timeout: int,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """以 current manifest/barrier 與 plist env 執行單一正式 runner tick。"""
    if EXACT_RUN_ID_PATTERN.fullmatch(exact_run_id) is None:
        raise ValueError("formal operator exact run id is invalid")
    if not 1 <= timeout <= 300:
        raise ValueError("formal operator timeout is invalid")
    if not _is_formal_production_gemini_service(service_label):
        raise ValueError("formal operator service label is invalid")
    manifest = formal_runtime.load_manifest(manifest_path, expected_digest)
    lane = service_label.removeprefix("com.pantheon.agy-gemini-")
    python_executable = str(manifest.get("python_executable") or sys.executable)
    lane_queue_root = Path(str(manifest["queue_root"])) / "lanes" / lane
    child_command = [
        python_executable,
        "-m",
        "scripts.agy_gemini_runner",
        "--queue-root",
        str(lane_queue_root),
        "--lane",
        lane,
        "--exact-run-id",
        exact_run_id,
        "process-once",
    ]
    command = [
        python_executable,
        "-m",
        "scripts.pantheon_content_runtime_manifest",
        "barrier-exec",
        "--barrier",
        str(barrier),
        "--expected-digest",
        str(manifest["manifest_digest"]),
        "--manifest",
        str(manifest_path),
        "--service-label",
        service_label,
        "--ready-root",
        str(ready_root),
        "--timeout",
        str(timeout),
        "--",
        *child_command,
    ]
    environment = os.environ.copy()
    environment.update(_read_plist_environment(plist, service_label))
    environment.update(_manifest_environment(manifest_path, manifest, service_label))
    transport_block = _formal_production_transport_block(service_label, environment)
    if transport_block is not None:
        return {
            **transport_block,
            "env_receipt": _operator_env_receipt(environment),
        }
    completed = runner(
        command,
        cwd=str(manifest["actor_root"]),
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    result: dict[str, Any] = {
        "status": "executed",
        "returncode": completed.returncode,
        "stdout_receipt": _stream_receipt(completed.stdout),
        "stderr_receipt": _stream_receipt(completed.stderr),
        "env_receipt": _operator_env_receipt(environment),
    }
    parse_status, child_summary = _safe_child_result_summary(completed.stdout)
    result["child_result_summary_parse"] = parse_status
    if child_summary is not None:
        result["child_result_summary"] = child_summary
    return result


def _read_production_api_key(descriptor: int) -> str:
    size = os.fstat(descriptor).st_size
    encoded = _read_descriptor(descriptor, expected_size=size, maximum_size=512)
    try:
        api_key = encoded.decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise ValueError("production credential value is invalid") from error
    if (
        not 20 <= len(api_key) <= 512
        or re.fullmatch(r"[A-Za-z0-9_-]+", api_key) is None
    ):
        raise ValueError("production credential value is invalid")
    return api_key


def validate_production_installation(
    manifest_path: Path,
    state_path: Path,
) -> None:
    """安裝前只驗 pool/state/lock 與 credential file metadata。"""
    payload, manifest_sha256 = _read_production_pool(manifest_path)
    validate_production_allocator_installation(
        state_path,
        pool_id=str(payload["pool_id"]),
        manifest_sha256=manifest_sha256,
    )


def _cli_generate_json(role: str, model: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
    client = GeminiClient(writer_model=model if role == "writer" else None, reviewer_model=model if role == "reviewer" else None)
    client.transport = client._cli_transport
    return client.generate_json(role, prompt, schema)


def _render_v4_effective_prompt(
    role: str,
    prompt: str,
    response_schema: dict[str, Any],
) -> bytes:
    if role not in V4_ROLE_INSTRUCTIONS:
        raise ValueError("V4 role is not closed")
    canonical_schema = json.dumps(
        response_schema,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return (
        f"{V4_ROLE_INSTRUCTIONS[role]}\n"
        "禁止使用任何工具或讀取工作區。\n"
        "輸出必須是單一 JSON object，不得有 Markdown code fence。\n"
        f"JSON Schema：{canonical_schema}\n\n"
        f"任務：\n{prompt}"
    ).encode("utf-8")


def _requeue_stale_processing(
    queue_root: Path,
    exact_namespaces: frozenset[str] | None = None,
) -> None:
    """回收 worker 中斷後遺留的 processing 工作。"""
    processing = queue_root / "processing"
    outbox = queue_root / "outbox"
    if not processing.exists():
        return
    cutoff = time.time() - STALE_PROCESSING_SECONDS
    for source in sorted(processing.glob("*.json")):
        if exact_namespaces is not None:
            try:
                selected_request = json.loads(source.read_text(encoding="utf-8"))
                validate_external_request(selected_request)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if str(selected_request["namespace"]) not in exact_namespaces:
                continue
        try:
            if source.stat().st_mtime > cutoff:
                continue
        except FileNotFoundError:
            continue
        attempt_marker = _production_attempt_marker(queue_root, source.stem)
        if attempt_marker.exists() or attempt_marker.is_symlink():
            request = json.loads(source.read_text(encoding="utf-8"))
            validate_external_request(request)
            if request["job_id"] != source.stem:
                raise ProductionAttemptEvidenceError(
                    "production attempt evidence identity mismatch"
                )
            attempt_evidence = _begin_production_attempt(queue_root, request)
            inbox_path = queue_root / "inbox" / source.name
            failed_path = queue_root / "failed" / source.name
            try:
                if not inbox_path.exists() and not failed_path.exists():
                    atomic_write_json(
                        failed_path,
                        {
                            "schema_version": SCHEMA_VERSION,
                            "job_id": source.stem,
                            "request_sha256": request.get("request_sha256"),
                            "error_type": "RuntimeError",
                            "completed_at": datetime.now().astimezone().isoformat(
                                timespec="seconds"
                            ),
                        },
                    )
                archive_path = queue_root / "archive" / source.name
                archive_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.replace(source, archive_path)
                except FileNotFoundError:
                    continue
                _finish_production_attempt(
                    attempt_evidence,
                    "succeeded" if inbox_path.exists() else "failed",
                )
            finally:
                _close_production_attempt(attempt_evidence)
            continue
        target = outbox / source.name
        if target.exists():
            continue
        outbox.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(source, target)
        except FileNotFoundError:
            continue


def _claim_next(
    queue_root: Path,
    exact_run_ids: Iterable[str] | None = None,
    *, exclude_job_ids: frozenset[str] = frozenset(),
) -> Path | None:
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    exact_namespaces = (
        frozenset(
            hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
            for run_id in selected_run_ids
        )
        if selected_run_ids is not None
        else None
    )
    _requeue_stale_processing(queue_root, exact_namespaces)
    outbox = queue_root / "outbox"
    processing = queue_root / "processing"
    sources = list(outbox.glob("*.json")) if outbox.exists() else []
    sources = [p for p in sources if p.stem not in exclude_job_ids]
    if exact_namespaces is not None:
        selected_sources: list[Path] = []
        for source in sources:
            try:
                request = json.loads(source.read_text(encoding="utf-8"))
                validate_external_request(request)
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if str(request["namespace"]) in exact_namespaces:
                selected_sources.append(source)
        sources = selected_sources
        if not sources:
            return None
    processing.mkdir(parents=True, exist_ok=True)

    def priority(source: Path) -> tuple[int, int, str]:
        try:
            request = json.loads(source.read_text(encoding="utf-8"))
            validate_external_request(request)
            queued_at = source.stat().st_mtime_ns
        except Exception:
            return 2, 0, source.name
        # 原子 claim／restore 保留 mtime；同角色依到件時間，名稱只作同時到件的決勝。
        return (0 if request["role"] == "reviewer" else 1), queued_at, source.name

    for source in sorted(sources, key=priority):
        target = processing / source.name
        try:
            os.replace(source, target)
        except FileNotFoundError:
            continue
        return target
    return None


def _peek_next_model(
    queue_root: Path,
    exact_run_ids: Iterable[str] | None = None,
    *, exclude_job_ids: frozenset[str] = frozenset(),
) -> tuple[str, str] | None:
    """不 claim 工作，只讀取與 `_claim_next` 相同優先序的 model 與 job id。"""
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    exact_namespaces = (
        frozenset(
            hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
            for run_id in selected_run_ids
        )
        if selected_run_ids is not None
        else None
    )
    _requeue_stale_processing(queue_root, exact_namespaces)
    outbox = queue_root / "outbox"
    sources = list(outbox.glob("*.json")) if outbox.exists() else []
    sources = [p for p in sources if p.stem not in exclude_job_ids]
    candidates: list[tuple[int, int, str, str]] = []
    for source in sources:
        try:
            request = json.loads(source.read_text(encoding="utf-8"))
            validate_external_request(request)
            queued_at = source.stat().st_mtime_ns
        except (OSError, json.JSONDecodeError, ValueError):
            if exact_namespaces is None:
                candidates.append((2, 0, source.name, ""))
            continue
        if exact_namespaces is not None and str(request["namespace"]) not in exact_namespaces:
            continue
        candidates.append(
            (0 if request["role"] == "reviewer" else 1, queued_at, source.name, str(request["model"]))
        )
    if not candidates:
        return None
    _priority, _queued_at, name, model = min(candidates)
    return model, Path(name).stem


def _restore_unattempted_claim(queue_root: Path, processing_path: Path) -> None:
    """Admission 拒絕時原子放回尚未建立 production attempt 的工作。"""
    target = queue_root / "outbox" / processing_path.name
    if target.exists() or not processing_path.exists():
        raise ValueError("unattempted production claim cannot be restored")
    target.parent.mkdir(parents=True, exist_ok=True)
    os.replace(processing_path, target)
    try:
        processing_path.parent.rmdir()
    except OSError:
        pass


def _production_attempt_marker(queue_root: Path, job_id: str) -> Path:
    return queue_root / "production-attempts" / f"{job_id}.attempt"


def _attempt_payload(
    job_id: str,
    request_sha256: str,
    attempt_status: str,
) -> dict[str, object]:
    return {
        "schema_version": 1,
        "job_id": job_id,
        "request_sha256": request_sha256,
        "attempt_status": attempt_status,
    }


def _encode_attempt_payload(payload: dict[str, object]) -> bytes:
    return (
        json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )


def _write_all(descriptor: int, encoded: bytes) -> None:
    offset = 0
    while offset < len(encoded):
        written = os.write(descriptor, encoded[offset:])
        if written <= 0:
            raise ProductionAttemptEvidenceError(
                "production attempt evidence write failed"
            )
        offset += written


def _assert_attempt_directory_identity(evidence: ProductionAttemptEvidence) -> None:
    try:
        current = evidence.marker_path.parent.lstat()
        opened = os.fstat(evidence.directory_descriptor)
    except OSError as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory changed"
        ) from error
    if (
        stat.S_ISLNK(current.st_mode)
        or not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
        or opened.st_uid != os.getuid()
        or opened.st_mode & 0o022
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory changed"
        )


def _assert_attempt_marker_identity(evidence: ProductionAttemptEvidence) -> None:
    try:
        current = os.stat(
            evidence.marker_path.name,
            dir_fd=evidence.directory_descriptor,
            follow_symlinks=False,
        )
        opened = os.fstat(evidence.marker_descriptor)
    except OSError as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence changed"
        ) from error
    if (
        stat.S_ISLNK(current.st_mode)
        or not stat.S_ISREG(current.st_mode)
        or not stat.S_ISREG(opened.st_mode)
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
        or opened.st_uid != os.getuid()
        or stat.S_IMODE(opened.st_mode) != 0o600
        or not 2 <= opened.st_size <= MAX_PRODUCTION_ATTEMPT_BYTES
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt evidence changed"
        )
    _assert_attempt_directory_identity(evidence)


def _read_attempt_payload(evidence: ProductionAttemptEvidence) -> dict[str, object]:
    _assert_attempt_marker_identity(evidence)
    try:
        os.lseek(evidence.marker_descriptor, 0, os.SEEK_SET)
        expected_size = os.fstat(evidence.marker_descriptor).st_size
        encoded = os.read(
            evidence.marker_descriptor,
            MAX_PRODUCTION_ATTEMPT_BYTES + 1,
        )
    except OSError as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence cannot be read"
        ) from error
    if len(encoded) != expected_size or len(encoded) > MAX_PRODUCTION_ATTEMPT_BYTES:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence size changed"
        )
    try:
        payload = json.loads(
            encoded,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                ValueError("non-finite JSON constant")
            ),
        )
    except (UnicodeDecodeError, ValueError) as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence JSON is invalid"
        ) from error
    if not isinstance(payload, dict) or set(payload) != {
        "attempt_status",
        "job_id",
        "request_sha256",
        "schema_version",
    }:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence schema is invalid"
        )
    if (
        type(payload.get("schema_version")) is not int
        or payload["schema_version"] != 1
        or type(payload.get("job_id")) is not str
        or SAFE_ATTEMPT_JOB_ID.fullmatch(payload["job_id"]) is None
        or type(payload.get("request_sha256")) is not str
        or SAFE_SHA256.fullmatch(payload["request_sha256"]) is None
        or type(payload.get("attempt_status")) is not str
        or payload["attempt_status"] not in PRODUCTION_ATTEMPT_STATES
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt evidence schema is invalid"
        )
    if (
        payload["job_id"] != evidence.job_id
        or payload["request_sha256"] != evidence.request_sha256
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt evidence identity mismatch"
        )
    _assert_attempt_marker_identity(evidence)
    return payload


def _open_attempt_directory(marker_directory: Path) -> int:
    try:
        marker_directory.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory cannot be created"
        ) from error
    try:
        before = marker_directory.lstat()
    except OSError as error:
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory is unavailable"
        ) from error
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISDIR(before.st_mode)
        or before.st_uid != os.getuid()
        or before.st_mode & 0o022
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory is unsafe"
        )
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor = -1
    try:
        descriptor = os.open(marker_directory, flags)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        after = os.fstat(descriptor)
        current = marker_directory.lstat()
    except OSError as error:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory cannot be opened"
        ) from error
    if (
        not stat.S_ISDIR(after.st_mode)
        or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino)
        or after.st_uid != os.getuid()
        or after.st_mode & 0o022
    ):
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)
        raise ProductionAttemptEvidenceError(
            "production attempt evidence directory changed"
        )
    return descriptor


def _begin_production_attempt(
    queue_root: Path,
    request: dict[str, Any],
) -> ProductionAttemptEvidence:
    job_id = request.get("job_id")
    request_sha256 = request.get("request_sha256")
    if (
        type(job_id) is not str
        or SAFE_ATTEMPT_JOB_ID.fullmatch(job_id) is None
        or type(request_sha256) is not str
        or SAFE_SHA256.fullmatch(request_sha256) is None
    ):
        raise ProductionAttemptEvidenceError(
            "production attempt identity is invalid"
        )
    marker = _production_attempt_marker(queue_root, job_id)
    directory_descriptor = _open_attempt_directory(marker.parent)
    marker_descriptor = -1
    is_new = False
    try:
        flags = (
            os.O_RDWR
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            marker_descriptor = os.open(
                marker.name,
                flags,
                0o600,
                dir_fd=directory_descriptor,
            )
            is_new = True
        except FileExistsError:
            marker_descriptor = os.open(
                marker.name,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=directory_descriptor,
            )
        evidence = ProductionAttemptEvidence(
            directory_descriptor=directory_descriptor,
            marker_descriptor=marker_descriptor,
            marker_path=marker,
            job_id=job_id,
            request_sha256=request_sha256,
            attempt_status="started",
            is_new=is_new,
        )
        if is_new:
            os.fchmod(marker_descriptor, 0o600)
            _write_all(
                marker_descriptor,
                _encode_attempt_payload(
                    _attempt_payload(job_id, request_sha256, "started")
                ),
            )
            os.fsync(marker_descriptor)
            os.fsync(directory_descriptor)
        payload = _read_attempt_payload(evidence)
        evidence.attempt_status = str(payload["attempt_status"])
        return evidence
    except Exception as error:
        if marker_descriptor >= 0:
            os.close(marker_descriptor)
        fcntl.flock(directory_descriptor, fcntl.LOCK_UN)
        os.close(directory_descriptor)
        if isinstance(error, ProductionAttemptEvidenceError):
            raise
        raise ProductionAttemptEvidenceError(
            "production attempt evidence cannot be opened"
        ) from error


def _finish_production_attempt(
    evidence: ProductionAttemptEvidence,
    attempt_status: str,
) -> None:
    if attempt_status not in {"succeeded", "failed"}:
        raise ProductionAttemptEvidenceError(
            "production attempt terminal status is invalid"
        )
    payload = _read_attempt_payload(evidence)
    current_status = str(payload["attempt_status"])
    if current_status in {"succeeded", "failed"}:
        evidence.attempt_status = current_status
        return
    temp_name = (
        f".{evidence.marker_path.name}.{os.getpid()}."
        f"{secrets.token_hex(8)}.tmp"
    )
    temp_descriptor = -1
    try:
        temp_descriptor = os.open(
            temp_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=evidence.directory_descriptor,
        )
        os.fchmod(temp_descriptor, 0o600)
        _write_all(
            temp_descriptor,
            _encode_attempt_payload(
                _attempt_payload(
                    evidence.job_id,
                    evidence.request_sha256,
                    attempt_status,
                )
            ),
        )
        os.fsync(temp_descriptor)
        _assert_attempt_marker_identity(evidence)
        os.replace(
            temp_name,
            evidence.marker_path.name,
            src_dir_fd=evidence.directory_descriptor,
            dst_dir_fd=evidence.directory_descriptor,
        )
        os.fsync(evidence.directory_descriptor)
        os.close(evidence.marker_descriptor)
        evidence.marker_descriptor = os.open(
            evidence.marker_path.name,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=evidence.directory_descriptor,
        )
        evidence.attempt_status = attempt_status
        committed = _read_attempt_payload(evidence)
        if committed["attempt_status"] != attempt_status:
            raise ProductionAttemptEvidenceError(
                "production attempt terminal evidence is invalid"
            )
    except Exception as error:
        if isinstance(error, ProductionAttemptEvidenceError):
            raise
        raise ProductionAttemptEvidenceError(
            "production attempt evidence cannot be finalized"
        ) from error
    finally:
        if temp_descriptor >= 0:
            try:
                os.close(temp_descriptor)
            except OSError:
                pass
        try:
            os.unlink(temp_name, dir_fd=evidence.directory_descriptor)
        except FileNotFoundError:
            pass


def _close_production_attempt(evidence: ProductionAttemptEvidence | None) -> None:
    if evidence is None:
        return
    try:
        os.close(evidence.marker_descriptor)
    except OSError:
        pass
    try:
        fcntl.flock(evidence.directory_descriptor, fcntl.LOCK_UN)
    finally:
        try:
            os.close(evidence.directory_descriptor)
        except OSError:
            pass


def _schema_path_is_closed(
    response_schema: object,
    path: tuple[str | int, ...],
) -> bool:
    current = response_schema
    for token in path:
        if not isinstance(current, dict):
            return False
        if type(token) is str:
            if SAFE_SCHEMA_PATH_TOKEN.fullmatch(token) is None or current.get("type") != "object":
                return False
            properties = current.get("properties")
            if not isinstance(properties, dict) or token not in properties:
                return False
            current = properties[token]
        elif type(token) is int:
            if (
                token < 0
                or token > MAX_SCHEMA_ARRAY_INDEX
                or current.get("type") != "array"
            ):
                return False
            current = current.get("items")
        else:
            return False
    return isinstance(current, dict)


def _closed_schema_diagnostics(
    source: object,
    response_schema: object,
) -> list[dict[str, object]]:
    if type(source) is tuple:
        diagnostics = source
    else:
        if getattr(source, "result_validation", None) != "SCHEMA_MISMATCH":
            return []
        diagnostics = getattr(source, "schema_diagnostics", None)
    if type(diagnostics) is not tuple:
        return []
    closed: list[dict[str, object]] = []
    for diagnostic in diagnostics:
        if len(closed) >= MAX_SCHEMA_DIAGNOSTICS or type(diagnostic) is not SchemaDiagnostic:
            break
        keyword = diagnostic.keyword
        path = diagnostic.path
        if (
            type(keyword) is not str
            or keyword not in SCHEMA_DIAGNOSTIC_KEYWORDS
            or type(path) is not tuple
            or len(path) > MAX_SCHEMA_DIAGNOSTIC_DEPTH
            or not _schema_path_is_closed(response_schema, path)
        ):
            continue
        item: dict[str, object] = {"keyword": keyword, "path": list(path)}
        value_type = diagnostic.value_type
        char_count = diagnostic.char_count
        value_sha256 = diagnostic.value_sha256
        if (
            keyword == "minLength"
            and value_type == "string"
            and type(char_count) is int
            and 0 <= char_count <= MAX_SCHEMA_OBSERVATION_CHAR_COUNT
            and type(value_sha256) is str
            and SAFE_SHA256.fullmatch(value_sha256) is not None
        ):
            item.update(
                {
                    "type": value_type,
                    "char_count": char_count,
                    "value_sha256": value_sha256,
                }
            )
        closed.append(item)
    return closed


def _closed_broker_diagnostic(
    broker_result: object,
    response_schema: object,
) -> dict[str, object]:
    replay_status = getattr(broker_result, "replay_status", None)
    if type(replay_status) is not str or replay_status not in REPLAY_STATUS_STATES:
        replay_status = "INVALID"

    process_count = getattr(broker_result, "process_count", None)
    if (
        type(process_count) not in {int, str}
        or type(process_count) is bool
        or process_count not in PROCESS_COUNT_STATES
    ):
        process_count = "UNKNOWN"

    outcome = getattr(broker_result, "outcome", None)
    if outcome is not None and (type(outcome) is not str or outcome not in OUTCOME_STATES):
        outcome = None

    result_validation = getattr(broker_result, "result_validation", None)
    if type(result_validation) is not str or result_validation not in RESULT_VALIDATION_STATES:
        result_validation = "NOT_EVALUATED"

    diagnostic: dict[str, object] = {
        "replay_status": replay_status,
        "process_count": process_count,
        "outcome": outcome,
        "result_validation": result_validation,
    }
    schema_diagnostics = _closed_schema_diagnostics(broker_result, response_schema)
    if schema_diagnostics:
        diagnostic["schema_diagnostics"] = schema_diagnostics
    json_diagnostic = getattr(broker_result, "json_diagnostic", None)
    if (
        result_validation == "JSON_INVALID"
        and type(json_diagnostic) is str
        and json_diagnostic in JSON_DIAGNOSTIC_STATES
    ):
        diagnostic["json_diagnostic"] = json_diagnostic
    return diagnostic


def _closed_error_code(error: BaseException) -> str | None:
    error_code = getattr(error, "error_code", None)
    if type(error_code) is str and error_code in CLOSED_GEMINI_ERROR_CODES:
        return error_code
    return None


def _translation_queue_root(queue_root: Path) -> Path:
    inferred = queue_root.parent.parent if queue_root.parent.name == "lanes" else queue_root
    return Path(os.environ.get("PANTHEON_RUNTIME_QUEUE_ROOT", str(inferred))).resolve()


def _translation_dispatch_lane(
    queue_root: Path, lane: str | None, request: dict[str, Any] | None = None,
) -> str | None:
    """從既有 lane 路徑／服務識別決定是否需要來源 authority。"""
    path_lane = queue_root.name if queue_root.parent.name == "lanes" else None
    label = os.environ.get("PANTHEON_RUNTIME_SERVICE_LABEL", "")
    service_lane = label.removeprefix("com.pantheon.agy-gemini-") if label.startswith("com.pantheon.agy-gemini-") else None
    candidates = [value for value in (lane, path_lane, service_lane) if value is not None]
    translation_lanes = {value for value in candidates if value in {"i18n-new", "i18n-rewrite"}}
    if translation_lanes and len(set(candidates)) != 1:
        raise ValueError("translation dispatch lane identities differ")
    if translation_lanes:
        return next(iter(translation_lanes))
    if request is not None:
        registry = _translation_queue_root(queue_root) / "runs" / f"{request['namespace']}.json"
        if registry.exists() or registry.is_symlink():
            state = read_closed_json_artifact(registry, max_bytes=4 * 1024 * 1024, label="translation dispatch registry")
            identity = state.get("identity_envelope") or {}
            if (state.get("lane") in {"i18n-new", "i18n-rewrite"}
                    or state.get("mode") == "translate_existing"
                    or (isinstance(identity, dict) and identity.get("mode") == "translate_existing")
                    or Path(str(state.get("run_dir", ""))).parent.name == "translation-runs"):
                if state.get("lane") not in {"i18n-new", "i18n-rewrite"}:
                    raise ValueError("translation dispatch registered lane is missing")
                return str(state["lane"])
    return None


def _translation_coordinator_lock(root: Path, inherited_fd: int | None) -> int | None:
    """沿用 coordinator 交接鎖；內部 runner 使用同一 descriptor，不重建同步機制。"""
    path = root / "coordinator.lock"
    if inherited_fd is not None:
        observed = os.fstat(inherited_fd)
        expected = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(observed.st_mode) or (observed.st_dev, observed.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError("translation coordinator lock identity differs")
        fcntl.flock(inherited_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return None
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("translation coordinator lock is not regular")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


def _translation_source_git(actor_root: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    """僅讀本地物件；缺少物件不得由 partial clone 隱式 fetch。"""
    try:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", str(actor_root), *args],
            input=input_bytes, check=True, capture_output=True, timeout=30,
            **formal_runtime.runtime_work_child_transport(
                {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"},
            ),
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("translation published source Git lookup failed") from error


def _translation_published_sha(
    actor_root: Path, root: Path, state: dict[str, Any], brief: dict[str, Any],
    read: Callable[[Path, str], dict[str, Any]], content_sha: str | None,
) -> str:
    """用既有 ledger／replacement lineage 綁定已發布來源，不建立第二份 authority。"""
    from scripts import agy_multilingual_pipeline as multilingual

    if content_sha is None:
        content_sha = _translation_source_git(
            actor_root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}",
        ).decode("ascii").strip()
    if SOURCE_COMMIT_SHA.fullmatch(content_sha) is None:
        raise ValueError("translation published source SHA is invalid")
    state_directory = os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", "")
    state_root = Path(state_directory)
    if not state_directory or not state_root.is_absolute() or state_root.resolve() != state_root:
        raise ValueError("translation publisher state root is not canonical")
    ledger = read_closed_json_artifact(
        state_root / "ledger.json", max_bytes=4 * 1024 * 1024,
        label="translation publisher ledger",
    )
    if type(ledger.get("schema_version")) is not int or ledger["schema_version"] != 1:
        raise ValueError("translation publisher ledger schema differs")

    lane = state["lane"]
    lineage_run = state["run_id"]
    # 原生 registered run 不屬於 publisher 的 auto 排程清單；replacement 不走此分支。
    native_registered = not lineage_run.startswith("auto-i18n-") and "replacement_of" not in state
    if "replacement_of" in state:
        parent_id = state["replacement_of"]
        if (
            type(parent_id) is not str or EXACT_RUN_ID_PATTERN.fullmatch(parent_id) is None
            or lineage_run != parent_id + "-replacement-01"
            or state.get("replacement_reason") not in multilingual.TRANSLATION_REPLACEMENT_REASONS
        ):
            raise ValueError("translation published replacement lineage differs")
        parent_dir = root / "translation-runs" / parent_id
        parent = read(
            root / "runs" / (hashlib.sha256(parent_id.encode()).hexdigest()[:24] + ".json"),
            "translation replacement parent",
        )
        if (
            parent.get("run_id") != parent_id or parent.get("run_dir") != str(parent_dir)
            or parent.get("schema_version") != multilingual.SCHEMA_VERSION
            or parent.get("lane") != lane or parent.get("status") != "failed"
            or parent.get("identity_envelope") != state["identity_envelope"]
            or "replacement_of" in parent
        ):
            raise ValueError("translation published replacement parent differs")
        parent_brief = multilingual._normalize_registered_translation_brief(
            read(parent_dir / "brief.json", "translation replacement parent brief"),
            parent_dir, trusted_state=parent,
        )
        if {**brief, "run_id": parent_id} != parent_brief:
            raise ValueError("translation published replacement source differs")
        lineage_run = parent_id

    article_id = brief["articles"][0]["source_article_id"]
    matches = 0
    for ledger_key, source_lane in (("published_runs", "i18n-new"), ("rewrite_released_runs", "i18n-rewrite")):
        entries = ledger.get(ledger_key)
        if not isinstance(entries, list):
            raise ValueError("translation publisher ledger entries differ")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("translation publisher ledger entry differs")
            article_ids = entry.get("article_ids", [])
            if not isinstance(article_ids, list) or article_id not in article_ids:
                continue
            published_sha = entry.get("commit_sha")
            if type(published_sha) is not str or SOURCE_COMMIT_SHA.fullmatch(published_sha) is None:
                raise ValueError("translation published commit is missing")
            # 同文章後續發布也必須已在本地 ref；不能拿舊版本剛好匹配 brief 當作放行。
            _translation_source_git(actor_root, "merge-base", "--is-ancestor", published_sha, content_sha)
            if native_registered and source_lane == lane:
                source_run = entry.get("run_id")
                if type(source_run) is not str or not source_run.strip():
                    raise ValueError("translation published run identity differs")
                matches += 1
                continue
            translation_runs = entry.get("translation_run_ids", [])
            if source_lane == lane and isinstance(translation_runs, list) and lineage_run in translation_runs:
                source_run = entry.get("run_id")
                if type(source_run) is not str or not source_run.strip() or any(
                    multilingual.translation_run_id(source_run, article_id, item["locale"]) != lineage_run
                    for item in brief["articles"]
                ):
                    raise ValueError("translation published run identity differs")
                matches += 1
    if matches == 0 or (not native_registered and matches != 1):
        raise ValueError("translation published source authority is missing or ambiguous")
    return content_sha


def _load_published_translation_source(actor_root: Path, content_sha: str, article_id: str) -> dict[str, Any]:
    """固定 SHA 的有界內容投影；不 checkout、不執行投影內的 Python。"""
    from scripts import agy_multilingual_pipeline as multilingual

    policy_path = multilingual.pipeline.POLICY_V2_PATH.as_posix()
    required = {"package.json", policy_path, "app/web/static/article-registry.js", "app/web/static/article-meta.js"}
    listing = _translation_source_git(
        actor_root, "ls-tree", "-r", "-z", "-l", content_sha, "--",
        "app/web/static", policy_path, "package.json",
    )
    if len(listing) > 512 * 1024:
        raise ValueError("translation content tree exceeds closed size")
    files: list[tuple[str, str, int]] = []
    total = 0
    for record in listing.split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        relative = raw_path.decode("utf-8")
        if relative not in required and not (relative.startswith("app/web/static/") and relative.endswith(".js")):
            continue
        mode, kind, oid, size_text = metadata.decode("ascii").split()
        if (
            mode not in {"100644", "100755"} or kind != "blob"
            or SOURCE_COMMIT_SHA.fullmatch(oid) is None
            or relative.startswith("/") or "\\" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))
        ):
            raise ValueError("translation content projection path or mode is invalid")
        size = int(size_text)
        total += size
        files.append((relative, oid, size))
        if not 0 <= size <= MAX_TRANSLATION_CONTENT_FILE_BYTES or total > MAX_TRANSLATION_CONTENT_BYTES or len(files) > MAX_TRANSLATION_CONTENT_FILES:
            raise ValueError("translation content projection exceeds closed size")
    paths = {path for path, _oid, _size in files}
    if not required <= paths or len(paths) != len(files):
        raise ValueError("translation content projection dependencies are missing")
    blobs = _translation_source_git(
        actor_root, "cat-file", "--batch",
        input_bytes="".join(oid + "\n" for _path, oid, _size in files).encode("ascii"),
    )
    if len(blobs) > total + len(files) * 128:
        raise ValueError("translation content blob batch exceeds closed size")
    with tempfile.TemporaryDirectory(prefix="agy-translation-source-") as directory:
        snapshot = Path(directory)
        offset = 0
        for relative, oid, size in files:
            end = blobs.find(b"\n", offset)
            expected_header = f"{oid} blob {size}".encode("ascii")
            if end < 0 or blobs[offset:end] != expected_header:
                raise ValueError("translation content blob identity differs")
            start = end + 1
            offset = start + size + 1
            if blobs[offset - 1:offset] != b"\n":
                raise ValueError("translation content blob size differs")
            target = snapshot / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output:
                output.write(blobs[start:offset - 1])
        if offset != len(blobs):
            raise ValueError("translation content blob batch has trailing data")
        try:
            return multilingual.load_source_article(snapshot, article_id)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("translation content snapshot loader failed") from error


def published_translation_source_loader(
    actor_root: Path,
    queue_root: Path,
    state: dict[str, Any],
    brief: dict[str, Any],
    *,
    content_sha: str | None = None,
) -> Callable[[Path, str], dict[str, Any]]:
    """沿用 publisher ledger authority，為 replacement 提供固定發布 SHA 的來源 loader。"""
    root = queue_root.resolve()
    if queue_root.is_symlink():
        raise ValueError("translation published source queue root is not canonical")

    def read(path: Path, label: str) -> dict[str, Any]:
        path.relative_to(root)
        current = path
        while current != root:
            if current.is_symlink():
                raise ValueError("translation published source authority path is not canonical")
            current = current.parent
        if path.name == "brief.json":
            from scripts import agy_multilingual_pipeline as multilingual

            return multilingual.read_translation_brief_payload(path)
        return read_closed_json_artifact(
            path,
            max_bytes=4 * 1024 * 1024,
            label=label,
        )

    resolved_actor = actor_root.resolve()
    resolved_sha = _translation_published_sha(
        resolved_actor,
        root,
        state,
        brief,
        read,
        content_sha,
    )
    source_ids = {
        str(item["source_article_id"])
        for item in brief["articles"]
    }

    def load(_repo_root: Path, article_id: str) -> dict[str, Any]:
        if article_id not in source_ids:
            raise ValueError("translation published source article differs")
        return _load_published_translation_source(
            resolved_actor,
            resolved_sha,
            article_id,
        )

    return load


def _validate_translation_dispatch(
    queue_root: Path, request: dict[str, Any], lane: str | None,
    content_sha: str | None = None,
) -> str | None:
    """在既有 provider 邊界拒絕無綁定、舊契約或來源改版的翻譯工作。"""
    translation_lane = _translation_dispatch_lane(queue_root, lane, request)
    if translation_lane is None:
        return
    from scripts import agy_multilingual_pipeline as multilingual

    root = _translation_queue_root(queue_root)
    expected_job_root = root / "lanes" / translation_lane
    if queue_root.resolve() != expected_job_root or queue_root.is_symlink():
        raise ValueError("translation dispatch queue identity differs")

    def read(path: Path, label: str) -> dict[str, Any]:
        path.relative_to(root)
        current = path
        while current != root:
            if current.is_symlink():
                raise ValueError("translation dispatch authority path is not canonical")
            current = current.parent
        if path.name == "brief.json":
            return multilingual.read_translation_brief_payload(path)
        return read_closed_json_artifact(path, max_bytes=4 * 1024 * 1024, label=label)

    namespace = str(request["namespace"])
    state = read(root / "runs" / f"{namespace}.json", "translation dispatch registry")
    run_id = state.get("run_id")
    if (
        type(run_id) is not str
        or EXACT_RUN_ID_PATTERN.fullmatch(run_id) is None
        or hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24] != namespace
        or state.get("schema_version") != multilingual.SCHEMA_VERSION
        or state.get("status") != "active"
        or state.get("lane") != translation_lane
    ):
        raise ValueError("translation dispatch registered identity differs")
    run_dir = root / "translation-runs" / run_id
    if state.get("run_dir") != str(run_dir):
        raise ValueError("translation dispatch run directory differs")
    if state.get("last_job_id") not in {None, request["job_id"]}:
        raise ValueError("translation dispatch job is no longer current")
    brief = multilingual._normalize_registered_translation_brief(
        read(run_dir / "brief.json", "translation dispatch brief"),
        run_dir,
        trusted_state=state,
    )
    if brief["run_id"] != run_id:
        raise ValueError("translation dispatch brief identity differs")
    source_ids = {item["source_article_id"] for item in brief["articles"]}
    if len(source_ids) != 1 or state.get("identity_envelope") != multilingual.translation_identity_envelope(
        next(iter(source_ids)), translation_lane,
    ):
        raise ValueError("translation dispatch source identity differs")
    actor_root = Path(os.environ.get("PANTHEON_RUNTIME_ACTOR_ROOT", str(Path(__file__).resolve().parents[1])))
    content_sha = _translation_published_sha(actor_root, root, state, brief, read, content_sha)
    for item in brief["articles"]:
        multilingual.validate_source_contract(item["source"])
        current_source = _load_published_translation_source(actor_root, content_sha, item["source_article_id"])
        if multilingual.source_sha256(current_source) != item["source_sha256"]:
            raise ValueError("translation dispatch source drift")
    return content_sha


def _check_response_result_bytes(result: object) -> None:
    """只加可序列化結果硬界；壞型別仍由原schema／writer失敗路徑處理。"""
    try:
        size = len(compact_json_bytes(result))
    except (TypeError, ValueError):
        return
    if size > MAX_RESULT_BYTES:
        raise GeminiApiFailure("API_RESPONSE_INVALID", response_bytes_exceeded=True)


def _validate_create_dispatch(queue_root: Path, request: dict[str, Any]) -> None:
    """送模前核對既有 state pin 與實際公開輸入，不建立新 broker。"""
    from scripts import agy_seo_copy_pipeline as pipeline

    root = _translation_queue_root(queue_root)
    state_path = root / "runs" / f"{request['namespace']}.json"
    public = None
    for marker in ("public brief:\n", "public brief（本次唯一文章素材）:\n"):
        offset = request["prompt"].find(marker)
        if offset >= 0:
            try:
                public, _ = json.JSONDecoder().raw_decode(request["prompt"][offset + len(marker):])
            except (TypeError, ValueError):
                pass
            break
    if not state_path.is_file():
        if isinstance(public, dict) and public.get("inputContract") == "locale_matrix":
            raise ValueError("registered create input state is missing before dispatch")
        return
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if isinstance(public, dict) and public.get("inputContract") == "locale_matrix" and "create_input" not in state:
        raise ValueError("registered create input is missing for new-contract prompt")
    run_dir = Path(str(state.get("run_dir") or ""))
    if not (run_dir / "brief.json").is_file() and "create_input" not in state:
        return
    brief = json.loads((run_dir / "brief.json").read_text(encoding="utf-8"))
    binding = pipeline.check_create_run_input(run_dir, root, brief)
    if isinstance(public, dict) and public.get("inputContract") == "locale_matrix" and binding is None:
        raise ValueError("registered create input is missing for new-contract prompt")
    if binding is None:
        from scripts import agy_content_publisher as publisher
        actor = pipeline.CREATE_INPUT_REPO_ROOT
        if publisher.resolve_locale_policy(actor) is not None:
            control = os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT")
            if not control:
                raise ValueError("locale dispatch requires explicit publisher state root")
            publisher.assert_locale_dispatch(actor, root, Path(control), state)
    if binding is not None and request["role"] == "writer":
        # 依登記語系重建寫稿要求。繁中初稿指定的段落數比審稿接受的範圍窄。
        zhtw = binding["source"]["locale"] == "zh-TW"
        allowed = [
            pipeline._writer_create_public_brief(item, zhtw_create_shape=zhtw)
            for item in [brief, *({**brief, "articles": [article]} for article in brief["articles"])]
        ]
        if public not in allowed:
            raise ValueError("registered create input differs from queued Writer prompt")


def process_once(
    queue_root: Path,
    *,
    generate_json: GenerateJson = _cli_generate_json,
    clock: Callable[[], float] | None = None,
    lane: str | None = None,
    exact_run_ids: Iterable[str] | None = None,
    _coordinator_lock_fd: int | None = None,
) -> dict[str, Any]:
    selected_run_ids = _normalize_exact_run_ids(exact_run_ids)
    translation_lock_fd: int | None = None
    translation_content_sha: str | None = None
    from scripts import agy_content_publisher as publisher
    processing_path: Path | None = None
    archive_path: Path | None = None
    job_id = ""
    held_job_ids: set[str] = set()
    request: dict[str, Any] = {}
    broker_diagnostic: dict[str, object] | None = None
    credential_pool: dict[str, str] | None = None
    production_attempt_evidence: ProductionAttemptEvidence | None = None
    production_api_key: str | None = None
    production_state_path: Path | None = None
    production_manifest_sha256: str | None = None
    provider_stage_started = False
    cooldown_seconds: int | None = None
    clock_function = clock or time.time
    work_scope = ExitStack()
    try:
        # admission 失敗沿用原 failed 回傳；lease 留到錯誤紀錄與 finally 結束。
        if os.environ.get("PANTHEON_FORMAL_RUNTIME") == "1":
            work_scope.enter_context(formal_runtime.runtime_work_lease(
                Path(os.environ.get("PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", ""))
            ))
        if lane is not None and _coordinator_lock_fd is None:
            work_scope.callback(publisher._DISPATCH_MAY_WAIT.reset, publisher._DISPATCH_MAY_WAIT.set(True))
        service_label = (
            f"com.pantheon.agy-gemini-{lane}"
            if lane is not None
            else os.environ.get("PANTHEON_RUNTIME_SERVICE_LABEL", "")
        )
        formal_runtime.validate_runtime_tick(
            service_label,
            queue_root=queue_root.resolve(),
            state_root=Path(
                os.environ.get(
                    "PANTHEON_RUNTIME_PUBLISHER_STATE_ROOT", Path.cwd()
                )
            ),
            actor_root=Path(
                os.environ.get("PANTHEON_RUNTIME_ACTOR_ROOT", Path.cwd())
            ),
            log_root=Path(
                os.environ.get("PANTHEON_RUNTIME_LOG_ROOT", Path.cwd())
            ),
        )
        if lane is not None and lane not in CONTENT_LANES:
            raise ValueError("unknown content lane")
        if _new_only_enabled() and lane != "new":
            return {
                "status": "disabled",
                "reason": "new_only",
                "lane": lane or "shared",
            }
        transport_block = _formal_production_transport_block(service_label)
        if transport_block is not None:
            return transport_block
        last_admission_hold: dict[str, Any] | None = None
        while True:
            selected = _peek_next_model(queue_root, selected_run_ids, exclude_job_ids=frozenset(held_job_ids))
            if selected is None:
                return last_admission_hold or {"status": "idle"}
            while selected is not None and (selected[0] != "" or _translation_dispatch_lane(queue_root, lane) is not None):
                _model, job_id = selected
                try:
                    request = read_closed_json_artifact(
                        queue_root / "outbox" / f"{job_id}.json",
                        max_bytes=4 * 1024 * 1024,
                        label="translation dispatch request",
                    )
                    validate_external_request(request)
                    _validate_create_dispatch(queue_root, request)
                    if request["job_id"] != job_id:
                        raise ValueError("request job id differs from queue filename")
                    if _translation_dispatch_lane(queue_root, lane, request) is not None:
                        try:
                            translation_lock_fd = _translation_coordinator_lock(
                                _translation_queue_root(queue_root), _coordinator_lock_fd,
                            )
                        except BlockingIOError:
                            return {"status": "busy", "reason": "coordinator_handoff"}
                    translation_content_sha = _validate_translation_dispatch(queue_root, request, lane, translation_content_sha)
                except publisher.CapacityStopHold as error:
                    return {"status": "busy", "reason": str(error), "job_id": job_id}
                except publisher.LocaleQuotaFull as error:
                    held_job_ids.add(job_id)
                    selected = _peek_next_model(queue_root, selected_run_ids, exclude_job_ids=frozenset(held_job_ids))
                    if selected is None:
                        return {"status": "daily_limit", "reason": str(error), "job_id": job_id}
                    continue
                except Exception:
                    # 沿用既有失敗終態，避免舊請求永久卡住同 lane；不建立 provider attempt。
                    processing_path = _claim_next(queue_root, selected_run_ids, **({"exclude_job_ids": frozenset(held_job_ids)} if held_job_ids else {}))
                    if processing_path is None:
                        return {"status": "idle"}
                    if processing_path.stem != job_id:
                        _restore_unattempted_claim(queue_root, processing_path)
                        processing_path = None
                        return {"status": "selection_changed"}
                    archive_path = queue_root / "archive" / f"{job_id}.json"
                    raise
                break
            pool_file = os.environ.get("AGY_GEMINI_CREDENTIAL_POOL_FILE", "").strip()
            provider_admission_enabled = bool(pool_file)
            credential_pool_transport = (
                provider_admission_enabled
                and os.environ.get("AGY_GEMINI_V4_BROKER") != "1"
            )
            if provider_admission_enabled:
                state_file = os.environ.get(
                    "AGY_GEMINI_CREDENTIAL_POOL_STATE_FILE",
                    "",
                ).strip()
                if not state_file:
                    raise ValueError("production allocator state path is required")
                production_state_path = Path(state_file)
                pool_payload, production_manifest_sha256 = _read_production_pool(
                    Path(pool_file)
                )
                cooldown_seconds = _production_cooldown_seconds()
                _production_daily_provider_admission_cap()
                selected_model, selected_job_id = selected
                if selected_model == "":
                    processing_path = _claim_next(queue_root, selected_run_ids, **({"exclude_job_ids": frozenset(held_job_ids)} if held_job_ids else {}))
                    if processing_path is None:
                        return {"status": "idle"}
                    job_id = processing_path.stem
                    archive_path = queue_root / "archive" / f"{job_id}.json"
                    request = json.loads(processing_path.read_text(encoding="utf-8"))
                    validate_external_request(request)
                    _validate_create_dispatch(queue_root, request)
                    raise ValueError("production request selection remained invalid")
                try:
                    excluded_slot_ids = (
                        _transport_retry_503_slots(
                            queue_root, request, pool_id=str(pool_payload["pool_id"]),
                            manifest_sha256=production_manifest_sha256,
                        ) if credential_pool_transport else frozenset()
                    )
                except Exception:
                    # 異常歷史沿原失敗終態，不留在 outbox 每輪重讀。
                    processing_path = _claim_next(queue_root, selected_run_ids, exclude_job_ids=frozenset(held_job_ids))
                    if processing_path is None:
                        return {"status": "idle"}
                    if processing_path.stem != selected_job_id:
                        _restore_unattempted_claim(queue_root, processing_path)
                        processing_path = None
                        return {"status": "selection_changed"}
                    archive_path = queue_root / "archive" / f"{selected_job_id}.json"
                    raise
                with production_slot_admission(
                    production_state_path,
                    pool_id=str(pool_payload["pool_id"]),
                    manifest_sha256=production_manifest_sha256,
                    model=selected_model,
                    provider_admission=True,
                    excluded_slot_ids=excluded_slot_ids,
                    clock=clock_function,
                ) as admission:
                    if not admission.allowed:
                        blocked = _admission_blocked_result(admission)
                        if excluded_slot_ids and admission.receipt.get("reason") != DAILY_PROVIDER_ADMISSION_CAP_REASON:
                            held_job_ids.add(selected_job_id)
                            last_admission_hold = blocked
                            if translation_lock_fd is not None:
                                os.close(translation_lock_fd)
                                translation_lock_fd = None
                            translation_content_sha = None
                            continue
                        return blocked
                processing_path = _claim_next(queue_root, selected_run_ids, **({"exclude_job_ids": frozenset(held_job_ids)} if held_job_ids else {}))
                if processing_path is None:
                    return {"status": "idle"}
                job_id = processing_path.stem
                archive_path = queue_root / "archive" / f"{job_id}.json"
                request = json.loads(processing_path.read_text(encoding="utf-8"))
                validate_external_request(request)
                _validate_create_dispatch(queue_root, request)
                if request["job_id"] != job_id:
                    raise ValueError("request job id differs from queue filename")
                if job_id != selected_job_id or request["model"] != selected_model:
                    _restore_unattempted_claim(queue_root, processing_path)
                    processing_path = None
                    return {"status": "selection_changed"}
                translation_content_sha = _validate_translation_dispatch(queue_root, request, lane, translation_content_sha)
                excluded_slot_ids = (
                    _transport_retry_503_slots(
                        queue_root, request, pool_id=str(pool_payload["pool_id"]),
                        manifest_sha256=production_manifest_sha256,
                    ) if credential_pool_transport else frozenset()
                )
                with production_slot_admission(
                    production_state_path,
                    pool_id=str(pool_payload["pool_id"]),
                    manifest_sha256=production_manifest_sha256,
                    model=selected_model,
                    provider_admission=True,
                    excluded_slot_ids=excluded_slot_ids,
                    clock=clock_function,
                ) as admission:
                    if not admission.allowed:
                        _restore_unattempted_claim(queue_root, processing_path)
                        processing_path = None
                        blocked = _admission_blocked_result(admission)
                        if excluded_slot_ids and admission.receipt.get("reason") != DAILY_PROVIDER_ADMISSION_CAP_REASON:
                            held_job_ids.add(selected_job_id)
                            last_admission_hold = blocked
                            if translation_lock_fd is not None:
                                os.close(translation_lock_fd)
                                translation_lock_fd = None
                            translation_content_sha = None
                            continue
                        return blocked
                    production_attempt_evidence = _begin_production_attempt(
                        queue_root,
                        request,
                    )
                    if not production_attempt_evidence.is_new:
                        raise ProductionAttemptReplay(
                            "production job already has attempt evidence"
                        )
                    if credential_pool_transport:
                        production_api_key, credential_pool = _credential_from_admission(
                            pool_payload,
                            production_manifest_sha256,
                            admission,
                        )
                    else:
                        admission.commit()
            else:
                processing_path = _claim_next(queue_root, selected_run_ids, **({"exclude_job_ids": frozenset(held_job_ids)} if held_job_ids else {}))
                if processing_path is None:
                    return {"status": "idle"}
                job_id = processing_path.stem
                archive_path = queue_root / "archive" / f"{job_id}.json"
                request = json.loads(processing_path.read_text(encoding="utf-8"))
                validate_external_request(request)
                _validate_create_dispatch(queue_root, request)
                if request["job_id"] != job_id:
                    raise ValueError("request job id differs from queue filename")

                translation_content_sha = _validate_translation_dispatch(queue_root, request, lane, translation_content_sha)

            break

        provider_stage_started = True
        if os.environ.get("AGY_GEMINI_V4_BROKER") == "1":
            executable = Path(os.environ["AGY_GEMINI_V4_EXECUTABLE"])
            expected_executable_digest = os.environ["AGY_GEMINI_V4_EXECUTABLE_SHA256"]
            broker_result = run_single_shot(
                operation_id=job_id,
                item_id=str(request["namespace"]),
                attempt_id="attempt-1",
                request_sha256=str(request["request_sha256"]),
                model=str(request["model"]),
                executable=executable,
                target_profile=ANTIGRAVITY_CLI_PROFILE,
                expected_executable_digest=expected_executable_digest,
                raw_request=_render_v4_effective_prompt(
                    str(request["role"]),
                    str(request["prompt"]),
                    request["response_schema"],
                ),
                response_schema=request["response_schema"],
                timeout_milliseconds=120_000,
                ledger_path=queue_root / "v4" / "ledger" / f"{job_id}.jsonl",
                anchor_store=FileAnchorStore(queue_root / "v4" / "anchors"),
                result_normalizer=normalize_new_output_contract,
            )
            expected_receipt = ExecutionReceipt(
                job_id,
                str(request["namespace"]),
                "attempt-1",
                str(request["request_sha256"]),
                str(request["model"]),
                ANTIGRAVITY_CLI_PROFILE,
                expected_executable_digest,
            )
            if (
                broker_result.receipt != expected_receipt
                or not broker_result.caller_contract_satisfied
                or broker_result.result is None
            ):
                broker_diagnostic = _closed_broker_diagnostic(
                    broker_result,
                    request["response_schema"],
                )
                raise V4BrokerFailure(
                    f"V4 fail closed: {broker_diagnostic['replay_status']}/"
                    f"{broker_diagnostic['process_count']}"
                )
            result = broker_result.result
        elif production_api_key is not None:
            _assert_attempt_marker_identity(production_attempt_evidence)
            _read_attempt_payload(production_attempt_evidence)
            client = GeminiClient(
                production_api_key,
                writer_model=str(request["model"]) if request["role"] == "writer" else None,
                reviewer_model=str(request["model"]) if request["role"] == "reviewer" else None,
            )
            client.transport = client._single_request_http_transport
            result = client.generate_json(
                str(request["role"]),
                str(request["prompt"]),
                request["response_schema"],
            )
        else:
            result = generate_json(
                str(request["role"]),
                str(request["model"]),
                str(request["prompt"]),
                request["response_schema"],
            )
        _check_response_result_bytes(result)
        schema_diagnostics = _diagnose_json_schema(
            result,
            request["response_schema"],
        )
        if schema_diagnostics:
            normalized_result = normalize_new_output_contract(
                result,
                request["response_schema"],
            )
            if normalized_result is not None:
                _check_response_result_bytes(normalized_result)
            if (
                normalized_result is not None
                and not _diagnose_json_schema(
                    normalized_result,
                    request["response_schema"],
                )
            ):
                result = normalized_result
                schema_diagnostics = ()
        if schema_diagnostics:
            broker_diagnostic = {
                "replay_status": "COMPLETE",
                "process_count": 1,
                "outcome": "SUCCESS",
                "result_validation": "SCHEMA_MISMATCH",
                "schema_diagnostics": _closed_schema_diagnostics(
                    schema_diagnostics,
                    request["response_schema"],
                ),
            }
            raise V4BrokerFailure("provider payload failed response schema")
        response_record = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "request_sha256": request["request_sha256"],
            "model": request["model"],
            "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "result": result,
        }
        if credential_pool is not None:
            response_record["credential_pool"] = credential_pool
        try:
            atomic_write_json(queue_root / "inbox" / f"{job_id}.json", response_record,
                max_bytes=MAX_RESULT_BYTES + MAX_AGY_ENVELOPE_OVERHEAD_BYTES)
        except JsonByteLimitExceeded:
            raise GeminiApiFailure("API_RESPONSE_INVALID", response_bytes_exceeded=True) from None
        assert archive_path is not None
        assert processing_path is not None
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        os.replace(processing_path, archive_path)
        if production_attempt_evidence is not None:
            _finish_production_attempt(
                production_attempt_evidence,
                "succeeded",
            )
        processed: dict[str, Any] = {"status": "processed", "job_id": job_id}
        if credential_pool is not None:
            processed["credential_pool"] = credential_pool
        return processed
    except Exception as error:
        if (isinstance(error, publisher.LocaleQuotaFull) and not provider_stage_started
                and production_attempt_evidence is None):
            # claim 後重驗仍可能鎖忙；尚未送模只能沿原 helper 放回，保留 FIFO 時間與原件。
            if processing_path is not None:
                _restore_unattempted_claim(queue_root, processing_path)
                processing_path = None
            return {"status": "busy" if isinstance(error, publisher.CapacityStopHold) else "daily_limit",
                    "reason": str(error), "job_id": job_id}
        if processing_path is None:
            return {
                "status": "failed", "error_type": type(error).__name__,
                **({"job_id": job_id} if job_id else {}),
            }
        cooldown_receipt: dict[str, object] | None = None
        quota_receipt: dict[str, object] | None = None
        error_code = _closed_error_code(error)
        http_diagnostic = closed_gemini_http_diagnostic(
            error_code,
            getattr(error, "http_status", None),
            getattr(error, "http_status_class", None),
        )
        if (
            error_code == RATE_LIMIT_REASON
            and credential_pool is not None
            and production_state_path is not None
            and production_manifest_sha256 is not None
            and cooldown_seconds is not None
        ):
            try:
                cooldown_receipt = record_production_rate_limit(
                    production_state_path,
                    pool_id=credential_pool["pool_id"],
                    manifest_sha256=production_manifest_sha256,
                    slot_id=credential_pool["slot_id"],
                    cooldown_seconds=cooldown_seconds,
                    clock=clock_function,
                )
            except (OSError, ValueError):
                cooldown_receipt = None
        if (
            error_code == QUOTA_REASON
            and credential_pool is not None
            and production_state_path is not None
            and production_manifest_sha256 is not None
            and type(request.get("model")) is str
        ):
            try:
                quota_receipt = record_production_quota_exhausted(
                    production_state_path,
                    pool_id=credential_pool["pool_id"],
                    manifest_sha256=production_manifest_sha256,
                    slot_id=credential_pool["slot_id"],
                    model=str(request["model"]),
                    clock=clock_function,
                )
            except (OSError, ValueError):
                quota_receipt = None
        failed_record: dict[str, object] = {
            "schema_version": SCHEMA_VERSION,
            "job_id": job_id,
            "request_sha256": request.get("request_sha256"),
            "error_type": type(error).__name__,
            "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if error_code is not None:
            failed_record["error_code"] = error_code
        if error_code == "API_RESPONSE_INVALID" and getattr(error, "response_bytes_exceeded", False) is True:
            failed_record["response_bytes_exceeded"] = True
        if http_diagnostic is not None:
            failed_record.update(http_diagnostic)
            if failed_record.get("http_status") == 400 and error_code == "API_HTTP_ERROR":
                provider_diagnostic = closed_gemini_provider_diagnostic(getattr(error, "provider_diagnostic", None))
                if provider_diagnostic is not None:
                    failed_record["provider_diagnostic"] = provider_diagnostic
        if isinstance(error, V4BrokerFailure) and broker_diagnostic is not None:
            failed_record["broker_diagnostic"] = broker_diagnostic
        if credential_pool is not None:
            failed_record["credential_pool"] = credential_pool
        failure_category = classify_external_failure(failed_record)
        failed_record["failure_category"] = failure_category
        inbox_path = queue_root / "inbox" / f"{job_id}.json"
        failed_path = queue_root / "failed" / f"{job_id}.json"
        if not inbox_path.exists() and not failed_path.exists():
            atomic_write_json(failed_path, failed_record)
        assert archive_path is not None
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        if processing_path.exists():
            os.replace(processing_path, archive_path)
        if (
            production_attempt_evidence is not None
            and not isinstance(error, ProductionAttemptEvidenceError)
        ):
            try:
                _finish_production_attempt(
                    production_attempt_evidence,
                    "succeeded" if inbox_path.exists() else "failed",
                )
            except ProductionAttemptEvidenceError as evidence_error:
                error = evidence_error
        result = {"status": "failed", "job_id": job_id, "error_type": type(error).__name__}
        if error_code is not None:
            result["error_code"] = error_code
        if http_diagnostic is not None:
            result.update(http_diagnostic)
        if credential_pool is not None:
            result["credential_pool"] = credential_pool
        if cooldown_receipt is not None:
            result["cooldown"] = cooldown_receipt
        if quota_receipt is not None:
            result["quota_block"] = quota_receipt
        return result
    finally:
        try:
            _close_production_attempt(production_attempt_evidence)
        finally:
            try:
                if translation_lock_fd is not None:
                    os.close(translation_lock_fd)
            finally:
                work_scope.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue-root", type=Path, default=Path(".work/gemini-runner"))
    parser.add_argument("--lane", choices=CONTENT_LANES)
    parser.add_argument("--exact-run-id", action="append")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("process-once")
    validate = subparsers.add_parser("validate-production-installation")
    validate.add_argument("--pool-file", type=Path, required=True)
    validate.add_argument("--state-file", type=Path, required=True)
    operator = subparsers.add_parser("operator-exact-process-once")
    operator.add_argument("--manifest", type=Path, required=True)
    operator.add_argument("--expected-digest", required=True)
    operator.add_argument("--barrier", type=Path, required=True)
    operator.add_argument("--service-label", required=True)
    operator.add_argument("--ready-root", type=Path, required=True)
    operator.add_argument("--plist", type=Path, required=True)
    operator.add_argument("--timeout", type=int, default=90)
    drain = subparsers.add_parser("drain")
    drain.add_argument("--max-jobs", type=int, default=5)
    return parser.parse_args()


@formal_runtime.with_runtime_work_lease
def main() -> int:
    args = parse_args()
    queue_root = args.queue_root.resolve()
    if args.command == "validate-production-installation":
        try:
            validate_production_installation(args.pool_file, args.state_file)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 1
        print('{"status":"valid"}')
        return 0
    if args.command == "operator-exact-process-once":
        if not args.exact_run_id or len(args.exact_run_id) != 1:
            print(
                json.dumps(
                    {
                        "status": "rejected",
                        "error": "formal operator requires exactly one exact run id",
                    },
                    ensure_ascii=False,
                )
            )
            return 64
        try:
            result = operator_exact_process_once(
                manifest_path=args.manifest.resolve(),
                expected_digest=args.expected_digest,
                barrier=args.barrier.resolve(),
                service_label=args.service_label,
                ready_root=args.ready_root.resolve(),
                plist=args.plist.resolve(),
                exact_run_id=args.exact_run_id[0],
                timeout=args.timeout,
            )
        except (OSError, ValueError, formal_runtime.RuntimeManifestError) as error:
            print(
                json.dumps(
                    {"status": "rejected", "error": str(error)},
                    ensure_ascii=False,
                )
            )
            return 1
        print(json.dumps(result, ensure_ascii=False))
        if result["status"] in {"blocked", "rejected"}:
            return 1
        if result["status"] == "executed":
            returncode = result.get("returncode")
            if type(returncode) is int and returncode != 0:
                return returncode if 1 <= returncode <= 255 else 1
        return 0
    if args.command == "process-once":
        result = process_once(
            queue_root,
            lane=args.lane,
            exact_run_ids=args.exact_run_id,
        )
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result["status"] == "failed" else 0
    results = []
    for _ in range(args.max_jobs):
        result = process_once(
            queue_root,
            lane=args.lane,
            exact_run_ids=args.exact_run_id,
        )
        results.append(result)
        if result["status"] in {"idle", "failed", "busy"}:
            break
    print(json.dumps({"results": results}, ensure_ascii=False))
    return 1 if any(item["status"] == "failed" for item in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
