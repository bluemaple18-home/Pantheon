#!/usr/bin/env python3
"""Pantheon runtime actor/manifest/stage aggregate promotion transaction."""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from ctypes import CDLL, c_char_p, c_uint, c_int, get_errno
import plistlib
import fcntl
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from typing import Any

from scripts import pantheon_content_runtime_manifest as runtime_manifest
from scripts.pantheon_locales import MATRIX_LOCALES


SCHEMA_VERSION = 1
REGRESSION_ID = "REG-PANTHEON-AGGREGATE-RUNTIME-PROMOTION-001"
ORDERED_STATES = [
    "PREPARED",
    "ACTOR_PROMOTED",
    "MANIFEST_WRITTEN",
    "STAGE_INSTALLED",
    "POSTCHECK_PASSED",
    "COMMITTED",
]
SHA1_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
PRESERVABLE_RUN_STATUSES = {"active", "complete", "failed"}
RUN_IDENTITY_SCHEMA_VERSION = 1
PROMOTION_GIT_TAG_POLICY = "DISABLED"


class PromotionError(RuntimeError):
    """Promotion transaction failed closed."""


class PromotionCrashStop(RuntimeError):
    """Test seam used to stop after a durable state."""


@dataclass(frozen=True)
class PromotionRequest:
    source_repo: Path
    source_sha: str
    expected_origin: str
    actor_root: Path
    expected_current_actor_sha: str
    manifest_path: Path
    expected_current_manifest_digest: str
    private_stage_root: Path
    expected_current_stage_digest: str
    transaction_root: Path
    queue_root: Path
    publisher_state_root: Path
    log_root: Path
    target_identity: str
    target_runtime_digest: str
    target_config_version: str
    target_generation: str
    target_python_executable: Path
    authorization_digest: str
    capacity_receipt_path: Path
    capacity_receipt_digest: str
    correlation_id: str
    preserved_run_ids: tuple[str, ...] = ()
    target_uv_executable: Path | None = None


@dataclass(frozen=True)
class LedgerCollectionDescriptor:
    key: str
    mode: str
    lane: str | None
    lifecycle: str
    identity_field: str
    cardinality: str


LEDGER_COLLECTION_DESCRIPTORS = (
    LedgerCollectionDescriptor("published_runs", "create", "new", "published", "article_ids", "many"),
    LedgerCollectionDescriptor("rewrite_released_runs", "rewrite_existing_body", "rewrite", "released", "article_ids", "many"),
    LedgerCollectionDescriptor("translation_published_runs", "translate_existing", None, "published_translation", "article_id", "one"),
    LedgerCollectionDescriptor("superseded_runs", "create", "new", "superseded_create", "article_ids", "many"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _json_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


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


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as error:
        raise PromotionError("capacity receipt is missing") from error


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
    )
    temporary = Path(temporary_name)
    try:
        body = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
        remaining = memoryview(body)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("receipt write made no progress")
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, path)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PromotionError("transaction receipt is unreadable") from error
    if not isinstance(payload, dict):
        raise PromotionError("transaction receipt must be an object")
    return payload


def _read_json_file(path: Path, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise PromotionError(f"{label} is missing") from error
    except (OSError, json.JSONDecodeError) as error:
        raise PromotionError(f"{label} is invalid") from error
    if not isinstance(payload, dict):
        raise PromotionError(f"{label} must be an object")
    return payload


def _read_json_value_file(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise PromotionError(f"{label} is missing") from error
    except (OSError, json.JSONDecodeError) as error:
        raise PromotionError(f"{label} is invalid") from error


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        pass_fds=runtime_manifest.runtime_work_pass_fds(),
    )
    if completed.returncode != 0:
        raise PromotionError(completed.stderr.strip() or "git command failed")
    return completed.stdout.strip()


def tree_digest(root: Path) -> str:
    if not root.exists():
        return hashlib.sha256(b"missing").hexdigest()
    if not root.is_dir() or root.is_symlink():
        raise PromotionError("tree root must be a directory")
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
        digest.update(b"\0")
    return digest.hexdigest()


def receipt_path(request: PromotionRequest) -> Path:
    return request.transaction_root / "promotion-receipt.json"


def rollback_bundle_path(request: PromotionRequest) -> Path:
    return request.transaction_root / "rollback-bundle"


def barrier_path(request: PromotionRequest) -> Path:
    return (
        request.publisher_state_root
        / f"four-lane-activation-{request.target_generation}.barrier"
    )


def _actor_backup_path(request: PromotionRequest) -> Path:
    return rollback_bundle_path(request) / "actor.previous"


def _manifest_backup_path(request: PromotionRequest) -> Path:
    return rollback_bundle_path(request) / "runtime-manifest.previous.json"


def _stage_backup_path(request: PromotionRequest) -> Path:
    return rollback_bundle_path(request) / "private-stage.previous"


def _barrier_backup_path(request: PromotionRequest) -> Path:
    return rollback_bundle_path(request) / "activation-barrier.previous"


def _canonical_existing_dir(path: Path, label: str) -> Path:
    if not path.is_absolute():
        raise PromotionError(f"{label} must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise PromotionError(f"{label} is missing") from error
    if resolved != path or path.is_symlink() or not resolved.is_dir():
        raise PromotionError(f"{label} must be a canonical directory")
    return resolved


def _canonical_file_parent(path: Path, label: str) -> Path:
    if not path.is_absolute():
        raise PromotionError(f"{label} must be absolute")
    try:
        parent = path.parent.resolve(strict=True)
    except OSError as error:
        raise PromotionError(f"{label} parent is missing") from error
    canonical = parent / path.name
    if path.exists() and (path.is_symlink() or path.resolve(strict=True) != canonical):
        raise PromotionError(f"{label} must use canonical realpath")
    return canonical


def _canonical_queue_child_file(queue_root: Path, path: Path, label: str) -> Path:
    canonical_queue_root = _canonical_existing_dir(queue_root, "queue_root")
    if not path.is_absolute():
        raise PromotionError(f"{label} must be absolute")
    try:
        relative = path.relative_to(canonical_queue_root)
    except ValueError as error:
        raise PromotionError(f"{label} is invalid") from error
    if relative.parts == () or ".." in relative.parts:
        raise PromotionError(f"{label} is invalid")
    current = canonical_queue_root
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise PromotionError(f"{label} is invalid")
        try:
            resolved = current.resolve(strict=True)
        except OSError as error:
            raise PromotionError(f"{label} is missing") from error
        if resolved != current or not resolved.is_dir():
            raise PromotionError(f"{label} is invalid")
    if path.is_symlink():
        raise PromotionError(f"{label} is invalid")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise PromotionError(f"{label} is missing") from error
    if resolved != path or not resolved.is_file():
        raise PromotionError(f"{label} is invalid")
    return path


def _validate_request_shape(request: PromotionRequest) -> None:
    for field in (
        "source_sha",
        "expected_current_actor_sha",
    ):
        if SHA1_PATTERN.fullmatch(getattr(request, field)) is None:
            raise PromotionError(f"{field} must be exact git SHA")
    for field in (
        "expected_current_manifest_digest",
        "expected_current_stage_digest",
        "target_runtime_digest",
        "authorization_digest",
        "capacity_receipt_digest",
    ):
        if SHA256_PATTERN.fullmatch(getattr(request, field)) is None:
            raise PromotionError(f"{field} must be exact sha256")
    for field in ("target_generation", "correlation_id"):
        if SAFE_ID_PATTERN.fullmatch(getattr(request, field)) is None:
            raise PromotionError(f"{field} is invalid")
    if not request.expected_origin:
        raise PromotionError("expected origin is required")
    if (
        tuple(sorted(set(request.preserved_run_ids))) != request.preserved_run_ids
        or any(SAFE_ID_PATTERN.fullmatch(run_id) is None for run_id in request.preserved_run_ids)
    ):
        raise PromotionError("preserved run ids are invalid")


def _validated_run_identity_envelope_value(value: object) -> dict[str, Any]:
    if type(value) is not dict or set(value) != {
        "schema_version",
        "mode",
        "lane",
        "article_ids",
        "digest",
    }:
        raise PromotionError("preserved run identity envelope is missing or invalid")
    if value.get("schema_version") != RUN_IDENTITY_SCHEMA_VERSION:
        raise PromotionError("preserved run identity envelope is missing or invalid")
    mode = value.get("mode")
    lane = value.get("lane")
    valid_lanes = {
        "create": {"new"},
        "rewrite_existing_body": {"rewrite"},
        "translate_existing": {"i18n-new", "i18n-rewrite"},
    }
    if type(mode) is not str or type(lane) is not str or lane not in valid_lanes.get(mode, set()):
        raise PromotionError("preserved run identity envelope is missing or invalid")
    article_ids = value.get("article_ids")
    if (
        not isinstance(article_ids, list)
        or any(type(article_id) is not str or not article_id or article_id.strip() != article_id for article_id in article_ids)
        or article_ids != sorted(set(article_ids))
    ):
        raise PromotionError("preserved run identity envelope is missing or invalid")
    identity = {
        "schema_version": RUN_IDENTITY_SCHEMA_VERSION,
        "mode": mode,
        "lane": lane,
        "article_ids": article_ids,
    }
    digest = hashlib.sha256(
        json.dumps(
            identity,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if value.get("digest") != digest:
        raise PromotionError("preserved run identity envelope digest mismatch")
    return {**identity, "digest": digest}


def _validate_run_identity_matches_brief(
    identity: dict[str, Any],
    brief: dict[str, Any],
    state_lane: object = None,
) -> None:
    mode = identity["mode"]
    lane = identity["lane"]
    article_ids = identity["article_ids"]
    if brief.get("mode") != mode:
        raise PromotionError("preserved run brief identity mismatch")
    observed_ids: list[str] = []
    articles = brief.get("articles")
    if not isinstance(articles, list):
        raise PromotionError("preserved run brief identity mismatch")
    for article in articles:
        if not isinstance(article, dict):
            raise PromotionError("preserved run brief identity mismatch")
        value_id: object = None
        if mode == "create":
            target = article.get("target")
            value_id = target.get("id") if isinstance(target, dict) else article.get("id")
        elif mode == "rewrite_existing_body":
            value_id = article.get("article_id")
        elif mode == "translate_existing":
            value_id = article.get("source_article_id")
        if type(value_id) is not str or not value_id or value_id.strip() != value_id:
            raise PromotionError("preserved run brief identity mismatch")
        observed_ids.append(value_id)
    if sorted(observed_ids) != article_ids or len(observed_ids) != len(set(observed_ids)):
        raise PromotionError("preserved run brief identity mismatch")
    brief_lane = brief.get("lane")
    expected_brief_lane = {
        "create": "new",
        "rewrite_existing_body": "rewrite",
    }.get(mode, brief_lane)
    if mode == "translate_existing" and type(brief_lane) is not str:
        expected_brief_lane = state_lane
    if expected_brief_lane != lane:
        raise PromotionError("preserved run brief identity mismatch")


def _validated_run_identity_envelope(
    value: object,
    brief: dict[str, Any],
    state_lane: object = None,
) -> dict[str, Any]:
    identity = _validated_run_identity_envelope_value(value)
    _validate_run_identity_matches_brief(identity, brief, state_lane)
    return identity


def _run_identity_from_brief(brief: dict[str, Any]) -> dict[str, Any]:
    mode = brief.get("mode")
    lane = brief.get("lane")
    if mode == "create":
        lane = "new"
    elif mode == "rewrite_existing_body":
        lane = "rewrite"
    articles = brief.get("articles")
    if type(mode) is not str or type(lane) is not str or not isinstance(articles, list):
        raise PromotionError("preserved run brief identity mismatch")
    article_ids: list[str] = []
    for article in articles:
        if not isinstance(article, dict):
            raise PromotionError("preserved run brief identity mismatch")
        value_id: object = None
        if mode == "create":
            target = article.get("target")
            value_id = target.get("id") if isinstance(target, dict) else article.get("id")
        elif mode == "rewrite_existing_body":
            value_id = article.get("article_id")
        elif mode == "translate_existing":
            value_id = article.get("source_article_id")
        else:
            raise PromotionError("preserved run brief identity mismatch")
        if type(value_id) is not str or not value_id or value_id.strip() != value_id:
            raise PromotionError("preserved run brief identity mismatch")
        article_ids.append(value_id)
    identity = _validated_run_identity_envelope_value(
        {
            "schema_version": RUN_IDENTITY_SCHEMA_VERSION,
            "mode": mode,
            "lane": lane,
            "article_ids": sorted(article_ids),
            "digest": hashlib.sha256(
                json.dumps(
                    {
                        "schema_version": RUN_IDENTITY_SCHEMA_VERSION,
                        "mode": mode,
                        "lane": lane,
                        "article_ids": sorted(article_ids),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        }
    )
    _validate_run_identity_matches_brief(identity, brief)
    return identity


def _validated_ledger_article_id(value: object) -> str:
    if type(value) is not str or not value or value.strip() != value:
        raise PromotionError("publisher ledger identity mismatch")
    return value


def _validated_ledger_article_ids(value: object) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or any(
            type(article_id) is not str
            or not article_id
            or article_id.strip() != article_id
            for article_id in value
        )
        or value != sorted(set(value))
    ):
        raise PromotionError("publisher ledger identity mismatch")
    return tuple(value)


def _canonical_ledger_article_ids(
    entry: dict[str, Any],
    descriptor: LedgerCollectionDescriptor,
) -> tuple[str, ...]:
    if descriptor.identity_field == "article_id" and descriptor.cardinality == "one":
        if "article_ids" in entry:
            raise PromotionError("publisher ledger identity mismatch")
        return (_validated_ledger_article_id(entry.get("article_id")),)
    if descriptor.identity_field == "article_ids" and descriptor.cardinality == "many":
        if "article_id" in entry:
            raise PromotionError("publisher ledger identity mismatch")
        return _validated_ledger_article_ids(entry.get("article_ids"))
    raise PromotionError("publisher ledger is invalid")


def _publisher_ledger_evidence(
    request: PromotionRequest,
    run_id: str,
) -> dict[str, Any] | None:
    ledger_path = request.publisher_state_root / "ledger.json"
    if not ledger_path.exists():
        return None
    if ledger_path.is_symlink() or not ledger_path.is_file():
        raise PromotionError("publisher ledger is invalid")
    ledger = _read_json_file(ledger_path, "publisher ledger")
    if ledger.get("schema_version") != SCHEMA_VERSION:
        raise PromotionError("publisher ledger is invalid")
    matched: list[dict[str, Any]] = []
    for descriptor in LEDGER_COLLECTION_DESCRIPTORS:
        entries = ledger.get(descriptor.key, [])
        if not isinstance(entries, list):
            raise PromotionError("publisher ledger is invalid")
        seen = 0
        for entry in entries:
            if not isinstance(entry, dict):
                raise PromotionError("publisher ledger is invalid")
            if entry.get("run_id") != run_id:
                continue
            seen += 1
            matched.append(
                {
                    "mode": descriptor.mode,
                    "lane": descriptor.lane,
                    "article_ids": list(
                        _canonical_ledger_article_ids(entry, descriptor)
                    ),
                    "lifecycle": descriptor.lifecycle,
                }
            )
        if seen > 1:
            raise PromotionError("publisher ledger identity mismatch")
    if len(matched) > 1:
        raise PromotionError("publisher ledger lifecycle conflict")
    if matched:
        return matched[0]
    return None


def _publisher_ledger_lifecycle(
    request: PromotionRequest,
    run_id: str,
    identity: dict[str, Any],
) -> str | None:
    evidence = _publisher_ledger_evidence(request, run_id)
    if evidence is None:
        return None
    if (
        identity["mode"] != evidence["mode"]
        or identity["article_ids"] != evidence["article_ids"]
    ):
        raise PromotionError("publisher ledger identity mismatch")
    return str(evidence["lifecycle"])


def _validated_ledger_history_identity(
    run_id: str,
    brief: dict[str, Any],
    ledger_evidence: dict[str, Any],
) -> dict[str, Any]:
    if brief.get("run_id") != run_id or brief.get("mode") != ledger_evidence["mode"]:
        raise PromotionError("publisher ledger identity mismatch")
    articles = brief.get("articles")
    if not isinstance(articles, list):
        raise PromotionError("publisher ledger identity mismatch")
    observed_ids: list[str] = []
    for article in articles:
        if not isinstance(article, dict):
            raise PromotionError("publisher ledger identity mismatch")
        value_id: object = None
        if ledger_evidence["mode"] == "create":
            target = article.get("target")
            value_id = target.get("id") if isinstance(target, dict) else article.get("id")
        elif ledger_evidence["mode"] == "rewrite_existing_body":
            value_id = article.get("article_id")
        elif ledger_evidence["mode"] == "translate_existing":
            value_id = article.get("source_article_id")
        if type(value_id) is not str or not value_id or value_id.strip() != value_id:
            raise PromotionError("publisher ledger identity mismatch")
        observed_ids.append(value_id)
    if (
        sorted(observed_ids) != ledger_evidence["article_ids"]
        or len(observed_ids) != len(set(observed_ids))
    ):
        raise PromotionError("publisher ledger identity mismatch")
    lane = brief.get("lane")
    if type(lane) is not str:
        lane = ledger_evidence["lane"]
    return {
        "mode": ledger_evidence["mode"],
        "lane": lane,
        "article_ids": list(ledger_evidence["article_ids"]),
    }


def _terminalized_dangling_active_identity(
    request: PromotionRequest,
    run_id: str,
    run_dir: Path,
    state: dict[str, Any],
) -> dict[str, Any]:
    if run_dir.resolve(strict=False) != run_dir or run_dir.exists() or run_dir.is_symlink():
        raise PromotionError("preserved run directory is invalid")
    binding = state.get("dangling_active_terminalization")
    if type(binding) is not dict or set(binding) != {
        "receipt",
        "reason",
        "before_digest",
    }:
        raise PromotionError("terminalization receipt is missing")
    receipt_relative = binding.get("receipt")
    reason = binding.get("reason")
    before_digest = binding.get("before_digest")
    expected_receipt = f"dangling-active-terminalizations/{run_id}.json"
    if (
        receipt_relative != expected_receipt
        or reason != "UNRECOVERABLE_RUN_DIR_MISSING"
        or type(before_digest) is not str
        or SHA256_PATTERN.fullmatch(before_digest) is None
    ):
        raise PromotionError("terminalization receipt identity mismatch")
    receipt_path = request.queue_root / expected_receipt
    receipt_path = _canonical_queue_child_file(
        request.queue_root,
        receipt_path,
        "terminalization receipt",
    )
    receipt = _read_json_file(receipt_path, "terminalization receipt")
    before = receipt.get("before")
    after = receipt.get("after")
    if type(before) is not dict or type(after) is not dict:
        raise PromotionError("terminalization receipt identity mismatch")
    if (
        receipt.get("schema_version") != SCHEMA_VERSION
        or receipt.get("status") != "terminalized"
        or receipt.get("action") != "terminalize_dangling_active"
        or receipt.get("run_id") != run_id
        or receipt.get("run_dir") != str(run_dir)
        or receipt.get("reason") != reason
        or receipt.get("before_digest") != before_digest
        or receipt.get("after_digest") != _canonical_json_sha256(state)
        or receipt.get("after_digest") != _canonical_json_sha256(after)
        or _canonical_json_sha256(before) != before_digest
        or before.get("status") != "active"
        or before.get("run_id") != run_id
        or before.get("run_dir") != str(run_dir)
        or after != state
        or state.get("status") != "failed"
        or state.get("run_id") != run_id
        or state.get("run_dir") != str(run_dir)
        or state.get("error_type") != "DanglingActiveRunTerminalized"
        or state.get("dangling_active_terminalization")
        != {
            "receipt": expected_receipt,
            "reason": reason,
            "before_digest": before_digest,
        }
    ):
        raise PromotionError("terminalization receipt identity mismatch")
    return {
        "mode": "terminal_abandoned",
        "lane": "terminal-abandoned",
        "article_ids": [],
    }


def _candidate_durable_roots(
    request: PromotionRequest,
    identity: dict[str, Any],
) -> list[Path]:
    if identity["mode"] == "translate_existing":
        roots = [request.queue_root / "translation-runs"]
    else:
        roots = [request.queue_root / "gsc-copy", request.queue_root.parent / "gsc-copy"]
    deduped: list[Path] = []
    for root in roots:
        if root not in deduped:
            deduped.append(root)
    return deduped


def _canonical_durable_root_for_run(
    request: PromotionRequest,
    identity: dict[str, Any],
    canonical_run_dir: Path,
    *,
    published_queue_input: bool = False,
) -> Path:
    roots = _candidate_durable_roots(request, identity)
    # 已發布 immutable input 由 complete registry＋matching Publisher ledger 擁有。
    # 原正式 register/publish 接受 queue-owned input，不要求位於 gsc-copy。
    if published_queue_input:
        roots.append(request.queue_root)
    for root in roots:
        if not root.exists():
            continue
        if root.is_symlink() or not root.is_dir():
            raise PromotionError("preserved durable run root is invalid")
        canonical_root = root.resolve(strict=True)
        if canonical_run_dir != canonical_root and canonical_run_dir.is_relative_to(canonical_root):
            return canonical_root
    raise PromotionError("preserved run directory is outside durable root")


def _queue_owned_durable_root_for_run(
    request: PromotionRequest,
    identity: dict[str, Any],
    canonical_run_dir: Path,
) -> Path:
    root = (
        request.queue_root / "translation-runs"
        if identity["mode"] == "translate_existing"
        else request.queue_root / "gsc-copy"
    )
    if root.is_symlink() or not root.is_dir():
        raise PromotionError("preserved durable run root is invalid")
    canonical_root = root.resolve(strict=True)
    if canonical_run_dir != canonical_root and canonical_run_dir.is_relative_to(canonical_root):
        return canonical_root
    raise PromotionError("preserved run directory is outside durable root")


def _preserved_lifecycle(
    *,
    request: PromotionRequest,
    run_id: str,
    status: str,
    identity: dict[str, Any],
    identity_source: str,
    canonical_run_dir: Path | None,
) -> dict[str, Any]:
    ledger_lifecycle = _publisher_ledger_lifecycle(request, run_id, identity)
    if ledger_lifecycle is not None and status != "complete":
        raise PromotionError("publisher ledger lifecycle conflict")
    if canonical_run_dir is None:
        lifecycle = (
            "terminal_abandoned"
            if identity["mode"] == "terminal_abandoned"
            else "terminal_failed_tombstone"
        )
        durable_root: Path | None = None
    else:
        durable_root = _canonical_durable_root_for_run(
            request, identity, canonical_run_dir,
            published_queue_input=(status == "complete" and ledger_lifecycle == "published"
                                   and identity_source == "publisher_ledger"),
        )
        if ledger_lifecycle is not None:
            lifecycle = ledger_lifecycle
        elif identity["mode"] == "translate_existing":
            lifecycle = "durable_translation"
        elif status == "failed":
            lifecycle = "terminal_failed_artifact"
        elif identity["mode"] == "create" and status == "complete":
            lifecycle = "create_candidate"
        elif identity["mode"] == "rewrite_existing_body" and status == "complete":
            lifecycle = "rewrite_candidate"
        else:
            lifecycle = f"{status}_preserved"
    return {
        "mode": identity["mode"],
        "lane": identity["lane"],
        "article_ids": list(identity["article_ids"]),
        "identity_source": identity_source,
        "status": status,
        "lifecycle": lifecycle,
        "run_dir_exists": canonical_run_dir is not None,
        "durable_root": str(durable_root) if durable_root is not None else None,
        "operational_selection": lifecycle == "rewrite_candidate",
    }


def _gsc_copy_identity_snapshot(queue_root: Path) -> list[dict[str, Any]]:
    root = queue_root / "gsc-copy"
    if not root.exists():
        return []
    if root.is_symlink() or not root.is_dir():
        raise PromotionError("gsc-copy snapshot is invalid")
    snapshot: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise PromotionError("gsc-copy snapshot contains symlink")
        if path.is_dir():
            snapshot.append({"path": relative, "type": "dir"})
            continue
        if not path.is_file():
            raise PromotionError("gsc-copy snapshot contains unexpected residue")
        if path.suffix == ".json":
            _read_json_value_file(path, "gsc-copy JSON")
        snapshot.append(
            {
                "path": relative,
                "type": "file",
                "digest": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    return snapshot


def _queue_identity_snapshot(request: PromotionRequest) -> dict[str, Any]:
    runs_root = request.queue_root / "runs"
    if not request.preserved_run_ids:
        for relative in ("runs", "gsc-copy"):
            root = request.queue_root / relative
            if root.exists() and (
                root.is_symlink() or not root.is_dir() or any(root.iterdir())
            ):
                raise PromotionError(f"queue residue present: {relative}")
        return {"preserved_runs": [], "gsc_copy": []}
    if runs_root.is_symlink() or not runs_root.is_dir():
        raise PromotionError("preserved run registry is invalid")
    observed: set[str] = set()
    preserved_runs: list[dict[str, str]] = []
    preservation_classification: dict[str, dict[str, Any]] = {}
    for path in runs_root.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".json":
            raise PromotionError("preserved run registry contains unexpected residue")
        state = _read_json_file(path, "preserved run state")
        run_id = state.get("run_id")
        status = state.get("status")
        if (
            type(run_id) is not str
            or SAFE_ID_PATTERN.fullmatch(run_id) is None
            or status not in PRESERVABLE_RUN_STATUSES
        ):
            raise PromotionError("preserved run state is not preservable")
        if run_id in observed:
            raise PromotionError("preserved run registry contains duplicate identity")
        run_dir_value = state.get("run_dir")
        if type(run_dir_value) is not str:
            raise PromotionError("preserved run directory is invalid")
        run_dir = Path(run_dir_value)
        if not run_dir.is_absolute():
            raise PromotionError("preserved run directory is invalid")
        try:
            canonical_run_dir = run_dir.resolve(strict=True)
        except OSError as error:
            if status != "failed":
                raise PromotionError("preserved run directory is missing") from error
            canonical_run_dir = None
            if state.get("identity_envelope") is None:
                identity = _terminalized_dangling_active_identity(
                    request,
                    run_id,
                    run_dir,
                    state,
                )
                identity_source = "terminalization_receipt"
            else:
                identity = _validated_run_identity_envelope_value(
                    state.get("identity_envelope")
                )
                identity_source = "current_identity_envelope"
        else:
            if run_dir.is_symlink() or not run_dir.is_dir() or canonical_run_dir != run_dir:
                raise PromotionError("preserved run directory is outside durable root")
            brief_path = canonical_run_dir / "brief.json"
            if brief_path.is_symlink() or not brief_path.is_file():
                raise PromotionError("preserved run brief is missing")
            brief = _read_json_file(brief_path, "preserved run brief")
            if brief.get("run_id") != run_id:
                raise PromotionError("preserved run brief identity mismatch")
            brief_mode = brief.get("mode")
            if type(brief_mode) is not str:
                raise PromotionError("preserved run brief identity mismatch")
            ledger_evidence = _publisher_ledger_evidence(request, run_id)
            _canonical_durable_root_for_run(
                request, {"mode": brief_mode}, canonical_run_dir,
                published_queue_input=(status == "complete" and ledger_evidence is not None
                                       and ledger_evidence["lifecycle"] == "published"),
            )
            if status == "complete" and ledger_evidence is not None:
                identity = _validated_ledger_history_identity(
                    run_id,
                    brief,
                    ledger_evidence,
                )
                identity_source = "publisher_ledger"
            elif status == "failed" and state.get("identity_envelope") is None:
                identity = _run_identity_from_brief(brief)
                _queue_owned_durable_root_for_run(request, identity, canonical_run_dir)
                identity_source = "terminal_brief_reconstruction"
            else:
                identity = _validated_run_identity_envelope(
                    state.get("identity_envelope"),
                    brief,
                    state.get("lane"),
                )
                identity_source = "current_identity_envelope"
            _canonical_durable_root_for_run(
                request, identity, canonical_run_dir,
                published_queue_input=(status == "complete" and ledger_evidence is not None
                                       and ledger_evidence["lifecycle"] == "published"
                                       and identity_source == "publisher_ledger"),
            )
        observed.add(run_id)
        preserved_runs.append(
            {
                "path": path.name,
                "run_id": run_id,
                "run_dir": str(canonical_run_dir) if canonical_run_dir is not None else str(run_dir),
                "run_tree_digest": (
                    tree_digest(canonical_run_dir)
                    if canonical_run_dir is not None
                    else hashlib.sha256(b"missing").hexdigest()
                ),
                "status": str(status),
            }
        )
        preservation_classification[run_id] = _preserved_lifecycle(
            request=request,
            run_id=run_id,
            status=str(status),
            identity=identity,
            identity_source=identity_source,
            canonical_run_dir=canonical_run_dir,
        )
    if observed != set(request.preserved_run_ids):
        raise PromotionError("preserved run identity mismatch")
    return {
        "preserved_runs": sorted(
            preserved_runs,
            key=lambda entry: (entry["run_id"], entry["path"]),
        ),
        "preservation_classification": dict(sorted(preservation_classification.items())),
        "gsc_copy": _gsc_copy_identity_snapshot(request.queue_root),
    }


def _validate_preserved_runs(request: PromotionRequest) -> None:
    _queue_identity_snapshot(request)


def _queue_snapshot_digest(queue_root: Path) -> str:
    if not queue_root.exists():
        return _json_digest({"root": "missing", "entries": []})
    if not queue_root.is_dir() or queue_root.is_symlink():
        raise PromotionError("queue snapshot root must be a directory")
    entries: list[dict[str, Any]] = [{"path": ".", "type": "dir"}]
    for path in sorted(
        queue_root.rglob("*"),
        key=lambda item: item.relative_to(queue_root).as_posix(),
    ):
        relative = path.relative_to(queue_root).as_posix()
        if path.is_symlink():
            raise PromotionError("queue snapshot contains symlink")
        if path.is_dir():
            entries.append({"path": relative, "type": "dir"})
            continue
        if not path.is_file():
            raise PromotionError("queue snapshot contains unexpected residue")
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as error:
            raise PromotionError("queue snapshot changed during read") from error
        entries.append({"path": relative, "type": "file", "digest": digest})
    return _json_digest({"root": "dir", "entries": entries})


def _validate_capacity_receipt(request: PromotionRequest) -> dict[str, Any]:
    if not request.capacity_receipt_path.is_absolute():
        raise PromotionError("capacity receipt path must be absolute")
    try:
        resolved = request.capacity_receipt_path.resolve(strict=True)
    except OSError as error:
        raise PromotionError("capacity receipt is missing") from error
    if (
        resolved != request.capacity_receipt_path
        or request.capacity_receipt_path.is_symlink()
        or not request.capacity_receipt_path.is_file()
    ):
        raise PromotionError("capacity receipt path must use canonical realpath")
    if file_sha256(request.capacity_receipt_path) != request.capacity_receipt_digest:
        raise PromotionError("capacity receipt digest mismatch")
    receipt = _read_json_file(request.capacity_receipt_path, "capacity receipt")
    if (
        receipt.get("schema_version") != 1
        or receipt.get("regression_id") != "REG-PANTHEON-CAPACITY-WRITE-CYCLES-001"
        or receipt.get("status") != "PASS"
        or receipt.get("mode") != "bounded-synthetic-dry-run"
    ):
        raise PromotionError("capacity stop-loss is not PASS")
    cycles = receipt.get("cycles")
    if not isinstance(cycles, list) or len(cycles) < 2:
        raise PromotionError("capacity stop-loss is not PASS")
    if any(
        not isinstance(cycle, dict)
        or cycle.get("rss_available") is not True
        or cycle.get("swap_available") is not True
        for cycle in cycles
    ):
        raise PromotionError("capacity stop-loss is not PASS")
    reclamation = receipt.get("reclamation")
    if (
        not isinstance(reclamation, dict)
        or not isinstance(reclamation.get("bytes_before"), int)
        or not isinstance(reclamation.get("bytes_after"), int)
        or reclamation["bytes_after"] >= reclamation["bytes_before"]
    ):
        raise PromotionError("capacity stop-loss is not PASS")
    stop_loss = receipt.get("stop_loss")
    if (
        not isinstance(stop_loss, dict)
        or stop_loss.get("status") != "STOPPED"
        or stop_loss.get("triggered") is not True
        or stop_loss.get("remaining_loaded") != []
        or stop_loss.get("cross_project_deletions") != []
    ):
        raise PromotionError("capacity stop-loss is not PASS")
    return receipt


def _validate_path_boundaries(request: PromotionRequest) -> None:
    roots = [
        _canonical_existing_dir(request.source_repo, "source_repo"),
        _canonical_existing_dir(request.actor_root, "actor_root"),
        _canonical_existing_dir(request.queue_root, "queue_root"),
        _canonical_existing_dir(request.publisher_state_root, "publisher_state_root"),
        _canonical_existing_dir(request.log_root, "log_root"),
        _canonical_existing_dir(request.private_stage_root, "private_stage_root"),
    ]
    manifest = _canonical_file_parent(request.manifest_path, "manifest_path")
    if not request.transaction_root.is_absolute():
        raise PromotionError("transaction_root must be absolute")
    transaction_parent = request.transaction_root.parent.resolve(strict=True)
    transaction = transaction_parent / request.transaction_root.name
    actor_root = roots[1]
    queue_root = roots[2]
    if queue_root == actor_root or queue_root.is_relative_to(actor_root):
        raise PromotionError("queue root is actor-local and cannot survive promotion")
    for root in roots:
        if transaction == root or transaction.is_relative_to(root):
            raise PromotionError("transaction root overlaps managed runtime roots")
        if root == manifest.parent and root.name == manifest.name:
            raise PromotionError("manifest path overlaps a managed directory")


def _validate_git_identity(
    *,
    repo: Path,
    expected_sha: str,
    expected_origin: str,
    label: str,
) -> None:
    if _git(repo, "rev-parse", "HEAD") != expected_sha:
        raise PromotionError(f"{label} SHA drift")
    if _git(repo, "remote", "get-url", "origin") != expected_origin:
        raise PromotionError(f"{label} origin drift")
    if _git(repo, "status", "--porcelain"):
        raise PromotionError(f"{label} worktree is dirty")


def _target_manifest(request: PromotionRequest) -> dict[str, Any]:
    if request.target_uv_executable is None:
        raise PromotionError("target uv executable is required")
    return runtime_manifest.build_manifest(
        actor_root=request.actor_root,
        queue_root=request.queue_root,
        publisher_state_root=request.publisher_state_root,
        log_root=request.log_root,
        identity=request.target_identity,
        runtime_digest=request.target_runtime_digest,
        config_version=request.target_config_version,
        generation=request.target_generation,
        actor_head=request.source_sha,
        python_executable=request.target_python_executable,
        uv_executable=request.target_uv_executable,
    )


def _plan_authority_payload(
    request: PromotionRequest,
    *,
    target_manifest: dict[str, Any],
    queue_identity_snapshot: dict[str, Any],
    queue_snapshot_digest: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "regression_id": REGRESSION_ID,
        "status": "READY_TO_APPLY",
        "source": {
            "sha": request.source_sha,
            "expected_origin": request.expected_origin,
        },
        "current_runtime": {
            "actor_sha": request.expected_current_actor_sha,
            "manifest_digest": request.expected_current_manifest_digest,
            "stage_digest": request.expected_current_stage_digest,
        },
        "target_runtime": {
            "identity": request.target_identity,
            "runtime_digest": request.target_runtime_digest,
            "config_version": request.target_config_version,
            "generation": request.target_generation,
            "manifest_digest": target_manifest["manifest_digest"],
            "python_executable": str(request.target_python_executable),
            "uv_executable": str(request.target_uv_executable),
        },
        "ordered_states": list(ORDERED_STATES),
        "write_set_authority": [
            {"stage": "ACTOR_PROMOTED", "type": "actor"},
            {
                "stage": "MANIFEST_WRITTEN",
                "type": "manifest",
                "digest": target_manifest["manifest_digest"],
            },
            {"stage": "STAGE_INSTALLED", "type": "readiness_acknowledgements"},
            {"stage": "STAGE_INSTALLED", "type": "activation_barrier"},
        ],
        "rollback_order": ["STAGE_INSTALLED", "MANIFEST_WRITTEN", "ACTOR_PROMOTED"],
        "postchecks": [
            "actor_clean_head_origin",
            "manifest_digest_actor_head_generation",
            "private_stage_readiness_and_barrier",
            "queue_preserved" if request.preserved_run_ids else "queue_empty",
            "capacity_receipt_payload_stop_loss_pass",
        ],
        "authorization_digest": request.authorization_digest,
        "capacity_receipt_digest": request.capacity_receipt_digest,
        "correlation_id": request.correlation_id,
        "preserved_run_ids": list(request.preserved_run_ids),
        "queue_identity_snapshot": queue_identity_snapshot,
        "queue_snapshot_digest": queue_snapshot_digest,
        "git_tag_policy": PROMOTION_GIT_TAG_POLICY,
    }


def _plan_payload(request: PromotionRequest) -> dict[str, Any]:
    _validate_request_shape(request)
    _validate_path_boundaries(request)
    _validate_capacity_receipt(request)
    queue_identity_snapshot = _queue_identity_snapshot(request)
    _validate_git_identity(
        repo=request.source_repo,
        expected_sha=request.source_sha,
        expected_origin=request.expected_origin,
        label="source",
    )
    _validate_git_identity(
        repo=request.actor_root,
        expected_sha=request.expected_current_actor_sha,
        expected_origin=request.expected_origin,
        label="actor",
    )
    current_manifest = runtime_manifest.load_manifest(
        request.manifest_path,
        request.expected_current_manifest_digest,
    )
    if current_manifest.get("actor_head") != request.expected_current_actor_sha:
        raise PromotionError("current manifest actor SHA drift")
    if tree_digest(request.private_stage_root) != request.expected_current_stage_digest:
        raise PromotionError("private stage digest drift")
    target_manifest = _target_manifest(request)
    write_set = [
        {"stage": "ACTOR_PROMOTED", "path": str(request.actor_root), "type": "actor"},
        {
            "stage": "MANIFEST_WRITTEN",
            "path": str(request.manifest_path),
            "type": "manifest",
            "digest": target_manifest["manifest_digest"],
        },
        {
            "stage": "STAGE_INSTALLED",
            "path": str(request.private_stage_root / "readiness" / request.target_generation),
            "type": "readiness_acknowledgements",
        },
        {
            "stage": "STAGE_INSTALLED",
            "path": str(barrier_path(request)),
            "type": "activation_barrier",
        },
    ]
    backup_set = [
        {"path": str(_actor_backup_path(request)), "source": str(request.actor_root)},
        {"path": str(_manifest_backup_path(request)), "source": str(request.manifest_path)},
        {"path": str(_stage_backup_path(request)), "source": str(request.private_stage_root)},
        {"path": str(_barrier_backup_path(request)), "source": str(barrier_path(request))},
    ]
    postchecks = [
        "actor_clean_head_origin",
        "manifest_digest_actor_head_generation",
        "private_stage_readiness_and_barrier",
        "queue_preserved" if request.preserved_run_ids else "queue_empty",
        "capacity_receipt_payload_stop_loss_pass",
    ]
    queue_snapshot_digest = _queue_snapshot_digest(request.queue_root)
    plan_authority = _plan_authority_payload(
        request,
        target_manifest=target_manifest,
        queue_identity_snapshot=queue_identity_snapshot,
        queue_snapshot_digest=queue_snapshot_digest,
    )
    plan: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "regression_id": REGRESSION_ID,
        "status": "READY_TO_APPLY",
        "source_repo": str(request.source_repo),
        "target_actor_sha": request.source_sha,
        "expected_current_actor_sha": request.expected_current_actor_sha,
        "expected_origin": request.expected_origin,
        "actor_root": str(request.actor_root),
        "manifest_path": str(request.manifest_path),
        "target_manifest_digest": target_manifest["manifest_digest"],
        "private_stage_root": str(request.private_stage_root),
        "ordered_states": list(ORDERED_STATES),
        "write_set": write_set,
        "backup_set": backup_set,
        "rollback_order": ["STAGE_INSTALLED", "MANIFEST_WRITTEN", "ACTOR_PROMOTED"],
        "postchecks": postchecks,
        "authorization_digest": request.authorization_digest,
        "capacity_receipt_path": str(request.capacity_receipt_path),
        "capacity_receipt_digest": request.capacity_receipt_digest,
        "correlation_id": request.correlation_id,
        "preserved_run_ids": list(request.preserved_run_ids),
        "queue_identity_snapshot": queue_identity_snapshot,
        "queue_snapshot_digest": queue_snapshot_digest,
        "git_tag_policy": PROMOTION_GIT_TAG_POLICY,
        "plan_authority": plan_authority,
    }
    plan["plan_digest"] = _json_digest(plan_authority)
    return plan


def plan_promotion(request: PromotionRequest) -> dict[str, Any]:
    return _plan_payload(request)


def _rollback_targets(request: PromotionRequest) -> dict[str, tuple[Path, Path]]:
    return {
        "stage": (request.private_stage_root, _stage_backup_path(request)),
        "barrier": (barrier_path(request), _barrier_backup_path(request)),
        "manifest": (request.manifest_path, _manifest_backup_path(request)),
        "actor": (request.actor_root, _actor_backup_path(request)),
    }


def _rollback_fingerprint(path: Path, name: str) -> dict[str, Any] | None:
    """比對原始 bytes/mode；rename 原件另綁 inode，manifest copy 綁內容。"""
    if path.is_symlink():
        raise PromotionError("rollback root is a symlink")
    if not path.exists():
        return None
    info = path.stat()
    kind = "directory" if path.is_dir() else "file"
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise PromotionError("rollback root type is invalid")
    entries = []
    for item in [path, *sorted(path.rglob("*"))] if path.is_dir() else [path]:
        mode = item.lstat().st_mode
        if stat.S_ISLNK(mode):
            body = os.readlink(item)
        elif stat.S_ISREG(mode):
            body = hashlib.sha256(item.read_bytes()).hexdigest()
        elif stat.S_ISDIR(mode):
            body = None
        else:
            raise PromotionError("rollback tree entry type is invalid")
        entries.append([str(item.relative_to(path)), mode, body])
    result = {"kind": kind, "mode": stat.S_IMODE(info.st_mode), "digest": _json_digest({"entries": entries})}
    if name != "manifest":
        result.update(device=info.st_dev, inode=info.st_ino)
    return result


def _rollback_record(request: PromotionRequest) -> dict[str, Any]:
    originals = {
        name: {"path": str(path), "fingerprint": _rollback_fingerprint(path, name)}
        for name, (path, _backup) in _rollback_targets(request).items()
    }
    return {"originals": originals, "originals_digest": _json_digest(originals), "mutation_started": []}


def _mutation_intent(request: PromotionRequest, receipt: dict[str, Any], *names: str) -> None:
    """在可能部分成功的原件寫入前持久化 intent，不以 coarse state 猜副作用。"""
    receipt["rollback"]["mutation_started"].extend(names)
    _write_json(receipt_path(request), receipt)


def _new_receipt(
    request: PromotionRequest,
    plan: dict[str, Any],
    state: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "regression_id": REGRESSION_ID,
        "created_at": _utc_now(),
        "updated_at": _utc_now(),
        "state": state,
        "plan_digest": plan["plan_digest"],
        "authorization_digest": request.authorization_digest,
        "capacity_receipt_digest": request.capacity_receipt_digest,
        "correlation_id": request.correlation_id,
        "target_manifest_digest": plan["target_manifest_digest"],
        "target_actor_sha": request.source_sha,
        "history": [{"state": state, "sampled_at": _utc_now()}],
        "rollback": _rollback_record(request),
    }


def _record_state(
    request: PromotionRequest,
    receipt: dict[str, Any],
    state: str,
    **extra: Any,
) -> None:
    receipt["state"] = state
    receipt["updated_at"] = _utc_now()
    receipt.update(extra)
    receipt.setdefault("history", []).append({"state": state, "sampled_at": _utc_now()})
    _write_json(receipt_path(request), receipt)


def load_receipt(request: PromotionRequest) -> dict[str, Any]:
    return _read_json(receipt_path(request))


def _ensure_no_existing_transaction(request: PromotionRequest) -> None:
    if receipt_path(request).exists():
        raise PromotionError("existing transaction requires status, rollback, or finalize")


def _prepare_rollback_bundle(request: PromotionRequest) -> None:
    bundle = rollback_bundle_path(request)
    if bundle.exists():
        raise PromotionError("rollback bundle already exists")
    bundle.mkdir(parents=True)
    if request.manifest_path.exists():
        backup = _manifest_backup_path(request)
        backup.write_bytes(request.manifest_path.read_bytes())
        backup.chmod(stat.S_IMODE(request.manifest_path.stat().st_mode))
    if request.private_stage_root.exists():
        os.replace(request.private_stage_root, _stage_backup_path(request))
    if barrier_path(request).exists():
        os.replace(barrier_path(request), _barrier_backup_path(request))


def _promote_actor(request: PromotionRequest) -> None:
    stage = request.transaction_root / "actor.stage"
    if stage.exists():
        shutil.rmtree(stage)
    subprocess.run(
        ["git", "clone", "-q", "--no-checkout", str(request.source_repo), str(stage)],
        check=True,
    )
    _git(stage, "checkout", "-q", "--detach", request.source_sha)
    _git(stage, "remote", "set-url", "origin", request.expected_origin)
    _validate_git_identity(
        repo=stage,
        expected_sha=request.source_sha,
        expected_origin=request.expected_origin,
        label="staged actor",
    )
    os.replace(request.actor_root, _actor_backup_path(request))
    os.replace(stage, request.actor_root)


def _write_runtime_manifest(request: PromotionRequest) -> dict[str, Any]:
    manifest = _target_manifest(request)
    runtime_manifest.write_manifest(request.manifest_path, manifest)
    return manifest


def _install_private_stage(request: PromotionRequest, manifest: dict[str, Any]) -> None:
    ready_root = request.private_stage_root / "readiness" / request.target_generation
    ready_root.mkdir(parents=True)
    for label in runtime_manifest.SERVICE_LABELS:
        runtime_manifest.write_readiness_ack(ready_root, manifest, label)
    runtime_manifest.activate_barrier(barrier_path(request), ready_root, manifest)


def _postcheck(
    request: PromotionRequest,
    manifest: dict[str, Any],
    plan: dict[str, Any],
) -> None:
    _validate_git_identity(
        repo=request.actor_root,
        expected_sha=request.source_sha,
        expected_origin=request.expected_origin,
        label="promoted actor",
    )
    loaded = runtime_manifest.load_manifest(
        request.manifest_path,
        manifest["manifest_digest"],
        expected_python_executable=request.target_python_executable,
        expected_uv_executable=request.target_uv_executable,
    )
    if (
        loaded.get("actor_head") != request.source_sha
        or loaded.get("generation") != request.target_generation
    ):
        raise PromotionError("target manifest postcheck failed")
    ready_root = request.private_stage_root / "readiness" / request.target_generation
    runtime_manifest.validate_barrier(barrier_path(request), manifest)
    if any(
        not (ready_root / f"{label}.json").is_file()
        for label in runtime_manifest.SERVICE_LABELS
    ):
        raise PromotionError("private stage readiness postcheck failed")
    _validate_capacity_receipt(request)
    if _queue_identity_snapshot(request) != plan["queue_identity_snapshot"]:
        raise PromotionError("queue identity changed during promotion")
    if _queue_snapshot_digest(request.queue_root) != plan["queue_snapshot_digest"]:
        raise PromotionError("queue changed during promotion")


def _restore_manifest(request: PromotionRequest) -> None:
    backup = _manifest_backup_path(request)
    descriptor, name = tempfile.mkstemp(dir=request.manifest_path.parent, prefix=".manifest-restore-")
    os.close(descriptor)
    temporary = Path(name)
    try:
        shutil.copy2(backup, temporary)
        os.replace(temporary, request.manifest_path)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_stage(request: PromotionRequest, *, stage: bool = True, barrier: bool = True) -> None:
    if stage:
        if request.private_stage_root.exists():
            shutil.rmtree(request.private_stage_root)
        os.replace(_stage_backup_path(request), request.private_stage_root)
    if barrier:
        barrier_path(request).unlink(missing_ok=True)
        os.replace(_barrier_backup_path(request), barrier_path(request))


def _restore_actor(request: PromotionRequest) -> None:
    if request.actor_root.exists():
        shutil.rmtree(request.actor_root)
    os.replace(_actor_backup_path(request), request.actor_root)


def _rollback_from_state(
    request: PromotionRequest, state: str, *, original_error: Exception | None = None,
) -> None:
    receipt = load_receipt(request)
    _assert_receipt_matches(request, receipt, None)
    record = receipt.get("rollback")
    targets = _rollback_targets(request)
    if not isinstance(record, dict) or set(record) != {"originals", "originals_digest", "mutation_started"}:
        raise PromotionError("rollback record is missing or invalid")
    originals, started = record["originals"], record["mutation_started"]
    if (not isinstance(originals, dict) or set(originals) != set(targets)
            or _json_digest(originals) != record["originals_digest"]
            or not isinstance(started, list) or any(type(name) is not str or name not in targets for name in started)
            or len(started) != len(set(started))):
        raise PromotionError("rollback record integrity mismatch")
    actions = []
    # 完整驗證記錄與所有實體來源後才允許任何刪除或還原。
    for name, (path, backup) in targets.items():
        entry = originals[name]
        if not isinstance(entry, dict) or set(entry) != {"path", "fingerprint"} or entry["path"] != str(path):
            raise PromotionError("rollback recorded path mismatch")
        expected = entry["fingerprint"]
        keys = {"kind", "mode", "digest"} | ({"device", "inode"} if name != "manifest" else set())
        if expected is not None and (
            not isinstance(expected, dict) or set(expected) != keys
            or expected["kind"] != ("directory" if name in {"actor", "stage"} else "file")
            or type(expected["mode"]) is not int or not 0 <= expected["mode"] <= 0o7777
            or not isinstance(expected["digest"], str) or SHA256_PATTERN.fullmatch(expected["digest"]) is None
            or any(type(expected[key]) is not int or expected[key] < 0 for key in keys & {"device", "inode"})
        ):
            raise PromotionError("rollback original fingerprint is invalid")
        if name == "actor" and expected is None:
            raise PromotionError("rollback original actor is missing")
        if _rollback_fingerprint(path, name) == expected:
            continue
        if expected is None:
            if name not in started:
                raise PromotionError(f"rollback mutation was not recorded: {name}")
        elif _rollback_fingerprint(backup, name) != expected or (name == "manifest" and name not in started):
            raise PromotionError(f"rollback backup is incomplete or unowned: {name}")
        actions.append((name, expected))
    # 首次恢復副作用前持久標記；中止後禁止 finalize，仍可依實體證據重試。
    if original_error is not None:
        receipt.setdefault("error", str(original_error))
    _record_state(request, receipt, state, rollback_status="ROLLBACK_IN_PROGRESS",
                  state_before_rollback=state)
    errors = []
    for name, expected in actions:
        try:
            if expected is None:
                path = targets[name][0]
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            elif name == "manifest":
                _restore_manifest(request)
            elif name == "actor":
                _restore_actor(request)
            else:
                _restore_stage(request, stage=name == "stage", barrier=name == "barrier")
        except Exception as error:
            errors.append(f"{name}: {type(error).__name__}: {error}")
    for name, (path, _backup) in targets.items():
        try:
            if _rollback_fingerprint(path, name) != originals[name]["fingerprint"]:
                errors.append(f"{name}: restored identity/bytes mismatch")
        except Exception as error:
            errors.append(f"{name}: verification: {type(error).__name__}: {error}")
    if errors:
        raise PromotionError("; ".join(errors))


def _rollback_failed(
    request: PromotionRequest, receipt: dict[str, Any], state: str,
    original_error: Exception, restore_error: Exception,
) -> None:
    """即使寫 receipt 再次失敗，也保留原 promotion exception 與恢復錯誤。"""
    detail = f"{type(restore_error).__name__}: {restore_error}"
    try:
        _record_state(request, receipt, state, rollback_status="ROLLBACK_FAILED",
                      state_before_rollback=state, error=receipt.get("error", str(original_error)),
                      rollback_error=detail)
    except Exception as receipt_error:
        detail += f"; receipt: {type(receipt_error).__name__}: {receipt_error}"
    raise PromotionError(f"ROLLBACK_FAILED: {original_error}; restore: {detail}") from original_error


def _assert_receipt_matches(
    request: PromotionRequest,
    receipt: dict[str, Any],
    expected_plan_digest: str | None,
) -> None:
    if receipt.get("authorization_digest") != request.authorization_digest:
        raise PromotionError("authorization digest mismatch")
    if receipt.get("correlation_id") != request.correlation_id:
        raise PromotionError("correlation mismatch")
    if expected_plan_digest is not None and receipt.get("plan_digest") != expected_plan_digest:
        raise PromotionError("plan digest mismatch")


def apply_promotion(
    request: PromotionRequest,
    *,
    expected_plan_digest: str,
    failure_injection: str | None = None,
    stop_after_state: str | None = None,
) -> dict[str, Any]:
    _ensure_no_existing_transaction(request)
    plan = _plan_payload(request)
    if plan["plan_digest"] != expected_plan_digest:
        raise PromotionError("plan digest mismatch")
    request.transaction_root.mkdir(parents=True)
    receipt = _new_receipt(request, plan, "PREPARED")
    _write_json(receipt_path(request), receipt)
    state_before_rollback = "PREPARED"
    try:
        _prepare_rollback_bundle(request)
        if failure_injection == "actor":
            raise PromotionError("injected actor failure")
        _mutation_intent(request, receipt, "actor")
        _promote_actor(request)
        state_before_rollback = "ACTOR_PROMOTED"
        _record_state(request, receipt, "ACTOR_PROMOTED")
        if stop_after_state == "ACTOR_PROMOTED":
            raise PromotionCrashStop("stopped after ACTOR_PROMOTED")
        if failure_injection == "manifest":
            raise PromotionError("injected manifest failure")
        _mutation_intent(request, receipt, "manifest")
        manifest = _write_runtime_manifest(request)
        state_before_rollback = "MANIFEST_WRITTEN"
        _record_state(request, receipt, "MANIFEST_WRITTEN")
        if stop_after_state == "MANIFEST_WRITTEN":
            raise PromotionCrashStop("stopped after MANIFEST_WRITTEN")
        if failure_injection == "stage":
            raise PromotionError("injected stage failure")
        _mutation_intent(request, receipt, "stage", "barrier")
        _install_private_stage(request, manifest)
        state_before_rollback = "STAGE_INSTALLED"
        _record_state(request, receipt, "STAGE_INSTALLED")
        if stop_after_state == "STAGE_INSTALLED":
            raise PromotionCrashStop("stopped after STAGE_INSTALLED")
        if failure_injection == "postcheck":
            raise PromotionError("injected postcheck failure")
        _postcheck(request, manifest, plan)
        _record_state(
            request,
            receipt,
            "POSTCHECK_PASSED",
            target_manifest_digest=manifest["manifest_digest"],
        )
        return {
            "status": "POSTCHECK_PASSED",
            "plan_digest": plan["plan_digest"],
            "target_manifest_digest": manifest["manifest_digest"],
            "rollback_bundle": str(rollback_bundle_path(request)),
        }
    except PromotionCrashStop:
        raise
    except Exception as error:
        try:
            _rollback_from_state(request, state_before_rollback, original_error=error)
            _record_state(
                request, receipt, "ROLLED_BACK", state_before_rollback=state_before_rollback,
                error=str(error), rollback_status="ROLLBACK_COMPLETE",
            )
        except Exception as restore_error:
            _rollback_failed(request, receipt, state_before_rollback, error, restore_error)
        raise PromotionError(f"ROLLBACK_COMPLETE: {error}") from error


def status_promotion(request: PromotionRequest) -> dict[str, Any]:
    path = receipt_path(request)
    if not path.exists():
        return {"status": "NOT_STARTED", "state": "NOT_STARTED"}
    receipt = _read_json(path)
    state = str(receipt.get("state", "UNKNOWN"))
    return {
        "status": "BLOCKED" if receipt.get("rollback_status") in {"ROLLBACK_FAILED", "ROLLBACK_IN_PROGRESS"} else "PASS",
        "state": state,
        "plan_digest": receipt.get("plan_digest"),
        "correlation_id": receipt.get("correlation_id"),
        "rollback_required": state
        in {"PREPARED", "ACTOR_PROMOTED", "MANIFEST_WRITTEN", "STAGE_INSTALLED", "POSTCHECK_PASSED"},
        "audit_receipt_exists": path.exists(),
        "rollback_bundle_exists": rollback_bundle_path(request).exists(),
    }


def rollback_promotion(
    request: PromotionRequest,
    *,
    expected_plan_digest: str | None = None,
) -> dict[str, Any]:
    receipt = load_receipt(request)
    _assert_receipt_matches(request, receipt, expected_plan_digest)
    state = str(receipt.get("state", "UNKNOWN"))
    if state in {"COMMITTED", "ROLLED_BACK"}:
        raise PromotionError(f"transaction is already {state}")
    try:
        _rollback_from_state(request, state)
        _record_state(
            request, receipt, "ROLLED_BACK", state_before_rollback=state,
            rollback_status="ROLLBACK_COMPLETE",
        )
    except Exception as error:
        _rollback_failed(request, receipt, state, error, error)
    return {"status": "ROLLED_BACK", "plan_digest": receipt["plan_digest"]}


def _finalize_directory_identity(path: Path) -> dict[str, Any]:
    _canonical_existing_dir(path, "finalize directory")
    info = path.stat()
    if info.st_uid != os.getuid():
        raise PromotionError("finalize directory owner mismatch")
    return {"path": str(path), "device": info.st_dev, "inode": info.st_ino}


def _sync_finalize_receipt(request: PromotionRequest) -> None:
    """只在 finalize 接點同步終態與目錄，不改其他 receipt writer 的語意。"""
    for path in (receipt_path(request), request.transaction_root):
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def finalize_promotion(
    request: PromotionRequest,
    *,
    expected_plan_digest: str | None = None,
) -> dict[str, Any]:
    receipt = load_receipt(request)
    _assert_receipt_matches(request, receipt, expected_plan_digest)
    if receipt.get("state") not in {"POSTCHECK_PASSED", "COMMITTED"}:
        raise PromotionError("finalize requires POSTCHECK_PASSED")
    if "rollback_status" in receipt:
        raise PromotionError("finalize is forbidden after rollback has started")
    if (receipt.get("target_actor_sha") != request.source_sha
            or receipt.get("target_manifest_digest") != _target_manifest(request)["manifest_digest"]):
        raise PromotionError("finalize target identity mismatch")
    transaction_identity = _finalize_directory_identity(request.transaction_root)
    path = receipt_path(request)
    if path.is_symlink() or not path.is_file():
        raise PromotionError("finalize receipt path identity mismatch")
    record = receipt.get("rollback", {})
    if not isinstance(record, dict):
        raise PromotionError("finalize rollback record is invalid")
    originals = record.get("originals", {})
    targets = _rollback_targets(request)
    if (not isinstance(originals, dict) or set(originals) != set(targets)
            or record.get("originals_digest") != _json_digest(originals)
            or any(not isinstance(originals[name], dict)
                   or originals[name].get("path") != str(target)
                   for name, (target, _) in targets.items())):
        raise PromotionError("finalize rollback path identity mismatch")
    bundle = rollback_bundle_path(request)
    history = receipt.get("history", [])
    if not isinstance(history, list) or any(not isinstance(entry, dict) for entry in history):
        raise PromotionError("finalize history is invalid")
    if receipt["state"] == "POSTCHECK_PASSED":
        if not bundle.exists():
            raise PromotionError("rollback bundle is missing")
        bundle_identity = _finalize_directory_identity(bundle)
        started = record.get("mutation_started")
        if (not history or history[-1].get("state") != "POSTCHECK_PASSED"
                or not isinstance(started, list) or any(not isinstance(name, str) for name in started)
                or len(started) != len(targets) or set(started) != set(targets)):
            raise PromotionError("finalize requires completed postcheck and owned bundle")
        expected_entries = set()
        for name, (_, backup) in targets.items():
            expected = originals[name].get("fingerprint")
            if _rollback_fingerprint(backup, name) != expected or (name == "actor" and expected is None):
                raise PromotionError("finalize rollback bundle is incomplete or unowned")
            if expected is not None:
                expected_entries.add(backup.name)
        if {entry.name for entry in bundle.iterdir()} != expected_entries:
            raise PromotionError("finalize rollback bundle contains unowned entries")
        # 沿用終態；此 receipt 同時保留驗收來源與 cleanup 的 inode authority。
        _record_state(request, receipt, "COMMITTED", rollback_bundle_finalized=False,
                      finalize={"transaction": transaction_identity, "bundle": bundle_identity})
    else:
        finalization = receipt.get("finalize")
        if (not isinstance(finalization, dict)
                or finalization.get("transaction") != transaction_identity
                or not isinstance(finalization.get("bundle"), dict)
                or finalization["bundle"].get("path") != str(bundle)
                or type(receipt.get("rollback_bundle_finalized")) is not bool
                or len(history) < 2
                or [entry.get("state") for entry in history[-2:]] != ["POSTCHECK_PASSED", "COMMITTED"]):
            raise PromotionError("finalize COMMITTED receipt lacks verified cleanup authority")
        if bundle.exists() or bundle.is_symlink():
            if (receipt["rollback_bundle_finalized"]
                    or _finalize_directory_identity(bundle) != finalization["bundle"]):
                raise PromotionError("finalize bundle path identity mismatch")
    # 包含 replace 後拋錯的重試：每次刪除前都重新確認 receipt 與 parent 已耐久。
    _sync_finalize_receipt(request)
    if bundle.exists():
        shutil.rmtree(bundle)
    if not receipt["rollback_bundle_finalized"]:
        receipt["rollback_bundle_finalized"] = True
        receipt["updated_at"] = _utc_now()
        _write_json(path, receipt)
        _sync_finalize_receipt(request)
    return {"status": "COMMITTED", "plan_digest": receipt["plan_digest"]}


# Publisher／Guard 交接只延伸既有 promotion 入口；不改七服務交易與回退語意。
@dataclass(frozen=True)
class PublisherGuardRequest:
    source_repo: Path
    expected_remote: str
    remote_ref: str
    before_sha: str
    target_sha: str
    old_manifest_path: Path
    new_manifest_path: Path
    staged_plists: tuple[Path, ...]
    launch_agents_dir: Path
    transaction_root: Path
    capacity_receipt_path: Path
    capacity_receipt_digest: str
    lock_budget_seconds: float = 60.0
    command_timeout_seconds: float = 5.0
    health_timeout_seconds: float = 30.0
    push_source: bool = False
    release_tag: str | None = None
    controlled_quiesce: bool = False
    capacity_stop_handoff: bool = False
    attended_capacity_window: str | None = None


@dataclass(frozen=True)
class PublisherGuardQuiesceRequest:
    source_repo: Path
    expected_remote: str
    old_manifest_path: Path
    launch_agents_dir: Path
    transaction_root: Path
    capacity_receipt_path: Path
    capacity_receipt_digest: str
    wait_timeout_seconds: float = 300.0
    lock_budget_seconds: float = 60.0
    command_timeout_seconds: float = 5.0
    admission_mode: str = "passive"
    capacity_stop_handoff: bool = False
    attended_capacity_window: str | None = None

    # pre-candidate 不接受虛構的 target／before SHA，也不能選別的 branch。
    remote_ref = "refs/heads/main"
    release_tag = None


PUBGUARD_LABELS = (
    "com.pantheon.agy-content-publisher",
    "com.pantheon.content-capacity-guard",
)


def _pg_activation():
    from scripts import pantheon_runtime_activation
    return pantheon_runtime_activation


def _pg_require(value: bool, reason: str) -> None:
    if not value:
        raise PromotionError(reason)


def _pg_receipt_path(request: PublisherGuardRequest) -> Path:
    return request.transaction_root / "publisher-guard-receipt.json"


def _pg_save(request: PublisherGuardRequest, receipt: dict[str, Any]) -> None:
    checkpoint = getattr(request, 'retired_checkpoint', None)
    if checkpoint is not None:
        receipt['resources_last'] = checkpoint()
    receipt["updated_at"] = _utc_now()
    if checkpoint is not None and receipt.get('kind') == 'retired-actor-preservation':
        _pg_require(type(request.retired_control_bound) is int
                    and len(json.dumps(receipt).encode()) <= request.retired_control_bound, 'retired original control reservation exhausted')
    if checkpoint is None:
        _pg_activation()._write_private_json(_pg_receipt_path(request), receipt)
    else:
        _pg_activation()._write_private_json(_pg_receipt_path(request), receipt, checkpoint=checkpoint)


def _pg_event(request, receipt, action, *, _defer_write=False, **details):
    event = {"action": action, "intent_at": _utc_now(), "outcome": "INTENT", **details}
    if getattr(request, 'retired_checkpoint', None) is not None and action == 'retired-remove':
        receipt['remove_event'] = event
    else:
        receipt.setdefault("events", []).append(event)
    if not _defer_write:
        _pg_save(request, receipt)
    return event


def _pg_finish(request, receipt, event, *, _defer_write=False, **details):
    event.update(outcome="READBACK", finished_at=_utc_now(), **details)
    if not _defer_write:
        _pg_save(request, receipt)


_PG_INTERRUPT_STATE = ContextVar("publisher_guard_interrupt_state", default=None)


@contextmanager
def _pg_command_spawn_window():
    """只延後 watchdog 的第一次訊號，不改子程序的 OS 訊號遮罩。"""
    state = _PG_INTERRUPT_STATE.get()
    if state is None:
        yield None
        return
    state["depth"] += 1
    try:
        yield state
    finally:
        state["depth"] -= 1
        if state["depth"] == 0 and state["pending"] is not None:
            signum, state["pending"] = state["pending"], None
            raise PromotionError(f"controller interrupted: {signal.Signals(signum).name}")


class _PublisherGuardCommands:
    """每個控制子程序均獨立 process group；注入 runner 僅供離線 unit。"""
    def __init__(self, request, receipt=None, runner=None):
        self.request, self.receipt, self.runner = request, receipt, runner
        self.deadline = time.monotonic() + 1500

    def __call__(self, argv):
        argv = list(map(str, argv))
        if argv[0] == "launchctl":
            argv[0] = "/bin/launchctl"
        command_budget = self.request.command_timeout_seconds
        # 完整歷史的唯讀完整性檢查在外接碟實測曾需 143.6 秒；其他控制命令維持原預算。
        if (len(argv) == 12 and argv[:8] == ["/usr/bin/git", "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "credential.helper=", "-C"]
                and argv[9:] == ["fsck", "--full", "--no-reflogs"]):
            command_budget = 240
        timeout = min(command_budget, self.deadline - time.monotonic())
        _pg_require(timeout > 0, "controller deadline exceeded")
        event = None
        process = None
        spawn_attempted = False
        try:
            if self.runner is not None:
                if self.receipt is not None:
                    event = _pg_event(self.request, self.receipt, "command", argv=argv,
                                      child_terminal=False, group_terminal=False)
                result = self.runner(argv, timeout=timeout)
            else:
                # 不繼承 EX FD；git 不啟用 hook、prompt、pager 或自訂傳輸命令。
                environment = {key: value for key, value in os.environ.items()
                               if not key.startswith(("GIT_", "PANTHEON_RUNTIME_"))}
                environment.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1",
                                   GIT_CONFIG_GLOBAL="/dev/null", GIT_OPTIONAL_LOCKS="0", LC_ALL="C",
                                   GIT_CONFIG_COUNT="3", GIT_CONFIG_KEY_0="core.hooksPath",
                                   GIT_CONFIG_VALUE_0="/dev/null", GIT_CONFIG_KEY_1="core.fsmonitor",
                                   GIT_CONFIG_VALUE_1="false", GIT_CONFIG_KEY_2="credential.helper",
                                   GIT_CONFIG_VALUE_2="")
                if self.request.release_tag is not None and argv == _pg_release_push_arguments(self.request):
                    # 僅此已封定的正式 atomic release push 恢復 repository 正常 hook。
                    environment.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="core.fsmonitor",
                                       GIT_CONFIG_VALUE_0="false", GIT_CONFIG_KEY_1="credential.helper",
                                       GIT_CONFIG_VALUE_1="")
                    environment.pop("GIT_CONFIG_KEY_2", None)
                    environment.pop("GIT_CONFIG_VALUE_2", None)
                with tempfile.TemporaryFile(dir=self.request.transaction_root.parent) as stdout, \
                        tempfile.TemporaryFile(dir=self.request.transaction_root.parent) as stderr:
                    try:
                        # 未啟動與已封印 PID 分開；hard crash 的未定事件仍拒絕。
                        with _pg_command_spawn_window() as deferred:
                            if self.receipt is not None:
                                event = _pg_event(self.request, self.receipt, "command", argv=argv,
                                                  child_terminal=False, group_terminal=False, _defer_write=True)
                                _pg_save(self.request, self.receipt)
                            if deferred is None or deferred["pending"] is None:
                                spawn_attempted = True
                                process = subprocess.Popen(argv, stdout=stdout, stderr=stderr, env=environment,
                                                           start_new_session=True, close_fds=True)
                                if event is not None:
                                    event.update(pid=process.pid, pgid=process.pid)
                                    _pg_save(self.request, self.receipt)
                        code = process.wait(timeout=timeout)
                    finally:
                        # timeout、signal、正常退出有殘留後代皆須終止整組並取證。
                        if process is not None:
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            process.wait(timeout=2)
                    stdout.seek(0)
                    stderr.seek(0)
                    # 實測完整 actor 的 ls-files 超過 1 MiB；metadata 仍限 4 MiB，其他命令維持原界限。
                    stdout_limit = (4 if argv[0] == "/usr/bin/git" and "ls-files" in argv else 1) * 1024 * 1024
                    output, diagnostics = stdout.read(stdout_limit + 1), stderr.read(65537)
                    _pg_require(len(output) <= stdout_limit and len(diagnostics) <= 65536,
                                "command output exceeded bound; observation UNKNOWN")
                    result = subprocess.CompletedProcess(argv, code,
                        output.decode(errors="replace"), diagnostics.decode(errors="replace"))
                terminal_deadline = time.monotonic() + 1
                while True:
                    try:
                        os.killpg(process.pid, 0)
                    except ProcessLookupError:
                        break
                    _pg_require(time.monotonic() < terminal_deadline, "child process group terminal UNKNOWN")
                    time.sleep(0.01)
            if event is not None:
                _pg_finish(self.request, self.receipt, event, returncode=result.returncode,
                           stdout=result.stdout, stderr=result.stderr,
                           child_terminal=True, group_terminal=True,
                           unit_runner=self.runner is not None)
            return result
        except BaseException as error:
            if event is not None:
                terminal = self.runner is not None or (process is not None and process.poll() is not None)
                group_terminal = False
                if process is not None:
                    try:
                        os.killpg(process.pid, 0)
                    except ProcessLookupError:
                        group_terminal = True
                not_spawned = self.runner is None and not spawn_attempted and process is None
                event.update(outcome="NOT_SPAWNED" if not_spawned else "UNKNOWN",
                             error=f"{type(error).__name__}: {error}",
                             child_terminal=terminal,
                             group_terminal=group_terminal or self.runner is not None)
                if not_spawned:
                    event["spawn_attempted"] = False
                _pg_save(self.request, self.receipt)
            raise


def _pg_git(commands, repo: Path, *args: str) -> str:
    result = commands(["/usr/bin/git", "-c", "core.hooksPath=/dev/null",
                       "-c", "core.fsmonitor=false", "-c", "credential.helper=",
                       "-C", str(repo), *args])
    _pg_require(result.returncode == 0, f"git readback failed: {args[0]}")
    return result.stdout.strip()


def _pg_load_manifest(path, commands, expected_digest=None):
    """沿既有 validate CLI；其 Git 後代也受同一 process group 與 deadline 約束。"""
    raw = _pg_activation().load_action_receipt(path)
    digest = expected_digest or raw.get("manifest_digest")
    _pg_require(isinstance(digest, str) and bool(SHA256_PATTERN.fullmatch(digest)), "manifest digest invalid")
    result = commands([str(Path(sys.executable).resolve()), "-B", str(Path(runtime_manifest.__file__).resolve()),
                       "validate", "--manifest", str(path), "--expected-digest", digest])
    _pg_require(result.returncode == 0, "bounded manifest validation failed")
    _pg_require(json.loads(result.stdout) == {"status": "PASS", **raw}, "manifest validation readback mismatch")
    return raw


def _pg_validate_push_source(request, commands):
    """推送只用 source 的已核准 origin；禁止隱含 push URL、tag 與 submodule 擴張。"""
    for options in (("--all",), ("--push", "--all")):
        _pg_require(_pg_git(commands, request.source_repo, "remote", "get-url", *options, "origin")
                    == request.expected_remote, "source effective push origin mismatch")
    _pg_require(_pg_git(commands, request.source_repo, "rev-parse", request.target_sha + "^{commit}")
                == request.target_sha, "source target commit unavailable")
    _pg_git(commands, request.source_repo, "merge-base", "--is-ancestor", request.before_sha, request.target_sha)
    if request.release_tag is not None:
        return _pg_validate_release(request, commands)


def _pg_release_push_arguments(request):
    tag = f"refs/tags/{request.release_tag}"
    return ["/usr/bin/git", "-c", "core.fsmonitor=false", "-c", "credential.helper=",
            "-C", str(request.source_repo), "-c", "push.followTags=false", "-c", "push.recurseSubmodules=no",
            "-c", "remote.origin.mirror=false", "push", "--atomic", "origin",
            f"{request.remote_ref}:{request.remote_ref}", f"{tag}:{tag}"]


def _pg_validate_release(request, commands):
    """沿正式 release gate 封定 annotated tag；不以關閉 hook 的 Git 讀取冒充 gate。"""
    _pg_require(request.push_source is True and request.remote_ref == "refs/heads/main"
                and isinstance(request.release_tag, str)
                and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", request.release_tag), "release tag request invalid")
    version = json.loads(_pg_git(commands, request.source_repo, "show", request.target_sha + ":package.json"))["version"]
    _pg_require(request.release_tag == f"v{version}", "release tag differs from target package version")
    _pg_require(_pg_git(commands, request.source_repo, "rev-parse", request.remote_ref + "^{commit}")
                == request.target_sha, "release local main target mismatch")
    tag = f"refs/tags/{request.release_tag}"
    _pg_require(_pg_git(commands, request.source_repo, "cat-file", "-t", tag) == "tag",
                "release tag must be annotated")
    _pg_require(_pg_git(commands, request.source_repo, "rev-parse", tag + "^{commit}") == request.target_sha,
                "release tag target mismatch")
    tag_object = _pg_git(commands, request.source_repo, "rev-parse", tag)
    _pg_require(bool(SHA1_PATTERN.fullmatch(tag_object)), "release tag object invalid")
    target = _pg_load_manifest(request.new_manifest_path, commands)
    gate = commands([target["python_executable"], "-B", str(Path(target["actor_root"]) / "scripts/check_release_record.py"),
                     "--base-ref", request.before_sha, "--target-ref", request.target_sha, "--require-head-tag"])
    _pg_require(gate.returncode == 0, "release record gate failed")
    checked = json.loads(gate.stdout)
    _pg_require(checked.get("status") == "PASS" and checked.get("version") == version,
                "release record gate readback mismatch")
    remote = _pg_release_tag_proof(request, commands, tag, request.target_sha, allow_absent=True)
    _pg_require(remote is None or (remote["tag_kind"] == "annotated" and remote["tag_object_sha"] == tag_object),
                "release remote tag conflict")
    return {"tag_ref": tag, "tag_object_sha": tag_object, "tag_commit_sha": request.target_sha, "version": version}


def _pg_push_source(request, receipt, commands):
    """既有 EX 內只送一次；先證明子程序終態，再以 remote readback 裁決。"""
    runtime_manifest.assert_runtime_shutdown_lease(Path(receipt["plan"]["state_root"]))
    _pg_require(request.push_source is True and not any(event["action"] == "source-push"
                for event in receipt["events"]), "source push already attempted or not opted in")
    release = _pg_validate_push_source(request, commands)
    _pg_require(release == receipt["plan"].get("release"), "sealed release tag drift")
    intent = _pg_event(request, receipt, "source-push", source_repo=str(request.source_repo),
                       remote=request.expected_remote, ref=request.remote_ref,
                       before_sha=request.before_sha, target_sha=request.target_sha,
                       lease=receipt["lease"], **({"release": release} if release is not None else {}))
    error_text = None
    try:
        if release is None:
            _pg_git(commands, request.source_repo, "-c", "push.followTags=false",
                    "-c", "push.recurseSubmodules=no", "-c", "remote.origin.mirror=false",
                    "push", "--atomic", "origin", f"{request.target_sha}:{request.remote_ref}")
        else:
            pushed = commands(_pg_release_push_arguments(request))
            _pg_require(pushed.returncode == 0, "release atomic push returned nonzero")
    except Exception as error:
        error_text = f"{type(error).__name__}: {error}"
        receipt["errors"].append({"phase": "source-push", "error": error_text, "at": _utc_now()})
        intent["push_error"] = error_text
        _pg_save(request, receipt)
    # 包含 timeout／非零退出；無法證明 child/group terminal 就不讀 remote 或推進。
    _pg_resume_commands(request, receipt)
    intent["terminal_verified_at"] = _utc_now()
    _pg_save(request, receipt)
    remote = _pg_remote(request, commands, expected_release=receipt["plan"].get("release"))
    receipt["remote"] = remote
    _pg_finish(request, receipt, intent, remote=remote, push_error=error_text)
    _pg_require(remote["status"] == "TARGET", "source push remote OLD/UNKNOWN; no service mutation")
    return remote


def _pg_capacity_stop_source_proof(request, receipt, remote):
    """只對帳本收據已送命令；容量事故仍保留原本的零退出要求。"""
    events = receipt["events"]
    pushes = [row for row in events if row["action"] == "source-push"]
    release = receipt["plan"]["release"]
    _pg_require(len(pushes) == 1 and remote["status"] == "TARGET",
                "capacity stop handoff requires one owned atomic push to TARGET")
    _pg_require(remote.get("sha") == request.target_sha
                and remote.get("release_tag", {}).get("tag_kind") == "annotated"
                and all(remote["release_tag"].get(key) == release[key]
                        for key in ("tag_ref", "tag_object_sha", "tag_commit_sha")),
                "capacity stop atomic push remote UNKNOWN")
    push = pushes[0]
    _pg_require(push.get("target_sha") == request.target_sha and push.get("release") == release
                and push.get("source_repo") == str(request.source_repo) and push.get("ref") == request.remote_ref
                and push.get("before_sha") == request.before_sha and push.get("lease") == receipt["lease"],
                "capacity stop handoff push authority changed")
    expected = _pg_release_push_arguments(request)
    commands = [row for row in events[events.index(push) + 1:]
                if row["action"] == "command" and row.get("argv") == expected]
    _pg_require(len(commands) == 1, "capacity stop atomic push command UNKNOWN")
    command = commands[0]
    terminal = (command.get("child_terminal") is True and command.get("group_terminal") is True)
    confirmed = ((command.get("outcome") == "READBACK" and command.get("returncode") == 0 and terminal)
                 if request.capacity_stop_handoff else
                 terminal or command.get("terminal_revalidation", {}).get("group_absent") is True)
    _pg_require(confirmed, "capacity stop atomic push outcome UNKNOWN")
    if not request.capacity_stop_handoff and (push["outcome"] == "INTENT"
            or (push["outcome"] == "READBACK" and push["remote"].get("status") == "UNKNOWN")):
        runtime_manifest.assert_runtime_shutdown_lease(Path(receipt["plan"]["state_root"]))
        _pg_finish(request, receipt, push, remote=remote, remote_revalidation_before=push["remote"],
                   terminal_verified_at=push.get("terminal_verified_at") or _utc_now())
    _pg_require(push["outcome"] == "READBACK" and push["remote"] == remote,
                "capacity stop atomic push intent UNKNOWN")


def _pg_remote(request, commands, *, expected_release=None) -> dict[str, Any]:
    """只能以實際 ls-remote 分辨 OLD／TARGET；其他結果保留 UNKNOWN。"""
    try:
        output = _pg_git(commands, request.source_repo, "ls-remote", "--refs",
                         request.expected_remote, request.remote_ref)
        rows = [line.split() for line in output.splitlines()]
        if len(rows) != 1 or len(rows[0]) != 2 or rows[0][1] != request.remote_ref:
            raise PromotionError("remote ref ambiguous")
        sha = rows[0][0]
        status = "TARGET" if sha == request.target_sha else "OLD" if sha == request.before_sha else "UNKNOWN"
        if request.release_tag is not None:
            tag = f"refs/tags/{request.release_tag}"
            proof = _pg_release_tag_proof(request, commands, tag, request.target_sha, allow_absent=True)
            _pg_require(expected_release is not None and expected_release["tag_ref"] == tag
                        and (proof is not None or status != "TARGET") and (proof is None or
                        (proof["tag_kind"] == "annotated"
                         and proof["tag_object_sha"] == expected_release["tag_object_sha"])),
                        "release remote tag mismatch")
            return {"status": status, "sha": sha, "release_tag": proof}
        return {"status": status, "sha": sha}
    except Exception as error:
        return {"status": "UNKNOWN", "error": f"{type(error).__name__}: {error}"}


def _pg_observe(request, commands, labels):
    activation = _pg_activation()
    return {label: activation.observe_launchctl_service(label,
                request.launch_agents_dir / f"{label}.plist", runner=commands)
            for label in labels}


def _pg_target_labels(plan):
    """舊 pair receipt 沒有新欄位時，維持原來兩服務邊界。"""
    return tuple(plan.get("target_labels", PUBGUARD_LABELS))


def _pg_startup_semantics(payload):
    """只揭露 current/target 的啟動與批次差異，不替 operator 改設定。"""
    arguments = payload.get("ProgramArguments", [])
    flag = "--prefer-new-batch-size"
    index = arguments.index(flag) if flag in arguments else -1
    return {"RunAtLoad": payload.get("RunAtLoad", False), "StartInterval": payload.get("StartInterval"),
            "prefer_new_batch_size": arguments[index + 1] if 0 <= index < len(arguments) - 1 else None}


def _pg_previous_authorities(request, commands, current):
    """逐份封定 mixed previous；dormant metadata 不得取代現役 pair authority。"""
    activation = _pg_activation()
    result, manifests = {}, {}
    current_labels = runtime_manifest.activation_service_labels(current)
    for label in runtime_manifest.SERVICE_LABELS:
        path = request.launch_agents_dir / f"{label}.plist"
        payload = plistlib.loads(path.read_bytes())
        args = payload.get("ProgramArguments", [])
        separator = args.index("--")
        mode = "activation-only" if "--activation-only" in args[:separator] else "normal"
        receipt = runtime_manifest.plist_receipt(path, expected_activation_mode=mode)
        source = Path(payload["EnvironmentVariables"]["PANTHEON_RUNTIME_MANIFEST"])
        identity = activation.capture_file_identity(source)
        declared = {field: receipt[field] for field in runtime_manifest.PATH_FIELDS}
        for value in declared.values():
            root = Path(value)
            _pg_require(root.is_absolute() and root.resolve(strict=True) == root and root.is_dir(),
                        "previous declared root is not canonical")
        if label in current_labels:
            if source not in manifests:
                manifests[source] = _pg_load_manifest(source, commands, receipt["manifest_digest"])
            previous = manifests[source]
            _pg_require(previous == current and source == request.old_manifest_path and mode == "normal",
                        "current pair authority mismatch")
            for key, value in runtime_manifest.receipt_for_label(current, label).items():
                _pg_require(receipt.get(key) == value, f"current pair authority mismatch: {label} {key}")
            runtime_manifest.validate_barrier(
                Path(current["publisher_state_root"]) / f"four-lane-activation-{current['generation']}.barrier", current)
            if current_labels in (runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS):
                _pg_require(type(payload.get("StartInterval")) is int
                            and payload["StartInterval"] == (300 if label == PUBGUARD_LABELS[1] else 60)
                            and "KeepAlive" not in payload and payload.get("RunAtLoad") is True,
                            "current full normal schedule mismatch")
                if label == PUBGUARD_LABELS[0]:
                    runtime_manifest.publisher_plist_preflight(
                        current, path, require_no_exact_run_id=True, require_model_route_pin=False)
                    _pg_publisher_normal_contract(current, args)
                elif label == PUBGUARD_LABELS[1]:
                    _pg_guard_normal_contract(current, args)
                else:
                    _pg_producer_normal_contract(current, label, payload)
        # Dormant 的 env 是歷史宣告，不要求被覆寫的 reference 現在仍屬同代；兩者各自封存，絕不執行。
        barrier = Path(receipt["publisher_state_root"]) / f"four-lane-activation-{receipt['generation']}.barrier"
        _pg_require(args[4:12] == ["--barrier", str(barrier), "--expected-digest", receipt["manifest_digest"],
                                  "--manifest", str(source), "--service-label", label],
                    "previous wrapper authority mismatch")
        _pg_require(identity == activation.capture_file_identity(source), "previous manifest identity drift")
        result[label] = {"manifest": identity, "barrier_path": str(barrier),
                         "barrier": activation.capture_file_identity(barrier) if os.path.lexists(barrier) else None,
                         "activation_mode": mode, "declared_receipt": receipt, "process_roots": declared}
    return result


def _pg_check_previous(request, receipt, commands):
    """只重驗已封定 previous 與本交易 own 的 old/target 中間態，不猜測外部改動。"""
    plan = receipt["plan"]
    if _pg_target_labels(plan) == PUBGUARD_LABELS:
        return
    activation = _pg_activation()
    current_full = runtime_manifest.activation_service_labels(
        _pg_load_manifest(request.old_manifest_path, commands)) in (
            runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS)
    disabled = sorted(activation.read_disabled_service_labels(_pg_target_labels(plan), runner=commands))
    initial = set(plan["previous_disabled"])
    enabled_by_us = {event.get("label") for event in receipt["events"] if event["action"] == "enable-service"}
    _pg_require(set(disabled) <= initial and initial - set(disabled) <= enabled_by_us,
                "disabled service authority drift")
    for label, previous in plan["previous_authorities"].items():
        source = previous["manifest"]
        _pg_require(activation.capture_file_identity(Path(source["path"])) == source,
                    "previous manifest sealed identity drift")
        barrier = Path(previous["barrier_path"])
        actual = activation.capture_file_identity(barrier) if os.path.lexists(barrier) else None
        _pg_require(actual == previous["barrier"], "previous barrier sealed identity drift")
        for kind in ("manifest", "barrier"):
            identity = previous[kind]
            if identity is not None:
                backup = request.transaction_root / f"{label}.previous.{kind}.json"
                _pg_require(file_sha256(backup) == identity["sha256"], "previous authority recovery bytes changed")
        backup = request.transaction_root / f"{label}.previous.plist"
        _pg_require(file_sha256(backup) == plan["old_plists"][label]["sha256"], "previous recovery bytes changed")
        destination = request.launch_agents_dir / f"{label}.plist"
        digest = file_sha256(destination)
        old = digest == plan["old_plists"][label]["sha256"]
        _pg_require(old or (label in receipt["touched_labels"]
                    and digest == plan["staged_plists"][label]["sha256"]), "previous/target destination drift")
        if old and current_full:
            # 本交易已 bootout 但尚未 install 的服務可為 ABSENT；未觸碰者須仍在現役拓撲。
            allowed = ({"ABSENT"} if request.controlled_quiesce else
                       {"LOADED", "ABSENT"} if label in receipt["touched_labels"] else {"LOADED"})
            _pg_require(_pg_observe(request, commands, (label,))[label]["topology"] in allowed,
                        f"current full service topology drift: {label}")
        elif label not in PUBGUARD_LABELS and old:
            _pg_require(_pg_observe(request, commands, (label,))[label]["topology"] == "ABSENT",
                        f"dormant previous service unexpectedly loaded: {label}")
        elif old and label == PUBGUARD_LABELS[1] and label not in receipt["touched_labels"]:
            _pg_require(_pg_observe(request, commands, (label,))[label]["topology"] == "LOADED",
                        "current Guard topology drift")


def _pg_producer_normal_contract(manifest, label, payload):
    """只接受原四線 normal coordinator/runner，不以 aggregate metadata 取代 child 契約。"""
    child = payload["ProgramArguments"][17:]
    _pg_require(payload["EnvironmentVariables"].get("AGY_GEMINI_NEW_ONLY", "0") == "0",
                "four-lane producer cannot be new-only")
    prefix = [manifest["python_executable"], "-m"]
    if label == "com.pantheon.agy-gemini-coordinator":
        _pg_require(child[:3] == [*prefix, "scripts.agy_gemini_coordinator"],
                    "normal coordinator command mismatch")
        values = {"--repo-root": manifest["actor_root"], "--queue-root": manifest["queue_root"],
                  "--legacy-state-root": manifest["publisher_state_root"]}
        roots = {"--new-matrix-run-root", "--legacy-run-root"}
        switches = {"--new-matrix-sweep", "--legacy-sweep", "--lane-mode"}
        _pg_require(child[-1:] == ["cycle"], "normal coordinator terminal subcommand mismatch")
        parent_end = len(child) - 1
        seen, index = set(), 3
        locales = set()
        while index < parent_end:
            flag = child[index]
            if flag == "--new-matrix-locales":
                index += 1
                _pg_require(index < parent_end and child[index] in MATRIX_LOCALES
                            and child[index] not in locales, "normal coordinator locale invalid or duplicated")
                locales.add(child[index])
                index += 1
                continue
            _pg_require(flag not in seen and flag in (set(values) | roots | switches),
                        "normal coordinator flag forbidden or duplicated")
            seen.add(flag)
            index += 1
            if flag not in switches:
                _pg_require(index < parent_end, "normal coordinator value missing")
                value = child[index]
                _pg_require(value == values[flag] if flag in values else
                            Path(value).is_absolute() and Path(value).resolve() == Path(value),
                            "normal coordinator identity mismatch")
                index += 1
        _pg_require(seen == set(values) | roots | switches, "normal coordinator flags incomplete")
    else:
        lane = label.removeprefix("com.pantheon.agy-gemini-")
        _pg_require(lane in {"new", "rewrite", "i18n-new", "i18n-rewrite"} and child ==
                    [*prefix, "scripts.agy_gemini_runner", "--queue-root", str(Path(manifest["queue_root"]) / "lanes" / lane),
                     "--lane", lane, "process-once"], "normal lane command mismatch")


def _pg_coordinator_locale_connection(previous, target):
    """兩端已由原normal契約驗證；只容許cycle前固定中英pair的加入／移除。"""
    suffix = ["--new-matrix-locales", "zh-TW", "--new-matrix-locales", "en", "cycle"]
    for explicit, omitted in ((previous, target), (target, previous)):
        if (explicit[-5:] == suffix and "--new-matrix-locales" not in explicit[:-5]
                and omitted == explicit[:-5] + ["cycle"]):
            return True
    return False


def _pg_check_five(request, commands, plan):
    if _pg_target_labels(plan) == runtime_manifest.PUBLISHER_PAUSED_LABELS:
        # 暫停是本輪交易的必要前提；只讀核對，不接管或啟動 Publisher。
        label = PUBGUARD_LABELS[0]
        observed = _pg_observe(request, commands, (label,))
        _pg_require(observed[label]["topology"] == "ABSENT"
                    and _pg_activation().read_disabled_service_labels((label,), runner=commands) == {label},
                    "paused Publisher must remain ABSENT and disabled")
        _pg_require(_pg_activation().capture_file_identity(request.launch_agents_dir / f"{label}.plist")
                    == plan["paused_publisher"], "paused Publisher plist identity drift")
        return observed
    if _pg_target_labels(plan) != PUBGUARD_LABELS:
        return {}
    labels = tuple(label for label in runtime_manifest.SERVICE_LABELS if label not in PUBGUARD_LABELS)
    observed = _pg_observe(request, commands, labels)
    for label in labels:
        _pg_require(observed[label]["topology"] == "ABSENT", f"inactive service not absent: {label}")
        path = request.launch_agents_dir / f"{label}.plist"
        _pg_require(_pg_activation().capture_file_identity(path) == plan["five_plists"][label],
                    f"inactive plist changed: {label}")
    return observed


def _pg_publisher_normal_contract(manifest, arguments):
    """鎖住現役自然 tick 語意；僅額外允許明確選用兩篇 NEW 批次。"""
    child = arguments[17:]
    _pg_require(child[:3] == [manifest["python_executable"], "-m", "scripts.agy_content_publisher"],
                "normal Publisher command mismatch")
    expected = {
        "--repo-root": manifest["actor_root"], "--queue-root": manifest["queue_root"],
        "--state-root": manifest["publisher_state_root"], "--max-runs": "1",
        "--expected-repo-root": manifest["actor_root"], "--expected-queue-root": manifest["queue_root"],
        "--expected-state-root": manifest["publisher_state_root"], "--expected-runtime-sha": manifest["actor_head"],
        "--expected-runtime-digest": manifest["runtime_digest"], "--expected-push-mode": "push",
    }
    switches = {"--continuous-tick", "--include-rewrites", "--push"}
    required = set(expected) | switches
    expected["--prefer-new-batch-size"] = "2"
    seen = set()
    index = 3
    while index < len(child):
        flag = child[index]
        _pg_require(flag not in seen and flag in (set(expected) | switches),
                    "normal Publisher flag forbidden or duplicated")
        seen.add(flag)
        index += 1
        if flag in expected:
            _pg_require(index < len(child) and child[index] == expected[flag],
                        f"normal Publisher identity mismatch: {flag}")
            index += 1
    _pg_require(seen - {"--prefer-new-batch-size"} == required, "normal Publisher flags incomplete")


def _pg_guard_normal_contract(manifest, arguments):
    """Guard 只准完整、無重複且 manifest-bound 的正常 check，不接受 preflight。"""
    child = arguments[17:]
    _pg_require(child[:3] == [manifest["python_executable"], "-m", "scripts.pantheon_content_capacity_guard"]
                and child[-1:] == ["check"], "normal Guard command mismatch")
    expected = {"--queue-root": manifest["queue_root"], "--publisher-root": manifest["publisher_state_root"],
                "--log-root": manifest["log_root"],
                "--state-file": str(Path(manifest["queue_root"]) / "capacity-guard-state.json")}
    tail = child[3:-1]
    _pg_require(len(tail) == 2 * len(expected), "normal Guard flags incomplete")
    seen = set()
    for index in range(0, len(tail), 2):
        flag = tail[index]
        _pg_require(flag in expected and flag not in seen and tail[index + 1] == expected[flag],
                    "normal Guard flag forbidden, duplicated or identity mismatch")
        seen.add(flag)
    _pg_require(seen == set(expected), "normal Guard flags incomplete")


def _pg_capacity_receipt_identity(request):
    """沿用原容量 validator；只補原位檔案身分封印，不新增容量格式或政策。"""
    _pg_require(isinstance(request.capacity_receipt_path, Path)
                and isinstance(request.capacity_receipt_digest, str)
                and bool(SHA256_PATTERN.fullmatch(request.capacity_receipt_digest)),
                "capacity receipt path/digest required")
    activation = _pg_activation()
    try:
        before = activation.capture_file_identity(request.capacity_receipt_path, require_private=False)
    except activation.RuntimeActivationError as error:
        raise PromotionError("capacity receipt missing or identity invalid") from error
    # 既有 validator 僅讀兩個同名欄位，直接沿用；不複製或放寬 cycles/reclaim/stop-loss 判斷。
    _validate_capacity_receipt(request)
    after = activation.capture_file_identity(request.capacity_receipt_path, require_private=False)
    _pg_require(before == after and after["sha256"] == request.capacity_receipt_digest,
                "capacity receipt identity drift")
    return after


def _pg_capacity_stop():
    from scripts import pantheon_capacity_stop_handoff as cap
    return cap


def _pg_helper_identities(request):
    modules = (runtime_manifest, _pg_activation())
    if request.capacity_stop_handoff:
        modules += (_pg_capacity_stop(),)
    elif _pg_preservation_required(request):
        modules += (_pg_capacity_stop(), _pg_capacity_stop().guard)
    return {module.__name__: file_sha256(Path(module.__file__)) for module in modules}


def _pg_capacity_stop_observation(manifest, *, allow_closed=False, require_capacity=True):
    observed = _pg_capacity_stop().inspect(manifest, allow_closed=allow_closed, require_capacity=require_capacity)
    _pg_require(isinstance(observed, dict) and isinstance(observed.get("authority"), dict)
                and bool(observed["authority"])
                and type(observed.get("closed")) is bool and (allow_closed or not observed["closed"]),
                "capacity stop handoff observation UNKNOWN")
    return observed


def _pg_capacity_stop_match(manifest, authority, *, allow_closed=False, require_capacity=True):
    observed = _pg_capacity_stop_observation(manifest, allow_closed=allow_closed, require_capacity=require_capacity)
    _pg_require(observed["authority"] == authority, "capacity stop handoff authority changed")
    return observed


def _pg_window_pair(request, old, new, *, receipt=None):
    cap = _pg_capacity_stop() if request.capacity_stop_handoff else None
    if cap and old.get("attended_capacity_window") is not None:
        _pg_require(request.controlled_quiesce and request.attended_capacity_window is None
                    and "attended_capacity_window" not in new, "terminal manifest pair differs")
        if old["manifest_digest"] == cap.D648_OLD_MANIFEST or old["attended_capacity_window"] == cap.D648_WINDOW:
            _pg_require(old["manifest_digest"] == cap.D648_OLD_MANIFEST
                        and old["attended_capacity_window"] == cap.D648_WINDOW, "d648 terminal manifest pair differs")
        else:
            if receipt is not None and _pg_handoff_published(receipt):
                observed = _pg_capacity_stop_observation(new, allow_closed=True, require_capacity=False)
                _pg_require(observed["authority"]["incident_id"] == runtime_manifest.FF9_CAPACITY_INCIDENT,
                            "結案重入不是本次事故")
                if observed["closed"]:
                    # 結案已換成新 PASS inode；不能拿舊窗口再讀現役收據。
                    # 舊窗口仍須綁同交易原 manifest 與 finalize 前完整身分。
                    plan = receipt["plan"]
                    _, _, _, incident = cap._read_state(Path(new["queue_root"]))
                    proof = incident["attended_recovery"]
                    prior = plan["old_manifest"]
                    _pg_require(proof["handoff"]["plan"] == plan
                                and proof["handoff"]["plan_digest"] == receipt["plan_digest"] == _json_digest(plan)
                                and _pg_activation().file_identity_matches(prior)
                                and _pg_activation().load_action_receipt(Path(prior["path"])) == old,
                                "結案重入的原 manifest 或交易漂移")
                    dev, ino, raw, _, expires = runtime_manifest._attended_window_fields(old["attended_capacity_window"])
                    fields = old["attended_capacity_window"].split(":")
                    before = proof["before"]
                    _pg_require(len(fields) == 6 and fields[5] == runtime_manifest.FF9_CAPACITY_INCIDENT
                                and time.time() >= expires
                                and before["path"] == str(Path(new["queue_root"]) / "capacity-guard-state.json")
                                and (dev, ino, raw) == (before["device"], before["inode"], before["sha256"]),
                                "結案重入的舊窗口與原件不符")
                    return
            observed = _pg_capacity_stop_observation(old, require_capacity=False)
            _pg_require(not observed["closed"] and observed["authority"]["incident_id"] == runtime_manifest.FF9_CAPACITY_INCIDENT,
                        "本次正式交接缺同事故關窗原件")
        return
    _pg_require(old.get("attended_capacity_window") is None
                and new.get("attended_capacity_window") == request.attended_capacity_window,
                "attended capacity window manifest authority differs")


def _pg_git_files(actor: Path) -> dict[str, Any]:
    """新目錄 Git 資料的檔案指紋；plan 讀完整份歷史後封存，後續步驟據此證明檔案沒有變。"""
    root, rows = actor / ".git", []
    for name in ("HEAD", "config", "index", "packed-refs", "shallow", "objects", "refs"):
        top = root / name
        if not os.path.lexists(top):
            continue
        for path in [top, *sorted(top.rglob("*"))] if top.is_dir() and not top.is_symlink() else [top]:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            _pg_require(stat.S_ISREG(info.st_mode), "actor git data must be regular files")
            rows.append([str(path.relative_to(root)), info.st_dev, info.st_ino, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns])
    return {"count": len(rows), "digest": _json_digest({"files": rows})}


def _pg_spec(request: PublisherGuardRequest, commands, *, receipt=None, restoring=False, integrity="read") -> dict[str, Any]:
    """所有封印均唯讀；不建立 txnroot、barrier 或 readiness。

    integrity：read＝完整讀過歷史並記下檔案指紋；sealed＝不重讀，由呼叫端比對指紋與 plan 相同；
    reread＝完整重讀但不留指紋，給服務可能已開始更新 Git 資料的收尾。
    """
    activation = _pg_activation()
    _pg_require(type(request.controlled_quiesce) is bool, "controlled_quiesce must be an explicit boolean")
    _pg_require(type(request.capacity_stop_handoff) is bool, "capacity_stop_handoff must be an explicit boolean")
    _pg_require(not request.capacity_stop_handoff or request.controlled_quiesce,
                "capacity stop handoff requires controlled quiesce")
    if request.controlled_quiesce:
        _pg_require(request.push_source is True and request.release_tag is not None
                    and request.remote_ref == "refs/heads/main" and request.lock_budget_seconds <= 900,
                    "controlled quiesce requires explicit release push within 900s")
    _pg_require(type(request.push_source) is bool, "push_source must be an explicit boolean")
    _pg_require(request.release_tag is None or (request.push_source is True
                and isinstance(request.release_tag, str)
                and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", request.release_tag)), "release tag request invalid")
    _pg_require(request.attended_capacity_window is None or (
        request.controlled_quiesce and not request.capacity_stop_handoff
    ), "attended capacity window requires its own controlled quiesce")
    capacity_identity = _pg_capacity_receipt_identity(request)
    for sha in (request.before_sha, request.target_sha):
        _pg_require(bool(SHA1_PATTERN.fullmatch(sha)), "source SHA invalid")
    _pg_require(request.before_sha != request.target_sha, "source must advance")
    _pg_require(bool(re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9/._-]*", request.remote_ref))
                and ".." not in request.remote_ref, "remote branch invalid")
    _pg_require(bool(request.expected_remote) and not request.expected_remote.startswith("-"), "remote invalid")
    _pg_require(5 <= request.lock_budget_seconds <= 900
                and 0 < request.command_timeout_seconds <= 120
                and 0 < request.health_timeout_seconds <= 120, "time budget invalid")
    for path in (request.source_repo, request.launch_agents_dir):
        _pg_require(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir(),
                    "request root must be canonical")
    txn = request.transaction_root
    _pg_require(txn.is_absolute() and txn.resolve() == txn and txn.parent.is_dir(), "txnroot invalid")
    if txn.exists():
        _pg_require(txn.is_dir() and txn.stat().st_uid == os.getuid()
                    and stat.S_IMODE(txn.stat().st_mode) == 0o700, "txnroot must be private")
    for path in (request.old_manifest_path, request.new_manifest_path):
        activation.capture_file_identity(path)
    old = _pg_load_manifest(request.old_manifest_path, commands)
    new = _pg_load_manifest(request.new_manifest_path, commands)
    _pg_window_pair(request, old, new, receipt=receipt)
    helper = getattr(runtime_manifest, "activation_service_labels", None)
    labels = helper(new) if helper is not None else ()
    _pg_require(labels in (PUBGUARD_LABELS, runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS),
                "publisher_guard manifest support required")
    full = labels != PUBGUARD_LABELS
    if labels == runtime_manifest.PUBLISHER_PAUSED_LABELS:
        _pg_require(not request.controlled_quiesce and not request.capacity_stop_handoff
                    and request.attended_capacity_window is None
                    and helper(old) in (runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS),
                    "paused Publisher requires ordinary full/paused handoff")
    if request.controlled_quiesce:
        _pg_require(full and "activation_scope" not in old and helper(old) == runtime_manifest.SERVICE_LABELS,
                    "controlled quiesce requires full->full")
    if full:
        _pg_require(("activation_scope" not in new or new["activation_scope"] == runtime_manifest.PUBLISHER_PAUSED_SCOPE)
                    and helper(old) in (PUBGUARD_LABELS, runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS),
                    "full target requires current publisher_guard, full or paused authority")
    _pg_require(new["service_labels"] == list(runtime_manifest.SERVICE_LABELS), "registration set changed")
    for field in ("queue_root", "publisher_state_root", "log_root"):
        _pg_require(old[field] == new[field], f"shared {field} changed")
    actor = Path(new["actor_root"])
    old_actor = Path(old["actor_root"])
    roots = (actor, old_actor, request.source_repo)
    _pg_require(all(a != b and a not in b.parents and b not in a.parents
                    for i, a in enumerate(roots) for b in roots[i + 1:]), "sidecar actor must be separate")
    _pg_require((actor / ".git").is_dir() and not (actor / ".git").is_symlink(),
                "actor must have a self-contained git directory")
    common = Path(_pg_git(commands, actor, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    _pg_require(common == actor / ".git" and not (common / "objects/info/alternates").exists()
                and not (common / "commondir").exists(), "actor git depends on another checkout")
    _pg_require(_pg_git(commands, actor, "rev-parse", "HEAD") == request.target_sha
                and new.get("actor_head") == request.target_sha, "actor target SHA mismatch")
    _pg_require(not _pg_git(commands, actor, "status", "--porcelain", "--untracked-files=all"), "actor not clean")
    from scripts import agy_content_publisher as publisher
    try:
        publisher.validate_runtime_checkout(
            actor, lambda repo, args, _input=None: _pg_git(commands, repo, *args),
        )
    except (OSError, ValueError, publisher.PublishBlocked) as error:
        _pg_require(False, str(error))
    _pg_require(all(not line.startswith(("120000 ", "160000 "))
                    for line in _pg_git(commands, actor, "ls-files", "--stage").splitlines()),
                "actor tracked symlink/submodule is not self-contained")
    helpers = _pg_helper_identities(request)
    for module_name, digest in helpers.items():
        _pg_require(file_sha256(actor / "scripts" / (module_name.rsplit(".", 1)[-1] + ".py")) == digest,
                    "actor activation helper version mismatch")
    git_files = _pg_git_files(actor) if integrity != "reread" else None
    if integrity != "sealed":
        _pg_git(commands, actor, "fsck", "--full", "--no-reflogs")
    if integrity == "read":
        _pg_require(_pg_git_files(actor) == git_files, "actor git data changed during integrity check")
    _pg_require(_pg_git(commands, request.source_repo, "config", "--get", "remote.origin.url")
                == request.expected_remote, "source origin mismatch")
    _pg_require(_pg_git(commands, request.source_repo, "rev-parse", request.target_sha + "^{commit}")
                == request.target_sha, "source target commit unavailable")
    _pg_git(commands, request.source_repo, "merge-base", "--is-ancestor", request.before_sha, request.target_sha)
    release = _pg_validate_push_source(request, commands) if request.push_source else None
    _pg_git(commands, actor, "merge-base", "--is-ancestor", request.before_sha, request.target_sha)
    _pg_require(request.old_manifest_path != request.new_manifest_path
                and old["generation"] != new["generation"], "old manifest/generation must be preserved")
    state = Path(new["publisher_state_root"])
    barrier = state / f"four-lane-activation-{new['generation']}.barrier"
    _pg_require(len(request.staged_plists) == len(labels),
                "exact target staged plists required" if full else "exactly two staged plists required")
    runtime_manifest.aggregate_plist_preflight(new, list(request.staged_plists), expected_activation_mode="normal")
    staged = {}
    ready_root = None
    for path in request.staged_plists:
        identity = activation.capture_file_identity(path)
        plist = plistlib.loads(path.read_bytes())
        label = plist["Label"]
        _pg_require(label in labels and label not in staged, "staged label invalid")
        if request.attended_capacity_window is not None:
            _pg_require(plist["EnvironmentVariables"].get("PANTHEON_FORMAL_RUNTIME") == "1",
                        "attended capacity requires formal service validation")
        _pg_require(type(plist.get("StartInterval")) is int
                    and plist["StartInterval"] == (300 if label == PUBGUARD_LABELS[1] else 60)
                    and "KeepAlive" not in plist and plist.get("RunAtLoad") is True, "normal schedule mismatch")
        args = plist.get("ProgramArguments", [])
        _pg_require(len(args) > 17 and args[1:4] == ["-m", "scripts.pantheon_content_runtime_manifest", "barrier-exec"]
                    and args[4:12] == ["--barrier", str(barrier), "--expected-digest", new["manifest_digest"],
                                      "--manifest", str(request.new_manifest_path), "--service-label", label]
                    and args[12] == "--ready-root" and args[14] == "--timeout" and args[16] == "--",
                    "wrapper command mismatch")
        candidate = Path(args[13])
        _pg_require(candidate.is_absolute() and candidate.resolve() == candidate and candidate.parent.is_dir()
                    and float(args[15]) >= request.lock_budget_seconds + request.health_timeout_seconds + 5,
                    "wrapper readiness/deadline mismatch")
        _pg_require(ready_root is None or ready_root == candidate, "ready root mismatch")
        ready_root = candidate
        staged[label] = identity
        _pg_require(path != request.launch_agents_dir / f"{label}.plist", "staged plist overlaps destination")
        if label == PUBGUARD_LABELS[0]:
            runtime_manifest.publisher_plist_preflight(new, path, require_no_exact_run_id=True)
            _pg_publisher_normal_contract(new, args)
        elif label == PUBGUARD_LABELS[1]:
            _pg_guard_normal_contract(new, args)
        else:
            _pg_producer_normal_contract(new, label, plist)
    _pg_require(set(staged) == set(labels), "staged target incomplete")
    # 交易輸出與保留輸入不得互為 ancestor；防止 receipt／barrier 覆寫舊 actor。
    protected = [old_actor, actor, request.source_repo, Path(new["queue_root"])]
    for output in (txn, ready_root, barrier, request.launch_agents_dir):
        _pg_require(all(output != root and root not in output.parents and output not in root.parents
                        for root in protected), "transaction output overlaps immutable/shared root")
    _pg_require(ready_root != state and ready_root != barrier and txn != ready_root
                and request.launch_agents_dir not in txn.parents and txn != request.launch_agents_dir
                and txn not in ready_root.parents and ready_root not in txn.parents,
                "transaction/readiness paths overlap")
    closed_history = (_pg_preservation().closed_history_plan(request, old, receipt)
                      if _pg_preservation_required(request) else None)
    stop = None
    if request.capacity_stop_handoff:
        published = receipt is not None and _pg_handoff_published(receipt)
        if published:
            _pg_capacity_stop_barrier(receipt, new)
        stop = _pg_capacity_stop_observation(new, allow_closed=published)
        _pg_require((stop["authority"]["incident_id"] in {
                        runtime_manifest.ATTENDED_CAPACITY_INCIDENT, runtime_manifest.FF9_CAPACITY_INCIDENT})
                    == ("attended_capacity_window" in old), "terminal stop authority differs from old manifest")
        if stop["authority"]["incident_id"] == runtime_manifest.ATTENDED_CAPACITY_INCIDENT:
            _pg_require(request.new_manifest_path == request.transaction_root / runtime_manifest.D648_TARGET_NAME,
                        "terminal guard must resolve the same controller receipt after restart")
    elif closed_history is None:
        _pg_guard_clear(new, request.attended_capacity_window, restoring=restoring)
    quiesce = (_pg_q_proof(request, commands, paused=False, capacity_stop_target=stop, restoring=restoring)
               if request.controlled_quiesce else None)
    return {
        "kind": "publisher_guard", "schema_version": 1,
        "controller": activation.capture_file_identity(Path(__file__).resolve(), require_private=False),
        "helpers": helpers,
        "request": _pg_request_payload(request),
        **({"quiesce": quiesce} if quiesce is not None else {}),
        **({"guard_stop_authority": stop["authority"]} if stop is not None else {}),
        **({"closed_capacity_history": closed_history} if closed_history is not None else {}),
        **({"preservation_helper": activation.capture_file_identity(Path(_pg_preservation().__file__), require_private=False)}
           if _pg_preservation_required(request) else {}),
        **({"inflight_preservation": (receipt["plan"]["inflight_preservation"] if receipt is not None
            else _pg_preservation().inventory(request, old))} if _pg_preservation_required(request) else {}),
        "capacity_receipt": capacity_identity,
        "old_manifest": activation.capture_file_identity(request.old_manifest_path),
        "manifest": activation.capture_file_identity(request.new_manifest_path),
        "manifest_digest": new["manifest_digest"], "actor_root": str(actor), "actor_git_files": git_files,
        "state_root": str(state), "ready_root": str(ready_root), "barrier": str(barrier),
        "shutdown_lease": activation.capture_file_identity(state / "runtime-work.lock"),
        **({"release": release} if release is not None else {}),
        "staged_plists": staged,
        **({"paused_publisher": activation.capture_file_identity(
            request.launch_agents_dir / f"{PUBGUARD_LABELS[0]}.plist")}
           if labels == runtime_manifest.PUBLISHER_PAUSED_LABELS else {}),
        **({"target_labels": list(labels)} if full else {
            "five_plists": {label: activation.capture_file_identity(request.launch_agents_dir / f"{label}.plist")
                            for label in runtime_manifest.SERVICE_LABELS if label not in PUBGUARD_LABELS}}),
    }


def _pg_preservation_required(request):
    """普通受控換版固定保全在途；原容量事故／限時窗口沿既有專用契約。"""
    return (getattr(request, "controlled_quiesce", False) and not request.capacity_stop_handoff
            and request.attended_capacity_window is None)


def _pg_preservation():
    from scripts import pantheon_content_release_preservation
    return pantheon_content_release_preservation










def _pg_guard_clear(manifest, attended_capacity_window=None, *, restoring=False):
    """承認已核准的限時窗口，保留原事故的 OPERATOR_REQUIRED。"""
    if attended_capacity_window is not None:
        return runtime_manifest.validate_attended_capacity_window(attended_capacity_window,
            Path(manifest["queue_root"]), Path(manifest["publisher_state_root"]), require_open=not restoring)
    path = Path(manifest["queue_root"]) / "capacity-guard-state.json"
    if not path.exists() and not path.is_symlink():
        return {"status": "ABSENT"}
    current = _pg_activation().load_action_receipt(path)
    incident = current.get("recovery_incident")
    if (current.get("status") == "PASS" and isinstance(incident, dict)
            and incident.get("incident_id") == runtime_manifest.ATTENDED_CAPACITY_INCIDENT):
        stop = _pg_capacity_stop_observation(manifest, allow_closed=True)
        _pg_require(stop["closed"], "d648 ordinary proof is incomplete")
        _pg_capacity_stop()._sync_closed(path, current, incident)
        return {"identity": _pg_activation().capture_file_identity(path), "status": "PASS",
                "guard_stop_authority": stop["authority"]}
    if (current.get("status") == "PASS" and isinstance(incident, dict)
            and incident.get("status") == "RECOVERED"):
        opened, error = _pg_capacity_stop().guard._load_open_recovery_incident(current, path)
        _pg_require(opened is None and error is None,
                    "Guard stop/recovery lineage requires resolution before handoff")
        # 原Guard認定無open才准入；歷史（含UNKNOWN觀測）保持完整，不視為清史。
        return {"identity": _pg_activation().capture_file_identity(path), "status": "PASS"}
    _pg_require(current.get("status") == "PASS" and current.get("recovery_incident") is None,
                "Guard stop/recovery lineage requires resolution before handoff")
    return {"identity": _pg_activation().capture_file_identity(path), "status": "PASS"}


def _pg_request_payload(request):
    """normal receipt 的 request bytes 保持原契約；只封入明確的 true。"""
    return {key: [str(item) for item in value] if key == "staged_plists" else str(value)
            if isinstance(value, Path) else value for key, value in vars(request).items()
            if (key not in {"controlled_quiesce", "capacity_stop_handoff"} or value is not False)
            and (key != "admission_mode" or value != "passive")
            and (key != "attended_capacity_window" or value is not None)}


@contextmanager
def _pg_controller_lock(request):
    """沿既有 flock 同時排除同 receipt 與同 runtime 的其他 controller。"""
    root = request.transaction_root
    _pg_require(root.resolve(strict=True) == root and root.stat().st_uid == os.getuid()
                and stat.S_IMODE(root.stat().st_mode) == 0o700, "transaction authority changed")
    state = Path(_read_json(request.old_manifest_path)["publisher_state_root"])
    _pg_require(state.resolve(strict=True) == state and state.is_dir() and state.stat().st_uid == os.getuid(),
                "controller runtime root invalid")
    descriptors = []
    try:
        for path in (root / ".publisher-guard-controller.lock", state / ".publisher-guard-controller.lock"):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            descriptors.append(fd)
            info = os.fstat(fd)
            _pg_require(info.st_uid == os.getuid() and stat.S_ISREG(info.st_mode)
                        and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                        "controller writer lock invalid")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise PromotionError("controller receipt writer busy (runtime scope)") from error
            _pg_require((path.stat().st_dev, path.stat().st_ino) == (info.st_dev, info.st_ino),
                        "controller writer lock replaced")
        yield
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _pg_q_request(request):
    if isinstance(request, PublisherGuardQuiesceRequest):
        return request
    authority = _pg_activation().load_action_receipt(_pg_receipt_path(request))["quiesce"]["authority"]
    payload = authority["request"]
    _pg_require(payload.get("capacity_stop_handoff", False) is request.capacity_stop_handoff,
                "quiesce capacity stop handoff request mismatch")
    _pg_require(payload.get("attended_capacity_window") == request.attended_capacity_window,
                "quiesce attended capacity window mismatch")
    _pg_require(all(payload[key] == _pg_request_payload(request)[key] for key in (
        "source_repo", "expected_remote", "old_manifest_path", "launch_agents_dir", "transaction_root",
        "capacity_receipt_path", "capacity_receipt_digest")), "quiesce request authority mismatch")
    return _pg_quiesce_request_payload(payload)


def _pg_quiesce_request_payload(payload):
    payload = dict(payload)
    for field in ("source_repo", "old_manifest_path", "launch_agents_dir", "transaction_root", "capacity_receipt_path"):
        payload[field] = Path(payload[field])
    return PublisherGuardQuiesceRequest(**payload)


def _pg_q_roots(request):
    _pg_require(request.admission_mode in {"passive", "supervised_pause", "operator_stopped"}, "quiesce admission mode invalid")
    _pg_require(type(request.capacity_stop_handoff) is bool, "capacity_stop_handoff must be an explicit boolean")
    _pg_require(not request.capacity_stop_handoff or request.admission_mode == "passive",
                "capacity stop handoff requires passive quiesce")
    _pg_require(request.attended_capacity_window is None or (
        not request.capacity_stop_handoff and request.admission_mode == "passive"
    ), "attended capacity window requires passive quiesce")
    _pg_require(0 < request.wait_timeout_seconds <= 3600 and request.lock_budget_seconds == 60
                and 0 < request.command_timeout_seconds <= 120, "quiesce time budget invalid")
    _pg_require(bool(request.expected_remote) and not request.expected_remote.startswith("-"), "remote invalid")
    for path in (request.source_repo, request.launch_agents_dir):
        _pg_require(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir(),
                    "quiesce root must be canonical")
    txn = request.transaction_root
    _pg_require(txn.is_absolute() and txn.resolve() == txn and txn.parent.is_dir(), "txnroot invalid")
    if txn.exists():
        _pg_require(txn.is_dir() and txn.stat().st_uid == os.getuid()
                    and stat.S_IMODE(txn.stat().st_mode) == 0o700, "txnroot must be private")


def _pg_q_clear(request, manifest, *, require_capacity=True, restoring=False):
    authority = None
    if request.capacity_stop_handoff:
        authority = _pg_capacity_stop_observation(manifest, require_capacity=require_capacity)["authority"]
    else:
        authority = _pg_guard_clear(manifest, request.attended_capacity_window, restoring=restoring)
    _pg_require(not os.path.lexists(runtime_manifest.shutdown_readiness_permit_path(
        Path(manifest["publisher_state_root"]))), "foreign shutdown readiness permit")
    return authority


def _pg_q_origin(request, commands):
    _pg_require(_pg_git(commands, request.source_repo, "config", "--get", "remote.origin.url")
                == request.expected_remote, "source origin mismatch")
    for options in (("--all",), ("--push", "--all")):
        _pg_require(_pg_git(commands, request.source_repo, "remote", "get-url", *options, "origin")
                    == request.expected_remote, "source effective push origin mismatch")


def _pg_q_remote(request, commands):
    _pg_q_origin(request, commands)
    rows = _pg_git(commands, request.source_repo, "ls-remote", "--refs",
                   request.expected_remote, request.remote_ref).splitlines()
    _pg_require(len(rows) == 1 and len(rows[0].split()) == 2
                and rows[0].split()[1] == request.remote_ref
                and bool(SHA1_PATTERN.fullmatch(rows[0].split()[0])), "quiesce remote UNKNOWN")
    return rows[0].split()[0]


def _pg_q_files(request, commands, *, require_capacity=True, restoring=False):
    """只用真 full 舊權威；七份 normal child／startup 契約仍逐一驗證。"""
    activation = _pg_activation()
    old = _pg_load_manifest(request.old_manifest_path, commands)
    _pg_require("activation_scope" not in old
                and runtime_manifest.activation_service_labels(old) == runtime_manifest.SERVICE_LABELS,
                "quiesce requires true full old manifest")
    protected = [request.source_repo, Path(old["actor_root"]), Path(old["queue_root"]),
                 Path(old["publisher_state_root"]), Path(old["log_root"])]
    for output in (request.transaction_root, request.launch_agents_dir):
        _pg_require(all(output != root and root not in output.parents and output not in root.parents
                        for root in protected), "quiesce output overlaps protected root")
    _pg_require(request.source_repo != Path(old["actor_root"])
                and request.source_repo not in Path(old["actor_root"]).parents
                and Path(old["actor_root"]) not in request.source_repo.parents,
                "quiesce source must be separate from actor")
    stop_authority = _pg_q_clear(request, old, require_capacity=require_capacity, restoring=restoring)
    if request.capacity_stop_handoff and stop_authority["incident_id"] == runtime_manifest.ATTENDED_CAPACITY_INCIDENT:
        _pg_require(old.get("attended_capacity_window") == _pg_capacity_stop().D648_WINDOW
                    and activation.capture_file_identity(request.old_manifest_path)
                    == stop_authority["current_seals"]["old_manifest"], "terminal old manifest not installed")
    labels = runtime_manifest.SERVICE_LABELS
    runtime_manifest.aggregate_plist_preflight(old,
        [request.launch_agents_dir / f"{label}.plist" for label in labels], expected_activation_mode="normal")
    return old, {
        "roots": {name: _finalize_directory_identity(path) for name, path in (
            ("source", request.source_repo), ("launch_agents", request.launch_agents_dir),
            ("old_actor", Path(old["actor_root"])))},
        "old_manifest": activation.capture_file_identity(request.old_manifest_path),
        "old_plists": {label: activation.capture_file_identity(request.launch_agents_dir / f"{label}.plist")
                       for label in labels},
        "previous_authorities": _pg_previous_authorities(request, commands, old),
        **({"guard_stop_authority": stop_authority} if request.capacity_stop_handoff else {}),
        **({"guard_stop_authority": stop_authority["guard_stop_authority"]}
           if "guard_stop_authority" in stop_authority else {}),
        **({"attended_capacity_authority": stop_authority} if request.attended_capacity_window else {}),
        "shutdown_lease": activation.capture_file_identity(Path(old["publisher_state_root"]) / "runtime-work.lock"),
        "capacity_receipt": _pg_capacity_receipt_identity(request),
        "controller": activation.capture_file_identity(Path(__file__).resolve(), require_private=False),
        **({"recovery_launcher": activation.capture_file_identity(
            Path(__file__).resolve().with_name("pantheon_content_reconcile_launcher.py"), require_private=False)}
           if request.admission_mode == "supervised_pause" else {}),
        "helpers": _pg_helper_identities(request),
    }


# 僅承接 Owner 核准的這筆逾時；原 INTENT 與 UNKNOWN 永遠保留。
_PG_TIMEOUT_CANCEL_AUTHORITY = "dfa292ca3b13b1d4383e4d2d7259b372bdf96605dc4360437ea34e55a49257b0"
_PG_TIMEOUT_CANCEL_CONTROLLER = "dbf4bab99398e7a93117110667a7e280a7ac9cd9bb1df8bcfa54cffb7ea45ef4"


def _pg_legacy_readonly_cancel_event(request, receipt, commands):
    """只辨識本次 pre-EX 唯讀遺留，不推定曾啟動或已終止。"""
    q = receipt.get("quiesce", {})
    authority = q.get("authority", {})
    files = authority.get("files", {})
    if not (commands.runner is None and authority.get("injected_runner") is False
            and q.get("authority_digest") == _PG_TIMEOUT_CANCEL_AUTHORITY
            and _json_digest(authority) == _PG_TIMEOUT_CANCEL_AUTHORITY
            and files.get("controller", {}).get("sha256") == _PG_TIMEOUT_CANCEL_CONTROLLER
            and authority.get("request") == _pg_request_payload(request)
            and request.admission_mode == "passive" and not request.capacity_stop_handoff
            and request.attended_capacity_window is None
            and receipt.get("status") == "RESUME_REQUIRED"
            and "plan" not in receipt and "proof" not in q and "lease" not in receipt
            and any(e.get("phase") == "quiesce" and e.get("ex_acquired") is False
                    and e.get("error") == "controller interrupted: SIGALRM" for e in receipt.get("errors", []))
            and not any(e.get("ex_acquired") is True for e in receipt.get("errors", []))):
        return None
    prints = [["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"]
              for label in runtime_manifest.SERVICE_LABELS]
    git = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
           "-c", "credential.helper=", "-C", str(request.source_repo)]
    allowed = prints + [["/bin/launchctl", "print-disabled", f"gui/{os.getuid()}"]]
    allowed += [git + tail for tail in (["config", "--get", "remote.origin.url"],
        ["remote", "get-url", "--all", "origin"], ["remote", "get-url", "--push", "--all", "origin"])]
    old = _pg_activation().load_action_receipt(request.old_manifest_path)
    original_helper = Path(files["controller"]["path"]).with_name("pantheon_content_runtime_manifest.py")
    for helper in (original_helper, Path(runtime_manifest.__file__).resolve()):
        allowed.append([str(Path(sys.executable).resolve()), "-B", str(helper), "validate", "--manifest",
                        str(request.old_manifest_path), "--expected-digest", old["manifest_digest"]])
    pending = []
    for event in receipt.get("events", []):
        if event.get("action") != "command" or event.get("argv") not in allowed:
            return None
        if event.get("child_terminal") is True and event.get("group_terminal") is True:
            continue
        if (event.get("outcome") == "NOT_SPAWNED" and event.get("spawn_attempted") is False
                and "pid" not in event and "pgid" not in event
                and event.get("child_terminal") is False and event.get("group_terminal") is False):
            continue
        if (event.get("outcome") == "UNKNOWN" and type(event.get("pgid")) is int
                and type(event.get("pid")) is int and event["pid"] == event["pgid"] > 1
                and type(event.get("child_terminal")) is bool and event.get("group_terminal") is False):
            # 只留待原 resume 查 kernel 的 group_absent；此處不宣稱已終止。
            continue
        if not (event.get("argv") in prints and event.get("outcome") == "INTENT"
                and "pid" not in event and "pgid" not in event and "error" not in event
                and event.get("child_terminal") is False and event.get("group_terminal") is False):
            return None
        pending.append(event)
    return pending[0] if len(pending) == 1 else None


def _pg_q_authority(request, receipt, commands, *, current_old=True, capacity_stop_target=None,
                    require_capacity=True, restoring=False, allow_legacy_readonly_cancel_reader=False):
    q = receipt.get("quiesce", {})
    authority = q.get("authority")
    _pg_require(isinstance(authority, dict) and q.get("authority_digest") == _json_digest(authority)
                and authority.get("request") == _pg_request_payload(request), "quiesce authority missing or changed")
    _pg_require(type(authority.get("injected_runner")) is bool
                and authority["injected_runner"] == (commands.runner is not None),
                "injected/native quiesce authority mismatch")
    if current_old:
        old, facts = _pg_q_files(request, commands, require_capacity=require_capacity, restoring=restoring)
        if facts != authority["files"] and allow_legacy_readonly_cancel_reader:
            sealed = authority["files"]
            recorded = sealed["controller"]
            _pg_require(restoring and not require_capacity
                        and _pg_legacy_readonly_cancel_event(request, receipt, commands) is not None
                        and set(facts) == set(sealed)
                        and all(facts[key] == sealed[key] for key in facts if key != "controller")
                        and facts["controller"]["path"] != recorded["path"]
                        and facts["controller"]["device"] == recorded["device"]
                        and _pg_activation().capture_file_identity(Path(recorded["path"]), require_private=False) == recorded,
                        "quiesce cancel reader or original authority drift")
            receipt["cancel_reader_handoff"] = {"at": _utc_now(), "original_controller": recorded,
                                                  "cancel_reader_controller": facts["controller"]}
        else:
            _pg_require(facts == authority["files"], "quiesce old authority drift")
    else:
        # forward recovery 時目的 plist 可已換版；原權威仍由 immutable identity 與 recovery bytes 驗證。
        old = _pg_load_manifest(request.old_manifest_path, commands)
        files = authority["files"]
        if request.capacity_stop_handoff:
            stop_authority = files["guard_stop_authority"]
            if capacity_stop_target is not None:
                _pg_require(capacity_stop_target["authority"] == stop_authority,
                            "target capacity stop handoff authority differs from quiesce")
            # 已結案證據只綁新世代；舊世代仍逐項重驗封存檔案。
            if capacity_stop_target is None or not capacity_stop_target["closed"]:
                if (capacity_stop_target is not None and "plan" in receipt
                        and stop_authority["incident_id"] == runtime_manifest.RESTART_RESERVE_CAPACITY_INCIDENT):
                    # install後live plist屬新世代；舊權威沿下方封存重驗，Guard沿本交易sealed target重讀。
                    sealed = receipt["plan"]["manifest"]
                    path = Path(sealed["path"])
                    _pg_require(_pg_activation().capture_file_identity(path) == sealed,
                                "quiesce forward target manifest drift")
                    target = _pg_load_manifest(path, commands, receipt["plan"]["manifest_digest"])
                    _pg_capacity_stop_match(target, stop_authority)
                else:
                    _pg_capacity_stop_match(old, stop_authority)
        if request.attended_capacity_window is not None:
            _pg_require(_pg_guard_clear(old, request.attended_capacity_window, restoring=restoring)
                        == files.get("attended_capacity_authority"), "attended capacity authority drift")
        for identity in files["roots"].values():
            _pg_require(_finalize_directory_identity(Path(identity["path"])) == identity,
                        "quiesce root identity drift")
        for key in ("old_manifest", "shutdown_lease", "controller", "capacity_receipt") + (
                ("recovery_launcher",) if request.admission_mode == "supervised_pause" else ()):
            identity = files[key]
            _pg_require(_pg_activation().capture_file_identity(Path(identity["path"]),
                        require_private=key not in {"controller", "capacity_receipt", "recovery_launcher"}) == identity,
                        "quiesce sealed authority drift")
        _pg_require(files["helpers"] == _pg_helper_identities(request), "quiesce helper drift")
        for previous in files["previous_authorities"].values():
            for kind in ("manifest", "barrier"):
                identity = previous[kind]
                if identity is not None:
                    _pg_require(_pg_activation().capture_file_identity(Path(identity["path"])) == identity,
                                "quiesce previous authority drift")
    _pg_require(set(authority["original_services"]) == set(runtime_manifest.SERVICE_LABELS)
                and all(item["topology"] == ("ABSENT" if request.admission_mode == "operator_stopped" else "LOADED")
                        for item in authority["original_services"].values())
                and authority["original_disabled"] == (sorted(runtime_manifest.SERVICE_LABELS)
                    if request.admission_mode == "operator_stopped" else []), "quiesce original topology invalid")
    return old, authority


def _pg_q_idle(observed):
    for item in observed.values():
        _pg_require(item["topology"] == "LOADED", "quiesce old topology must be LOADED")
        identity = item.get("identity") or {}
        _pg_require(len(identity.get("states", [])) == 1 and len(identity.get("runs", [])) == 1,
                    "quiesce process identity UNKNOWN")
        if identity.get("pids") or identity["states"][0] not in _pg_activation().TERMINAL_SERVICE_STATES:
            return False
    return True


def _pg_q_wait_idle(request, receipt, commands, labels, *, absent_labels=()):
    """同一 EX 與原 deadline 內只等自然終態；不終止程序或信任 disable 封住 timer。"""
    state = Path(receipt["quiesce"]["authority"]["files"]["shutdown_lease"]["path"]).parent
    runtime_manifest.assert_runtime_shutdown_lease(state)
    while True:
        _pg_require(time.monotonic() < commands.deadline, "active parent under EX wait timeout; not stopped")
        observed = _pg_observe(request, commands, (*labels, *absent_labels))
        _pg_require(time.monotonic() < commands.deadline, "active parent under EX wait timeout; not stopped")
        _pg_require(all(observed[label]["topology"] == "ABSENT" for label in absent_labels),
                    "publisher foreign load under EX")
        selected = {label: observed[label] for label in labels}
        if _pg_q_idle(selected):
            return selected
        _pg_require(time.monotonic() < commands.deadline, "active parent under EX wait timeout; not stopped")
        time.sleep(min(0.1, max(0, commands.deadline - time.monotonic())))


def _pg_q_no_processes(request, receipt, commands, old):
    journal = request.transaction_root / f"quiesce.{len(receipt['events'])}.processes.json"
    event = _pg_event(request, receipt, "quiesce-process-boundary", journal=str(journal))
    result = _pg_activation().run_process_boundary(journal_path=journal,
        timeout_seconds=min(60, max(0.01, commands.deadline - time.monotonic())),
        domain=f"gui/{os.getuid()}", owned_roots={field: old[field] for field in runtime_manifest.PATH_FIELDS},
        mode="observe", arguments=runtime_manifest.SERVICE_LABELS, runner=commands)
    _pg_require(result.get("status") == "OBSERVED" and result.get("active") == []
                and result.get("resample_required") is False, "quiesce active parent/descendant or UNKNOWN")
    _pg_finish(request, receipt, event, result=result)


def _pg_q_recovery_launcher(request, receipt):
    """formal child 在任何復原工作前驗同 source sibling 的封定身份。"""
    q = receipt["quiesce"]
    authority = q["authority"]
    path = Path(__file__).resolve().with_name("pantheon_content_reconcile_launcher.py")
    identity = authority["files"].get("recovery_launcher")
    _pg_require(request.admission_mode == "supervised_pause"
                and q["authority_digest"] == _json_digest(authority)
                and authority["request"] == _pg_request_payload(request)
                and isinstance(identity, dict) and identity.get("path") == str(path)
                and _pg_activation().capture_file_identity(path, require_private=False) == identity,
                "recovery launcher sealed identity drift")
    return identity


def _pg_q_current_recovery_observer(request, receipt, old, record):
    """只認本 receipt 綁定且與 self 真 argv／birth 一致的 recovery observer。"""
    pid, pgid = os.getpid(), os.getpgrp()
    events = [e for e in receipt["events"] if e.get("action") == "command"
              and e.get("pid") == pid and "recovery_request_digest" in e]
    if not events:
        return None
    _pg_require(len(events) == 1, "recovery observer command ambiguous")
    event = events[0]
    launcher = _pg_q_recovery_launcher(request, receipt)
    argv = [old["python_executable"], "-B", launcher["path"], "--formal-startup"]
    _pg_require(event.get("argv") == argv and bool(SHA256_PATTERN.fullmatch(
                str(event.get("recovery_request_digest", ""))))
                and pid > 1 and event.get("pgid") == pgid == pid
                and event.get("child_terminal") is False and event.get("group_terminal") is False,
                "recovery observer command identity UNKNOWN")
    # 不從可變 sys.argv 或任意 ignore_pid 推論 self；向 OS 核真啟動參數與 birth。
    try:
        observed = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "pid=,ppid=,pgid=,stat=,command="],
                                  capture_output=True, text=True, timeout=2, close_fds=True)
        cwd = subprocess.run(["/usr/sbin/lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fpn"],
                             capture_output=True, text=True, timeout=2, close_fds=True)
        birth = _pg_activation()._process_birth_identity(
            pid, {"ppid": os.getppid(), "pgid": pgid}, {"processes": {}})
    except (OSError, subprocess.SubprocessError, _pg_activation().RuntimeActivationError) as error:
        raise PromotionError(f"recovery observer actual identity UNKNOWN: {error}") from error
    fields = observed.stdout.strip().split(None, 4)
    _pg_require(observed.returncode == 0 and len(fields) == 5
                and fields[:3] == [str(pid), str(os.getppid()), str(pgid)]
                and not fields[3].startswith("Z") and fields[4] == " ".join(argv),
                "recovery observer actual argv differs")
    _pg_require(birth is not None and event.get("birth") == birth, "recovery observer actual birth differs")
    lines = cwd.stdout.strip().splitlines()
    _pg_require(cwd.returncode == 0 and len(lines) == 3 and lines[:2] == [f"p{pid}", "fcwd"]
                and lines[2].startswith("n"), "recovery observer actual cwd UNKNOWN")
    actual_cwd = lines[2][1:]
    if actual_cwd != old["actor_root"]:
        # target route 沿同 receipt 既有 plan／manifest，不因自我取樣擴張 foreign 權威。
        plan = receipt.get("plan", {})
        _pg_require(receipt.get("plan_digest") == _json_digest(plan) and isinstance(plan.get("manifest"), dict),
                    "recovery observer cwd lacks sealed target plan")
        identity = plan["manifest"]
        _pg_require(_pg_activation().capture_file_identity(Path(identity["path"])) == identity,
                    "recovery observer target manifest drift")
        target = runtime_manifest.load_manifest(Path(identity["path"]))
        _pg_require(target["manifest_digest"] == plan["manifest_digest"] and actual_cwd == target["actor_root"],
                    "recovery observer cwd differs from sealed actor")
    self_provenance = {"source": "same-receipt-os-self", "row": {
        "pid": pid, "ppid": os.getppid(), "pgid": pgid, "birth": birth,
        "cwd": actual_cwd, "command": fields[4]}, "evidence": ["OS ps", "OS lsof cwd", "libproc birth"]}
    processes = record["processes"]
    if str(pid) in processes:
        _pg_require(processes[str(pid)].get("birth") == birth
                    and processes[str(pid)]["pgid"] == pgid
                    and processes[str(pid)]["command"] == " ".join(argv), "recovery observer journal identity differs")
    allowed = {" ".join(command) for command in (
        ["/bin/ps", "-axo", "pid=,ppid=,pgid=,stat=,command="],
        ["/usr/sbin/lsof", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"],
        ["/bin/launchctl", "print-disabled", f"gui/{os.getuid()}"],
        *(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"] for label in runtime_manifest.SERVICE_LABELS))}
    ancestry = {pid}
    while True:
        descendants = {int(key) for key, row in processes.items() if row["ppid"] in ancestry} - ancestry
        if not descendants:
            break
        _pg_require(all(processes[str(child)].get("birth") is not None
                        and processes[str(child)]["command"] in allowed for child in descendants),
                    "recovery observer descendant is not metadata")
        ancestry.update(descendants)
    members = sorted(ancestry.intersection(map(int, processes)))
    return {"command": dict(event), "launcher": launcher, "birth": birth,
            "self_provenance": self_provenance,
            "authority_digest": receipt["quiesce"]["authority_digest"], "members": members,
            "member_births": {str(member): processes[str(member)]["birth"] for member in members}}


def _pg_q_recovery_observer(request, receipt, old, record):
    """同 journal 保留已核真 observer 來源；退出後也不能把它升成任意 ignore。"""
    current = _pg_q_current_recovery_observer(request, receipt, old, record)
    members = set(current["members"] if current else ())
    prior = []
    for key, source in record.get("recovery_observers", {}).items():
        if current and key == str(current["command"]["pid"]):
            _pg_require(source == current, "recovery observer provenance drift")
            continue
        command = source["command"]
        pid = command["pid"]
        matching = [event for event in receipt["events"] if all(event.get(field) == command.get(field)
                    for field in ("action", "pid", "pgid", "birth", "argv", "recovery_request_digest"))]
        _pg_require(key == str(pid) and len(matching) == 1
                    and source["authority_digest"] == receipt["quiesce"]["authority_digest"]
                    and source["launcher"] == _pg_q_recovery_launcher(request, receipt)
                    and command["argv"] == [old["python_executable"], "-B", source["launcher"]["path"], "--formal-startup"]
                    and bool(SHA256_PATTERN.fullmatch(str(command.get("recovery_request_digest", ""))))
                    and command["pgid"] == pid and command["birth"] == source["birth"]
                    and source["self_provenance"]["source"] == "same-receipt-os-self"
                    and source["self_provenance"]["row"]["pid"] == pid
                    and source["self_provenance"]["row"]["pgid"] == pid
                    and source["self_provenance"]["row"]["birth"] == command["birth"]
                    and source["self_provenance"]["row"]["command"] == " ".join(command["argv"])
                    and ((matching[0].get("child_terminal") is True and matching[0].get("group_terminal") is True)
                         or matching[0].get("terminal_revalidation", {}).get("group_absent") is True)
                    and not set(source["members"]).intersection(record["active"])
                    and all(record["processes"].get(member, {}).get("birth") == birth
                            for member, birth in source["member_births"].items()),
                    "prior recovery observer lineage/terminal UNKNOWN")
        try:
            birth = _pg_activation()._process_birth_identity(pid, {"ppid": 0, "pgid": pid},
                {"processes": {str(pid): {"birth": source["birth"]}}})
        except (OSError, _pg_activation().RuntimeActivationError) as error:
            raise PromotionError(f"prior recovery observer birth UNKNOWN: {error}") from error
        _pg_require(birth is None, "prior recovery observer root still alive")
        members.update(source["members"])
        prior.append(source)
    if current is None and not prior:
        return None
    return {"command": current["command"] if current else None, "current": current,
            "members": sorted(members), "prior": prior}


def _pg_q_foreign_services(request, receipt, commands, old):
    """六服務的新 tick 只憑原封定 plist 與 fresh launchctl roots 認領。"""
    files = receipt["quiesce"]["authority"]["files"]
    activation = _pg_activation()
    _pg_require(activation.capture_file_identity(request.old_manifest_path) == files["old_manifest"]
                and runtime_manifest.load_manifest(request.old_manifest_path) == old, "foreign cohort old manifest drift")
    labels = tuple(label for label in runtime_manifest.SERVICE_LABELS if label != PUBGUARD_LABELS[0])
    for label in labels:
        _pg_require(activation.capture_file_identity(request.launch_agents_dir / f"{label}.plist")
                    == files["old_plists"][label], "foreign cohort old plist drift")
    services = _pg_observe(request, commands, labels)
    for row in services.values():
        _pg_require(row["topology"] in {"LOADED", "ABSENT"}, "foreign cohort topology UNKNOWN")
        if row["topology"] == "LOADED":
            identity = row.get("identity") or {}
            _pg_require(len(identity.get("pids", [])) <= 1 and len(identity.get("states", [])) == 1
                        and len(identity.get("runs", [])) == 1
                        and (identity.get("pids") or identity["states"][0] in activation.TERMINAL_SERVICE_STATES),
                        "foreign cohort process identity UNKNOWN")
    return services


def _pg_q_publisher_cohort(record, seeds, *, recovery_context=None):
    """只判讀 X 的 birth journal；共享 root 不是 publisher 的 kill 權威。"""
    processes = record["processes"]
    cohorts = {label: set(pids) for label, pids in seeds.items()}
    _pg_require(set(cohorts) == set(runtime_manifest.SERVICE_LABELS), "publisher cohort seeds UNKNOWN")
    for cohort in cohorts.values():
        _pg_require(all(str(pid) in processes for pid in cohort), "publisher birth missing")
        while True:
            groups = {processes[str(pid)]["pgid"] for pid in cohort}
            expanded = cohort | {int(pid) for pid, row in processes.items()
                                 if row["ppid"] in cohort or row["pgid"] in groups}
            if expanded == cohort:
                break
            cohort.update(expanded)
    observer = _pg_q_recovery_observer(*recovery_context, record) if recovery_context is not None else None
    claimed = set(observer["members"] if observer else ())
    for cohort in cohorts.values():
        _pg_require(not claimed.intersection(cohort), "shared process group/observer ownership UNKNOWN")
        claimed.update(cohort)
    _pg_require(claimed == {int(pid) for pid in processes}, "unattributed shared-root process UNKNOWN")
    return cohorts[PUBGUARD_LABELS[0]]


def _pg_q_publisher_boundary(request, receipt, commands, old, *, capture=False, record_event=True):
    """保留同一 X journal；未知不洗掉。parent 持 controller 鎖，child 不寫 receipt。"""
    activation = _pg_activation()
    _pg_require(request.admission_mode == "supervised_pause", "publisher cohort requires supervised admission")
    _pg_require(record_event or (not capture and commands.receipt is None),
                "receipt-free publisher check cannot capture or journal commands")
    q = receipt["quiesce"]
    journal = request.transaction_root / "supervised-publisher.processes.json"
    if capture:
        _pg_require("publisher_cohort" not in q and not journal.exists(), "publisher cohort already exists")
        before = _pg_observe(request, commands, runtime_manifest.SERVICE_LABELS)
    else:
        cohort = q.get("publisher_cohort", {})
        _pg_require(q.get("publisher_cohort_digest") == _json_digest(cohort)
                    and cohort.get("authority_digest") == q["authority_digest"]
                    and cohort.get("journal") == str(journal), "publisher cohort authority changed")
        _pg_require(journal.is_file(), "publisher cohort journal missing")
        _pg_q_recovery_launcher(request, receipt)
        foreign_before = _pg_q_foreign_services(request, receipt, commands, old)
    event = (_pg_event(request, receipt, "publisher-cohort-capture" if capture else "publisher-cohort-terminal",
                       journal=str(journal)) if record_event else None)
    result = activation.run_process_boundary(journal_path=journal,
        timeout_seconds=min(60, max(0.01, commands.deadline - time.monotonic())),
        domain=f"gui/{os.getuid()}", owned_roots={field: old[field] for field in runtime_manifest.PATH_FIELDS},
        mode="observe", arguments=runtime_manifest.SERVICE_LABELS, runner=commands)
    _pg_require(result.get("status") == "OBSERVED" and result.get("resample_required") is False,
                "publisher cohort observation UNKNOWN/resample")
    record = activation._load_boundary_record(journal)
    _pg_require(record.get("status") != "UNKNOWN_OR_FAILED" and not record["resample_required"]
                and sorted(record.get("active", [])) == sorted(result.get("active", [])),
                "publisher cohort journal UNKNOWN")
    if capture:
        after = _pg_observe(request, commands, runtime_manifest.SERVICE_LABELS)
        _pg_require(before == after and all(row["topology"] == "LOADED" for row in before.values()),
                    "publisher capture topology changed")
        seeds = {}
        for label, row in before.items():
            identity = row.get("identity") or {}
            _pg_require(len(identity.get("states", [])) == 1 and len(identity.get("runs", [])) == 1,
                        "publisher service identity UNKNOWN")
            pids = identity.get("pids", [])
            _pg_require(len(pids) <= 1 and (pids or identity["states"][0] in activation.TERMINAL_SERVICE_STATES),
                        "publisher seed identity UNKNOWN")
            seeds[label] = pids
        cohort = {"authority_digest": q["authority_digest"], "journal": str(journal), "seeds": seeds,
                  "publisher_service": before[PUBGUARD_LABELS[0]],
                  "births": {pid: row["birth"] for pid, row in record["processes"].items()}}
    else:
        for pid, birth in cohort["births"].items():
            _pg_require(record["processes"].get(pid, {}).get("birth") == birth, "publisher birth lineage drift")
    seeds = {label: list(pids) for label, pids in cohort["seeds"].items()}
    observer = None
    try:
        if not capture:
            foreign_after = _pg_q_foreign_services(request, receipt, commands, old)
            _pg_require(foreign_before == foreign_after, "foreign cohort changed during observation")
            for label, row in foreign_after.items():
                seeds[label] = sorted(set(seeds[label]) | set((row.get("identity") or {}).get("pids", [])))
        publisher = _pg_q_publisher_cohort(record, seeds,
            recovery_context=(request, receipt, old) if not capture else None)
        if not capture:
            observer = _pg_q_recovery_observer(request, receipt, old, record)
    except PromotionError as error:
        # 分類 UNKNOWN 也必須耐久；不能下次以新的 seed 洗掉未解血緣。
        record.update(status="UNKNOWN_OR_FAILED", error=str(error))
        activation._write_private_json(journal, record)
        raise
    active = sorted(publisher.intersection(result["active"]))
    if capture:
        q.update(publisher_cohort=cohort, publisher_cohort_digest=_json_digest(cohort))
    else:
        _pg_require(not active, "publisher cohort active parent/descendant; preserve")
    if observer and observer["current"]:
        # child 只更新原 journal；parent 日後核 terminal 時仍有原始身份可追溯。
        source = observer["current"]
        record.setdefault("recovery_observers", {})[str(source["command"]["pid"])] = source
        activation._write_private_json(journal, record)
    facts = {"active": active, "resample_required": False,
        "publisher_pids": sorted(publisher), "cohort_digest": q["publisher_cohort_digest"],
        "journal_digest": _json_digest(record), "observation": record, "seeds": seeds,
        "foreign_services": foreign_after if not capture else {}, "recovery_observer": observer}
    if record_event:
        _pg_finish(request, receipt, event, result=facts)
        return event
    return facts


def _pg_q_wait_publisher_bootout(request, receipt, commands, event, after):
    """只等同 owned publisher 的 SIGTERMed；不重送控制，不將未知當作退出。"""
    _pg_require(event.get("phase") == "pre-ex-publisher" and event.get("label") == PUBGUARD_LABELS[0]
                and request.admission_mode == "supervised_pause", "publisher bootout pending phase invalid")
    before = event["before"]
    identity = before.get("identity") or {}
    pids = identity.get("pids", [])
    q = receipt["quiesce"]
    cohort = q["publisher_cohort"]
    _pg_require(len(pids) == 1 and type(pids[0]) is int and pids[0] > 1
                and q["publisher_cohort_digest"] == _json_digest(cohort)
                and cohort["authority_digest"] == q["authority_digest"]
                and cohort["seeds"][PUBGUARD_LABELS[0]] == pids,
                "publisher bootout pending cohort UNKNOWN")
    pid = pids[0]
    journal = request.transaction_root / "supervised-publisher.processes.json"
    _pg_require(cohort["journal"] == str(journal), "publisher bootout pending journal drift")
    while after["topology"] != "ABSENT":
        event.update(returncode=0, after=after)
        _pg_save(request, receipt)
        current = after.get("identity") or {}
        _pg_require(after["topology"] == "LOADED" and after.get("label") == before.get("label")
                    and after.get("target") == before.get("target") and current.get("states") == ["SIGTERMed"]
                    and all(current.get(key) == identity.get(key) for key in ("paths", "runs", "pids")),
                    "publisher bootout pending identity UNKNOWN")
        record = _pg_activation()._load_boundary_record(journal)
        row = record["processes"].get(str(pid), {})
        birth = cohort["births"].get(str(pid))
        _pg_require(record.get("status") == "OBSERVED" and record["resample_required"] is False
                    and isinstance(birth, list) and len(birth) == 2
                    and all(type(value) is int for value in birth) and birth[0] > 0 and 0 <= birth[1] < 1000000
                    and row.get("birth") == birth, "publisher bootout pending birth/resample UNKNOWN")
        probe = {"processes": {str(pid): dict(row)}, "resample_required": False}
        try:
            observed_birth = _pg_activation()._process_birth_identity(pid, row, probe)
        except (OSError, _pg_activation().RuntimeActivationError) as error:
            raise PromotionError(f"publisher bootout pending birth UNKNOWN: {error}") from error
        # helper 的 None 僅代表 libproc＋kill0 已證舊 PID 消失；仍須等 launchd 真 ABSENT。
        _pg_require((observed_birth == birth and probe["resample_required"] is False)
                    or (observed_birth is None and probe["resample_required"] is True),
                    "publisher bootout pending birth/resample UNKNOWN")
        event.setdefault("pending_observations", []).append({"after": after,
            "birth": observed_birth, "known_old_pid_absent": observed_birth is None})
        _pg_save(request, receipt)
        remaining = commands.deadline - time.monotonic()
        _pg_require(remaining > 0, "publisher bootout pending deadline exceeded")
        time.sleep(min(0.1, remaining))
        after = _pg_observe(request, commands, (PUBGUARD_LABELS[0],))[PUBGUARD_LABELS[0]]
    return after


def _pg_q_stop(request, receipt, commands, label, *, phase):
    """兩個真控制事件；只有明示 publisher 模式允許 pre-EX 中斷。"""
    _pg_require(phase == "ex" or (phase == "pre-ex-publisher" and label == PUBGUARD_LABELS[0]
                and request.admission_mode == "supervised_pause"), "quiesce control phase invalid")
    if phase == "ex":
        runtime_manifest.assert_runtime_shutdown_lease(Path(receipt["quiesce"]["authority"]["files"]["shutdown_lease"]["path"]).parent)
    event = _pg_event(request, receipt, "quiesce-disable", label=label, phase=phase)
    result = commands(["launchctl", "disable", f"gui/{os.getuid()}/{label}"])
    after = _pg_activation().read_disabled_service_labels(runtime_manifest.SERVICE_LABELS, runner=commands)
    _pg_finish(request, receipt, event, returncode=result.returncode, disabled_after=sorted(after))
    _pg_require(result.returncode == 0 and label in after, "quiesce disable outcome UNKNOWN")
    if phase == "ex":
        latest = _pg_q_wait_idle(request, receipt, commands, (label,))
        _pg_require(_pg_q_idle(latest), "active parent before bootout; not stopped")
    else:
        latest = _pg_observe(request, commands, (label,))
        cohort = receipt["quiesce"]["publisher_cohort"]
        _pg_require(_pg_activation()._same_launchctl_root_identity(cohort["publisher_service"], latest[label]),
                    "publisher root changed after cohort capture; preserve")
    event = _pg_event(request, receipt, "quiesce-bootout", label=label, before=latest[label], phase=phase)
    previous_deadline = commands.deadline
    if phase == "pre-ex-publisher":
        commands.deadline = min(previous_deadline, time.monotonic() + min(10, request.command_timeout_seconds))
    try:
        result = commands(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])
        after = _pg_observe(request, commands, (label,))[label]
        if phase == "pre-ex-publisher" and result.returncode == 0 and after["topology"] != "ABSENT":
            after = _pg_q_wait_publisher_bootout(request, receipt, commands, event, after)
    finally:
        commands.deadline = previous_deadline
    _pg_finish(request, receipt, event, returncode=result.returncode, after=after)
    _pg_require(result.returncode == 0 and after["topology"] == "ABSENT", "quiesce bootout outcome UNKNOWN")


def _pg_q_proof(request, commands, *, paused=True, capacity_stop_target=None, restoring=False, resume_prepare=False):
    receipt = _pg_activation().load_action_receipt(_pg_receipt_path(request))
    qrequest = _pg_q_request(request)
    if qrequest.capacity_stop_handoff:
        _pg_require(qrequest.admission_mode == "passive", "capacity stop handoff requires passive quiesce")
    old, authority = _pg_q_authority(qrequest, receipt, commands, current_old=paused,
                                     capacity_stop_target=capacity_stop_target, restoring=restoring)
    q = receipt["quiesce"]
    proof = q.get("proof", {})
    labels = runtime_manifest.SERVICE_LABELS
    _pg_require(q.get("proof_digest") == _json_digest(proof)
                and proof.get("authority_digest") == q["authority_digest"]
                and bool(SHA1_PATTERN.fullmatch(str(proof.get("frozen_before_sha", ""))))
                and proof.get("ex_released") is True
                and proof.get("disabled") == sorted(labels)
                and set(proof.get("observed", {})) == set(labels)
                and all(row["topology"] == "ABSENT" for row in proof["observed"].values()),
                "quiesce proof missing or changed")
    _pg_require(proof.get("lease") == {key: authority["files"]["shutdown_lease"][key]
                                      for key in ("device", "inode")}, "quiesce EX proof lineage mismatch")
    events = proof.get("owned_events", [])
    stopped = qrequest.admission_mode == "operator_stopped"
    _pg_require(len(events) == (0 if stopped else 2 * len(labels)) and all(event.get("outcome") == "READBACK"
                and event.get("returncode") == 0 and event in receipt["events"] for event in events)
                and {(event["action"], event["label"]) for event in events}
                == (set() if stopped else {(action, label) for label in labels
                    for action in ("quiesce-disable", "quiesce-bootout")}),
                "quiesce owned readbacks incomplete")
    _pg_require(all(event["label"] in event.get("disabled_after", [])
                    if event["action"] == "quiesce-disable" else event.get("after", {}).get("topology") == "ABSENT"
                    for event in events), "quiesce owned control readback invalid")
    mode = qrequest.admission_mode
    _pg_require(proof.get("admission_mode", "passive") == mode, "quiesce proof mode mismatch")
    if qrequest.capacity_stop_handoff:
        _pg_require(all(event.get("phase") == "ex" for event in events),
                    "capacity stop handoff requires EX-only quiesce controls")
    if stopped:
        # 已停用由本入口重新實測，不冒充本交易曾執行 disable／bootout。
        controls = {"quiesce-disable", "quiesce-bootout", "quiesce-enable", "quiesce-bootstrap"}
        ex = [e for e in receipt["events"] if e["action"] == "quiesce-acquire-ex"]
        boundaries = [e for e in receipt["events"] if e["action"] == "quiesce-process-boundary"]
        _pg_require(not any(e["action"] in controls for e in receipt["events"])
                    and len(ex) == 1 and ex[0].get("outcome") == "READBACK"
                    and ex[0].get("lease") == proof["lease"] and len(boundaries) == 2
                    and all(e.get("outcome") == "READBACK" and e.get("result", {}).get("status") == "OBSERVED"
                        and e["result"].get("active") == [] and e["result"].get("resample_required") is False
                        and receipt["events"].index(e) > receipt["events"].index(ex[0]) for e in boundaries),
                    "stopped admission EX/process evidence incomplete")
    if mode == "supervised_pause":
        actual = [e for e in receipt["events"] if e["action"] in {"quiesce-disable", "quiesce-bootout"}]
        _pg_require(events == actual and [(e["action"], e["label"], e.get("phase")) for e in events[:2]] == [
            ("quiesce-disable", PUBGUARD_LABELS[0], "pre-ex-publisher"),
            ("quiesce-bootout", PUBGUARD_LABELS[0], "pre-ex-publisher")]
            and all(e.get("phase") == "ex" and e["label"] != PUBGUARD_LABELS[0] for e in events[2:]),
            "quiesce mode-aware control phases changed")
        terminal = proof.get("publisher_terminal", {})
        cohort = q.get("publisher_cohort", {})
        _pg_require(q.get("publisher_cohort_digest") == _json_digest(cohort)
                    and cohort.get("authority_digest") == q["authority_digest"]
                    and terminal.get("action") == "publisher-cohort-terminal" and terminal in receipt["events"]
                    and terminal.get("outcome") == "READBACK"
                    and terminal.get("result", {}).get("active") == []
                    and terminal["result"].get("resample_required") is False
                    and terminal["result"].get("cohort_digest") == q["publisher_cohort_digest"],
                    "quiesce publisher terminal proof missing or changed")
        facts = terminal["result"]
        observation = facts.get("observation", {})
        _pg_require(facts.get("journal_digest") == _json_digest(observation)
                    and observation.get("status") != "UNKNOWN_OR_FAILED"
                    and observation.get("resample_required") is False
                    and all(observation.get("processes", {}).get(pid, {}).get("birth") == birth
                            for pid, birth in cohort["births"].items()),
                    "quiesce publisher observation changed")
        expected_seeds = {label: list(pids) for label, pids in cohort["seeds"].items()}
        foreign = facts.get("foreign_services", {})
        _pg_require(set(foreign) == set(labels) - {PUBGUARD_LABELS[0]}
                    and facts.get("recovery_observer") is None, "quiesce foreign/observer proof invalid")
        for label, row in foreign.items():
            _pg_require(row.get("topology") in {"LOADED", "ABSENT"}, "quiesce foreign topology UNKNOWN")
            expected_seeds[label] = sorted(set(expected_seeds[label]) | set((row.get("identity") or {}).get("pids", [])))
        _pg_require(facts.get("seeds") == expected_seeds, "quiesce publisher/foreign seeds changed")
        publisher = _pg_q_publisher_cohort(observation, expected_seeds)
        _pg_require(facts.get("publisher_pids") == sorted(publisher)
                    and not publisher.intersection(observation.get("active", [])),
                    "quiesce publisher terminal evidence invalid")
        timeline = receipt["events"]
        ex = [e for e in timeline if e["action"] == "quiesce-acquire-ex" and e.get("outcome") == "READBACK"]
        _pg_require(len(ex) == 1 and ex[0].get("timeout_seconds") == 5 and ex[0].get("lease") == proof["lease"]
                    and timeline.index(events[1]) < timeline.index(terminal) < timeline.index(ex[0])
                    < timeline.index(events[2]), "quiesce phase order invalid")
    _pg_require(receipt.get("status") not in {"CANCELLED", "RESUMING"},
                "quiesce receipt no longer paused")
    if isinstance(request, PublisherGuardRequest):
        _pg_require(request.before_sha == proof["frozen_before_sha"] and request.remote_ref == qrequest.remote_ref,
                    "candidate does not descend from frozen quiesce remote")
    if paused:
        _pg_require((receipt.get("status") == "QUIESCED" and "plan" not in receipt)
                    or (resume_prepare and receipt.get("status") == "PREPARING" and "plan" in receipt),
                    "initial admission requires fresh quiesced transaction or sealed interrupted prepare")
        _pg_require(_pg_q_remote(qrequest, commands) == proof["frozen_before_sha"], "quiesce remote drift")
        observed = _pg_observe(qrequest, commands, labels)
        _pg_require(all(row["topology"] == "ABSENT" for row in observed.values())
                    and _pg_activation().read_disabled_service_labels(labels, runner=commands) == set(labels),
                    "quiesce requires all ABSENT and disabled")
    # 只封不可變事實；不把 lifecycle events／updated_at 帶進 plan digest。
    return {"authority": authority, "authority_digest": q["authority_digest"],
            "proof": proof, "proof_digest": q["proof_digest"]}


def _pg_cancel_quiesce_locked(request, receipt, commands):
    if receipt.get("plan", {}).get("closed_capacity_history") is not None:
        _pg_require(_pg_preservation().verify_closed_history(request, receipt)["status"] == "BEFORE",
                    "RESUME_REQUIRED: closed history requires same-receipt recover")
    _pg_require(not any(e.get("action") in {"preserve-inflight", "archive-closed-capacity", "retire-closed-capacity"}
                        for e in receipt.get("events", [])),
                "RESUME_REQUIRED: inflight preservation started; same-receipt recover required")
    """只恢復本操作的 disable／bootout；UNKNOWN 不猜，原 actor／資料不寫。"""
    _pg_require("plan" not in receipt or not _pg_handoff_published(receipt),
                "barrier published; only same-receipt forward recover")
    attempted_push = any(event["action"] == "source-push" for event in receipt["events"])
    # 尚未推送時，即使容量已轉低，也只恢復仍受原事故圍欄保護的服務。
    old, authority = _pg_q_authority(request, receipt, commands, require_capacity=attempted_push, restoring=True,
                                    allow_legacy_readonly_cancel_reader=not attempted_push)
    legacy = _pg_legacy_readonly_cancel_event(request, receipt, commands) if not attempted_push else None
    _pg_resume_commands(request, receipt, legacy_readonly_cancel=legacy)
    if attempted_push:
        _pg_require(_json_digest(receipt["plan"]) == receipt.get("plan_digest"), "cancel sealed plan digest mismatch")
        promoted = _pg_promotion_request_payload(receipt["plan"]["request"])
        _pg_require(receipt["plan"]["quiesce"] == _pg_q_proof(promoted, commands, paused=False, restoring=True),
                    "cancel push authority mismatch")
        remote = _pg_remote(promoted, commands, expected_release=receipt["plan"].get("release"))
        _pg_require(remote["status"] == "OLD" and remote.get("release_tag") is None,
                    "push OLD/tag absent not proven; only same-receipt forward recover")
    else:
        # 無我方 push，當輪自然發文或外部 main 前進不是阻止恢復舊服務的理由。
        _pg_q_origin(request, commands)
    labels = runtime_manifest.SERVICE_LABELS
    if request.admission_mode == "supervised_pause" and any(
            e["action"] in {"quiesce-disable", "quiesce-bootout"} and e.get("label") == PUBGUARD_LABELS[0]
            for e in receipt["events"]):
        # 六服務可以仍忙；只證本次 publisher cohort，不等全 root 清空，也不強殺。
        _pg_q_publisher_boundary(request, receipt, commands, old)
    observed = _pg_observe(request, commands, labels)
    disabled = _pg_activation().read_disabled_service_labels(labels, runner=commands)
    events = receipt["events"]
    if request.admission_mode == "operator_stopped":
        _pg_require(not receipt.get("touched_labels") and all(v["topology"] == "ABSENT" for v in observed.values())
                    and disabled == set(labels) and not any(e["action"] in {
                        "quiesce-disable", "quiesce-bootout", "quiesce-enable", "quiesce-bootstrap",
                        "install-plist", "enable-service", "bootout", "bootstrap"} for e in events)
                    and not os.path.lexists(Path(old["publisher_state_root"]) / "push-outcome-unresolved.json"),
                    "stopped cancel authority changed; same-receipt recovery required")
        receipt["status"] = "CANCELLED"
        _pg_save(request, receipt)
        return receipt
    owns = lambda action, label: any(e["action"] == action and e.get("label") == label for e in events)
    for label in labels:
        _pg_require(observed[label]["topology"] != "UNKNOWN", "cancel topology UNKNOWN")
        _pg_require(label not in disabled or owns("quiesce-disable", label), "cancel foreign disable")
        if observed[label]["topology"] == "ABSENT":
            _pg_require(owns("quiesce-bootout", label), "cancel foreign absent service")
        elif owns("quiesce-bootout", label):
            # INTENT／失敗回傳不能證明載入權屬；成功 readback 也必須與現役 identity 相符。
            restored = any(e["action"] == "quiesce-bootstrap" and e.get("label") == label
                           and e.get("outcome") == "READBACK" and e.get("returncode") == 0
                           and _pg_activation()._same_launchctl_root_identity(e.get("after", {}), observed[label])
                           for e in events)
            stopped = any(e["action"] == "quiesce-bootout" and e.get("label") == label
                          and e.get("after", {}).get("topology") == "ABSENT" for e in events)
            _pg_require(restored or (not stopped and _pg_activation()._same_launchctl_root_identity(
                        authority["original_services"][label], observed[label])), "cancel foreign loaded authority")
    # 同權威的 publication control 必須先交原 owner 收斂，不能先復活普通 tick。
    # 放在 cohort／既有身分 gate 之後、任何 enable/bootstrap 之前，涵蓋 native 自動 abort。
    state = Path(old["publisher_state_root"])
    try:
        _pg_require(state.resolve(strict=True) == state and state.is_dir()
                    and Path(authority["files"]["shutdown_lease"]["path"]).parent == state,
                    "PUBLICATION_RECOVERY_REQUIRED: publication state authority UNKNOWN")
        try:
            (state / "push-outcome-unresolved.json").lstat()
        except FileNotFoundError:
            # 無 marker 只沿既有 cancel；不封 no-push 證明、不讀缺檔補空物件。
            pass
        else:
            raise PromotionError("PUBLICATION_RECOVERY_REQUIRED: preserve same-receipt publication control; recover before cancel")
    except OSError as error:
        raise PromotionError(f"PUBLICATION_RECOVERY_REQUIRED: publication control UNKNOWN: {error}") from error
    receipt["status"] = "RESUMING"
    _pg_save(request, receipt)
    for label in labels:
        if label in disabled:
            event = _pg_event(request, receipt, "quiesce-enable", label=label)
            result = commands(["launchctl", "enable", f"gui/{os.getuid()}/{label}"])
            after = _pg_activation().read_disabled_service_labels(labels, runner=commands)
            _pg_finish(request, receipt, event, returncode=result.returncode, disabled_after=sorted(after))
            _pg_require(result.returncode == 0 and label not in after, "quiesce enable outcome UNKNOWN")
        if observed[label]["topology"] == "ABSENT":
            # 每個 bootstrap 前再次驗舊檔身分，不覆寫外來 authority。
            _pg_require(_pg_activation().capture_file_identity(request.launch_agents_dir / f"{label}.plist")
                        == authority["files"]["old_plists"][label], "cancel old plist drift")
            _pg_require(_pg_observe(request, commands, (label,))[label]["topology"] == "ABSENT",
                        "cancel foreign load before bootstrap")
            event = _pg_event(request, receipt, "quiesce-bootstrap", label=label)
            result = commands(["launchctl", "bootstrap", f"gui/{os.getuid()}",
                               str(request.launch_agents_dir / f"{label}.plist")])
            after = _pg_observe(request, commands, (label,))[label]
            _pg_finish(request, receipt, event, returncode=result.returncode, after=after)
            _pg_require(result.returncode == 0 and after["topology"] == "LOADED", "quiesce bootstrap outcome UNKNOWN")
    _pg_require(all(row["topology"] == "LOADED" for row in _pg_observe(request, commands, labels).values())
                and not _pg_activation().read_disabled_service_labels(labels, runner=commands), "resume readback UNKNOWN")
    if request.capacity_stop_handoff:
        _pg_capacity_stop_match(old, authority["files"]["guard_stop_authority"], require_capacity=attempted_push)
    receipt["status"] = "CANCELLED"
    _pg_save(request, receipt)
    return receipt


def _pg_q_resume_error(request, receipt, runner, original):
    try:
        qrequest = _pg_q_request(request)
        commands = _PublisherGuardCommands(qrequest, receipt, runner)
        with _pg_watchdog(60):
            _pg_cancel_quiesce_locked(qrequest, receipt, commands)
    except BaseException as resume:
        receipt["status"] = "RESUME_REQUIRED"
        receipt.setdefault("errors", []).append({"phase": "resume", "error": str(resume), "original_error": str(original)})
        _pg_save(request, receipt)
        raise PromotionError(f"RESUME_REQUIRED: {original}; resume: {resume}") from original


def cancel_quiesce_publisher_guard(request: PublisherGuardQuiesceRequest, *, runner=None):
    """跨 candidate build／test 命令的 operator finally 必須明確呼叫；斷電後也用此入口。

    CLI 來源須固定且與 candidate source clone 分離。SIGKILL／斷電沒有自動恢復服務。
    push UNKNOWN／TARGET 只允許原 receipt forward recover，禁止第二次 push。
    """
    _pg_q_roots(request)
    with _pg_controller_lock(request):
        receipt = _pg_activation().load_action_receipt(_pg_receipt_path(request))
        try:
            with _pg_watchdog(60):
                return _pg_cancel_quiesce_locked(request, receipt, _PublisherGuardCommands(request, receipt, runner))
        except BaseException as error:
            receipt["status"] = "RESUME_REQUIRED"
            receipt.setdefault("errors", []).append({"phase": "cancel", "error": str(error)})
            _pg_save(request, receipt)
            raise PromotionError(f"RESUME_REQUIRED: {error}") from error


def quiesce_publisher_guard(request: PublisherGuardQuiesceRequest, *, runner=None):
    """預設自然等候；明示模式只在 pre-EX owned 中斷 publisher，不虛構 ACK／barrier。"""
    _pg_q_roots(request)
    _pg_require(not request.transaction_root.exists(), "quiesce requires fresh transaction")
    commands = _PublisherGuardCommands(request, runner=runner)
    with _pg_watchdog(300):
        old, files = _pg_q_files(request, commands)
        before = _pg_q_remote(request, commands)
        labels = runtime_manifest.SERVICE_LABELS
        observed = _pg_observe(request, commands, labels)
        stopped = request.admission_mode == "operator_stopped"
        _pg_require(all(row["topology"] == ("ABSENT" if stopped else "LOADED") for row in observed.values()),
                    "quiesce old topology does not match admission mode")
        disabled = sorted(_pg_activation().read_disabled_service_labels(labels, runner=commands))
        _pg_require(disabled == (sorted(labels) if stopped else []), "quiesce disabled admission mismatch")
    request.transaction_root.mkdir(mode=0o700)
    _pg_activation()._fsync_directory(request.transaction_root.parent)
    with _pg_controller_lock(request), _pg_watchdog(request.wait_timeout_seconds):
        if request.admission_mode == "supervised_pause":
            # entry 讀取與全域 flock 之間可能有另一 receipt；控制前重驗全部原權威。
            fresh_old, fresh_files = _pg_q_files(request, commands)
            fresh_observed = _pg_observe(request, commands, labels)
            _pg_require(fresh_files == files and fresh_old == old
                        and all(row["topology"] == "LOADED" for row in fresh_observed.values())
                        and not _pg_activation().read_disabled_service_labels(labels, runner=commands),
                        "quiesce entry authority changed before control")
            observed, before = fresh_observed, _pg_q_remote(request, commands)
        authority = {"request": _pg_request_payload(request), "remote_ref": request.remote_ref, "entry_remote_sha": before,
                     "files": files, "original_services": observed, "original_disabled": disabled,
                     "injected_runner": runner is not None}
        receipt = {"status": "QUIESCING", "quiesce": {"authority": authority, "authority_digest": _json_digest(authority)},
                   "events": [], "errors": [], "attempts": []}
        _pg_save(request, receipt)
        commands.receipt = receipt
        acquired = False
        try:
            commands.deadline = time.monotonic() + request.wait_timeout_seconds
            supervised = request.admission_mode == "supervised_pause"
            publisher_terminal = None
            if supervised:
                _pg_q_publisher_boundary(request, receipt, commands, old, capture=True)
                _pg_q_stop(request, receipt, commands, PUBGUARD_LABELS[0], phase="pre-ex-publisher")
                publisher_terminal = _pg_q_publisher_boundary(request, receipt, commands, old)
            elif not stopped:
                while not _pg_q_idle(_pg_observe(request, commands, labels)):
                    _pg_require(time.monotonic() < commands.deadline, "natural publisher round wait timeout")
                    time.sleep(min(0.1, max(0, commands.deadline - time.monotonic())))
            commands.deadline = time.monotonic() + 60
            # 同一 watchdog 延續至 proof 與例外復原，不能在 EX 釋放後留下預設 signal 空窗。
            signal.setitimer(signal.ITIMER_REAL, 60)
            stop_authority = _pg_q_clear(request, old)
            if request.capacity_stop_handoff:
                _pg_require(stop_authority == files["guard_stop_authority"],
                            "capacity stop handoff authority changed before EX")
            ex_event = _pg_event(request, receipt, "quiesce-acquire-ex", timeout_seconds=5) if (supervised or stopped) else None
            with runtime_manifest.runtime_shutdown_lease(Path(old["publisher_state_root"]), timeout_seconds=5) as fd:
                acquired = True
                held = os.fstat(fd)
                lease = {key: files["shutdown_lease"][key] for key in ("device", "inode")}
                _pg_require((held.st_dev, held.st_ino) == (lease["device"], lease["inode"]),
                            "quiesce held EX lineage drift")
                if ex_event is not None:
                    _pg_finish(request, receipt, ex_event, lease=lease)
                _pg_q_authority(request, receipt, commands)
                _pg_require(_pg_activation().read_disabled_service_labels(labels, runner=commands)
                            == (set(labels) if stopped else {PUBGUARD_LABELS[0]} if supervised else set()),
                            "quiesce disabled drift under EX")
                if request.capacity_stop_handoff:
                    # 保留全量即時容量查證，放在最終程序取樣之前；其後仍重核原權威。
                    _pg_capacity_stop_match(old, stop_authority)
                remaining = () if stopped else tuple(label for label in labels if not supervised or label != PUBGUARD_LABELS[0])
                if not stopped:
                    _pg_q_wait_idle(request, receipt, commands, remaining,
                                    absent_labels=(PUBGUARD_LABELS[0],) if supervised else ())
                else:
                    _pg_require(all(row["topology"] == "ABSENT" for row in
                                    _pg_observe(request, commands, labels).values()), "stopped service loaded under EX")
                _pg_q_no_processes(request, receipt, commands, old)
                if request.capacity_stop_handoff:
                    terminal_boot = _pg_capacity_stop().verify_old(request, old, commands)
                    if terminal_boot is not None:
                        _pg_capacity_stop_match(old, stop_authority, require_capacity=False)
                        _pg_event(request, receipt, "d648-old-observed", boot_epoch=terminal_boot,
                                  lease=lease, authority_digest=_json_digest(stop_authority))
                for label in remaining:
                    _pg_q_stop(request, receipt, commands, label, phase="ex")
                observed = _pg_observe(request, commands, labels)
                disabled = sorted(_pg_activation().read_disabled_service_labels(labels, runner=commands))
                _pg_require(all(row["topology"] == "ABSENT" for row in observed.values())
                            and disabled == sorted(labels), "quiesce readback not ABSENT+disabled")
                _pg_q_no_processes(request, receipt, commands, old)
                frozen_before = _pg_q_remote(request, commands)
            # 離開真 lease context 並證明 FD 已關閉後，才封成 QUIESCED。
            try:
                os.fstat(fd)
            except OSError as error:
                _pg_require(error.errno == 9, "quiesce EX release UNKNOWN")
            else:
                raise PromotionError("quiesce EX still held")
            proof = {"authority_digest": receipt["quiesce"]["authority_digest"], "ex_released": True, "lease": lease,
                     "frozen_before_sha": frozen_before,
                     "observed": observed, "disabled": disabled,
                     "owned_events": [dict(e) for e in receipt["events"]
                                      if e["action"] in {"quiesce-disable", "quiesce-bootout"}]}
            if stopped:
                proof["admission_mode"] = request.admission_mode
            elif supervised:
                proof.update(admission_mode=request.admission_mode, publisher_terminal=dict(publisher_terminal))
            receipt["quiesce"].update(proof=proof, proof_digest=_json_digest(proof))
            receipt["status"] = "QUIESCED"
            _pg_save(request, receipt)
            return receipt
        except BaseException as error:
            # 原 handler 仍在；復原有自己的 60 秒 watchdog，先交還 alarm 所有權。
            signal.setitimer(signal.ITIMER_REAL, 0)
            try:
                receipt["errors"].append({"phase": "quiesce", "error": str(error), "ex_acquired": acquired})
                _pg_save(request, receipt)
            finally:
                # error-save 本身收到 signal 時，原 handler 會再設五秒收尾 timer。
                signal.setitimer(signal.ITIMER_REAL, 0)
                _pg_q_resume_error(request, receipt, runner, error)
            raise PromotionError(str(error)) from error


def _pg_rebound_producer_environment(current, target, previous, following):
    """只投影各自版本已驗明的 API 模型固定欄位，其餘環境維持全等。"""
    environment = {key: value.replace(current["actor_root"], target["actor_root"])
                   for key, value in previous.items() if not key.startswith("PANTHEON_RUNTIME_")}
    keys = ("AGY_GEMINI_MODEL_ROUTE_CONFIG", "AGY_GEMINI_MODEL_ROUTE_CONFIG_DIGEST")
    if all(environment.get(key) == following.get(key) for key in keys):
        return environment
    from scripts.agy_seo_copy_pipeline import load_model_route_config, validate_gemini_api_model_capabilities

    configs = []
    for runtime, values in ((current, previous), (target, following)):
        route_path = Path(str(values.get(keys[0]) or ""))
        digest = str(values.get(keys[1]) or "")
        _pg_require(route_path.is_absolute() and not route_path.is_symlink()
                    and route_path.name == f"model-route-config-{digest}.json",
                    "producer model route identity is incomplete")
        try:
            source = load_model_route_config(Path(runtime["actor_root"]) / "config/agy_gemini_model_routes.v1.json")
            pinned = load_model_route_config(route_path)
            validate_gemini_api_model_capabilities(source)
        except ValueError as error:
            raise PromotionError("producer model route config is unavailable") from error
        _pg_require(route_path == pinned.path and source.digest == pinned.digest == digest,
                    "producer model route identity mismatch")
        for role, key in (("writer", "AGY_WRITER_MODEL"), ("reviewer", "AGY_REVIEWER_MODEL")):
            _pg_require(key not in values or values[key] == source.routes[role][0],
                        "producer model override differs from fixed route")
        configs.append(source)
    before, after = configs
    approved_writer_swap = {("gemini-3.5-flash-lite",), ("gemini-3.5-flash",)}
    _pg_require(before.routes == after.routes or (
        {before.routes["writer"], after.routes["writer"]} == approved_writer_swap
        and before.routes["reviewer"] == after.routes["reviewer"]),
        "producer model route transition is unsupported")
    for key in keys:
        environment[key] = following[key]
    if "AGY_WRITER_MODEL" in previous and "AGY_WRITER_MODEL" in following:
        environment["AGY_WRITER_MODEL"] = following["AGY_WRITER_MODEL"]
    return environment


def plan_publisher_guard(request: PublisherGuardRequest, *, runner=None) -> dict[str, Any]:
    """預設唯讀；封印實際入口、controller 與全部 staged authority。"""
    return _pg_plan(request, runner=runner)


def _pg_plan(request: PublisherGuardRequest, *, runner=None, integrity="read", resume_prepare=False) -> dict[str, Any]:
    commands = _PublisherGuardCommands(request, runner=runner)
    plan = _pg_spec(request, commands, integrity=integrity)
    if request.controlled_quiesce:
        _pg_require(plan["quiesce"] == _pg_q_proof(request, commands, resume_prepare=resume_prepare),
                    "quiesce plan authority mismatch")
    _pg_require(_pg_remote(request, commands, expected_release=plan.get("release"))["status"] == "OLD",
                "prepare requires observed remote OLD")
    _pg_check_five(request, commands, plan)
    _pg_require(not Path(plan["barrier"]).exists() and not Path(plan["ready_root"]).exists(),
                "new generation readiness must not exist before prepare")
    _pg_require(not runtime_manifest.shutdown_readiness_permit_path(Path(plan["state_root"])).exists(),
                "existing readiness permit cannot be replaced")
    labels = _pg_target_labels(plan)
    previous = _pg_observe(request, commands, labels)
    _pg_require(all(item["topology"] in {"LOADED", "ABSENT"} for item in previous.values()),
                "old pair identity UNKNOWN")
    plan["initial_services"] = previous
    plan["old_plists"] = {label: _pg_activation().capture_file_identity(
                            request.launch_agents_dir / f"{label}.plist") for label in labels}
    if labels != PUBGUARD_LABELS:
        current = _pg_load_manifest(request.old_manifest_path, commands)
        current_full = runtime_manifest.activation_service_labels(current) in (
            runtime_manifest.SERVICE_LABELS, runtime_manifest.PUBLISHER_PAUSED_LABELS)
        # 接受已停止但權威完整的 publisher；ABSENT 不取代後續 EX／後代程序檢查。
        _pg_require(all(previous[label]["topology"] in (
                        {"ABSENT"} if request.controlled_quiesce else {"LOADED"} if current_full else
                        {"LOADED", "ABSENT"} if label == PUBGUARD_LABELS[0] else
                        {"LOADED"} if label == PUBGUARD_LABELS[1] else {"ABSENT"})
                        for label in labels), "mixed previous topology mismatch")
        plan["previous_authorities"] = {label: item for label, item in
            _pg_previous_authorities(request, commands, current).items() if label in labels}
        plan["startup_semantics"] = {
            label: {"previous": _pg_startup_semantics(plistlib.loads(
                        (request.launch_agents_dir / f"{label}.plist").read_bytes())),
                    "target": _pg_startup_semantics(plistlib.loads(
                        Path(plan["staged_plists"][label]["path"]).read_bytes()))}
            for label in labels}
        plan["previous_disabled"] = sorted(_pg_activation().read_disabled_service_labels(labels, runner=commands))
        if request.controlled_quiesce:
            _pg_require(set(plan["previous_disabled"]) == set(labels), "quiesced labels must stay disabled")
        else:
            _pg_require(not set(plan["previous_disabled"]) & set(labels if current_full else PUBGUARD_LABELS),
                        "current pair must remain enabled")
        if current_full:
            # 只准Publisher從既有兩篇偏好退回單篇；排程與其他服務仍須完全一致。
            _pg_require(all(item["previous"] == item["target"] or (
                label == PUBGUARD_LABELS[0] and item["target"]["prefer_new_batch_size"] is None
                and item["previous"] == {**item["target"], "prefer_new_batch_size": "2"})
                for label, item in plan["startup_semantics"].items()),
                "current full startup semantics changed")
            target = _pg_load_manifest(request.new_manifest_path, commands)
            for label in labels:
                if label in PUBGUARD_LABELS:
                    continue
                previous_payload = plistlib.loads((request.launch_agents_dir / f"{label}.plist").read_bytes())
                target_payload = plistlib.loads(Path(plan["staged_plists"][label]["path"]).read_bytes())
                rebound = [value.replace(current["actor_root"], target["actor_root"])
                           for value in previous_payload["ProgramArguments"][17:]]
                environment = _pg_rebound_producer_environment(
                    current, target, previous_payload["EnvironmentVariables"], target_payload["EnvironmentVariables"])
                target_child = target_payload["ProgramArguments"][17:]
                same_arguments = rebound == target_child
                if label == "com.pantheon.agy-gemini-coordinator":
                    same_arguments = same_arguments or _pg_coordinator_locale_connection(rebound, target_child)
                _pg_require(same_arguments
                            and environment == {key: value for key, value in target_payload["EnvironmentVariables"].items()
                                                if not key.startswith("PANTHEON_RUNTIME_")},
                            "current full producer parameters changed")
    return {"status": "PLANNED", "plan_digest": _json_digest(plan), "plan": plan}


def _pg_prepare(request: PublisherGuardRequest, *, expected_plan_digest: str, runner=None,
                unopened_return_prepare=False):
    """任何 source 推送前封存恢復資料及 explicit push_source；prepare 本身不推送。"""
    activation = _pg_activation()
    previous = activation.load_action_receipt(_pg_receipt_path(request)) if unopened_return_prepare else None
    resume_prepare = previous is not None and previous.get("status") == "PREPARING"
    # 摘要含 Git 檔案指紋；與 plan 相同才算沿用那次完整性檢查。
    result = _pg_plan(request, runner=runner, integrity="sealed", resume_prepare=resume_prepare)
    _pg_require(result["plan_digest"] == expected_plan_digest, "expected plan digest mismatch")
    if request.controlled_quiesce:
        receipt = activation.load_action_receipt(_pg_receipt_path(request))
        if resume_prepare:
            _pg_require(receipt == previous and receipt.get("plan_digest") == expected_plan_digest
                        and receipt.get("plan") == result["plan"] and not receipt.get("attempts")
                        and not receipt.get("touched_labels") and receipt.get("remote") == {"status": "OLD"},
                        "interrupted return prepare authority changed")
        else:
            _pg_require(receipt.get("status") == "QUIESCED" and "plan" not in receipt,
                        "prepare must adopt fresh quiesced transaction")
            receipt.update(result)
            receipt.update(status="PREPARING", remote={"status": "OLD"}, touched_labels=[], permit=None, lease=None)
    else:
        _pg_require(not request.transaction_root.exists(), "transaction already exists; use recover")
        request.transaction_root.mkdir(mode=0o700)
        _pg_activation()._fsync_directory(request.transaction_root.parent)
        receipt = {**result, "status": "PREPARING", "events": [], "errors": [], "attempts": [],
                   "remote": {"status": "OLD"}, "touched_labels": [], "permit": None, "lease": None}
    _pg_save(request, receipt)
    event = _pg_event(request, receipt, "prepare-recovery-material")
    # 恢復只向前；舊 bytes 仍留存作檢核，絕不自動還原舊 actor。
    for label, identity in result["plan"]["staged_plists"].items():
        destination = request.transaction_root / f"{label}.target.plist"
        _pg_activation().maintenance_atomic(destination, Path(identity["path"]).read_bytes())
        _pg_require(file_sha256(destination) == identity["sha256"], "recovery payload readback mismatch")
    if _pg_target_labels(result["plan"]) != PUBGUARD_LABELS:
        for label, identity in result["plan"]["old_plists"].items():
            source = Path(identity["path"])
            _pg_require(_pg_activation().capture_file_identity(source) == identity, "previous plist drift before backup")
            destination = request.transaction_root / f"{label}.previous.plist"
            activation.maintenance_atomic(destination, source.read_bytes())
            _pg_require(file_sha256(destination) == identity["sha256"], "previous backup readback mismatch")
            for kind in ("manifest", "barrier"):
                related = result["plan"]["previous_authorities"][label][kind]
                if related is not None:
                    source = Path(related["path"])
                    _pg_require(activation.capture_file_identity(source) == related, "previous authority drift before backup")
                    destination = request.transaction_root / f"{label}.previous.{kind}.json"
                    activation.maintenance_atomic(destination, source.read_bytes())
                    _pg_require(file_sha256(destination) == related["sha256"], "previous authority backup mismatch")
    if _pg_d648_plan(receipt["plan"]):
        slots = {}
        for label, old in receipt["plan"]["old_plists"].items():
            slot = request.transaction_root / f"{label}.exchange.plist"
            _pg_require(not os.path.lexists(slot), "d648 exchange slot already exists")
            activation.maintenance_atomic(slot, (request.transaction_root / f"{label}.target.plist").read_bytes())
            seal = activation.capture_file_identity(slot)
            _pg_require(seal["device"] == old["device"]
                        and seal["sha256"] == receipt["plan"]["staged_plists"][label]["sha256"],
                        "d648 exchange requires same device and sealed target")
            slots[label] = seal
        event["exchange_slots"] = slots
    _pg_finish(request, receipt, event, payloads_sealed=True)
    receipt["status"] = "PREPARED"
    _pg_save(request, receipt)
    return receipt


def prepare_publisher_guard(request: PublisherGuardRequest, *, expected_plan_digest: str, runner=None,
                            unopened_return_prepare=False):
    if unopened_return_prepare:
        _pg_require(request.controlled_quiesce and not request.capacity_stop_handoff
                    and request.attended_capacity_window is None and request.push_source
                    and request.transaction_root.name == "unopened-return-" + request.target_sha,
                    "prepare continuation is restricted to the unopened return release")
        with _pg_controller_lock(request), _pg_watchdog(300):
            _pg_require(_pg_q_request(request).admission_mode == "operator_stopped",
                        "unopened return prepare requires the operator-stopped cohort")
            return _pg_prepare(request, expected_plan_digest=expected_plan_digest, runner=runner,
                               unopened_return_prepare=True)
    if not request.controlled_quiesce:
        return _pg_prepare(request, expected_plan_digest=expected_plan_digest, runner=runner)
    with _pg_controller_lock(request):
        try:
            with _pg_watchdog(300):
                return _pg_prepare(request, expected_plan_digest=expected_plan_digest, runner=runner)
        except BaseException as error:
            receipt = _pg_activation().load_action_receipt(_pg_receipt_path(request))
            _pg_q_resume_error(request, receipt, runner, error)
            raise


@contextmanager
def _pg_watchdog(seconds):
    """主執行緒 wall clock 界限同時涵蓋 EX 持有；例外後最多五秒收尾。"""
    _pg_require(threading.current_thread() is threading.main_thread(), "bounded controller requires main thread")
    _pg_require(signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0), "existing alarm authority")
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGALRM, signal.SIGINT, signal.SIGTERM)}
    interrupted = False
    state = {"depth": 0, "pending": None}
    token = _PG_INTERRUPT_STATE.set(state)
    def interrupt(signum, frame):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            signal.setitimer(signal.ITIMER_REAL, 5)
            if state["depth"]:
                state["pending"] = signum
                return
        raise PromotionError(f"controller interrupted: {signal.Signals(signum).name}")
    for sig in previous:
        signal.signal(sig, interrupt)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _PG_INTERRUPT_STATE.reset(token)


def _pg_resume_commands(request, receipt, *, legacy_readonly_cancel=None):
    """crash 留下的 spawn 空窗不猜測；已記錄 group 只能證明消失。"""
    for event in receipt["events"]:
        if event["action"] != "command" or (event.get("child_terminal") and event.get("group_terminal")):
            continue
        if event is legacy_readonly_cancel:
            event["readonly_cancel_disposition"] = {"at": _utc_now(),
                "disposition": "READONLY_UNBOUND_PRE_EX_CANCEL_ALLOWED",
                "spawn_proven": False, "terminal_proven": False}
            continue
        if (event.get("outcome") == "NOT_SPAWNED" and event.get("spawn_attempted") is False
                and "pid" not in event and "pgid" not in event
                and event.get("child_terminal") is False and event.get("group_terminal") is False):
            continue
        pgid = event.get("pgid")
        _pg_require(type(pgid) is int and pgid > 1, "unbound command lineage UNKNOWN")
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            # 保留原 event 不覆寫；新證據追加到同一 receipt。
            event["terminal_revalidation"] = {"at": _utc_now(), "group_absent": True}
        else:
            raise PromotionError("prior child group lineage UNKNOWN")
    _pg_save(request, receipt)


def _pg_drain(request, receipt, commands, manifest, suffix, *, mode="drain"):
    # 原 journal 永遠保留；每次有界取樣繼承既有 birth/groups，不沿用過期 monotonic deadline。
    activation = _pg_activation()
    lineage = receipt.setdefault("boundaries", {})
    previous = lineage.get(suffix)
    journal = request.transaction_root / f"{suffix}.{len(receipt['attempts'])}.{len(receipt['events'])}.processes.json"
    event = _pg_event(request, receipt, "process-boundary", journal=str(journal), previous=previous, mode=mode)
    if previous is not None:
        previous_path = Path(previous)
        prior = activation.load_action_receipt(previous_path)
        _pg_require(prior.get("status") != "UNKNOWN_OR_FAILED", "prior process evidence unresolved")
        prior = {**prior, "prior_journal": activation.capture_file_identity(previous_path)}
        prior.pop("deadline", None)
        activation._write_private_json(journal, prior)
    lineage[suffix] = str(journal)
    _pg_save(request, receipt)
    result = _pg_activation().run_process_boundary(journal_path=journal,
        timeout_seconds=min(60, max(0.01, commands.deadline - time.monotonic())),
        domain=f"gui/{os.getuid()}", owned_roots={field: manifest[field] for field in runtime_manifest.PATH_FIELDS},
        mode=mode, arguments=_pg_target_labels(receipt["plan"]), runner=commands)
    _pg_require(result.get("status") == ("DRAINED" if mode == "drain" else "OBSERVED")
                and not result.get("resample_required", False), "process lineage UNKNOWN")
    _pg_finish(request, receipt, event, result=result)


def _pg_revoke(request, receipt, state):
    path = runtime_manifest.shutdown_readiness_permit_path(state)
    if path.exists() or path.is_symlink():
        current = _pg_activation().load_action_receipt(path)
        recorded = receipt.get("permit")
        _pg_require(recorded is not None and current == recorded, "unknown permit lineage; preserve")
        event = _pg_event(request, receipt, "revoke-permit", nonce=recorded["nonce"])
        runtime_manifest.revoke_shutdown_readiness_permit(state)
        _pg_activation()._fsync_directory(state)
        _pg_require(not path.exists(), "permit revoke unproven")
        _pg_finish(request, receipt, event, absent=True)
    receipt["permit_revoked"] = True
    _pg_save(request, receipt)


def _pg_enable_target(request, receipt, commands, label):
    """只有已安裝 target 的本交易原 disabled label 可精確 enable，且必須讀回。"""
    plan = receipt["plan"]
    if label not in plan.get("previous_disabled", []):
        return
    if request.controlled_quiesce:
        q = plan["quiesce"]
        adopted = (q["proof"].get("admission_mode") == "operator_stopped"
                   and label in q["authority"]["original_disabled"]
                   and q["authority"]["original_services"][label]["topology"] == "ABSENT")
        _pg_require(adopted or any(event["action"] == "quiesce-disable" and event.get("label") == label
                        for event in q["proof"]["owned_events"]), "enable label not owned by quiesce")
    path = request.launch_agents_dir / f"{label}.plist"
    _pg_require(file_sha256(path) == plan["staged_plists"][label]["sha256"], "enable requires installed target")
    disabled = _pg_activation().read_disabled_service_labels(_pg_target_labels(plan), runner=commands)
    if label not in disabled:
        _pg_require(any(event["action"] == "enable-service" and event.get("label") == label
                        for event in receipt["events"]), "unowned enable state")
        return
    event = _pg_event(request, receipt, "enable-service", label=label, previously_disabled=True)
    result = commands(["launchctl", "enable", f"gui/{os.getuid()}/{label}"])
    after = _pg_activation().read_disabled_service_labels(_pg_target_labels(plan), runner=commands)
    _pg_finish(request, receipt, event, returncode=result.returncode, disabled_after=sorted(after))
    _pg_require(result.returncode == 0 and label not in after, "enable outcome UNKNOWN")


def _pg_restore_disabled_before_admission(request, receipt, commands):
    """未 admit 的故障只還原本交易 enable 過的 override；不回舊 actor 或重啟服務。"""
    plan = receipt["plan"]
    if _pg_target_labels(plan) == PUBGUARD_LABELS or _pg_handoff_published(receipt):
        return
    _pg_resume_commands(request, receipt)
    owned = {event.get("label") for event in receipt["events"] if event["action"] == "enable-service"}
    disabled = _pg_activation().read_disabled_service_labels(_pg_target_labels(plan), runner=commands)
    for label in plan["previous_disabled"]:
        if label not in disabled:
            _pg_require(label in owned, "foreign disabled-state mutation")
            event = _pg_event(request, receipt, "restore-disabled", label=label)
            result = commands(["launchctl", "disable", f"gui/{os.getuid()}/{label}"])
            after = _pg_activation().read_disabled_service_labels(_pg_target_labels(plan), runner=commands)
            _pg_finish(request, receipt, event, returncode=result.returncode, disabled_after=sorted(after))
            _pg_require(result.returncode == 0 and label in after, "disabled restoration UNKNOWN")
            disabled = after


def _pg_d648_plan(plan):
    return (plan.get("guard_stop_authority") or {}).get("incident_id") == runtime_manifest.ATTENDED_CAPACITY_INCIDENT


def _pg_d648_install_pending(receipt, label=None):
    for event in reversed(receipt["events"]):
        if event["action"] == "d648-restore-installed" and event["outcome"] == "READBACK":
            return False
        if event["action"] == "install-plist" and (label is None or event["label"] == label):
            return True
    return False


def _pg_d648_pair(request, receipt, label):
    """只接受同一對私有單連結 inode 的兩種排列。"""
    plan = receipt["plan"]
    event = next((e for e in receipt["events"] if e["action"] == "prepare-recovery-material"
                  and e.get("outcome") == "READBACK"), {})
    old = plan["old_plists"][label]
    target = event.get("exchange_slots", {}).get(label, {})
    live = request.launch_agents_dir / f"{label}.plist"
    slot = request.transaction_root / f"{label}.exchange.plist"
    _pg_require(old["path"] == str(live) and target.get("path") == str(slot)
                and target.get("sha256") == plan["staged_plists"][label]["sha256"]
                and old["device"] == target.get("device") and old["inode"] != target.get("inode"),
                f"d648 exchange authority UNKNOWN: {label}")
    capture = _pg_activation().capture_file_identity
    actual = (capture(live), capture(slot))
    if actual == (old, target):
        return False
    _pg_require(actual == ({**target, "path": str(live)}, {**old, "path": str(slot)})
                and _pg_d648_install_pending(receipt, label), f"d648 exchange identity UNKNOWN: {label}")
    return True


def _pg_d648_exchange(request, receipt, label, *, installing):
    """Darwin 的原子交換讓 installed 一直存在，舊 inode 在同一交易可原位還原。"""
    _pg_require(not _pg_handoff_published(receipt)
                and _pg_d648_pair(request, receipt, label) != installing, "d648 exchange precondition UNKNOWN")
    live = request.launch_agents_dir / f"{label}.plist"
    slot = request.transaction_root / f"{label}.exchange.plist"
    swap = CDLL(None, use_errno=True).renamex_np
    swap.argtypes = (c_char_p, c_char_p, c_uint)
    swap.restype = c_int
    if swap(os.fsencode(live), os.fsencode(slot), 0x00000002) != 0:  # Darwin RENAME_SWAP
        raise PromotionError(f"d648 atomic exchange failed: errno={get_errno()}")
    for directory in (slot.parent, live.parent):
        _pg_activation()._fsync_directory(directory)
    _pg_require(_pg_d648_pair(request, receipt, label) == installing, "d648 exchange readback UNKNOWN")


def _pg_d648_restore(request, receipt, commands, manifest):
    """在原 EX 內關閉本次 target cohort，再還原原七份 installed。"""
    plan = receipt["plan"]
    labels = _pg_target_labels(plan)
    _pg_require(not _pg_handoff_published(receipt), "d648 rollback past barrier")
    _pg_resume_commands(request, receipt)
    _pg_capacity_stop_match(manifest, plan["guard_stop_authority"])
    _pg_check_previous(request, receipt, commands)
    terminal = _pg_event(request, receipt, "d648-restore-installed")
    _pg_require(_pg_activation().capture_file_identity(request.old_manifest_path) == plan["old_manifest"],
                "d648 previous manifest changed")
    services = _pg_observe(request, commands, labels)
    owned = {}
    for label in labels:
        swapped = _pg_d648_pair(request, receipt, label)
        if services[label]["topology"] != "ABSENT":
            _pg_require(swapped and services[label]["topology"] == "LOADED", f"d648 cohort UNKNOWN: {label}")
            owned[label] = _pg_capacity_stop_target_service(request, receipt, commands, label)
    old = _pg_load_manifest(request.old_manifest_path, commands)
    cohorts = {"old-cohort": old, "new-cohort": manifest}
    dormant = {}
    for prior in plan["previous_authorities"].values():
        roots = prior["process_roots"]
        dormant[tuple(roots[field] for field in runtime_manifest.PATH_FIELDS)] = roots
    cohorts.update({f"dormant-{index}": roots for index, roots in enumerate(dormant.values())})
    for name, actor in cohorts.items():
        _pg_drain(request, receipt, commands, actor, name, mode="observe")
    for label, before in owned.items():
        latest = _pg_capacity_stop_target_service(request, receipt, commands, label)
        _pg_require(_pg_d648_pair(request, receipt, label) and
                    _pg_activation()._same_launchctl_root_identity(before, latest), "d648 rollback cohort changed")
        event = _pg_event(request, receipt, "rollback-bootout", label=label, before=latest)
        reply = commands(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])
        after = _pg_observe(request, commands, (label,))[label]
        _pg_finish(request, receipt, event, after=after, returncode=reply.returncode)
        _pg_require(reply.returncode == 0 and after["topology"] == "ABSENT", "d648 rollback bootout UNKNOWN")
    for name, actor in cohorts.items():
        _pg_drain(request, receipt, commands, actor, name)
    _pg_restore_disabled_before_admission(request, receipt, commands)
    for label in labels:
        _pg_require(_pg_observe(request, commands, (label,))[label]["topology"] == "ABSENT",
                    "d648 service reappeared before restore")
        if _pg_d648_pair(request, receipt, label):
            event = _pg_event(request, receipt, "restore-installed-plist", label=label)
            _pg_d648_exchange(request, receipt, label, installing=False)
            _pg_finish(request, receipt, event, identity=plan["old_plists"][label])
    for directory in (request.launch_agents_dir, request.transaction_root):
        _pg_activation()._fsync_directory(directory)
    for label in labels:
        _pg_require(not _pg_d648_pair(request, receipt, label), f"d648 old installed missing: {label}")
    services = _pg_observe(request, commands, labels)
    disabled = sorted(_pg_activation().read_disabled_service_labels(labels, runner=commands))
    _pg_require(not _pg_handoff_published(receipt) and all(row["topology"] == "ABSENT" for row in services.values())
                and disabled == sorted(plan["previous_disabled"]), "d648 restore readback UNKNOWN")
    _pg_capacity_stop_match(manifest, plan["guard_stop_authority"])
    _pg_finish(request, receipt, terminal, old_plists=plan["old_plists"], disabled=disabled, services=services)


def _pg_stop_for_unopened_return(request, receipt, commands, proof):
    """保留在途稿和原設定，將未開閘的交易交給已備妥的退回版本。"""
    plan = receipt["plan"]
    labels = runtime_manifest.SERVICE_LABELS
    runtime_manifest.assert_runtime_shutdown_lease(Path(plan["state_root"]))
    _pg_require(not _pg_handoff_published(receipt) and receipt["unopened_return"] == proof,
                "退回交接或開閘狀態改變")
    _pg_preservation().verify(request, receipt)
    _pg_restore_disabled_before_admission(request, receipt, commands)
    _pg_require(set(_pg_activation().read_disabled_service_labels(labels, runner=commands)) == set(labels)
                and all(row["topology"] == "ABSENT" for row in _pg_observe(request, commands, labels).values()),
                "服務尚未停妥")
    _pg_require(_pg_remote(request, commands, expected_release=plan["release"]) == receipt["remote"],
                "交接前發布來源已變")
    for label in labels:
        destination = request.launch_agents_dir / f"{label}.plist"
        backup = request.transaction_root / f"{label}.previous.plist"
        original = plan["old_plists"][label]["sha256"]
        raw = backup.read_bytes()
        _pg_require(hashlib.sha256(raw).hexdigest() == original, "原設定已改變")
        current = file_sha256(destination)
        if current != original:
            _pg_require(label in receipt["touched_labels"] and current == plan["staged_plists"][label]["sha256"],
                        "拒絕覆蓋未授權的服務設定")
            event = _pg_event(request, receipt, "restore-disabled-plist", label=label, sha256=original)
            _pg_activation().maintenance_atomic(destination, raw)
            _pg_require(file_sha256(destination) == original, "原設定讀回不符")
            _pg_finish(request, receipt, event, restored=True)
    _pg_check_previous(request, receipt, commands)
    receipt["status"] = "STOPPED_FOR_REVERSAL"
    _pg_save(request, receipt)


def _pg_forward(request, receipt, commands, *, allow_source_push=False, unopened_return=None):
    plan = receipt["plan"]
    labels = _pg_target_labels(plan)
    activation = _pg_activation()
    manifest = _pg_load_manifest(request.new_manifest_path, commands, plan["manifest_digest"])
    state = Path(plan["state_root"])
    commands.deadline = time.monotonic() + request.lock_budget_seconds
    event = _pg_event(request, receipt, "acquire-ex", budget_seconds=request.lock_budget_seconds)
    acquired = False
    installed_this_attempt = False
    try:
        with _pg_watchdog(request.lock_budget_seconds):
            with runtime_manifest.runtime_shutdown_lease(state,
                    timeout_seconds=min(5, request.lock_budget_seconds)) as fd:
                acquired = True
                lease = state / "runtime-work.lock"
                metadata = lease.stat()
                prior = receipt.get("lease")
                identity = {"device": metadata.st_dev, "inode": metadata.st_ino}
                expected_lease = {key: plan["shutdown_lease"][key] for key in ("device", "inode")}
                _pg_require(identity == expected_lease and (prior is None or prior == identity),
                            "shutdown lease lineage changed")
                receipt["lease"] = identity
                _pg_finish(request, receipt, event, lease=identity)
                if request.capacity_stop_handoff:
                    _pg_capacity_stop_match(manifest, plan["guard_stop_authority"])
                try:
                    _pg_require(_pg_capacity_receipt_identity(request) == plan["capacity_receipt"],
                                "capacity receipt sealed identity drift")
                    _pg_revoke(request, receipt, state)
                    remote = _pg_remote(request, commands, expected_release=plan.get("release"))
                    receipt["remote"] = remote
                    _pg_save(request, receipt)
                    _pg_check_five(request, commands, plan)
                    _pg_check_previous(request, receipt, commands)
                    guard_manifest = (activation.load_action_receipt(request.old_manifest_path)
                                      if plan.get("closed_capacity_history") is not None else manifest)
                    observed = (_pg_capacity_stop_match(manifest, plan["guard_stop_authority"])
                                if request.capacity_stop_handoff else _pg_guard_clear(guard_manifest, request.attended_capacity_window))
                    receipt.setdefault("guard_observations", []).append(observed)
                    _pg_save(request, receipt)
                    if _pg_d648_plan(plan):
                        if _pg_d648_install_pending(receipt):
                            _pg_require(remote["status"] == "TARGET", "d648 recovery source UNKNOWN")
                            _pg_capacity_stop_source_proof(request, receipt, remote)
                            _pg_d648_restore(request, receipt, commands, manifest)
                        _pg_require(not any(_pg_d648_pair(request, receipt, label) for label in labels),
                                    "d648 old installed authority changed")
                    if remote["status"] == "OLD" and allow_source_push:
                        if _pg_preservation_required(request):
                            _pg_require(_pg_preservation().inventory(request, guard_manifest)
                                        == plan["inflight_preservation"],
                                        "inflight work changed before source push")
                        remote = _pg_push_source(request, receipt, commands)
                    _pg_require(remote["status"] == "TARGET", "remote not TARGET; no control mutation")
                    if unopened_return is not None:
                        _pg_require(not _pg_handoff_published(receipt), "已開閘，拒絕未啟動退回")
                        receipt["unopened_return"] = unopened_return
                        _pg_save(request, receipt)
                    if request.capacity_stop_handoff or _pg_preservation_required(request):
                        _pg_capacity_stop_source_proof(request, receipt, remote)
                    # 來源由原交易確認TARGET後才改動資料；中斷時可直接沿既有recover前進。
                    if plan.get("closed_capacity_history") is not None:
                        _pg_q_proof(request, commands, paused=False)
                        _pg_preservation().retire_closed_history(request, receipt, guard_manifest)
                        _pg_guard_clear(manifest)
                    if _pg_preservation_required(request):
                        _pg_q_proof(request, commands, paused=False)
                        _pg_preservation().preserve(request, receipt, manifest)
                    # 舊 actor 與新 actor 都取樣；既有 lineage journal 按同一 manifest 保留。
                    old = _pg_load_manifest(request.old_manifest_path, commands)
                    # EX 已排除 protected payload；先記錄 wrapper/後代，再 bootout，最後證明終態。
                    # 不能先 drain 等待 barrier 的新 wrapper，否則會自我等待直到 timeout。
                    _pg_drain(request, receipt, commands, old, "old-cohort", mode="observe")
                    _pg_drain(request, receipt, commands, manifest, "new-cohort", mode="observe")
                    historical = {}
                    for item in plan.get("previous_authorities", {}).values():
                        roots = item["process_roots"]
                        key = tuple(roots[field] for field in runtime_manifest.PATH_FIELDS)
                        historical[key] = roots
                    for index, prior in enumerate(historical.values()):
                        _pg_drain(request, receipt, commands, prior, f"dormant-{index}", mode="observe")
                    observations = _pg_observe(request, commands, labels)
                    receipt.setdefault("observations", []).append(observations)
                    _pg_save(request, receipt)
                    for label in labels:
                        current = observations[label]
                        _pg_require(current["topology"] != "UNKNOWN", f"service control UNKNOWN: {label}")
                        destination = request.launch_agents_dir / f"{label}.plist"
                        digest = file_sha256(destination)
                        _pg_require(digest in {plan["old_plists"][label]["sha256"], plan["staged_plists"][label]["sha256"]},
                                    "destination outside sealed old/target payload")
                        if current["topology"] == "LOADED":
                            latest = _pg_observe(request, commands, (label,))[label]
                            _pg_require(activation._same_launchctl_root_identity(current, latest),
                                        "service identity drift before bootout")
                            if request.capacity_stop_handoff:
                                _pg_require(digest == plan["staged_plists"][label]["sha256"],
                                            f"capacity stop cannot bootout an unowned old service: {label}")
                                _pg_capacity_stop_target_service(request, receipt, commands, label)
                            event = _pg_event(request, receipt, "bootout", label=label, before=current)
                            if label not in receipt["touched_labels"]:
                                receipt["touched_labels"].append(label)
                            _pg_save(request, receipt)
                            result = commands(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])
                            after = _pg_observe(request, commands, (label,))[label]
                            _pg_finish(request, receipt, event, after=after, returncode=result.returncode)
                            _pg_require(result.returncode == 0 and after["topology"] == "ABSENT", "bootout outcome UNKNOWN")
                    _pg_drain(request, receipt, commands, old, "old-cohort")
                    _pg_drain(request, receipt, commands, manifest, "new-cohort")
                    for index, prior in enumerate(historical.values()):
                        _pg_drain(request, receipt, commands, prior, f"dormant-{index}")
                    if unopened_return is not None:
                        _pg_stop_for_unopened_return(request, receipt, commands, unopened_return)
                        return
                    barrier = Path(plan["barrier"])
                    ready = Path(plan["ready_root"])
                    # generation 專有 ack 不清除；重試前驗證，絕不造假 wrapper ack。
                    if barrier.exists():
                        runtime_manifest.validate_barrier(barrier, manifest)
                    event = _pg_event(request, receipt, "create-permit")

                    def seal_permit(payload):
                        receipt["permit"] = payload
                        receipt["permit_revoked"] = False
                        event["permit"] = payload
                        _pg_save(request, receipt)

                    permit = runtime_manifest.create_shutdown_readiness_permit(state, manifest,
                        barrier=barrier, ready_root=ready, labels=list(labels),
                        timeout_seconds=min(300, max(1, commands.deadline - time.monotonic())), owner_pid=os.getpid(),
                        before_write=seal_permit)
                    receipt["permit"] = permit
                    activation._fsync_directory(state)
                    receipt["permit_revoked"] = False
                    _pg_finish(request, receipt, event, permit=permit)
                    ack_baseline = {}
                    for label in labels:
                        ack = ready / f"{label}.json"
                        ack_baseline[label] = activation.capture_file_identity(ack) if ack.exists() else None
                    receipt.setdefault("ack_baselines", []).append(ack_baseline)
                    _pg_save(request, receipt)
                    if request.capacity_stop_handoff:
                        _pg_capacity_stop().record_restart_sample(request, receipt, manifest, "before-bootstrap")
                    for label in labels:
                        target = request.transaction_root / f"{label}.target.plist"
                        _pg_require(file_sha256(target) == plan["staged_plists"][label]["sha256"], "staged recovery bytes changed")
                        destination = request.launch_agents_dir / f"{label}.plist"
                        installed_this_attempt = True
                        event = _pg_event(request, receipt, "install-plist", label=label, target_sha256=file_sha256(target))
                        if label not in receipt["touched_labels"]:
                            receipt["touched_labels"].append(label)
                        _pg_save(request, receipt)
                        if _pg_d648_plan(plan):
                            _pg_d648_exchange(request, receipt, label, installing=True)
                        else:
                            activation.maintenance_atomic(destination, target.read_bytes())
                        _pg_require(file_sha256(destination) == file_sha256(target), "plist install readback mismatch")
                        _pg_finish(request, receipt, event, identity=activation.capture_file_identity(destination))
                        _pg_enable_target(request, receipt, commands, label)
                        event = _pg_event(request, receipt, "bootstrap", label=label)
                        result = commands(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(destination)])
                        after = _pg_observe(request, commands, (label,))[label]
                        binding = {}
                        if request.capacity_stop_handoff and result.returncode == 0 and after["topology"] == "LOADED":
                            target_binding = _pg_capacity_stop().bootstrap_binding(request, label, commands)
                            _pg_require(isinstance(target_binding, dict) and set(target_binding) == {"resource", "jetsam"}
                                        and all(type(value) is int and value > 0 for value in target_binding.values()),
                                        f"capacity stop target coalition UNKNOWN: {label}")
                            binding["capacity_target_binding"] = target_binding
                        _pg_finish(request, receipt, event, after=after, returncode=result.returncode, **binding)
                        _pg_require(result.returncode == 0 and after["topology"] == "LOADED", "bootstrap outcome UNKNOWN")
                        if request.capacity_stop_handoff:
                            _pg_capacity_stop().record_restart_sample(request, receipt, manifest, "after-bootstrap:" + label)
                    while True:
                        try:
                            acks = [runtime_manifest._load_readiness_ack(ready / f"{label}.json", manifest, label)
                                    for label in labels]
                            fresh = {label: activation.capture_file_identity(ready / f"{label}.json")
                                     for label in labels}
                            _pg_require(all(fresh[label] != ack_baseline[label] for label in labels),
                                        "wrapper acknowledgement not refreshed")
                            break
                        except (OSError, runtime_manifest.RuntimeManifestError, PromotionError):
                            _pg_require(time.monotonic() < commands.deadline - 1, "wrapper readiness timeout")
                            time.sleep(0.05)
                    activation._fsync_directory(ready)
                    activation._fsync_directory(ready.parent)
                    if _pg_preservation_required(request):
                        _pg_preservation().preserve(request, receipt, manifest)
                    event = _pg_event(request, receipt, "activate-barrier", acknowledgements=acks, ack_files=fresh)
                    if request.attended_capacity_window is not None:
                        _pg_guard_clear(manifest, request.attended_capacity_window)
                    result = runtime_manifest.activate_barrier(barrier, ready, manifest)
                    activation._fsync_directory(state)
                    runtime_manifest.validate_barrier(barrier, manifest)
                    _pg_finish(request, receipt, event, result=result)
                    receipt["status"] = "ACTIVATED_UNDER_EX"
                    _pg_save(request, receipt)
                except BaseException as work_error:
                    receipt["errors"].append({"phase": "forward", "error": f"{type(work_error).__name__}: {work_error}"})
                    _pg_save(request, receipt)
                    raise
                finally:
                    try:
                        _pg_revoke(request, receipt, state)
                        if not _pg_handoff_published(receipt):
                            commands.deadline = max(commands.deadline, time.monotonic() + 5)
                            if _pg_d648_plan(plan):
                                if installed_this_attempt and _pg_d648_install_pending(receipt):
                                    _pg_d648_restore(request, receipt, commands, manifest)
                            else:
                                _pg_restore_disabled_before_admission(request, receipt, commands)
                    except BaseException as cleanup_error:
                        receipt["errors"].append({"phase": "permit-cleanup", "error": f"{type(cleanup_error).__name__}: {cleanup_error}"})
                        _pg_save(request, receipt)
                        raise
                    finally:
                        _pg_event(request, receipt, "release-ex", lease=receipt.get("lease"))
    finally:
        # with 已關閉 FD 才記 release；不在 EX 下宣稱正常 payload 健康。
        closed = False
        if acquired:
            try:
                os.fstat(fd)
            except OSError as error:
                closed = error.errno == 9
        receipt.setdefault("ex_releases", []).append({"at": _utc_now(), "acquired": acquired,
                                                       "released": closed, "fd_closed": closed})
        _pg_save(request, receipt)
        _pg_require(not acquired or closed, "EX release terminal UNKNOWN")


def _pg_handoff_published(receipt):
    """barrier 發布證據是單向交接界線；即使後續健康失敗，也不回頭 bootout。"""
    return os.path.lexists(receipt["plan"]["barrier"]) or any(
        event["action"] == "activate-barrier" and event.get("outcome") == "READBACK"
        and event.get("result", {}).get("manifest_digest") == receipt["plan"]["manifest_digest"]
        for event in receipt["events"])


def _pg_capacity_stop_barrier(receipt, manifest):
    """以已持久化的 ACK intent 認定已發布的 barrier，涵蓋 rename 後中斷。"""
    plan = receipt["plan"]
    path = Path(plan["barrier"])
    result = runtime_manifest.validate_barrier(path, manifest)
    payload = _pg_activation().load_action_receipt(path)
    event = next((row for row in reversed(receipt["events"]) if row["action"] == "activate-barrier"), {})
    labels = _pg_target_labels(plan)
    acks = event.get("acknowledgements", [])
    _pg_require(event.get("outcome") in {"INTENT", "READBACK"}
                and set(event.get("ack_files", {})) == set(labels)
                and [ack.get("service_label") for ack in acks] == list(labels)
                and payload["ack_digests"] == [ack.get("ack_digest") for ack in acks],
                "capacity stop handoff barrier lacks owned ACK intent")
    readback = {**result, "barrier": str(path), "acknowledgements": acks}
    if event["outcome"] == "READBACK":
        _pg_require(event.get("result") == readback, "capacity stop handoff barrier readback changed")
    return event, readback


def _pg_reconcile_published_cleanup(request, receipt, commands):
    """交接後只補 owned 控制面收尾；同 inode 重新取得 EX 證明舊 exclusion 已釋放。"""
    plan = receipt["plan"]
    state = Path(plan["state_root"])
    manifest = _pg_load_manifest(request.new_manifest_path, commands, plan["manifest_digest"])
    if request.capacity_stop_handoff or request.attended_capacity_window is not None:
        barrier_event, result = _pg_capacity_stop_barrier(receipt, manifest)
        if barrier_event["outcome"] == "INTENT":
            ready = Path(plan["ready_root"])
            for ack in result["acknowledgements"]:
                label = ack["service_label"]
                path = ready / f"{label}.json"
                _pg_require(runtime_manifest._load_readiness_ack(path, manifest, label) == ack
                            and file_sha256(path) == barrier_event["ack_files"][label]["sha256"],
                            "capacity stop handoff barrier ACK bytes changed")
            _pg_activation()._fsync_directory(state)
            _pg_finish(request, receipt, barrier_event, result=result)
    else:
        runtime_manifest.validate_barrier(Path(plan["barrier"]), manifest)
    permit = runtime_manifest.shutdown_readiness_permit_path(state)
    releases = receipt.get("ex_releases", [])
    if releases and releases[-1].get("fd_closed") is True and receipt.get("permit_revoked") is True and not os.path.lexists(permit):
        return
    event = _pg_event(request, receipt, "reconcile-published-cleanup")
    acquired = False
    try:
        with _pg_watchdog(min(10, request.lock_budget_seconds)):
            with runtime_manifest.runtime_shutdown_lease(state, timeout_seconds=min(5, request.lock_budget_seconds)) as fd:
                acquired = True
                info = (state / "runtime-work.lock").stat()
                _pg_require({"device": info.st_dev, "inode": info.st_ino}
                            == {key: plan["shutdown_lease"][key] for key in ("device", "inode")},
                            "published cleanup lease lineage changed")
                if request.capacity_stop_handoff:
                    _pg_capacity_stop_match(manifest, plan["guard_stop_authority"], allow_closed=True)
                _pg_revoke(request, receipt, state)
                _pg_finish(request, receipt, event, prior_ex_proven_released=True, no_service_restart=True)
    finally:
        closed = False
        if acquired:
            try:
                os.fstat(fd)
            except OSError as error:
                closed = error.errno == 9
        receipt.setdefault("ex_releases", []).append({"at": _utc_now(), "acquired": acquired,
            "released": closed, "fd_closed": closed, "reconciled_published_cleanup": True})
        _pg_save(request, receipt)
        _pg_require(not acquired or closed, "published cleanup EX release UNKNOWN")


def _pg_release_tag_proof(request, commands, tag, commit, *, allow_absent=False):
    """保留 tag object 身分；annotated tag 以 peeled commit 驗帳，lightweight 維持相容。"""
    peeled_ref = tag + "^{}"
    text = _pg_git(commands, request.source_repo, "ls-remote", request.expected_remote, tag, peeled_ref)
    refs = {}
    for line in text.splitlines():
        row = line.split()
        _pg_require(len(row) == 2 and bool(SHA1_PATTERN.fullmatch(row[0]))
                    and row[1] in {tag, peeled_ref} and row[1] not in refs,
                    "publication remote tag proof invalid or ambiguous")
        refs[row[1]] = row[0]
    if not refs and allow_absent:
        return None
    _pg_require(tag in refs, "publication remote tag proof missing")
    target = refs.get(peeled_ref, refs[tag])
    _pg_require(target == commit, "publication remote tag commit differs")
    return {"tag_ref": tag, "tag_object_sha": refs[tag], "tag_commit_sha": target,
            "tag_kind": "annotated" if peeled_ref in refs else "lightweight"}


def _pg_publication_ledger_snapshot(path: Path):
    """業務 ledger 可為0600／0644；JSON 與身分取自同一 no-follow FD。"""
    descriptor = None
    try:
        _pg_require(path.is_absolute() and path.resolve(strict=True) == path,
                    "publication ledger path must be canonical")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        before = os.fstat(descriptor)

        def fingerprint(metadata):
            return (metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid,
                    metadata.st_nlink, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns)

        _pg_require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
                    and before.st_nlink == 1 and stat.S_IMODE(before.st_mode) in {0o600, 0o644}
                    and fingerprint(before) == fingerprint(path.lstat()),
                    "publication ledger identity is invalid")
        chunks = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        data = b"".join(chunks)
        ledger = json.loads(data)
        _pg_require(isinstance(ledger, dict), "publication ledger must be an object")
        after = os.fstat(descriptor)
        _pg_require(fingerprint(before) == fingerprint(after) == fingerprint(path.lstat())
                    and path.resolve(strict=True) == path,
                    "publication ledger changed during read")
        identity = {"path": str(path), "device": after.st_dev, "inode": after.st_ino,
                    "size": after.st_size, "mtime_ns": after.st_mtime_ns,
                    "sha256": hashlib.sha256(data).hexdigest()}
        return identity, ledger
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PromotionError("publication ledger is unavailable or invalid") from error
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _pg_published_remote(request, receipt, commands):
    """交接後接受有 ledger/tag/同版 runtime 證據的有界正常前進；push fence 仍只准精確 TARGET。"""
    state = Path(receipt["plan"]["state_root"])
    _pg_require(not os.path.lexists(state / "push-outcome-unresolved.json"),
                "PUBLICATION_RECOVERY_REQUIRED: publisher push unresolved")
    remote = _pg_remote(request, commands, expected_release=receipt["plan"].get("release"))
    _pg_require(not os.path.lexists(state / "push-outcome-unresolved.json"),
                "PUBLICATION_RECOVERY_REQUIRED: publisher push unresolved after remote readback")
    if remote["status"] in {"OLD", "TARGET"}:
        return remote
    try:
        observed = remote.get("sha", "")
        _pg_require(bool(SHA1_PATTERN.fullmatch(observed)), "remote SHA unavailable")
        from scripts import agy_content_publisher as publisher
        actor = Path(receipt["plan"]["actor_root"])
        state = Path(receipt["plan"]["state_root"])
        _pg_require(not os.path.lexists(state / "push-outcome-unresolved.json"), "publisher push unresolved")
        _pg_git(commands, actor, "merge-base", "--is-ancestor", request.target_sha, observed)
        paths = tuple(publisher.TRANSACTION_RUNTIME_PATHS) + (
            "scripts/pantheon_content_runtime_manifest.py", "scripts/pantheon_runtime_activation.py",
            "scripts/pantheon_content_runtime_promotion.py", "scripts/pantheon_content_capacity_guard.py")
        _pg_require(not _pg_git(commands, actor, "diff", "--name-only", request.target_sha, observed, "--", *paths),
                    "published descendant runtime drift")
        commits = _pg_git(commands, actor, "rev-list", "--first-parent", "--max-count=21", observed,
                          "^" + request.target_sha).splitlines()
        _pg_require(0 < len(commits) <= 20, "publication history exceeds bounded health sample")
        ledger_path = state / "ledger.json"
        identity, ledger = _pg_publication_ledger_snapshot(ledger_path)
        entries = []
        for key in ("published_runs", "rewrite_released_runs", "translation_published_runs"):
            records = ledger.get(key, [])
            _pg_require(isinstance(records, list), "publication ledger collection invalid")
            entries.extend(record for record in records if isinstance(record, dict))
        proofs = []
        for index, commit in enumerate(commits):
            parent = commits[index + 1] if index + 1 < len(commits) else request.target_sha
            _pg_require(_pg_git(commands, actor, "rev-list", "--parents", "-n", "1", commit).split()
                        == [commit, parent], "publication chain is not single-parent")
            records = [item for item in entries if item.get("commit_sha") == commit]
            versions = {item.get("version") for item in records}
            _pg_require(bool(records) and len(versions) == 1 and all(isinstance(item.get("run_id"), str)
                        and item["run_id"] for item in records), "publication ledger proof missing")
            version = next(iter(versions))
            _pg_require(isinstance(version, str) and bool(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)),
                        "publication version invalid")
            tag = "refs/tags/v" + version
            tag_proof = _pg_release_tag_proof(request, commands, tag, commit)
            _pg_require(json.loads(_pg_git(commands, actor, "show", commit + ":package.json")).get("version") == version,
                        "publication committed version differs")
            proofs.append({"commit_sha": commit, "version": version, "run_ids": [item["run_id"] for item in records],
                           **tag_proof})
        _pg_require(_pg_publication_ledger_snapshot(ledger_path)[0] == identity
                    and _pg_remote(request, commands, expected_release=receipt["plan"].get("release")).get("sha") == observed,
                    "publication observation changed")
        return {"status": "PUBLISHED_DESCENDANT", "sha": observed, "ledger": identity, "proofs": proofs}
    except Exception as error:
        return {**remote, "status": "UNKNOWN", "publication_error": f"{type(error).__name__}: {error}"}


def _pg_capacity_stop_target_service(request, receipt, commands, label):
    """核對本交易載入的 coalition，並讀取其原生 launchd 終態。"""
    event = next((row for row in reversed(receipt["events"])
                  if row["action"] == "bootstrap" and row.get("label") == label), {})
    _pg_require(event.get("outcome") == "READBACK" and event.get("returncode") == 0
                and isinstance(event.get("capacity_target_binding"), dict),
                f"capacity stop target bootstrap readback missing: {label}")

    def observe(argv):
        reply = commands(argv)
        _pg_require(reply.returncode == 0 and not reply.stderr, f"capacity stop target service UNKNOWN: {label}")
        for kind in ("resource", "jetsam"):
            coalition = event["capacity_target_binding"].get(kind)
            matches = re.findall(r"(?m)^\t" + kind + r" coalition = \{\n((?:\t\t[^\n]*\n)*)\t\}$",
                                 reply.stdout)
            _pg_require(type(coalition) is int and coalition > 0 and len(matches) == 1
                        and [line for line in matches[0].splitlines() if line.startswith("\t\tID = ")]
                        == [f"\t\tID = {coalition}"] and f"\t\tname = {label}" in matches[0].splitlines(),
                        f"capacity stop target coalition changed: {label}")
        exits = re.findall(r"(?m)^\tlast exit code[^\n]*$", reply.stdout)
        _pg_require(len(exits) <= 1 and all(re.fullmatch(
            r"\tlast exit code = (?:-?[0-9]+|75: EX_TEMPFAIL|\(never exited\))", row) for row in exits),
            f"capacity stop target exit UNKNOWN: {label}")
        stdout = re.sub(r"(?m)^(\tlast exit code = 75): EX_TEMPFAIL$", r"\1", reply.stdout)
        return subprocess.CompletedProcess(reply.args, reply.returncode, stdout, reply.stderr)

    destination = request.launch_agents_dir / f"{label}.plist"
    service = _pg_activation().observe_launchctl_service(label, destination, runner=observe)
    _pg_require(service["topology"] == "LOADED"
                and _pg_activation().capture_file_identity(destination)["sha256"]
                == receipt["plan"]["staged_plists"][label]["sha256"],
                f"capacity stop target plist or topology changed: {label}")
    return service


def _pg_capacity_stop_finalize(request, receipt, commands):
    plan = receipt["plan"]
    commands.deadline = time.monotonic() + 60
    with _pg_watchdog(60):
        manifest = _pg_load_manifest(request.new_manifest_path, commands, plan["manifest_digest"])
        _pg_capacity_stop_barrier(receipt, manifest)
        remote = _pg_published_remote(request, receipt, commands)
        _pg_require(remote["status"] in {"TARGET", "PUBLISHED_DESCENDANT"},
                    "capacity stop handoff publication readback UNKNOWN")
        stop = _pg_capacity_stop_match(manifest, plan["guard_stop_authority"], allow_closed=True)
        action = "finalize-capacity-stop-handoff"
        if stop["closed"]:
            prior = next((row for row in reversed(receipt["events"]) if row["action"] == action), {})
            runs_before = prior.get("runs_before", {})
        else:
            runs_before = {label: _pg_capacity_stop_target_service(request, receipt, commands, label)["identity"]["runs"][0]
                           for label in PUBGUARD_LABELS}
        _pg_require(set(runs_before) == set(PUBGUARD_LABELS)
                    and all(type(count) is int and count >= 0 for count in runs_before.values()),
                    "capacity stop run baseline UNKNOWN")
        event = _pg_event(request, receipt, action, runs_before=runs_before)
        # 本案盤點只讀 OS／Git；沿原 plan 的 native query mode，避免逐查詢重寫大型診斷收據。
        query = (_PublisherGuardCommands(request)
                 if plan.get("guard_stop_authority", {}).get("incident_id")
                 == runtime_manifest.RESTART_RESERVE_CAPACITY_INCIDENT
                 and isinstance(commands, _PublisherGuardCommands) and commands.runner is None else commands)
        closed = _pg_capacity_stop().finalize(request, receipt, manifest, query)
        _pg_require(type(closed) is bool and (closed or not stop["closed"]),
                    "capacity stop finalizer outcome UNKNOWN")
        if closed:
            _pg_require(_pg_capacity_stop_match(manifest, plan["guard_stop_authority"], allow_closed=True)["closed"],
                        "capacity stop finalizer closure readback UNKNOWN")
        _pg_finish(request, receipt, event, closed=closed, remote=remote)
        if not closed:
            receipt["status"] = "POSTCHECK_PENDING"
            _pg_save(request, receipt)
        return closed


def _pg_health(request, receipt, commands):
    plan = receipt["plan"]
    state = Path(plan["state_root"])
    _pg_require(runtime_manifest._SHUTDOWN_LEASE.get() is None
                and os.environ.get("PANTHEON_RUNTIME_SHUTDOWN_LEASE_FD") is None,
                "postcheck cannot run under shutdown EX")
    _pg_require(receipt.get("ex_releases") and receipt["ex_releases"][-1].get("fd_closed") is True,
                "EX release terminal UNKNOWN")
    _pg_require(receipt.get("permit_revoked") is True
                and not runtime_manifest.shutdown_readiness_permit_path(state).exists(), "permit cleanup incomplete")
    commands.deadline = time.monotonic() + request.health_timeout_seconds
    with _pg_watchdog(request.health_timeout_seconds):
        labels = _pg_target_labels(plan)
        runs_before = {}
        if request.capacity_stop_handoff:
            closed = next((row for row in reversed(receipt["events"])
                           if row["action"] == "finalize-capacity-stop-handoff"), {})
            _pg_require(closed.get("outcome") == "READBACK" and closed.get("closed") is True,
                        "capacity stop handoff closure is not proven")
            runs_before = closed["runs_before"]
            observed = {label: _pg_capacity_stop_target_service(request, receipt, commands, label) for label in labels}
        else:
            observed = _pg_observe(request, commands, labels)
        pending = {}
        for label, item in observed.items():
            identity = item.get("identity") or {}
            _pg_require(item["topology"] == "LOADED", "health control UNKNOWN or service absent")
            _pg_require(_pg_activation().capture_file_identity(request.launch_agents_dir / f"{label}.plist")["sha256"]
                        == plan["staged_plists"][label]["sha256"], "normal plist readback mismatch")
            exits = identity.get("last_exit_codes", [])
            fenced_exit = request.capacity_stop_handoff and exits == [os.EX_TEMPFAIL]
            stopped_guard_exit = request.capacity_stop_handoff and label == PUBGUARD_LABELS[1] and exits == [1]
            _pg_require(not exits or exits == [0] or fenced_exit or stopped_guard_exit,
                        f"normal payload last exit nonzero: {label}")
            runs = identity.get("runs", [])
            pids = identity.get("pids", [])
            states = identity.get("states", [])
            _pg_require(len(runs) == 1 and runs[0] >= 0 and len(states) == 1,
                        "normal payload identity UNKNOWN")
            if label in runs_before:
                _pg_require(runs[0] >= runs_before[label], f"capacity stop target run count regressed: {label}")
            if len(pids) == 1 and pids[0] > 1 and states == ["running"]:
                pending[label] = "RUNNING_NATURAL_TICK"
            elif not pids and states[0] in _pg_activation().TERMINAL_SERVICE_STATES:
                if fenced_exit or stopped_guard_exit:
                    pending[label] = "CAPACITY_STOP_EXIT_PENDING_NATURAL_TICK"
                elif runs[0] < 1 or not exits or runs[0] == runs_before.get(label):
                    pending[label] = "READY_PENDING_NATURAL_TICK"
            else:
                raise PromotionError(f"normal payload process state UNKNOWN: {label}")
        manifest = _pg_load_manifest(request.new_manifest_path, commands, plan["manifest_digest"])
        runtime_manifest.validate_barrier(Path(plan["barrier"]), manifest)
        if _pg_target_labels(plan) != PUBGUARD_LABELS:
            _pg_require(not _pg_activation().read_disabled_service_labels(_pg_target_labels(plan), runner=commands),
                        "admitted target service disabled; readback only")
        five = _pg_check_five(request, commands, plan)
        if request.capacity_stop_handoff:
            stop = _pg_capacity_stop_match(manifest, plan["guard_stop_authority"], allow_closed=True)
            _pg_require(stop["closed"], "capacity stop handoff reopened; preserve")
        else:
            stop = _pg_guard_clear(manifest, request.attended_capacity_window)
        receipt.setdefault("guard_observations", []).append(stop)
        remote = _pg_published_remote(request, receipt, commands)
        _pg_require(remote["status"] in {"TARGET", "PUBLISHED_DESCENDANT"}, "remote health readback UNKNOWN")
        if (request.capacity_stop_handoff or request.attended_capacity_window is not None
                ) and remote["status"] == "TARGET":
            pending.setdefault(PUBGUARD_LABELS[0], "READY_PENDING_NATURAL_PUBLICATION")
        _pg_require(not os.path.lexists(state / "push-outcome-unresolved.json"),
                    "PUBLICATION_RECOVERY_REQUIRED: publisher push unresolved before health commit")
        if "health" in receipt:
            receipt.setdefault("health_history", []).append(receipt["health"])
        receipt["health"] = {"services": observed, "five_services": five, "remote": remote,
                             "at": _utc_now(), "after_ex_release": True,
                             "pending_services": pending, "payload_completed": not pending,
                             "normal_natural_tick_completed": not pending}
        receipt["status"] = (
            "POSTCHECK_PENDING" if pending else
            "ATTENDED_PUBLICATION_VERIFIED" if request.attended_capacity_window is not None else "HEALTHY"
        )
        _pg_save(request, receipt)


def _pg_run_locked(request, *, expected_plan_digest, runner, recovering, unopened_return=None):
    activation = _pg_activation()
    receipt = activation.load_action_receipt(_pg_receipt_path(request))
    _pg_require(receipt.get("plan_digest") == expected_plan_digest
                and _json_digest(receipt["plan"]) == expected_plan_digest, "receipt plan digest mismatch")
    _pg_require(receipt["status"] != "PREPARING", "recovery materials not durably prepared")
    _pg_require(receipt.get("unopened_return", unopened_return) == unopened_return,
                "原交易已轉入退回，禁止續裝新版")
    if unopened_return is not None:
        _pg_require(recovering and request.push_source and _pg_preservation_required(request)
                    and receipt["plan"]["quiesce"]["proof"].get("admission_mode") == "operator_stopped"
                    and unopened_return["before_sha"] == request.target_sha
                    and unopened_return["original_plan"] == expected_plan_digest
                    and unopened_return["target_sha"] != request.target_sha
                    and bool(SHA1_PATTERN.fullmatch(unopened_return["target_sha"]))
                    and any(event["action"] == "source-push" for event in receipt["events"])
                    and not any(event["action"] == "activate-barrier" for event in receipt["events"])
                    and not _pg_handoff_published(receipt), "僅限已送出且從未開閘的一般換版")
    commands = _PublisherGuardCommands(request, receipt, runner)
    attempt = {"at": _utc_now(), "recovering": recovering, "outcome": "STARTED"}
    receipt["attempts"].append(attempt)
    _pg_save(request, receipt)
    try:
        with _pg_watchdog(1500):
            # 靜態 authority 重驗；不以一次 plan 或舊 status 取代實測。
            published = _pg_handoff_published(receipt)
            # 已發布只讀回與撤 permit，逾期不能阻斷排空後的收尾。
            restoring = recovering and published and request.attended_capacity_window is not None
            static = _pg_spec(request, commands,
                              receipt=receipt if request.capacity_stop_handoff or _pg_preservation_required(request) else None,
                              restoring=restoring, integrity="reread" if recovering or published else "sealed")
            sealed = {key: value for key, value in receipt["plan"].items()
                      if key not in {"old_plists", "initial_services", "previous_authorities", "previous_disabled", "startup_semantics"}}
            if recovering or published:  # 已完整重讀；服務起來後會更新 refs，不能再拿上線前的指紋比
                static["actor_git_files"] = sealed.get("actor_git_files")
            _pg_require(static == sealed, "sealed actor/manifest/controller/input drift")
            _pg_resume_commands(request, receipt)
            _pg_check_previous(request, receipt, commands)
            for label in _pg_target_labels(receipt["plan"]):
                path = request.transaction_root / f"{label}.target.plist"
                _pg_require(file_sha256(path) == sealed["staged_plists"][label]["sha256"], "recovery payload missing")
            remote = (_pg_published_remote(request, receipt, commands) if published
                      else _pg_remote(request, commands, expected_release=receipt["plan"].get("release")))
            receipt["remote"] = remote
            _pg_save(request, receipt)
            allow_source_push = request.push_source and not recovering and not any(
                event["action"] == "source-push" for event in receipt["events"])
            _pg_require(remote["status"] in ({"TARGET", "PUBLISHED_DESCENDANT"} if published else {"TARGET"})
                        or (not published and remote["status"] == "OLD" and allow_source_push),
                        "remote OLD/UNKNOWN; no bootstrap or push")
        # 各 bounded 段獨立 timer；EX 上限含 acquire、可選的單次 push 及交接，另有五秒故障收尾。
        # barrier 一旦發布，apply/recover 永遠只 readback；running 或 pending 不可成為重啟理由。
        stop = receipt["plan"].get("guard_stop_authority") or {}
        writer = nullcontext()
        if request.capacity_stop_handoff and stop.get("incident_id") == runtime_manifest.ATTENDED_CAPACITY_INCIDENT:
            writer = _pg_capacity_stop().terminal_writer(Path(stop["queue_state"]))
        if _pg_preservation_required(request) and published:
            _pg_preservation().verify(request, receipt)
        health_due = False
        with writer:
            if unopened_return is not None:
                _pg_forward(request, receipt, commands, unopened_return=unopened_return)
                attempt["outcome"] = receipt["status"]
                _pg_save(request, receipt)
                return receipt
            if not _pg_handoff_published(receipt):
                _pg_forward(request, receipt, commands, allow_source_push=allow_source_push)
            else:
                _pg_reconcile_published_cleanup(request, receipt, commands)
            window = request.attended_capacity_window
            if restoring and window is not None and not runtime_manifest.attended_capacity_window_open(
                    window, Path(receipt["plan"]["state_root"])):
                receipt["status"] = "ATTENDED_WINDOW_CLOSED"
            elif not request.capacity_stop_handoff or _pg_capacity_stop_finalize(request, receipt, commands):
                health_due = True
        if health_due:
            _pg_health(request, receipt, commands)
        attempt["outcome"] = receipt["status"]
        _pg_save(request, receipt)
        return receipt
    except BaseException as error:
        receipt["status"] = "RECOVERY_REQUIRED"
        attempt.update(outcome="FAILED", error=f"{type(error).__name__}: {error}")
        receipt["errors"].append({"phase": "recover" if recovering else "apply", "error": attempt["error"], "at": _utc_now()})
        _pg_save(request, receipt)
        # 故障也要取得五服務 after 證據；取不到時保留 UNKNOWN 與原錯誤。
        try:
            commands.deadline = time.monotonic() + 5
            with _pg_watchdog(5):
                if _pg_target_labels(receipt["plan"]) == PUBGUARD_LABELS:
                    receipt["five_after_failure"] = {"status": "PASS", "observations":
                        _pg_check_five(request, commands, receipt["plan"])}
                else:
                    observed = _pg_observe(request, commands, _pg_target_labels(receipt["plan"]))
                    receipt["target_after_failure"] = {"status": "OBSERVED", "services": observed}
                    _pg_require(all(item["topology"] != "UNKNOWN" for item in observed.values()),
                                "target failure readback UNKNOWN")
        except BaseException as readback_error:
            receipt["five_after_failure"] = {"status": "UNKNOWN", "error": f"{type(readback_error).__name__}: {readback_error}"}
            receipt["errors"].append({"phase": "five-after-failure", "error": receipt["five_after_failure"]["error"]})
        _pg_save(request, receipt)
        raise PromotionError(attempt["error"]) from error


def _pg_run(request, *, expected_plan_digest, runner, recovering):
    """只序列化本 receipt 的 writer；正式 runtime 排他仍由原 shutdown lease 負責。"""
    with _pg_controller_lock(request):
        try:
            _pg_require(isinstance(expected_plan_digest, str) and bool(SHA256_PATTERN.fullmatch(expected_plan_digest)),
                        "explicit expected plan digest required")
            prior = _pg_activation().load_action_receipt(_pg_receipt_path(request))
            _pg_require(prior.get("plan_digest") == expected_plan_digest
                        and _json_digest(prior["plan"]) == expected_plan_digest, "receipt plan digest mismatch")
            _pg_require(prior["plan"]["request"] == _pg_request_payload(request), "sealed request mismatch")
            return _pg_run_locked(request, expected_plan_digest=expected_plan_digest, runner=runner, recovering=recovering)
        except BaseException as error:
            if request.controlled_quiesce:
                receipt = _pg_activation().load_action_receipt(_pg_receipt_path(request))
                pushed = any(event["action"] == "source-push" for event in receipt["events"])
                unowned_target = (_pg_preservation_required(request) and not pushed
                                  and receipt.get("remote", {}).get("status") == "TARGET")
                if not unowned_target and ("plan" not in receipt or not _pg_handoff_published(receipt)) and (not pushed or (
                        receipt.get("remote", {}).get("status") == "OLD"
                        and receipt["remote"].get("release_tag") is None)):
                    _pg_q_resume_error(request, receipt, runner, error)
            raise


def apply_publisher_guard(request: PublisherGuardRequest, *, expected_plan_digest: str, runner=None):
    """已 prepare 的交接；預設 target-only，僅 explicit opt-in 才在自持 EX 內送 source。"""
    return _pg_run(request, expected_plan_digest=expected_plan_digest, runner=runner, recovering=False)


def recover_publisher_guard(request: PublisherGuardRequest, *, expected_plan_digest: str, runner=None):
    """延續原 receipt、lineage 與錯誤；只重驗並 forward 到封存的新同版。"""
    return _pg_run(request, expected_plan_digest=expected_plan_digest, runner=runner, recovering=True)


def handoff_unopened_publisher_guard(request, *, expected_plan_digest, unopened_return, runner=None):
    """由原交易鎖保護已核對的退回版本，停妥但不推送或啟動退回版。"""
    with _pg_controller_lock(request):
        prior = _pg_activation().load_action_receipt(_pg_receipt_path(request))
        _pg_require(prior["plan"]["request"] == _pg_request_payload(request), "sealed request mismatch")
        return _pg_run_locked(request, expected_plan_digest=expected_plan_digest, runner=runner,
                              recovering=True, unopened_return=unopened_return)


def _pg_promotion_request_payload(payload):
    payload = dict(payload)
    for field in ("source_repo", "old_manifest_path", "new_manifest_path", "launch_agents_dir", "transaction_root",
                  "capacity_receipt_path"):
        payload[field] = Path(payload[field])
    payload["staged_plists"] = tuple(Path(item) for item in payload["staged_plists"])
    return PublisherGuardRequest(**payload)


def _pg_request_from_file(path):
    return _pg_promotion_request_payload(_read_json(path))


# 退役保存只由顯式維護入口啟動；普通 apply／publisher 不轉入此分支。
def _rp_libc():
    import ctypes
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib', use_errno=True)
    return lib


def _rp_xattrs(path):
    """Darwin SDK sys/xattr.h：對 link 本體操作，絕不跟隨外部 Python。"""
    import ctypes
    lib = _rp_libc()
    lib.listxattr.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    lib.listxattr.restype = ctypes.c_ssize_t
    lib.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                            ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    lib.getxattr.restype = ctypes.c_ssize_t
    raw = os.fsencode(path)
    size = lib.listxattr(raw, None, 0, 1)
    _pg_require(0 <= size <= 65536, 'retired xattr listing UNKNOWN')
    buf = ctypes.create_string_buffer(max(1, size))
    _pg_require(lib.listxattr(raw, buf, size, 1) == size, 'retired xattr list drift')
    result = {}
    for name in buf.raw[:size].split(b'\0'):
        if not name:
            continue
        _pg_require(name in (b'com.apple.provenance', b'com.apple.FinderInfo'), 'retired unknown xattr/ACL')
        n = lib.getxattr(raw, name, None, 0, 0, 1)
        _pg_require(0 <= n <= 65536, 'retired xattr unreadable')
        value = ctypes.create_string_buffer(max(1, n))
        _pg_require(lib.getxattr(raw, name, value, n, 0, 1) == n, 'retired xattr value drift')
        _pg_require(name != b'com.apple.FinderInfo' or n == 32, 'retired FinderInfo invalid')
        result[name.decode('ascii')] = value.raw[:n].hex()
    return result


def _rp_metadata(path, *, _root_context=None):
    import ctypes
    import struct
    lib = _rp_libc()
    # SDK sys/attr.h：EXTENDED_SECURITY 的 attrreference。零長度是無 ACL；
    # 含空 ACL／繼承 flags 等任何 security payload 均不在本 profile。
    lib.getattrlist.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_size_t, ctypes.c_ulong]
    attributes = ctypes.create_string_buffer(struct.pack('=HHIIIII', 5, 0, 0x00400000, 0, 0, 0, 0))
    security = ctypes.create_string_buffer(4096)
    _pg_require(lib.getattrlist(os.fsencode(path), attributes, security, 4096, 1) == 0,
                'retired ACL unreadable')
    length, offset, size = struct.unpack_from('=IiI', security.raw)
    _pg_require(length == 12 and offset == 8 and size == 0, 'retired ACL/security payload forbidden')
    s = path.lstat()
    mode = stat.S_IMODE(s.st_mode)
    _pg_require(not mode & 0o7000 and s.st_uid == os.getuid(), 'retired special mode/owner')
    kind = 'dir' if stat.S_ISDIR(s.st_mode) else 'file' if stat.S_ISREG(s.st_mode) else 'link' if stat.S_ISLNK(s.st_mode) else None
    _pg_require(kind is not None, 'retired special member')
    if kind != 'dir':
        _pg_require(s.st_nlink == 1, 'retired hardlink forbidden')
    if kind == 'file':
        _pg_require(s.st_blocks * 512 >= s.st_size, 'retired sparse file forbidden')
    flags = getattr(s, 'st_flags', None)
    _pg_require(flags == 0 or (kind == 'file' and path.name == '.DS_Store' and flags == 32768),
                'retired unsupported flags')
    return {'kind': kind, 'mode': mode, 'uid': s.st_uid, 'gid': s.st_gid,
            'mtime_ns': s.st_mtime_ns, 'flags': flags,
            'xattrs': _rp_xattrs(path) if _root_context is None else _rp_root_xattrs(path, _root_context)}


_RP_PROVENANCE = 'com.apple.provenance'
_RP_SPECIAL_NAMES = ('.DS_Store', 'artifacts/.DS_Store', 'artifacts/fortune_council/.DS_Store', 'app/.DS_Store', 'app/web/.DS_Store')
_RP_MACL = 'com.apple.macl'
_RP_SIXDAD_PROFILE_RECOVERY = 'sixdad-profile-recovery-v1'


def _rp_creation_policy(binding):
    return _pg_activation().retired_creation_profile(binding)


def _rp_raw_directory_attrs(fd):
    """只供具名root建立／保全讀回；普通Source/archive讀者仍走嚴格reader。"""
    import ctypes
    lib = _rp_libc()
    lib.flistxattr.argtypes = [ctypes.c_int,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_int]
    lib.flistxattr.restype = ctypes.c_ssize_t
    lib.fgetxattr.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_uint32,ctypes.c_int]
    lib.fgetxattr.restype = ctypes.c_ssize_t
    n = lib.flistxattr(fd,None,0,0)
    _pg_require(0 <= n <= 65536,'retired root attrs listing UNKNOWN')
    names = ctypes.create_string_buffer(max(1,n))
    _pg_require(lib.flistxattr(fd,names,n,0) == n,'retired root attrs listing drift')
    result = {}; total = 0
    for name in names.raw[:n].split(b'\0'):
        if not name:continue
        size = lib.fgetxattr(fd,name,None,0,0,0);total += max(0,size)
        _pg_require(0 <= size <= 65536 and total <= 65536,'retired root attrs size UNKNOWN')
        value = ctypes.create_string_buffer(max(1,size))
        _pg_require(lib.fgetxattr(fd,name,value,size,0,0) == size,'retired root attrs value drift')
        result[os.fsdecode(name)] = value.raw[:size].hex()
    return result


def _rp_root_xattrs(path, context):
    value = os.fstat(context['fd']); birth = context.get('birth')
    _pg_require(str(path) == context['restore_root'] and stat.S_ISDIR(value.st_mode)
                and (value.st_dev,value.st_ino) == (context['identity']['device'],context['identity']['inode']),
                'retired root metadata not held original fd')
    attrs = _rp_raw_directory_attrs(context['fd'])
    if context.get('custody') is not None:
        _pg_require(attrs == context['custody']['xattrs_hex'],'retired unknown custody attrs drift')
        return attrs
    policy = context['policy']
    _pg_require(birth and birth['relative'] == '' and birth['leaf'] == Path(path).name
                and policy['restore_root'] == str(path) and policy['transaction_root'] == str(Path(path).parent)
                and (Path(path).parent.stat().st_dev,Path(path).parent.stat().st_ino)
                == (birth['parent']['device'],birth['parent']['inode']), 'retired root creation witness scope invalid')
    _pg_require(set(attrs) <= {_RP_MACL,_RP_PROVENANCE,'com.apple.FinderInfo'}
                and attrs.get(_RP_MACL) == policy['xattrs_hex'][_RP_MACL]
                and ('com.apple.FinderInfo' not in attrs or len(attrs['com.apple.FinderInfo']) == 64),
                'retired root creation attrs changed')
    return attrs


def _rp_initialize_root(path, fd, parent_fd, leaf, birth, profile, progress):
    """先留下出生與意圖，完成原生屬性列舉後封定穩定身分。"""
    from copy import deepcopy
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    path = Path(path)
    check = _pg_require
    seal = TrustedSandboxDirectoryAuthority._sealed_name
    value = _rp_identity(os.fstat(fd))
    check(profile.get('kind') == 'restore-root-macl-initialization-v1'
          and profile['restore_root'] == str(path)
          and profile['transaction_root'] == str(path.parent)
          and birth['relative'] == '' and birth['leaf'] == leaf
          and path.name == leaf and birth['identity'] == value,
          'native initialization requires original scoped birth')
    parent = os.fstat(parent_fd)
    check((parent.st_dev, parent.st_ino) == (birth['parent']['device'], birth['parent']['inode']),
          'native initialization parent drift')
    seal(parent_fd, leaf, fd)
    check(not os.listdir(fd), 'native initialization root is not empty')
    intent = {'kind': 'first-fd-attrs-v1', 'birth': deepcopy(birth),
              'profile': deepcopy(profile), 'state': 'INTENT'}
    progress('native-init-intent', deepcopy(intent))
    seal(parent_fd, leaf, fd)
    check(_rp_identity(os.fstat(fd)) == value,
          'native initialization intent callback changed fd')

    # 初次列舉的身分差異只限原生呼叫邊界，全部欄位都保留證據。
    attrs = _rp_raw_directory_attrs(fd)
    after = _rp_identity(os.fstat(fd))
    seal(parent_fd, leaf, fd)
    check({k: v for k, v in value.items() if k != 'ctime_ns'}
          == {k: v for k, v in after.items() if k != 'ctime_ns'},
          'native initialization structural identity drift')
    check(attrs == profile['xattrs_hex'] and not os.listdir(fd),
          'native initialization attributes or namespace drift')
    context = {'restore_root': str(path), 'fd': fd, 'identity': after,
               'birth': birth, 'policy': profile}
    entry = _rp_restored_entry(path, fd, parent_fd, leaf, root_context=context)
    check(entry['identity'] == after and entry['metadata']['xattrs'] == attrs,
          'native initialization did not stabilize')
    record = {**intent, 'state': 'COMPLETE', 'before': value, 'after': after,
              'attrs': attrs, 'entry': entry}
    progress('native-init-complete', deepcopy(record))
    seal(parent_fd, leaf, fd)
    check(_rp_identity(os.fstat(fd)) == after,
          'native initialization completion callback changed fd')
    return record


def _rp_recover_initialized_root(path, fd, parent_fd, leaf, birth, profile, record):
    """只有完整見證可讀；不把當前路徑掃描結果補寫成出生。"""
    from copy import deepcopy
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    check = _pg_require
    check(record.get('state') == 'COMPLETE' and record.get('kind') == 'first-fd-attrs-v1'
          and record.get('birth') == birth and record.get('profile') == profile
          and record.get('before') == birth['identity'],
          'native initialization durable completion missing')
    before, after = record['before'], record['after']
    check(set(before) == set(after)
          and {k: v for k, v in before.items() if k != 'ctime_ns'}
          == {k: v for k, v in after.items() if k != 'ctime_ns'},
          'native initialization recorded identity drift')
    check(record['attrs'] == profile['xattrs_hex'], 'native initialization recorded attrs drift')
    TrustedSandboxDirectoryAuthority._sealed_name(parent_fd, leaf, fd)
    check(_rp_identity(os.fstat(fd)) == after and not os.listdir(fd),
          'native initialization recovered identity drift')
    context = {'restore_root': str(path), 'fd': fd, 'identity': after,
               'birth': birth, 'policy': profile}
    entry = _rp_restored_entry(path, fd, parent_fd, leaf, root_context=context)
    check(entry == record['entry'], 'native initialization recovered entry drift')
    return entry


def _rp_root_context(root, fd, witness):
    return {'restore_root':str(root),'fd':fd,'identity':witness['birth']['identity'],
            'birth':witness['birth'],'policy':witness['policy']}


def _rp_root_effective(entry, witness):
    if witness is None:return entry
    result = json.loads(json.dumps(entry))
    result['metadata']['xattrs'][_RP_MACL] = witness['policy']['xattrs_hex'][_RP_MACL]
    return result


def _rp_policy(binding, inventory):
    """規則只對本筆原inventory的五個具名葉；不改source或capsule期望。"""
    p = binding.get('metadata_policy')
    if p is None:
        return None
    _pg_require(set(p) == {'kind', 'root', 'transaction_root', 'inventory_digest', 'creation_value', 'members'}
                and p['kind'] == 'creation-provenance-v1' and p['root'] == binding['root']
                and p['transaction_root'] == binding['transaction_root']
                and p['inventory_digest'] == _json_digest(inventory)
                and set(p['members']) == set(_RP_SPECIAL_NAMES), 'retired metadata policy scope mismatch')
    value = p['creation_value']
    _pg_require(isinstance(value, str) and 0 < len(value) <= 131072 and len(value) % 2 == 0
                and re.fullmatch('[0-9a-f]+', value), 'retired creation value invalid')
    if binding['purpose'] == 'production':
        subjects = {'guard-b0cf-edc69e81c449decb': 312315387, 'article-sidecar-6dadfd72eead-20261124': 295014599}
        _pg_require(Path(binding['root']).parent == Path('/Users/mattkuo/Documents/Pantheon-canary-runtime-v8/state/actors')
                    and subjects.get(Path(binding['root']).name) == inventory['']['identity']['inode'], 'retired policy root excluded')
    for name, digest in p['members'].items():
        entry = inventory.get(name, {}); m = entry.get('metadata', {})
        _pg_require(m.get('kind') == 'file' and m.get('flags') == 32768
                    and set(m.get('xattrs', {})) == {'com.apple.FinderInfo'}
                    and len(m.get('xattrs', {}).get('com.apple.FinderInfo', '')) == 64
                    and digest == _json_digest(m), 'retired policy original profile mismatch')
    return p


def _rp_effective(entry, name, witness, policy, identity, root):
    """局部有效期望；不得把建立見證借給不同fd／名稱／交易。"""
    if policy is None or name not in policy['members']:
        return entry
    _pg_require(name in _RP_SPECIAL_NAMES and witness is not None and witness['relative'] == name
                and witness['transaction_root'] == policy['transaction_root']
                and witness['restore_root'] == str(root)
                and Path(root).is_relative_to(Path(policy['transaction_root'])), 'retired creation witness scope missing')
    created = witness['created']; before = created['identity']; m = entry['metadata']
    _pg_require(m['kind'] == 'file' and m['flags'] == 32768 and set(m['xattrs']) == {'com.apple.FinderInfo'}
                and len(m['xattrs'].get('com.apple.FinderInfo', '')) == 64
                and _json_digest(m) == policy['members'][name]
                and created['metadata']['kind'] == 'file' and created['size'] == 0
                and created['metadata']['xattrs'].get(_RP_PROVENANCE) == policy['creation_value']
                and identity['nlink'] == before['nlink'] == 1
                and (identity['device'], identity['inode'], stat.S_IFMT(identity['mode'])) ==
                    (before['device'], before['inode'], stat.S_IFMT(before['mode'])), 'retired creation witness fd/value mismatch')
    result = json.loads(json.dumps(entry))
    result['metadata']['xattrs'][_RP_PROVENANCE] = policy['creation_value']
    return result


def _rp_fd_xattrs(fd):
    """Darwin sys/xattr.h：連結的 O_SYMLINK fd 也只操作本體。"""
    import ctypes
    lib = _rp_libc()
    lib.flistxattr.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    lib.flistxattr.restype = ctypes.c_ssize_t
    lib.fgetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                             ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    lib.fgetxattr.restype = ctypes.c_ssize_t
    size = lib.flistxattr(fd, None, 0, 0)
    _pg_require(0 <= size <= 65536, 'retired fd xattr listing UNKNOWN')
    buf = ctypes.create_string_buffer(max(1, size))
    _pg_require(lib.flistxattr(fd, buf, size, 0) == size, 'retired fd xattr list drift')
    result = {}
    for name in buf.raw[:size].split(b'\0'):
        if not name:
            continue
        _pg_require(name in (b'com.apple.provenance', b'com.apple.FinderInfo'), 'retired unknown fd xattr/ACL')
        n = lib.fgetxattr(fd, name, None, 0, 0, 0)
        _pg_require(0 <= n <= 65536, 'retired fd xattr unreadable')
        value = ctypes.create_string_buffer(max(1, n))
        _pg_require(lib.fgetxattr(fd, name, value, n, 0, 0) == n, 'retired fd xattr value drift')
        _pg_require(name != b'com.apple.FinderInfo' or n == 32, 'retired fd FinderInfo invalid')
        result[name.decode('ascii')] = value.raw[:n].hex()
    return result


def _rp_restored_entry(path, fd, parent_fd, leaf, *, root_context=None):
    """具名讀回不能把替代物升格為 held fd 的 owned／sealed 原件。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    seal = TrustedSandboxDirectoryAuthority._sealed_name
    seal(parent_fd, leaf, fd)
    if root_context is None:
        entry = _rp_entry(path)
    else:
        value = os.fstat(fd)
        entry = {'metadata':_rp_metadata(path,_root_context=root_context),'identity':_rp_identity(value),'size':0}
    seal(parent_fd, leaf, fd)
    _pg_require(entry['identity'] == _rp_identity(os.fstat(fd)), 'retired restore readback not held fd')
    return entry


def _rp_set_metadata(path, expected, *, fd, parent_fd, leaf, checkpoint=None, preserve_creation=False, root_context=None):
    """所有副作用只走原 owned fd；回呼後先核 parent/name，絕不退回 path setter。"""
    import ctypes
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    check = checkpoint or (lambda: None)
    def sealed():
        check()
        TrustedSandboxDirectoryAuthority._sealed_name(parent_fd, leaf, fd)
    lib = _rp_libc()
    lib.fsetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                             ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    lib.fremovexattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    lib.fchflags.argtypes = [ctypes.c_int, ctypes.c_uint32]
    sealed()
    current = (_rp_fd_xattrs(fd) if root_context is None else
               _rp_restored_entry(path,fd,parent_fd,leaf,root_context=root_context)['metadata']['xattrs'])
    if root_context is not None:
        expected = json.loads(json.dumps(expected))
        expected['xattrs'][_RP_MACL] = root_context['policy']['xattrs_hex'][_RP_MACL]
    for name in set(current) - set(expected['xattrs']):
        sealed()
        _pg_require(lib.fremovexattr(fd, name.encode(), 0) == 0, 'retired xattr removal failed')
    for name, value in expected['xattrs'].items():
        if root_context is not None and name == _RP_MACL:
            sealed(); _pg_require(current.get(name) == value,'retired MACL changed; setter forbidden')
            continue
        if preserve_creation and name == _RP_PROVENANCE:
            _pg_require(current.get(name) == value, 'retired creation mark changed before setter')
            continue
        body = bytes.fromhex(value)
        sealed()
        _pg_require(lib.fsetxattr(fd, name.encode(), body, len(body), 0, 0) == 0,
                    'retired xattr restore failed')
    sealed(); os.fchown(fd, expected['uid'], expected['gid'])
    sealed(); os.fchmod(fd, expected['mode'])
    sealed(); os.utime(fd, ns=(expected['mtime_ns'], expected['mtime_ns']))
    sealed(); _pg_require(lib.fchflags(fd, expected['flags']) == 0, 'retired flags restore failed')
    sealed()
    before = _rp_identity(os.fstat(fd))
    observed = _rp_metadata(path,**({'_root_context':root_context} if root_context else {}))
    TrustedSandboxDirectoryAuthority._sealed_name(parent_fd, leaf, fd)
    _pg_require(before == _rp_identity(os.fstat(fd)) and observed == expected,
                'retired metadata restore readback mismatch')


def _rp_identity(s):
    return {'device': s.st_dev, 'inode': s.st_ino, 'ctime_ns': s.st_ctime_ns,
            'size': s.st_size, 'nlink': s.st_nlink, 'mode': s.st_mode}


def _rp_fd_content(fd, path):
    """清除時內容 hash 取自 helper 真正持有的同一 fd。"""
    value = os.fstat(fd)
    identity = _rp_identity(value)
    _pg_require(_rp_identity(path.lstat()) == identity, 'retired sealed fd/name drift')
    metadata = _rp_metadata(path)
    result = {'metadata': metadata, 'size': value.st_size}
    if metadata['kind'] == 'file':
        os.lseek(fd, 0, os.SEEK_SET)
        h = hashlib.sha256()
        while chunk := os.read(fd, 1024 * 1024):
            h.update(chunk)
        result['sha256'] = h.hexdigest()
    elif metadata['kind'] == 'link':
        result['target'] = os.fsencode(os.readlink(path)).hex()
    _pg_require(_rp_identity(os.fstat(fd)) == identity and _rp_identity(path.lstat()) == identity,
                'retired sealed fd content changed during read')
    return result


def _rp_entry(path):
    before = path.lstat()
    metadata = _rp_metadata(path)
    result = {'metadata': metadata, 'identity': _rp_identity(before)}
    if metadata['kind'] == 'file':
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            _pg_require(_rp_identity(os.fstat(fd)) == result['identity'], 'retired file replaced on open')
            h = hashlib.sha256()
            while block := os.read(fd, 1024 * 1024):
                h.update(block)
            result.update(sha256=h.hexdigest(), size=before.st_size)
            _pg_require(_rp_identity(os.fstat(fd)) == result['identity'], 'retired file changed on read')
        finally:
            os.close(fd)
    elif metadata['kind'] == 'link':
        result['target'] = os.fsencode(os.readlink(path)).hex()
        result['size'] = before.st_size
    else:
        result['size'] = 0
    _pg_require(_rp_identity(path.lstat()) == result['identity'], 'retired member metadata drift')
    return result


def _rp_inventory(root, *, root_context=None):
    """來源獨立 fd 遍歷：不借封包選擇、Git paths 或忽略規則。"""
    result = {}
    device = root.lstat().st_dev
    def walk(path, relative):
        if relative == '' and root_context is not None:
            value = os.fstat(root_context['fd'])
            entry = {'metadata':_rp_metadata(path,_root_context=root_context),'identity':_rp_identity(value),'size':0}
        else:
            entry = _rp_entry(path)
        _pg_require(entry['identity']['device'] == device, 'retired cross filesystem member')
        result[relative] = entry
        if entry['metadata']['kind'] != 'dir':
            return
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _pg_require(_rp_identity(os.fstat(fd)) == entry['identity'], 'retired directory replaced on open')
            names = sorted(os.listdir(fd), key=os.fsencode)
            witnessed = []
            for name in names:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                child = f'{relative}/{name}' if relative else name
                walk(path / name, child)
                _pg_require(_rp_identity(st) == result[child]['identity'], 'retired namespace witness drift')
                witnessed.append([os.fsencode(name).hex(), st.st_dev, st.st_ino])
            _pg_require(sorted(os.listdir(fd), key=os.fsencode) == names
                        and _rp_identity(os.fstat(fd)) == entry['identity'], 'retired namespace changed')
            entry['children'] = witnessed
        finally:
            os.close(fd)
    walk(root, '')
    return result


def _rp_safe_parent(root, relative):
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    parts = Path(relative).parts
    _pg_require(parts and not Path(relative).is_absolute() and all(p not in ('.', '..') for p in parts),
                'retired unsafe member path')
    with TrustedSandboxDirectoryAuthority(root) as authority:
        fd = authority._open_parent_fd(parts[:-1])
    return fd, parts[-1]


def _rp_open_directory(root, relative):
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    with TrustedSandboxDirectoryAuthority(root) as authority:
        return authority._open_parent_fd(Path(relative).parts)


def _rp_graph(root, inventory):
    """先逐段真目錄解析，再讓 OS 跟隨內部邊；外部邊永不 stat/open。"""
    mapping = {}
    links = {n: e for n, e in inventory.items() if e['metadata']['kind'] == 'link'}
    opaque = '.venv/bin/python'
    for name, entry in links.items():
        target = os.fsdecode(bytes.fromhex(entry['target']))
        _pg_require(os.fsencode(os.readlink(root / name)).hex() == entry['target'], 'retired link text changed')
        if name == opaque:
            _pg_require(os.path.isabs(target), 'retired Python leaf must be external absolute text')
            mapping[name] = {'opaque': entry['target']}
            continue
        if name in ('.venv/bin/python3', '.venv/bin/python3.12'):
            _pg_require(target == 'python' and opaque in links, 'retired Python alias unknown')
            one = (root / name).lstat(); two = (root / opaque).lstat()
            _pg_require(stat.S_ISLNK(one.st_mode) and stat.S_ISLNK(two.st_mode), 'retired alias endpoint not link')
            mapping[name] = {'alias': opaque}
            continue
        _pg_require(target and not os.path.isabs(target), 'retired unknown external link')
        stack = list(Path(name).parts[:-1])
        for segment in target.split('/'):
            current = '/'.join(stack)
            _pg_require(current in inventory and inventory[current]['metadata']['kind'] == 'dir',
                        'retired link prefix is not a true directory')
            fd = _rp_open_directory(root, current)
            os.close(fd)
            if segment in ('', '.'):
                continue
            if segment == '..':
                _pg_require(bool(stack), 'retired link escapes root')
                stack.pop()
            else:
                stack.append(segment)
                member = '/'.join(stack)
                _pg_require(member in inventory and inventory[member]['metadata']['kind'] == 'dir',
                            'retired link prefix/endpoint must be real directory')
        endpoint = '/'.join(stack)
        parent_fd, leaf = _rp_safe_parent(root, name)
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        expected_fd = _rp_open_directory(root, endpoint)
        try:
            a, b = os.fstat(fd), os.fstat(expected_fd)
            _pg_require((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino), 'retired OS link endpoint mismatch')
        finally:
            os.close(fd); os.close(expected_fd)
        mapping[name] = {'directory': endpoint}
    return mapping


def _rp_git(root):
    """只讀原 raw Git；無 checkout/repack/GC/index refresh 或下載。"""
    if not os.path.lexists(root / '.git'):
        return None
    _pg_require(stat.S_ISDIR((root / '.git').lstat().st_mode), 'retired external gitdir')
    for relative in ('.git/commondir', '.git/objects/info/alternates', '.git/objects/info/http-alternates', '.git/modules'):
        _pg_require(not os.path.lexists(root / relative), 'retired external Git dependency')
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0', 'GIT_NO_LAZY_FETCH': '1', 'GIT_TERMINAL_PROMPT': '0'}
    def read(*args):
        p = subprocess.run(['/usr/bin/git', '--no-replace-objects', '-c', 'core.hooksPath=/dev/null',
                            '-c', 'core.fsmonitor=false', '-C', str(root), *args],
                           env=env, capture_output=True, text=True, timeout=30)
        _pg_require(p.returncode == 0, 'retired Git read integrity failure: ' + p.stderr[:300])
        return p.stdout
    config = read('config', '--local', '--list').lower()
    _pg_require(not any(x in config for x in ('include.', 'includeif.', 'partialclone', 'promisor',
                                             'extensions.worktreeconfig', 'core.worktree', 'objects/info')),
                'retired Git external/config dependency')
    objects = read('cat-file', '--batch-all-objects', '--batch-check')
    read('fsck', '--full')
    return {'head': read('rev-parse', 'HEAD').strip(), 'objects_sha256': hashlib.sha256(objects.encode()).hexdigest(),
            'objects': objects.splitlines(), 'refs': read('show-ref', '--head')}


def _rp_pack(root, destination, *, opened=None, checkpoint=None):
    """封包自身另走 scandir stack；不由來源 inventory 驅動成員選擇。

    不用 os.walk 的跟隨式 is_dir 分類，以免分類外部解譯器時已 stat 目標。
    """
    import tarfile
    check = checkpoint or (lambda: None)
    check()
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as output:
        if opened:
            opened(_rp_identity(os.fstat(output.fileno())))
        class CheckedOutput:
            def write(self, body):
                check()
                return output.write(body)
            def tell(self):
                return output.tell()
            def flush(self):
                check(); return output.flush()
        with tarfile.open(fileobj=CheckedOutput(), mode='w', format=tarfile.PAX_FORMAT) as archive:
            def add(path):
                check()
                relative = str(path.relative_to(root)) if path != root else ''
                entry = _rp_entry(path)
                info = tarfile.TarInfo('m' + os.fsencode(relative).hex())
                info.pax_headers = {'PANTHEON.member': json.dumps(entry, sort_keys=True, ensure_ascii=True)}
                info.size = entry['size'] if entry['metadata']['kind'] == 'file' else 0
                if info.size:
                    member_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(member_fd, 'rb') as stream:
                        _pg_require(_rp_identity(os.fstat(stream.fileno())) == entry['identity'], 'retired pack operand changed')
                        archive.addfile(info, stream)
                else:
                    archive.addfile(info)
            add(root)
            pending = [root]
            while pending:
                directory = pending.pop()
                with os.scandir(directory) as entries:
                    for child in sorted(entries, key=lambda e: os.fsencode(e.name)):
                        value = child.stat(follow_symlinks=False)
                        path = Path(directory) / child.name
                        add(path)
                        if stat.S_ISDIR(value.st_mode):
                            pending.append(path)
        check(); output.flush(); os.fsync(output.fileno())
    check()
    _pg_activation()._fsync_directory(destination.parent)


@contextmanager
def _rp_reader(archive):
    """codec 只讀 no-follow regular FD；controller 另提供同 receipt ownership 封印。"""
    if hasattr(archive, 'read'):
        archive.seek(0)
        yield archive
        return
    try:
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise PromotionError('retired archive no-follow open refused') from error
    with os.fdopen(fd, 'rb') as stream:
        value = os.fstat(stream.fileno())
        _pg_require(stat.S_ISREG(value.st_mode) and value.st_uid == os.getuid() and value.st_nlink == 1,
                    'retired archive is not an independent regular file')
        yield stream
        _pg_require(_rp_identity(os.fstat(stream.fileno())) == _rp_identity(value), 'retired archive FD changed during read')


def _rp_decode(archive, expected, *, checkpoint=None):
    """完整 decode、雙向差集及 trailer；整包 hash 不代替來源成員對照。"""
    import tarfile
    check = checkpoint or (lambda: None)
    result = {}
    with _rp_reader(archive) as stream, tarfile.open(fileobj=stream, mode='r:') as tf:
        for member in tf:
            check()
            _pg_require(member.isfile() and member.name.startswith('m'), 'retired archive member type invalid')
            name = os.fsdecode(bytes.fromhex(member.name[1:]))
            _pg_require(name not in result and name in expected, 'retired archive extra/duplicate member')
            entry = json.loads(member.pax_headers['PANTHEON.member'])
            reference = {k: v for k, v in expected[name].items() if k != 'children'}
            _pg_require(entry == reference, 'retired archive source metadata mismatch')
            member_stream = tf.extractfile(member)
            h = hashlib.sha256(); count = 0
            while chunk := member_stream.read(1024 * 1024):
                check()
                h.update(chunk); count += len(chunk)
            wanted = entry['size'] if entry['metadata']['kind'] == 'file' else 0
            _pg_require(count == wanted and (not wanted or h.hexdigest() == entry['sha256']),
                        'retired archive content mismatch')
            result[name] = member
        end = tf.offset
        _pg_require(set(result) == set(expected), 'retired archive member omitted')
        stream.seek(end)
        while tail := stream.read(1024 * 1024):
            check()
            _pg_require(not any(tail), 'retired archive trailing data')
        _pg_require(os.fstat(stream.fileno()).st_size % 10240 == 0, 'retired archive trailer truncated')
    return result


def _rp_capsule_inventory(archive, digest, *, checkpoint=None):
    """不變 metadata 已在本筆 capsule；必須等於首次獨立來源 witness 的 digest。"""
    import tarfile
    check = checkpoint or (lambda: None)
    inventory = {}
    with _rp_reader(archive) as source, tarfile.open(fileobj=source, mode='r:') as tf:
        for member in tf:
            check()
            _pg_require(member.isfile() and member.name.startswith('m'), 'retired capsule metadata type invalid')
            name = os.fsdecode(bytes.fromhex(member.name[1:]))
            _pg_require(name not in inventory, 'retired capsule duplicate metadata')
            inventory[name] = json.loads(member.pax_headers['PANTHEON.member'])
    _pg_require('' in inventory and inventory['']['metadata']['kind'] == 'dir', 'retired capsule root witness missing')
    for entry in inventory.values():
        if entry['metadata']['kind'] == 'dir':
            entry['children'] = []
    for name, entry in inventory.items():
        if name:
            parent = str(Path(name).parent); parent = '' if parent == '.' else parent
            _pg_require(parent in inventory and inventory[parent]['metadata']['kind'] == 'dir',
                        'retired capsule namespace parent mismatch')
            inventory[parent]['children'].append([os.fsencode(Path(name).name).hex(),
                                                   entry['identity']['device'], entry['identity']['inode']])
    for entry in inventory.values():
        if 'children' in entry:
            entry['children'].sort(key=lambda x: x[0])
    _pg_require(_json_digest(inventory) == digest, 'retired capsule differs from independent source inventory')
    _rp_decode(archive, inventory, checkpoint=check)
    return inventory


def _rp_capsule_guard(request, receipt, *, directory_fd=None):
    """final 必須由同筆 temporary inode＋durable rename intent 推出，hash 不授所有權。"""
    temporary = request.transaction_root / 'retired-complete.tar.tmp'
    final = request.transaction_root / 'retired-complete.tar'
    def exists(path):
        if directory_fd is None:
            return os.path.lexists(path)
        try: os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError: return False
        return True
    has_temporary, has_final = exists(temporary), exists(final)
    _pg_require(not (has_temporary and has_final), 'retired capsule dual-name/foreign final')
    if has_final:
        _pg_require(receipt.get('capsule_rename_intent') is True and receipt.get('capsule_seal'),
                    'retired final capsule lacks original rename authority')
        return final, receipt.get('capsule_final_identity') or receipt['capsule_seal']
    if has_temporary:
        _pg_require(receipt.get('temporary_identity'), 'retired temporary ownership UNKNOWN')
        return temporary, receipt.get('capsule_seal') or receipt['temporary_identity']
    _pg_require(not receipt.get('temporary_identity') and receipt.get('status') == 'PREPARED',
                'retired owned capsule disappeared')
    return None, None


def _rp_capsule_value(value, expected, receipt, path, *, request=None):
    if request is not None:
        expected = _rp_expected_identity(request, expected, path)
    _pg_require(stat.S_ISREG(value.st_mode) and value.st_uid == os.getuid()
                and value.st_nlink == 1 and stat.S_IMODE(value.st_mode) == 0o600
                and (value.st_dev, value.st_ino) == (expected['device'], expected['inode']),
                'retired foreign capsule inode/type/owner')
    strict = receipt.get('capsule_final_identity') if path.name == 'retired-complete.tar' else receipt.get('capsule_seal')
    if strict:
        if request is not None: strict = _rp_expected_identity(request, strict, path)
        _pg_require(_rp_identity(value) == strict, 'retired sealed capsule changed')
    elif receipt.get('capsule_seal'):
        _pg_require(value.st_size == receipt['capsule_seal']['size'], 'retired rename capsule size changed')


def _rp_capsule_checkpoint(request, receipt, cache, handles):
    """維護呼叫內保留原 parent/capsule FD；每次仍核 named inode，不反覆開讀同一資料。"""
    if 'parent' not in cache:
        parent = os.open(request.transaction_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        handles.callback(os.close, parent); cache['parent'] = parent
    parent = cache['parent']; held = os.fstat(parent); named = request.transaction_root.lstat()
    expected_parent = _rp_expected_identity(request, receipt['transaction_identity'], request.transaction_root)
    _pg_require((held.st_dev, held.st_ino) == (named.st_dev, named.st_ino) ==
                (expected_parent['device'], expected_parent['inode']) and named.st_uid == os.getuid()
                and stat.S_IMODE(named.st_mode) == 0o700, 'retired capsule parent changed')
    path, expected = _rp_capsule_guard(request, receipt, directory_fd=parent)
    _pg_require(path is not None, 'retired capsule absent')
    value = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    _rp_capsule_value(value, expected, receipt, path, request=request)
    if 'file' not in cache:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        handles.callback(os.close, fd); cache['file'] = fd
    value_fd = os.fstat(cache['file'])
    _rp_capsule_value(value_fd, expected, receipt, path, request=request)
    _pg_require(_rp_identity(value_fd) == _rp_identity(value), 'retired capsule name separated from held FD')


@contextmanager
def _rp_owned_capsule(request, receipt, *, checkpoint=None, renaming=False):
    """同一 sealed FD 做 hash/decode/restore，且核原 transaction parent 與 named operand。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    check = checkpoint or (lambda: None)
    check()
    path, expected = _rp_capsule_guard(request, receipt)
    _pg_require(path is not None, 'retired capsule absent')
    with TrustedSandboxDirectoryAuthority(request.transaction_root) as authority:
        parent = _rp_expected_identity(request, receipt['transaction_identity'], request.transaction_root)
        held_parent = os.fstat(authority.fd)
        _pg_require((held_parent.st_dev, held_parent.st_ino) == (parent['device'], parent['inode']),
                    'retired capsule transaction parent changed')
        fd = authority.open_file(path.name, flags=os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            value = os.fstat(stream.fileno())
            _rp_capsule_value(value, expected, receipt, path, request=request)
            authority._sealed_name(authority.fd, path.name, stream.fileno())
            yield stream
            check()
            after = _rp_identity(os.fstat(stream.fileno()))
            if renaming:
                _pg_require(receipt.get('capsule_rename_intent') is True
                            and all(after[k] == _rp_identity(value)[k] for k in after if k != 'ctime_ns'),
                            'retired capsule changed across owned rename')
                authority._sealed_name(authority.fd, 'retired-complete.tar', stream.fileno())
            else:
                _pg_require(after == _rp_identity(value), 'retired capsule changed on held FD')
                authority._sealed_name(authority.fd, path.name, stream.fileno())


def _rp_hash_stream(stream, checkpoint=None):
    check = checkpoint or (lambda: None)
    stream.seek(0); digest = hashlib.sha256()
    while body := stream.read(1024 * 1024):
        check(); digest.update(body)
    return digest.hexdigest()


def _rp_capsule_rename(request, receipt, checkpoint):
    """Darwin renameatx_np(RENAME_EXCL)：不覆寫晚到的 foreign final。"""
    import ctypes
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    with TrustedSandboxDirectoryAuthority(request.transaction_root) as authority:
        with _rp_owned_capsule(request, receipt, checkpoint=checkpoint, renaming=True) as stream:
            checkpoint()
            authority._sealed_name(authority.fd, 'retired-complete.tar.tmp', stream.fileno())
            lib = _rp_libc()
            lib.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            _pg_require(lib.renameatx_np(authority.fd, b'retired-complete.tar.tmp', authority.fd,
                                         b'retired-complete.tar', 4) == 0, 'retired exclusive capsule rename refused')
            os.fsync(authority.fd)
            # context 的 original name 讀回改由新名稱核，關閉前仍持同一個 inode。
            authority._sealed_name(authority.fd, 'retired-complete.tar', stream.fileno())
            return _rp_identity(os.fstat(stream.fileno()))


def _rp_restore_leaf(tf, member, root, name, entry, *, checkpoint=None, progress=None, policy=None, witnesses=None, directory_owned=None, parent_identity=None):
    """單葉還原器不看兄弟是否存在，不覆寫、不執行 hook、不解參照連結。"""
    outer_check = checkpoint or (lambda: None)
    raw_note = progress or (lambda *a, **k: None)
    _pg_require(directory_owned is not None and parent_identity is not None, 'retired restore parent capability missing')
    outer_check()
    parent, leaf = _rp_restore_parent(root, name, directory_owned, parent_identity=parent_identity)
    fd = None
    def check():
        _rp_restore_boundary(root, name, directory_owned, parent, parent_identity, outer_check, fd)
    def note(action, relative, **facts):
        check(); raw_note(action, relative, **facts); check()
    try:
        note('intent', name, operation='create')
        check()
        if entry['metadata']['kind'] == 'link':
            os.symlink(os.fsdecode(bytes.fromhex(entry['target'])), leaf, dir_fd=parent)
            fd = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | 0x00200000, dir_fd=parent)
        else:
            fd = os.open(leaf, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        try:
            from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
            TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
            check(); os.fsync(parent)
            created = _rp_restored_entry(root / name, fd, parent, leaf)
            check()
            _pg_require(created['identity'] == _rp_identity(os.fstat(fd)), 'retired creation readback not held fd')
            witness = None
            if policy is not None and name in policy['members']:
                witness = {'relative': name, 'transaction_root': policy['transaction_root'], 'restore_root': str(root), 'created': created}
            note('owned', name, entry=created, witness=witness)
            _pg_require(created['identity'] == _rp_identity(os.fstat(fd)), 'retired owned callback changed created fd')
            effective = _rp_effective(entry, name, witness, policy, _rp_identity(os.fstat(fd)), root)
            if witnesses is not None and witness is not None:
                witnesses[name] = witness
            if entry['metadata']['kind'] == 'file':
                stream = tf.extractfile(member)
                offset = 0
                while body := stream.read(1024 * 1024):
                    note('intent', name, operation='write', end=offset + len(body))
                    written = 0
                    while written < len(body):
                        check(); count = os.write(fd, body[written:])
                        _pg_require(count > 0, 'retired restore short write')
                        written += count
                    offset += written
                    check(); os.fsync(fd)
                    note('written', name, end=offset)
            note('intent', name, operation='metadata')
            _rp_set_metadata(root / name, effective['metadata'], fd=fd, parent_fd=parent, leaf=leaf,
                             checkpoint=check, preserve_creation=witness is not None)
            TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
            sealed = _rp_restored_entry(root / name, fd, parent, leaf)
            note('sealed', name, entry=sealed)
            check(); TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
            _pg_require(sealed['identity'] == _rp_identity(os.fstat(fd)), 'retired sealed fd changed after callback')
            return sealed['identity']
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _rp_content(entry):
    return {k: v for k, v in entry.items() if k not in ('identity', 'children')}


def _rp_restore_check(archive, inventory, target, *, full=False, checkpoint=None, progress=None, policy=None, root_creation=None):
    """全骨架＋link圖同存；creation與每次parent重開都沿原owned能力。"""
    import tarfile
    check = checkpoint or (lambda: None)
    note = progress or (lambda *a, **k: None)
    # 先封原交易parent，解碼或任何可插入回呼不能把替代parent變成初始基準。
    parent = _rp_open_directory(target.parent, '')
    try:
        parent_identity = _rp_identity(os.fstat(parent))
    finally:
        os.close(parent)
    decoded = _rp_decode(archive, inventory, checkpoint=check)
    witnesses = {}; directory_owned = {}; root_witness = None
    directories = sorted((n for n, e in inventory.items() if n and e['metadata']['kind'] == 'dir'),
                         key=lambda n: (len(Path(n).parts), os.fsencode(n)))
    for name in ['', *directories]:
        parent, leaf = _rp_restore_parent(target, name, directory_owned, parent_identity=parent_identity)
        fd = None
        def creation_check():
            _rp_restore_boundary(target, name, directory_owned, parent, parent_identity, check, fd)
        try:
            creation_check(); note('intent', name, operation='mkdir'); creation_check()
            os.mkdir(leaf, 0o700, dir_fd=parent)
            # mkdir→open之間只有可信原生primitive；任何snapshot/fsync/回呼前先持child fd。
            fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            try:
                from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
                TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
                creation_check(); os.fsync(parent)
                born = _rp_identity(os.fstat(fd))
                birth = {'relative':name,'identity':born,'parent':_rp_identity(os.fstat(parent)),'leaf':leaf}
                durable_birth = note('created', name, **{k:v for k,v in birth.items() if k != 'relative'})
                creation_check()
                _pg_require(born == _rp_identity(os.fstat(fd)), 'retired directory creation callback changed fd')
                context = None
                if name == '' and root_creation is not None:
                    _pg_require(progress is not None and durable_birth == birth,'retired root profile requires durable native birth')
                    root_witness = {'policy':root_creation,'birth':birth}
                    context = _rp_root_context(target,fd,root_witness)
                    if root_creation['kind'] == 'restore-root-macl-initialization-v1':
                        initial = _rp_initialize_root(target, fd, parent, leaf, birth, root_creation,
                            lambda action, record: note(action, name, record=record))
                        root_witness['native_initialization'] = initial
                created = _rp_restored_entry(target / name, fd, parent, leaf, **({'root_context':context} if context else {}))
                if context is not None:
                    _pg_require(created['metadata']['xattrs'] == root_creation['xattrs_hex'],'retired root native creation bytes differ')
                    root_witness['created'] = created
                creation_check()
                _pg_require(created['identity'] == _rp_identity(os.fstat(fd)), 'retired directory snapshot not created fd')
                note('owned', name, entry=created, **({'root_witness':root_witness} if context else {}))
                creation_check()
                _pg_require(created['identity'] == _rp_identity(os.fstat(fd)), 'retired directory owned callback changed fd')
                directory_owned[name] = {'created': created, 'present': True}
            finally:
                os.close(fd)
        finally:
            os.close(parent)
    witnessed = {n: set() for n, e in inventory.items() if e['metadata']['kind'] == 'dir'}
    with _rp_reader(archive) as stream, tarfile.open(fileobj=stream, mode='r:') as tf:
        for kind in ('link', 'file'):
            for name in sorted((n for n, e in inventory.items() if e['metadata']['kind'] == kind), key=os.fsencode):
                check()
                owned = _rp_restore_leaf(tf, decoded[name], target, name, inventory[name], checkpoint=check,
                        progress=note, policy=policy, witnesses=witnesses,
                        directory_owned=directory_owned, parent_identity=parent_identity)
                parent_fd, leaf = _rp_restore_parent(target, name, directory_owned, parent_identity=parent_identity)
                fd = None; present = True
                def operand_check():
                    _rp_restore_boundary(target, name, directory_owned, parent_fd, parent_identity, check,
                                         fd if present else None)
                try:
                    operand_check()
                    flags = os.O_RDONLY | os.O_NONBLOCK | (0x00200000 if kind == 'link' else os.O_NOFOLLOW)
                    fd = os.open(leaf, flags, dir_fd=parent_fd)
                    try:
                        operand_check()
                        _pg_require(_rp_identity(os.fstat(fd)) == owned, 'retired leaf actual restore mismatch: reopened fd not owned')
                        observed = _rp_restored_entry(target / name, fd, parent_fd, leaf)
                        operand_check()
                        effective = _rp_effective(inventory[name], name, witnesses.get(name), policy, observed['identity'], target)
                        _pg_require(_rp_content(observed) == _rp_content(effective), 'retired leaf actual restore mismatch')
                        parent = str(Path(name).parent)
                        witnessed['' if parent == '.' else parent].add(os.fsencode(Path(name).name).hex())
                        if kind == 'file' and not full:
                            operand_check(); note('intent', name, operation='unlink'); operand_check()
                            _pg_require(_rp_fd_content(fd, target / name) == _rp_content(_rp_effective(inventory[name], name,
                                    witnesses.get(name), policy, _rp_identity(os.fstat(fd)), target)),
                                        'retired restored leaf changed before recycle')
                            operand_check()
                            os.unlink(leaf, dir_fd=parent_fd); os.fsync(parent_fd); present = False
                            operand_check(); note('absent', name); operand_check()
                    finally:
                        os.close(fd)
                finally:
                    os.close(parent_fd)
        for name in directories:
            parent = str(Path(name).parent)
            witnessed['' if parent == '.' else parent].add(os.fsencode(Path(name).name).hex())
    for parent, names in witnessed.items():
        _pg_require(names == {x[0] for x in inventory[parent]['children']}, 'retired restore namespace edge omitted')
    graph = _rp_graph(target, inventory)
    for name in sorted(['', *directories], key=lambda n: len(Path(n).parts), reverse=True):
        parent_fd, leaf = _rp_restore_parent(target, name, directory_owned, parent_identity=parent_identity)
        try:
            fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
            try:
                def metadata_check():
                    _rp_restore_boundary(target, name, directory_owned, parent_fd, parent_identity, check, fd)
                metadata_check()
                before = directory_owned[name]['created']['identity']; now = _rp_identity(os.fstat(fd))
                _pg_require((before['device'], before['inode'], stat.S_IFMT(before['mode'])) ==
                            (now['device'], now['inode'], stat.S_IFMT(now['mode'])), 'retired metadata directory not owned')
                note('intent', name, operation='metadata'); metadata_check()
                context = _rp_root_context(target,fd,root_witness) if name == '' and root_witness else None
                _rp_set_metadata(target / name, inventory[name]['metadata'], fd=fd, parent_fd=parent_fd,
                                 leaf=leaf, checkpoint=metadata_check, **({'root_context':context} if context else {}))
                metadata_check()
                sealed = _rp_restored_entry(target / name, fd, parent_fd, leaf, **({'root_context':context} if context else {}))
                metadata_check(); note('sealed', name, entry=sealed); metadata_check()
                _pg_require(sealed['identity'] == _rp_identity(os.fstat(fd)), 'retired directory sealed callback changed fd')
            finally:
                os.close(fd)
        finally:
            os.close(parent_fd)
    _pg_require(_rp_graph(target, inventory) == graph, 'retired final permission link graph changed')
    if full:
        parent,leaf = _rp_restore_parent(target,'',directory_owned,parent_identity=parent_identity)
        try:
            fd = os.open(leaf,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
            try:
                context = _rp_root_context(target,fd,root_witness) if root_witness else None
                actual = _rp_inventory(target,root_context=context)
                expected = {n:_rp_effective(e,n,witnesses.get(n),policy,actual[n]['identity'],target) for n,e in inventory.items()}
                expected[''] = _rp_root_effective(expected[''],root_witness)
                _pg_require({n:_rp_content(e) for n,e in actual.items()} == {n:_rp_content(e) for n,e in expected.items()},
                            'retired full fixture tree mismatch')
                _rp_restore_boundary(target,'',directory_owned,parent,parent_identity,check,fd)
            finally:os.close(fd)
        finally:os.close(parent)
    proof = {'graph': graph, 'verified_leaves': sum(e['metadata']['kind'] != 'dir' for e in inventory.values()),
             'namespace_sha256': _canonical_json_sha256(_rp_witnessed_to_json(witnessed)), 'full_tree': full, 'creation_witnesses': witnesses}
    if root_witness is not None:proof['root_creation_witness'] = root_witness
    return proof


def _rp_witnessed_to_json(witnessed):
    return {n: sorted(v) for n, v in witnessed.items()}


def _rp_restore_lists(inventory):
    directories = ['', *sorted((n for n,e in inventory.items() if n and e['metadata']['kind'] == 'dir'),
                               key=lambda n: (len(Path(n).parts), os.fsencode(n))) ]
    links = sorted((n for n,e in inventory.items() if e['metadata']['kind'] == 'link'), key=os.fsencode)
    files = sorted((n for n,e in inventory.items() if e['metadata']['kind'] == 'file'), key=os.fsencode)
    metadata = sorted(directories, key=lambda n: (-len(Path(n).parts), os.fsencode(n)))
    return directories, links, files, metadata


def _rp_postorder(entries):
    """只有 capsule／durable ownership 的名稱順序，沒有第二個 filesystem 刪除 walker。"""
    children = {n: [] for n,e in entries.items() if e['metadata']['kind'] == 'dir'}
    for name in entries:
        if name:
            parent = str(Path(name).parent); parent = '' if parent == '.' else parent
            _pg_require(parent in children, 'retired sealed order parent missing')
            children[parent].append(name)
    order = []
    def visit(name):
        for child in sorted(children.get(name, ()), key=lambda n: os.fsencode(Path(n).name)):
            visit(child)
        order.append(name)
    if entries:
        visit('')
    return order


def _rp_directory_pins(verification):
    import base64, struct
    body = base64.b64decode(verification.get('directory_pins', ''), validate=True)
    _pg_require(len(body) % 24 == 0, 'retired directory ownership encoding invalid')
    return [list(row) for row in struct.iter_unpack('<QQQ', body)]


def _rp_set_directory_pins(verification, rows):
    import base64, struct
    verification['directory_pins'] = base64.b64encode(b''.join(struct.pack('<QQQ', *row) for row in rows)).decode('ascii')


def _rp_verification_members(receipt, inventory, *, apply_cleanup=True):
    """只投影仍需恢復的身分；已驗回並回收的 regular 用完成前綴表示。"""
    v = receipt['verification']; directories, links, files, metadata = _rp_restore_lists(inventory)
    pins = _rp_directory_pins(v)
    _pg_require(len(pins) <= len(directories) and len(v.get('links', [])) <= len(links)
                and 0 <= v.get('regular_done', 0) <= len(files), 'retired restore progress outside source namespace')
    members = {}
    for name, (inode, created_ctime, sealed_ctime) in zip(directories, pins):
        before = dict(v.get('root_directory_metadata', v.get('directory_metadata')) if name == '' else v['directory_metadata']); before['mtime_ns'] = 0
        identity = {'device': v['device'], 'inode': inode, 'ctime_ns': created_ctime,
                    'mode': stat.S_IFDIR | before['mode'], 'size': 0, 'nlink': 2}
        record = {'created': {'metadata': before, 'identity': identity, 'size': 0}, 'present': True}
        if sealed_ctime:
            expected = _rp_root_effective(inventory[name],v.get('root_creation_witness')) if name == '' else inventory[name]
            record['sealed'] = {'metadata': expected['metadata'], 'identity': {**identity, 'ctime_ns': sealed_ctime}, 'size': 0}
        members[name] = record
    for name, record in zip(links, v.get('links', [])):
        members[name] = {**record, 'present': True}
    current = v.get('current')
    if current:
        _pg_require(current['name'] == files[v['regular_done']], 'retired current leaf not next regular member')
        members[current['name']] = {**current, 'present': not current.get('absent', False)}
    if apply_cleanup:
        state = receipt.get('verification_cleanup', {})
        live = {n:r['created'] for n,r in members.items() if r['present']}
        order = _rp_postorder(live)
        count = state.get('removed_count', 0)
        _pg_require(type(count) is int and 0 <= count <= len(order), 'retired scratch prefix invalid')
        if count or state.get('order_digest'):
            _pg_require(state.get('order_digest') == _json_digest(order), 'retired scratch prefix order changed')
        for name in order[:count]:
            members[name]['present'] = False
    return members


def _rp_restore_progress(receipt, request, root, checkpoint, *, inventory):
    """存活 dirs/link 身分＋單一 regular＋完成前綴，避免全 inventory 每葉重寫。"""
    v = receipt.setdefault('verification', {'directory_pins': '', 'links': [], 'regular_done': 0, 'current': None, 'intent': None})
    directories, links, files, metadata = _rp_restore_lists(inventory)
    rows = _rp_directory_pins(v)
    directory_index = {n:i for i,n in enumerate(directories)}
    def record(name):
        if inventory[name]['metadata']['kind'] == 'link':
            return v['links'][links.index(name)]
        return v['current']
    def note(action, name, **facts):
        checkpoint()
        if action == 'created':
            _pg_require(v['intent'] and v['intent']['relative'] == name and v['intent']['operation'] == 'mkdir'
                        and name == directories[len(rows)] and v.get('pending_directory') is None,
                        'retired directory birth outside original intent')
            v['pending_directory'] = {'relative': name, **facts}
        elif action in ('native-init-intent', 'native-init-complete'):
            pending = v.get('pending_directory')
            initialization = facts['record']
            original_birth = {k: value for k, value in (pending or {}).items() if k != 'native_initialization'}
            _pg_require(name == '' and pending and initialization['birth'] == original_birth
                        and initialization['profile']['kind'] == 'restore-root-macl-initialization-v1'
                        and initialization['profile']['restore_root'] == str(root),
                        'retired native initialization outside original birth')
            previous = pending.get('native_initialization')
            if action == 'native-init-intent':
                _pg_require(initialization['state'] == 'INTENT' and (previous is None or previous == initialization),
                            'retired native initialization intent drift')
            else:
                _pg_require(previous and previous['state'] == 'INTENT' and initialization['state'] == 'COMPLETE'
                            and all(initialization[k] == previous[k] for k in ('kind','birth','profile')),
                            'retired native initialization completion drift')
            pending['native_initialization'] = initialization
        elif action == 'intent':
            v['intent'] = {'relative': name, **facts}
            if facts['operation'] == 'write':
                record(name)['max_extent'] = facts['end']
            if facts['operation'] == 'metadata' and inventory[name]['metadata']['kind'] != 'dir':
                record(name)['metadata_started'] = True
        elif action == 'owned':
            entry = facts['entry']; kind = entry['metadata']['kind']
            _pg_require(v['intent'] and v['intent']['relative'] == name, 'retired restore ownership intent missing')
            if kind == 'dir':
                _pg_require(name == directories[len(rows)], 'retired directory creation not next sealed member')
                pending = v.get('pending_directory')
                initial = pending.get('native_initialization') if pending else None
                expected = initial['after'] if initial and initial['state'] == 'COMPLETE' else (pending or {}).get('identity')
                if initial is not None:
                    _pg_require(name == '' and initial['state'] == 'COMPLETE'
                                and facts.get('root_witness', {}).get('native_initialization') == initial,
                                'retired native initialization owned witness mismatch')
                _pg_require(pending and pending['relative'] == name and expected == entry['identity'],
                            'retired directory metadata lacks original birth')
                common = {k:value for k,value in entry['metadata'].items() if k != 'mtime_ns'}
                if not name:
                    v['root_directory_metadata'] = common; v['device'] = entry['identity']['device']
                    if facts.get('root_witness') is not None:v['root_creation_witness'] = facts['root_witness']
                elif 'directory_metadata' in v:
                    _pg_require(common == v['directory_metadata'], 'retired inherited directory metadata not uniform')
                else:
                    v['directory_metadata'] = common
                rows.append([entry['identity']['inode'], entry['identity']['ctime_ns'], 0])
                _rp_set_directory_pins(v, rows)
                v.pop('pending_directory')
            elif kind == 'link':
                _pg_require(name == links[len(v['links'])], 'retired link creation not next sealed member')
                v['links'].append({'created': entry})
            else:
                _pg_require(v['current'] is None and name == files[v['regular_done']], 'retired regular creation prefix drift')
                v['current'] = {'name': name, 'created': entry, 'max_extent': 0}
                if facts.get('witness') is not None:
                    observations = v.setdefault('metadata_witnesses', [])
                    v['current']['metadata_witness_index'] = len(observations)
                    observations.append({'attempt': len(receipt.get('verification_history', [])),
                        'witness': facts['witness'], 'source_metadata_digest': _json_digest(inventory[name]['metadata']),
                        'source_provenance_absent': True, 'sealed': None})
            v['intent'] = None
        elif action == 'written':
            record(name)['written_extent'] = facts['end']; v['intent'] = None
        elif action == 'sealed':
            entry = facts['entry']
            if entry['metadata']['kind'] == 'dir':
                rows[directory_index[name]][2] = entry['identity']['ctime_ns']; _rp_set_directory_pins(v, rows)
            else:
                record(name)['sealed'] = entry
                if 'metadata_witness_index' in record(name):
                    v['metadata_witnesses'][record(name)['metadata_witness_index']]['sealed'] = entry
            v['intent'] = None
        elif action == 'absent':
            _pg_require(not os.path.lexists(root / name) and v['intent']
                        and v['intent']['relative'] == name and v['intent']['operation'] == 'unlink'
                        and v['current']['name'] == name, 'retired restore recycle readback drift')
            v['regular_done'] += 1; v['current'] = None; v['intent'] = None
        else:
            raise PromotionError('retired restore side effect outside original receipt')
        _pg_save(request, receipt)
        checkpoint()
        if action == 'created':return v['pending_directory']
    return note


def _rp_restore_parent(root, name, members, *, parent_identity=None):
    """沿每個已持久化的 parent inode 開啟；未知 symlink prefix 不被解析。"""
    _pg_require(not name or (not Path(name).is_absolute() and Path(name).parts
                and all(p not in ('.', '..') for p in Path(name).parts)), 'retired unsafe restore operand')
    parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if parent_identity is not None:
            value = os.fstat(parent)
            _pg_require((value.st_dev, value.st_ino) == (parent_identity['device'], parent_identity['inode']),
                        'retired restore transaction parent drift')
        if not name:
            return parent, root.name
        segments = [root.name, *Path(name).parts[:-1]]
        relative = ''
        for index, segment in enumerate(segments):
            if index: relative = str(Path(relative) / segment) if relative else segment
            _pg_require(relative in members and members[relative]['present'], 'retired restore parent not owned')
            child = os.open(segment, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            value = os.fstat(child); identity = members[relative]['created']['identity']
            if (value.st_dev, value.st_ino) != (identity['device'], identity['inode']):
                os.close(child); raise PromotionError('retired partial restore parent inode drift')
            from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
            try:
                TrustedSandboxDirectoryAuthority._sealed_name(parent, segment, child)
            except BaseException:
                os.close(child); raise
            os.close(parent); parent = child
        return parent, Path(name).name
    except BaseException:
        os.close(parent); raise


def _rp_restore_boundary(root, name, members, parent, parent_identity, checkpoint, fd=None):
    """沿原owned parent記錄重核回呼邊界；沒有掃描或從path授新權。"""
    checkpoint()
    verified, leaf = _rp_restore_parent(root, name, members, parent_identity=parent_identity)
    try:
        a, b = os.fstat(parent), os.fstat(verified)
        _pg_require((a.st_dev, a.st_ino) == (b.st_dev, b.st_ino), 'retired held restore parent drift')
        if fd is not None:
            from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
            TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
    finally:
        os.close(verified)


def _rp_verification_root_context(root, fd, verification, root_creation):
    witness = verification.get('root_creation_witness')
    _pg_require((witness is None and root_creation is None)
                or (witness is not None and witness['policy'] == root_creation),
                'retired root creation profile changed during recovery')
    return None if witness is None else _rp_root_context(root,fd,witness)


def _rp_resolve_directory_birth(root, inventory, receipt, request, checkpoint, *, persist, root_creation):
    """只從已持久化birth開同inode；不從事後掃描補授所有權。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    v=receipt['verification']; birth=v.get('pending_directory')
    if birth is None:return
    name=birth['relative'];members=_rp_verification_members(receipt,inventory)
    _pg_require(v.get('intent') == {'relative':name,'operation':'mkdir'}
                and inventory[name]['metadata']['kind']=='dir', 'retired pending birth intent drift')
    checkpoint();parent,leaf=_rp_restore_parent(root,name,members)
    try:
        value=os.fstat(parent)
        _pg_require(leaf==birth['leaf'] and (value.st_dev,value.st_ino)
                    == (birth['parent']['device'],birth['parent']['inode']), 'retired pending birth parent drift')
        fd=os.open(leaf,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent)
        try:
            TrustedSandboxDirectoryAuthority._sealed_name(parent,leaf,fd)
            initial = birth.get('native_initialization')
            original_birth = {k: value for k, value in birth.items() if k != 'native_initialization'}
            expected = initial['after'] if initial and initial['state'] == 'COMPLETE' else birth['identity']
            _pg_require(_rp_identity(os.fstat(fd)) == expected and not os.listdir(fd),
                        'retired pending birth identity/namespace drift')
            witness={'birth':original_birth,'policy':root_creation} if not name and root_creation else None
            context=None if witness is None else _rp_root_context(root,fd,witness)
            if not name and root_creation and root_creation['kind'] == 'restore-root-macl-initialization-v1':
                if initial is None or initial['state'] == 'INTENT':
                    if not persist:
                        _pg_require(not members and root_creation['restore_root'] == str(root)
                                    and root_creation['transaction_root'] == str(root.parent)
                                    and (initial is None or initial == {
                                        'kind': 'first-fd-attrs-v1', 'birth': original_birth,
                                        'profile': root_creation, 'state': 'INTENT'}),
                                    'retired pending initialization read-only authority drift')
                        checkpoint()
                        TrustedSandboxDirectoryAuthority._sealed_name(parent,leaf,fd)
                        _pg_require(_rp_identity(os.fstat(fd)) == birth['identity'] and not os.listdir(fd),
                                    'retired pending initialization read-only boundary drift')
                        return False
                    note = _rp_restore_progress(receipt,request,root,checkpoint,inventory=inventory)
                    initial = _rp_initialize_root(root,fd,parent,leaf,original_birth,root_creation,
                        lambda action, record: note(action,name,record=record))
                entry = _rp_recover_initialized_root(root,fd,parent,leaf,original_birth,root_creation,initial)
                witness['native_initialization'] = initial
            else:
                _pg_require(initial is None, 'retired native initialization profile missing')
                entry=_rp_restored_entry(root/name,fd,parent,leaf,**({'root_context':context} if context else {}))
            if witness is not None:
                _pg_require(entry['metadata']['xattrs']==root_creation['xattrs_hex'],
                            'retired pending creation profile bytes drift')
                witness['created']=entry
            common={k:value for k,value in entry['metadata'].items() if k!='mtime_ns'}
            if not name:
                v['root_directory_metadata']=common;v['device']=entry['identity']['device']
                if witness is not None:v['root_creation_witness']=witness
            elif 'directory_metadata' in v:
                _pg_require(v['directory_metadata']==common,'retired pending inherited metadata drift')
            else:v['directory_metadata']=common
            rows=_rp_directory_pins(v);directories,_,_,_=_rp_restore_lists(inventory)
            _pg_require(name==directories[len(rows)],'retired pending directory not next member')
            rows.append([entry['identity']['inode'],entry['identity']['ctime_ns'],0]);_rp_set_directory_pins(v,rows)
            v.pop('pending_directory');v['intent']=None
            TrustedSandboxDirectoryAuthority._sealed_name(parent,leaf,fd)
            checkpoint()
            if persist:_pg_save(request,receipt)
        finally:os.close(fd)
    finally:os.close(parent)


def _rp_partial_restore_inventory(root, inventory, archive, receipt, request, checkpoint, *, persist=True, spent=None, policy=None, root_creation=None):
    """按已記錄的存活身分和完成前綴驗殘樹，不掃描後重授刪除權。"""
    import tarfile
    verification = receipt['verification']
    resolved = _rp_resolve_directory_birth(root,inventory,receipt,request,checkpoint,persist=persist,root_creation=root_creation)
    if resolved is False:
        # 唯讀准入不初始化、不抵扣 pending 根；完整 reserve 通過後才由原 writer 接續。
        _pg_require(not persist, 'retired unresolved birth requires read-only admission')
        return {}
    cleanup = receipt.setdefault('verification_cleanup', {'removed_count': 0, 'remove_intent': None})
    base = _rp_verification_members(receipt, inventory, apply_cleanup=False)
    order = _rp_postorder({n:r['created'] for n,r in base.items() if r['present']})
    if cleanup.get('order_digest'):
        _pg_require(cleanup['order_digest'] == _json_digest(order), 'retired scratch removal order changed')
    members = _rp_verification_members(receipt, inventory)
    current = verification.get('current'); intent = verification.get('intent') or {}
    pending = cleanup.get('remove_intent')
    if pending is None and intent.get('operation') == 'unlink': pending = intent['relative']
    if os.path.lexists(root):
        _pg_require('' in members, 'retired unverified creation requires sealed birth/profile or explicit custody')
        identity = members['']['created']['identity']; actual = root.lstat()
        _pg_require(stat.S_ISDIR(actual.st_mode) and (actual.st_dev, actual.st_ino) ==
                    (identity['device'], identity['inode']), 'retired partial restore foreign root')
    elif pending != '' and any(r['present'] for r in members.values()):
        raise PromotionError('retired partial restore unexplained root absence')
    if pending is not None:
        _pg_require(pending in members and members[pending]['present'], 'retired pending restore operand not owned')
        absent = False
        if pending == '' and not os.path.lexists(root):
            absent = True
        else:
            parent, leaf = _rp_restore_parent(root, pending, members)
            try:
                try: actual = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError: absent = True
                else:
                    own = members[pending]['created']['identity']
                    _pg_require((actual.st_dev, actual.st_ino) == (own['device'], own['inode']),
                                'retired pending restore foreign inode')
            finally: os.close(parent)
        if absent:
            if cleanup.get('remove_intent') is not None:
                count = cleanup['removed_count']
                _pg_require(count < len(order) and order[count] == pending, 'retired missing scratch member outside prefix')
                cleanup['removed_count'] += 1; cleanup['remove_intent'] = None
            else:
                _pg_require(current and current['name'] == pending and current.get('sealed'),
                            'retired restore leaf missing without recycle proof')
                current['absent'] = True; verification['intent'] = None
            checkpoint()
            if persist:
                _pg_save(request, receipt)
            members = _rp_verification_members(receipt, inventory)
    present = {n:r for n,r in members.items() if r['present']}
    if not present:
        _pg_require(not os.path.lexists(root), 'retired foreign verification root reappeared')
        return {}
    _pg_require('' in present, 'retired verification ownership prefix missing root')
    decoded = _rp_decode(archive, inventory, checkpoint=checkpoint)
    result = {}; removed = set(order[:cleanup['removed_count']])
    children_by_parent = {}
    for name in present:
        if name:
            parent_name = str(Path(name).parent)
            parent_name = parent_name if parent_name != '.' else ''
            children_by_parent.setdefault(parent_name, {})[os.fsencode(Path(name).name).hex()] = name
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    with _rp_reader(archive) as source, tarfile.open(fileobj=source, mode='r:') as tf:
        for name in sorted(present, key=lambda n: (len(Path(n).parts), os.fsencode(n))):
            checkpoint(); record = present[name]; created = record['created']; expected = inventory[name]
            parent, leaf = _rp_restore_parent(root, name, members)
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            if created['metadata']['kind'] == 'link': flags = os.O_RDONLY | os.O_NONBLOCK | 0x00200000
            try:
                fd = os.open(leaf, flags, dir_fd=parent)
                try:
                    value = os.fstat(fd); identity = created['identity']
                    TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
                    _pg_require((value.st_dev, value.st_ino, stat.S_IFMT(value.st_mode)) ==
                                (identity['device'], identity['inode'], stat.S_IFMT(identity['mode'])),
                                'retired partial restore foreign inode')
                    context = _rp_verification_root_context(root,fd,verification,root_creation) if not name else None
                    observed = _rp_restored_entry(root/name,fd,parent,leaf,**({'root_context':context} if context else {}))
                    if not name:expected=_rp_root_effective(expected,verification.get('root_creation_witness'))
                    if created['metadata']['kind'] == 'dir':
                        children = children_by_parent.get(name, {})
                        _pg_require({os.fsencode(n).hex() for n in os.listdir(fd)} == set(children),
                                    'retired partial restore foreign namespace')
                        observed['children'] = [[child, present[n]['created']['identity']['device'],
                                                 present[n]['created']['identity']['inode']] for child,n in sorted(children.items())]
                    elif created['metadata']['kind'] == 'link':
                        _pg_require(observed['target'] == expected['target'], 'retired partial link text changed')
                    else:
                        _pg_require(value.st_nlink == 1 and 0 <= value.st_size <= record.get('max_extent', 0)
                                    and value.st_size <= expected['size'], 'retired partial file extent unexplained')
                        stream = tf.extractfile(decoded[name]); os.lseek(fd, 0, os.SEEK_SET); remaining = value.st_size
                        while remaining:
                            checkpoint(); count = min(remaining, 1024 * 1024)
                            actual = os.read(fd, count); wanted = stream.read(count)
                            _pg_require(actual and actual == wanted, 'retired partial file bytes do not match owned capsule')
                            remaining -= len(actual)
                    sealed = record.get('sealed'); metadata = observed['metadata']
                    if sealed and created['metadata']['kind'] != 'dir':
                        if policy is not None and name in policy['members']:
                            index = record.get('metadata_witness_index')
                            observations = verification.get('metadata_witnesses', [])
                            _pg_require(type(index) is int and 0 <= index < len(observations), 'retired sealed creation audit missing')
                            witness = observations[index]['witness']
                            _pg_require(witness['created'] == created and observations[index]['sealed'] == sealed,
                                        'retired sealed creation audit borrowed/changed')
                            effective = _rp_effective(expected, name, witness, policy, _rp_identity(value), root)
                            _pg_require(_rp_content(sealed) == _rp_content(effective), 'retired sealed policy expectation drift')
                        _pg_require(_rp_identity(value) == sealed['identity'] and _rp_content(observed) == _rp_content(sealed),
                                    'retired sealed restore member drift')
                    elif sealed:
                        _pg_require(all(metadata[k] == sealed['metadata'][k] for k in metadata if k != 'mtime_ns'),
                                    'retired sealed restore directory metadata drift')
                        removed_child = any(n and (str(Path(n).parent) if str(Path(n).parent) != '.' else '') == name for n in removed)
                        if not removed_child:
                            _pg_require(value.st_ctime_ns == sealed['identity']['ctime_ns']
                                        and metadata['mtime_ns'] == sealed['metadata']['mtime_ns'],
                                        'retired sealed restore directory time drift')
                    else:
                        old = created['metadata']; desired = expected['metadata']
                        _pg_require(all(metadata[k] in (old[k],desired[k]) for k in ('kind','uid','gid','mode','flags')),
                                    'retired partial metadata drift')
                        _pg_require(all(k in old['xattrs'] or k in desired['xattrs'] for k in metadata['xattrs'])
                                    and all(v in (old['xattrs'].get(k),desired['xattrs'].get(k))
                                            for k,v in metadata['xattrs'].items()), 'retired partial xattr drift')
                    TrustedSandboxDirectoryAuthority._sealed_name(parent, leaf, fd)
                    result[name] = observed
                    if spent is not None:
                        spent['allocated_bytes'] += value.st_blocks * 512
                        if created['metadata']['kind'] != 'dir':
                            spent['logical_bytes'] += value.st_size
                            spent['files'] += 1
                finally: os.close(fd)
            finally: os.close(parent)
    return result


def _rp_recover_verification(root, inventory, archive, receipt, request, checkpoint, *, policy=None, root_creation=None):
    if 'verification' not in receipt:
        _pg_require(not os.path.lexists(root), 'retired foreign verification tree without ownership')
        return
    residual = _rp_partial_restore_inventory(root, inventory, archive, receipt, request, checkpoint, policy=policy,root_creation=root_creation)
    if residual: _rp_cleanup_scratch(root, residual, receipt, request, checkpoint, source_inventory=inventory)
    _pg_require(not os.path.lexists(root), 'retired verification cleanup incomplete')
    verification = receipt.pop('verification'); cleanup = receipt.pop('verification_cleanup', {})
    summary = {'ownership_digest': _json_digest(verification), 'cleanup_digest': _json_digest(cleanup),
               'directories': len(_rp_directory_pins(verification)), 'links': len(verification.get('links', [])),
               'regular_verified': verification.get('regular_done', 0), 'cleanup_completed': cleanup.get('removed_count', 0),
               'metadata_witnesses': verification.get('metadata_witnesses', [])}
    if 'root_creation_witness' in verification:summary['root_creation_witness']=verification['root_creation_witness']
    receipt.setdefault('verification_history', []).append(summary)
    checkpoint(); _pg_save(request, receipt)


def _rp_qualify(binding, root, observed_head=None):
    """原 owner 原格式終態＋重入讀集分驗；未知種類一律保留原位。"""
    result = []
    historical = _pg_activation().retired_historical_coverage(binding, observed_head)
    if historical is not None:
        result.append(historical)
    _pg_require(binding.get('dependencies') or historical is not None, 'retired producer/dependency evidence missing')
    stamps = binding.setdefault('_checked_dependencies', {})
    for dependency in binding['dependencies']:
        for key in ('receipt', 'prepared_manifest'):
            descriptor = dependency.get(key)
            if descriptor:
                operand = Path(descriptor['path']); stamp = _pg_activation()._retired_file_stamp(operand)
                _pg_require(file_sha256(operand) == descriptor['sha256']
                            and _pg_activation()._retired_file_stamp(operand) == stamp, 'retired dependency evidence changed while reading')
                stamps[str(operand)] = stamp
        p = Path(dependency['receipt']['path'])
        _pg_require(file_sha256(p) == dependency['receipt']['sha256'], 'retired dependency receipt drift')
        receipt = _read_json(p)
        request = dependency['request']
        if 'state' in receipt:
            _pg_require(dependency.get('role') == 'source-only' and request.get('source_repo') == str(root),
                        'retired actor/backup/helper/UNKNOWN dependency')
            payload = dict(request)
            for key in ('source_repo', 'actor_root', 'manifest_path', 'private_stage_root', 'transaction_root',
                        'queue_root', 'publisher_state_root', 'log_root', 'target_python_executable',
                        'target_uv_executable', 'capacity_receipt_path'):
                if payload.get(key) is not None:
                    payload[key] = Path(payload[key])
            payload['preserved_run_ids'] = tuple(payload.get('preserved_run_ids', ()))
            original = PromotionRequest(**payload)
            _validate_request_shape(original)
            _assert_receipt_matches(original, receipt, receipt.get('plan_digest'))
            _pg_require(receipt.get('schema_version') == SCHEMA_VERSION
                        and receipt.get('regression_id') == REGRESSION_ID
                        and SHA256_PATTERN.fullmatch(receipt.get('plan_digest', ''))
                        and receipt.get('target_actor_sha') == original.source_sha
                        and p == receipt_path(original), 'retired original producer identity incomplete')
            for target, backup in _rollback_targets(original).values():
                for operand in (target, backup):
                    _pg_require(operand != root and root not in operand.parents and operand not in root.parents,
                                'retired source role overlaps live recovery operand')
            _pg_require(receipt['state'] in ('COMMITTED', 'ROLLED_BACK'), 'retired dependency unclosed')
            _pg_require(receipt.get('rollback_status') not in ('ROLLBACK_FAILED', 'ROLLBACK_IN_PROGRESS'),
                        'retired rollback still active')
            if receipt['state'] == 'COMMITTED':
                _pg_require(receipt.get('rollback_bundle_finalized') is True and receipt.get('finalize'),
                            'retired committed cleanup not complete')
                _pg_require(receipt['finalize'].get('transaction') == _finalize_directory_identity(original.transaction_root)
                            and receipt['finalize'].get('bundle', {}).get('path') == str(rollback_bundle_path(original))
                            and not os.path.lexists(rollback_bundle_path(original)), 'retired cleanup release not verified')
            else:
                _pg_require(receipt.get('rollback_status') == 'ROLLBACK_COMPLETE', 'retired compensation not complete')
            record = receipt.get('rollback', {})
            _pg_require(record.get('originals_digest') == _json_digest(record.get('originals', {}))
                        and set(record.get('originals', {})) == {'actor', 'stage', 'manifest', 'barrier'},
                        'retired original producer record incomplete')
            for entry in record['originals'].values():
                path = Path(entry['path'])
                _pg_require(path != root and root not in path.parents and path not in root.parents,
                            'retired originals retain source dependency')
            _pg_require(all(record['originals'][name]['path'] == str(pair[0])
                            for name, pair in _rollback_targets(original).items()), 'retired producer original paths changed')
            if receipt['state'] == 'ROLLED_BACK':
                _pg_require(all(_rollback_fingerprint(pair[0], name) == record['originals'][name]['fingerprint']
                                for name, pair in _rollback_targets(original).items()),
                            'retired original compensation/readback drift')
        else:
            # CANCELLED 的 source_repo 仍是合法 cancel 的讀集，不能把它當作可退役 source。
            _pg_require(dependency.get('role') == 'prepared-never-installed'
                        and Path(request['source_repo']) != root, 'retired cancelled reentry still reads source')
            qrequest = _pg_quiesce_request_payload(request)
            _pg_require(p == _pg_receipt_path(qrequest), 'retired quiesce receipt path mismatch')
            prepared = dependency['prepared_manifest']
            _pg_require(file_sha256(Path(prepared['path'])) == prepared['sha256'], 'retired preparation manifest changed')
            prepared_manifest = runtime_manifest.load_manifest(Path(prepared['path']))
            _pg_require(prepared_manifest['actor_root'] == str(root), 'retired preparation root mismatch')
            _pg_require(receipt.get('status') == 'CANCELLED' and receipt.get('attempts') == []
                        and 'plan' not in receipt, 'retired quiesce-only terminal proof missing')
            q = receipt.get('quiesce', {}); authority = q.get('authority', {}); proof = q.get('proof', {})
            _pg_require(q.get('authority_digest') == _json_digest(authority)
                        and q.get('proof_digest') == _json_digest(proof) and proof.get('ex_released') is True,
                        'retired quiesce release proof invalid')
            _pg_require(authority.get('request') == request, 'retired quiesce request drift')
            previous = authority.get('files', {}).get('previous_authorities')
            state_scope = None
            if previous is not None:
                _pg_require(isinstance(previous, dict) and set(previous) == set(runtime_manifest.SERVICE_LABELS),
                            'retired previous authority service set mismatch')
                manifest_path = Path(binding.get('manifest_path', ''))
                _pg_require(manifest_path.is_absolute() and manifest_path.resolve(strict=True) == manifest_path
                            and SHA256_PATTERN.fullmatch(binding.get('manifest_digest', '')),
                            'retired canonical state manifest context missing')
                current = runtime_manifest.load_manifest(manifest_path, binding['manifest_digest'])
                state_scope = current['publisher_state_root']
                scope_root = Path(state_scope)
                _pg_require(scope_root.resolve(strict=True) == scope_root and scope_root != root
                            and root not in scope_root.parents, 'retired state scope is candidate resource')
            def no_reference(value, field=()):
                # 原 producer 的兩個具名 shared state scope 不代表 actor／回退資源。
                if (len(field) == 5 and field[:2] == ('files', 'previous_authorities')
                        and field[2] in runtime_manifest.SERVICE_LABELS
                        and field[3] in ('declared_receipt', 'process_roots')
                        and field[4] == 'publisher_state_root'):
                    return isinstance(value, str) and value == state_scope
                if isinstance(value, dict):
                    return all(no_reference(v, (*field, k)) for k, v in value.items())
                if isinstance(value, list):
                    return all(no_reference(v, (*field, index)) for index, v in enumerate(value))
                if isinstance(value, str) and value.startswith('/'):
                    operand = Path(value)
                    return operand != root and root not in operand.parents and operand not in root.parents
                return True
            _pg_require(no_reference(authority), 'retired quiesce recovery/helper retains candidate')
            _rp_cancelled_readback(receipt, qrequest, dependency.get('compensation_readback'))
        result.append({'receipt': dependency['receipt'], 'role': dependency['role'],
                       'compensation': 'ORIGINAL_TERMINAL', 'reentry': 'apply-refused; rollback/finalize-read-originals'})
    return result


def _rp_cancelled_readback(receipt, request, independent=None):
    """原 quiesce owner 語意：只有 exact print 的 3/113 是 ABSENT，不通用放寬。"""
    activation = _pg_activation(); labels = runtime_manifest.SERVICE_LABELS
    original = receipt['quiesce']['authority'].get('original_services', {})
    events = receipt.get('events', [])
    _pg_require(receipt.get('status') == 'CANCELLED' and receipt.get('errors') == []
                and set(original) == set(labels), 'retired original cancellation readback incomplete')
    actions = {'command', 'publisher-cohort-capture', 'publisher-cohort-terminal',
               'quiesce-acquire-ex', 'quiesce-process-boundary', 'quiesce-disable',
               'quiesce-bootout', 'quiesce-enable', 'quiesce-bootstrap'}
    for event in events:
        _pg_require(event.get('outcome') == 'READBACK' and event.get('action') in actions,
                    'retired unresolved compensation intent')
        code = event.get('returncode', 0)
        if event['action'] == 'command':
            _pg_require(event.get('child_terminal') is True and event.get('group_terminal') is True,
                        'retired original command still outstanding')
        if code == 0:
            continue
        argv = event.get('argv', [])
        domain = f'gui/{os.getuid()}'
        _pg_require(event['action'] == 'command' and len(argv) == 3
                    and argv[:2] == ['/bin/launchctl', 'print'] and code in (3, 113),
                    'retired unsuccessful original command')
        label = argv[2].removeprefix(domain + '/')
        _pg_require(label in labels and argv[2] == f'{domain}/{label}', 'retired ABSENT outside original service allowlist')
        observed = activation.observe_launchctl_service(label, request.launch_agents_dir / f'{label}.plist',
            domain=domain, runner=lambda command: subprocess.CompletedProcess(command, code, '', ''))
        _pg_require(observed['topology'] == 'ABSENT', 'retired command not original expected-ABSENT semantics')
    readback = {}
    for label in labels:
        baseline = original[label]
        _pg_require(baseline.get('label') == label and baseline.get('target') == f'gui/{os.getuid()}/{label}'
                    and baseline.get('topology') == 'LOADED', 'retired original service identity missing')
        for action, compensation in (('quiesce-disable', 'quiesce-enable'), ('quiesce-bootout', 'quiesce-bootstrap')):
            effects = [i for i, e in enumerate(events) if e['action'] == action and e.get('label') == label]
            if effects:
                candidates = [e for e in events[effects[-1]+1:] if e['action'] == compensation and e.get('label') == label]
                _pg_require(bool(candidates), 'retired compensation event missing')
                last = candidates[-1]
                if compensation == 'quiesce-enable':
                    disabled = last.get('disabled_after')
                    _pg_require(isinstance(disabled, list) and set(disabled) <= set(labels)
                                and label not in disabled, 'retired enable readback failed')
                else:
                    after = last.get('after', {})
                    _pg_require(after.get('label') == label and after.get('target') == baseline['target']
                                and after.get('topology') == 'LOADED'
                                and (after.get('identity') or {}).get('paths') == baseline['identity']['paths'],
                                'retired bootstrap readback failed')
                    readback[label] = after
        readback.setdefault(label, baseline)
    enables = [e for e in events if e['action'] == 'quiesce-enable']
    _pg_require(not enables or enables[-1].get('disabled_after') == [], 'retired final disabled readback incomplete')
    if independent is not None:
        _pg_require(set(independent) == set(labels) and all(activation._same_launchctl_root_identity(
                    readback[label], independent[label]) for label in labels), 'retired compensation final readback mismatch')
    return readback


def _rp_owned_spent(request, receipt, inventory, scratch, checkpoint, *, policy=None, root_creation=None, unowned_creation=False):
    """只抵扣本筆已封定 capsule／原 receipt／驗過的局部還原，未知暫檔不抵扣。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    spent = {'logical_bytes': 0, 'allocated_bytes': 0, 'files': 0, 'archive_bytes': 0, 'receipt_bytes': 0}
    with TrustedSandboxDirectoryAuthority(request.transaction_root) as authority:
        parent = _rp_expected_identity(request, receipt['transaction_identity'], request.transaction_root); current = os.fstat(authority.fd)
        _pg_require((current.st_dev, current.st_ino) == (parent['device'], parent['inode']),
                    'retired spent transaction identity drift')
        fd = authority.open_file(_pg_receipt_path(request).name, flags=os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            value = os.fstat(source.fileno())
            _pg_require(stat.S_ISREG(value.st_mode) and value.st_uid == os.getuid()
                        and value.st_nlink == 1 and stat.S_IMODE(value.st_mode) == 0o600
                        and json.loads(source.read()) == receipt, 'retired spent receipt ownership/readback mismatch')
            authority._sealed_name(authority.fd, _pg_receipt_path(request).name, source.fileno())
            _pg_require(_rp_identity(value) == _rp_identity(os.fstat(source.fileno())), 'retired spent receipt changed')
            spent.update(logical_bytes=value.st_size, receipt_bytes=value.st_size,
                         allocated_bytes=value.st_blocks * 512, files=1)
    location, _ = _rp_capsule_guard(request, receipt)
    if location is not None:
        with _rp_owned_capsule(request, receipt, checkpoint=checkpoint) as source:
            value = os.fstat(source.fileno())
            spent['archive_bytes'] = value.st_size; spent['logical_bytes'] += value.st_size
            spent['allocated_bytes'] += value.st_blocks * 512; spent['files'] += 1
            if unowned_creation:
                # 已獨立核對的未知殘根仍計入fresh actual，絕不轉成owned credit。
                pass
            elif 'verification' in receipt:
                # 缺失 intent 的回應遺失可在副本推演，准入完成前絕不寫原 receipt。
                copy = json.loads(json.dumps(receipt))
                _rp_partial_restore_inventory(scratch, inventory, source, copy, request, checkpoint,
                                              persist=False, spent=spent, policy=policy,root_creation=root_creation)
            else:
                _pg_require(not os.path.lexists(scratch), 'retired foreign scratch cannot receive capacity credit')
    else:
        _pg_require(not os.path.lexists(scratch), 'retired scratch without owned capsule')
    return spent


def _rp_peak(binding, manifest, inventory, *, owned_spent=None):
    from scripts import pantheon_content_capacity_guard as guard
    budget = binding['capacity']
    _pg_require(type(budget['background_files']) is int and budget['background_files'] >= 0
                and type(budget['background_bytes']) is int and budget['background_bytes'] >= 0,
                'retired background bound missing')
    _pg_require(0 < budget['max_files'] <= 250000 and 0 < budget['max_bytes'] <= int(4.25 * 1024**3),
                'retired capacity exceeds approved ceiling')
    control = len(json.dumps(inventory, ensure_ascii=True).encode()) * 4 + len(inventory) * 4096 + 131072
    archive = 10240 + sum(32768 + len(json.dumps(e, ensure_ascii=True).encode()) * 2
                         + ((e['size'] + 511) // 512) * 512 for e in inventory.values())
    links = [e for e in inventory.values() if e['metadata']['kind'] == 'link']
    largest = max((e['size'] for e in inventory.values() if e['metadata']['kind'] == 'file'), default=0)
    directories = [e for e in inventory.values() if e['metadata']['kind'] == 'dir']
    skeleton = sum(max(65536, sum(len(bytes.fromhex(n[0])) + 256 for n in e['children']) * 4)
                   for e in directories)
    extra_files = 4 + len(links) + bool(largest) + budget['background_files']
    extra_bytes = archive + control * 2 + largest + sum(e['size'] for e in links) + budget['background_bytes']
    actual = [guard._measure_tree(Path(manifest[k])) for k in ('queue_root', 'publisher_state_root', 'log_root')]
    actual_bytes = sum(x[0] for x in actual); actual_files = sum(x[1] for x in actual)
    host = guard._host_capacity_sample(Path(binding['transaction_root']))
    resources = _pg_activation().retired_maintenance_resources(binding)
    allocated = extra_bytes + skeleton + 4096 * (len(links) + len(inventory) + extra_files)
    spent = owned_spent or {'logical_bytes': 0, 'allocated_bytes': 0, 'files': 0}
    if owned_spent is not None:
        _pg_require(0 <= spent['archive_bytes'] <= archive and 0 <= spent['receipt_bytes'] <= control
                    and 0 <= spent['logical_bytes'] - spent['archive_bytes'] - spent['receipt_bytes']
                    <= largest + sum(e['size'] for e in links)
                    and 0 <= spent['files'] <= 2 + len(links) + bool(largest),
                    'retired owned spending exceeds component reserve')
        extra_bytes -= spent['logical_bytes']; extra_files -= spent['files']
        allocated = max(0, allocated - spent['allocated_bytes'])
    floor = max(24510719591, int(host['disk_total_bytes'] * .10))
    _pg_require(actual_files + extra_files <= budget['max_files']
                and actual_bytes + extra_bytes <= budget['max_bytes'], 'retired same-root peak exceeds capacity')
    _pg_require(host['capacity_available'] is True and host['admission_available_bytes']
                - allocated - 1024**3 - 75 * 1024**2 >= floor, 'retired host/restart reserve insufficient')
    _pg_require(all(Path(binding['transaction_root']).is_relative_to(Path(manifest[k]))
                    or k != 'publisher_state_root' for k in ('publisher_state_root',)),
                'retired archive must remain in guarded state')
    expected_root = _pg_activation().retired_postboot_expected_identity(binding, inventory['']['identity'], Path(binding['root']))
    _pg_require(Path(binding['transaction_root']).stat().st_dev == expected_root['device'],
                'retired restore destination not same filesystem')
    return {'actual_files': actual_files, 'actual_bytes': actual_bytes, 'extra_files': extra_files,
            'extra_bytes': extra_bytes, 'archive_bound': archive, 'control_bound': control,
            'directory_allocated_bound': skeleton, 'host_allocated_bound': allocated,
            'owned_spent': spent,
            'host': host, 'resources': resources, 'restart_reserve': 1024**3, 'floor': floor}


@dataclass(frozen=True)
class _RetiredControllerRequest:
    transaction_root: Path
    old_manifest_path: Path
    retired_checkpoint: Any = None
    retired_control_bound: int | None = None
    retired_identity_binding: Any = None


def _rp_expected_identity(request, recorded, operand):
    """歷史預期值僅由本次已驗接續解析，原生觀測與原件維持原值。"""
    binding = request.retired_identity_binding or {}
    return _pg_activation().retired_postboot_expected_identity(binding, recorded, Path(operand))


def _rp_immutable(binding):
    result = {k: binding[k] for k in ('root', 'root_identity', 'parent_identity', 'source_root', 'source_head',
                                   'source_files', 'transaction_root', 'manifest_path', 'manifest_digest',
                                   'lease', 'controller_locks', 'dependencies', 'capacity')}
    if 'historical_coverage' in binding:
        result['historical_coverage'] = binding['historical_coverage']
    if 'barrier_identity' in binding:
        result['barrier_identity'] = binding['barrier_identity']
    if 'metadata_policy' in binding:
        result['metadata_policy'] = binding['metadata_policy']
    if 'restore_root_creation' in binding:
        result['restore_root_creation'] = binding['restore_root_creation']
    if 'creation_recovery' in binding:
        result['creation_recovery'] = binding['creation_recovery']
    if 'postboot_recovery' in binding:
        result['postboot_recovery'] = binding['postboot_recovery']
    return result


def _rp_preflight(binding, manifest):
    root = Path(binding['root'])
    inventory = _rp_inventory(root)
    graph = _rp_graph(root, inventory)
    _rp_policy(binding, inventory)
    _rp_creation_policy(binding)
    git = _rp_git(root)
    _pg_require(not git or not git['head'].startswith(('a7fb6736', '3d')), 'retired protected actor excluded')
    dependencies = _rp_qualify(binding, root, git['head'] if git else None)
    peak = _rp_peak(binding, manifest, inventory)
    git_summary = None if git is None else {'head': git['head'], 'objects_sha256': git['objects_sha256'],
        'object_count': len(git['objects']), 'refs_sha256': hashlib.sha256(git['refs'].encode()).hexdigest()}
    plan = {'kind': 'retired-actor-preservation', 'binding': _rp_immutable(binding), 'inventory': inventory,
            'inventory_digest': _json_digest(inventory), 'inventory_count': len(inventory),
            'graph': graph, 'git': git_summary, 'dependencies': dependencies, 'peak': peak}
    # host available／actual 包含本筆既有檔，不能以它們的短期波動改寫語意 plan。
    digest_input = {k: v for k, v in plan.items() if k not in ('peak', 'inventory')}
    plan['plan_digest'] = _json_digest(digest_input)
    return plan


def _rp_under_lock(binding_path, digest, *, recovering=False):
    activation = _pg_activation()
    try:
        return activation.retired_maintenance_binding(binding_path, digest, recovering=recovering)
    except activation.RuntimeActivationError:
        raise
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise PromotionError(f'retired maintenance authority unreadable: {error}') from error


def plan_retired_actor(binding_path: Path, *, expected_binding_digest: str):
    b, m, _ = _rp_under_lock(binding_path, expected_binding_digest)
    request = _RetiredControllerRequest(Path(b['transaction_root']), Path(b['manifest_path']))
    with _pg_controller_lock(request), runtime_manifest.runtime_shutdown_lease(Path(m['publisher_state_root']), timeout_seconds=0) as fd:
        b, m, _ = _rp_under_lock(binding_path, expected_binding_digest)
        _pg_activation().retired_maintenance_control(b, m, fd, operand=Path(b['root']))
        return _rp_preflight(b, m)


def _rp_remove(root, inventory, *, receipt, request, recheck):
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority, DirectoryIdentity
    order = _rp_postorder(inventory)
    count = receipt.get('removed_count', 0)
    _pg_require(type(count) is int and 0 <= count <= len(order), 'retired removal prefix invalid')
    removed = set(order[:count])
    pending = receipt.get('remove_intent')
    def member(relative, fd):
        recheck()
        _pg_require(relative in inventory and relative not in removed, 'retired foreign removal operand')
        entry = inventory[relative]; s = os.fstat(fd); before = _rp_expected_identity(request, entry['identity'], root / relative)
        _pg_require((s.st_dev, s.st_ino, s.st_mode) ==
                    (before['device'], before['inode'], before['mode']), 'retired sealed fd identity drift')
        path = root / relative
        if entry['metadata']['kind'] == 'dir':
            children = {os.fsdecode(bytes.fromhex(x[0])) for x in entry['children']}
            expected = {n for n in children if (f'{relative}/{n}' if relative else n) not in removed}
            _pg_require(set(os.listdir(fd)) == expected, 'retired foreign/missing residual member')
            directory_children = {n for n in children if inventory[f'{relative}/{n}' if relative else n]['metadata']['kind'] == 'dir'}
            allowed = set()
            if before['nlink'] == 2 + len(children): allowed.add(2 + len(expected))
            if before['nlink'] == 2 + len(directory_children): allowed.add(2 + len(expected & directory_children))
            _pg_require(s.st_nlink in allowed, 'retired directory link count unexplained')
            metadata = _rp_metadata(path)
            _pg_require(all(metadata[k] == entry['metadata'][k] for k in metadata if k != 'mtime_ns'),
                        'retired directory metadata drift')
            if children == expected:
                _pg_require(metadata['mtime_ns'] == entry['metadata']['mtime_ns'], 'retired directory mtime drift')
                if relative: _pg_require(s.st_ctime_ns == before['ctime_ns'], 'retired directory ctime drift')
        else:
            _pg_require(_rp_identity(s) == before and _rp_fd_content(fd, path) == _rp_content(entry),
                        'retired sealed leaf content/ctime drift')
        return True
    def event(phase, relative, fd):
        recheck(); index = receipt.get('removed_count', 0)
        _pg_require(index < len(order) and relative == order[index], 'retired removal not next sealed member')
        if phase == 'INTENT':
            receipt['remove_intent'] = relative
            _pg_event(request, receipt, 'retired-remove', relative=relative, index=index, identity=_rp_identity(os.fstat(fd)))
        else:
            removed.add(relative); receipt['removed_count'] = index + 1; receipt['remove_intent'] = None
            _pg_finish(request, receipt, receipt['remove_event'], relative=relative)
        recheck()
    if pending is not None and not os.path.lexists(root / pending):
        event_record = receipt.get('remove_event', {})
        _pg_require(count < len(order) and pending == order[count] and event_record.get('action') == 'retired-remove'
                    and event_record.get('relative') == pending and event_record.get('index') == count,
                    'retired missing member unexplained')
        removed.add(pending); receipt['removed_count'] = count + 1; receipt['remove_intent'] = None
        _pg_finish(request, receipt, event_record, reconciled_absence=True)
    with TrustedSandboxDirectoryAuthority(root.parent) as authority:
        authority.remove_tree(root.name, expected=DirectoryIdentity(**{k: _rp_expected_identity(request, inventory['']['identity'], root)[k] for k in ('device', 'inode')}),
                              verify=lambda fd: member('', fd), verify_member=member, removal=event)


def _rp_creation_event(receipt, authority):
    action=('retired-retain-failed-initialization' if authority['kind'] in ('edc-native-initialization-recovery-v1', _RP_SIXDAD_PROFILE_RECOVERY)
            else 'retired-retain-unknown-creation')
    events=[e for e in receipt.get('events',[]) if e['action']==action]
    _pg_require(len(events)<=1,'retired multiple unknown creation custody events')
    if not events:return None
    event=events[0]
    _pg_require(event.get('authority_digest')==_json_digest(authority)
                and event.get('outcome') in ('INTENT','READBACK'), 'retired creation custody event drift')
    return event


def _rp_creation_snapshot(root, parent, leaf, fd, expected, *, renamed=False, binding=None):
    """保全讀回不是出生／刪除權；只核原快照的同fd空目錄及全部metadata。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    TrustedSandboxDirectoryAuthority._sealed_name(parent,leaf,fd)
    before=os.fstat(fd)
    fields={'device':before.st_dev,'inode':before.st_ino,'mode':before.st_mode,'uid':before.st_uid,
            'gid':before.st_gid,'mtime_ns':before.st_mtime_ns,'ctime_ns':before.st_ctime_ns,
            'flags':before.st_flags}
    if binding is not None:
        expected = _pg_activation().retired_postboot_expected_identity(binding, expected, root)
    _pg_require(all(fields[k]==expected[k] for k in fields if not (renamed and k=='ctime_ns')),
                'retired unknown creation snapshot/namespace drift')
    fields['names']=sorted(os.listdir(fd))
    _pg_require(fields['names']==expected['names'],'retired unknown creation snapshot/namespace drift')
    context={'restore_root':str(root),'fd':fd,'identity':_rp_identity(before),'custody':expected}
    metadata=_rp_metadata(root,_root_context=context)
    TrustedSandboxDirectoryAuthority._sealed_name(parent,leaf,fd)
    _pg_require(_rp_identity(os.fstat(fd))==_rp_identity(before),'retired unknown creation changed while reading')
    return {'path':str(root),**fields,'xattrs_hex':metadata['xattrs']}


def _rp_creation_custody(binding, receipt, request, checkpoint, *, execute=False, _info=None):
    """同parent排他rename；原event的INTENT/READBACK承接signal/寫盤失敗。"""
    import ctypes
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    authority=binding['creation_recovery'];info=_info if _info is not None else binding.get('_checked_creation_info')
    if info is None:info,_=_pg_activation().retired_creation_recovery_authority(binding)
    if execute and authority['kind'] == _RP_SIXDAD_PROFILE_RECOVERY:
        _pg_require(info.get('authorization_checked') is True,
                    'sixdad material-only proof cannot authorize retention')
    initializing=authority['kind']=='edc-native-initialization-recovery-v1'
    retaining_initialization = initializing or authority['kind'] == _RP_SIXDAD_PROFILE_RECOVERY
    if initializing:
        predecessor = info['predecessor']
        if binding.get('_checked_postboot') is not None:
            predecessor = {**predecessor, '_checked_postboot': binding['_checked_postboot']}
        _rp_creation_custody(predecessor,receipt,request,checkpoint,_info=info.get('predecessor_info'))
    event=_rp_creation_event(receipt,authority);root=request.transaction_root/'retired-verify'
    retained=request.transaction_root/authority['retained_leaf']
    if retaining_initialization and event is not None:
        _pg_require(event.get('verification_before')==info['failed']['verification']
                    and event.get('verification_cleanup_before')==info['failed'].get('verification_cleanup'),
                    'retired initialization retained verification evidence drift')
    def retain_verification():
        if not retaining_initialization or not execute or event.get('verification_retained') is True:return
        _pg_require(event['outcome']=='READBACK' and receipt.get('verification')==event['verification_before']
                    and receipt.get('verification_cleanup')==event['verification_cleanup_before'],
                    'retired initialization verification not original failed state')
        receipt.pop('verification');receipt.pop('verification_cleanup',None)
        event['verification_retained']=True
        _pg_save(request,receipt)
    if event is not None and event['outcome']=='READBACK':
        leaf=retained.name;expected=event['snapshot_after'];renamed=False
        _pg_require(expected['path']==str(retained)
                    and all(expected[k]==v for k,v in info['snapshot'].items() if k not in ('path','ctime_ns','scope')),
                    'retired retained snapshot not original unknown inode')
    else:
        source=os.path.lexists(root);destination=os.path.lexists(retained)
        _pg_require(source!=destination,'retired unknown creation source/destination ambiguous')
        _pg_require(source or event is not None,'retired unknown creation moved without durable intent')
        leaf=root.name if source else retained.name;expected=info['snapshot'];renamed=not source
    with TrustedSandboxDirectoryAuthority(request.transaction_root) as parent:
        value=os.fstat(parent.fd);sealed=receipt['transaction_identity']
        sealed=_pg_activation().retired_postboot_expected_identity(binding,sealed,request.transaction_root)
        _pg_require((value.st_dev,value.st_ino)==(sealed['device'],sealed['inode']),
                    'retired creation custody transaction parent drift')
        fd=os.open(leaf,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=parent.fd)
        try:
            def check_parent():
                checkpoint();now=request.transaction_root.lstat()
                _pg_require(stat.S_ISDIR(now.st_mode) and (now.st_dev,now.st_ino)==(value.st_dev,value.st_ino),
                            'retired creation custody named parent replaced')
            epoch = {'binding':binding} if binding.get('_checked_postboot') is not None else {}
            check_parent();observed=_rp_creation_snapshot(request.transaction_root/leaf,parent.fd,leaf,fd,expected,renamed=renamed,**epoch)
            if not execute or (event is not None and event['outcome']=='READBACK'):
                if execute:retain_verification()
                return observed
            if event is None:
                facts={}
                if retaining_initialization:
                    facts={'verification_before':json.loads(json.dumps(receipt['verification'])),
                           'verification_cleanup_before':receipt.get('verification_cleanup')}
                event=_pg_event(request,receipt,
                    'retired-retain-failed-initialization' if retaining_initialization else 'retired-retain-unknown-creation',
                    authority_digest=_json_digest(authority),snapshot_before=observed,retained_leaf=retained.name,**facts)
            check_parent()
            _rp_creation_snapshot(request.transaction_root/leaf,parent.fd,leaf,fd,expected,renamed=renamed,**epoch)
            if leaf==root.name:
                lib=_rp_libc();lib.renameatx_np.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
                _pg_require(lib.renameatx_np(parent.fd,os.fsencode(leaf),parent.fd,os.fsencode(retained.name),4)==0,
                            'retired exclusive unknown creation retention refused')
                leaf=retained.name;os.fsync(parent.fd)
            observed=_rp_creation_snapshot(retained,parent.fd,leaf,fd,info['snapshot'],renamed=True,**epoch)
            _pg_finish(request,receipt,event,snapshot_after=observed)
            retain_verification()
            checkpoint();return observed
        finally:os.close(fd)


def _rp_sixdad_profile_executor(binding, receipt, plan, claim, *, _info=None):
    """原plan不動，單一具名後繼綁定同archive與失敗空副本。"""
    info = _info
    if info is None:
        info, _ = _pg_activation().retired_creation_recovery_authority(binding)
    failed = info['failed']; previous = info['predecessor']
    _pg_require(plan == failed['plan'] and receipt['plan_digest'] == failed['plan_digest']
                and receipt.get('archive_sha256') == failed['archive_sha256']
                and receipt['transaction_identity'] == failed['transaction_identity']
                and not any(k in receipt for k in ('executor_adoption', 'executor_native_initialization',
                                                   'executor_postboot_recovery')),
                'sixdad original plan/archive/executor drift')
    expected = {'kind': _RP_SIXDAD_PROFILE_RECOVERY,
                'authority_digest': _json_digest(binding['creation_recovery']),
                'previous_to': {k: previous.get(k) for k in (
                    'source_head', 'source_files', 'metadata_policy', 'restore_root_creation')},
                'to': info['target']}
    record = receipt.get('executor_creation_recovery')
    if record is not None:
        _pg_require(record == expected and _rp_creation_event(receipt, binding['creation_recovery']) is not None,
                    'sixdad second successor or missing retention intent')
        return None
    _pg_require(receipt == failed and not os.path.lexists(claim),
                'sixdad first successor requires exact failed receipt/no claim')
    return expected


def _rp_recover_executor(binding, receipt, plan, claim):
    """一次接手與同to重入分開；原plan、source pin及控制原件永不重寫。"""
    epoch = binding.get('_checked_postboot')
    if binding.get('postboot_recovery') is not None:
        _pg_require(epoch is not None and 'partial_snapshot' in epoch,
                    'retired postboot requires checked native partial retention')
        failed = epoch['failed']
        _rp_recover_executor(epoch['origin'], failed, failed['plan'], claim)
        _pg_require(plan == failed['plan'] and receipt['plan_digest'] == failed['plan_digest']
                    and receipt.get('archive_sha256') == failed['archive_sha256']
                    and receipt['transaction_identity'] == failed['transaction_identity']
                    and all(receipt.get(k) == failed.get(k) for k in
                            ('executor_adoption', 'executor_creation_recovery', 'executor_native_initialization')),
                    'retired postboot original history drift')
        expected = {'kind': epoch['kind'], 'authority_digest': epoch['authority_digest'],
                    'previous_to': failed['executor_native_initialization']['to'],
                    'to': epoch['target'], 'volume_uuid': epoch['volume_uuid'], 'boot_uuid': epoch['boot_uuid']}
        record = receipt.get('executor_postboot_recovery')
        if record is not None:
            _pg_require(record == expected, 'retired postboot second successor refused')
            return None
        _pg_require(receipt == failed and not os.path.lexists(claim),
                    'retired postboot requires pristine original receipt/no claim')
        return expected
    _pg_require('executor_postboot_recovery' not in receipt, 'retired postboot downgrade refused')
    if isinstance(binding.get('creation_recovery'), dict) and binding['creation_recovery'].get('kind') == _RP_SIXDAD_PROFILE_RECOVERY:
        return _rp_sixdad_profile_executor(binding, receipt, plan, claim)
    record = receipt.get('executor_adoption')
    initialization=receipt.get('executor_native_initialization')
    creation=binding.get('creation_recovery');successor=receipt.get('executor_creation_recovery')
    initializing=creation is not None and creation['kind']=='edc-native-initialization-recovery-v1'
    _pg_require(initializing or initialization is None,'retired initialization successor downgrade refused')
    if creation is not None:
        info,_=_pg_activation().retired_creation_recovery_authority(binding)
        predecessor=info['predecessor'];failed=info['failed']
        _rp_recover_executor(predecessor,failed,failed['plan'],claim)
        _pg_require(plan==failed['plan'] and receipt['plan_digest']==failed['plan_digest']
                    and receipt.get('archive_sha256')==failed['archive_sha256']
                    and record==failed['executor_adoption']
                    and receipt['transaction_identity']==failed['transaction_identity'],
                    'retired creation original plan/archive/adoption drift')
        if initializing:
            _pg_require(successor==failed['executor_creation_recovery'],
                        'retired initialization original successor changed')
            expected={'kind':creation['kind'],'authority_digest':_json_digest(creation),
                      'previous_to':successor['to'],'to':info['target']}
            if initialization is not None:
                _pg_require(initialization==expected and _rp_creation_event(receipt,creation) is not None,
                            'retired initialization second successor or missing intent')
                return None
            _pg_require(receipt==failed and not os.path.lexists(claim),
                        'retired initialization requires exact failed receipt/no claim')
            return expected
        expected={'kind':'edc-creation-recovery-v1','authority_digest':_json_digest(creation),
                  'previous_to':record['to'],'to':info['target']}
        if successor is not None:
            _pg_require(successor==expected and _rp_creation_event(receipt,creation) is not None,
                        'retired creation second successor or missing intent')
            return None
        _pg_require(receipt==failed and not os.path.lexists(claim),
                    'retired creation first successor requires exact failed receipt/no claim')
        return expected
    _pg_require(successor is None,'retired creation successor downgrade refused')
    request = binding.get('adoption')
    if request is None:
        _pg_require(record is None and plan['binding'] == _rp_immutable(binding), 'retired same receipt/plan authority mismatch')
        return None
    old, _ = _pg_activation().retired_adoption_origin(binding)
    _pg_require(old is not None and plan['binding'] == _rp_immutable(old)
                and request['origin_binding']['sha256'] in receipt['binding_history']
                and request['plan_digest'] == plan['plan_digest']
                and request['inventory_digest'] == plan['inventory_digest']
                and request['archive_sha256'] == receipt.get('archive_sha256'), 'retired adoption original plan/archive mismatch')
    target = {'source_head': binding['source_head'], 'source_files': binding['source_files'],
              'metadata_policy': binding.get('metadata_policy')}
    expected = {'request': request, 'from_source_head': old['source_head'], 'from_source_files': old['source_files'], 'to': target}
    if record is not None:
        _pg_require(all(record.get(k) == v for k,v in expected.items()), 'retired second executor/policy or downgrade refused')
        return None
    _pg_require(receipt['status'] == 'ARCHIVED' and receipt.get('removed_count') == 0
                and receipt.get('remove_intent') is None and receipt.get('remove_event', {}).get('outcome') != 'INTENT'
                and not os.path.lexists(claim), 'retired first adoption not pristine ARCHIVED')
    return expected


def _rp_postboot_custody(binding, receipt, request, checkpoint, *, execute=False, full=False,
                         failure_injection=None):
    """原partial只保留不刪除、不抵扣容量；排他改名後另做完整新驗回。"""
    import ctypes
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority
    info = binding['_checked_postboot']
    original = info['partial_snapshot']
    root = request.transaction_root / 'retired-verify'
    retained = request.transaction_root / ('retired-verify.preboot-' +
                                          binding['postboot_recovery']['failed_receipt']['sha256'][:20])
    events = [e for e in receipt['events'] if e['action'] == 'retired-retain-preboot-partial']
    _pg_require(len(events) <= 1, 'retired multiple postboot retention intents')
    event = events[0] if events else None
    if event is not None:
        _pg_require(event.get('authority_digest') == info['authority_digest']
                    and event.get('retained_leaf') == retained.name
                    and event.get('outcome') in ('INTENT', 'READBACK')
                    and event.get('verification_before') == info['failed']['verification']
                    and event.get('verification_cleanup_before') == info['failed'].get('verification_cleanup'),
                    'retired postboot retention history drift')
    done = event is not None and event['outcome'] == 'READBACK'
    source = os.path.lexists(root); destination = os.path.lexists(retained)
    _pg_require(destination if done else source != destination,
                'retired postboot partial source/destination ambiguous')
    _pg_require(source or event is not None, 'retired postboot partial moved without intent')
    leaf = retained.name if done or destination else root.name
    expected = event['snapshot_after'] if done else original
    renamed = not done and destination
    with TrustedSandboxDirectoryAuthority(request.transaction_root) as parent:
        sealed = _rp_expected_identity(request, receipt['transaction_identity'], request.transaction_root)
        value = os.fstat(parent.fd)
        _pg_require((value.st_dev, value.st_ino) == (sealed['device'], sealed['inode']),
                    'retired postboot custody parent changed')
        fd = os.open(leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent.fd)
        try:
            path = request.transaction_root / leaf
            checkpoint()
            observed = _rp_creation_snapshot(path, parent.fd, leaf, fd, expected, renamed=renamed)
            def inventory_check():
                context = {'restore_root': str(path), 'fd': fd, 'identity': _rp_identity(os.fstat(fd)),
                           'custody': original}
                actual = _rp_inventory(path, root_context=context)
                reference = info['partial_inventory']
                # 同parent改名只允許根ctime改變；舊raw reference不修改。
                expected_root = {**reference[''], 'identity': {**reference['']['identity'],
                                 'ctime_ns': observed['ctime_ns']}}
                _pg_require(actual == {**reference, '': expected_root},
                            'retired postboot retained partial content/metadata drift')
            if full or execute:
                inventory_check()
            if not execute:
                return observed
            if not done:
                if event is None:
                    event = _pg_event(request, receipt, 'retired-retain-preboot-partial',
                        authority_digest=info['authority_digest'], retained_leaf=retained.name,
                        snapshot_before=observed, verification_before=info['failed']['verification'],
                        verification_cleanup_before=info['failed'].get('verification_cleanup'))
                checkpoint()
                _rp_creation_snapshot(path, parent.fd, leaf, fd, original, renamed=renamed)
                if leaf == root.name:
                    lib = _rp_libc()
                    lib.renameatx_np.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                                                ctypes.c_char_p, ctypes.c_uint]
                    _pg_require(lib.renameatx_np(parent.fd, os.fsencode(leaf), parent.fd,
                                                os.fsencode(retained.name), 4) == 0,
                                'retired exclusive postboot partial retention refused')
                    path = retained; leaf = retained.name; os.fsync(parent.fd)
                if failure_injection == 'postboot-retain-rename':
                    raise PromotionCrashStop('retired postboot retention rename checkpoint')
                observed = _rp_creation_snapshot(retained, parent.fd, leaf, fd, original, renamed=True)
                inventory_check()
                _pg_finish(request, receipt, event, snapshot_after=observed)
            if event.get('verification_retained') is not True:
                _pg_require(receipt.get('verification') == event['verification_before']
                            and receipt.get('verification_cleanup') == event['verification_cleanup_before'],
                            'retired postboot original verification changed')
                for key in ('verification', 'verification_cleanup', 'restore_proof'):
                    receipt.pop(key, None)
                event['verification_retained'] = True
                _pg_save(request, receipt)
            checkpoint()
            return observed
        finally:
            os.close(fd)


def preserve_retired_actor(binding_path: Path, *, expected_binding_digest: str,
                          expected_plan_digest: str | None = None, recovering=False,
                          failure_injection: str | None = None):
    """單筆原 controller writer；checkpoint 與每項所有權沿同 receipt 延續。"""
    activation = _pg_activation()
    b, m, _ = _rp_under_lock(binding_path, expected_binding_digest, recovering=recovering)
    request = _RetiredControllerRequest(Path(b['transaction_root']), Path(b['manifest_path']), retired_identity_binding=b)
    root = Path(b['root']); archive = request.transaction_root / 'retired-complete.tar'
    temporary = request.transaction_root / 'retired-complete.tar.tmp'
    restored = request.transaction_root / 'retired-verify'
    claim = root.with_name(root.name + '.retired-' + hashlib.sha256(str(request.transaction_root).encode()).hexdigest()[:20])
    receipt = None; baseline = None; inventory = None; telemetry_cache = {}; capsule_cache = {}
    with ExitStack() as capsule_handles:
        with _pg_controller_lock(request), runtime_manifest.runtime_shutdown_lease(Path(m['publisher_state_root']), timeout_seconds=0) as fd:
            def recheck():
                sample = activation.retired_maintenance_checkpoint(binding_path, expected_binding_digest, b, m, fd,
                                                                   resources=baseline, telemetry_cache=telemetry_cache)
                if receipt is not None and (receipt.get('temporary_identity') or
                                            os.path.lexists(archive) or os.path.lexists(temporary)):
                    _rp_capsule_checkpoint(request, receipt, capsule_cache, capsule_handles)
                if receipt is not None and b.get('creation_recovery') is not None:
                    event=_rp_creation_event(receipt,b['creation_recovery'])
                    if event is not None and event['outcome']=='READBACK':
                        _rp_creation_custody(b,receipt,request,lambda:None)
                if receipt is not None and b.get('_checked_postboot') is not None:
                    event = next((e for e in receipt.get('events', [])
                                  if e['action'] == 'retired-retain-preboot-partial'), None)
                    if event is not None and event['outcome'] == 'READBACK':
                        _rp_postboot_custody(b, receipt, request, lambda: None)
                return sample
            def fullcheck():
                telemetry_cache.clear()
                fresh, manifest, _ = _rp_under_lock(binding_path, expected_binding_digest, recovering=True)
                _pg_require(_rp_immutable(fresh) == _rp_immutable(b), 'retired immutable authority drift')
                activation.retired_maintenance_control(fresh, manifest, fd,
                    operand=claim if os.path.lexists(claim) else root)
                if receipt is not None and b.get('_checked_postboot') is not None:
                    _rp_postboot_custody(b, receipt, request, lambda: None, full=True)
                recheck()
            request = _RetiredControllerRequest(request.transaction_root, request.old_manifest_path, recheck, retired_identity_binding=b)
            fullcheck()
            path = _pg_receipt_path(request)
            if not recovering:
                _pg_require('adoption' not in b, 'retired adoption requires original receipt recover')
                _pg_require(not os.path.lexists(path) and not any(os.path.lexists(p) for p in (archive, temporary, restored, claim)),
                            'retired existing transaction requires same receipt recover')
                plan = _rp_preflight(b, m)
                _pg_require(expected_plan_digest == plan['plan_digest'], 'retired explicit plan digest required/mismatch')
                inventory = plan.pop('inventory')
                baseline = plan['peak']['resources']
                request = _RetiredControllerRequest(request.transaction_root, request.old_manifest_path, recheck, plan['peak']['control_bound'], b)
                telemetry_cache.clear()
                receipt = {'kind': 'retired-actor-preservation', 'plan': plan, 'plan_digest': plan['plan_digest'],
                           'status': 'PREPARED', 'events': [], 'removed_count': 0, 'remove_intent': None,
                           'claim': str(claim), 'archive': str(archive), 'binding_history': [expected_binding_digest],
                           'transaction_identity': _finalize_directory_identity(request.transaction_root)}
                # 原 writer 在 mkstemp／write／replace 前也執行相同 checkpoint。
                _pg_save(request, receipt)
            else:
                receipt = activation.load_action_receipt(path)
                plan = receipt['plan']
                _pg_require(receipt.get('kind') == 'retired-actor-preservation'
                            and receipt.get('plan_digest') == expected_plan_digest == plan['plan_digest']
                            and _json_digest({k: v for k, v in plan.items() if k not in ('peak', 'plan_digest')}) == expected_plan_digest
                            and receipt.get('claim') == str(claim)
                            and receipt.get('archive') == str(archive)
                            and _rp_expected_identity(request, receipt.get('transaction_identity'), request.transaction_root) == _finalize_directory_identity(request.transaction_root),
                            'retired same receipt/plan authority mismatch')
                pending_adoption = _rp_recover_executor(b, receipt, plan, claim)
                _rp_qualify(b, root, plan['git']['head'] if plan['git'] else None)
                if receipt['status'] == 'PREPARED':
                    inventory = _rp_inventory(root)
                    _pg_require(_json_digest(inventory) == plan['inventory_digest'], 'retired recovery source witness changed')
                else:
                    with _rp_owned_capsule(request, receipt, checkpoint=recheck) as stream:
                        inventory = _rp_capsule_inventory(stream, plan['inventory_digest'], checkpoint=recheck)
                _rp_policy(b, inventory)
                if pending_adoption is not None:
                    _pg_require(activation.retired_postboot_inventory_equal(b, _rp_inventory(root), inventory), 'retired adoption source witness drift')
                unowned_creation=False
                if b.get('creation_recovery') is not None:
                    _rp_creation_custody(b,receipt,request,recheck)
                    event=_rp_creation_event(receipt,b['creation_recovery'])
                    unowned_creation=(event is None or event['outcome']!='READBACK'
                        or (b['creation_recovery']['kind'] in ('edc-native-initialization-recovery-v1', _RP_SIXDAD_PROFILE_RECOVERY)
                            and event.get('verification_retained') is not True))
                epoch = b.get('_checked_postboot')
                postboot_pending = False
                if epoch is not None:
                    _rp_postboot_custody(b, receipt, request, recheck, full=True)
                    postboot_event = next((e for e in receipt.get('events', [])
                                          if e['action'] == 'retired-retain-preboot-partial'), None)
                    postboot_pending = postboot_event is None or postboot_event.get('verification_retained') is not True
                    unowned_creation = unowned_creation or postboot_pending
                spent = _rp_owned_spent(request, receipt, inventory, restored, recheck, policy=_rp_policy(b, inventory),
                                        root_creation=_rp_creation_policy(b),unowned_creation=unowned_creation)
                receipt['recovery_peak'] = _rp_peak(b, m, inventory, owned_spent=spent)
                baseline = receipt['recovery_peak']['resources']
                request = _RetiredControllerRequest(request.transaction_root, request.old_manifest_path, recheck, receipt['recovery_peak']['control_bound'], b)
                telemetry_cache.clear()
                recheck()
                if pending_adoption is not None:
                    if pending_adoption.get('kind') == 'edc-postboot-recovery-v1':
                        receipt['executor_postboot_recovery'] = pending_adoption
                    elif pending_adoption.get('kind')=='edc-native-initialization-recovery-v1':
                        receipt['executor_native_initialization']=pending_adoption
                    elif pending_adoption.get('kind') in ('edc-creation-recovery-v1', _RP_SIXDAD_PROFILE_RECOVERY):
                        receipt['executor_creation_recovery']=pending_adoption
                    else:receipt['executor_adoption'] = pending_adoption
                    receipt.setdefault('binding_history', []).append(expected_binding_digest)
                    if not unowned_creation:_pg_save(request, receipt)
                elif expected_binding_digest not in receipt.setdefault('binding_history', []):
                    receipt['binding_history'].append(expected_binding_digest)
                if postboot_pending:
                    _rp_postboot_custody(b, receipt, request, recheck, execute=True,
                                        failure_injection=failure_injection)
                elif unowned_creation:
                    _rp_creation_custody(b,receipt,request,recheck,execute=True)
            if receipt['status'] == 'COMPLETE':
                with _rp_owned_capsule(request, receipt, checkpoint=recheck) as stream:
                    _pg_require(_rp_hash_stream(stream, recheck) == receipt['archive_sha256']
                                and not os.path.lexists(root) and not os.path.lexists(claim), 'retired terminal path/archive drift')
                return receipt
            if receipt['status'] == 'PREPARED':
                _pg_require(activation.retired_postboot_inventory_equal(b, _rp_inventory(root), inventory), 'retired original source drift')
                location, _ = _rp_capsule_guard(request, receipt)
                if location is None:
                    _pg_event(request, receipt, 'retired-pack-intent')
                    def opened(identity):
                        receipt['temporary_identity'] = identity
                        _pg_save(request, receipt)
                    _rp_pack(root, temporary, opened=opened, checkpoint=recheck)
                    location = temporary
                with _rp_owned_capsule(request, receipt, checkpoint=recheck) as stream:
                    _rp_decode(stream, inventory, checkpoint=recheck)
                    digest = _rp_hash_stream(stream, recheck)
                    _pg_require(not receipt.get('archive_sha256') or receipt['archive_sha256'] == digest,
                                'retired owned capsule hash changed')
                    receipt['archive_sha256'] = digest
                    if location == temporary:
                        receipt['capsule_seal'] = _rp_identity(os.fstat(stream.fileno()))
                    else:
                        receipt['capsule_final_identity'] = _rp_identity(os.fstat(stream.fileno()))
                _pg_save(request, receipt)
                if location == temporary:
                    if failure_injection == 'archive-fsync':
                        raise PromotionCrashStop('retired archive fsync checkpoint')
                    receipt['capsule_rename_intent'] = True
                    event = _pg_event(request, receipt, 'retired-capsule-rename', identity=receipt['capsule_seal'])
                    receipt['capsule_final_identity'] = _rp_capsule_rename(request, receipt, recheck)
                    _pg_finish(request, receipt, event, identity=receipt['capsule_final_identity'])
                receipt['status'] = 'ARCHIVED'; telemetry_cache.clear(); _pg_save(request, receipt)
            with _rp_owned_capsule(request, receipt, checkpoint=recheck) as stream:
                _pg_require(_rp_hash_stream(stream, recheck) == receipt['archive_sha256'], 'retired archive changed')
                _rp_decode(stream, inventory, checkpoint=recheck)
                if receipt['status'] == 'ARCHIVED':
                    _rp_recover_verification(restored, inventory, stream, receipt, request, recheck, policy=_rp_policy(b, inventory),root_creation=_rp_creation_policy(b))
                    receipt['verification'] = {'directory_pins': '', 'links': [], 'regular_done': 0, 'current': None, 'intent': None}
                    receipt['verification_cleanup'] = {'removed_count': 0, 'remove_intent': None}
                    _pg_event(request, receipt, 'retired-restore-intent', path=str(restored))
                    note = _rp_restore_progress(receipt, request, restored, recheck, inventory=inventory)
                    proof = _rp_restore_check(stream, inventory, restored, checkpoint=recheck, progress=note, policy=_rp_policy(b, inventory),root_creation=_rp_creation_policy(b))
                    _pg_require(proof['graph'] == plan['graph'] and activation.retired_postboot_inventory_equal(b, _rp_inventory(root), inventory),
                                'retired source/graph drift after restore')
                    receipt['restore_proof'] = proof; _pg_save(request, receipt)
                    scratch = _rp_partial_restore_inventory(restored, inventory, stream, receipt, request, recheck, policy=_rp_policy(b, inventory),root_creation=_rp_creation_policy(b))
                    _rp_cleanup_scratch(restored, scratch, receipt, request, recheck, source_inventory=inventory)
                    _rp_recover_verification(restored, inventory, stream, receipt, request, recheck, policy=_rp_policy(b, inventory),root_creation=_rp_creation_policy(b))
                    receipt['status'] = 'VERIFIED'; _pg_save(request, receipt)
            if receipt['status'] == 'VERIFIED':
                fullcheck(); _pg_require(activation.retired_postboot_inventory_equal(b, _rp_inventory(root), inventory), 'retired source drift before claim')
                _pg_require(not os.path.lexists(claim), 'retired foreign claim exists')
                _pg_event(request, receipt, 'retired-claim-intent', original=str(root), claim=str(claim),
                          identity=inventory['']['identity'])
                receipt['status'] = 'CLAIM_INTENT'; _pg_save(request, receipt)
            if receipt['status'] == 'CLAIM_INTENT':
                fullcheck()
                if os.path.lexists(root) and not os.path.lexists(claim):
                    _pg_require(activation.retired_postboot_inventory_equal(b, _rp_inventory(root), inventory), 'retired original claim operand changed')
                    recheck(); os.rename(root, claim); activation._fsync_directory(root.parent)
                    if failure_injection == 'claim-rename':
                        raise PromotionCrashStop('retired claim rename checkpoint')
                _pg_require(not os.path.lexists(root) and os.path.lexists(claim)
                            and (claim.stat().st_dev, claim.stat().st_ino) ==
                            tuple(_rp_expected_identity(request, inventory['']['identity'], claim)[k] for k in ('device', 'inode')), 'retired claim dual-name UNKNOWN')
                _pg_finish(request, receipt, receipt['events'][-1], claim_identity=_rp_identity(claim.stat()))
                receipt['status'] = 'PURGING'; _pg_save(request, receipt)
            if receipt['status'] == 'PURGING':
                fullcheck()
                if failure_injection == 'purge':
                    raise PromotionCrashStop('retired purge checkpoint')
                if os.path.lexists(claim):
                    _rp_remove(claim, inventory, receipt=receipt, request=request, recheck=recheck)
                elif receipt.get('remove_intent') == '' and receipt.get('remove_event', {}).get('action') == 'retired-remove' and receipt['remove_event'].get('relative') == '':
                    _pg_require(receipt['removed_count'] == len(inventory)-1, 'retired missing root removal prefix unknown')
                    receipt['removed_count'] += 1; receipt['remove_intent'] = None
                    _pg_finish(request, receipt, receipt['remove_event'], reconciled_absence=True)
                _pg_require(receipt['removed_count'] == len(inventory) and not os.path.lexists(root)
                            and not os.path.lexists(claim), 'retired deletion progress UNKNOWN')
                receipt['status'] = 'REMOVED'; _pg_save(request, receipt)
            _pg_require(receipt['status'] == 'REMOVED', 'retired unexpected receipt state')
        with _pg_controller_lock(request), runtime_manifest.runtime_shutdown_lease(Path(m['publisher_state_root']), timeout_seconds=0) as fd:
            fullcheck()
            with _rp_owned_capsule(request, receipt, checkpoint=recheck) as stream:
                _pg_require(not os.path.lexists(root) and not os.path.lexists(claim)
                            and _rp_hash_stream(stream, recheck) == receipt['archive_sha256'], 'retired release readback drift')
            receipt['status'] = 'COMPLETE'; receipt['ex_release_reacquired'] = True
            _pg_save(request, receipt)
        return receipt


def _rp_cleanup_scratch(root, inventory, receipt, request, recheck, *, source_inventory):
    """同原 helper 清除已證明自有的殘樹，進度是同一已封定順序的完成前綴。"""
    from scripts.pantheon_runtime_fs_authority import TrustedSandboxDirectoryAuthority, DirectoryIdentity
    state = receipt['verification_cleanup']
    members = _rp_verification_members(receipt, source_inventory, apply_cleanup=False)
    order = _rp_postorder({n:r['created'] for n,r in members.items() if r['present']})
    if state.get('order_digest'):
        _pg_require(state['order_digest'] == _json_digest(order), 'retired scratch order changed')
    else:
        state['order_digest'] = _json_digest(order); _pg_save(request, receipt)
    count = state['removed_count']; removed = set(order[:count])
    def verify(name, fd):
        recheck(); entry = inventory[name]; value = os.fstat(fd)
        _pg_require(name not in removed and (value.st_dev, value.st_ino, value.st_mode) ==
                    (entry['identity']['device'], entry['identity']['inode'], entry['identity']['mode']),
                    'retired scratch actual fd changed')
        if entry['metadata']['kind'] == 'dir':
            expected = {os.fsdecode(bytes.fromhex(c[0])) for c in entry['children']
                        if (f'{name}/{os.fsdecode(bytes.fromhex(c[0]))}' if name else os.fsdecode(bytes.fromhex(c[0]))) not in removed}
            _pg_require(set(os.listdir(fd)) == expected, 'retired scratch foreign child')
            witness=receipt['verification'].get('root_creation_witness') if not name else None
            metadata = _rp_metadata(root/name,**({'_root_context':_rp_root_context(root,fd,witness)} if witness else {}))
            _pg_require(all(metadata[k] == entry['metadata'][k] for k in metadata if k != 'mtime_ns'),
                        'retired scratch directory metadata drift')
        else:
            _pg_require(_rp_identity(value) == entry['identity'] and _rp_fd_content(fd, root / name) == _rp_content(entry),
                        'retired scratch content drift')
        return True
    def removal(phase, name, fd):
        recheck(); index = state['removed_count']
        _pg_require(index < len(order) and name == order[index], 'retired scratch removal outside owned prefix')
        state['remove_intent'] = name if phase == 'INTENT' else None
        if phase == 'READBACK':
            removed.add(name); state['removed_count'] = index + 1
        _pg_save(request, receipt); recheck()
    with TrustedSandboxDirectoryAuthority(root.parent) as authority:
        authority.remove_tree(root.name, expected=DirectoryIdentity(**{k: _rp_expected_identity(request, inventory['']['identity'], root)[k] for k in ('device', 'inode')}),
                              verify=lambda fd: verify('', fd), verify_member=verify, removal=removal)


def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source-repo", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--expected-origin", required=True)
    parser.add_argument("--actor-root", type=Path, required=True)
    parser.add_argument("--expected-current-actor-sha", required=True)
    parser.add_argument("--manifest-path", type=Path, required=True)
    parser.add_argument("--expected-current-manifest-digest", required=True)
    parser.add_argument("--private-stage-root", type=Path, required=True)
    parser.add_argument("--expected-current-stage-digest", required=True)
    parser.add_argument("--transaction-root", type=Path, required=True)
    parser.add_argument("--queue-root", type=Path, required=True)
    parser.add_argument("--publisher-state-root", type=Path, required=True)
    parser.add_argument("--log-root", type=Path, required=True)
    parser.add_argument("--target-identity", required=True)
    parser.add_argument("--target-runtime-digest", required=True)
    parser.add_argument("--target-config-version", required=True)
    parser.add_argument("--target-generation", required=True)
    parser.add_argument("--target-python-executable", type=Path, required=True)
    parser.add_argument("--target-uv-executable", type=Path, required=True)
    parser.add_argument("--authorization-digest", required=True)
    parser.add_argument("--capacity-receipt", type=Path, required=True)
    parser.add_argument("--capacity-receipt-digest", required=True)
    parser.add_argument("--correlation-id", required=True)
    parser.add_argument("--preserve-run-id", action="append", default=[])


def _request_from_args(args: argparse.Namespace) -> PromotionRequest:
    return PromotionRequest(
        source_repo=args.source_repo,
        source_sha=args.source_sha,
        expected_origin=args.expected_origin,
        actor_root=args.actor_root,
        expected_current_actor_sha=args.expected_current_actor_sha,
        manifest_path=args.manifest_path,
        expected_current_manifest_digest=args.expected_current_manifest_digest,
        private_stage_root=args.private_stage_root,
        expected_current_stage_digest=args.expected_current_stage_digest,
        transaction_root=args.transaction_root,
        queue_root=args.queue_root,
        publisher_state_root=args.publisher_state_root,
        log_root=args.log_root,
        target_identity=args.target_identity,
        target_runtime_digest=args.target_runtime_digest,
        target_config_version=args.target_config_version,
        target_generation=args.target_generation,
        target_python_executable=args.target_python_executable,
        authorization_digest=args.authorization_digest,
        capacity_receipt_path=args.capacity_receipt,
        capacity_receipt_digest=args.capacity_receipt_digest,
        correlation_id=args.correlation_id,
        preserved_run_ids=tuple(args.preserve_run_id),
        target_uv_executable=args.target_uv_executable,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ('plan-retired-actor', 'preserve-retired-actor', 'recover-retired-actor'):
        command = subparsers.add_parser(name)
        command.add_argument('--binding', type=Path, required=True)
        command.add_argument('--binding-digest', required=True)
        if name != 'plan-retired-actor':
            command.add_argument('--expected-plan-digest', required=True)
    for name in ("plan", "apply", "rollback", "finalize", "status"):
        command = subparsers.add_parser(name)
        _add_common_arguments(command)
        if name in {"rollback", "finalize"}:
            command.add_argument("--expected-plan-digest", required=True)
        if name == "apply":
            command.add_argument("--expected-plan-digest", required=True)
    for name in ("plan-publisher-guard", "prepare-publisher-guard", "apply-publisher-guard",
                 "recover-publisher-guard", "handoff-unopened-publisher-guard"):
        command = subparsers.add_parser(name)
        command.add_argument("--request-json", type=Path, required=True)
        if name != "plan-publisher-guard":
            command.add_argument("--expected-plan-digest", required=True)
        if name == "handoff-unopened-publisher-guard":
            command.add_argument("--return-proof", type=Path, required=True)
        if name == "prepare-publisher-guard":
            command.add_argument("--unopened-return-prepare", action="store_true")
    for name in ("quiesce-publisher-guard", "cancel-quiesce-publisher-guard"):
        command = subparsers.add_parser(name)
        command.add_argument("--request-json", type=Path, required=True)
    return parser.parse_args(argv)


def main() -> int:
    args = parse_args()
    if args.command.endswith('-retired-actor'):
        try:
            if args.command == 'plan-retired-actor':
                result = plan_retired_actor(args.binding, expected_binding_digest=args.binding_digest)
            else:
                result = preserve_retired_actor(args.binding, expected_binding_digest=args.binding_digest,
                    expected_plan_digest=args.expected_plan_digest, recovering=args.command == 'recover-retired-actor')
            print(json.dumps(result, ensure_ascii=True, sort_keys=True))
            return 0
        except (Exception, KeyboardInterrupt) as error:
            print(json.dumps({'status': 'NO-GO', 'error': str(error)}, sort_keys=True))
            return 1
    if args.command.endswith("-publisher-guard"):
        try:
            if args.command in {"quiesce-publisher-guard", "cancel-quiesce-publisher-guard"}:
                request = _pg_quiesce_request_payload(_read_json(args.request_json))
                function = (quiesce_publisher_guard if args.command == "quiesce-publisher-guard"
                            else cancel_quiesce_publisher_guard)
                result = function(request)
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 0
            request = _pg_request_from_file(args.request_json)
            functions = {"plan-publisher-guard": plan_publisher_guard,
                         "prepare-publisher-guard": prepare_publisher_guard,
                         "apply-publisher-guard": apply_publisher_guard,
                         "recover-publisher-guard": recover_publisher_guard,
                         "handoff-unopened-publisher-guard": handoff_unopened_publisher_guard}
            kwargs = {} if args.command == "plan-publisher-guard" else {"expected_plan_digest": args.expected_plan_digest}
            if args.command == "handoff-unopened-publisher-guard":
                kwargs["unopened_return"] = _pg_activation().load_action_receipt(args.return_proof)
            if args.command == "prepare-publisher-guard" and args.unopened_return_prepare:
                kwargs["unopened_return_prepare"] = True
            result = functions[args.command](request, **kwargs)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        except (Exception, KeyboardInterrupt) as error:
            print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
            return 1
    request = _request_from_args(args)
    try:
        if args.command == "plan":
            result = plan_promotion(request)
        elif args.command == "apply":
            result = apply_promotion(
                request,
                expected_plan_digest=args.expected_plan_digest,
            )
        elif args.command == "rollback":
            result = rollback_promotion(
                request,
                expected_plan_digest=args.expected_plan_digest,
            )
        elif args.command == "finalize":
            result = finalize_promotion(
                request,
                expected_plan_digest=args.expected_plan_digest,
            )
        else:
            result = status_promotion(request)
    except (PromotionError, runtime_manifest.RuntimeManifestError) as error:
        print(json.dumps({"status": "NO-GO", "error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
