#!/usr/bin/env python3
"""以純公開 payload 串接 Pantheon pipeline 與外部 Gemini runner。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from scripts import agy_multilingual_pipeline as multilingual
from scripts import agy_seo_copy_pipeline as pipeline
from scripts.agy_gemini_allocator import PRODUCTION_SLOT_IDS


SCHEMA_VERSION = 1
OUTBOX_MAX_REPAIRS = 2
OUTBOX_MAX_TRANSPORT_RETRIES = 2
MODEL_ROUTE_STATE_SCHEMA_VERSION = 1
MAX_MODEL_ROUTE_STATE_BYTES = 8192
CLOSED_EXTERNAL_ERROR_CODES = pipeline.CLOSED_GEMINI_ERROR_CODES
INVALID_FAILURE_RECEIPT = "InvalidFailureReceipt"
EXTERNAL_FAILURE_CATEGORIES = pipeline.CLOSED_GEMINI_FAILURE_CATEGORIES
RETRYABLE_EXTERNAL_FAILURE_CATEGORIES = frozenset({
    "MALFORMED_PAYLOAD",
    "NETWORK",
    "PROVIDER_UNAVAILABLE",
    "SCHEMA_INVALID_PAYLOAD",
})
CLOSED_EXTERNAL_ERROR_TYPES = frozenset({
    "GeminiApiFailure",
    "GeminiCliFailure",
    INVALID_FAILURE_RECEIPT,
    "JSONDecodeError",
    "RuntimeError",
    "V4BrokerFailure",
    "ValueError",
})
FAILURE_RECEIPT_BASE_FIELDS = frozenset({
    "schema_version",
    "job_id",
    "request_sha256",
    "error_type",
    "completed_at",
})
FAILURE_RECEIPT_OPTIONAL_FIELDS = frozenset({
    "response_bytes_exceeded",
    "provider_diagnostic",
    "broker_diagnostic",
    "credential_pool",
    "error_code",
    "failure_category",
    "http_status",
    "http_status_class",
})
FAILURE_TIMESTAMP_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}$"
)
BROKER_REPLAY_STATES = frozenset({"COMPLETE", "BLOCKED", "AMBIGUOUS", "INVALID"})
BROKER_PROCESS_COUNTS = frozenset({0, 1, "UNKNOWN"})
BROKER_OUTCOMES = frozenset({
    None,
    "CLI_NOT_FOUND",
    "CRASH_BEFORE_FORK",
    "PERMISSION_DENIED",
    "EXEC_FORMAT",
    "EXEC_RACE",
    "SUCCESS",
    "CLI_NONZERO",
    "CLI_TIMEOUT",
})
BROKER_RESULT_VALIDATIONS = frozenset({
    "NOT_EVALUATED",
    "JSON_INVALID",
    "NOT_OBJECT",
    "SCHEMA_MISMATCH",
    "VALID",
})
BROKER_JSON_DIAGNOSTICS = frozenset({
    "EMPTY",
    "UTF8_INVALID",
    "MARKDOWN_FENCE",
    "WRAPPED_JSON",
    "PARSE_ERROR_AT_END",
    "PARSE_ERROR_OTHER",
})
BROKER_SCHEMA_KEYWORDS = frozenset({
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
SAFE_DIAGNOSTIC_PATH_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
SAFE_CREDENTIAL_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MAX_PROMPT_BYTES = 256 * 1024
MAX_SCHEMA_BYTES = 64 * 1024
MAX_FAILURE_RECEIPT_BYTES = 64 * 1024
MAX_SCHEMA_OBSERVATION_CHAR_COUNT = 2 * 1024 * 1024
MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES = MAX_PROMPT_BYTES + MAX_SCHEMA_BYTES + 16 * 1024
NAMESPACE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
FAILED_REPLACEMENT_LINEAGE_KIND = "failed_external_job_replacement"
FAILED_REPLACEMENT_DECISION_FIELDS = frozenset({
    "schema_version",
    "status",
    "action",
    "run_id",
    "lane",
    "correlation_id",
    "namespace",
    "source_job_id",
    "replacement_job_id",
    "request_sha256",
    "model",
    "role",
    "source_transport_attempt",
    "authority_digest",
    "replacement_lineage_id",
    "request_file_sha256",
    "created_at",
    "from",
    "to",
})
FORBIDDEN_EXTERNAL_PATTERNS = (
    re.compile(r"/(?:Users|home|private|var|tmp)/"),
    re.compile(r"\.work/"),
    re.compile(r"GEMINI_API_KEY", re.IGNORECASE),
    re.compile(r"x-goog-api-key", re.IGNORECASE),
    re.compile(r"authorization\s*:\s*bearer", re.IGNORECASE),
    re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?:ghp|github_pat)_[0-9A-Za-z_]{20,}"),
)


class ExternalJobPending(RuntimeError):
    """外部 runner 尚未回傳此 job。"""

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__(f"external job pending: {job_id}")


class ExternalJobFailed(RuntimeError):
    """外部 runner 已記錄失敗。"""

    def __init__(
        self,
        job_id: str,
        error_type: str,
        error_code: str | None = None,
        *,
        failure_category: str | None = None,
        http_status: int | None = None,
        http_status_class: str | None = None,
        request_sha256: str | None = None,
        transport_attempt: int = 0,
        credential_slot_id: str | None = None,
    ) -> None:
        self.job_id = job_id
        self.error_type = (
            error_type
            if type(error_type) is str and error_type in CLOSED_EXTERNAL_ERROR_TYPES
            else INVALID_FAILURE_RECEIPT
        )
        self.error_code = (
            error_code
            if type(error_code) is str and error_code in CLOSED_EXTERNAL_ERROR_CODES
            else None
        )
        self.failure_category = (
            failure_category
            if failure_category in EXTERNAL_FAILURE_CATEGORIES
            else "INVALID_RECEIPT"
        )
        http_diagnostic = pipeline.closed_gemini_http_diagnostic(
            self.error_code,
            http_status,
            http_status_class,
        )
        self.http_status = (
            http_diagnostic["http_status"] if http_diagnostic is not None else None
        )
        self.http_status_class = (
            http_diagnostic["http_status_class"] if http_diagnostic is not None else None
        )
        self.request_sha256 = (
            request_sha256
            if type(request_sha256) is str
            and SHA256_PATTERN.fullmatch(request_sha256) is not None
            else None
        )
        self.transport_attempts = (
            transport_attempt + 1
            if type(transport_attempt) is int
            and type(transport_attempt) is not bool
            and 0 <= transport_attempt <= OUTBOX_MAX_TRANSPORT_RETRIES
            else 1
        )
        self.credential_slot_id = (
            credential_slot_id
            if credential_slot_id in PRODUCTION_SLOT_IDS
            else None
        )
        self.schema_diagnostics: tuple[
            tuple[str, tuple[str | int, ...]], ...
        ] = ()
        self.response_bytes_exceeded = False
        super().__init__(f"external job failed: {job_id} ({self.error_type})")


class ExternalWriterSchemaInvalid(
    ExternalJobFailed,
    pipeline.CandidateValidationError,
):
    """Writer 回傳內容未通過 response schema。"""


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class JsonByteLimitExceeded(ValueError):
    """指定上限的JSON原件超界；不帶原內容。"""


def atomic_write_json(path: Path, payload: object, *, max_bytes: int | None = None) -> None:
    """同目錄暫存後原子替換，避免 runner 讀到半份 JSON。"""
    encoded = None
    if max_bytes is not None:
        if type(max_bytes) is not int or max_bytes <= 0:
            raise ValueError("JSON artifact byte limit is invalid")
        encoded = _json_bytes(payload) + b"\n"
        if len(encoded) > max_bytes:
            raise JsonByteLimitExceeded("JSON artifact exceeds byte limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        temp_path = Path(handle.name)
        handle.write(encoded if encoded is not None else _json_bytes(payload) + b"\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def read_closed_json_artifact(path: Path, *, max_bytes: int, label: str) -> dict[str, Any]:
    if type(max_bytes) is not int or type(max_bytes) is bool or max_bytes <= 0:
        raise ValueError(f"{label} maximum size is invalid")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        raise ValueError(f"{label} artifact is missing") from error
    try:
        current = os.fstat(descriptor)
        if not stat.S_ISREG(current.st_mode):
            raise ValueError(f"{label} artifact must be a regular file")
        if current.st_size > max_bytes:
            raise ValueError(f"{label} artifact exceeds closed size")
        chunks = bytearray()
        while len(chunks) <= max_bytes:
            chunk = os.read(descriptor, min(4096, max_bytes + 1 - len(chunks)))
            if not chunk:
                break
            chunks.extend(chunk)
        encoded = bytes(chunks)
        after = os.fstat(descriptor)
        if (
            (after.st_dev, after.st_ino) != (current.st_dev, current.st_ino)
            or after.st_size != current.st_size
            or len(encoded) != current.st_size
        ):
            raise ValueError(f"{label} artifact changed during read")
    finally:
        os.close(descriptor)
    try:
        payload = json.loads(encoded.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} artifact JSON is invalid") from error
    if type(payload) is not dict:
        raise ValueError(f"{label} artifact JSON must be an object")
    return payload


def _assert_external_payload_is_public(prompt: str, response_schema: dict[str, Any]) -> None:
    prompt_bytes = prompt.encode("utf-8")
    schema_bytes = _json_bytes(response_schema)
    if len(prompt_bytes) > MAX_PROMPT_BYTES:
        raise ValueError("external prompt exceeds 256 KB")
    if len(schema_bytes) > MAX_SCHEMA_BYTES:
        raise ValueError("external schema exceeds 64 KB")
    serialized = prompt + "\n" + schema_bytes.decode("utf-8")
    if any(pattern.search(serialized) for pattern in FORBIDDEN_EXTERNAL_PATTERNS):
        raise ValueError("external payload contains forbidden private data")


def _request_core(
    *,
    namespace: str,
    role: str,
    model: str,
    prompt: str,
    response_schema: dict[str, Any],
) -> dict[str, Any]:
    if not NAMESPACE_PATTERN.fullmatch(namespace):
        raise ValueError("namespace must be opaque and path-free")
    if role not in {"writer", "reviewer"}:
        raise ValueError("role must be writer or reviewer")
    if not model.strip():
        raise ValueError("model must be non-empty")
    _assert_external_payload_is_public(prompt, response_schema)
    return {
        "schema_version": SCHEMA_VERSION,
        "namespace": namespace,
        "role": role,
        "model": model,
        "thinking_level": "LOW",
        "operation_level": "external_generation",
        "prompt": prompt,
        "response_schema": response_schema,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "schema_sha256": hashlib.sha256(_json_bytes(response_schema)).hexdigest(),
    }


def build_external_request(
    *,
    namespace: str,
    role: str,
    model: str,
    prompt: str,
    response_schema: dict[str, Any],
    transport_attempt: int = 0,
) -> dict[str, Any]:
    if (
        type(transport_attempt) is not int
        or type(transport_attempt) is bool
        or not 0 <= transport_attempt <= OUTBOX_MAX_TRANSPORT_RETRIES
    ):
        raise ValueError("transport attempt is outside bounded retry budget")
    core = _request_core(
        namespace=namespace,
        role=role,
        model=model,
        prompt=prompt,
        response_schema=response_schema,
    )
    request_sha256 = hashlib.sha256(_json_bytes(core)).hexdigest()
    job_id = (
        request_sha256[:40]
        if transport_attempt == 0
        else hashlib.sha256(
            f"{request_sha256}:{transport_attempt}".encode("ascii")
        ).hexdigest()[:40]
    )
    request = {**core, "job_id": job_id, "request_sha256": request_sha256}
    if transport_attempt:
        request["transport_attempt"] = transport_attempt
    return request


def build_external_replacement_request(
    source_request: dict[str, Any],
    *,
    authority_digest: str,
) -> dict[str, Any]:
    validate_external_request(source_request)
    if "replacement" in source_request:
        raise ValueError("replacement source request cannot be replacement lineage")
    if SHA256_PATTERN.fullmatch(authority_digest) is None:
        raise ValueError("replacement authority digest is invalid")
    source_job_id = str(source_request["job_id"])
    request_sha256 = str(source_request["request_sha256"])
    lineage_id = hashlib.sha256(
        f"{source_job_id}:{request_sha256}:{authority_digest}:{FAILED_REPLACEMENT_LINEAGE_KIND}".encode(
            "ascii"
        )
    ).hexdigest()
    replacement_job_id = hashlib.sha256(
        f"{lineage_id}:job".encode("ascii")
    ).hexdigest()[:40]
    replacement = {
        "source_job_id": source_job_id,
        "authority_digest": authority_digest,
        "lineage_kind": FAILED_REPLACEMENT_LINEAGE_KIND,
        "lineage_attempt": 1,
        "lineage_id": lineage_id,
    }
    return {**source_request, "job_id": replacement_job_id, "replacement": replacement}


def validate_external_request(request: dict[str, Any]) -> None:
    required = {
        "schema_version",
        "namespace",
        "role",
        "model",
        "thinking_level",
        "operation_level",
        "prompt",
        "response_schema",
        "prompt_sha256",
        "schema_sha256",
        "job_id",
        "request_sha256",
    }
    optional = {"transport_attempt", "replacement"}
    if not required <= set(request) or not set(request) <= required | optional:
        raise ValueError("external request fields are strict")
    replacement = request.get("replacement")
    if replacement is not None:
        if (
            type(replacement) is not dict
            or set(replacement)
            != {
                "source_job_id",
                "authority_digest",
                "lineage_kind",
                "lineage_attempt",
                "lineage_id",
            }
            or type(replacement.get("source_job_id")) is not str
            or re.fullmatch(r"[0-9a-f]{40}", replacement["source_job_id"]) is None
            or type(replacement.get("authority_digest")) is not str
            or SHA256_PATTERN.fullmatch(replacement["authority_digest"]) is None
            or replacement.get("lineage_kind") != FAILED_REPLACEMENT_LINEAGE_KIND
            or replacement.get("lineage_attempt") != 1
            or type(replacement.get("lineage_id")) is not str
            or SHA256_PATTERN.fullmatch(replacement["lineage_id"]) is None
        ):
            raise ValueError("external replacement lineage fields are strict")
        source_request = {key: value for key, value in request.items() if key != "replacement"}
        source_request["job_id"] = replacement["source_job_id"]
        rebuilt = build_external_replacement_request(
            source_request,
            authority_digest=str(replacement["authority_digest"]),
        )
        if request != rebuilt:
            raise ValueError("external replacement hash mismatch")
        return
    rebuilt = build_external_request(
        namespace=str(request["namespace"]),
        role=str(request["role"]),
        model=str(request["model"]),
        prompt=str(request["prompt"]),
        response_schema=request["response_schema"],
        transport_attempt=request.get("transport_attempt", 0),
    )
    if request != rebuilt:
        raise ValueError("external request hash mismatch")


def failed_external_replacement_decision_path(queue_root: Path, source_job_id: str) -> Path:
    if re.fullmatch(r"[0-9a-f]{40}", source_job_id) is None:
        raise ValueError("failed external replacement source job id is invalid")
    return queue_root / "failed-external-job-replacements" / f"{source_job_id}.json"


def _known_external_request_path(queue_root: Path, job_id: str) -> Path | None:
    candidates = [
        queue_root / "outbox" / f"{job_id}.json",
        queue_root / "outbox" / f"{job_id}.json.terminalizing",
        queue_root / "processing" / f"{job_id}.json",
        queue_root / "archive" / f"{job_id}.json",
    ]
    matches = [path for path in candidates if path.exists()]
    if len(matches) > 1:
        raise ValueError(f"external job location is ambiguous: {job_id}")
    return matches[0] if matches else None


def _load_known_external_request(queue_root: Path, job_id: str) -> dict[str, Any]:
    request_path = _known_external_request_path(queue_root, job_id)
    if request_path is None or request_path.is_symlink() or not request_path.is_file():
        raise ValueError("external replacement request artifact is missing")
    request = read_closed_json_artifact(
        request_path,
        max_bytes=MAX_EXTERNAL_REQUEST_ARTIFACT_BYTES,
        label="external replacement request",
    )
    validate_external_request(request)
    if request.get("job_id") != job_id:
        raise ValueError("external replacement request identity mismatch")
    return request


def _load_failed_external_replacement(
    queue_root: Path,
    source_request: dict[str, Any],
) -> dict[str, Any] | None:
    source_job_id = str(source_request["job_id"])
    decision_path = failed_external_replacement_decision_path(queue_root, source_job_id)
    if not decision_path.exists():
        return None
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if (
        type(decision) is not dict
        or set(decision) != FAILED_REPLACEMENT_DECISION_FIELDS
        or decision.get("schema_version") != 1
        or decision.get("status") != "replacement_created"
        or decision.get("action") != "replace_failed_external_job"
        or decision.get("source_job_id") != source_job_id
        or decision.get("request_sha256") != source_request["request_sha256"]
        or decision.get("namespace") != source_request["namespace"]
        or decision.get("model") != source_request["model"]
        or decision.get("role") != source_request["role"]
        or decision.get("source_transport_attempt") != source_request.get("transport_attempt", 0)
        or decision.get("from") != "archive+failed"
        or decision.get("to") != "outbox"
        or type(decision.get("authority_digest")) is not str
        or SHA256_PATTERN.fullmatch(decision["authority_digest"]) is None
        or type(decision.get("replacement_job_id")) is not str
        or re.fullmatch(r"[0-9a-f]{40}", decision["replacement_job_id"]) is None
        or type(decision.get("replacement_lineage_id")) is not str
        or SHA256_PATTERN.fullmatch(decision["replacement_lineage_id"]) is None
        or type(decision.get("request_file_sha256")) is not str
        or SHA256_PATTERN.fullmatch(decision["request_file_sha256"]) is None
    ):
        raise ValueError("failed external replacement decision identity mismatch")
    replacement_request = _load_known_external_request(queue_root, str(decision["replacement_job_id"]))
    expected = build_external_replacement_request(
        source_request,
        authority_digest=str(decision["authority_digest"]),
    )
    if replacement_request != expected:
        raise ValueError("failed external replacement request identity mismatch")
    if decision.get("replacement_lineage_id") != replacement_request["replacement"]["lineage_id"]:
        raise ValueError("failed external replacement lineage mismatch")
    return replacement_request


def validate_external_failure_receipt(queue_root: Path, request: dict[str, Any]) -> dict[str, Any]:
    validate_external_request(request)
    job_id = str(request["job_id"])
    failed_path = queue_root / "failed" / f"{job_id}.json"
    failure = read_closed_json_artifact(
        failed_path,
        max_bytes=MAX_FAILURE_RECEIPT_BYTES,
        label="external failure receipt",
    )
    if not _failure_receipt_is_valid(failure, request):
        raise ValueError("external failure receipt identity mismatch")
    return failure


def create_external_request(
    queue_root: Path,
    *,
    namespace: str,
    role: str,
    model: str,
    prompt: str,
    response_schema: dict[str, Any],
    transport_attempt: int = 0,
) -> dict[str, Any]:
    request = build_external_request(
        namespace=namespace,
        role=role,
        model=model,
        prompt=prompt,
        response_schema=response_schema,
        transport_attempt=transport_attempt,
    )
    job_id = request["job_id"]
    known_paths = [
        queue_root / "outbox" / f"{job_id}.json",
        queue_root / "outbox" / f"{job_id}.json.terminalizing",
        queue_root / "processing" / f"{job_id}.json",
        queue_root / "archive" / f"{job_id}.json",
    ]
    matched_path: Path | None = None
    for path in known_paths:
        if not path.exists():
            continue
        existing = json.loads(path.read_text(encoding="utf-8"))
        if existing != request:
            raise ValueError(f"external job collision: {job_id}")
        if matched_path is not None:
            raise ValueError(f"external job location is ambiguous: {job_id}")
        matched_path = path
    if matched_path is not None:
        return request
    atomic_write_json(known_paths[0], request)
    return request


def _broker_diagnostic_is_closed(value: object) -> bool:
    if type(value) is not dict:
        return False
    required = {"replay_status", "process_count", "outcome", "result_validation"}
    optional = {"json_diagnostic", "schema_diagnostics"}
    if not required <= set(value) or not set(value) <= required | optional:
        return False
    replay_status = value.get("replay_status")
    process_count = value.get("process_count")
    outcome = value.get("outcome")
    result_validation = value.get("result_validation")
    if (
        type(replay_status) is not str
        or replay_status not in BROKER_REPLAY_STATES
        or type(process_count) not in {int, str}
        or type(process_count) is bool
        or process_count not in BROKER_PROCESS_COUNTS
        or (outcome is not None and type(outcome) is not str)
        or outcome not in BROKER_OUTCOMES
        or type(result_validation) is not str
        or result_validation not in BROKER_RESULT_VALIDATIONS
    ):
        return False
    if "json_diagnostic" in value:
        json_diagnostic = value.get("json_diagnostic")
        if type(json_diagnostic) is not str or json_diagnostic not in BROKER_JSON_DIAGNOSTICS:
            return False
    diagnostics = value.get("schema_diagnostics", [])
    if type(diagnostics) is not list or len(diagnostics) > 3:
        return False
    for diagnostic in diagnostics:
        if type(diagnostic) is not dict:
            return False
        base_fields = {"keyword", "path"}
        observation_fields = {"type", "char_count", "value_sha256"}
        diagnostic_fields = set(diagnostic)
        if diagnostic_fields not in (base_fields, base_fields | observation_fields):
            return False
        keyword = diagnostic.get("keyword")
        if type(keyword) is not str or keyword not in BROKER_SCHEMA_KEYWORDS:
            return False
        path = diagnostic.get("path")
        if type(path) is not list or len(path) > 8:
            return False
        for token in path:
            if type(token) is str:
                if SAFE_DIAGNOSTIC_PATH_TOKEN.fullmatch(token) is None:
                    return False
            elif type(token) is int:
                if token < 0 or token > 1_048_576:
                    return False
            else:
                return False
        if observation_fields <= diagnostic_fields:
            char_count = diagnostic.get("char_count")
            value_sha256 = diagnostic.get("value_sha256")
            if (
                keyword != "minLength"
                or diagnostic.get("type") != "string"
                or type(char_count) is not int
                or not 0 <= char_count <= MAX_SCHEMA_OBSERVATION_CHAR_COUNT
                or type(value_sha256) is not str
                or SHA256_PATTERN.fullmatch(value_sha256) is None
            ):
                return False
    return True


def _credential_pool_identity_is_closed(value: object) -> bool:
    if type(value) is not dict or set(value) != {
        "manifest_sha256",
        "pool_id",
        "slot_id",
    }:
        return False
    return (
        type(value.get("pool_id")) is str
        and SAFE_CREDENTIAL_ID.fullmatch(value["pool_id"]) is not None
        and type(value.get("slot_id")) is str
        and SAFE_CREDENTIAL_ID.fullmatch(value["slot_id"]) is not None
        and type(value.get("manifest_sha256")) is str
        and SHA256_PATTERN.fullmatch(value["manifest_sha256"]) is not None
    )


def _failure_receipt_is_valid(
    failure: object,
    request: dict[str, Any],
) -> bool:
    if type(failure) is not dict:
        return False
    fields = set(failure)
    if (
        not FAILURE_RECEIPT_BASE_FIELDS <= fields
        or not fields <= FAILURE_RECEIPT_BASE_FIELDS | FAILURE_RECEIPT_OPTIONAL_FIELDS
        or type(failure.get("schema_version")) is not int
        or failure.get("schema_version") != SCHEMA_VERSION
        or failure.get("job_id") != request["job_id"]
        or failure.get("request_sha256") != request["request_sha256"]
        or type(failure.get("error_type")) is not str
        or failure.get("error_type") not in CLOSED_EXTERNAL_ERROR_TYPES
        or not _failure_timestamp_is_valid(failure.get("completed_at"))
    ):
        return False
    error_code = failure.get("error_code")
    if "response_bytes_exceeded" in failure and (
        failure["response_bytes_exceeded"] is not True
        or failure.get("error_type") != "GeminiApiFailure"
        or error_code != "API_RESPONSE_INVALID"
    ):
        return False
    if "error_code" in failure and (
        failure.get("error_type") not in {"GeminiApiFailure", "GeminiCliFailure"}
        or type(error_code) is not str
        or error_code not in CLOSED_EXTERNAL_ERROR_CODES
    ):
        return False
    has_http_status = "http_status" in failure
    has_http_status_class = "http_status_class" in failure
    if has_http_status != has_http_status_class:
        return False
    if has_http_status and (
        failure.get("error_type") != "GeminiApiFailure"
        or pipeline.closed_gemini_http_diagnostic(
            error_code,
            failure.get("http_status"),
            failure.get("http_status_class"),
        )
        is None
    ):
        return False
    if "provider_diagnostic" in failure and (
        failure.get("http_status") != 400
        or error_code != "API_HTTP_ERROR"
        or pipeline.closed_gemini_provider_diagnostic(failure["provider_diagnostic"]) is None
    ):
        return False
    broker_diagnostic = failure.get("broker_diagnostic")
    if ("broker_diagnostic" in failure) != (failure.get("error_type") == "V4BrokerFailure"):
        return False
    failure_category = failure.get("failure_category")
    if "failure_category" in failure and (
        type(failure_category) is not str
        or failure_category not in EXTERNAL_FAILURE_CATEGORIES
        or failure_category != classify_external_failure(failure)
    ):
        return False
    credential_pool = failure.get("credential_pool")
    return (
        ("broker_diagnostic" not in failure or _broker_diagnostic_is_closed(broker_diagnostic))
        and (
            "credential_pool" not in failure
            or _credential_pool_identity_is_closed(credential_pool)
        )
    )


def classify_external_failure(failure: object) -> str:
    """將外部錯誤收斂為不含 provider detail 的封閉分類。"""
    if type(failure) is not dict:
        return "INVALID_RECEIPT"
    error_type = failure.get("error_type")
    error_code = failure.get("error_code")
    diagnostic = failure.get("broker_diagnostic")
    if error_type == INVALID_FAILURE_RECEIPT:
        return "INVALID_RECEIPT"
    if error_type == "JSONDecodeError":
        return "MALFORMED_PAYLOAD"
    if error_code == "CLI_NONZERO":
        return "CLI_NONZERO"
    if error_code in {"CLI_NOT_FOUND"}:
        return "CLI_UNAVAILABLE"
    if error_code in {"CLI_TIMEOUT", "API_TIMEOUT", "API_TRANSPORT_ERROR"}:
        return "NETWORK"
    if error_code in {"CLI_ENVELOPE_ERROR", "API_RESPONSE_INVALID"}:
        return "MALFORMED_PAYLOAD"
    if error_code == "API_AUTH":
        return "AUTH"
    if error_code in {"API_QUOTA", "API_RATE_LIMITED"}:
        return "QUOTA"
    if error_code == "API_MODEL_UNAVAILABLE":
        return "MODEL_UNAVAILABLE"
    if type(diagnostic) is dict:
        result_validation = diagnostic.get("result_validation")
        outcome = diagnostic.get("outcome")
        if result_validation == "JSON_INVALID":
            return "MALFORMED_PAYLOAD"
        if result_validation in {"NOT_OBJECT", "SCHEMA_MISMATCH"}:
            return "SCHEMA_INVALID_PAYLOAD"
        if outcome == "CLI_NONZERO":
            return "CLI_NONZERO"
        if outcome == "CLI_TIMEOUT":
            return "NETWORK"
        if outcome in {
            "CLI_NOT_FOUND",
            "CRASH_BEFORE_FORK",
            "PERMISSION_DENIED",
            "EXEC_FORMAT",
            "EXEC_RACE",
        }:
            return "CLI_UNAVAILABLE"
    if error_type in {"GeminiApiFailure", "GeminiCliFailure", "RuntimeError", "V4BrokerFailure"}:
        return "PROVIDER_UNAVAILABLE"
    return "INVALID_RECEIPT"


def _failure_timestamp_is_valid(value: object) -> bool:
    if type(value) is not str or FAILURE_TIMESTAMP_PATTERN.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def consume_external_response(queue_root: Path, request: dict[str, Any]) -> dict[str, Any]:
    validate_external_request(request)
    job_id = str(request["job_id"])
    failed_path = queue_root / "failed" / f"{job_id}.json"
    if failed_path.exists():
        replacement_request = (
            None if "replacement" in request else _load_failed_external_replacement(queue_root, request)
        )
        if replacement_request is not None:
            return consume_external_response(queue_root, replacement_request)
        try:
            if failed_path.stat().st_size > MAX_FAILURE_RECEIPT_BYTES:
                raise ValueError("failure receipt exceeds closed size")
            failure = json.loads(failed_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise ExternalJobFailed(
                job_id,
                INVALID_FAILURE_RECEIPT,
                failure_category="INVALID_RECEIPT",
                request_sha256=str(request["request_sha256"]),
                transport_attempt=request.get("transport_attempt", 0),
            ) from None
        if not _failure_receipt_is_valid(failure, request):
            raise ExternalJobFailed(
                job_id,
                INVALID_FAILURE_RECEIPT,
                failure_category="INVALID_RECEIPT",
                request_sha256=str(request["request_sha256"]),
                transport_attempt=request.get("transport_attempt", 0),
            )
        failure_category = classify_external_failure(failure)
        failure_type = (
            ExternalWriterSchemaInvalid
            if request["role"] == "writer"
            and failure_category == "SCHEMA_INVALID_PAYLOAD"
            else ExternalJobFailed
        )
        closed_schema_diagnostics: tuple[
            tuple[str, tuple[str | int, ...]], ...
        ] = ()
        broker_diagnostic = failure.get("broker_diagnostic")
        if isinstance(broker_diagnostic, dict):
            closed_schema_diagnostics = tuple(
                (diagnostic["keyword"], tuple(diagnostic["path"]))
                for diagnostic in broker_diagnostic.get("schema_diagnostics", [])
            )
        closed_failure = failure_type(
            job_id,
            failure["error_type"],
            failure.get("error_code") if type(failure.get("error_code")) is str else None,
            failure_category=failure_category,
            http_status=(
                failure.get("http_status")
                if type(failure.get("http_status")) is int
                else None
            ),
            http_status_class=(
                failure.get("http_status_class")
                if type(failure.get("http_status_class")) is str
                else None
            ),
            request_sha256=str(request["request_sha256"]),
            transport_attempt=request.get("transport_attempt", 0),
            credential_slot_id=(
                failure.get("credential_pool", {}).get("slot_id")
                if isinstance(failure.get("credential_pool"), dict)
                else None
            ),
        )
        closed_failure.schema_diagnostics = closed_schema_diagnostics
        closed_failure.response_bytes_exceeded = failure.get("response_bytes_exceeded") is True
        # 僅從已驗證 receipt 取安全觀測；界線由失敗 request 的 schema 擁有。
        length_observations = []
        for diagnostic in (broker_diagnostic or {}).get("schema_diagnostics", []):
            path = diagnostic["path"]
            if (
                diagnostic["keyword"] != "minLength"
                or diagnostic.get("type") != "string"
                or len(path) != 3
                or path[0] != "articles"
                or type(path[1]) is not int
                or path[2] not in {"title", "description"}
            ):
                continue
            field_schema = (
                request["response_schema"].get("properties", {})
                .get("articles", {}).get("items", {}).get("properties", {})
                .get(path[2], {})
            )
            lower, upper = field_schema.get("minLength"), field_schema.get("maxLength")
            if (
                type(lower) is int and type(upper) is int
                and 0 <= diagnostic["char_count"] < lower <= upper
            ):
                length_observations.append({
                    "path": tuple(path),
                    "type": diagnostic["type"],
                    "char_count": diagnostic["char_count"],
                    "value_sha256": diagnostic["value_sha256"],
                    "minLength": lower,
                    "maxLength": upper,
                })
        closed_failure.schema_length_observations = tuple(length_observations)
        raise closed_failure
    response_path = queue_root / "inbox" / f"{job_id}.json"
    if not response_path.exists():
        raise ExternalJobPending(job_id)
    response = json.loads(response_path.read_text(encoding="utf-8"))
    required = {"schema_version", "job_id", "request_sha256", "model", "completed_at", "result"}
    optional = {"credential_pool"}
    if (
        not required <= set(response)
        or not set(response) <= required | optional
        or response.get("schema_version") != SCHEMA_VERSION
        or (
            "credential_pool" in response
            and not _credential_pool_identity_is_closed(response["credential_pool"])
        )
    ):
        raise ValueError("external response fields are strict")
    if response["job_id"] != job_id:
        raise ValueError("response job id mismatch")
    if response["request_sha256"] != request["request_sha256"]:
        raise ValueError("response request hash mismatch")
    if response["model"] != request["model"]:
        raise ValueError("response model mismatch")
    return response["result"]


def _request_is_known(queue_root: Path, job_id: str) -> bool:
    return (queue_root / "outbox" / f"{job_id}.json.terminalizing").exists() or any(
        (queue_root / directory / f"{job_id}.json").exists()
        for directory in ("outbox", "processing", "archive", "inbox", "failed")
    )


class OutboxGeminiClient:
    """只寫 sanitized request；不持有憑證，也不直接呼叫外部服務。"""

    def __init__(
        self,
        queue_root: Path,
        *,
        legacy_queue_root: Path | None = None,
        namespace: str,
        writer_model: str | None = None,
        reviewer_model: str | None = None,
        route_config: pipeline.ModelRouteConfig | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        config = route_config or pipeline.MODEL_ROUTE_CONFIG
        self.queue_root = queue_root
        self.legacy_queue_root = legacy_queue_root
        self.namespace = namespace
        self.writer_model = writer_model or config.routes["writer"][0]
        self.reviewer_model = reviewer_model or config.routes["reviewer"][0]
        self.route_config_path = config.path
        self.route_config_digest = config.digest
        self.clock = clock or time.time
        self._model_routes = {
            "writer": config.routes["writer"] if writer_model is None else (writer_model,),
            "reviewer": config.routes["reviewer"] if reviewer_model is None else (reviewer_model,),
        }
        if self.writer_model == self.reviewer_model:
            raise ValueError("writer and reviewer models must be distinct")
        self._active_models = {
            "writer": self.writer_model,
            "reviewer": self.reviewer_model,
        }
        self.transport = self._outbox_transport
        self._completed_operations: dict[str, dict[str, str]] = {}

    def operation_provenance(self, role: str) -> dict[str, str]:
        """回傳本 client 真正消費成功的 request 與輸出身分。"""
        return dict(self._completed_operations[role])

    def _quota_state_path(self, role: str) -> Path:
        return self.queue_root / "model-routing" / f"{role}-quota-blocks.json"

    def _now_milliseconds(self) -> int:
        value = self.clock()
        if type(value) not in {int, float} or not 0 <= value <= (1 << 53):
            raise ValueError("model route clock is invalid")
        return int(value * 1000)

    def _blocked_models(self, role: str) -> set[str]:
        path = self._quota_state_path(role)
        try:
            if path.stat().st_size > MAX_MODEL_ROUTE_STATE_BYTES:
                raise ValueError("model route quota state exceeds closed size")
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return set()
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as error:
            raise ValueError("model route quota state is invalid") from error
        if not isinstance(payload, dict) or set(payload) != {
            "schema_version",
            "model_route_config_digest",
            "role",
            "blocks",
        }:
            raise ValueError("model route quota state fields are invalid")
        blocks = payload.get("blocks")
        if (
            type(payload.get("schema_version")) is not int
            or payload["schema_version"] != MODEL_ROUTE_STATE_SCHEMA_VERSION
            or payload.get("model_route_config_digest") != self.route_config_digest
            or payload.get("role") != role
            or not isinstance(blocks, list)
            or len(blocks) > len(self._model_routes[role])
        ):
            raise ValueError("model route quota state identity is invalid")
        now_ms = self._now_milliseconds()
        active: set[str] = set()
        seen: set[str] = set()
        for block in blocks:
            if not isinstance(block, dict) or set(block) != {"model", "blocked_until_ms"}:
                raise ValueError("model route quota block is invalid")
            model = block.get("model")
            blocked_until_ms = block.get("blocked_until_ms")
            if (
                type(model) is not str
                or model not in self._model_routes[role]
                or model in seen
                or type(blocked_until_ms) is not int
                or blocked_until_ms <= 0
            ):
                raise ValueError("model route quota block is invalid")
            seen.add(model)
            if blocked_until_ms > now_ms:
                active.add(model)
        return active

    def _record_quota_block(self, role: str, model: str) -> None:
        blocked = self._blocked_models(role)
        blocked.add(model)
        now = datetime.fromtimestamp(
            self._now_milliseconds() / 1000,
            ZoneInfo("America/Los_Angeles"),
        )
        reset_at = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        atomic_write_json(
            self._quota_state_path(role),
            {
                "schema_version": MODEL_ROUTE_STATE_SCHEMA_VERSION,
                "model_route_config_digest": self.route_config_digest,
                "role": role,
                "blocks": [
                    {
                        "model": candidate,
                        "blocked_until_ms": int(reset_at.timestamp() * 1000),
                    }
                    for candidate in self._model_routes[role]
                    if candidate in blocked
                ],
            },
        )

    def _outbox_transport(self) -> None:
        raise RuntimeError("outbox transport is represented by generate_json")

    def active_model(self, role: str) -> str:
        if role not in self._active_models:
            raise ValueError("role must be writer or reviewer")
        return self._active_models[role]

    def generate_json(self, role: str, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        if role not in {"writer", "reviewer"}:
            raise ValueError("role must be writer or reviewer")
        primary = self._model_routes[role][0]
        other_role = "reviewer" if role == "writer" else "writer"
        blocked_models = self._blocked_models(role)
        candidates = tuple(
            model
            for model in self._model_routes[role]
            if model not in blocked_models and model != self._active_models[other_role]
        )
        if not candidates and blocked_models == set(self._model_routes[role]):
            raise RuntimeError(f"all {role} model routes are quota blocked")
        last_failure: ExternalJobFailed | None = None
        for model_index, model in enumerate(candidates):
            quota_slots: set[str] = set()
            for retry_index in range(OUTBOX_MAX_TRANSPORT_RETRIES + 1):
                expected = build_external_request(
                    namespace=self.namespace,
                    role=role,
                    model=model,
                    prompt=prompt,
                    response_schema=schema,
                    transport_attempt=retry_index,
                )
                request_root = self.queue_root
                if (
                    self.legacy_queue_root is not None
                    and _request_is_known(self.legacy_queue_root, str(expected["job_id"]))
                ):
                    request_root = self.legacy_queue_root
                request = create_external_request(
                    request_root,
                    namespace=self.namespace,
                    role=role,
                    model=model,
                    prompt=prompt,
                    response_schema=schema,
                    transport_attempt=retry_index,
                )
                try:
                    result = consume_external_response(request_root, request)
                except ExternalJobFailed as failed:
                    last_failure = failed
                    if isinstance(failed, ExternalWriterSchemaInvalid) or failed.response_bytes_exceeded:
                        raise
                    if (
                        failed.error_code == "API_QUOTA"
                        and failed.credential_slot_id is not None
                    ):
                        quota_slots.add(failed.credential_slot_id)
                    retryable = (
                        failed.error_code in {"API_RATE_LIMITED", "API_QUOTA"}
                        or failed.failure_category in RETRYABLE_EXTERNAL_FAILURE_CATEGORIES
                    )
                    if not retryable:
                        raise
                    if retry_index < OUTBOX_MAX_TRANSPORT_RETRIES:
                        continue
                    if (
                        failed.error_code == "API_QUOTA"
                        and quota_slots == set(PRODUCTION_SLOT_IDS)
                    ):
                        self._record_quota_block(role, model)
                        if model_index + 1 < len(candidates):
                            break
                    raise
                self._active_models[role] = model
                completed = request
                while (request_root / "failed" / f"{completed['job_id']}.json").exists():
                    replacement = _load_failed_external_replacement(request_root, completed)
                    if replacement is None:
                        raise ValueError("successful operation has no closed replacement request")
                    completed = replacement
                self._completed_operations[role] = {
                    "namespace": str(completed["namespace"]),
                    "job_id": str(completed["job_id"]),
                    "request_sha256": str(completed["request_sha256"]),
                    "result_sha256": hashlib.sha256(_json_bytes(result)).hexdigest(),
                }
                if model != primary:
                    atomic_write_json(
                        self.queue_root
                        / "model-routing"
                        / f"{self.namespace}-{role}.json",
                        {
                            "schema_version": 1,
                            "model_route_config_path": str(self.route_config_path),
                            "model_route_config_digest": self.route_config_digest,
                            "namespace": self.namespace,
                            "role": role,
                            "primary_model": primary,
                            "selected_model": model,
                            "reason": "API_QUOTA",
                            "exhausted_slot_ids": list(PRODUCTION_SLOT_IDS),
                        },
                    )
                return result
        if last_failure is not None:
            raise last_failure
        raise RuntimeError("no distinct writer/reviewer model route is available")


def _run_disclosure_amendment_tick(run_dir: Path, queue_root: Path) -> dict[str, Any]:
    from scripts import agy_gemini_coordinator as coordinator

    snapshot, brief, candidate = coordinator._disclosure_amendment_context(run_dir.resolve(), queue_root)
    request = snapshot["new_request"]
    validate_external_request(request)
    expected = build_external_request(
        namespace=request["namespace"], role="reviewer", model=request["model"],
        prompt=pipeline._reviewer_prompt(brief, candidate, []), response_schema=pipeline.rewrite_external_review_schema(),
    )
    if request != expected:
        raise ValueError("disclosure amendment reviewer request drift")
    current_review = json.loads((run_dir / "review.json").read_text(encoding="utf-8"))
    result = {
        "status": "complete", "run_id": brief["run_id"],
        "approved_by_reviewer": sum(item["verdict"] == "APPROVE" for item in current_review["articles"]),
        "candidate": str(run_dir / "candidate.json"), "review": str(run_dir / "review.md"),
    }
    evidence = json.loads((run_dir / "run-evidence.json").read_text(encoding="utf-8"))
    known_path = _known_external_request_path(queue_root, request["job_id"])
    if known_path is not None and _load_known_external_request(queue_root, request["job_id"]) != request:
        raise ValueError("disclosure amendment persisted request drift")
    if known_path is None and (
        evidence.get("closure_reviewer_processes") == 1
        or any((queue_root / directory / f"{request['job_id']}.json").exists() for directory in ("inbox", "failed"))
    ):
        raise ValueError("disclosure amendment response has no persisted request")
    if evidence.get("closure_reviewer_processes") == 1:
        external = json.loads((run_dir / "external-review-existing.json").read_text(encoding="utf-8"))
        if evidence.get("external_review_sha256") != coordinator._disclosure_amendment_digest(external) or evidence.get("reviewer_request_sha256") != request["request_sha256"]:
            raise ValueError("disclosure amendment consumed response drift")
        return result
    # 精確使用一筆既有 outbox request；不走模型路由、transport retry 或 replacement。
    if failed_external_replacement_decision_path(queue_root, request["job_id"]).exists():
        raise ValueError("disclosure amendment replacement is not authorized")
    create_external_request(
        queue_root, namespace=request["namespace"], role="reviewer", model=request["model"],
        prompt=request["prompt"], response_schema=request["response_schema"],
    )
    external_review = consume_external_response(queue_root, request)
    try:
        review = pipeline.hydrate_rewrite_review(brief, candidate, external_review)
        for item in review["articles"]:
            item["hard_failure"] = False
        quality, uniqueness = pipeline.rewrite_aggregate_findings(brief, candidate["articles"])
        if quality or uniqueness:
            review = pipeline.deterministic_review_payload(brief["run_id"], candidate["articles"], [*quality, *uniqueness])
        pipeline.validate_review(review, candidate["articles"])
    except (KeyError, TypeError, ValueError) as error:
        review = pipeline.invalid_review_payload(brief["run_id"], candidate["articles"], f"invalid_reviewer_json:{type(error).__name__}")
    atomic_write_json(run_dir / "external-review-existing.json", external_review)
    evidence = coordinator._disclosure_amendment_evidence(snapshot, candidate, review, reviewed=True)
    evidence.update(external_review_sha256=coordinator._disclosure_amendment_digest(external_review), reviewer_request_sha256=request["request_sha256"])
    atomic_write_json(run_dir / "run-evidence.json", evidence)
    atomic_write_json(run_dir / "review.json", review)
    (run_dir / "review.md").write_text(pipeline.render_review_markdown(review, candidate["articles"]), encoding="utf-8")
    return {
        "status": "complete", "run_id": brief["run_id"],
        "approved_by_reviewer": sum(item["verdict"] == "APPROVE" for item in review["articles"]),
        "candidate": str(run_dir / "candidate.json"), "review": str(run_dir / "review.md"),
    }


def run_pipeline_tick(run_dir: Path, queue_root: Path) -> dict[str, Any]:
    brief = json.loads((run_dir / "brief.json").read_text(encoding="utf-8"))
    run_id = str(brief["run_id"])
    namespace = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
    legacy_queue_root = queue_root.parent.parent if queue_root.parent.name == "lanes" else None
    state_path = (legacy_queue_root or queue_root) / "runs" / f"{namespace}.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() and run_id == pipeline.DISCLOSURE_AMENDMENT_RUN_ID else {}
    if state.get("disclosure_amendment") or (run_dir / pipeline.DISCLOSURE_AMENDMENT_FILE).exists() or (run_dir / "disclosure-amendment-review.json").exists():
        return _run_disclosure_amendment_tick(run_dir, queue_root)
    route_config = pipeline.model_route_config_from_environment()
    client = OutboxGeminiClient(
        queue_root,
        legacy_queue_root=legacy_queue_root,
        namespace=namespace,
        route_config=route_config,
    )
    runner = multilingual.run_writer_reviewer if brief.get("mode") == "translate_existing" else pipeline.run_writer_reviewer
    candidate, review = runner(run_dir, client, max_repairs=OUTBOX_MAX_REPAIRS)
    return {
        "status": "complete",
        "run_id": run_id,
        "approved_by_reviewer": sum(item["verdict"] == "APPROVE" for item in review["articles"]),
        "candidate": str(run_dir / "candidate.json"),
        "review": str(run_dir / "review.md"),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    tick = subparsers.add_parser("tick")
    tick.add_argument("run_dir", type=Path)
    tick.add_argument("--queue-root", type=Path, default=Path(".work/gemini-runner"))
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        result = run_pipeline_tick(args.run_dir.resolve(), args.queue_root.resolve())
    except ExternalJobPending as pending:
        print(json.dumps({"status": "pending", "job_id": pending.job_id}, ensure_ascii=False))
        return 75
    except ExternalJobFailed as failed:
        result = {"status": "failed", "job_id": failed.job_id, "error_type": failed.error_type}
        if failed.error_code is not None:
            result["error_code"] = failed.error_code
        if failed.http_status is not None:
            result["http_status"] = failed.http_status
            result["http_status_class"] = failed.http_status_class
        print(json.dumps(result, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
